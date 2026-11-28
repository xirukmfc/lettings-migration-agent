"""Phase 3, Checks. SPEC §3: reads norm_* and facts, finds what needs a decision.

Plain functions, no LLM (CLAUDE.md rule 14): records in, findings out. The
orchestrator writes each finding as a case with its evidence.
"""

from dataclasses import dataclass, field

from . import keys


@dataclass
class Evidence:
    kind: str      # SPEC §4 evidence kind: row, payment, fact, registry
    ref: str       # "table:id"
    summary: str


@dataclass
class Finding:
    case_type: str
    records: list[str]                                   # "table:id", sorted
    evidence: list[Evidence] = field(default_factory=list)
    strong_keys: list[str] = field(default_factory=list)  # strong keys the records share
    conflicts: list[str] = field(default_factory=list)    # what speaks against them being one


def _clusters(ids: list[str], links: list[tuple[str, str]]) -> list[list[str]]:
    """Groups of ids joined by links (union-find), each sorted, groups sorted."""
    parent = {i: i for i in ids}

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for a, b in links:
        ra, rb = root(a), root(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    groups: dict[str, list[str]] = {}
    for i in ids:
        groups.setdefault(root(i), []).append(i)
    return sorted(sorted(g) for g in groups.values() if len(g) > 1)


def duplicate_landlords(landlords: list[dict]) -> list[Finding]:
    """SPEC §11 #1. Landlords that share a strong key (SPEC §7 Merge: bank key, email,
    phone, company number) are one case. Names and addresses are not keys."""
    canon = {
        r["id"]: {k: fn(r.get(k)) for k, fn in keys.LANDLORD_KEYS.items()}
        for r in landlords
    }
    by_value: dict[tuple[str, str], list[str]] = {}
    for rid, ks in canon.items():
        for k, v in ks.items():
            if v is not None:
                by_value.setdefault((k, v), []).append(rid)
    links = [(ids[0], other) for ids in by_value.values() for other in ids[1:]]

    kind = {r["id"]: r.get("kind") for r in landlords}
    findings = []
    for group in _clusters(list(canon), links):
        shared = sorted({k for (k, _), ids in by_value.items() if len(set(ids) & set(group)) > 1})
        conflicts = []
        for k in keys.IDENTITY_KEYS:
            values = {canon[i][k] for i in group if canon[i][k] is not None}
            if len(values) > 1:
                conflicts.append(f"different {k}")
        kinds = {kind[i] for i in group if kind[i]}
        if len(kinds) > 1:
            conflicts.append("one is a person, one is a company")
        evidence = []
        for i in group:
            mine = [k for k in shared if canon[i][k] is not None and
                    any(canon[j][k] == canon[i][k] for j in group if j != i)]
            evidence.append(Evidence("row", f"landlords:{i}", "shares " + ", ".join(mine)))
        findings.append(Finding("duplicate_landlord", [f"landlords:{i}" for i in group],
                                evidence, shared, conflicts))
    return findings


NAME_SUFFIXES = {"jr", "jnr", "junior", "sr", "snr", "senior", "ii", "iii"}


def surname(full_name: str | None) -> str | None:
    """Last word of a person's name, lower case, without Jr/Sr. None if there is none."""
    if not full_name:
        return None
    words = [w.strip(".,").lower() for w in full_name.split()]
    words = [w for w in words if w and w not in NAME_SUFFIXES]
    return words[-1] if len(words) >= 2 else None


def postcode(v: str | None) -> str | None:
    return "".join(v.split()).upper() if v else None


def similar_landlords(landlords: list[dict], already: list[Finding]) -> list[Finding]:
    """SPEC §11 #2. People with the same surname at the same postcode who share no strong
    key: they look like one person but nothing in the export shows it. One case per
    pair, so a decision is made and logged instead of nothing happening."""
    in_case = {r for f in already for r in f.records}
    people = [r for r in landlords
              if r.get("kind") != "company" and f"landlords:{r['id']}" not in in_case
              and surname(r.get("full_name")) and postcode(r.get("postcode"))]
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in people:
        groups.setdefault((surname(r["full_name"]), postcode(r["postcode"])), []).append(r)

    findings = []
    for (sn, pc), rs in sorted(groups.items()):
        rs = sorted(rs, key=lambda r: r["id"])
        for i, a in enumerate(rs):
            for b in rs[i + 1:]:
                differ = [k for k, fn in keys.LANDLORD_KEYS.items()
                          if fn(a.get(k)) and fn(b.get(k)) and fn(a.get(k)) != fn(b.get(k))]
                evidence = [
                    Evidence("row", f"landlords:{r['id']}",
                             f"surname {sn}, postcode {pc}; different " + (", ".join(differ) or "nothing"))
                    for r in (a, b)
                ]
                findings.append(Finding("similar_landlords", [f"landlords:{a['id']}", f"landlords:{b['id']}"],
                                        evidence, strong_keys=[], conflicts=[f"different {k}" for k in differ]))
    return findings


def run(con, run_id: str) -> list[Finding]:
    """All checks built so far, in a fixed order."""
    landlords = [dict(r) for r in con.execute(
        "SELECT * FROM norm_landlords WHERE run_id = ? ORDER BY id", (run_id,))]
    dupes = duplicate_landlords(landlords)
    return dupes + similar_landlords(landlords, dupes)
