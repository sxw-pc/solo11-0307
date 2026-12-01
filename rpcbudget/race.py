"""Hedge admission, first eligible winner, and effect compensation."""
from . import circuit, plan
from .domain import Invalid, boolean, identity, integer, pick, result, row

SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts(
    attempt TEXT PRIMARY KEY, call TEXT NOT NULL REFERENCES envelopes(call),
    kind TEXT NOT NULL, started INTEGER NOT NULL, finished INTEGER, arrived INTEGER,
    state TEXT NOT NULL, probe TEXT REFERENCES probes(token), payload TEXT, effect TEXT UNIQUE
);
CREATE UNIQUE INDEX IF NOT EXISTS one_primary ON attempts(call) WHERE kind='primary';
CREATE UNIQUE INDEX IF NOT EXISTS one_hedge ON attempts(call) WHERE kind='hedge';
CREATE TABLE IF NOT EXISTS attempt_terms(
    attempt TEXT PRIMARY KEY REFERENCES attempts(attempt),
    deadline INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS winners(
    call TEXT PRIMARY KEY REFERENCES envelopes(call), attempt TEXT UNIQUE REFERENCES attempts(attempt),
    selected_at INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS undo_obligations(
    effect TEXT PRIMARY KEY, attempt TEXT NOT NULL REFERENCES attempts(attempt),
    opened INTEGER NOT NULL, checkpoint INTEGER NOT NULL, tries INTEGER NOT NULL,
    state TEXT NOT NULL, receipt TEXT UNIQUE
);
"""


def sealed_lineage(db, call):
    return row(db,"""WITH RECURSIVE lineage(call,parent) AS (
        SELECT call,parent FROM envelopes WHERE call=?
        UNION ALL SELECT e.call,e.parent FROM envelopes e JOIN lineage l ON e.call=l.parent
    ) SELECT 1 FROM lineage l JOIN outcome_proposals c ON c.root=l.call""",call)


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
    term = plan.effective_deadline(db, call) if basis else None
    if not basis or basis["released_at"] is not None or not basis["starts"] <= at < term:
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
    # The term accepted by this attempt is frozen; later shortenings never touch a
    # commitment that did not accept them, so two terms can coexist in one envelope.
    db.execute("INSERT INTO attempt_terms VALUES(?,?)", (attempt, term))
    return result("attempt_started", attempt=attempt, deadline=term, probe=probe)


def finish(db, attempt, finished, arrived, outcome, payload=None, effect=None):
    identity(attempt)
    integer(finished,"finished")
    integer(arrived,"arrived",finished)
    pick(outcome,"outcome",("success","error","timeout","cancelled"))
    if outcome == "success":
        identity(payload)
    elif payload is not None:
        raise Invalid("only a success can carry a payload")
    if effect is not None:
        identity(effect)
        if outcome == "cancelled":
            raise Invalid("certified effect-free cancellation cannot carry an effect")
        if row(db,"SELECT 1 FROM attempts WHERE effect=?",effect):
            raise Invalid("effect identity already used")
    work = row(db,"SELECT * FROM attempts WHERE attempt=?",attempt)
    if not work or work["state"] != "running":
        return result("attempt_terminal_or_missing",attempt=attempt)
    term = row(db,"SELECT deadline FROM attempt_terms WHERE attempt=?",attempt)
    basis = plan.envelope(db,work["call"])
    if finished < work["started"] or arrived < (plan.latest_activity(db,work["call"]) or 0):
        return result("attempt_evidence_stale",attempt=attempt)
    winner = row(db,"SELECT * FROM winners WHERE call=?",work["call"])
    probe_result = None
    if work["probe"]:
        probe_outcome = outcome if outcome != "cancelled" else "timeout"
        probe_result = circuit.probe_result(db,work["probe"],arrived,probe_outcome)["status"]
    # The term this attempt itself accepted (frozen at start, rebound only if the
    # attempt explicitly accepted a shortening) is evidence of its own commitment.
    own_term = term["deadline"] if term else plan.effective_deadline(db, work["call"])
    # The envelope's effective deadline is the only live budget: a returned tail
    # cannot be resurrected by a reply carrying an un-accepted old-deadline term.
    effective = plan.effective_deadline(db, work["call"])
    eligible = (outcome == "success" and arrived < effective and not winner
                and probe_result in (None,"circuit_closed") and not sealed_lineage(db,work["call"]))
    status = "winner_selected" if eligible else (
        "loser" if winner and outcome == "success" else
        "late_success" if outcome == "success" and arrived >= effective else
        "fenced_success" if outcome == "success" else outcome)
    db.execute("UPDATE attempts SET finished=?,arrived=?,state=?,payload=?,effect=? WHERE attempt=?",
               (finished,arrived,status,payload,effect,attempt))
    if eligible:
        db.execute("INSERT INTO winners VALUES(?,?,?,?)", (work["call"],attempt,arrived,payload))
    elif effect:
        db.execute("INSERT INTO undo_obligations VALUES(?,?,?,?,0,'pending',NULL)",
                   (effect,attempt,arrived,arrived))
    return result(status, attempt=attempt, accepted_deadline=own_term,
                  effective_deadline=effective,
                  compensation=effect if not eligible else None,
                  probe_result=probe_result)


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
