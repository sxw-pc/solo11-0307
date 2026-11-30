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
CREATE TABLE IF NOT EXISTS winners(
    call TEXT PRIMARY KEY REFERENCES envelopes(call), attempt TEXT UNIQUE REFERENCES attempts(attempt),
    selected_at INTEGER NOT NULL, payload TEXT NOT NULL,
    domain TEXT NOT NULL, proof TEXT, proof_revision INTEGER
);
CREATE TABLE IF NOT EXISTS undo_obligations(
    effect TEXT PRIMARY KEY, attempt TEXT NOT NULL REFERENCES attempts(attempt),
    opened INTEGER NOT NULL, checkpoint INTEGER NOT NULL, tries INTEGER NOT NULL,
    state TEXT NOT NULL, receipt TEXT UNIQUE, domain TEXT NOT NULL
);
"""


def sealed_lineage(db, call):
    return row(db,"""WITH RECURSIVE lineage(call,parent) AS (
        SELECT call,parent FROM envelopes WHERE call=?
        UNION ALL SELECT e.call,e.parent FROM envelopes e JOIN lineage l ON e.call=l.parent
    ) SELECT 1 FROM lineage l JOIN outcome_proposals c ON c.root=l.call""",call)


def clock_gate(db, basis, arrived):
    """Cross-domain arrival qualification under every compatible clock reading.

    Same-domain envelopes keep the original integer comparison. A cross-domain
    absolute deadline is proven only when the slowest compatible offset still
    places the arrival before the parent deadline; an unproven or expired proof
    never becomes a guess. The hop contract has already prepaid the guaranteed
    network bound, so its local integer fence is the whole contract.
    """
    proof = basis["proof"]
    if proof is None:
        return True, None
    clock = plan.active_proof(db, proof, arrived)
    if clock is None:
        return False, "proof_not_valid_at_arrival"
    if basis["contract"] == "hop":
        return True, None
    parent = plan.envelope(db, basis["parent"])
    lo, hi = plan.offset_bounds(db, proof, basis["domain"], parent["domain"])
    if lo is None:
        return False, "offset_unproven"
    # o_child - o_parent in [lo, hi]; the latest root-frame reading of the
    # arrival is arrived - lo, and the deadline fence stays strictly exclusive.
    if arrived - lo >= parent["deadline"]:
        return False, "deadline_unprovable"
    return True, None


def clock_seal_check(db, root, at):
    """Winners and the root seal must cite one still-valid clock proof."""
    winners = db.execute("""WITH RECURSIVE scope(call) AS (
        SELECT call FROM envelopes WHERE call=?
        UNION ALL SELECT e.call FROM envelopes e JOIN scope s ON e.parent=s.call
        ) SELECT w.* FROM winners w JOIN scope s ON s.call=w.call
          WHERE w.proof IS NOT NULL""", (root,)).fetchall()
    proofs = {w["proof"] for w in winners}
    if len(proofs) > 1:
        return result("clock_seal_conflict", root=root, reason="multiple_proofs",
                      proofs=sorted(proofs))
    for winner in winners:
        if plan.active_proof(db, winner["proof"], at) is None:
            return result("clock_seal_conflict", root=root, reason="proof_not_valid_at_seal",
                          proof=winner["proof"])
    return None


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
    if basis["proof"] is not None and plan.active_proof(db, basis["proof"], at) is None:
        return result("clock_evidence_missing", attempt=attempt, reason="proof_not_valid_at_start")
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
    return result("attempt_started", attempt=attempt, deadline=basis["deadline"], probe=probe)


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
    basis = plan.envelope(db,work["call"])
    if finished < work["started"] or arrived < (plan.latest_activity(db,work["call"]) or 0):
        return result("attempt_evidence_stale",attempt=attempt)
    winner = row(db,"SELECT * FROM winners WHERE call=?",work["call"])
    # An unpublished success whose local reading is on time still has to clear
    # the cross-domain deadline contract. Missing or unproven calibration is a
    # non-decision: the attempt stays running so later, tighter calibration can
    # qualify it, and the already granted local duration is never enlarged.
    if (outcome == "success" and not winner and arrived < basis["deadline"]
            and basis["proof"] is not None and not sealed_lineage(db,work["call"])):
        clock_ok, reason = clock_gate(db, basis, arrived)
        if not clock_ok:
            return result("clock_evidence_unprovable", attempt=attempt, reason=reason,
                          proof=basis["proof"], contract=basis["contract"])
    probe_result = None
    if work["probe"]:
        probe_outcome = outcome if outcome != "cancelled" else "timeout"
        probe_result = circuit.probe_result(db,work["probe"],arrived,probe_outcome)["status"]
    eligible = (outcome == "success" and arrived < basis["deadline"] and not winner
                and probe_result in (None,"circuit_closed") and not sealed_lineage(db,work["call"]))
    status = "winner_selected" if eligible else (
        "loser" if winner and outcome == "success" else
        "late_success" if outcome == "success" and arrived >= basis["deadline"] else
        "fenced_success" if outcome == "success" else outcome)
    db.execute("UPDATE attempts SET finished=?,arrived=?,state=?,payload=?,effect=? WHERE attempt=?",
               (finished,arrived,status,payload,effect,attempt))
    if eligible:
        db.execute("INSERT INTO winners VALUES(?,?,?,?,?,?,?)",
                   (work["call"],attempt,arrived,payload,basis["domain"],
                    basis["proof"],basis["proof_revision"]))
    elif effect:
        # Side effects are booked against the domain that issued the attempt;
        # later calibration never migrates an obligation to another clock.
        db.execute("INSERT INTO undo_obligations VALUES(?,?,?,?,0,'pending',NULL,?)",
                   (effect,attempt,arrived,arrived,basis["domain"]))
    return result(status, attempt=attempt, compensation=effect if not eligible else None,
                  probe_result=probe_result,
                  proof=basis["proof"] if eligible else None)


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
