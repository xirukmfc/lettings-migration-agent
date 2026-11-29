"""Phase 2, Parse (table part). SPEC §3: reads `raw_*`, writes `field_map` and `norm_*`.

A field map says, for each source column, which target field it fills and with
which transform. It comes from the Mapper (SPEC §5, §6). This module only checks a
map and carries it out; it knows nothing about any export format (CLAUDE.md rule 8).
"""

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from typing import Callable

from . import keys, schema
from .intake import EXTRA_PREFIX
from .llm import in_order
from .transforms import NOT_YET, TRANSFORMS, clean, per_month, to_type

# Mapper call: (file name, headers, sample rows) -> response in the SPEC §6 Mapper format.
MapperFn = Callable[[str, list[str], list[dict]], dict | None]
SAMPLE_ROWS = 20  # SPEC §5 Mapper input
PROFILE_MAX_VALUES = 12  # a column with this many distinct values or fewer is shown value by value


def spread_sample(rows: list[dict], n: int = SAMPLE_ROWS) -> list[dict]:
    """The first rows and rows from across the file: a file sorted by kind (all landlords,
    then all tenants) must not look like one kind."""
    if len(rows) <= n:
        return rows
    head = rows[: n // 2]
    rest = rows[n // 2:]
    step = len(rest) / (n - len(head))
    return head + [rest[int(i * step)] for i in range(n - len(head))]


def profile(rows: list[dict], headers: list[str]) -> dict[str, dict]:
    """Per column: how many rows have a value, how many distinct values, and the values with
    their counts when there are few (a role or status column shows itself)."""
    out = {}
    for h in headers:
        counts: dict[str, int] = {}
        filled = 0
        for r in rows:
            v = clean(r.get(h))
            if v is None:
                continue
            filled += 1
            counts[v] = counts.get(v, 0) + 1
        p = {"filled": filled, "empty": len(rows) - filled, "distinct": len(counts)}
        if 0 < len(counts) <= PROFILE_MAX_VALUES:
            p["values"] = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
        out[h] = p
    return out


@dataclass
class Problem:
    file_id: str
    row_no: int | None
    source_field: str | None
    value: str | None
    error: str


@dataclass
class Mapping:
    source_field: str                  # the column, or "a + b" for columns joined
    target_table: str
    target_field: str
    transform: str
    sources: tuple[str, ...] = ()      # columns read; empty means (source_field,)
    join: str = " "
    values: dict | None = None         # cell value -> value, before the transform
    sign_by: dict | None = None        # {"field", "negative": [...], "positive": [...]}

    def as_dict(self) -> dict:
        d = {"source_field": self.source_field, "target": f"{self.target_table}.{self.target_field}",
             "transform": self.transform}
        if self.sources:
            d |= {"source_fields": list(self.sources), "join": self.join}
        if self.values is not None:
            d["values"] = self.values
        if self.sign_by is not None:
            d["sign_by"] = self.sign_by
        return d


# --- what one mapping reads (SPEC §6) ----------------------------------------------------
# Three ways a field can be written that one column and one transform do not cover. They are
# generic: each is checked against every value of the file, nothing is guessed.
#  - source_fields + join: a field written over several columns (forename + surname, address lines)
#  - values: the column's own words for the field's values ("finished" -> ended, "true" -> company);
#    every value the column holds must be listed
#  - sign_by: an amount written as a size, its direction in another column (credit / debit)

def sources(m: dict) -> list[str]:
    """The columns a mapping reads, in order."""
    fs = m.get("source_fields")
    if isinstance(fs, list) and fs:
        return [str(f) for f in fs]
    return [m.get("source_field")] if m.get("source_field") else []


def label(m: dict) -> str:
    """How a mapping is named in messages and in field_map: the column, or "a + b"."""
    return " + ".join(sources(m)) or str(m.get("source_field"))


def raw_text(row: dict, m: dict) -> str | None:
    cols = sources(m)
    if len(cols) == 1:
        return row.get(cols[0])
    parts = [clean(row.get(c)) for c in cols]
    parts = [p for p in parts if p]
    return (m.get("join") if isinstance(m.get("join"), str) else " ").join(parts) if parts else None


def _value_map(m: dict) -> dict[str, str] | None:
    vm = m.get("values")
    if not isinstance(vm, dict):
        return None
    return {(clean(str(k)) or "").lower(): ("" if v is None else str(v)) for k, v in vm.items()}


def read_value(row: dict, m: dict, ftype: str):
    """One cell (or joined cells) through the mapping to a typed value. Raises ValueError when
    it cannot be read: a value not in the value map, a direction not listed in sign_by."""
    s = clean(raw_text(row, m))
    if m.get("transform") == "company_if_filled":  # a company-name column: written for a company only
        return to_type("company" if s else "person", ftype)
    if s is None:
        return None
    vm = _value_map(m)
    if vm is not None:
        if s.lower() not in vm:
            raise ValueError(f"value {s!r} is not in the mapping's values")
        s = clean(vm[s.lower()])
        if s is None:
            return None
    v = to_type(TRANSFORMS[m.get("transform", "none")](s), ftype)
    sign = m.get("sign_by")
    if isinstance(sign, dict) and v is not None:
        d = (clean(row.get(sign.get("field"))) or "").lower()
        neg = {(clean(str(x)) or "").lower() for x in sign.get("negative", [])}
        pos = {(clean(str(x)) or "").lower() for x in sign.get("positive", [])}
        if d in neg:
            v = -abs(v)
        elif d in pos:
            v = abs(v)
        else:
            raise ValueError(f"direction {row.get(sign.get('field'))!r} in {sign.get('field')!r} is neither "
                             "positive nor negative in sign_by")
    return v


def uncovered_values(m: dict, rows: list[dict]) -> list[str]:
    """Values of the column a value map or a sign_by does not list. Every value must be listed."""
    out: list[str] = []
    vm = _value_map(m)
    if vm is not None:
        out += sorted({s for r in rows if (s := clean(raw_text(r, m))) and s.lower() not in vm})
    sign = m.get("sign_by")
    if isinstance(sign, dict):
        known = {(clean(str(x)) or "").lower() for x in sign.get("negative", []) + sign.get("positive", [])}
        out += sorted({d for r in rows if clean(raw_text(r, m)) and (d := clean(r.get(sign.get("field"))) or "")
                       .lower() not in known})
    return out


def sign_problem(m: dict, rows: list[dict]) -> str | None:
    """sign_by is for an amount written without a sign. A column that already holds negative
    amounts carries its own sign: a direction column on top could only flip it wrongly."""
    sign = m.get("sign_by")
    if not isinstance(sign, dict):
        return None
    if sign.get("field") in sources(m):
        return "sign_by.field is the amount column itself: it must name the column that says the direction"
    for r in rows:
        s = clean(raw_text(r, m))
        if s and (s.startswith("-") or s.startswith("(") or "-" in s.replace(" ", "")[:2]):
            return (f"the amount column already carries its sign (e.g. {s!r}): sign_by is only for an amount "
                    "written without one; drop sign_by")
    return None


def shape_problem(m: dict, headers: list[str] | None = None) -> str | None:
    """A mapping whose extra parts are malformed or name columns the file does not have."""
    fs = m.get("source_fields")
    if fs is not None and (not isinstance(fs, list) or len(fs) < 2 or not all(isinstance(f, str) and f for f in fs)):
        return "source_fields must list two or more columns (one column goes in source_field)"
    if "join" in m and not isinstance(m["join"], str):
        return "join must be a string, e.g. \" \" or \", \""
    if "values" in m and (not isinstance(m["values"], dict) or not m["values"]):
        return "values must map each cell value of the column to the value for the field"
    sign = m.get("sign_by")
    if sign is not None:
        if not isinstance(sign, dict) or not isinstance(sign.get("field"), str) \
                or not isinstance(sign.get("negative", []), list) or not isinstance(sign.get("positive", []), list) \
                or not (sign.get("negative") or sign.get("positive")):
            return 'sign_by must be {"field": <column>, "negative": [values], "positive": [values]}'
        if schema.field_type(m.get("target", "")) != "pence":
            return "sign_by is only for an amount (a pence field)"
    if headers is not None:
        for c in sources(m) + ([sign["field"]] if isinstance(sign, dict) else []):
            if c not in headers:
                return f"source field not in file: {c!r}"
    return None


def to_mapping(m: dict) -> Mapping:
    table, _, field = m.get("target", "").partition(".")
    fs = m.get("source_fields")
    return Mapping(label(m), table, field, m.get("transform", "none"),
                   tuple(fs) if isinstance(fs, list) and fs else (),
                   m.get("join") if isinstance(m.get("join"), str) else " ",
                   m.get("values") if isinstance(m.get("values"), dict) else None,
                   m.get("sign_by") if isinstance(m.get("sign_by"), dict) else None)


# --- field map --------------------------------------------------------------------------

def check_mapping(m: dict) -> str | None:
    """Why a single mapping from the Mapper is rejected, or None if it is fine. SPEC §6 code checks."""
    target = m.get("target", "")
    if schema.field_type(target) is None:
        return f"target not in schema: {target!r}"
    if (bad := shape_problem(m)) is not None:
        return bad
    t = m.get("transform", "none")
    if t in NOT_YET:
        return f"transform not supported yet: {t!r}"
    if t not in TRANSFORMS:
        return f"unknown transform: {t!r}"
    return None


SIGNED = {"pounds_to_pence", "negative_pounds_to_pence"}


def signed_targets(mappings: list[dict]) -> set[str]:
    """Money targets filled from several columns that together make one signed amount: a
    money-in column (pounds_to_pence) and a money-out column (negative_pounds_to_pence)."""
    cols: dict[str, list[dict]] = {}
    for m in mappings:
        cols.setdefault(m.get("target", ""), []).append(m)
    return {t for t, ms in cols.items()
            if len({label(m) for m in ms}) > 1 and schema.field_type(t) == "pence"
            and all(m.get("transform") in SIGNED for m in ms)
            and any(m.get("transform") == "negative_pounds_to_pence" for m in ms)}


SUMMARY_WORD = re.compile(r"^\s*(grand\s+)?(sub)?totals?\b", re.I)


def double_entry_problem(spec, headers: list[str], mappings: list[dict], rows: list[dict]) -> str | None:
    """SPEC §6 double_entry (decided 2026-11-29). A ledger in double entry writes each transaction
    twice: on the client's account and, the other way, on the bank account. The client side is the
    record; the bank lines are not money of their own. Code takes the Mapper's word only when every
    transaction holds a bank line and a client line and its lines add up to zero. Else None is not
    returned and every line is read as written (the money gate then sees the difference)."""
    if not isinstance(spec, dict):
        return "double_entry must be an object: {transaction, account, bank}"
    tx, acct, bank = spec.get("transaction"), spec.get("account"), spec.get("bank")
    if not (isinstance(tx, str) and isinstance(acct, str) and isinstance(bank, list) and bank
            and all(isinstance(b, str) and b.strip() for b in bank)):
        return "double_entry needs transaction (a column), account (a column) and bank (the bank account's values)"
    for col in (tx, acct):
        if col not in headers:
            return f"double_entry names {col!r}, which is not a column of this file"
    banks = {(clean(b) or "").lower() for b in bank}
    seen = {(clean(r.get(acct)) or "").lower() for r in rows}
    if not banks <= seen:
        return f"double_entry bank {sorted(banks - seen)} is not a value of {acct}"
    amounts = [m for m in mappings if m.get("target") == "ledger.amount"]
    if not amounts:
        return "double_entry needs the amount mapped to ledger.amount"
    groups: dict[str, list[tuple[bool, int | None]]] = defaultdict(list)
    for r in rows:
        total: int | None = 0
        for m in amounts:
            try:
                v = read_value(r, m, "pence")
            except (ValueError, KeyError):
                total = None
                break
            total += v or 0
        groups[clean(r.get(tx)) or ""].append(((clean(r.get(acct)) or "").lower() in banks, total))
    bad = [t for t, ls in groups.items()
           if not t or not any(b for b, _ in ls) or all(b for b, _ in ls)
           or any(a is None for _, a in ls) or sum(a for _, a in ls) != 0]
    if bad:
        return (f"{len(bad)} of {len(groups)} transactions in {tx} are not a balanced pair of a bank line and a "
                f"client line (e.g. {bad[0]!r}): this is not double entry with that bank account")
    # the bank's lines name no client: a line left out that names a landlord, tenancy or deposit is
    # money of a client, so the account named is not the bank (the two sides balance either way)
    refs = [m for m in mappings if m.get("target", "").partition(".")[2] in ("landlord_id", "tenancy_id", "deposit_id")]
    for r in rows:
        if (clean(r.get(acct)) or "").lower() not in banks:
            continue
        for m in refs:
            try:
                named = read_value(r, m, "ref")
            except (ValueError, KeyError):
                named = None
            if named:
                return (f"a line on {acct} {clean(r.get(acct))!r} names {m['target']} {named!r}: the bank's lines name "
                        "no client, so that is not the bank account")
    return None


def summary_row(data: dict, id_fields: list[str]) -> bool:
    """A TOTAL line under the data: a cell says 'Total' and the record's own id is missing or is
    that word. Its figures repeat the rows above, so it is no record."""
    words = [v for v in data.values() if isinstance(v, str) and SUMMARY_WORD.match(v)]
    if not words:
        return False
    ids = [clean(data.get(f)) for f in id_fields]
    return all(i is None or SUMMARY_WORD.match(i) for i in ids)


TRIAL_MAX_FAIL = 0.5  # a mapping that cannot read most of its cells is wrong, not the cells


def trial_failure(m: dict, rows: list[dict]) -> str | None:
    """SPEC §6 Mapper code check: the trial load passes. Unreadable single cells are kept and
    reported per row; a transform that fails on most non-empty cells is rejected."""
    ftype = schema.field_type(m["target"])
    filled = [r for r in rows if clean(raw_text(r, m)) is not None]
    if not filled:
        return None
    bad = 0
    for r in filled:
        try:
            read_value(r, m, ftype)
        except (ValueError, KeyError):
            bad += 1
    if bad / len(filled) > TRIAL_MAX_FAIL:
        return f"trial load failed: {bad} of {len(filled)} cells unreadable"
    return None


def missing_required(file_id: str, mappings: list[Mapping],
                     elsewhere: dict[str, set[str]] | None = None) -> list[Problem]:
    """SPEC §6 Mapper code check: required fields are covered, per table the file fills. A record
    may be assembled from several files (assemble): a field another file of the run fills for the
    same table counts (`elsewhere`)."""
    have: dict[str, set[str]] = defaultdict(set)
    for m in mappings:
        have[m.target_table].add(m.target_field)
    more = elsewhere or {}
    out = [Problem(file_id, None, None, f"{t}.{f}", "required field not covered")
           for t, fields in sorted(have.items()) for f in schema.REQUIRED.get(t, ())
           if f not in fields and f not in more.get(t, set())]
    t = have.get("tenancies", set())
    if "rent_amount" in t and not t & {"rent_frequency", "rent_monthly"}:
        out.append(Problem(file_id, None, None, "tenancies.rent_monthly",
                           "rent period unknown: monthly rent cannot be computed"))
    return out


def used_columns(mappings: list[Mapping], split: dict | None = None, double_entry: dict | None = None) -> set[str]:
    """SPEC §6 Columns not carried over: the columns the accepted mappings read. A mapping over
    several columns ("a + b") reads its parts; a sign column, the split_by column and the
    double_entry transaction and account columns are read too."""
    cols: set[str] = set()
    for m in mappings:
        cols |= set(m.sources or (m.source_field,))
        if isinstance(m.sign_by, dict):
            cols.add(m.sign_by.get("field"))
    if isinstance(split, dict):
        cols.add(split.get("field"))
    if isinstance(double_entry, dict):
        cols |= {double_entry.get("transaction"), double_entry.get("account")}
    return {c for c in cols if isinstance(c, str) and c}


def not_carried(headers: list[str], used: set[str], rows: list[dict]) -> list[dict]:
    """SPEC §6 Columns not carried over (added 2026-11-29): every column no accepted mapping reads,
    with how many rows fill it. Reported only: nothing is carried over or guessed."""
    return [{"column": h, "filled": sum(1 for r in rows if clean(str(r.get(h) or ""))), "rows": len(rows)}
            for h in headers if h not in used]


def store_field_map(con: sqlite3.Connection, run_id: str, file_id: str, headers: list[str],
                    response: dict, rows: list[dict] | None = None) -> tuple[list[Mapping], list[Problem]]:
    """Write one Mapper response to `field_map`; return the accepted mappings."""
    accepted, problems = [], []
    ms = [m for m in response.get("mappings", []) if isinstance(m, dict)]
    # One column per target field: of columns aimed at the same field, the most confident one
    # (then the first) is kept; the others are rejected, never left to overwrite it.
    best: dict[str, tuple[float, int]] = {}
    signed = signed_targets(ms)
    for i, m in enumerate(ms):
        conf = m.get("confidence") if isinstance(m.get("confidence"), (int, float)) else 0
        key = m.get("target", "")
        if key in signed:
            continue  # money in + money out into one signed amount: every column is kept
        if key not in best or conf > best[key][0]:
            best[key] = (conf, i)
    srcs = {i: label(m) for i, m in enumerate(ms)}
    rejected = {(x["source_field"], x["target"]): x["reason"] for x in response.get("code_rejected", [])}
    for i, m in enumerate(ms):
        src = label(m)
        reason = check_mapping(m)
        if reason is None and (src, m.get("target")) in rejected:  # checked against the other files
            reason = rejected[(src, m.get("target"))]
        winner = best.get(m.get("target", ""), (0, i))[1]
        if reason is None and winner != i:  # one value per field, even when one column is read twice
            reason = (f"target {m.get('target')} already filled by {srcs[winner]!r}" if srcs[winner] != src
                      else f"column {src!r} already fills {m.get('target')} with another transform")
        if reason is None:
            reason = shape_problem(m, headers)
        if reason is None and rows:
            reason = trial_failure(m, rows)
        if reason is None and rows and (why := sign_problem(m, rows)):
            # the amounts carry their own sign: read them as written, without the direction column
            m = {k: v for k, v in m.items() if k != "sign_by"}
            problems.append(Problem(file_id, None, src, None, f"sign_by not used: {why}"))
        table, _, field = m.get("target", "").partition(".")
        mp = to_mapping(m)
        detail = {k: v for k, v in mp.as_dict().items() if k in ("source_fields", "join", "values", "sign_by")}
        con.execute(
            """INSERT INTO field_map (run_id, file_id, source_field, target_table, target_field,
                                      transform, confidence, status, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, file_id, src, table, field, m.get("transform", "none"), m.get("confidence"),
             "rejected" if reason else "accepted", json.dumps(detail, ensure_ascii=False) if detail else None),
        )
        if reason:
            problems.append(Problem(file_id, None, src, None, f"mapping rejected: {reason}"))
        else:
            accepted.append(mp)
    return accepted, problems


# --- applying the map -------------------------------------------------------------------

def convert(raw: str | None, transform: str, ftype: str):
    """Source cell -> typed value. Raises ValueError when the cell cannot be read."""
    s = clean(raw)
    if s is None:
        return None
    return to_type(TRANSFORMS[transform](s), ftype)


_UNIT_FIRST = re.compile(r"^\s*((?:flat|apartment|apt|unit|room|studio|suite|maisonette)\.?\s+[\w/-]+)\s*(?:,\s*(.+))?$",
                         re.I)


# "2003, The Robinson Building": a bare number before a named building is the flat in it. A name
# before a number ("Felix Court, 23A") is a building and its street number: left as it is.
_NUMBER_THEN_NAME = re.compile(r"^\s*(\d+[A-Za-z]?)\s*,\s*([A-Za-z].*)$")


def derive(table: str, rec: dict) -> None:
    """Fields computed from other fields of the same record."""
    # SPEC §4 rent_monthly; SPEC §11 #6 weekly rent x 52 / 12
    # SPEC §6 split_address: a flat written inside the building cell ("Flat 29, Raphael Court",
    # "Flat 3, 7") when the file has no unit column: the leading unit goes to `unit`
    if table == "properties" and not rec.get("unit") and rec.get("building_no"):
        m = _UNIT_FIRST.match(rec["building_no"]) or _NUMBER_THEN_NAME.match(rec["building_no"])
        if m:
            rec["unit"], rec["building_no"] = m.group(1).strip(), (m.group(2) or "").strip() or None
    if table == "tenancies" and rec.get("rent_monthly") is None:
        if rec.get("rent_amount") is not None and rec.get("rent_frequency") is not None:
            rec["rent_monthly"] = per_month(rec["rent_amount"], rec["rent_frequency"])


def check_shape(file_id: str, row_no: int, headers: list[str], data: dict) -> Problem | None:
    """A row with fewer or more cells than the header is reported. Its record is still
    made (nothing is dropped), but the missing cells are not silently read as blank."""
    have = sum(1 for h in headers if h in data)
    extra = sum(1 for k in data if k.startswith(EXTRA_PREFIX))
    if have == len(headers) and not extra:
        return None
    cells = list(data.values())
    return Problem(file_id, row_no, None, json.dumps(cells, ensure_ascii=False),
                   f"row has {have + extra} cells, header has {len(headers)}")


NOT_ROUTED = "row not routed"
CONTRA = "the bank side of a double-entry transaction; its client side is the record"


def check_split(split: dict | None, headers: list[str]) -> str | None:
    """SPEC §6 Mapper split_by: {"field": <header>, "values": {<cell value>: <table>}}."""
    if not split:
        return None
    if not isinstance(split, dict) or split.get("field") not in headers:
        return f"split_by field not in the file: {split.get('field') if isinstance(split, dict) else split!r}"
    values = split.get("values")
    if not isinstance(values, dict) or not values or any(t not in schema.TABLES for t in values.values()):
        return f"split_by values must map cell values to tables of {sorted(schema.TABLES)}"
    return None


def tables_for(role_table: str, role_tables: set[str], mapped: set[str]) -> set[str]:
    """A row routed to one table also fills the link tables that point at it (a tenant row
    fills tenancy_tenants.tenant_id), never another role's table."""
    out = {role_table}
    for t in mapped - role_tables:
        if any(src == t and target == role_table for (src, _), target in schema.REFERENCES.items()):
            out.add(t)
    return out


def normalise_file(con: sqlite3.Connection, run_id: str, file_id: str, headers: list[str],
                   mappings: list[Mapping], split: dict | None = None,
                   home: set[str] | None = None, enrich: set[str] | None = None,
                   skip: set[str] | None = None, double_entry: dict | None = None) -> tuple[dict[str, int], list[Problem]]:
    """Carry out a file's mappings, row by row. `home`: the tables the file is about; a record of
    another table (a deposit beside its tenancy) is made only when the row fills it. `enrich`:
    tables this call may only add fields to, by id, never make records of (their own file makes
    them); `skip`: tables left for another call."""
    by_table: dict[str, list[Mapping]] = defaultdict(list)
    for m in mappings:
        if m.target_table not in (skip or set()):
            by_table[m.target_table].append(m)
    spec = {id(m): m.as_dict() for m in mappings}
    spellings: dict = {}   # _by_spelling: the other files' ids, by their form
    routes = {str(k).strip().lower(): v for k, v in (split or {}).get("values", {}).items()}
    role_tables = set(routes.values())
    id_fields = [(m.sources or (m.source_field,))[0] for m in mappings if m.target_field == "id"]
    combined = signed_targets([spec[id(m)] for m in mappings])

    counts: dict[str, int] = defaultdict(int)
    problems: list[Problem] = []
    rows = con.execute(
        "SELECT row_no, data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no",
        (run_id, file_id),
    ).fetchall()

    banks = {(clean(b) or "").lower() for b in (double_entry or {}).get("bank", [])}
    for row_no, data in rows:
        data = json.loads(data)
        if summary_row(data, id_fields):
            problems.append(Problem(file_id, row_no, None, json.dumps(list(data.values())[:3]),
                                    f"{NOT_ROUTED}: a total line, not a record"))
            continue
        if banks and (clean(data.get(double_entry["account"])) or "").lower() in banks:
            problems.append(Problem(file_id, row_no, double_entry["account"], clean(data.get(double_entry["transaction"])),
                                    f"{NOT_ROUTED}: {CONTRA}"))
            continue
        if (bad := check_shape(file_id, row_no, headers, data)) is not None:
            problems.append(bad)
        tables = set(by_table)
        if split:  # SPEC §6 split_by: one file, rows of several kinds told apart by a column
            role = clean(data.get(split["field"])) or ""
            target = routes.get(role.lower())
            if target is None:
                problems.append(Problem(file_id, row_no, split["field"], role,
                                        f"{NOT_ROUTED}: {split['field']} {role!r} is not in split_by"))
                continue
            tables = tables_for(target, role_tables, set(by_table))
        for table, ms in by_table.items():
            if table not in tables:
                continue
            rec: dict = {}
            row_problems: list[Problem] = []
            for m in ms:
                try:
                    v = read_value(data, spec[id(m)], schema.field_type(f"{table}.{m.target_field}"))
                except ValueError as e:
                    v = None
                    row_problems.append(Problem(file_id, row_no, m.source_field, raw_text(data, spec[id(m)]), str(e)))
                if f"{table}.{m.target_field}" in combined:  # money in + money out: one signed amount
                    if v is not None:
                        rec[m.target_field] = (rec.get(m.target_field) or 0) + v
                    else:
                        rec.setdefault(m.target_field, None)
                else:
                    rec[m.target_field] = v
            if home is not None and table not in home and _empty_beside(table, rec, data, ms, spec):
                continue  # e.g. a tenancy with no deposit: no empty deposit record
            if table not in LINK_TABLES and not rec.get("id") and _empty_beside(table, rec, data, ms, spec):
                continue  # no id and nothing but references written: this row is no record of this table
            alias = rec.pop(schema.ALT_ID, None)
            derive(table, rec)
            wanted = rec.get("id")
            known = _by_alias(con, run_id, table, wanted) if wanted else None
            if known is not None:  # this file names the record by its other identifier
                wanted = rec["id"] = known
            other = _from_other_file(con, run_id, table, wanted, file_id) if wanted else None
            if other is None and wanted and (spelt := _by_spelling(con, run_id, table, wanted, file_id, spellings)):
                wanted = rec["id"] = spelt   # the record another file holds, its id written another way
                other = _from_other_file(con, run_id, table, wanted, file_id)
            if other is not None:
                conflicts = _conflicts(table, other, rec)
                if not conflicts:  # SPEC §6 assembly: the same record, its fields in several files
                    _assemble(con, run_id, table, other, rec)
                    con.execute("INSERT INTO assembled (run_id, file_id, row_no, table_name, record_id) "
                                "VALUES (?, ?, ?, ?, ?)", (run_id, file_id, row_no, table, other["id"]))
                    problems += [Problem(other["source_file"], other["source_row"], f"{file_id}: {p.source_field}",
                                         p.value, p.error) for p in row_problems]
                    continue
                row_problems.append(Problem(
                    file_id, row_no, None, wanted,
                    f"{table} {wanted!r} is also in {other['source_file']} with other values "
                    f"({'; '.join(conflicts)}): kept apart, not assembled"))
            if enrich and table in enrich:  # only adds to records another file made: never a new one
                if other is None:
                    row_problems.append(Problem(file_id, row_no, None, wanted,
                                                f"no {table} record {wanted!r} to add these fields to"))
                problems += [Problem(p.file_id, p.row_no, p.source_field, p.value,
                                     p.error.replace("kept apart, not assembled", "these values not used"))
                             for p in row_problems]
                continue
            problems += row_problems
            rec["id"] = unique_id(con, run_id, table, wanted or f"{file_id}:{row_no}", file_id, row_no, problems)
            insert(con, run_id, table, rec, file_id, row_no)
            if alias and alias != rec["id"]:
                con.execute("INSERT INTO id_aliases (run_id, table_name, alias, record_id) VALUES (?, ?, ?, ?)",
                            (run_id, table, alias, rec["id"]))
            counts[table] += 1
    return dict(counts), problems


def _by_spelling(con, run_id: str, table: str, rid: str, file_id: str, cache: dict) -> str | None:
    """The id of the one record another file holds whose id is this one written another way
    (keys.record_id: 'P-1' for 'P-001'). None when no record or more than one has that form.
    `cache` keeps the forms of the other files' ids for the file being read: they do not change
    while it is read."""
    if table not in cache:
        forms: dict[str, set[str]] = defaultdict(set)
        for (i,) in con.execute(f"SELECT id FROM norm_{table} WHERE run_id = ? AND source_file != ?", (run_id, file_id)):
            forms[keys.record_id(i)].add(i)
        cache[table] = forms
    found = cache[table].get(keys.record_id(rid), set())
    return next(iter(found)) if len(found) == 1 else None


def _holds(ids: dict[str, set[str]], table: str, v: str) -> bool:
    """A value names a record of the table: as written, or as its id written another way."""
    if v in ids.get(table, ()):
        return True
    forms = ids.setdefault(f"{table}#forms", {keys.record_id(i) for i in ids.get(table, ())})
    return keys.record_id(v) in forms


def _repoint_spellings(con, run_id: str) -> None:
    """A reference with a record's id written another way (keys.record_id: 'L-2' for 'L-002') is
    re-pointed to that id. Only where the value is not itself an id of the table, and its form
    names exactly one record. The raw row keeps the value as written."""
    forms_of: dict[str, dict[str, set[str]]] = {}
    for (table, field), to in schema.REFERENCES.items():
        missing = [v for (v,) in con.execute(
            f"SELECT DISTINCT {field} FROM norm_{table} WHERE run_id = ? AND {field} IS NOT NULL "
            f"AND {field} NOT IN (SELECT id FROM norm_{to} WHERE run_id = ?)", (run_id, run_id))]
        if not missing:
            continue
        if to not in forms_of:
            forms: dict[str, set[str]] = defaultdict(set)
            for (i,) in con.execute(f"SELECT id FROM norm_{to} WHERE run_id = ?", (run_id,)):
                forms[keys.record_id(i)].add(i)
            forms_of[to] = forms
        for v in missing:
            found = forms_of[to].get(keys.record_id(v), set())
            if len(found) == 1:
                con.execute(f"UPDATE norm_{table} SET {field} = ? WHERE run_id = ? AND {field} = ?",
                            (next(iter(found)), run_id, v))


def _by_alias(con, run_id: str, table: str, name: str) -> str | None:
    """The id of the record this name is another identifier of, when exactly one record has it."""
    if table not in schema.ALIAS_TABLES:
        return None
    rows = con.execute("SELECT DISTINCT record_id FROM id_aliases WHERE run_id = ? AND table_name = ? AND alias = ?",
                       (run_id, table, name)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _repoint_aliases(con, run_id: str) -> None:
    """A reference written with a record's other identifier is re-pointed to the record's id.
    Only where the value is not itself an id of that table, and the alias names one record."""
    for (table, field), to in schema.REFERENCES.items():
        if to not in schema.ALIAS_TABLES:
            continue
        con.execute(
            f"""UPDATE norm_{table} SET {field} = (
                    SELECT MIN(a.record_id) FROM id_aliases a WHERE a.run_id = norm_{table}.run_id
                    AND a.table_name = ? AND a.alias = norm_{table}.{field})
                WHERE run_id = ? AND {field} IS NOT NULL
                AND {field} NOT IN (SELECT id FROM norm_{to} WHERE run_id = ?)
                AND (SELECT COUNT(DISTINCT a.record_id) FROM id_aliases a WHERE a.run_id = norm_{table}.run_id
                     AND a.table_name = ? AND a.alias = norm_{table}.{field}) = 1""",
            (to, run_id, run_id, to))


def _empty_beside(table: str, rec: dict, data: dict | None = None, ms: list | None = None,
                  spec: dict | None = None) -> bool:
    """A record of a second table in the row (a deposit beside its tenancy) with nothing in it but
    references. Judged on the cells as written: a cell that says something ("None" in a scheme
    column) keeps the record even when the mapping reads it as empty, since that is what it says
    about the record. A link table holds only references, so it is never empty in this sense."""
    refs = {f for (t, f) in schema.REFERENCES if t == table} | {"id"}
    content = [f for f in rec if f not in refs]
    if not content:
        return False
    if data is not None and ms is not None and spec is not None:
        return not any(clean(raw_text(data, spec[id(m)])) for m in ms if m.target_field not in refs)
    return all(rec[f] is None for f in content)


def _from_other_file(con, run_id: str, table: str, rid: str, file_id: str) -> dict | None:
    cols = ["source_file", "source_row"] + list(schema.TABLES[table])
    row = con.execute(f"SELECT {', '.join(cols)} FROM norm_{table} WHERE run_id = ? AND id = ? AND source_file != ?",
                      (run_id, rid, file_id)).fetchone()
    return dict(zip(cols, row)) if row else None


def _same(a, b, field: str | None = None) -> bool:
    if field == "full_name" and keys.same_name(str(a), str(b)):   # 'SMITH, Karen' in another file
        return True
    return " ".join(str(a).lower().split()) == " ".join(str(b).lower().split())


def _conflicts(table: str, old: dict, new: dict) -> list[str]:
    """Fields both files fill with different values. Then the two rows may be two records that
    share an id (two branches numbered alike): never assembled, a person looks."""
    return [f"{f}: {old[f]!r} / {v!r}" for f, v in new.items()
            if f != "id" and f in old and v is not None and old[f] is not None and not _same(old[f], v, f)]


def _assemble(con, run_id: str, table: str, old: dict, new: dict) -> None:
    fill = {f: v for f, v in new.items() if f != "id" and v is not None and old.get(f) is None}
    merged = {**{f: old[f] for f in schema.TABLES[table]}, **fill}
    derive(table, merged)  # a field computed from parts that came from two files (rent and its period)
    fill |= {f: v for f, v in merged.items() if old.get(f) is None and v is not None and f not in fill}
    if fill:
        con.execute(f"UPDATE norm_{table} SET {', '.join(f'{f} = ?' for f in fill)} WHERE run_id = ? AND id = ?",
                    [*fill.values(), run_id, old["id"]])


def unique_id(con, run_id, table, wanted, file_id, row_no, problems) -> str:
    """The record id is its source ref. A repeated ref is kept apart, never overwritten."""
    rid, n = wanted, 1
    while con.execute(f"SELECT 1 FROM norm_{table} WHERE run_id = ? AND id = ?", (run_id, rid)).fetchone():
        n += 1
        rid = f"{wanted}#{n}"
    if n > 1:
        problems.append(Problem(file_id, row_no, None, wanted, f"repeated {table} id, stored as {rid!r}"))
    return rid


def insert(con, run_id, table, rec, file_id, row_no) -> None:
    fields = list(schema.TABLES[table])
    cols = ["run_id", "source_file", "source_row"] + fields
    vals = [run_id, file_id, row_no] + [rec.get(f) for f in fields]
    con.execute(f"INSERT INTO norm_{table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)


# --- checks across files ---------------------------------------------------------------
# SPEC §6 Mapper code checks, across files. The Mapper sees one file; whether a column really
# points at records held in another file can only be seen once every file has an answer.

LINK_TABLES = {"tenancy_tenants"}
REFERENCED = {to for to in schema.REFERENCES.values()}   # tables other records point at
KIND_TABLES = {"contacts": {"landlords", "tenants"}, "balances": {"balances", "client_balances"},
               "tenancy_tenants": {"tenancy_tenants"}}
REF_MIN_MATCH = 0.8  # share of a reference column's values that must be ids held by another file


def home_tables(response: dict) -> set[str]:
    """The tables a file is about (by its kind), among those it fills."""
    kind = response.get("file_kind") or ""
    targets = {m.get("target", "").partition(".")[0] for m in response.get("mappings", [])}
    return KIND_TABLES.get(kind, {kind}) & targets


def _column(rows: list[dict], m: dict) -> list[str]:
    out = []
    for r in rows:
        try:
            v = read_value(r, m, "ref")
        except (ValueError, KeyError):
            continue
        if v is not None:
            out.append(v.strip())
    return out


def pounds_to_pence_or_none(raw: str | None) -> int | None:
    s = clean(raw)
    if s is None:
        return None
    try:
        return TRANSFORMS["pounds_to_pence"](s)
    except ValueError:
        return None


def cross_file_problems(answers: list[tuple], rows_of: Callable[[str], list[dict]]) -> dict[str, list[dict]]:
    """Per file: mappings that do not fit with the other files, each with the reason in words the
    Mapper can act on. answers: (file_id, name, headers, response). An item marked `advice` goes to
    the Mapper's second round only: code rejects nothing for it (a required field not covered, a
    money column left out, a link to records no file holds)."""
    live = [(fid, name, r) for fid, name, _, r in answers
            if r and r.get("file_kind") != "unknown" and isinstance(r.get("mappings"), list)]
    owner: dict[str, list[str]] = defaultdict(list)          # table -> files it comes from
    ids: dict[str, set[str]] = defaultdict(set)              # table -> ids those files hold
    for fid, name, r in live:
        for t in home_tables(r):
            owner[t].append(name)
            for m in r["mappings"]:
                if m.get("target") in (f"{t}.id", f"{t}.{schema.ALT_ID}"):  # either name of the record
                    ids[t] |= set(_column(rows_of(fid), m))
    has_bank = any(m.get("target", "").startswith("balances.") for _, _, r in live for m in r["mappings"])

    out: dict[str, list[dict]] = defaultdict(list)
    by_id = {fid: set() for fid, _, _ in live}
    for fid, _, r in live:
        for m in r["mappings"]:
            t, _, f = m.get("target", "").partition(".")
            if f == "id":
                by_id[fid].add(t)
    for fid, name, r in live:
        home = home_tables(r)
        rows = rows_of(fid)
        mine = defaultdict(set)
        for m in r["mappings"]:
            t, _, f = m.get("target", "").partition(".")
            mine[t].add(f)
        # required fields of the tables the file is about (other files count only when the record
        # is assembled by its id from both)
        for t in sorted(home):
            have = set(mine[t])
            if "id" in have:
                for ofid, _, o in live:
                    if ofid != fid and t in by_id[ofid]:
                        have |= {m.get("target", "").partition(".")[2] for m in o["mappings"]
                                 if m.get("target", "").startswith(t + ".")}
            missing = [f for f in schema.REQUIRED.get(t, ()) if f not in have]
            if missing:
                hint = ("; if the lines name a bank account rather than a client, this file is the bank "
                        "statement and belongs in balances.*" if t == "client_balances" and not has_bank else "")
                out[fid].append({"source_field": "", "target": f"{t}.{missing[0]}", "advice": True,
                                 "reason": f"{t} needs {', '.join(missing)}, and no column of this file is mapped "
                                           f"there{hint}"})
        # a required field empty in some rows, while another column is written in just those rows,
        # and reads as that field there. A field filled by several columns (money in / money out)
        # is empty only where all of them are.
        by_target: dict[str, list[dict]] = defaultdict(list)
        for m in r["mappings"]:
            by_target[m.get("target", "")].append(m)
        for target, ms in by_target.items():
            t, _, f = target.partition(".")
            if t not in home or f == "id" or f not in schema.REQUIRED.get(t, ()) or not rows:
                continue
            empty = [row for row in rows if all(clean(raw_text(row, x)) is None for x in ms)]
            if not empty or len(empty) == len(rows):
                continue
            m = ms[0]
            used = {c for x in ms for c in sources(x)}
            busy = {c for x in r["mappings"] if x.get("target", "").endswith(".id")
                    or (tuple(x.get("target", "").split(".")) in schema.REFERENCES) for c in sources(x)}
            for col in rows[0]:
                if col in used or col in busy:
                    continue
                written = [row for row in empty if clean(row.get(col))]
                if len(written) / len(empty) < REF_MIN_MATCH:
                    continue
                probe = {"source_field": col, "target": target, "transform": m.get("transform", "none")}
                readable = 0
                for row in written:
                    try:
                        read_value(row, probe, schema.field_type(target))
                        readable += 1
                    except (ValueError, KeyError):
                        pass
                filled = len(written)
                if readable / filled >= REF_MIN_MATCH:
                    out[fid].append({"source_field": label(m), "target": m["target"], "advice": True, "reason":
                                     f"{m['target']} is empty in {len(empty)} of {len(rows)} rows, and column "
                                     f"{col!r} is written in {filled} of those rows: if it holds that field for them, "
                                     f"join it in (source_fields, the empty parts are skipped) or map it there"})
                    break
        # nothing says person or company, while a column is written for some landlords only and is
        # part of the name or reads as a company name: it may say who is a company
        if "landlords" in home and rows:
            kind_m = next((x for x in r["mappings"] if x.get("target") == "landlords.kind"), None)
            kind_set = kind_m is not None and any(clean(raw_text(row, kind_m)) for row in rows)
            if not kind_set:
                in_name = {c for x in r["mappings"] if x.get("target") == "landlords.full_name" for c in sources(x)}
                for col in rows[0]:
                    n = sum(1 for row in rows if clean(row.get(col)))
                    named = re.search(r"compan|business|organi[sz]ation|firm", col, re.I)
                    if 0 < n < len(rows) and (col in in_name or named):
                        out[fid].append({"source_field": col, "target": "landlords.kind", "advice": True, "reason":
                                         f"nothing says which landlords are companies, and column {col!r} is written "
                                         f"for {n} of {len(rows)} landlords only: if it is a company name, map it to "
                                         "landlords.kind as well, with the transform company_if_filled (a column may "
                                         "fill two fields: keep it in the name too)"})
                        break
        # an amount column read, and another money column left out beside it (money in / money out)
        if "ledger" in home:
            amount = [m for m in r["mappings"] if m.get("target") == "ledger.amount"]
            used = {c for m in r["mappings"] for c in sources(m)} | \
                   {m["sign_by"]["field"] for m in amount if isinstance(m.get("sign_by"), dict)}
            for col in (rows[0].keys() if rows else []):
                if col in used or not amount:
                    continue
                beside = 0
                for row in rows:
                    try:
                        here = pounds_to_pence_or_none(row.get(col))
                        got = sum((read_value(row, m, "pence") or 0) for m in amount)
                    except (ValueError, KeyError):
                        continue
                    if here and not got:
                        beside += 1
                if beside >= max(1, len(rows) // 20):
                    out[fid].append({"source_field": col, "target": "ledger.amount", "advice": True, "reason":
                                     f"column {col!r} holds amounts in {beside} rows where the mapped amount is empty "
                                     "or zero, and is not mapped: if it is money out, map it to ledger.amount with "
                                     "negative_pounds_to_pence beside the money-in column (no sign_by)"})
        # the ids of this file's records are another table's ids: the file holds more fields of
        # those records (an address file keyed by the landlord ref), not records of its own kind
        for t in sorted(home):
            idm = next((x for x in r["mappings"] if x.get("target") == f"{t}.id"), None)
            keys = _column(rows, idm) if idm else []
            if not keys:
                continue
            for other_t, other_ids in ids.items():
                # only a table other records point at has ids worth matching: a client balance line
                # is not something a file refers to, so its "ids" never make another file its kind
                if other_t == t or other_t not in REFERENCED or not other_ids or name in owner.get(other_t, []):
                    continue
                own_elsewhere = {v for ofid, _, o in live if ofid != fid and t in home_tables(o)
                                 for x in o["mappings"] if x.get("target") == f"{t}.id" for v in _column(rows_of(ofid), x)}
                hit = sum(1 for v in keys if v in other_ids)
                if hit / len(keys) >= REF_MIN_MATCH and sum(1 for v in keys if v in own_elsewhere) / len(keys) < 0.2:
                    link = next((f"{t}.{f}" for (tt, f), to in schema.REFERENCES.items() if tt == t and to == other_t), None)
                    whole = (f"if the lines hold more fields of those {other_t} records, use file_kind "
                             f"{other_t!r} and map the columns to {other_t}.*")
                    advice = (f"if each line is a {t} record that names its {other_t}, map this column to {link}, "
                              f"not to {t}.id; {whole}" if link else f"{whole}")
                    out[fid].append({"source_field": label(idm), "target": idm["target"], "reason":
                                     f"{hit} of {len(keys)} of these ids are ids of {other_t} held in "
                                     f"{', '.join(owner[other_t])}, not of {t}: {advice}"})
                    break
        # a column joined into one field and also filling another field of the same table
        for m in r["mappings"]:
            if len(sources(m)) < 2:
                continue
            t = m.get("target", "").partition(".")[0]
            for o in r["mappings"]:
                if o is m or o.get("target", "").partition(".")[0] != t:
                    continue
                if schema.field_type(o.get("target", "")) in ("kind", "status", "bool", "frequency"):
                    continue  # read for what it says (a company name says "company"), not for its text
                both = set(sources(m)) & set(sources(o))
                if both:
                    out[fid].append({"source_field": label(m), "target": m["target"], "reason":
                                     f"column {sorted(both)[0]!r} is joined into {m['target']} and also fills "
                                     f"{o['target']}: a column is one value; join only the columns that together "
                                     "write this one field"})
                    break
        for m in r["mappings"]:
            table, _, field = m.get("target", "").partition(".")
            if table not in schema.TABLES:
                continue
            # a table with a file of its own is filled only from that file
            others = [n for n in owner.get(table, []) if n != name]
            if table not in home and table not in LINK_TABLES and others:
                # a file may add fields to records another file holds, when it names them by their
                # id: the rows are then assembled (normalise_file). It may not make records of its own.
                idm = next((x for x in r["mappings"] if x.get("target") == f"{table}.id"), None)
                keys = _column(rows, idm) if idm else []
                adds = any(x.get("target", "").startswith(table + ".") and x.get("target") != f"{table}.id"
                           for x in r["mappings"])
                if adds and keys and ids.get(table) \
                        and sum(1 for v in keys if v in ids[table]) / len(keys) >= REF_MIN_MATCH:
                    continue
                refs = [f"{t}.{f}" for (t, f), to in schema.REFERENCES.items() if to == table and t in home]
                if field == "id":
                    hint = (f"; if this column only points at a {table} record, map it to {' or '.join(refs)}"
                            if refs else "; leave it unmapped")
                else:
                    hint = (f"; if this file holds more fields of those {table} records, map the column with "
                            f"their ref to {table}.id as well: rows with the same id are joined into one record")
                out[fid].append({"source_field": label(m), "target": m["target"],
                                 "reason": f"{table} records come from {', '.join(others)}: this file must not "
                                           f"create {table} records of its own{hint}"})
                continue
            # a reference points at records another file holds
            to = schema.REFERENCES.get((table, field))
            if to is None or (table not in home and table not in LINK_TABLES):
                continue
            if not owner.get(to):  # a reference to records no file holds
                if table in LINK_TABLES and to in {"tenants", "tenancies"}:
                    out[fid].append({"source_field": label(m), "target": m["target"], "advice": True, "reason":
                                     f"this points at {to}, but no file holds {to}: if this file holds the {to} "
                                     f"themselves (names, emails, phones), use file_kind {to!r}, map them to "
                                     f"{to}.* and keep the links in {table}.*"})
                continue
            if not ids.get(to):
                continue
            values = _column(rows_of(fid), m)
            if not values:
                continue
            hit = sum(1 for v in values if _holds(ids, to, v))
            if hit / len(values) >= REF_MIN_MATCH:
                continue
            # one column that names a record of one of two tables (a ledger line posted to a tenancy
            # or to a landlord): fine when it is mapped to both reference fields; code then keeps
            # each value only in the field whose table holds it (write: _clear_shared_refs)
            shared = None
            for (t2, f2), to2 in schema.REFERENCES.items():
                if t2 != table or f2 == field or not ids.get(to2):
                    continue
                hit2 = sum(1 for v in values if not _holds(ids, to, v) and _holds(ids, to2, v))
                if (hit + hit2) / len(values) >= REF_MIN_MATCH:
                    shared = (f2, to2, hit2)
                    break
            if shared:
                f2, to2, hit2 = shared
                if any(x.get("target") == f"{table}.{f2}" and sources(x) == sources(m) for x in r["mappings"]):
                    continue
                out[fid].append({"source_field": label(m), "target": m["target"], "reason":
                                 f"{hit} of {len(values)} values are ids of {to} and {hit2} are ids of {to2}: this "
                                 f"column names one or the other. Map it to both {table}.{field} and {table}.{f2}; "
                                 "code keeps each value in the field whose table holds it"})
                continue
            miss = next(v for v in values if not _holds(ids, to, v))
            reason = (f"only {hit} of {len(values)} values are ids of {to} held in "
                      f"{', '.join(owner[to])} (e.g. {miss!r} is not): this column points at something else")
            if table == "client_balances" and not has_bank:
                reason += ("; no file is mapped to balances.*: if these lines name a bank account rather than "
                           "a client, this file is the bank statement and belongs in balances.*")
            out[fid].append({"source_field": label(m), "target": m["target"], "reason": reason})
    return dict(out)


# --- phase entry point ------------------------------------------------------------------

@dataclass
class ParseResult:
    counts: dict[str, int]
    problems: list[Problem]


def ask_mapper(con: sqlite3.Connection, run_id: str, mapper: MapperFn) -> list[tuple]:
    """Phase 2, first half: ask the Mapper about every table file. Reads only, so no write
    transaction is open while the model works (the run screen sees each call as it ends).

    Then the answers are checked across files (cross_file_problems). A file with problems is
    sent back to the Mapper once, with the reasons. What still does not fit is rejected by code:
    an empty field is safer than a link to the wrong record."""
    files = con.execute(
        "SELECT file_id, name FROM raw_files WHERE run_id = ? AND kind = 'table' AND row_count > 0 "
        "ORDER BY file_id", (run_id,)   # a table with no rows read has nothing to map (intake.not_a_table)
    ).fetchall()
    # every file's rows are read here, in this thread: the Mapper's tasks run a few at a time
    # (config [parallel] mapper) and never touch the database
    cache: dict[str, list[dict]] = {file_id: [json.loads(d) for (d,) in con.execute(
        "SELECT data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no", (run_id, file_id))]
        for file_id, _ in files}

    def rows_of(file_id: str) -> list[dict]:
        return cache.get(file_id, [])

    # A Mapper that can fork gets one of its own per file; one that cannot runs one file at a time
    workers = mapper.client.parallel("mapper") if hasattr(mapper, "fork") else 1

    def ask(file_id: str, name: str, feedback: list[dict] | None = None) -> tuple:
        m = mapper.fork() if hasattr(mapper, "fork") else mapper
        all_rows = rows_of(file_id)
        sample = spread_sample(all_rows)
        headers = list(dict.fromkeys(k for row in all_rows[:SAMPLE_ROWS] + sample for k in row
                                     if not k.startswith(EXTRA_PREFIX)))
        if hasattr(m, "set_profile"):  # what every column holds, over all rows
            m.set_profile(profile(all_rows, headers), len(all_rows))
        if hasattr(m, "set_rows"):  # a read-only view of this one file, for the Mapper's tools
            m.set_rows(lambda offset, limit, rs=all_rows: [dict(r) for r in rs[max(0, offset):max(0, offset) + limit]])
        if hasattr(m, "set_feedback"):
            m.set_feedback(feedback)
        return (file_id, name, headers, m(name, headers, sample))

    answers = in_order(lambda f: ask(*f), files, workers)
    problems = cross_file_problems(answers, rows_of)
    if problems and hasattr(mapper, "set_feedback"):  # one more try per file, with the reasons
        again = [i for i, a in enumerate(answers) if a[0] in problems]
        seconds = in_order(lambda i: ask(answers[i][0], answers[i][1],
                                         [{"your_answer": answers[i][3]}] + problems[answers[i][0]]), again, workers)
        for i, second in zip(again, seconds):
            if second[3]:
                answers[i] = second
        mapper.set_feedback(None)
        problems = cross_file_problems(answers, rows_of)
    for i, (file_id, name, headers, response) in enumerate(answers):
        hard = [x for x in problems.get(file_id, []) if not x.get("advice")]  # advice is only for the Mapper
        if hard:
            answers[i] = (file_id, name, headers, {**response, "code_rejected": hard})
    return answers


def run(con: sqlite3.Connection, run_id: str, mapper: MapperFn) -> ParseResult:
    """Map and normalise every table file of the run. Caller owns the transaction."""
    return write(con, run_id, ask_mapper(con, run_id, mapper))


def write(con: sqlite3.Connection, run_id: str, answers: list[tuple]) -> ParseResult:
    """Phase 2, second half: check and store each answer, normalise. Caller owns the transaction.
    Two passes: every file's mappings are checked first, so a record whose fields come from several
    files is judged complete over all of them; then the rows are carried out, file by file."""
    counts: dict[str, int] = defaultdict(int)
    problems: list[Problem] = []
    ready = []
    for file_id, name, headers, response in answers:
        if not response or response.get("file_kind") == "unknown":
            problems.append(Problem(file_id, None, None, name, "file not mapped"))
            continue
        rows = [json.loads(d) for (d,) in con.execute(
            "SELECT data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no", (run_id, file_id))]
        mappings, p = store_field_map(con, run_id, file_id, headers, response, rows)
        problems += p
        split = response.get("split_by") or None
        bad_split = check_split(split, headers)
        if bad_split:  # without a sound split every row would land in every table: map nothing
            problems.append(Problem(file_id, None, None, json.dumps(split), f"file not mapped: {bad_split}"))
            con.execute("UPDATE field_map SET status = 'rejected' WHERE run_id = ? AND file_id = ?", (run_id, file_id))
            continue
        de = response.get("double_entry") or None
        if de is not None:
            why = double_entry_problem(de, headers, [m.as_dict() for m in mappings], rows)
            if why:   # every line is read as written: the money gate sees what that does
                problems.append(Problem(file_id, None, "double_entry", json.dumps(de), f"double_entry not used: {why}"))
                response = {**response, "double_entry": None}
        # SPEC §6 Columns not carried over: listed per file, never carried or guessed
        con.executemany("INSERT INTO columns_not_carried (run_id, file_id, source_field, filled, total) VALUES (?, ?, ?, ?, ?)",
                        [(run_id, file_id, c["column"], c["filled"], c["rows"]) for c in not_carried(
                            headers, used_columns(mappings, split, response.get("double_entry") or None), rows)])
        ready.append((file_id, headers, response, mappings, split))
    # a file that gives a record both of its identifiers goes first: the files that name the record
    # by the other one then find it (normalise_file: _by_alias)
    ready.sort(key=lambda x: not any(m.target_field == schema.ALT_ID for m in x[3]))
    problems += lost_amounts(con, run_id, ready, answers)
    later: list[tuple] = []
    covered: dict[str, dict[str, set[str]]] = {}
    for file_id, _, _, mappings, _ in ready:
        mine: dict[str, set[str]] = defaultdict(set)
        for m in mappings:
            mine[m.target_table].add(m.target_field)
        covered[file_id] = mine
    for file_id, headers, response, mappings, split in ready:
        # a field another file fills counts only when both files give the record's id: then the
        # rows are assembled into one record (normalise_file); without an id nothing joins them
        elsewhere: dict[str, set[str]] = defaultdict(set)
        for other, fields in covered.items():
            if other != file_id:
                for t, fs in fields.items():
                    if "id" in fs and "id" in covered[file_id].get(t, set()):
                        elsewhere[t] |= fs
        problems += missing_required(file_id, mappings, elsewhere)
        home = home_tables(response)
        # fields this file adds to records another file holds (cross_file_problems let them through
        # because the file names those records by id): carried out after every file made its own
        adds = {m.target_table for m in mappings if m.target_table not in home | LINK_TABLES
                and any(o != file_id and m.target_table in home_tables(r) for o, _, r, _, _ in ready)
                and any(x.target_table == m.target_table and x.target_field == "id" for x in mappings)}
        later.append((file_id, headers, mappings, split, home, adds))
        c, p = normalise_file(con, run_id, file_id, headers, mappings, split, home, skip=adds,
                              double_entry=response.get("double_entry") or None)
        problems += p
        for t, n in c.items():
            counts[t] += n
    for file_id, headers, mappings, split, home, adds in later:
        if adds:
            ms = [m for m in mappings if m.target_table in adds]
            _, p = normalise_file(con, run_id, file_id, headers, ms, None, home, enrich=adds)
            problems += p
    _repoint_aliases(con, run_id)
    _repoint_spellings(con, run_id)   # before shared refs are cleared: 'L-2' is a landlord id then
    for file_id, _, _, mappings, _ in ready:
        _clear_shared_refs(con, run_id, file_id, mappings)
    _landlord_through_tenancy(con, run_id)
    problems += empty_required(con, run_id, ready, {(p.file_id, p.row_no) for p in problems if p.row_no})
    save_problems(con, run_id, problems)
    return ParseResult(dict(counts), problems)


def _clear_shared_refs(con, run_id: str, file_id: str, mappings: list[Mapping]) -> None:
    """A column mapped to two reference fields of one table (it names a tenancy or a landlord):
    each value stays only in the field whose table holds that id (cross_file_problems let the
    pair through on that condition). The value itself is kept in the raw row."""
    by_source: dict[tuple, list[Mapping]] = defaultdict(list)
    for m in mappings:
        if (m.target_table, m.target_field) in schema.REFERENCES:
            by_source[(m.target_table, m.sources or (m.source_field,))].append(m)
    for (table, _), ms in by_source.items():
        if len(ms) < 2:
            continue
        for m in ms:
            to = schema.REFERENCES[(table, m.target_field)]
            con.execute(f"UPDATE norm_{table} SET {m.target_field} = NULL WHERE run_id = ? AND source_file = ? "
                        f"AND {m.target_field} IS NOT NULL AND {m.target_field} NOT IN "
                        f"(SELECT id FROM norm_{to} WHERE run_id = ?)", (run_id, file_id, run_id))


def empty_required(con, run_id: str, ready: list[tuple], reported: set | None = None) -> list[Problem]:
    """A required field that a file maps, left empty in a record (after its rows from every file are
    assembled): a landlord with no name, a ledger line with no amount. The record goes to a person
    with the reason on its row (SPEC §6, decided 2026-11-29: eight company names vanished unseen
    when a run's Mapper left the company-name column out of the name)."""
    mapped = {(m.target_table, m.target_field) for _, _, _, mappings, _ in ready for m in mappings}
    out = []
    for table, fields in schema.REQUIRED.items():
        for f in fields:
            if f == "id" or (table, f) not in mapped:
                continue  # an id is always made; a field no file maps is reported for the file
            for rid, src, row in con.execute(
                    f"SELECT id, source_file, source_row FROM norm_{table} WHERE run_id = ? AND {f} IS NULL",
                    (run_id,)):
                if (src, row) in (reported or set()):
                    continue  # the row already has its own problem (an unreadable cell, a short row)
                out.append(Problem(src, row, f"{table}.{f}", rid, f"{table}.{f} is empty in this record"))
    return out


def _landlord_through_tenancy(con, run_id: str) -> None:
    """A ledger line posted to a tenancy and to no landlord (rent received on a tenancy) is the
    money of that tenancy's landlord: tenancy -> property -> landlord, all from the same export.
    Only an empty landlord is filled; an unknown tenancy or property leaves it empty (unallocated)."""
    con.execute(
        """UPDATE norm_ledger SET landlord_id = (
               SELECT p.landlord_id FROM norm_tenancies t JOIN norm_properties p
               ON p.run_id = t.run_id AND p.id = t.property_id
               WHERE t.run_id = norm_ledger.run_id AND t.id = norm_ledger.tenancy_id)
           WHERE run_id = ? AND landlord_id IS NULL AND tenancy_id IS NOT NULL""", (run_id,))


def lost_amounts(con, run_id: str, ready: list[tuple], answers: list[tuple]) -> list[Problem]:
    """An amount the Mapper found in a file but whose mapping code rejected, with no other column
    filling that field anywhere: the money would vanish without a word. Every row that held it is
    reported, so its record goes to a person (SPEC §7 Money: always careful)."""
    filled = {(m.target_table, m.target_field) for _, _, _, mappings, _ in ready for m in mappings}
    accepted = {fid: {(m.source_field, m.target_table, m.target_field) for m in mappings}
                for fid, _, _, mappings, _ in ready}
    out = []
    for file_id, _, _, response in answers:
        if not response or file_id not in accepted:
            continue
        for m in response.get("mappings", []):
            if not isinstance(m, dict) or schema.field_type(m.get("target", "")) != "pence":
                continue
            table, _, field = m["target"].partition(".")
            if (label(m), table, field) in accepted[file_id] or (table, field) in filled:
                continue
            for row_no, data in con.execute(
                    "SELECT row_no, data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no", (run_id, file_id)):
                if clean(raw_text(json.loads(data), m)) is not None:
                    out.append(Problem(file_id, row_no, label(m), raw_text(json.loads(data), m),
                                       f"amount for {table}.{field} not read: the column was not used"))
    return out


def save_problems(con: sqlite3.Connection, run_id: str, problems: list[Problem]) -> None:
    """Kept in the database so later phases can flag the records they belong to."""
    con.executemany(
        "INSERT INTO parse_problems (run_id, file_id, row_no, source_field, value, error) VALUES (?, ?, ?, ?, ?, ?)",
        [(run_id, p.file_id, p.row_no, p.source_field, p.value, p.error) for p in problems],
    )


def fixture_mapper(path) -> MapperFn:
    """Stand-in for the Mapper until it exists: Mapper responses saved in a JSON file,
    keyed by file name. Used for the thin path and for offline tests (CLAUDE.md rule 18)."""
    with open(path, encoding="utf-8") as f:
        saved = json.load(f)
    return lambda name, headers, sample: saved.get(name)
