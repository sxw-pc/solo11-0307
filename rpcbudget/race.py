"""Hedge admission, first eligible winner, and effect compensation."""
import hmac

from . import circuit, plan
from .domain import Invalid, boolean, identity, integer, pick, result, row
from .store import encode

# A coherent read bundle can only be assembled from these declared semantic roles.
ROLES = ("config", "cert")
# ``live`` candidates come from the current deployment, ``cache`` from an
# authorized bounded-stale cache. They are never interchangeable.
TIERS = ("live", "cache")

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
CREATE TABLE IF NOT EXISTS attestation_authorities(
    authority TEXT PRIMARY KEY, enrolled INTEGER NOT NULL, secret TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attested_candidates(
    attempt TEXT PRIMARY KEY REFERENCES attempts(attempt),
    call TEXT NOT NULL, role TEXT NOT NULL, tier TEXT NOT NULL,
    deployment TEXT NOT NULL, snapshot_epoch INTEGER NOT NULL,
    service_version TEXT NOT NULL, attested_at INTEGER NOT NULL,
    fresh_until INTEGER NOT NULL, authority TEXT NOT NULL
        REFERENCES attestation_authorities(authority)
);
"""


def mint_credential(secret, authority, *, call, attempt, role, tier, deployment,
                    snapshot_epoch, service_version, attested_at, fresh_until):
    """Synthesize a trusted deployment credential without contacting any service.

    The signature covers the deployment domain, the common snapshot epoch and
    the freshness window, and binds the credential to one race attempt so it
    cannot be replayed onto another call.
    """
    identity(authority)
    identity(secret)
    body = {"attested_at": integer(attested_at, "attested_at"),
            "attempt": identity(attempt),
            "authority": authority,
            "call": identity(call),
            "deployment": identity(deployment),
            "fresh_until": integer(fresh_until, "fresh_until", attested_at + 1),
            "role": pick(role, "role", ROLES),
            "service_version": identity(service_version),
            "snapshot_epoch": integer(snapshot_epoch, "snapshot_epoch"),
            "tier": pick(tier, "tier", TIERS)}
    if not isinstance(secret, str):
        raise Invalid("authority secret must be a string")
    mac = hmac.new(secret.encode("utf-8"), encode(body).encode("utf-8"), "sha256")
    return {"body": body, "signature": mac.hexdigest()}


def enroll_authority(db, authority, at, secret):
    """Register the synthetic authority whose credentials candidates may present."""
    identity(authority)
    identity(secret)
    integer(at, "at")
    if row(db, "SELECT 1 FROM attestation_authorities WHERE authority=?", authority):
        raise Invalid("attestation authority already enrolled")
    db.execute("INSERT INTO attestation_authorities VALUES(?,?,?)", (authority, at, secret))
    return result("authority_enrolled", authority=authority, at=at)


def verify_attestation(db, attestation, call, attempt, arrived):
    """Validate a deployment credential; return an outcome status and parsed body.

    Structural failures are malformed input. Trust failures are business
    denials so the underlying success attempt still settles through the race.
    """
    if not isinstance(attestation, dict) or set(attestation) != {"body", "signature"}:
        raise Invalid("attestation requires body and signature")
    body = attestation["body"]
    if not isinstance(body, dict):
        raise Invalid("attestation body must be an object")
    required = {"call", "attempt", "role", "tier", "deployment", "snapshot_epoch",
                "service_version", "attested_at", "fresh_until", "authority"}
    if set(body) != required:
        raise Invalid("attestation body fields are " + ", ".join(sorted(required)))
    try:
        identity(body["call"])
        identity(body["attempt"])
        identity(body["deployment"])
        identity(body["service_version"])
        identity(body["authority"])
        pick(body["role"], "role", ROLES)
        pick(body["tier"], "tier", TIERS)
        integer(body["attested_at"], "attested_at")
        integer(body["snapshot_epoch"], "snapshot_epoch")
        integer(body["fresh_until"], "fresh_until", body["attested_at"] + 1)
    except Invalid as error:
        raise Invalid(f"attestation body: {error}") from error
    if not isinstance(attestation["signature"], str):
        raise Invalid("attestation signature must be a string")
    if body["call"] != call or body["attempt"] != attempt:
        return result("attestation_rejected", reason="credential_bound_elsewhere"), body
    if body["attested_at"] > arrived:
        return result("attestation_rejected", reason="attestation_from_future"), body
    trust = row(db, "SELECT * FROM attestation_authorities WHERE authority=?", body["authority"])
    if trust is None:
        return result("attestation_rejected", reason="unknown_authority"), body
    expected = mint_credential(trust["secret"], trust["authority"], call=body["call"],
                               attempt=body["attempt"], role=body["role"], tier=body["tier"],
                               deployment=body["deployment"], snapshot_epoch=body["snapshot_epoch"],
                               service_version=body["service_version"],
                               attested_at=body["attested_at"], fresh_until=body["fresh_until"])
    if not hmac.compare_digest(attestation["signature"], expected["signature"]):
        return result("attestation_rejected", reason="signature_mismatch"), body
    return result("attestation_registered"), body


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
    return result("attempt_started", attempt=attempt, deadline=basis["deadline"], probe=probe)


def finish(db, attempt, finished, arrived, outcome, payload=None, effect=None, attestation=None):
    identity(attempt)
    integer(finished,"finished")
    integer(arrived,"arrived",finished)
    pick(outcome,"outcome",("success","error","timeout","cancelled"))
    if outcome == "success":
        identity(payload)
    elif payload is not None:
        raise Invalid("only a success can carry a payload")
    if attestation is not None and outcome != "success":
        raise Invalid("only a success can carry an attestation")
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
        db.execute("INSERT INTO winners VALUES(?,?,?,?)", (work["call"],attempt,arrived,payload))
    elif effect:
        db.execute("INSERT INTO undo_obligations VALUES(?,?,?,?,0,'pending',NULL)",
                   (effect,attempt,arrived,arrived))
    attested = None
    attestation_reason = None
    # Every successful, well-trusted credential is a backup candidate for its
    # role -- including losers and late replies -- so a coherent stale bundle
    # can still be assembled after the primary winner's deployment moves on.
    if outcome == "success" and attestation is not None:
        verdict, body = verify_attestation(db, attestation, work["call"], attempt, arrived)
        attested = verdict["status"]
        if attested == "attestation_registered":
            if row(db, "SELECT 1 FROM attested_candidates WHERE attempt=?", attempt):
                attested, attestation_reason = "attestation_rejected", "candidate_already_registered"
            else:
                db.execute("""INSERT INTO attested_candidates VALUES(?,?,?,?,?,?,?,?,?,?)""",
                           (attempt, body["call"], body["role"], body["tier"], body["deployment"],
                            body["snapshot_epoch"], body["service_version"], body["attested_at"],
                            body["fresh_until"], body["authority"]))
        else:
            attestation_reason = verdict["reason"]
    return result(status, attempt=attempt, compensation=effect if not eligible else None,
                  probe_result=probe_result, attestation=attested,
                  attestation_reason=attestation_reason)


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
