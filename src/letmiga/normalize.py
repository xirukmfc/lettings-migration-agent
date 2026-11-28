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

from . import schema
from .intake import EXTRA_PREFIX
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
    source_field: str
    target_table: str
    target_field: str
    transform: str


# --- field map --------------------------------------------------------------------------

def check_mapping(m: dict) -> str | None:
    """Why a single mapping from the Mapper is rejected, or None if it is fine. SPEC §6 code checks."""
    target = m.get("target", "")
    if schema.field_type(target) is None:
        return f"target not in schema: {target!r}"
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
            if len({m.get("source_field") for m in ms}) > 1 and schema.field_type(t) == "pence"
            and all(m.get("transform") in SIGNED for m in ms)
            and any(m.get("transform") == "negative_pounds_to_pence" for m in ms)}


SUMMARY_WORD = re.compile(r"^\s*(grand\s+)?(sub)?totals?\b", re.I)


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
    filled = [r.get(m["source_field"]) for r in rows if clean(r.get(m["source_field"])) is not None]
    if not filled:
        return None
    bad = 0
    for v in filled:
        try:
            convert(v, m.get("transform", "none"), ftype)
        except ValueError:
            bad += 1
    if bad / len(filled) > TRIAL_MAX_FAIL:
        return f"trial load failed: {bad} of {len(filled)} cells unreadable"
    return None


def missing_required(file_id: str, mappings: list[Mapping]) -> list[Problem]:
    """SPEC §6 Mapper code check: required fields are covered, per table the file fills."""
    have: dict[str, set[str]] = defaultdict(set)
    for m in mappings:
        have[m.target_table].add(m.target_field)
    out = [Problem(file_id, None, None, f"{t}.{f}", "required field not covered")
           for t, fields in sorted(have.items()) for f in schema.REQUIRED.get(t, ()) if f not in fields]
    t = have.get("tenancies", set())
    if "rent_amount" in t and not t & {"rent_frequency", "rent_monthly"}:
        out.append(Problem(file_id, None, None, "tenancies.rent_monthly",
                           "rent period unknown: monthly rent cannot be computed"))
    return out


def store_field_map(con: sqlite3.Connection, run_id: str, file_id: str, headers: list[str],
                    response: dict, rows: list[dict] | None = None) -> tuple[list[Mapping], list[Problem]]:
    """Write one Mapper response to `field_map`; return the accepted mappings."""
    accepted, problems = [], []
    # One column per target field: of columns aimed at the same field, the most confident one
    # (then the first) is kept; the others are rejected, never left to overwrite it.
    best: dict[str, tuple[float, int]] = {}
    signed = signed_targets(response.get("mappings", []))
    for i, m in enumerate(response.get("mappings", [])):
        conf = m.get("confidence") if isinstance(m.get("confidence"), (int, float)) else 0
        key = m.get("target", "")
        if key in signed:
            continue  # money in + money out into one signed amount: every column is kept
        if key not in best or conf > best[key][0]:
            best[key] = (conf, i)
    srcs = {i: m.get("source_field") for i, m in enumerate(response.get("mappings", []))}
    for i, m in enumerate(response.get("mappings", [])):
        src = m.get("source_field")
        reason = check_mapping(m)
        winner = best.get(m.get("target", ""), (0, i))[1]
        if reason is None and winner != i and srcs[winner] != src:
            reason = f"target {m.get('target')} already filled by {srcs[winner]!r}"
        if reason is None and src not in headers:
            reason = f"source field not in file: {src!r}"
        if reason is None and rows:
            reason = trial_failure(m, rows)
        table, _, field = m.get("target", "").partition(".")
        con.execute(
            """INSERT INTO field_map (run_id, file_id, source_field, target_table, target_field,
                                      transform, confidence, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, file_id, src, table, field, m.get("transform", "none"), m.get("confidence"),
             "rejected" if reason else "accepted"),
        )
        if reason:
            problems.append(Problem(file_id, None, src, None, f"mapping rejected: {reason}"))
        else:
            accepted.append(Mapping(src, table, field, m.get("transform", "none")))
    return accepted, problems


# --- applying the map -------------------------------------------------------------------

def convert(raw: str | None, transform: str, ftype: str):
    """Source cell -> typed value. Raises ValueError when the cell cannot be read."""
    s = clean(raw)
    if s is None:
        return None
    return to_type(TRANSFORMS[transform](s), ftype)


def derive(table: str, rec: dict) -> None:
    """Fields computed from other fields of the same record."""
    # SPEC §4 rent_monthly; SPEC §11 #6 weekly rent x 52 / 12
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
                   mappings: list[Mapping], split: dict | None = None) -> tuple[dict[str, int], list[Problem]]:
    by_table: dict[str, list[Mapping]] = defaultdict(list)
    for m in mappings:
        by_table[m.target_table].append(m)
    routes = {str(k).strip().lower(): v for k, v in (split or {}).get("values", {}).items()}
    role_tables = set(routes.values())
    id_fields = [m.source_field for m in mappings if m.target_field == "id"]
    combined = signed_targets([{"source_field": m.source_field, "target": f"{m.target_table}.{m.target_field}",
                                "transform": m.transform} for m in mappings])

    counts: dict[str, int] = defaultdict(int)
    problems: list[Problem] = []
    rows = con.execute(
        "SELECT row_no, data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no",
        (run_id, file_id),
    ).fetchall()

    for row_no, data in rows:
        data = json.loads(data)
        if summary_row(data, id_fields):
            problems.append(Problem(file_id, row_no, None, json.dumps(list(data.values())[:3]),
                                    f"{NOT_ROUTED}: a total line, not a record"))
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
            types = schema.TABLES[table]
            rec: dict = {}
            for m in ms:
                try:
                    v = convert(data.get(m.source_field), m.transform, types[m.target_field])
                except ValueError as e:
                    v = None
                    problems.append(Problem(file_id, row_no, m.source_field, data.get(m.source_field), str(e)))
                if f"{table}.{m.target_field}" in combined:  # money in + money out: one signed amount
                    if v is not None:
                        rec[m.target_field] = (rec.get(m.target_field) or 0) + v
                    else:
                        rec.setdefault(m.target_field, None)
                else:
                    rec[m.target_field] = v
            derive(table, rec)
            rec["id"] = unique_id(con, run_id, table, rec.get("id") or f"{file_id}:{row_no}",
                                  file_id, row_no, problems)
            insert(con, run_id, table, rec, file_id, row_no)
            counts[table] += 1
    return dict(counts), problems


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


# --- phase entry point ------------------------------------------------------------------

@dataclass
class ParseResult:
    counts: dict[str, int]
    problems: list[Problem]


def ask_mapper(con: sqlite3.Connection, run_id: str, mapper: MapperFn) -> list[tuple]:
    """Phase 2, first half: ask the Mapper about every table file. Reads only, so no write
    transaction is open while the model works (the run screen sees each call as it ends)."""
    files = con.execute(
        "SELECT file_id, name FROM raw_files WHERE run_id = ? AND kind = 'table' ORDER BY file_id", (run_id,)
    ).fetchall()
    answers = []
    for file_id, name in files:
        all_rows = [json.loads(d) for (d,) in con.execute(
            "SELECT data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no", (run_id, file_id))]
        sample = spread_sample(all_rows)
        headers = list(dict.fromkeys(k for row in all_rows[:SAMPLE_ROWS] + sample for k in row
                                     if not k.startswith(EXTRA_PREFIX)))
        if hasattr(mapper, "set_profile"):  # what every column holds, over all rows
            mapper.set_profile(profile(all_rows, headers), len(all_rows))
        if hasattr(mapper, "set_rows"):  # a read-only view of this one file, for the Mapper's tools
            mapper.set_rows(lambda offset, limit, f=file_id: [json.loads(d) for (d,) in con.execute(
                "SELECT data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no LIMIT ? OFFSET ?",
                (run_id, f, limit, offset))])
        answers.append((file_id, name, headers, mapper(name, headers, sample)))
    return answers


def run(con: sqlite3.Connection, run_id: str, mapper: MapperFn) -> ParseResult:
    """Map and normalise every table file of the run. Caller owns the transaction."""
    return write(con, run_id, ask_mapper(con, run_id, mapper))


def write(con: sqlite3.Connection, run_id: str, answers: list[tuple]) -> ParseResult:
    """Phase 2, second half: check and store each answer, normalise. Caller owns the transaction."""
    counts: dict[str, int] = defaultdict(int)
    problems: list[Problem] = []
    for file_id, name, headers, response in answers:
        if not response or response.get("file_kind") == "unknown":
            problems.append(Problem(file_id, None, None, name, "file not mapped"))
            continue
        rows = [json.loads(d) for (d,) in con.execute(
            "SELECT data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no", (run_id, file_id))]
        mappings, p = store_field_map(con, run_id, file_id, headers, response, rows)
        problems += p
        problems += missing_required(file_id, mappings)
        split = response.get("split_by") or None
        bad_split = check_split(split, headers)
        if bad_split:  # without a sound split every row would land in every table: map nothing
            problems.append(Problem(file_id, None, None, json.dumps(split), f"file not mapped: {bad_split}"))
            con.execute("UPDATE field_map SET status = 'rejected' WHERE run_id = ? AND file_id = ?", (run_id, file_id))
            continue
        c, p = normalise_file(con, run_id, file_id, headers, mappings, split)
        problems += p
        for t, n in c.items():
            counts[t] += n
    save_problems(con, run_id, problems)
    return ParseResult(dict(counts), problems)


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
