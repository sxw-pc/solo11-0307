"""Bind caller-visible commitments to a frozen contract and effect ledger."""
import json

from .domain import Invalid, identity, integer, result, row
from .plan import envelope
from .store import encode

SCHEMA = """
CREATE TABLE IF NOT EXISTS outcome_contracts(
    root TEXT PRIMARY KEY REFERENCES envelopes(call), declared INTEGER NOT NULL,
    mandatory TEXT NOT NULL, optional TEXT NOT NULL, quorum INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS outcome_proposals(
    root TEXT PRIMARY KEY REFERENCES outcome_contracts(root), chosen INTEGER NOT NULL,
    verdict TEXT NOT NULL, evidence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS commitments(
    root TEXT PRIMARY KEY REFERENCES outcome_contracts(root), sealed INTEGER NOT NULL,
    verdict TEXT NOT NULL, evidence TEXT NOT NULL
);
"""


SCOPE = """WITH RECURSIVE scope(call) AS (
    SELECT call FROM envelopes WHERE call=? UNION ALL
    SELECT e.call FROM envelopes e JOIN scope s ON e.parent=s.call
) """


def descendants(db, root):
    return {r["call"] for r in db.execute(SCOPE + "SELECT call FROM scope", (root,))}


def call_list(value):
    if not isinstance(value,list) or len(value) > 128:
        raise Invalid("call set must be a list with at most 128 entries")
    values = [identity(x) for x in value]
    if len(set(values)) != len(values):
        raise Invalid("duplicate contract call")
    return sorted(values)


def declare(db, root, at, mandatory, optional, quorum):
    integer(at,"at")
    mandatory, optional = call_list(mandatory), call_list(optional)
    integer(quorum,"quorum",0,len(optional))
    requested = set(mandatory + optional)
    if not requested or set(mandatory) & set(optional) or root in requested:
        raise Invalid("contract needs disjoint nonempty descendant scope")
    scope = envelope(db,root)
    if not scope or scope["parent"] is not None or not scope["starts"] <= at < scope["deadline"]:
        return result("contract_unavailable",root=root)
    if row(db,"SELECT 1 FROM outcome_contracts WHERE root=?",root):
        return result("contract_frozen",root=root)
    if not requested <= descendants(db,root):
        return result("contract_outside_lineage",root=root)
    marks = ','.join('?' for _ in requested)
    if row(db,f"SELECT 1 FROM envelopes WHERE call IN ({marks}) AND starts>?",*sorted(requested),at):
        return result("contract_stale",root=root)
    db.execute("INSERT INTO outcome_contracts VALUES(?,?,?,?,?)",
               (root,at,encode(mandatory),encode(optional),quorum))
    return result("contract_declared",root=root,mandatory=mandatory,optional=optional,quorum=quorum)


def terminal_evidence(db, root, at, selected):
    attempts = db.execute(SCOPE + "SELECT a.* FROM attempts a JOIN scope USING(call) ORDER BY attempt",(root,))
    unsettled, deferred = [], []
    for attempt in attempts:
        if attempt["state"] == "running" or (attempt["arrived"] or 0) > at:
            unsettled.append(attempt["attempt"])
        elif attempt["effect"] and attempt["attempt"] not in selected:
            undo = row(db,"SELECT * FROM undo_obligations WHERE effect=?",attempt["effect"])
            if undo is None or undo["state"] != "confirmed" or undo["checkpoint"] > at:
                deferred.append(attempt["effect"])
    return unsettled, deferred


def retire_unused(db, root, selected, at):
    """A per-call winner can still be outside the caller's final accepted outcome."""
    for work in db.execute(SCOPE + """SELECT a.*, e.domain AS domain FROM attempts a
        JOIN winners w ON w.attempt=a.attempt
        JOIN scope s ON s.call=a.call JOIN envelopes e ON e.call=a.call
        WHERE a.effect IS NOT NULL AND a.arrived<=?""",(root,at)):
        if work["attempt"] not in selected:
            db.execute("INSERT OR IGNORE INTO undo_obligations VALUES(?,?,?,?,0,'pending',NULL,?)",
                       (work["effect"],work["attempt"],at,at,work["domain"]))


def seal(db, root, at):
    identity(root)
    integer(at,"at")
    old = row(db,"SELECT * FROM commitments WHERE root=?",root)
    if old:
        return result("already_committed",root=root,verdict=old["verdict"],evidence=json.loads(old["evidence"]))
    basis = row(db,"SELECT * FROM outcome_contracts WHERE root=?",root)
    if not basis or at < basis["declared"]:
        return result("commitment_unavailable",root=root)
    from .race import clock_seal_check
    conflict = clock_seal_check(db, root, at)
    if conflict is not None:
        return conflict
    proposal = row(db,"SELECT * FROM outcome_proposals WHERE root=?",root)
    if proposal is None:
        candidate = propose(db,root,at,basis)
        if candidate["status"] != "proposal_frozen":
            return candidate
        proposal = row(db,"SELECT * FROM outcome_proposals WHERE root=?",root)
    if at < proposal["chosen"]:
        return result("commitment_stale",root=root)
    evidence = json.loads(proposal["evidence"])
    selected = {winner["attempt"] for winner in evidence["accepted"].values()}
    retire_unused(db,root,selected,at)
    unsettled, deferred = terminal_evidence(db,root,at,selected)
    if unsettled or deferred:
        return result("settlement_pending",root=root,attempts=unsettled,effects=deferred)
    verdict = proposal["verdict"]
    db.execute("INSERT INTO commitments VALUES(?,?,?,?)",(root,at,verdict,proposal["evidence"]))
    return result(verdict,root=root,evidence=evidence)


def propose(db, root, at, basis):
    if row(db,SCOPE + "SELECT 1 FROM envelopes JOIN scope USING(call) WHERE MAX(starts,COALESCE(released_at,0))>?",root,at):
        return result("commitment_stale",root=root)
    if row(db,SCOPE + "SELECT 1 FROM attempts JOIN scope USING(call) WHERE MAX(started,COALESCE(arrived,0))>?",
           root,at):
        return result("commitment_stale",root=root)
    request = envelope(db,root)
    mandatory = json.loads(basis["mandatory"])
    optional = json.loads(basis["optional"])
    winners = {call: row(db,"SELECT * FROM winners WHERE call=? AND selected_at<=?",call,at)
               for call in mandatory+optional}
    missing = [call for call in mandatory if not winners[call]]
    qualifies = not missing and sum(winners[call] is not None for call in optional) >= basis["quorum"]
    if not qualifies and at < request["deadline"]:
        return result("awaiting_outcome",root=root,missing=missing)
    accepted = {call: dict(winner) for call,winner in winners.items() if winner} if qualifies else {}
    verdict = "outcome_committed" if qualifies else "deadline_rejected"
    evidence = {"accepted":accepted,"missing":missing,"quorum":basis["quorum"]}
    db.execute("INSERT INTO outcome_proposals VALUES(?,?,?,?)",(root,at,verdict,encode(evidence)))
    return result("proposal_frozen",root=root)
