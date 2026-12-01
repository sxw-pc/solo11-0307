"""Service-local evidence buckets, opening thresholds and fenced probe leases.

Circuit health distinguishes three kinds of knowledge about a request unit:

* a real service endpoint was observed (``success``/``timeout``/``error``);
* the caller stopped waiting before any endpoint arrived (informative
  censoring, recorded with the stop reason, never counted as success/failure);
* a censored unit whose real endpoint is reported later: the original censored
  row is retained for audit and superseded by an append-only complete row.

Cancellation inside a hedged race depends on the sibling replica's result, so
the censored units are *dependently* censored. No independent-censoring
estimator (Kaplan-Meier, plain failure proportions on the uncensored subset)
is valid here. Health decisions therefore use assumption-free worst-case
bounds plus an explicitly labelled finite-sample bound, never a precise
failure rate. Independent evidence can only be added by a pre-registered
controlled probe experiment, never by relabelling existing records.
"""
from .domain import Invalid, identity, integer, pick, result, row
from .store import encode

# One synthetic service, one revision, at most twenty synthetic attempts.
SYNTHETIC_UNIT_CAP = 20
# Two-sided 95% Clopper-Pearson style confidence for the finite-sample bound.
ALPHA = 0.05

SCHEMA = """
CREATE TABLE IF NOT EXISTS circuit_policies(
    service TEXT NOT NULL, revision INTEGER NOT NULL, effective INTEGER NOT NULL,
    bucket INTEGER NOT NULL, lookback INTEGER NOT NULL, minimum INTEGER NOT NULL,
    failure_pct INTEGER NOT NULL, cooldown INTEGER NOT NULL, probe_ms INTEGER NOT NULL,
    PRIMARY KEY(service,revision), UNIQUE(service,effective)
);
CREATE TABLE IF NOT EXISTS observations(
    sample TEXT PRIMARY KEY, service TEXT NOT NULL, revision INTEGER NOT NULL,
    observed INTEGER NOT NULL, ingested INTEGER NOT NULL, bucket_at INTEGER NOT NULL,
    outcome TEXT NOT NULL, counted INTEGER NOT NULL,
    FOREIGN KEY(service,revision) REFERENCES circuit_policies(service,revision)
);
CREATE INDEX IF NOT EXISTS observation_window ON observations(service,revision,bucket_at,ingested);
CREATE TABLE IF NOT EXISTS health_observations(
    sample TEXT PRIMARY KEY, service TEXT NOT NULL, revision INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('complete','censored')),
    observed INTEGER NOT NULL, ingested INTEGER NOT NULL, bucket_at INTEGER NOT NULL,
    outcome TEXT CHECK(outcome IS NULL OR outcome IN ('success','timeout','error')),
    counted INTEGER NOT NULL,
    attempt TEXT NOT NULL, call TEXT NOT NULL,
    stop_reason TEXT, stopped_at INTEGER,
    supersedes TEXT REFERENCES health_observations(sample)
);
CREATE INDEX IF NOT EXISTS health_window ON health_observations(service,revision,bucket_at,ingested);
CREATE TABLE IF NOT EXISTS circuit_states(
    service TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL,
    unlock INTEGER NOT NULL, reset_at INTEGER NOT NULL, clock INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS probes(
    token TEXT PRIMARY KEY, service TEXT NOT NULL, revision INTEGER NOT NULL,
    opened INTEGER NOT NULL, expires INTEGER NOT NULL, state TEXT NOT NULL
);
-- At most one live *ordinary* probe per service is enforced in permit() via
-- active_probe(); pre-registered experiment units may hold concurrent leases.
CREATE TABLE IF NOT EXISTS probe_basis(
    token TEXT PRIMARY KEY REFERENCES probes(token),
    service TEXT NOT NULL, revision INTEGER NOT NULL, leased_at INTEGER NOT NULL,
    n INTEGER NOT NULL, successes INTEGER NOT NULL, failures INTEGER NOT NULL,
    censored INTEGER NOT NULL, coverage REAL NOT NULL,
    worst_upper REAL NOT NULL, mixed_upper REAL NOT NULL, basis_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS probe_experiments(
    experiment TEXT PRIMARY KEY, service TEXT NOT NULL, revision INTEGER NOT NULL,
    planned_at INTEGER NOT NULL, size INTEGER NOT NULL, max_failures INTEGER NOT NULL,
    state TEXT NOT NULL, completed_at INTEGER, credential TEXT,
    successes INTEGER, failures INTEGER, upper_p REAL, qualified INTEGER
);
CREATE TABLE IF NOT EXISTS probe_experiment_units(
    experiment TEXT NOT NULL REFERENCES probe_experiments(experiment),
    unit INTEGER NOT NULL, token TEXT NOT NULL UNIQUE,
    assigned_at INTEGER NOT NULL, completed_at INTEGER, outcome TEXT,
    PRIMARY KEY(experiment, unit)
);
"""


def policy(db, service, revision, effective, bucket, lookback, minimum, failure_pct, cooldown, probe_ms):
    identity(service)
    integer(revision, "revision", 1)
    integer(effective, "effective")
    integer(bucket, "bucket", 1)
    integer(lookback, "lookback", 1, 100)
    integer(minimum, "minimum", 1)
    integer(failure_pct, "failure_pct", 1, 100)
    integer(cooldown, "cooldown", 1)
    integer(probe_ms, "probe_ms", 1)
    previous = row(db, "SELECT * FROM circuit_policies WHERE service=? ORDER BY revision DESC",service)
    state = row(db, "SELECT clock FROM circuit_states WHERE service=?",service)
    if revision != (previous["revision"] + 1 if previous else 1) or (
        previous and effective <= previous["effective"]
    ) or (state and effective <= state["clock"]):
        return result("policy_order_conflict", service=service)
    db.execute("INSERT INTO circuit_policies VALUES(?,?,?,?,?,?,?,?,?)",
               (service,revision,effective,bucket,lookback,minimum,failure_pct,cooldown,probe_ms))
    return result("policy_recorded", service=service, revision=revision)


def policy_at(db, service, at):
    return row(db,"""SELECT * FROM circuit_policies WHERE service=? AND effective<=?
                      ORDER BY effective DESC LIMIT 1""",service,at)


def sample(db, sample, service, observed, ingested, outcome):
    identity(sample)
    identity(service)
    integer(observed, "observed")
    integer(ingested, "ingested", observed)
    pick(outcome, "outcome", ("success", "timeout", "error"))
    if row(db,"SELECT 1 FROM observations WHERE sample=?", sample):
        raise Invalid("sample already exists")
    basis = policy_at(db, service, observed)
    if basis is None:
        return result("no_sample_policy", sample=sample)
    bucket = observed - observed % basis["bucket"]
    ingested_bucket = ingested - ingested % basis["bucket"]
    counted = bucket >= ingested_bucket - (basis["lookback"] - 1) * basis["bucket"]
    db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
               (sample,service,basis["revision"],observed,ingested,bucket,outcome,counted))
    return result("sample_counted" if counted else "sample_expired", sample=sample,
                  bucket_at=bucket, revision=basis["revision"])


def evidence(db, basis, at, reset_at):
    width = basis["bucket"]
    oldest = at - at % width - (basis["lookback"] - 1) * width
    return dict(row(db,"""SELECT COUNT(*) AS samples, COALESCE(SUM(outcome!='success'),0) AS faults
        FROM observations WHERE service=? AND revision=? AND counted AND bucket_at>=?
        AND ingested<=? AND observed>=?""",basis["service"],basis["revision"],oldest,at,reset_at))


def _bucket(db, service, observed, ingested):
    """Resolve the policy revision, bucket and window-count flag for a health fact."""
    basis = policy_at(db, service, observed)
    if basis is None:
        return None
    bucket = observed - observed % basis["bucket"]
    ingested_bucket = ingested - ingested % basis["bucket"]
    counted = bucket >= ingested_bucket - (basis["lookback"] - 1) * basis["bucket"]
    return basis, bucket, int(counted)


def _admit_unit(db, basis, attempt):
    """The synthetic model allows at most twenty request units per revision."""
    found = row(db,"SELECT 1 FROM health_observations WHERE service=? AND revision=? AND attempt=?",
                basis["service"], basis["revision"], attempt)
    if found:
        return
    units = row(db,"""SELECT COUNT(*) AS k FROM health_observations
                      WHERE service=? AND revision=? AND supersedes IS NULL""",
                basis["service"], basis["revision"])["k"]
    if units >= SYNTHETIC_UNIT_CAP:
        raise Invalid(f"at most {SYNTHETIC_UNIT_CAP} synthetic attempts per service revision")


def record_complete(db, sample, service, observed, ingested, outcome, attempt, call, supersedes=None):
    """A real service endpoint on a request unit's primary attempt."""
    identity(sample)
    identity(service)
    integer(observed, "observed")
    integer(ingested, "ingested", observed)
    pick(outcome, "outcome", ("success", "timeout", "error"))
    identity(attempt)
    identity(call)
    if supersedes is not None:
        identity(supersedes)
        prior = row(db,"SELECT * FROM health_observations WHERE sample=?", supersedes)
        if prior is None or prior["kind"] != "censored" or prior["service"] != service:
            return result("censor_row_missing", sample=sample, supersedes=supersedes)
    if row(db, "SELECT 1 FROM health_observations WHERE sample=?", sample):
        raise Invalid("health sample already exists")
    placed = _bucket(db, service, observed, ingested)
    if placed is None:
        return result("no_health_policy", sample=sample)
    basis, bucket, counted = placed
    _admit_unit(db, basis, attempt)
    db.execute("""INSERT INTO health_observations
        (sample,service,revision,kind,observed,ingested,bucket_at,outcome,counted,
         attempt,call,stop_reason,stopped_at,supersedes)
        VALUES(?,?,?, 'complete', ?,?,?,?, ?, ?,?, NULL,NULL,?)""",
        (sample, service, basis["revision"], observed, ingested, bucket, outcome, counted,
         attempt, call, supersedes))
    return result("complete_recorded", sample=sample, outcome=outcome,
                  revision=basis["revision"], bucket_at=bucket, counted=bool(counted),
                  supersedes=supersedes)


def record_censor(db, sample, service, observed, ingested, attempt, call, stop_reason, stopped_at):
    """Caller stopped waiting; the service endpoint was never observed."""
    identity(sample)
    identity(service)
    integer(observed, "observed")
    integer(ingested, "ingested", observed)
    identity(attempt)
    identity(call)
    pick(stop_reason, "stop_reason", ("hedge_won", "deadline", "abandoned"))
    integer(stopped_at, "stopped_at")
    if row(db, "SELECT 1 FROM health_observations WHERE sample=?", sample):
        raise Invalid("health sample already exists")
    placed = _bucket(db, service, observed, ingested)
    if placed is None:
        return result("no_health_policy", sample=sample)
    basis, bucket, counted = placed
    _admit_unit(db, basis, attempt)
    db.execute("""INSERT INTO health_observations
        (sample,service,revision,kind,observed,ingested,bucket_at,outcome,counted,
         attempt,call,stop_reason,stopped_at,supersedes)
        VALUES(?,?,?, 'censored', ?,?,?, NULL, ?, ?,?,?,?, NULL)""",
        (sample, service, basis["revision"], observed, ingested, bucket, counted,
         attempt, call, stop_reason, stopped_at))
    return result("censor_recorded", sample=sample, stop_reason=stop_reason,
                  revision=basis["revision"], bucket_at=bucket, counted=bool(counted))


def _binomial_cdf(k, n, p):
    from math import comb
    return sum(comb(n, i) * p**i * (1.0 - p)**(n - i) for i in range(k + 1))


def cp_upper(failures, complete, alpha=ALPHA):
    """Exact one-sided Clopper-Pearson upper bound via bisection (n <= 20)."""
    if complete <= 0:
        return 1.0
    failures = max(0, min(failures, complete))
    lo, hi = 0.0, 1.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if _binomial_cdf(failures, complete, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def health_bounds(successes, failures, censored):
    """Conservative risk bounds that need no independent-censoring assumption.

    ``worst_lower``/``worst_upper`` are the assumption-free interval on the
    underlying failure fraction: every censored unit may be a failure or a
    success. ``mixed_upper`` additionally applies an exact finite-sample bound
    to the observed block and keeps full unknown mass on the censored block;
    it is valid under arbitrary dependence between censoring and outcome.
    """
    n = successes + failures + censored
    if n == 0:
        return {"n": 0, "successes": 0, "failures": 0, "censored": 0,
                "complete": 0, "coverage": None, "worst_lower": None,
                "worst_upper": None, "cp_upper_complete": None, "mixed_upper": None}
    complete = successes + failures
    worst_lower = failures / n
    worst_upper = (failures + censored) / n
    inner = cp_upper(failures, complete)
    mixed_upper = (censored + complete * inner) / n
    return {"n": n, "successes": successes, "failures": failures, "censored": censored,
            "complete": complete, "coverage": complete / n,
            "worst_lower": worst_lower, "worst_upper": worst_upper,
            "cp_upper_complete": inner, "mixed_upper": mixed_upper}


def health_basis(db, basis, at, reset_at):
    """Counts over the current bucket window; censored rows stay until superseded."""
    width = basis["bucket"]
    oldest = at - at % width - (basis["lookback"] - 1) * width
    service, revision = basis["service"], basis["revision"]
    tail = row(db,"""SELECT
        COALESCE(SUM(CASE WHEN kind='complete' THEN 1 ELSE 0 END),0) AS complete,
        COALESCE(SUM(CASE WHEN kind='complete' AND outcome='success' THEN 1 ELSE 0 END),0) AS successes,
        COALESCE(SUM(CASE WHEN kind='complete' AND outcome!='success' THEN 1 ELSE 0 END),0) AS failures,
        COALESCE(SUM(CASE WHEN kind='censored' AND NOT EXISTS (
            SELECT 1 FROM health_observations s WHERE s.supersedes = health_observations.sample
        ) THEN 1 ELSE 0 END),0) AS censored
        FROM health_observations
        WHERE service=? AND revision=? AND counted AND bucket_at>=?
        AND ingested<=? AND observed>=?""", service, revision, oldest, at, reset_at)
    # Legacy direct samples remain complete units: they carry a real endpoint.
    legacy = evidence(db, basis, at, reset_at)
    legacy_failures = legacy["faults"]
    legacy_successes = legacy["samples"] - legacy_failures
    successes = tail["successes"] + legacy_successes
    failures = tail["failures"] + legacy_failures
    censored = tail["censored"]
    bounds = health_bounds(successes, failures, censored)
    bounds.update(legacy_samples=legacy["samples"],
                  assumptions=("censoring is informative (hedge-outcome dependent); "
                               "worst-case bounds assume nothing about the unseen tails; "
                               "cp_upper_complete applies only inside the observed block"))
    return bounds


def active_probe(db, service):
    return row(db,"SELECT * FROM probes WHERE service=? AND state='leased'",service)


def _snapshot_basis(db, token, basis, at, hb):
    db.execute("""INSERT INTO probe_basis
        (token,service,revision,leased_at,n,successes,failures,censored,coverage,
         worst_upper,mixed_upper,basis_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (token, basis["service"], basis["revision"], at, hb["n"], hb["successes"],
         hb["failures"], hb["censored"],
         -1.0 if hb["coverage"] is None else hb["coverage"],
         0.0 if hb["worst_upper"] is None else hb["worst_upper"],
         0.0 if hb["mixed_upper"] is None else hb["mixed_upper"], encode(hb)))


def _planned_unit(db, token):
    return row(db,"""SELECT u.*, e.service AS exp_service, e.revision AS exp_revision
        FROM probe_experiment_units u JOIN probe_experiments e USING(experiment)
        WHERE u.token=? AND u.completed_at IS NULL""", token)


def qualified_experiment(db, basis):
    return row(db,"""SELECT * FROM probe_experiments
        WHERE service=? AND revision=? AND state='completed' AND qualified=1
        ORDER BY completed_at DESC LIMIT 1""", basis["service"], basis["revision"])


def permit(db, service, at, token=None):
    identity(service)
    integer(at, "at")
    if token is not None:
        identity(token)
        if row(db, "SELECT 1 FROM probes WHERE token=?", token):
            raise Invalid("probe token already used")
        # A probe credential must be a fresh identity: reusing a traffic/health
        # identifier would relabel an existing (dependently censored) record.
        if (row(db, "SELECT 1 FROM health_observations WHERE sample=?", token)
                or row(db, "SELECT 1 FROM attempts WHERE attempt=?", token)):
            raise Invalid("probe token collides with an existing traffic identity")
    state = row(db,"SELECT * FROM circuit_states WHERE service=?",service)
    if state and at < state["clock"]:
        return result("circuit_stale", service=service, clock=state["clock"])
    basis = policy_at(db,service,at)
    if basis is None:
        return result("circuit_unconfigured", service=service)
    revision = basis["revision"]
    probe = active_probe(db,service)
    if probe and (probe["expires"] <= at or probe["revision"] != revision):
        db.execute("UPDATE probes SET state='expired' WHERE token=?", (probe["token"],))
        probe = None
    if state and state["revision"] == revision:
        mode, unlock, reset_at = state["state"], state["unlock"], state["reset_at"]
    else:
        mode, unlock, reset_at = "closed", 0, basis["effective"]
    counts = evidence(db,basis,at,reset_at)
    if mode == "closed" and counts["samples"] >= basis["minimum"] and (
        counts["faults"] * 100 >= counts["samples"] * basis["failure_pct"]
    ):
        mode, unlock = "open", at + basis["cooldown"]
    hb = health_basis(db, basis, at, reset_at)
    experiment = qualified_experiment(db, basis)
    restored = experiment["experiment"] if experiment is not None else None
    # Dependently censored traffic stays blocked until independent evidence qualifies.
    tail_blocks = hb["n"] > 0 and hb["worst_upper"] * 100 >= basis["failure_pct"] and restored is None
    planned = _planned_unit(db, token) if token is not None else None
    experiment_unit = planned is not None and (
        planned["exp_service"] == service and planned["exp_revision"] == revision)
    # A pre-registered experiment unit carries its own independent authorization:
    # it leases even while ordinary traffic is blocked or another probe is live.
    if experiment_unit:
        db.execute("INSERT INTO probes VALUES(?,?,?,?,?,'leased')",
                   (token, service, revision, at, at + basis["probe_ms"]))
        _snapshot_basis(db, token, basis, at, hb)
        answer = "experiment_probe_leased"
    elif mode == "closed" and not tail_blocks:
        answer = "permit"
    elif mode == "open" and at < unlock:
        answer = "circuit_open"
    elif probe:
        answer = "probe_busy"
    elif token is None:
        answer = "health_unproven" if mode == "closed" else "probe_required"
    elif planned is not None:
        answer = "experiment_fenced"
    else:
        db.execute("INSERT INTO probes VALUES(?,?,?,?,?,'leased')",
                   (token, service, revision, at, at + basis["probe_ms"]))
        _snapshot_basis(db, token, basis, at, hb)
        if mode == "closed":
            mode = "half_open"
        answer = "probe_leased"
    db.execute("INSERT OR REPLACE INTO circuit_states VALUES(?,?,?,?,?,?)",
               (service,revision,mode,unlock,reset_at,at))
    return result(answer, service=service, revision=revision, unlock=unlock,
                  restored=restored, **counts, **hb)


def probe_result(db, token, at, outcome):
    identity(token)
    integer(at, "at")
    pick(outcome,"outcome",("success","timeout","error"))
    probe = row(db,"SELECT * FROM probes WHERE token=?",token)
    if not probe or probe["state"] != "leased":
        return result("probe_fenced",token=token)
    service = probe["service"]
    current = row(db,"SELECT * FROM circuit_states WHERE service=?",service)
    if at < current["clock"] or at < probe["opened"]:
        return result("probe_stale", token=token)
    basis = policy_at(db,service,at)
    if at >= probe["expires"] or basis["revision"] != probe["revision"]:
        db.execute("UPDATE probes SET state='expired' WHERE token=?",(token,))
        db.execute("UPDATE circuit_states SET clock=? WHERE service=?",(at,service))
        return result("probe_fenced", token=token)
    db.execute("UPDATE probes SET state=? WHERE token=?",(outcome,token))
    unit = row(db,"SELECT * FROM probe_experiment_units WHERE token=?", token)
    if unit is not None:
        # An experiment unit settles its own lease only. It must not drive the
        # service circuit state: independent evidence restores traffic solely
        # through the experiment's qualifying credential, never as a side effect
        # that would roll the censored traffic window out of the evidence.
        db.execute("UPDATE probe_experiment_units SET completed_at=?, outcome=? WHERE token=?",
                   (at, outcome, token))
        db.execute("UPDATE circuit_states SET clock=? WHERE service=?",(at,service))
        return result("experiment_probe_settled", token=token, outcome=outcome)
    mode = "closed" if outcome == "success" else "open"
    unlock = 0 if mode == "closed" else at + basis["cooldown"]
    reset_at = at + 1 if mode == "closed" else current["reset_at"]
    db.execute("UPDATE circuit_states SET state=?,unlock=?,reset_at=?,clock=? WHERE service=?",
               (mode,unlock,reset_at,at,service))
    return result("circuit_closed" if mode == "closed" else "circuit_reopened", token=token)


def experiment_plan(db, experiment, service, at, size, max_failures, tokens):
    """Pre-register a controlled probe experiment before any unit executes.

    The minted tokens must be fresh: leasing one of them later goes through the
    ordinary permit gate, so an existing traffic record can never be relabelled
    into independent evidence.
    """
    identity(experiment)
    identity(service)
    integer(at, "at")
    integer(size, "size", 1, SYNTHETIC_UNIT_CAP)
    integer(max_failures, "max_failures", 0, size)
    if not isinstance(tokens, list) or len(tokens) != size:
        raise Invalid("tokens must be a list with one entry per planned unit")
    tokens = [identity(t) for t in tokens]
    if len(set(tokens)) != size:
        raise Invalid("experiment tokens must be unique")
    if row(db, "SELECT 1 FROM probe_experiments WHERE experiment=?", experiment):
        raise Invalid("experiment already registered")
    basis = policy_at(db, service, at)
    if basis is None:
        return result("experiment_unconfigured", experiment=experiment)
    marks = ",".join("?" for _ in tokens)
    if row(db, f"SELECT 1 FROM probes WHERE token IN ({marks})", *tokens):
        return result("experiment_token_borrowed", experiment=experiment)
    if row(db, f"SELECT 1 FROM probe_experiment_units WHERE token IN ({marks})", *tokens):
        return result("experiment_token_borrowed", experiment=experiment)
    if row(db, f"SELECT 1 FROM health_observations WHERE sample IN ({marks})", *tokens):
        return result("experiment_token_borrowed", experiment=experiment)
    if row(db, f"SELECT 1 FROM attempts WHERE attempt IN ({marks})", *tokens):
        return result("experiment_token_borrowed", experiment=experiment)
    db.execute("""INSERT INTO probe_experiments
        (experiment,service,revision,planned_at,size,max_failures,state)
        VALUES(?,?,?,?,?,?,'planned')""",
        (experiment, service, basis["revision"], at, size, max_failures))
    for unit, token in enumerate(sorted(tokens)):
        db.execute("""INSERT INTO probe_experiment_units(experiment,unit,token,assigned_at)
                      VALUES(?,?,?,?)""", (experiment, unit, token, at))
    return result("experiment_planned", experiment=experiment, service=service,
                  revision=basis["revision"], size=size, tokens=sorted(tokens))


def experiment_complete(db, experiment, at, credential):
    """Close a fully executed experiment and publish the qualifying credential."""
    identity(experiment)
    integer(at, "at")
    identity(credential)
    planned = row(db, "SELECT * FROM probe_experiments WHERE experiment=?", experiment)
    if planned is None:
        return result("experiment_unknown", experiment=experiment)
    if planned["state"] != "planned":
        return result("experiment_already_completed", experiment=experiment)
    if at < planned["planned_at"]:
        return result("experiment_stale", experiment=experiment)
    units = db.execute("""SELECT u.unit, u.token, COALESCE(p.state,'leased') AS probe_state
                          FROM probe_experiment_units u LEFT JOIN probes p ON p.token=u.token
                          WHERE u.experiment=? ORDER BY u.unit""", (experiment,)).fetchall()
    if len(units) != planned["size"]:
        return result("experiment_units_missing", experiment=experiment)
    outcomes = []
    for unit in units:
        if unit["probe_state"] not in ("success", "timeout", "error"):
            return result("experiment_unit_unsettled", experiment=experiment,
                          token=unit["token"], state=unit["probe_state"])
        outcomes.append(unit["probe_state"])
        db.execute("UPDATE probe_experiment_units SET completed_at=?, outcome=? WHERE token=?",
                   (at, unit["probe_state"], unit["token"]))
    failures = sum(o != "success" for o in outcomes)
    successes = planned["size"] - failures
    upper_p = cp_upper(failures, planned["size"])
    threshold = db.execute("SELECT failure_pct FROM circuit_policies WHERE service=? AND revision=?",
                           (planned["service"], planned["revision"])).fetchone()["failure_pct"]
    qualified = failures <= planned["max_failures"] and upper_p * 100 < threshold
    db.execute("""UPDATE probe_experiments SET state='completed', completed_at=?, credential=?,
                  successes=?, failures=?, upper_p=?, qualified=? WHERE experiment=?""",
               (at, credential, successes, failures, upper_p, int(qualified), experiment))
    return result("experiment_completed", experiment=experiment, credential=credential,
                  successes=successes, failures=failures, upper_p=upper_p, qualified=qualified)
