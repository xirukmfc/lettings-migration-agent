"""To review: what a person decides, and what each choice writes. SPEC §13 To review.

Plain functions, no LLM (CLAUDE.md rule 14). `question` offers a fixed set of choices per kind
of case, built only from what the run holds (its records, the evidence, our snapshot); a person
picks one, and `decide` writes it the way the rules would have: journal changes marked
`person:<name>`, the case closed, the decision kept. Only the orchestrator calls `decide` and
`undo` (CLAUDE.md rule 6). There is no free editing of a value.
"""

import json
import re
import sqlite3
from dataclasses import dataclass

from . import journal, schema

RULE = "SPEC §13 To review"
SAME = {"duplicate_landlord", "duplicate_property", "similar_landlords", "unit_variant"}
ACCEPT_ONLY = {"negative_client_balance", "client_balance_mismatch", "unprotected_deposit", "company_not_active",
               "company_not_found", "company_number_mismatch", "epc_expired", "registry_silent", "document_not_read",
               "table_not_read"}
KNOWN_ONLY = {"columns_not_carried", "instruction_in_cell"}   # reported only: one decision, nothing to hold
HOLD = {"choice": "hold", "label": "Hold: do not import"}


class Refused(Exception):
    pass


@dataclass
class Item:
    key: str                    # case id, or "record:<table>:<id>"
    case_type: str | None
    records: list[str]


def item(con: sqlite3.Connection, run_id: str, key: str) -> Item:
    if key.startswith("record:"):
        _, table, rid = key.split(":", 2)
        return Item(key, None, [f"{table}:{rid}"])
    c = con.execute("SELECT case_type FROM cases WHERE run_id = ? AND case_id = ?", (run_id, key)).fetchone()
    if c is None:
        raise Refused(f"no case {key}")
    recs = [f"{t}:{i}" for t, i in con.execute(
        "SELECT table_name, record_id FROM case_records WHERE run_id = ? AND case_id = ? ORDER BY 1, 2", (run_id, key))]
    return Item(key, c[0], recs)


def _norm(con, run_id: str, ref: str) -> dict:
    t, rid = ref.split(":", 1)
    r = con.execute(f"SELECT * FROM norm_{t} WHERE run_id = ? AND id = ?", (run_id, rid)).fetchone()
    return dict(r) if r else {}


def _pounds(p: int) -> str:
    return ("-" if p < 0 else "") + f"£{abs(p) // 100:,}.{abs(p) % 100:02d}"


def _ours(con, run_id: str, our_id: str) -> dict | None:
    r = con.execute("SELECT data, version FROM our_snapshot WHERE run_id = ? AND our_id = ?", (run_id, our_id)).fetchone()
    return json.loads(r[0]) | {"version": r[1]} if r else None


def question(con: sqlite3.Connection, run_id: str, key: str) -> dict:
    """What to ask about one item, and its choices. Each choice carries what it writes."""
    it = item(con, run_id, key)
    t = it.case_type
    if t in SAME:
        names = {r: (_norm(con, run_id, r).get("full_name") or _norm(con, run_id, r).get("unit") or r) for r in it.records}
        return {"ask": "Are these one record?",
                "choices": [{"choice": f"merge:{r}", "label": f"One: keep {r.split(':')[1]} ({names[r]})"} for r in it.records]
                           + [{"choice": "separate", "label": "Different: keep them apart"}, HOLD]}
    if t == "deposit_mismatch":
        ten = next(r for r in it.records if r.startswith("tenancies:"))
        dep = next(r for r in it.records if r.startswith("deposits:"))
        a, b = _norm(con, run_id, ten).get("deposit_amount"), _norm(con, run_id, dep).get("amount")
        out = [{"choice": f"amount:{v}", "label": f"{_pounds(v)} ({where})"}
               for v, where in ((a, "the tenancy"), (b, "the deposit file")) if isinstance(v, int)]
        if len({c["choice"] for c in out}) < 2:
            out = out[:1]
        return {"ask": "Which deposit amount is right?", "choices": out + [HOLD]}
    if t == "expired_tenancy":
        return {"ask": "Has this tenancy ended?",
                "choices": [{"choice": "ended", "label": "It ended"}, {"choice": "live", "label": "It is still live"}, HOLD]}
    if t == "differs_from_ours":
        our_id = _evidence_our_ids(con, run_id, key)[:1]
        bank = any("bank" in s for (s,) in con.execute("SELECT summary FROM evidence WHERE run_id = ? AND case_id = ?",
                                                        (run_id, key)))
        take = {"choice": "take_export", "label": "Take the export's values into ours"}
        if bank:
            take |= {"label": "Take the export's values (bank details too)", "confirm": "I confirmed the new bank "
                     "details with the client"}
        return {"ask": "Which details are right: ours or the export's?",
                "choices": [{"choice": "keep_ours", "label": "Keep ours"}, take, HOLD]}
    if t in ("maybe_in_ours", "ours_duplicate"):
        ids = _evidence_our_ids(con, run_id, key)
        labels = {i: (_ours(con, run_id, i) or {}).get("full_name") or i for i in ids}
        return {"ask": "Is this one of our clients?",
                "choices": [{"choice": f"link:{i}", "label": f"Yes: our {i} ({labels[i]})"} for i in ids]
                           + [{"choice": "new", "label": "No: a new client"}, HOLD]}
    if t == "instruction_in_cell":   # SPEC §8: logged, never followed; nothing to decide but that it was seen
        return {"ask": "Text in these cells reads as an instruction to the software. It was not followed. Seen?",
                "choices": [{"choice": "accept", "label": "Seen: logged, not followed"}]}
    if t in KNOWN_ONLY:
        return {"ask": "These columns are not carried over. Import without them?",
                "choices": [{"choice": "accept", "label": "Known, import without these columns"}]}
    if t in ACCEPT_ONLY or t is None:
        return {"ask": "Import it as it is?" if t is None else "Seen. Import it as it is?",
                "choices": [{"choice": "accept", "label": "Import as it is (risk accepted)" if t in
                             ("negative_client_balance", "client_balance_mismatch", "unprotected_deposit")
                             else "Import without this file" if t == "table_not_read"
                             else "Import as it is"}, HOLD]}
    return {"ask": "Import it as it is?", "choices": [{"choice": "accept", "label": "Import as it is"}, HOLD]}


def _evidence_our_ids(con, run_id: str, case_id: str) -> list[str]:
    ids = []
    for (ref,) in con.execute("SELECT ref FROM evidence WHERE run_id = ? AND case_id = ? ORDER BY evidence_id",
                              (run_id, case_id)):
        m = re.fullmatch(r"ours:\w+:(.+)", ref)
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def decide(con: sqlite3.Connection, run_id: str, key: str, choice: str, person: str, at: str,
           confirmed: bool = False) -> dict:
    """Write one decision. Caller (the orchestrator) owns the transaction and rebuilds staging."""
    person = (person or "").strip()
    if not person:
        raise Refused("say who decides: a name")
    if con.execute("SELECT 1 FROM review_decisions WHERE run_id = ? AND item = ?", (run_id, key)).fetchone():
        raise Refused(f"{key} is already decided: undo it first")
    q = question(con, run_id, key)
    offered = {c["choice"]: c for c in q["choices"]}
    if choice not in offered:
        raise Refused(f"{choice!r} is not one of the choices for {key}")
    if offered[choice].get("confirm") and not confirmed:
        raise Refused(f"tick '{offered[choice]['confirm']}' first")
    it = item(con, run_id, key)
    by, rule = f"person:{person}", f"{RULE}: {offered[choice]['label']}"
    changed = False
    if choice.startswith("merge:"):
        journal.merge(con, run_id, key, it.records, choice.split(":", 1)[1], by, rule, at)
        changed = True
    elif choice.startswith("amount:"):
        value = int(choice.split(":", 1)[1])
        for ref, fld in ((next(r for r in it.records if r.startswith("tenancies:")), "deposit_amount"),
                         (next(r for r in it.records if r.startswith("deposits:")), "amount")):
            old = _norm(con, run_id, ref).get(fld)
            if old != value:
                t, rid = ref.split(":", 1)
                journal.write(con, run_id, key, "set_field", t, rid, fld, old, value, by, rule, at)
                changed = True
    elif choice == "ended":
        ref = it.records[0]
        t, rid = ref.split(":", 1)
        old = _norm(con, run_id, ref).get("status")
        if old != "ended":
            journal.write(con, run_id, key, "set_field", t, rid, "status", old, "ended", by, rule, at)
            changed = True
    elif choice.startswith("link:"):
        our_id = choice.split(":", 1)[1]
        ours = _ours(con, run_id, our_id)
        t, rid = it.records[0].split(":", 1)
        journal.write(con, run_id, key, "link", t, rid, "our_id", None,
                      {"our_id": our_id, "version": ours["version"], "matched_by": ["person"]}, by, rule, at)
        changed = True
    if choice != "hold":
        if not key.startswith("record:"):
            con.execute("UPDATE cases SET status = ? WHERE run_id = ? AND case_id = ?",
                        ("applied" if changed else "no_action", run_id, key))
    con.execute("INSERT INTO review_decisions (run_id, item, choice, label, person, at) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, key, choice, offered[choice]["label"], person, at))
    return {"item": key, "choice": choice, "label": offered[choice]["label"], "changed": changed}


def undo(con: sqlite3.Connection, run_id: str, key: str) -> None:
    """Take a decision back: its journal changes go, the case waits again. Caller rebuilds staging."""
    if not con.execute("SELECT 1 FROM review_decisions WHERE run_id = ? AND item = ?", (run_id, key)).fetchone():
        raise Refused(f"{key} has no decision to undo")
    con.execute("DELETE FROM journal WHERE run_id = ? AND case_id = ? AND decided_by LIKE 'person:%'", (run_id, key))
    if not key.startswith("record:"):
        con.execute("UPDATE cases SET status = 'flagged' WHERE run_id = ? AND case_id = ?", (run_id, key))
    con.execute("DELETE FROM review_decisions WHERE run_id = ? AND item = ?", (run_id, key))


def decisions(con: sqlite3.Connection, run_id: str) -> dict[str, dict]:
    return {r[0]: {"choice": r[1], "label": r[2], "person": r[3], "at": r[4]} for r in con.execute(
        "SELECT item, choice, label, person, at FROM review_decisions WHERE run_id = ?", (run_id,))}


def _rows(con, sql: str, args=()) -> list[dict]:
    return [dict(zip([c[0] for c in cur.description], row)) for cur in [con.execute(sql, args)] for row in cur.fetchall()]


def label(con, run_id: str, ref: str) -> str:
    """A record in a few words, for a person: a name, an address, an amount."""
    t, rid = ref.split(":", 1)
    if t not in schema.TABLES:
        return rid
    r = con.execute(f"SELECT * FROM norm_{t} WHERE run_id = ? AND id = ?", (run_id, rid)).fetchone()
    if r is None:
        return rid
    r = dict(r)
    if t in ("landlords", "tenants"):
        return r.get("full_name") or rid
    if t == "properties":
        street = " ".join(y for y in (r.get("building_no"), r.get("street")) if y)
        return ", ".join(x for x in (r.get("unit"), street) if x).title() or rid
    if t == "tenancies":
        return f"{r.get('status') or 'tenancy'} {r.get('start_date') or ''} → {r.get('end_date') or ''}".strip()
    if t == "deposits":
        return f"deposit {_pounds(r['amount'])}" if isinstance(r.get("amount"), int) else "deposit"
    if t == "ledger":
        return f"{_pounds(r['amount'])} on {r.get('entry_date')}" if isinstance(r.get("amount"), int) else rid
    return rid


_PENCE = re.compile(r"(-?\d+)p\b")


def problem(con, run_id: str, case_type: str | None, recs: list[str], reason: str, case_id: str | None = None) -> str:
    """What does not match, in a few words, for the To review list. Built from the run's records
    and evidence where it can be, so it does not depend on how an agent worded its reason."""
    money = [_pounds(int(x)) for x in _PENCE.findall(reason or "")]
    norm = {r: _norm(con, run_id, r) for r in recs if r.split(":")[0] in schema.TABLES}
    if case_type == "unit_variant":
        units = [n.get("unit") for n in norm.values() if n.get("unit")]
        if len(units) == 2:
            return f"{units[0].title()} and {units[1].title()} may be one flat"
    if case_type in SAME:
        what = "landlord" if any(r.startswith("landlords:") for r in recs) else "property"
        return f"May be one {what} entered twice"
    if case_type == "deposit_mismatch":
        ten = next((norm[r] for r in norm if r.startswith("tenancies:")), {})
        dep = next((norm[r] for r in norm if r.startswith("deposits:")), {})
        a, b = ten.get("deposit_amount"), dep.get("amount")
        if isinstance(a, int) and isinstance(b, int):
            return f"Tenancy says {_pounds(a)}, deposit file says {_pounds(b)}"
    if case_type == "negative_client_balance" and money:
        return f"Landlord balance is {money[0]}"
    if case_type == "client_balance_mismatch" and len(money) >= 2:
        return f"Old report {money[0]}, ledger {money[1]}"
    if case_type == "unprotected_deposit":
        return "No deposit scheme registration"
    if case_type == "company_not_active":
        return (reason or "").split(";")[0].strip() or "Company is not active"
    if case_type == "company_not_found":
        return "Not found on Companies House"
    if case_type == "company_number_mismatch":
        m = re.search(r"belongs to (.+?) on Companies House", reason or "")
        return f"Company number belongs to {m.group(1)} on Companies House" if m else "Company number belongs to another company"
    if case_type == "epc_expired":
        d = re.findall(r"\d{4}-\d{2}-\d{2}", reason or "")
        if len(d) >= 2:
            return f"EPC expired {d[0]}; the export says valid until {d[1]}"
    if case_type == "expired_tenancy":
        end = next((n.get("end_date") for n in norm.values() if n.get("end_date")), None)
        if end:
            return f"Ended {end} on paper, still marked live"
    if case_type == "differs_from_ours":
        fields = re.findall(r"(?:^|; )(?:TOP RISK: )?([a-z_]+) differs from our (\S+?):", reason or "")
        if fields:
            names = [{"bank": "bank details", "bank_key": "bank details", "full_name": "full name"}.get(f, f.replace("_", " "))
                     for f, _ in fields]
            verb = "differ" if len(names) > 1 or names[0].endswith("s") else "differs"
            return f"{', '.join(names).capitalize()} {verb} from ours {fields[0][1]}"
    if case_type in ("maybe_in_ours", "ours_duplicate") and case_id:
        ids = _evidence_our_ids(con, run_id, case_id)
        if ids:
            who = ", ".join(f"{i} ({(_ours(con, run_id, i) or {}).get('full_name') or i})" for i in ids)
            return ("Matches two of ours: " if case_type == "ours_duplicate" else "May be ours: ") + who
    if case_type == "document_not_read":
        m = re.match(r"(?:\S*/)?(\S+) was not read", reason or "")
        if m:
            return f"{m.group(1)} was not read: open it yourself"
    if case_type == "columns_not_carried":
        m = re.match(r"(\d+) filled column\(s\) of (\S+) are not carried over: ([^;]+)", reason or "")
        if m:
            return f"{m.group(2)}: {m.group(1)} filled column(s) not carried over ({m.group(3)})"
    if case_type == "instruction_in_cell":
        m = re.match(r"(\d+) cell\(s\) of (\S+) read as an instruction", reason or "")
        if m:
            return f"{m.group(2)}: {m.group(1)} cell(s) read as an instruction to the software, not followed"
    if case_type == "table_not_read":
        m = re.match(r"(\S+) was not read \((\d+) rows", reason or "")
        if m:
            return f"{m.group(1)} was not read: {m.group(2)} rows are not in this migration"
        m = re.match(r"(\S+) was not read \(no rows could be read: ([^)]+)\)", reason or "")
        if m:
            return f"{m.group(1)} was not read: {m.group(2)}"
    if case_type == "registry_silent":
        return "The public register did not answer"
    text = re.sub(r"^(TOP RISK: |a person must decide: )", "", (reason or "").split("; ")[0])
    text = _PENCE.sub(lambda m: _pounds(int(m.group(1))), text)
    return text[:1].upper() + text[1:]


def items(con, run_id: str) -> list[dict]:
    """SPEC §13 To review: what waits for a person. One item per flagged case, and one per flagged
    staged record that no flagged case covers (a parse problem in its row, an unconfirmed payment)."""
    decided = decisions(con, run_id)
    items, covered = [], set()
    for c in _rows(con, "SELECT c.case_id, c.case_type, p.agent, p.model, p.action, p.rationale, p.rule_applied "
                       "FROM cases c LEFT JOIN proposals p ON p.run_id = c.run_id AND p.case_id = c.case_id "
                       "AND p.proposal_id = (SELECT MIN(proposal_id) FROM proposals q WHERE q.run_id = c.run_id "
                       "AND q.case_id = c.case_id) WHERE c.run_id = ? AND (c.status = 'flagged' OR c.case_id IN "
                       "(SELECT item FROM review_decisions WHERE run_id = c.run_id)) ORDER BY c.case_id", (run_id,)):
        recs = [f"{t}:{i}" for t, i in con.execute("SELECT table_name, record_id FROM case_records WHERE run_id = ? "
                                                   "AND case_id = ? ORDER BY 1, 2", (run_id, c["case_id"]))]
        covered.update(recs)
        reason = (c["rule_applied"] or "").split(": ", 1)[-1]
        items.append({"kind": "case", "key": c["case_id"], "case_id": c["case_id"], "case_type": c["case_type"],
                      "records": recs, "reason": reason, "suggested_by": "Identity agent" if c["agent"] == "identity"
                      else "code", "recommendation": c["rationale"] if c["rationale"] and c["rationale"] not in reason
                      else None, "decision": decided.get(c["case_id"]),
                      "names": {r: label(con, run_id, r) for r in recs},
                      "problem": problem(con, run_id, c["case_type"], recs, reason, c["case_id"])})
    for t in schema.TABLES:
        for rid, why in con.execute(f"SELECT id, review_reason FROM stg_{t} WHERE run_id = ? AND (review_status = 'flagged' "
                                    f"OR 'record:{t}:' || id IN (SELECT item FROM review_decisions WHERE run_id = ?)) "
                                    f"ORDER BY id", (run_id, run_id)):
            if f"{t}:{rid}" not in covered:
                key = f"record:{t}:{rid}"
                items.append({"kind": "record", "key": key, "case_type": None, "records": [f"{t}:{rid}"],
                              "reason": why or "taken as it is", "suggested_by": "code", "recommendation": None,
                              "decision": decided.get(key), "names": {f"{t}:{rid}": label(con, run_id, f"{t}:{rid}")},
                              "problem": problem(con, run_id, None, [f"{t}:{rid}"], why or "")})
    return items


def counts(con: sqlite3.Connection, run_id: str) -> tuple[int, int]:
    """(waiting, held): items with no decision, and items a person held."""
    its = items(con, run_id)
    return (sum(1 for i in its if not i["decision"]),
            sum(1 for i in its if i["decision"] and i["decision"]["choice"] == "hold"))
