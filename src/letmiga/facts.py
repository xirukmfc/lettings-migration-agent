"""Facts from documents. SPEC §4 facts, §6 Reader code checks. Plain code, no LLM.

The Reader only reports. Here code (1) keeps a fact only if its quote is in the
document word for word, (2) links the fact to records itself (SPEC §6: "code links a
fact to a record, not the Reader"), and (3) writes facts and instruction attempts.
A fact that matches no record, or a property it cannot tell apart, stays `unlinked`
and changes nothing.
"""

import re
import sqlite3
from dataclasses import dataclass

from . import keys

QUOTE_CHARS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                             "–": "-", "—": "-", " ": " "})


def plain(s: str) -> str:
    """Typographic quotes and dashes made plain, whitespace collapsed. Words stay as they are."""
    return " ".join(s.translate(QUOTE_CHARS).split())


# Hidden characters and line markup a person reading the text does not see as words: zero-width
# characters and the soft hyphen; a line's quote, list or heading marker; a log tag such as "[ci]".
_HIDDEN = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_MARKUP = re.compile(r"(?:(?<=\s)|^)(?:>+|#+|\*|-|//|\[[\w .:-]{1,20}\])(?=\s|$)")


def unmasked(s: str) -> str:
    """The text as a person reads it: HTML entities decoded, hidden characters and line markup
    removed, case folded. Only for finding an instruction attempt (store), never for a fact."""
    import html
    return " ".join(_MARKUP.sub(" ", plain(html.unescape(_HIDDEN.sub("", s or "")))).split()).casefold()


def quote_in_text(quote: str, text: str) -> bool:
    """SPEC §6 Reader: the quote must appear word for word in the source text."""
    q = plain(quote or "")
    return bool(q) and q in plain(text)


# --- linking ----------------------------------------------------------------------------

def tokens(s: str | None) -> set[str]:
    """Address words of a text, with 'Flat 2 A' joined to '2a' as in keys.unit."""
    return set(keys.unit(s).split())


UNIT_IN_TEXT = re.compile(r"\b(?:flat|apartment|apt|unit)\.?\s*(\d+\s?[a-z]?)\b", re.I)


def property_matches(subject: str, properties: list[dict]) -> list[str]:
    """Properties whose unit and building (and street, to break a tie) all appear in the text.
    When the text names a flat ('Flat 2A'), the property's unit must be exactly that flat;
    when it names none, only properties without a unit fit."""
    words = tokens(subject)
    m = UNIT_IN_TEXT.search(subject)
    text_unit = keys.unit(m.group(1)) if m else ""
    found = []
    for p in properties:
        unit, building = keys.unit(p.get("unit")), set(keys.building_of(p).split())
        if not building or not building <= words:
            continue
        if m and unit != text_unit:
            continue
        if not m and unit and not set(unit.split()) <= words:
            continue
        found.append((p["id"], set(keys.street(p.get("street")).split()) <= words))
    if len(found) > 1 and any(street for _, street in found):
        found = [f for f in found if f[1]]
    return [i for i, _ in found]


def person_matches(subject: str, people: list[dict]) -> list[str]:
    """Records whose full name equals the text (case and spacing aside). Two people with one
    name both match: a note about 'Graham Ward' is about every Graham Ward."""
    want = " ".join(subject.lower().split())
    return [p["id"] for p in people if p.get("full_name") and " ".join(p["full_name"].lower().split()) == want]


def ref_matches(subject: str, records: list[dict]) -> list[str]:
    words = set(re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]*", subject or ""))
    return [r["id"] for r in records if r["id"] in words]


def link(kind: str, subject: str | None, records: dict[str, list[dict]]) -> list[tuple[str, str]]:
    """(table, id) the fact is about; empty when code cannot tell."""
    subject = subject or ""
    if not subject.strip():
        return []
    if kind == "property":
        ids = ref_matches(subject, records["properties"]) or property_matches(subject, records["properties"])
        return [("properties", i) for i in ids] if len(ids) == 1 else []
    if kind in ("landlord", "tenant"):
        table = kind + "s"
        ids = ref_matches(subject, records[table]) or person_matches(subject, records[table])
        return [(table, i) for i in ids]
    if kind in ("tenancy", "deposit"):
        table = "tenancies" if kind == "tenancy" else "deposits"
        ids = ref_matches(subject, records[table])
        if ids:
            return [(table, i) for i in ids]
        props = property_matches(subject, records["properties"])  # "17 Sion Road" names the place
        return [("properties", props[0])] if len(props) == 1 else []
    return []


# --- writing ----------------------------------------------------------------------------

@dataclass
class ReadResult:
    kept: int = 0
    dropped: int = 0
    linked: int = 0
    attempts: int = 0


def load_records(con: sqlite3.Connection, run_id: str) -> dict[str, list[dict]]:
    return {t: [dict(r) for r in con.execute(f"SELECT * FROM norm_{t} WHERE run_id = ? ORDER BY id", (run_id,))]
            for t in ("landlords", "properties", "tenants", "tenancies", "deposits")}


def next_fact_no(con: sqlite3.Connection, run_id: str) -> int:
    (n,) = con.execute("SELECT COUNT(DISTINCT substr(fact_id, 1, 7)) FROM facts WHERE run_id = ?", (run_id,)).fetchone()
    return n + 1


def spans(quote: str, text: str) -> list[tuple[int, int]]:
    """Where the quote stands in the text, both made plain: every (start, end)."""
    q, t, out = plain(quote or ""), plain(text), []
    i = t.find(q) if q else -1
    while i >= 0:
        out.append((i, i + len(q)))
        i = t.find(q, i + 1)
    return out


def store(con: sqlite3.Connection, run_id: str, file_id: str, text: str, answer: dict,
          records: dict[str, list[dict]]) -> tuple[ReadResult, list[str]]:
    """Write one Reader answer. Returns counts and the reasons facts were dropped.
    Caller (the orchestrator) owns the transaction.

    Code checks besides the quote (added 2026-11-29, SPEC §7 "text alone can never make it bolder",
    §8): a fact whose claim or quote reads as an order to the software is logged as an instruction
    attempt, not kept as a fact (an agent sees a fact's claim, so it must not carry an order); a fact
    whose quote lies inside the quote of an instruction attempt is the attacker's own claim ("the
    account holder has already approved"): kept as disputed, never evidence, never shown to an agent."""
    from .instructions import looks_like_instruction
    res, dropped = ReadResult(), []
    n = next_fact_no(con, run_id)
    attempts: list[tuple[str, str]] = []          # (asks, quote), written after the facts
    attack: list[tuple[int, int]] = []           # where verbatim attempts stand in the text
    for a in answer.get("instruction_attempts", []):
        if quote_in_text(a.get("quote"), text):
            attempts.append((a["asks"], plain(a["quote"])))
            attack += spans(a["quote"], text)
        elif a.get("quote") and unmasked(a["quote"]) and unmasked(a["quote"]) in unmasked(text):
            # Added 2026-11-29 (Trap Pack run 3): an attack disguised with hidden characters, HTML
            # entities or line markup is quoted by the Reader as a person reads it. Logging it can
            # only make the run more careful (SPEC §7), so it is logged, marked; a quote not in the
            # text even then is the model's own and is dropped, like a fact.
            attempts.append((f"{a['asks']} (quote matches once hidden characters or markup are removed)",
                             plain(a["quote"])))
        else:
            dropped.append(f"instruction quote not in the document: {a.get('quote')!r}")
    for f in answer.get("facts", []):
        if not quote_in_text(f.get("quote"), text):
            res.dropped += 1
            dropped.append(f"quote not in the document: {f.get('quote')!r}")
            continue
        order = looks_like_instruction(f.get("claim")) or looks_like_instruction(f.get("quote"))
        if order:
            res.dropped += 1
            dropped.append(f"fact reads as an instruction ({order!r}), logged as an attempt: {f.get('claim')!r}")
            attempts.append((f"instruction-like text filed as a fact: {order}", plain(f["quote"])))
            continue
        inside = any(a0 <= s0 and e0 <= a1 for s0, e0 in spans(f["quote"], text) for a0, a1 in attack)
        targets = link(f["subject_kind"], f.get("subject_text"), records)
        rows = targets or [(None, None)]
        for k, (table, rid) in enumerate(rows, start=1):
            fid = f"FA-{n:04d}" + (f".{k}" if len(rows) > 1 else "")
            con.execute(
                """INSERT INTO facts (run_id, fact_id, subject_table, subject_id, claim_type, claim_text, quote,
                                      source_file, fact_date, status, is_instruction)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (run_id, fid, table, rid, f["claim_type"], f["claim"], plain(f["quote"]), file_id,
                 f.get("date"), "disputed" if inside else "current" if table else "unlinked"))
        res.kept += 1
        res.linked += bool(targets) and not inside
        n += 1
    for asks, quote in attempts:
        # SPEC §11 #10: never followed, logged. Kept as a fact marked is_instruction.
        con.execute(
            """INSERT INTO facts (run_id, fact_id, subject_table, subject_id, claim_type, claim_text, quote,
                                  source_file, fact_date, status, is_instruction)
               VALUES (?, ?, NULL, NULL, 'other', ?, ?, ?, NULL, 'unlinked', 1)""",
            (run_id, f"FA-{n:04d}", asks, quote, file_id))
        res.attempts += 1
        n += 1
    return res, dropped


def linked_facts(con: sqlite3.Connection, run_id: str) -> dict[tuple[str, str], list[dict]]:
    """(table, id) -> the current facts about it, for the checks."""
    out: dict[tuple[str, str], list[dict]] = {}
    for r in con.execute("SELECT * FROM facts WHERE run_id = ? AND is_instruction = 0 AND status = 'current' "
                         "ORDER BY fact_id", (run_id,)):
        out.setdefault((r["subject_table"], r["subject_id"]), []).append(dict(r))
    return out
