"""Integer deadline allocation on a tree of call envelopes."""
import json

from .domain import Invalid, identity, integer, object_list, pick, result, row
from .store import encode

SCHEMA = """
CREATE TABLE IF NOT EXISTS envelopes(
    call TEXT PRIMARY KEY, parent TEXT REFERENCES envelopes(call),
    service TEXT NOT NULL, starts INTEGER NOT NULL, deadline INTEGER NOT NULL,
    grant_ms INTEGER NOT NULL, retained INTEGER NOT NULL, released_at INTEGER,
    CHECK(deadline > starts AND grant_ms > 0 AND retained < grant_ms)
);
CREATE TABLE IF NOT EXISTS fanouts(
    fanout TEXT PRIMARY KEY, parent TEXT NOT NULL REFERENCES envelopes(call),
    at INTEGER NOT NULL, children TEXT NOT NULL, available_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS shortening_negotiations(
    negotiation TEXT PRIMARY KEY, call TEXT NOT NULL REFERENCES envelopes(call),
    at INTEGER NOT NULL, new_deadline INTEGER NOT NULL,
    required_parties TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','accepted')),
    accepted_at INTEGER
);
CREATE TABLE IF NOT EXISTS shortening_acceptances(
    negotiation TEXT NOT NULL REFERENCES shortening_negotiations(negotiation),
    party_kind TEXT NOT NULL CHECK(party_kind IN ('envelope','attempt')),
    party TEXT NOT NULL, at INTEGER NOT NULL,
    PRIMARY KEY(negotiation,party_kind,party)
);
CREATE TABLE IF NOT EXISTS shortenings(
    call TEXT PRIMARY KEY REFERENCES envelopes(call),
    negotiation TEXT NOT NULL REFERENCES shortening_negotiations(negotiation),
    old_deadline INTEGER NOT NULL, new_deadline INTEGER NOT NULL, accepted_at INTEGER NOT NULL
);
"""


def envelope(db, call):
    return row(db, "SELECT * FROM envelopes WHERE call=?", identity(call))


def effective_deadline(db, call):
    """Deadline actually in force for new work: the latest accepted shortening wins."""
    basis = envelope(db, call)
    if basis is None:
        return None
    cut = row(db, "SELECT new_deadline FROM shortenings WHERE call=?", call)
    return cut["new_deadline"] if cut else basis["deadline"]


def returned_tail(db, parent):
    """Milliseconds of future tail already back on the parent's account.

    An accepted shortening moves old_deadline-new_deadline immediately; a later
    release only adds whatever remains between the effective deadline and the
    release instant. The two channels never double-count the same milliseconds.
    """
    return row(db, """
        SELECT COALESCE(SUM(
            COALESCE(s.old_deadline, e.deadline) - COALESCE(s.new_deadline, e.deadline)
            + CASE WHEN e.released_at IS NOT NULL
                   THEN MAX(0, COALESCE(s.new_deadline, e.deadline) - e.released_at)
                   ELSE 0 END), 0) AS ms
        FROM envelopes e LEFT JOIN shortenings s ON s.call=e.call
        WHERE e.parent=?""", parent)["ms"]


def parent_balance(db, parent, at):
    """What the parent can still grant at time at, in account and on the wall clock."""
    basis = envelope(db, parent)
    if basis is None:
        return 0
    reserved = row(db, "SELECT COALESCE(SUM(grant_ms),0) FROM envelopes WHERE parent=?",
                   parent)[0]
    available = max(0, min(basis["deadline"] - at,
                           basis["grant_ms"] - reserved + returned_tail(db, parent))
                    - basis["retained"])
    return available


def root(db, call, service, starts, deadline, retained):
    identity(call)
    identity(service)
    integer(starts, "starts")
    integer(deadline, "deadline", starts + 1)
    integer(retained, "retained", 0, deadline - starts - 1)
    if envelope(db, call):
        raise Invalid(f"call {call} already exists")
    db.execute("INSERT INTO envelopes VALUES(?,NULL,?,?,?,?,?,NULL)",
               (call, service, starts, deadline, deadline - starts, retained))
    return result("root_open", call=call, deadline=deadline, spendable_ms=deadline-starts-retained)


def split_capacity(available, children):
    """Honor all minima, then distribute weighted integer surplus with caps."""
    grants = {c["call"]: c["minimum"] for c in children}
    remaining = available - sum(grants.values())
    if remaining < 0:
        return None
    while remaining:
        live = [c for c in children if grants[c["call"]] < c["cap"]]
        if not live:
            break
        total = sum(c["weight"] for c in live)
        # Remove saturated children before taking integer remainders. Redistributing
        # stranded capacity after rounding would bias the uncapped recipients.
        capped = [c for c in live if remaining*c["weight"] >= (c["cap"]-grants[c["call"]])*total]
        if capped:
            for child in capped:
                key = child["call"]
                remaining -= child["cap"]-grants[key]
                grants[key] = child["cap"]
            continue
        remainders = []
        allocated = 0
        for child in live:
            key = child["call"]
            whole, residue = divmod(remaining*child["weight"],total)
            grants[key] += whole
            allocated += whole
            remainders.append((-residue,key))
        for _,key in sorted(remainders)[:remaining-allocated]:
            grants[key] += 1
        break
    return grants


def checked_children(children):
    seen = set()
    for child in object_list(children, "children"):
        if set(child) != {"call", "service", "minimum", "cap", "weight", "retained"}:
            raise Invalid("child fields are call, service, minimum, cap, weight, retained")
        key = identity(child["call"])
        identity(child["service"])
        if key in seen:
            raise Invalid("duplicate child call")
        seen.add(key)
        minimum = integer(child["minimum"], "minimum", 1)
        integer(child["cap"], "cap", minimum)
        integer(child["weight"], "weight", 1, 10_000)
        integer(child["retained"], "retained", 0, minimum - 1)
    return children


def latest_activity(db, call):
    return row(db, """SELECT MAX(at) AS at FROM (
        SELECT at FROM fanouts WHERE parent=?
        UNION ALL SELECT released_at FROM envelopes WHERE parent=?
        UNION ALL SELECT MAX(started,COALESCE(arrived,started)) FROM attempts WHERE call=?
        UNION ALL SELECT at FROM shortening_negotiations WHERE call=?
        UNION ALL SELECT accepted_at FROM shortening_negotiations WHERE call=?
        UNION ALL SELECT n.at FROM shortening_negotiations n
            JOIN shortening_acceptances a ON a.negotiation=n.negotiation WHERE n.call=?
        UNION ALL SELECT a.at FROM shortening_negotiations n
            JOIN shortening_acceptances a ON a.negotiation=n.negotiation WHERE n.call=?
    )""", call, call, call, call, call, call, call)["at"]


def split(db, fanout, parent, at, children):
    from .race import sealed_lineage
    from .store import encode

    identity(fanout)
    integer(at, "at")
    checked_children(children)
    if row(db, "SELECT 1 FROM fanouts WHERE fanout=?", fanout):
        raise Invalid("fanout already allocated")
    if any(envelope(db, c["call"]) for c in children):
        raise Invalid("child call already exists")
    basis = envelope(db, parent)
    if basis is None or basis["released_at"] is not None:
        return result("parent_unavailable", parent=parent)
    if at < max(basis["starts"], latest_activity(db, parent) or 0):
        return result("stale_split", parent=parent)
    if row(db, "SELECT 1 FROM winners WHERE call=?", parent) or sealed_lineage(db,parent):
        return result("parent_decided", parent=parent)
    reserved = row(db, "SELECT COALESCE(SUM(grant_ms),0) FROM envelopes WHERE parent=?",
                   parent)[0]
    available = max(0, min(basis["deadline"] - at,
                           basis["grant_ms"] - reserved + returned_tail(db, parent))
                    - basis["retained"])
    grants = split_capacity(available, children)
    if grants is None:
        return result("minima_unfunded", parent=parent, available_ms=available,
                      required_ms=sum(c["minimum"] for c in children))
    allocations = []
    for child in sorted(children, key=lambda c: c["call"]):
        call = child["call"]
        size = grants[call]
        db.execute("INSERT INTO envelopes VALUES(?,?,?,?,?,?,?,NULL)",
                   (call, parent, child["service"], at, at + size, size, child["retained"]))
        allocations.append({"call": call, "millis": size, "deadline": at + size})
    db.execute("INSERT INTO fanouts VALUES(?,?,?,?,?)", (fanout,parent,at,encode(grants),available))
    return result("fanout_allocated", fanout=fanout, allocations=allocations,
                  unallocated_ms=available - sum(grants.values()))


def release(db, call, at):
    integer(at, "at")
    basis = envelope(db, call)
    if basis is None or basis["parent"] is None:
        return result("not_releasable", call=call)
    if basis["released_at"] is not None:
        return result("already_released", call=call, at=basis["released_at"])
    lineage_time = latest_activity(db, basis["parent"]) or 0
    if at < max(basis["starts"], latest_activity(db, call) or 0, lineage_time):
        return result("stale_release", call=call)
    if row(db, """SELECT 1 FROM envelopes e WHERE e.parent=? AND e.released_at IS NULL
                  AND COALESCE((SELECT s.new_deadline FROM shortenings s WHERE s.call=e.call),
                               e.deadline)>?""",
           call, at) or row(db, "SELECT 1 FROM attempts WHERE call=? AND state='running'", call):
        return result("work_still_live", call=call)
    db.execute("UPDATE envelopes SET released_at=? WHERE call=?", (at, call))
    return result("released", call=call,
                  reclaimed_ms=max(0, effective_deadline(db, call) - at))


def descendant_scope(db, call):
    """All descendant envelopes, including call itself, nearest ancestors first."""
    rows = db.execute("""WITH RECURSIVE scope(call,parent) AS (
        SELECT call,parent FROM envelopes WHERE call=?
        UNION ALL SELECT e.call,e.parent FROM envelopes e JOIN scope s ON e.parent=s.call
    ) SELECT * FROM scope""", (call,)).fetchall()
    return [r["call"] for r in rows]


def affected_envelopes(db, call, new_deadline):
    """Live envelopes whose current commitment runs past the shortened tail."""
    affected = []
    for member in descendant_scope(db, call):
        basis = envelope(db, member)
        if basis["released_at"] is None and effective_deadline(db, member) > new_deadline:
            affected.append(member)
    return affected


def offered_attempts(db, affected):
    """In-flight attempts inside the affected scope may accept a term rebind.

    Their consent is per-attempt evidence, not a gate on the envelope-level return:
    an attempt that stays silent keeps its original commitment on record.
    """
    offers = []
    for member in affected:
        for work in db.execute(
                "SELECT attempt FROM attempts WHERE call=? AND state='running'", (member,)):
            offers.append(work["attempt"])
    return sorted(offers)


def negotiate(db, negotiation, call, at, new_deadline):
    """Open a cooperative shortening: no budget moves until every envelope accepts."""
    identity(negotiation)
    identity(call)
    integer(at, "at")
    integer(new_deadline, "new_deadline")
    from .race import sealed_lineage

    basis = envelope(db, call)
    if basis is None or basis["parent"] is None:
        return result("not_negotiable", call=call)
    if basis["released_at"] is not None:
        return result("envelope_released", call=call)
    if row(db, "SELECT 1 FROM shortenings WHERE call=?", call):
        return result("shortening_already_accepted", call=call)
    if row(db, "SELECT 1 FROM shortening_negotiations WHERE call=? AND state='pending'", call):
        return result("negotiation_pending", call=call)
    if row(db, "SELECT 1 FROM winners WHERE call=?", call) or sealed_lineage(db, call):
        return result("parent_decided", call=call)
    if at < max(basis["starts"], latest_activity(db, call) or 0):
        return result("negotiation_stale", call=call)
    current = effective_deadline(db, call)
    if not at < new_deadline < current:
        return result("tail_not_future", call=call,
                      at=at, effective_deadline=current, requested_deadline=new_deadline)
    affected = affected_envelopes(db, call, new_deadline)
    offers = offered_attempts(db, affected)
    required = [("envelope", member) for member in affected]
    db.execute("INSERT INTO shortening_negotiations VALUES(?,?,?,?,?,'pending',NULL)",
               (negotiation, call, at, new_deadline,
                encode({"required": required, "offers": offers})))
    return result("shortening_proposed", negotiation=negotiation, call=call,
                  new_deadline=new_deadline,
                  required_parties=[{"kind": kind, "party": party} for kind, party in required],
                  offered_attempts=offers)


def finalize_shortening(db, talk, at):
    """Re-verify every envelope commitment, then move only the future tail."""
    call = talk["call"]
    new_deadline = talk["new_deadline"]
    terms = json.loads(talk["required_parties"])
    required, offers = [tuple(p) for p in terms["required"]], terms["offers"]
    basis = envelope(db, call)
    if basis["released_at"] is not None or row(db, "SELECT 1 FROM shortenings WHERE call=?", call):
        return result("envelope_unavailable", call=call)
    # The promised finish must still lie in the future: the consumed window stays on the books.
    if at >= new_deadline:
        return result("tail_not_future", call=call, at=at, requested_deadline=new_deadline)
    for _, party in required:
        member = envelope(db, party)
        if member is None or member["released_at"] is not None:
            return result("acceptor_gone", party=party)
    accepting_attempts = {r["party"] for r in db.execute(
        "SELECT party FROM shortening_acceptances WHERE negotiation=? AND party_kind='attempt'",
        (talk["negotiation"],))}
    unknown = accepting_attempts - set(offers)
    if unknown:
        return result("party_not_required", negotiation=talk["negotiation"], party=next(iter(unknown)))
    affected = [member for member in descendant_scope(db, call)
                if envelope(db, member)["released_at"] is None
                and effective_deadline(db, member) > new_deadline]
    reclaimed = 0
    for member in affected:
        old = effective_deadline(db, member)
        reclaimed += old - new_deadline
        db.execute("INSERT INTO shortenings VALUES(?,?,?,?,?)",
                   (member, talk["negotiation"], old, new_deadline, at))
    # Only attempts that explicitly accepted are rebound; silent in-flight attempts
    # keep their original term and are fenced by the envelope's effective deadline.
    for attempt in accepting_attempts:
        work = row(db, "SELECT state FROM attempts WHERE attempt=?", attempt)
        if work is not None and work["state"] == "running":
            db.execute("UPDATE attempt_terms SET deadline=? WHERE attempt=?",
                       (new_deadline, attempt))
    db.execute("UPDATE shortening_negotiations SET state='accepted',accepted_at=? WHERE negotiation=?",
               (at, talk["negotiation"]))
    return result("shortening_accepted", negotiation=talk["negotiation"], call=call,
                  new_deadline=new_deadline, affected=affected,
                  rebound_attempts=sorted(accepting_attempts),
                  reclaimed_ms=reclaimed, parent_balance_ms=parent_balance(db, basis["parent"], at))


def accept_shortening(db, negotiation, party_kind, party, at):
    """Record one explicit acceptance; a prediction, timeout or deadline edit is not consent."""
    identity(negotiation)
    pick(party_kind, "party_kind", ("envelope", "attempt"))
    identity(party)
    integer(at, "at")
    talk = row(db, "SELECT * FROM shortening_negotiations WHERE negotiation=?", negotiation)
    if talk is None:
        return result("negotiation_unknown", negotiation=negotiation)
    if talk["state"] == "accepted":
        return result("negotiation_closed", negotiation=negotiation)
    terms = json.loads(talk["required_parties"])
    required = [tuple(item) for item in terms["required"]]
    offers = terms["offers"]
    if party_kind == "envelope":
        if (party_kind, party) not in required:
            return result("party_not_required", negotiation=negotiation, party=party)
    elif party not in offers:
        return result("party_not_required", negotiation=negotiation, party=party)
    if at < talk["at"]:
        return result("acceptance_stale", negotiation=negotiation)
    if party_kind == "attempt":
        work = row(db, "SELECT * FROM attempts WHERE attempt=?", party)
        if work is None or work["state"] != "running":
            return result("acceptor_gone", party=party)
    if row(db, "SELECT 1 FROM shortening_acceptances WHERE negotiation=? AND party_kind=? AND party=?",
           negotiation, party_kind, party):
        return result("acceptance_duplicate", negotiation=negotiation, party=party)
    db.execute("INSERT INTO shortening_acceptances VALUES(?,?,?,?)",
               (negotiation, party_kind, party, at))
    if party_kind == "attempt":
        return result("acceptance_recorded", negotiation=negotiation, party=party,
                      kind="attempt")
    given = {r["party"] for r in db.execute(
        "SELECT party FROM shortening_acceptances WHERE negotiation=? AND party_kind='envelope'",
        (negotiation,))}
    outstanding = [p for _, p in required if p not in given]
    if outstanding:
        return result("acceptance_recorded", negotiation=negotiation, party=party,
                      outstanding=[{"kind": "envelope", "party": p} for p in outstanding])
    return finalize_shortening(db, talk, at)
