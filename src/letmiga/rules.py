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


def note_and_data(records: list[str], survivor: str | None, basis: dict) -> Decision:
    """SPEC §7 Note and data (decisions 2026-11-29): no strong key, but a note and the data agree
    (Flat 2A empty, never let, same landlord, a note says it is a mistake). Code found the basis;
    the merge applies only into the record the basis names."""
    rule = "SPEC §7 Note and data"
    if len(records) != 2 or not basis.get("merge_basis"):
        return Decision(False, rule, "no basis from the checks")
    if survivor != basis.get("survivor"):
        return Decision(False, rule, f"the record to keep is {basis.get('survivor')}, not {survivor}")
    return Decision(True, rule, basis["merge_basis"])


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


def link(records: list[str], strong_keys: list[str], our_id: str | None, survivor: str | None) -> Decision:
    """SPEC §9 Our existing data: one incoming record, one of ours, a strong key in common -> link.
    A link writes nothing to our data; what differs is a separate case for a person."""
    rule = "SPEC §9 Our data"
    shared = sorted(set(strong_keys) & STRONG_KEYS)
    if len(records) != 1:
        return Decision(False, rule, "a link takes exactly one record")
    if not shared:
        return Decision(False, rule, "no strong key matches our record")
    if not our_id or survivor != our_id:
        return Decision(False, rule, f"proposed {survivor!r}, but the check matched {our_id!r}")
    return Decision(True, rule, f"same {', '.join(shared)} as our {our_id}")


def money_fields() -> set[str]:
    from . import schema
    return {f for fields in schema.TABLES.values() for f, t in fields.items() if t == "pence"}


# Cases about client money (SPEC §7 Money, Client balance, Three-way, Deposit protection): a person
# decides every one, whatever is proposed, a change or none.
MONEY_CASES = {"deposit_mismatch", "negative_client_balance", "client_balance_mismatch", "unprotected_deposit"}


def set_field(changes: list[dict], evidence_kinds: list[str], case_type: str | None = None) -> Decision:
    """SPEC §7 Money: a change to an amount is always flagged, and a money case is never closed
    by "no change is needed" either (decided 2026-11-29: an agent closed a deposit mismatch on a
    note's word). SPEC §7 Status and structure: a change backed by evidence inside the export is
    applied. SPEC §7 Text only: a fact from a note alone is not enough. No change at all is a
    decision too (left as is)."""
    money = [c["field"] for c in changes if c.get("field") in money_fields()]
    if money:
        return Decision(False, "SPEC §7 Money", "changes an amount: " + ", ".join(money))
    if case_type in MONEY_CASES:
        return Decision(False, "SPEC §7 Money", "client money: a person decides, even when no change is proposed")
    if not changes:
        return Decision(True, "SPEC §7 Status and structure", "evidence shows no change is needed")
    inside = [k for k in evidence_kinds if k in ("row", "payment", "registry")]
    if not inside:
        return Decision(False, "SPEC §7 Text only", "the only evidence is text")
    return Decision(True, "SPEC §7 Status and structure",
                    "; ".join(f"{c['field']} {c.get('from')!r} -> {c.get('to')!r}" for c in changes))


def set_field_mismatch(con, run_id: str, record: str, changes: list[dict]) -> str | None:
    """A set_field must start from the value the record really has, in a field that exists."""
    from . import schema
    table, _, rid = record.partition(":")
    if table not in schema.TABLES:
        return f"no table {table!r}"
    row = con.execute(f"SELECT * FROM norm_{table} WHERE run_id = ? AND id = ?", (run_id, rid)).fetchone()
    if row is None:
        return f"no record {record}"
    for c in changes:
        if c.get("field") not in schema.TABLES[table] or c.get("field") == "id":
            return f"{table} has no field {c.get('field')!r} to set"
        if row[c["field"]] != c.get("from"):
            return f"{record}.{c['field']} is {row[c['field']]!r}, the proposal says {c.get('from')!r}"
    return None


# SPEC §7 Too many doubts (threshold set 2026-11-29, docs/decisions.md): on the 15 finished runs
# of the test packages 30-40% of the cases went to a person. Far above that something failed
# across the run (a model provider down, a file misread), so the run stops instead of importing.
TOO_MANY_DOUBTS = 0.6
MIN_CASES_FOR_DOUBTS = 10   # a small export with two cases, both flagged, is not a failure


def too_many_doubts(flagged: int, total: int) -> str | None:
    """SPEC §7 Too many doubts: the stop reason when the share of flagged cases is above the
    threshold, else None. Plain code: counts in, decision out (CLAUDE.md rule 14)."""
    if total < MIN_CASES_FOR_DOUBTS or flagged / total <= TOO_MANY_DOUBTS:
        return None
    return (f"too many doubts: {flagged} of {total} cases went to a person ({flagged / total:.0%}), "
            f"above the {TOO_MANY_DOUBTS:.0%} limit; something failed across the run, nothing was "
            f"staged or imported. Look at the cases, then revert the run and run it again")


def identity_problems(body: dict, finding, known: set[str] | None = None) -> list[str]:
    """SPEC §6 Identity code checks that do not depend on the action's rule.
    Every evidence ref must be one the case gave or a tool returned in this case;
    low confidence becomes a flag."""
    problems = []
    known = {e.ref for e in finding.evidence} | set(finding.records) | (known or set())
    unknown = [e["ref"] for e in body.get("evidence", []) if e.get("ref") not in known]
    if unknown:
        problems.append(f"evidence not in the case: {', '.join(unknown)}")
    if body.get("confidence") == "low":
        problems.append("confidence low")
    if body.get("action") == "set_field":
        if len(body.get("records", [])) != 1 or body["records"][0] not in finding.records:
            problems.append("set_field takes exactly one record of the case")
        for c in body.get("changes", []):
            if not {"field", "from", "to"} <= set(c):
                problems.append(f"change needs field, from and to: {c}")
    if body.get("action") == "split" and len(body.get("records", [])) != 1:
        problems.append("a split takes exactly one record")
    if body.get("action") == "merge":
        if body.get("survivor") not in body.get("records", []):
            problems.append("survivor is not one of the records")
        if sorted(body.get("records", [])) != sorted(finding.records):
            problems.append("records differ from the case")
    elif any(r not in finding.records for r in body.get("records", [])):
        problems.append("records not in the case")
    return problems
