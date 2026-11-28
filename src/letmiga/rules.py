"""Decision rules. SPEC §7, enforced in code (CLAUDE.md rule 14): data in, decision out.

A proposal is applied only when its rule says so; anything else is flagged for a
human with the reason. Text can make the agent more careful, never bolder.
"""

from dataclasses import dataclass

# SPEC §7 Merge: bank key, email, phone, company number for people and companies.
# For properties, SPEC §11 #3: the same postcode, building and unit ('address'), or UPRN.
STRONG_KEYS = {"bank_key", "email", "phone", "company_number", "address", "uprn"}
MAX_MERGE_RECORDS = 2  # a group of 3+ sharing keys is not merged by rule: a human looks


@dataclass
class Decision:
    apply: bool
    rule: str
    reason: str


def merge(records: list[str], strong_keys: list[str], conflicts: list[str]) -> Decision:
    """SPEC §7 Merge: a strong key matches -> apply. Code checks (SPEC §6 Identity):
    a merge needs at least one strong key."""
    rule = "SPEC §7 Merge"
    shared = sorted(set(strong_keys) & STRONG_KEYS)
    if not shared:
        return Decision(False, rule, "no strong key matches")
    if conflicts:
        return Decision(False, rule, "strong key matches, but " + "; ".join(conflicts))
    if len(records) > MAX_MERGE_RECORDS:
        return Decision(False, rule, f"{len(records)} records share keys; merging more than two needs a human")
    return Decision(True, rule, "same " + ", ".join(shared))


def keep_separate(strong_keys: list[str]) -> Decision:
    """SPEC §7 Merge, other side: without a strong key, records are not merged.
    Keeping apart records that do share a strong key goes against the rule: a human looks."""
    rule = "SPEC §7 Merge"
    shared = sorted(set(strong_keys) & STRONG_KEYS)
    if shared:
        return Decision(False, rule, "asked to keep separate, but they share " + ", ".join(shared))
    return Decision(True, rule, "no strong key matches: kept separate")


def split(cell: str, names: list[str]) -> Decision:
    """SPEC §7 Status and structure: the evidence is inside the export (the cell itself)
    -> apply, log the basis. Each new name must appear word for word in the cell, so a
    split never invents a person."""
    rule = "SPEC §7 Status and structure"
    if len(names) < 2:
        return Decision(False, rule, "nothing to split")
    invented = [n for n in names if not n.strip() or n not in cell]
    if invented:
        return Decision(False, rule, "names not in the cell: " + ", ".join(repr(n) for n in invented))
    return Decision(True, rule, f"cell {cell!r} holds {len(names)} names")


def identity_problems(body: dict, finding) -> list[str]:
    """SPEC §6 Identity code checks that do not depend on the action's rule.
    Every evidence ref must be one the case really has; low confidence becomes a flag."""
    problems = []
    known = {e.ref for e in finding.evidence}
    unknown = [e["ref"] for e in body.get("evidence", []) if e.get("ref") not in known]
    if unknown:
        problems.append(f"evidence not in the case: {', '.join(unknown)}")
    if body.get("confidence") == "low":
        problems.append("confidence low")
    if body.get("action") == "split" and len(body.get("records", [])) != 1:
        problems.append("a split takes exactly one record")
    if body.get("action") == "merge":
        if body.get("survivor") not in body.get("records", []):
            problems.append("survivor is not one of the records")
        if sorted(body.get("records", [])) != sorted(finding.records):
            problems.append("records differ from the case")
    return problems
