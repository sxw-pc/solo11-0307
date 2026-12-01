"""Bind caller-visible commitments to a frozen contract and effect ledger."""
import json

from .domain import Invalid, identity, integer, result, row
from .plan import envelope
from .race import ROLES
from .store import encode

SCHEMA = """
CREATE TABLE IF NOT EXISTS outcome_contracts(
    root TEXT PRIMARY KEY REFERENCES envelopes(call), declared INTEGER NOT NULL,
    mandatory TEXT NOT NULL, optional TEXT NOT NULL, quorum INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS role_contracts(
    root TEXT PRIMARY KEY REFERENCES outcome_contracts(root),
    roles TEXT NOT NULL, allow_stale INTEGER NOT NULL, max_staleness INTEGER NOT NULL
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


def role_map(roles):
    """Map each mandatory call to exactly one semantic read role."""
    if not isinstance(roles, dict) or not roles or len(roles) > len(ROLES):
        raise Invalid(f"roles must map 1..{len(ROLES)} mandatory calls to semantic roles")
    mapped, assigned = set(), set()
    for call, role in roles.items():
        identity(call)
        if role not in ROLES:
            raise Invalid(f"role must be one of {ROLES}")
        if call in mapped or role in assigned:
            raise Invalid("role and call entries must be unique")
        mapped.add(call)
        assigned.add(role)
    return {call: roles[call] for call in sorted(roles)}


def declare(db, root, at, mandatory, optional, quorum, roles=None, allow_stale=False,
            max_staleness=0):
    integer(at,"at")
    mandatory, optional = call_list(mandatory), call_list(optional)
    integer(quorum,"quorum",0,len(optional))
    requested = set(mandatory + optional)
    if not requested or set(mandatory) & set(optional) or root in requested:
        raise Invalid("contract needs disjoint nonempty descendant scope")
    if roles is not None:
        roles = role_map(roles)
        if set(roles) != set(mandatory):
            raise Invalid("roles must cover exactly the mandatory calls")
    if allow_stale:
        if roles is None:
            raise Invalid("bounded-stale reads require a role contract")
        integer(max_staleness, "max_staleness", 1)
    elif max_staleness:
        raise Invalid("max_staleness requires allow_stale")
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
    if roles is not None:
        db.execute("INSERT INTO role_contracts VALUES(?,?,?,?)",
                   (root, encode(roles), 1 if allow_stale else 0, max_staleness))
    return result("contract_declared",root=root,mandatory=mandatory,optional=optional,quorum=quorum,
                  roles=roles, allow_stale=allow_stale, max_staleness=max_staleness)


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
    for work in db.execute(SCOPE + """SELECT a.* FROM attempts a JOIN winners w ON w.attempt=a.attempt
        JOIN scope s ON s.call=a.call WHERE a.effect IS NOT NULL AND a.arrived<=?""",(root,at)):
        if work["attempt"] not in selected:
            db.execute("INSERT OR IGNORE INTO undo_obligations VALUES(?,?,?,?,0,'pending',NULL)",
                       (work["effect"],work["attempt"],at,at))


def seal(db, root, at):
    identity(root)
    integer(at,"at")
    old = row(db,"SELECT * FROM commitments WHERE root=?",root)
    if old:
        return result("already_committed",root=root,verdict=old["verdict"],evidence=json.loads(old["evidence"]))
    basis = row(db,"SELECT * FROM outcome_contracts WHERE root=?",root)
    if not basis or at < basis["declared"]:
        return result("commitment_unavailable",root=root)
    proposal = row(db,"SELECT * FROM outcome_proposals WHERE root=?",root)
    if proposal is None:
        candidate = propose(db,root,at,basis)
        if candidate["status"] != "proposal_frozen":
            return candidate
        proposal = row(db,"SELECT * FROM outcome_proposals WHERE root=?",root)
    if at < proposal["chosen"]:
        return result("commitment_stale",root=root)
    evidence = json.loads(proposal["evidence"])
    selected = {winner["attempt"] for winner in evidence["accepted"].values() if winner}
    retire_unused(db,root,selected,at)
    unsettled, deferred = terminal_evidence(db,root,at,selected)
    if unsettled or deferred:
        return result("settlement_pending",root=root,attempts=unsettled,effects=deferred)
    verdict = proposal["verdict"]
    db.execute("INSERT INTO commitments VALUES(?,?,?,?)",(root,at,verdict,proposal["evidence"]))
    return result(verdict,root=root,evidence=evidence)


def role_candidates(db, calls):
    """All attested backup candidates reachable through the contract's calls."""
    found = {}
    for cand in db.execute("""SELECT c.* FROM attested_candidates c
                              JOIN attempts a ON a.attempt=c.attempt
                              WHERE c.call IN (%s)""" % ",".join("?" for _ in calls),
                           calls):
        found[cand["attempt"]] = dict(cand)
    return found


def coherent_sets(by_role):
    """Group candidates into sets covering every role under one deployment domain.

    A set is coherent only when every role presents the same deployment
    identity *and* the same attested snapshot epoch. Equal service-local
    version numbers never collapse two deployments into one.
    """
    keys = None
    for role, candidates in by_role.items():
        role_keys = {(c["deployment"], c["snapshot_epoch"]) for c in candidates}
        keys = role_keys if keys is None else (keys & role_keys)
    sets = {}
    for key in sorted(keys or ()):
        deployment, epoch = key
        members = {}
        for role, candidates in by_role.items():
            pool = [c for c in candidates
                    if c["deployment"] == deployment and c["snapshot_epoch"] == epoch]
            # The newest credential within the coherent deployment wins its role.
            members[role] = max(pool, key=lambda c: (c["attested_at"], c["attempt"]))
        sets[key] = members
    return sets


def pick_bundle(db, role_rows, at, allow_stale, max_staleness):
    """Choose a complete deployment bundle, honoring the freshness authorization."""
    by_role = {}
    for call, assigned_role in role_rows.items():
        # A credential is admitted only into the slot whose semantic role it was
        # attested for; a backup for one role can never impersonate another.
        candidates = [c for c in role_candidates(db, [call]).values()
                      if c["role"] == assigned_role]
        by_role.setdefault(assigned_role, []).extend(candidates)
    covered = {role for role, pool in by_role.items() if pool}
    missing = sorted(set(role_rows.values()) - covered)
    coherent = coherent_sets(by_role)
    live = {key: members for key, members in coherent.items()
            if all(c["tier"] == "live" and c["fresh_until"] > at for c in members.values())}
    if live:
        return max(live.items(), key=lambda item: item[0]), "live", missing
    if allow_stale:
        cached = {key: members for key, members in coherent.items()
                  if all(c["tier"] == "cache" and c["fresh_until"] > at
                         and at - c["attested_at"] <= max_staleness for c in members.values())}
        if cached:
            return max(cached.items(), key=lambda item: item[0]), "cache", missing
    return None, None, missing


def role_proposal(db, root, at, basis, request, role_basis):
    roles = json.loads(role_basis["roles"])
    allow_stale = bool(role_basis["allow_stale"])
    max_staleness = role_basis["max_staleness"]
    optional = json.loads(basis["optional"])
    winners = {call: row(db,"SELECT * FROM winners WHERE call=? AND selected_at<=?",call,at)
               for call in optional}
    # The optional quorum is a fixed part of the caller contract and can never
    # be silently lowered to make a degraded bundle succeed.
    if sum(winners[call] is not None for call in optional) < basis["quorum"]:
        if at < request["deadline"]:
            return result("awaiting_outcome", root=root)
        return freeze_rejection(db, root, at, "optional_quorum_unmet")
    chosen, tier, missing = pick_bundle(db, roles, at, allow_stale, max_staleness)
    if chosen is None:
        if at < request["deadline"]:
            return result("awaiting_outcome", root=root, missing_roles=missing)
        return freeze_rejection(db, root, at, "no_coherent_deployment", missing_roles=missing)
    (deployment, epoch), members = chosen
    accepted = {}
    bundle = {}
    for call, role in roles.items():
        candidate = members[role]
        winner = row(db, "SELECT * FROM winners WHERE call=? AND selected_at<=?", call, at)
        accepted[call] = dict(winner) if winner else {}
        bundle[role] = {
            "call": call, "attempt": candidate["attempt"], "deployment": deployment,
            "snapshot_epoch": epoch, "tier": tier, "service_version": candidate["service_version"],
            "attested_at": candidate["attested_at"], "fresh_until": candidate["fresh_until"],
            "authority": candidate["authority"]}
    degraded = tier == "cache"
    evidence = {"accepted": accepted, "missing": [], "quorum": basis["quorum"],
                "mode": "role_coherent", "roles": roles,
                "bundle": {"deployment": deployment, "snapshot_epoch": epoch, "tier": tier,
                           "degraded": degraded, "freshness_authorized": allow_stale,
                           "max_staleness": max_staleness if degraded else None,
                           "roles": bundle}}
    verdict = "stale_bundle_committed" if degraded else "outcome_committed"
    db.execute("INSERT INTO outcome_proposals VALUES(?,?,?,?)", (root, at, verdict, encode(evidence)))
    return result("proposal_frozen", root=root)


def freeze_rejection(db, root, at, reason, **details):
    evidence = {"accepted": {}, "missing": [], "quorum": None, "mode": "role_coherent",
                "rejection": reason, **details}
    db.execute("INSERT INTO outcome_proposals VALUES(?,?,?,?)",
               (root, at, "deadline_rejected", encode(evidence)))
    return result("proposal_frozen", root=root)


def propose(db, root, at, basis):
    if row(db,SCOPE + "SELECT 1 FROM envelopes JOIN scope USING(call) WHERE MAX(starts,COALESCE(released_at,0))>?",root,at):
        return result("commitment_stale",root=root)
    if row(db,SCOPE + "SELECT 1 FROM attempts JOIN scope USING(call) WHERE MAX(started,COALESCE(arrived,0))>?",
           root,at):
        return result("commitment_stale",root=root)
    request = envelope(db,root)
    role_basis = row(db,"SELECT * FROM role_contracts WHERE root=?",root)
    if role_basis is not None:
        return role_proposal(db,root,at,basis,request,role_basis)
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


def authorize_write(db, root, at):
    """A sealed degraded read bundle never grants a current-deployment write."""
    identity(root)
    integer(at, "at")
    committed = row(db,"SELECT * FROM commitments WHERE root=?", root)
    if committed is None:
        return result("write_unavailable", root=root, reason="not_committed")
    if at < committed["sealed"]:
        return result("commitment_stale", root=root)
    evidence = json.loads(committed["evidence"])
    bundle = evidence.get("bundle")
    if bundle is None:
        # Legacy contracts carry no deployment attestation and cannot vouch for
        # any write against the current deployment either.
        return result("write_denied", root=root, reason="attestation_required")
    if bundle["degraded"]:
        return result("write_denied", root=root, reason="stale_bundle_read_only",
                      deployment=bundle["deployment"], snapshot_epoch=bundle["snapshot_epoch"])
    return result("write_authorized", root=root, deployment=bundle["deployment"],
                  snapshot_epoch=bundle["snapshot_epoch"])
