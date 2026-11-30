"""Integer deadline allocation on a tree of call envelopes.

Cross-domain fanouts carry a clock proof: synthetic calibration evidence that
bounds the offset variables of at most three logical clock domains with at most
four integer difference constraints. Readings from different domains are never
subtracted directly; every cross-domain judgement goes through the offset
bounds derived for the proof that the envelope was issued under.
"""
import json

from .domain import Invalid, identity, integer, object_list, result, row
from .store import encode

MAX_DOMAINS = 3
MAX_CONSTRAINTS = 4
MAX_CROSS_LAYERS = 1
BOUND_LIMIT = 10**9

SCHEMA = """
CREATE TABLE IF NOT EXISTS clock_domains(
    domain TEXT PRIMARY KEY, rooted INTEGER NOT NULL CHECK(rooted IN (0,1))
);
CREATE TABLE IF NOT EXISTS clock_proofs(
    proof TEXT PRIMARY KEY, revision INTEGER NOT NULL,
    valid_from INTEGER NOT NULL, valid_to INTEGER NOT NULL,
    domains TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clock_constraints(
    proof TEXT NOT NULL, seq INTEGER NOT NULL,
    a TEXT NOT NULL, b TEXT NOT NULL, lo INTEGER NOT NULL, hi INTEGER NOT NULL,
    PRIMARY KEY(proof, seq)
);
CREATE TABLE IF NOT EXISTS clock_bounds(
    proof TEXT NOT NULL, revision INTEGER NOT NULL,
    a TEXT NOT NULL, b TEXT NOT NULL, lo INTEGER, hi INTEGER,
    PRIMARY KEY(proof, revision, a, b)
);
CREATE TABLE IF NOT EXISTS network_bounds(
    proof TEXT NOT NULL, src_domain TEXT NOT NULL, dst_domain TEXT NOT NULL,
    bound_ms INTEGER NOT NULL, PRIMARY KEY(proof, src_domain, dst_domain)
);
CREATE TABLE IF NOT EXISTS envelopes(
    call TEXT PRIMARY KEY, parent TEXT REFERENCES envelopes(call),
    service TEXT NOT NULL, domain TEXT NOT NULL,
    starts INTEGER NOT NULL, deadline INTEGER NOT NULL,
    grant_ms INTEGER NOT NULL, retained INTEGER NOT NULL, released_at INTEGER,
    proof TEXT, contract TEXT, proof_revision INTEGER, cross_depth INTEGER NOT NULL DEFAULT 0,
    CHECK(deadline > starts AND grant_ms > 0 AND retained < grant_ms)
);
CREATE TABLE IF NOT EXISTS fanouts(
    fanout TEXT PRIMARY KEY, parent TEXT NOT NULL REFERENCES envelopes(call),
    at INTEGER NOT NULL, children TEXT NOT NULL, available_ms INTEGER NOT NULL,
    proof TEXT, contract TEXT
);
"""


def envelope(db, call):
    return row(db, "SELECT * FROM envelopes WHERE call=?", identity(call))


def root(db, call, service, starts, deadline, retained, domain="root"):
    identity(call)
    identity(service)
    identity(domain)
    integer(starts, "starts")
    integer(deadline, "deadline", starts + 1)
    integer(retained, "retained", 0, deadline - starts - 1)
    if envelope(db, call):
        raise Invalid(f"call {call} already exists")
    existing = db.execute("SELECT COUNT(*) AS n FROM clock_domains").fetchone()["n"]
    if not row(db, "SELECT 1 FROM clock_domains WHERE domain=?", domain) and existing >= MAX_DOMAINS:
        raise Invalid(f"at most {MAX_DOMAINS} clock domains")
    db.execute("INSERT OR IGNORE INTO clock_domains VALUES(?,1)", (domain,))
    db.execute("INSERT INTO envelopes(call,parent,service,domain,starts,deadline,grant_ms,"
               "retained,released_at,proof,contract,proof_revision,cross_depth) "
               "VALUES(?,NULL,?,?,?,?,?,?,NULL,NULL,NULL,NULL,0)",
               (call, service, domain, starts, deadline, deadline - starts, retained))
    return result("root_open", call=call, deadline=deadline, domain=domain,
                  spendable_ms=deadline-starts-retained)


# --- synthetic clock-domain calibration proofs ---------------------------------
#
# A constraint lo <= o_a - o_b <= hi shares one offset variable across every
# pair of readings. A shared calibration factor is therefore one [0, 0]
# constraint, which keeps two domains' readings under a single common offset
# instead of treating their errors as independent extremes. Bounds are derived
# by all-pairs shortest-path closure; a negative cycle means the calibrations
# contradict each other and must be refused. Each proof keeps its own closure,
# so compatible bounds can never be borrowed through a shared translation cache.


def closure(constraints, domains):
    """Return (bounds, ok): bounds[a][b] is the tightest interval of o_a - o_b."""
    bounds = {a: {b: (0, 0) if a == b else (None, None) for b in domains}
              for a in domains}
    for a, b, lo, hi in constraints:
        old = bounds[a][b]
        lo = lo if old[0] is None else max(old[0], lo)
        hi = hi if old[1] is None else min(old[1], hi)
        if lo > hi:
            return bounds, False
        bounds[a][b] = (lo, hi)
        sym = bounds[b][a]
        slo = -hi if sym[0] is None else max(sym[0], -hi)
        shi = -lo if sym[1] is None else min(sym[1], -lo)
        if slo > shi:
            return bounds, False
        bounds[b][a] = (slo, shi)
    for k in domains:
        for a in domains:
            ab_lo, ab_hi = bounds[a][k]
            if ab_lo is None:
                continue
            for b in domains:
                kb_lo, kb_hi = bounds[k][b]
                if kb_lo is None:
                    continue
                cur_lo, cur_hi = bounds[a][b]
                lo = ab_lo + kb_lo
                hi = ab_hi + kb_hi
                lo = lo if cur_lo is None else max(cur_lo, lo)
                hi = hi if cur_hi is None else min(cur_hi, hi)
                if lo > hi:
                    return bounds, False
                bounds[a][b] = (lo, hi)
    return bounds, True


def active_proof(db, proof, at):
    """A proof is usable at at only inside its calibration validity interval."""
    basis = row(db, "SELECT * FROM clock_proofs WHERE proof=?", proof)
    if basis is None or basis["status"] != "active":
        return None
    if not basis["valid_from"] <= at < basis["valid_to"]:
        return None
    return basis


def all_bounds(db, proof):
    revision = row(db, "SELECT revision FROM clock_proofs WHERE proof=?", proof)["revision"]
    table = {}
    for r in db.execute("SELECT a,b,lo,hi FROM clock_bounds WHERE proof=? AND revision=?",
                        (proof, revision)):
        table.setdefault(r["a"], {})[r["b"]] = (r["lo"], r["hi"])
    return table


def offset_bounds(db, proof, frm, to):
    """Tightest interval of o_to - o_fm, or (None, None) when unprovable."""
    table = all_bounds(db, proof)
    if frm not in table or to not in table[frm]:
        return None, None
    return table[frm][to]


def check_constraint(value):
    if set(value) != {"a", "b", "lo", "hi"}:
        raise Invalid("constraint fields are a, b, lo, hi")
    a, b = identity(value["a"]), identity(value["b"])
    if a == b:
        raise Invalid("a constraint needs two different clock domains")
    lo = integer(value["lo"], "lo", -BOUND_LIMIT, BOUND_LIMIT)
    hi = integer(value["hi"], "hi", lo, BOUND_LIMIT)
    return a, b, lo, hi


def check_link(value):
    if set(value) != {"frm", "to", "bound_ms"}:
        raise Invalid("network link fields are frm, to, bound_ms")
    frm, to = identity(value["frm"]), identity(value["to"])
    if frm == to:
        raise Invalid("a network link needs two different clock domains")
    bound = integer(value["bound_ms"], "bound_ms", 0, BOUND_LIMIT)
    return frm, to, bound


def calibrate(db, proof, domains, valid_from, valid_to, constraints, links):
    """Append calibration evidence; contradictions are refused, nothing is guessed."""
    identity(proof)
    integer(valid_from, "valid_from", -BOUND_LIMIT, BOUND_LIMIT)
    integer(valid_to, "valid_to", valid_from + 1, BOUND_LIMIT)
    if not isinstance(domains, list) or not domains:
        raise Invalid("domains must be a non-empty list")
    domain_names = [identity(d) for d in domains]
    if len(domain_names) > MAX_DOMAINS:
        return result("clock_proof_conflict", proof=proof, reason="domain_limit")
    if len(set(domain_names)) != len(domain_names):
        raise Invalid("duplicate clock domain")
    if not isinstance(constraints, list) or len(constraints) > MAX_CONSTRAINTS:
        return result("clock_proof_conflict", proof=proof, reason="constraint_limit")
    if not isinstance(links, list) or len(links) > MAX_CONSTRAINTS:
        return result("clock_proof_conflict", proof=proof, reason="link_limit")
    parsed_constraints = [check_constraint(c) for c in constraints]
    parsed_links = [check_link(link) for link in links]
    for a, b, _, _ in parsed_constraints:
        if a not in domain_names or b not in domain_names:
            raise Invalid("constraint references an undeclared clock domain")
    for frm, to, _ in parsed_links:
        if frm not in domain_names or to not in domain_names:
            raise Invalid("network link references an undeclared clock domain")
    prior = row(db, "SELECT * FROM clock_proofs WHERE proof=?", proof)
    if prior:
        if json.loads(prior["domains"]) != domain_names:
            return result("clock_proof_conflict", proof=proof, reason="domain_set")
        if (prior["valid_from"], prior["valid_to"]) != (valid_from, valid_to):
            return result("clock_proof_conflict", proof=proof, reason="validity_interval")
        seq = row(db, "SELECT COALESCE(MAX(seq)+1,0) AS seq FROM clock_constraints WHERE proof=?",
                  proof)["seq"]
        if seq + len(parsed_constraints) > MAX_CONSTRAINTS:
            return result("clock_proof_conflict", proof=proof, reason="constraint_limit")
        stored = [(r["a"], r["b"], r["lo"], r["hi"])
                  for r in db.execute("""SELECT a,b,lo,hi FROM clock_constraints
                                         WHERE proof=? ORDER BY seq""", (proof,))]
        revision = prior["revision"] + 1
    else:
        stored, seq, revision = [], 0, 1
        known = db.execute("SELECT COUNT(*) AS n FROM clock_domains").fetchone()["n"]
        newcomers = [d for d in domain_names
                     if not row(db, "SELECT 1 FROM clock_domains WHERE domain=?", d)]
        if known + len(newcomers) > MAX_DOMAINS:
            return result("clock_proof_conflict", proof=proof, reason="domain_limit")
    full = stored + parsed_constraints
    bounds, ok = closure(full, domain_names)
    if not ok:
        return result("clock_proof_conflict", proof=proof, reason="contradictory_offsets")
    # Network bounds for the same ordered pair can only tighten.
    for frm, to, bound in parsed_links:
        old = row(db, "SELECT bound_ms FROM network_bounds WHERE proof=? AND src_domain=? AND dst_domain=?",
                  proof, frm, to)
        if old and bound > old["bound_ms"]:
            return result("clock_proof_conflict", proof=proof, reason="network_bound_relaxed")
    if prior is None:
        for d in domain_names:
            if not row(db, "SELECT 1 FROM clock_domains WHERE domain=?", d):
                db.execute("INSERT INTO clock_domains VALUES(?,0)", (d,))
        db.execute("INSERT INTO clock_proofs VALUES(?,?,?,?,?,?)",
                   (proof, revision, valid_from, valid_to, encode(domain_names), "active"))
    else:
        db.execute("UPDATE clock_proofs SET revision=? WHERE proof=?", (revision, proof))
    for offset, (a, b, lo, hi) in enumerate(parsed_constraints):
        db.execute("INSERT INTO clock_constraints VALUES(?,?,?,?,?,?)",
                   (proof, seq + offset, a, b, lo, hi))
    for frm, to, bound in parsed_links:
        db.execute("INSERT OR REPLACE INTO network_bounds VALUES(?,?,?,?)",
                   (proof, frm, to, bound))
    db.execute("DELETE FROM clock_bounds WHERE proof=?", (proof,))
    for a in domain_names:
        for b in domain_names:
            lo, hi = bounds[a][b]
            db.execute("INSERT INTO clock_bounds VALUES(?,?,?,?,?,?)",
                       (proof, revision, a, b, lo, hi))
    pair = [parsed_constraints[-1][0], parsed_constraints[-1][1]] if parsed_constraints else None
    offset_bounds_receipt = {a: {b: list(bounds[a][b]) for b in domain_names
                                 if bounds[a][b][0] is not None}
                             for a in domain_names}
    return result("clock_calibrated", proof=proof, revision=revision,
                  domains=domain_names, valid_from=valid_from, valid_to=valid_to,
                  offset_bounds=offset_bounds_receipt,
                  tightened=pair)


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
        fields = set(child)
        extra = fields - {"call", "service", "minimum", "cap", "weight", "retained", "domain"}
        if extra or not fields:
            raise Invalid("child fields are call, service, minimum, cap, weight, retained, domain")
        key = identity(child["call"])
        identity(child["service"])
        if key in seen:
            raise Invalid("duplicate child call")
        seen.add(key)
        if "domain" in child:
            identity(child["domain"])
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


def split(db, fanout, parent, at, children, proof=None, contract=None):
    from .race import sealed_lineage

    identity(fanout)
    integer(at, "at")
    checked_children(children)
    if proof is not None:
        identity(proof)
        if contract not in ("absolute", "hop"):
            raise Invalid("cross-domain contract must be absolute or hop")
    elif contract is not None:
        raise Invalid("a cross-domain contract requires a clock proof")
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
    cross = [c for c in children if c.get("domain", basis["domain"]) != basis["domain"]]
    cross_pairs = {(basis["domain"], c["domain"]) for c in cross}
    if cross:
        if proof is None:
            return result("clock_evidence_missing", parent=parent,
                          reason="cross_domain_without_proof")
        clock = active_proof(db, proof, at)
        if clock is None:
            return result("clock_evidence_missing", parent=parent, reason="proof_not_valid_at_split")
        proof_domains = set(json.loads(clock["domains"]))
        names = {basis["domain"]} | {c["domain"] for c in cross}
        if not names <= proof_domains:
            return result("clock_evidence_missing", parent=parent, reason="domain_not_in_proof")
        if basis["cross_depth"] + 1 > MAX_CROSS_LAYERS:
            return result("clock_evidence_missing", parent=parent, reason="cross_layer_limit")
        for frm, to in cross_pairs:
            if not row(db, "SELECT 1 FROM network_bounds WHERE proof=? AND src_domain=? AND dst_domain=?",
                       proof, frm, to):
                return result("clock_evidence_missing", parent=parent,
                              reason="network_bound_missing", frm=frm, to=to)
            lo, hi = offset_bounds(db, proof, frm, to)
            if lo is None:
                return result("clock_evidence_missing", parent=parent,
                              reason="offset_unproven", frm=frm, to=to)
    reserved = row(db, "SELECT COALESCE(SUM(grant_ms),0) FROM envelopes WHERE parent=?",
                   parent)[0]
    reclaimed = row(db, """SELECT COALESCE(SUM(MAX(0,deadline-released_at)),0) FROM envelopes
                            WHERE parent=? AND released_at IS NOT NULL""", parent)[0]
    available = max(0, min(basis["deadline"] - at,
                           basis["grant_ms"] - reserved + reclaimed) - basis["retained"])
    if cross and contract == "hop":
        # The per-hop relative contract spends the guaranteed network upper bound
        # before granting any child processing time. Child local duration is then
        # fenced against a smaller, pre-issued budget; it is never widened later.
        penalty = sum(row(db, "SELECT bound_ms FROM network_bounds WHERE proof=? AND src_domain=? AND dst_domain=?",
                          proof, frm, to)["bound_ms"] for frm, to in cross_pairs)
        available = max(0, available - penalty)
    grants = split_capacity(available, children)
    if grants is None:
        return result("minima_unfunded", parent=parent, available_ms=available,
                      required_ms=sum(c["minimum"] for c in children))
    proof_revision = row(db, "SELECT revision FROM clock_proofs WHERE proof=?", proof)["revision"] \
        if proof else None
    allocations = []
    for child in sorted(children, key=lambda c: c["call"]):
        call = child["call"]
        size = grants[call]
        domain = child.get("domain", basis["domain"])
        # Same-domain integer subtraction only: the local fanout instant and the
        # local deadline are readings of the child's own clock.
        db.execute("""INSERT INTO envelopes(call,parent,service,domain,starts,deadline,grant_ms,
                      retained,released_at,proof,contract,proof_revision,cross_depth)
                      VALUES(?,?,?,?,?,?,?,?,NULL,?,?,?,?)""",
                   (call, parent, child["service"], domain, at, at + size, size,
                    child["retained"], proof, contract if domain != basis["domain"] else None,
                    proof_revision,
                    basis["cross_depth"] + (1 if domain != basis["domain"] else 0)))
        entry = {"call": call, "millis": size, "deadline": at + size}
        if domain != basis["domain"]:
            entry["domain"] = domain
        allocations.append(entry)
    db.execute("INSERT INTO fanouts VALUES(?,?,?,?,?,?,?)",
               (fanout, parent, at, encode(grants), available, proof, contract))
    return result("fanout_allocated", fanout=fanout, allocations=allocations,
                  unallocated_ms=available - sum(grants.values()),
                  proof=proof, contract=contract)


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
