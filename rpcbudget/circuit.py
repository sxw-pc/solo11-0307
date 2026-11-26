"""Service-local evidence buckets, opening thresholds and fenced probe leases."""
from .domain import Invalid, identity, integer, pick, result, row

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
CREATE TABLE IF NOT EXISTS circuit_states(
    service TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL,
    unlock INTEGER NOT NULL, reset_at INTEGER NOT NULL, clock INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS probes(
    token TEXT PRIMARY KEY, service TEXT NOT NULL, revision INTEGER NOT NULL,
    opened INTEGER NOT NULL, expires INTEGER NOT NULL, state TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS single_live_probe ON probes(service) WHERE state='leased';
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


def active_probe(db, service):
    return row(db,"SELECT * FROM probes WHERE service=? AND state='leased'",service)


def permit(db, service, at, token=None):
    identity(service)
    integer(at, "at")
    if token is not None:
        identity(token)
        if row(db, "SELECT 1 FROM probes WHERE token=?", token):
            raise Invalid("probe token already used")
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
    if mode == "closed":
        answer = "permit"
    elif at < unlock:
        answer = "circuit_open"
    elif probe:
        answer = "probe_busy"
    elif token is None:
        answer = "probe_required"
    else:
        db.execute("INSERT INTO probes VALUES(?,?,?,?,?,'leased')",
                   (token, service, revision, at, at + basis["probe_ms"]))
        mode, answer = "half_open", "probe_leased"
    db.execute("INSERT OR REPLACE INTO circuit_states VALUES(?,?,?,?,?,?)",
               (service,revision,mode,unlock,reset_at,at))
    return result(answer, service=service, revision=revision, unlock=unlock, **counts)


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
    mode = "closed" if outcome == "success" else "open"
    unlock = 0 if mode == "closed" else at + basis["cooldown"]
    reset_at = at + 1 if mode == "closed" else current["reset_at"]
    db.execute("UPDATE circuit_states SET state=?,unlock=?,reset_at=?,clock=? WHERE service=?",
               (mode,unlock,reset_at,at,service))
    return result("circuit_closed" if mode == "closed" else "circuit_reopened", token=token)
