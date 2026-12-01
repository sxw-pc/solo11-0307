"""Hedge admission, first eligible winner, censoring facts and effect compensation.

Every attempt carries an append-only fact timeline in ``attempt_facts``:

* ``started``    -- the attempt was dispatched (caller began waiting);
* ``stop_wait``  -- the caller stopped waiting, with the reason, including a
  ``hedge_won`` cancellation caused by a sibling replica's earlier reply;
* ``endpoint``   -- the real service endpoint, with its own finish/arrival
  times, even if it is observed only after the caller had stopped waiting.

A primary attempt owns exactly one circuit-health unit for its request. A
hedge is a coupled duplicate of that request, so its outcome is recorded as a
fact but never mints a second health unit: changing the hedging choice must
not change the apparent service health. A cancellation without an observed
endpoint is stored as informative censoring, never as success, timeout or
error; when the real endpoint arrives later the censored row is retained and
superseded by an append-only complete row.
"""
from . import circuit, plan
from .domain import Invalid, boolean, identity, integer, pick, result, row
from .store import encode

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts(
    attempt TEXT PRIMARY KEY, call TEXT NOT NULL REFERENCES envelopes(call),
    kind TEXT NOT NULL, started INTEGER NOT NULL, finished INTEGER, arrived INTEGER,
    state TEXT NOT NULL, probe TEXT REFERENCES probes(token), payload TEXT, effect TEXT UNIQUE
);
CREATE UNIQUE INDEX IF NOT EXISTS one_primary ON attempts(call) WHERE kind='primary';
CREATE UNIQUE INDEX IF NOT EXISTS one_hedge ON attempts(call) WHERE kind='hedge';
CREATE TABLE IF NOT EXISTS winners(
    call TEXT PRIMARY KEY REFERENCES envelopes(call), attempt TEXT UNIQUE REFERENCES attempts(attempt),
    selected_at INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS undo_obligations(
    effect TEXT PRIMARY KEY, attempt TEXT NOT NULL REFERENCES attempts(attempt),
    opened INTEGER NOT NULL, checkpoint INTEGER NOT NULL, tries INTEGER NOT NULL,
    state TEXT NOT NULL, receipt TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS attempt_facts(
    attempt TEXT NOT NULL REFERENCES attempts(attempt),
    fact TEXT NOT NULL CHECK(fact IN ('started','stop_wait','endpoint')),
    at INTEGER NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY(attempt, fact)
);
"""

STOP_REASONS = ("hedge_won", "deadline", "abandoned")


def _external_activity(db, call):
    """Call-tree activity outside this attempt's own race: fanouts and released
    envelopes. Sibling attempts on the same call are concurrent evidence, so
    their timestamps never make another attempt's evidence stale."""
    return row(db,"""SELECT MAX(at) AS at FROM (
        SELECT at FROM fanouts WHERE parent=?
        UNION ALL SELECT released_at FROM envelopes WHERE parent=?
    )""", call, call)["at"]


def sealed_lineage(db, call):
    return row(db,"""WITH RECURSIVE lineage(call,parent) AS (
        SELECT call,parent FROM envelopes WHERE call=?
        UNION ALL SELECT e.call,e.parent FROM envelopes e JOIN lineage l ON e.call=l.parent
    ) SELECT 1 FROM lineage l JOIN outcome_proposals c ON c.root=l.call""",call)


def _service(db, call):
    return plan.envelope(db, call)["service"]


def _fact(db, attempt, fact, at, detail):
    db.execute("INSERT INTO attempt_facts VALUES(?,?,?,?)",
               (attempt, fact, at, encode(detail)))


def _undo(db, effect, attempt, at):
    db.execute("INSERT INTO undo_obligations VALUES(?,?,?,?,0,'pending',NULL)",
               (effect, attempt, at, at))


def start(db, call, attempt, kind, at, hedge_after=0, probe_token=None):
    identity(attempt)
    pick(kind, "kind", ("primary", "hedge"))
    integer(at, "at")
    integer(hedge_after, "hedge_after", 0 if kind == "primary" else 1)
    if kind == "primary" and hedge_after:
        raise Invalid("hedge_after belongs to hedge admission")
    if row(db,"SELECT 1 FROM attempts WHERE attempt=?",attempt):
        raise Invalid("attempt already exists")
    basis = plan.envelope(db,call)
    if not basis or basis["released_at"] is not None or not basis["starts"] <= at < basis["deadline"]:
        return result("deadline_fenced", attempt=attempt)
    if at < (plan.latest_activity(db,call) or 0):
        return result("attempt_stale", attempt=attempt)
    if row(db,"SELECT 1 FROM winners WHERE call=?",call) or sealed_lineage(db,call):
        return result("race_closed",attempt=attempt)
    if row(db,"SELECT 1 FROM attempts WHERE call=? AND kind=?",call,kind):
        return result("attempt_slot_used", attempt=attempt)
    if kind == "hedge":
        primary = row(db,"SELECT * FROM attempts WHERE call=? AND kind='primary'",call)
        if not primary or primary["state"] != "running" or at < primary["started"] + hedge_after:
            return result("hedge_not_due", attempt=attempt)
    permission = circuit.permit(db,basis["service"],at,probe_token)
    if permission["status"] not in {"permit", "probe_leased"}:
        return result("attempt_blocked", attempt=attempt, circuit=permission)
    probe = probe_token if permission["status"] == "probe_leased" else None
    db.execute("INSERT INTO attempts VALUES(?,?,?,?,NULL,NULL,'running',?,NULL,NULL)",
               (attempt,call,kind,at,probe))
    _fact(db, attempt, "started", at, {"kind": kind, "call": call, "probe": probe})
    return result("attempt_started", attempt=attempt, deadline=basis["deadline"], probe=probe)


def _primary_health_policy(db, work):
    """Primary attempts own the health unit; hedges are coupled duplicates."""
    if work["kind"] != "primary":
        return None
    return circuit.policy_at(db, _service(db, work["call"]), work["started"])


def finish(db, attempt, finished, arrived, outcome, payload=None, effect=None):
    identity(attempt)
    integer(finished,"finished")
    integer(arrived,"arrived",finished)
    # A cancellation is a stop-wait fact with a reason; it must never be sent to
    # the circuit as a fabricated timeout. Use the dedicated cancel operation.
    pick(outcome,"outcome",("success","error","timeout"))
    if outcome == "success":
        identity(payload)
    elif payload is not None:
        raise Invalid("only a success can carry a payload")
    if effect is not None:
        identity(effect)
        if row(db,"SELECT 1 FROM attempts WHERE effect=?",effect):
            raise Invalid("effect identity already used")
    work = row(db,"SELECT * FROM attempts WHERE attempt=?",attempt)
    if not work or work["state"] != "running":
        return result("attempt_terminal_or_missing",attempt=attempt)
    basis = plan.envelope(db,work["call"])
    if finished < work["started"] or arrived < (_external_activity(db,work["call"]) or 0):
        return result("attempt_evidence_stale",attempt=attempt)
    winner = row(db,"SELECT * FROM winners WHERE call=?",work["call"])
    probe_result = None
    if work["probe"]:
        probe_result = circuit.probe_result(db,work["probe"],arrived,outcome)["status"]
    eligible = (outcome == "success" and arrived < basis["deadline"] and not winner
                and probe_result in (None,"circuit_closed") and not sealed_lineage(db,work["call"]))
    status = "winner_selected" if eligible else (
        "loser" if winner and outcome == "success" else
        "late_success" if outcome == "success" and arrived >= basis["deadline"] else
        "fenced_success" if outcome == "success" else outcome)
    db.execute("UPDATE attempts SET finished=?,arrived=?,state=?,payload=?,effect=? WHERE attempt=?",
               (finished,arrived,status,payload,effect,attempt))
    _fact(db, attempt, "endpoint", arrived,
          {"outcome": outcome, "finished": finished, "arrived": arrived, "via": "finish"})
    health = None
    if _primary_health_policy(db, work) is not None:
        health = circuit.record_complete(
            db, attempt, _service(db, work["call"]), finished, arrived,
            outcome, attempt, work["call"])
    if eligible:
        db.execute("INSERT INTO winners VALUES(?,?,?,?)", (work["call"],attempt,arrived,payload))
    elif effect:
        _undo(db, effect, attempt, arrived)
    return result(status, attempt=attempt, compensation=effect if not eligible else None,
                  probe_result=probe_result, health=health)


def cancel(db, attempt, at, reason, effect=None):
    """Record that the caller stopped waiting without a service endpoint.

    The attempt's view becomes ``cancelled``; the underlying service may still
    finish afterwards. Probe leases are deliberately not settled here — there
    is no endpoint to settle them with — and wait for expiry or a later
    ``observe_endpoint``.
    """
    identity(attempt)
    integer(at, "at")
    pick(reason, "reason", STOP_REASONS)
    if effect is not None:
        identity(effect)
        if row(db,"SELECT 1 FROM attempts WHERE effect=?",effect):
            raise Invalid("effect identity already used")
    work = row(db,"SELECT * FROM attempts WHERE attempt=?",attempt)
    if not work or work["state"] != "running":
        return result("attempt_terminal_or_missing", attempt=attempt)
    if at < work["started"] or at < (_external_activity(db,work["call"]) or 0):
        return result("attempt_evidence_stale", attempt=attempt)
    winner = row(db,"SELECT * FROM winners WHERE call=?",work["call"])
    if reason == "hedge_won" and winner is None:
        return result("cancel_without_winner", attempt=attempt, reason=reason)
    db.execute("UPDATE attempts SET finished=?,arrived=?,state=?,effect=? WHERE attempt=?",
               (at, at, "cancelled", effect, attempt))
    _fact(db, attempt, "stop_wait", at,
          {"reason": reason, "winner": winner["attempt"] if winner else None,
           "call": work["call"], "probe": work["probe"]})
    health = None
    basis = _primary_health_policy(db, work)
    if basis is not None:
        health = circuit.record_censor(
            db, attempt, _service(db, work["call"]), at, at,
            attempt, work["call"], reason, at)
    if effect:
        _undo(db, effect, attempt, at)
    return result("cancelled", attempt=attempt, reason=reason,
                  probe_lease="open" if work["probe"] else None, health=health,
                  compensation=effect)


def observe_endpoint(db, attempt, finished, arrived, outcome, effect=None):
    """Append the real endpoint of an attempt the caller had already cancelled.

    The ``attempts`` row keeps its caller-visible ``cancelled`` state: the
    caller really did stop waiting, and history is not rewritten. The endpoint
    lands in the fact timeline and, for a primary attempt, supersedes the
    censored health row with a complete one. A leased probe is settled with the
    real outcome here rather than guessed at cancellation time.
    """
    identity(attempt)
    integer(finished, "finished")
    integer(arrived, "arrived", finished)
    pick(outcome, "outcome", ("success", "timeout", "error"))
    if effect is not None:
        identity(effect)
        if row(db,"SELECT 1 FROM attempts WHERE effect=?",effect):
            raise Invalid("effect identity already used")
    work = row(db,"SELECT * FROM attempts WHERE attempt=?",attempt)
    if not work:
        return result("attempt_terminal_or_missing", attempt=attempt)
    if work["state"] != "cancelled":
        return result("endpoint_only_after_cancel", attempt=attempt, state=work["state"])
    if finished < work["started"] or arrived < (_external_activity(db,work["call"]) or 0):
        return result("attempt_evidence_stale", attempt=attempt)
    if row(db, "SELECT 1 FROM attempt_facts WHERE attempt=? AND fact='endpoint'", attempt):
        return result("endpoint_already_recorded", attempt=attempt)
    _fact(db, attempt, "endpoint", arrived,
          {"outcome": outcome, "finished": finished, "arrived": arrived,
           "via": "observe_endpoint", "stopped_at": work["finished"]})
    health, probe_result, censor_sample = None, None, None
    basis = _primary_health_policy(db, work)
    if basis is not None:
        prior = row(db,"""SELECT sample FROM health_observations
                          WHERE attempt=? AND kind='censored'""", attempt)
        censor_sample = prior["sample"] if prior else None
        health = circuit.record_complete(
            db, attempt + ":endpoint", _service(db, work["call"]), finished, arrived,
            outcome, attempt, work["call"], supersedes=censor_sample)
        if health["status"] != "complete_recorded":
            return result(health["status"], attempt=attempt, supersedes=censor_sample)
    if work["probe"]:
        probe_result = circuit.probe_result(db, work["probe"], arrived, outcome)["status"]
    if effect:
        _undo(db, effect, attempt, arrived)
    return result("endpoint_recorded", attempt=attempt, outcome=outcome,
                  supersedes=censor_sample, probe_result=probe_result,
                  health=health, compensation=effect)


def compensate(db, effect, at, success, receipt):
    identity(effect)
    identity(receipt)
    integer(at,"at")
    boolean(success,"success")
    pending = row(db,"SELECT * FROM undo_obligations WHERE effect=?",effect)
    if not pending or pending["state"] == "confirmed":
        return result("undo_unavailable",effect=effect)
    if at < pending["checkpoint"]:
        return result("undo_stale", effect=effect)
    if row(db,"SELECT 1 FROM undo_receipts WHERE receipt=?",receipt):
        raise Invalid("compensation receipt already used")
    db.execute("INSERT INTO undo_receipts VALUES(?,?,?,?)",(receipt,effect,at,success))
    state = "confirmed" if success else "retryable"
    db.execute("UPDATE undo_obligations SET checkpoint=?,tries=tries+1,state=?,receipt=? WHERE effect=?",
               (at,state,receipt,effect))
    return result("undo_confirmed" if success else "undo_retryable", effect=effect)


SCHEMA += """
CREATE TABLE IF NOT EXISTS undo_receipts(
    receipt TEXT PRIMARY KEY, effect TEXT NOT NULL REFERENCES undo_obligations(effect),
    at INTEGER NOT NULL, success INTEGER NOT NULL CHECK(success IN (0,1))
);
"""
