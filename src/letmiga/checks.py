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


def run(con, run_id: str) -> list[Finding]:
    """All checks built so far, in a fixed order."""
    landlords = [dict(r) for r in con.execute(
        "SELECT * FROM norm_landlords WHERE run_id = ? ORDER BY id", (run_id,))]
    return duplicate_landlords(landlords)
