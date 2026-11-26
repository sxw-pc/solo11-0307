"""Integer deadline allocation on a tree of call envelopes."""
from .domain import Invalid, identity, integer, object_list, result, row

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
"""


def envelope(db, call):
    return row(db, "SELECT * FROM envelopes WHERE call=?", identity(call))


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
    )""", call, call, call)["at"]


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
    reclaimed = row(db, """SELECT COALESCE(SUM(MAX(0,deadline-released_at)),0) FROM envelopes
                            WHERE parent=? AND released_at IS NOT NULL""", parent)[0]
    available = max(0, min(basis["deadline"] - at,
                           basis["grant_ms"] - reserved + reclaimed) - basis["retained"])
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
    if row(db, "SELECT 1 FROM envelopes WHERE parent=? AND released_at IS NULL AND deadline>?",
           call, at) or row(db, "SELECT 1 FROM attempts WHERE call=? AND state='running'", call):
        return result("work_still_live", call=call)
    db.execute("UPDATE envelopes SET released_at=? WHERE call=?", (at, call))
    return result("released", call=call, reclaimed_ms=max(0, basis["deadline"] - at))
