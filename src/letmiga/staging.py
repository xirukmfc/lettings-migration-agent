"""Phase 5, Write (staging part). SPEC §3, §4 stg_*, §7 conservation check.

Staging holds the final version of every record before handover. Each record is
`clean` (goes to the target system) or `flagged` (goes as a review task, with its
reason). Quarantine is a flag, not a separate place (SPEC §4).

Staging is rebuilt, never edited by hand: norm_* plus the journal, replayed in
order (SPEC §4). Rolling a run back = delete its journal rows and rebuild.
"""

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from . import schema

UNCONFIRMED = "ledger entry after the last bank statement date: not confirmed by the bank"


class JournalMismatch(Exception):
    """A journal row does not fit the records it changes: staging is not built."""


@dataclass
class StageResult:
    clean: dict[str, int] = field(default_factory=dict)
    flagged: dict[str, int] = field(default_factory=dict)
    merged: dict[str, int] = field(default_factory=dict)


def clear(con: sqlite3.Connection, run_id: str) -> None:
    for t in schema.TABLES:
        con.execute(f"DELETE FROM stg_{t} WHERE run_id = ?", (run_id,))
    con.execute("DELETE FROM id_map WHERE run_id = ?", (run_id,))


def row_flags(con: sqlite3.Connection, run_id: str) -> dict[tuple[str, int], list[str]]:
    """Reasons per source row, from the phase 2 problems."""
    flags: dict[tuple[str, int], list[str]] = defaultdict(list)
    for file_id, row_no, src, err in con.execute(
        "SELECT file_id, row_no, source_field, error FROM parse_problems "
        "WHERE run_id = ? AND row_no IS NOT NULL ORDER BY rowid", (run_id,)
    ):
        flags[(file_id, row_no)].append(f"{src}: {err}" if src else err)
    return flags


def case_flags(con: sqlite3.Connection, run_id: str) -> dict[tuple[str, str], list[str]]:
    """Reasons per record, from cases decided 'flagged' (SPEC §4: quarantine is a flag)."""
    flags: dict[tuple[str, str], list[str]] = defaultdict(list)
    for case_id, case_type, table, rid, reason in con.execute(
        """SELECT c.case_id, c.case_type, r.table_name, r.record_id,
                  (SELECT p.rule_applied FROM proposals p WHERE p.run_id = c.run_id AND p.case_id = c.case_id
                   AND p.outcome = 'flagged' ORDER BY p.proposal_id LIMIT 1)
           FROM cases c JOIN case_records r ON r.run_id = c.run_id AND r.case_id = c.case_id
           WHERE c.run_id = ? AND c.status = 'flagged' ORDER BY c.case_id, r.table_name, r.record_id""", (run_id,)
    ):
        flags[(table, rid)].append(f"{case_id} {case_type}: {reason or 'needs review'}")
    return flags


def replay(con: sqlite3.Connection, run_id: str):
    """Journal -> (absorbed: (table, id) -> survivor id, overrides: (table, id) -> {field: value})."""
    absorbed: dict[tuple[str, str], str] = {}
    overrides: dict[tuple[str, str], dict] = defaultdict(dict)
    for change_id, op, table, rid, fld, old, new in con.execute(
        "SELECT change_id, op, target_table, target_id, field, old_value, new_value FROM journal "
        "WHERE run_id = ? ORDER BY change_id", (run_id,)
    ):
        old, new = json.loads(old), json.loads(new)
        if op == "merge":
            absorbed[(table, rid)] = new
        elif op == "repoint":
            overrides[(table, rid)][fld] = (change_id, old, new)
        else:
            raise JournalMismatch(f"{change_id}: unknown op {op!r}")
    return absorbed, overrides


def build(con: sqlite3.Connection, run_id: str, unconfirmed_ledger: list[str]) -> StageResult:
    """Rebuild staging for the run. Caller (the orchestrator) owns the transaction."""
    clear(con, run_id)
    flags = row_flags(con, run_id)
    by_case = case_flags(con, run_id)
    absorbed, overrides = replay(con, run_id)
    unconfirmed = set(unconfirmed_ledger)
    res = StageResult()
    seen: set[tuple[str, str]] = set()

    for table, fields in schema.TABLES.items():
        cols = ["source_file", "source_row"] + list(fields)
        rows = con.execute(
            f"SELECT {', '.join(cols)} FROM norm_{table} WHERE run_id = ? ORDER BY source_file, source_row, id",
            (run_id,),
        ).fetchall()
        clean = flagged = merged = 0
        for r in rows:
            rec = dict(zip(cols, r))
            key = (table, rec["id"])
            seen.add(key)
            if key in absorbed:
                survivor = absorbed[key]
                if (table, survivor) in absorbed:
                    raise JournalMismatch(f"{table}:{rec['id']} merged into {survivor}, which is merged too")
                con.execute("INSERT INTO id_map (run_id, source_table, source_id, target_id) VALUES (?, ?, ?, ?)",
                            (run_id, table, rec["id"], survivor))
                merged += 1
                continue
            for fld, (change_id, old, new) in overrides.get(key, {}).items():
                if rec[fld] != old:
                    raise JournalMismatch(f"{change_id}: {table}:{rec['id']}.{fld} is {rec[fld]!r}, "
                                          f"journal expects {old!r}")
                rec[fld] = new

            reasons = list(flags.get((rec["source_file"], rec["source_row"]), []))
            reasons += by_case.get(key, [])
            if table == "ledger" and rec["id"] in unconfirmed:
                reasons.append(UNCONFIRMED)  # SPEC §7 Reconciliation, decisions 2026-11-28
            status = "flagged" if reasons else "clean"
            all_cols = ["run_id"] + cols + ["review_status", "review_reason"]
            con.execute(
                f"INSERT INTO stg_{table} ({', '.join(all_cols)}) VALUES ({', '.join('?' * len(all_cols))})",
                [run_id] + [rec[c] for c in cols] + [status, "; ".join(reasons) or None],
            )
            con.execute("INSERT INTO id_map (run_id, source_table, source_id, target_id) VALUES (?, ?, ?, ?)",
                        (run_id, table, rec["id"], rec["id"]))
            if reasons:
                flagged += 1
            else:
                clean += 1
        res.clean[table], res.flagged[table], res.merged[table] = clean, flagged, merged

    missing = sorted((set(absorbed) | set(overrides)) - seen)
    if missing:
        raise JournalMismatch(f"journal changes records that do not exist: {missing[:5]}")
    return res


# --- SPEC §7 conservation check ---------------------------------------------------------

@dataclass
class Conservation:
    records_in: int       # raw rows in table files
    moved: int            # rows whose staged records are all clean
    merged: int           # rows whose records were all absorbed into another record
    flagged: int          # rows with at least one flagged staged record
    rejected: int         # rows of files with no accepted mapping: not migrated, reported
    lost: list[tuple[str, int]] = field(default_factory=list)   # rows that vanished
    table_mismatch: dict[str, tuple[int, int, int]] = field(default_factory=dict)  # table: (norm, merged, stg)

    @property
    def ok(self) -> bool:
        return (self.records_in == self.moved + self.merged + self.flagged + self.rejected
                and not self.lost and not self.table_mismatch)

    def line(self) -> str:
        return (f"in {self.records_in} = moved {self.moved} + merged {self.merged} + "
                f"flagged {self.flagged} + rejected {self.rejected}")


def conservation(con: sqlite3.Connection, run_id: str) -> Conservation:
    """Counts every source row once (SPEC §7). Rejected comes from the field map and merged
    from the journal, independently of staging, so a row that vanished shows up as lost."""
    mapped = {f for (f,) in con.execute(
        "SELECT DISTINCT file_id FROM field_map WHERE run_id = ? AND status = 'accepted'", (run_id,))}
    raw = con.execute(
        "SELECT r.file_id, r.row_no FROM raw_rows r JOIN raw_files f USING (run_id, file_id) "
        "WHERE r.run_id = ? AND f.kind = 'table'", (run_id,)
    ).fetchall()
    merged_ids = {(t, i) for t, i in con.execute(
        "SELECT target_table, target_id FROM journal WHERE run_id = ? AND op = 'merge'", (run_id,))}

    # what became of each norm record: merged, or its staged status, or nothing (lost)
    per_row: dict[tuple[str, int], list[str]] = defaultdict(list)
    mismatch = {}
    for t in schema.TABLES:
        staged = {i: s for i, s in con.execute(
            f"SELECT id, review_status FROM stg_{t} WHERE run_id = ?", (run_id,))}
        n_norm = n_merged = 0
        for i, f, r in con.execute(f"SELECT id, source_file, source_row FROM norm_{t} WHERE run_id = ?", (run_id,)):
            n_norm += 1
            if (t, i) in merged_ids:
                n_merged += 1
                per_row[(f, r)].append("merged")
            else:
                per_row[(f, r)].append(staged.get(i, "lost"))
        if n_norm - n_merged != len(staged):
            mismatch[t] = (n_norm, n_merged, len(staged))

    c = Conservation(len(raw), 0, 0, 0, 0, table_mismatch=mismatch)
    for file_id, row_no in raw:
        fates = per_row.get((file_id, row_no), [])
        if file_id not in mapped:
            c.rejected += 1
        elif not fates or "lost" in fates:
            c.lost.append((file_id, row_no))
        elif "flagged" in fates:
            c.flagged += 1
        elif "clean" in fates:
            c.moved += 1
        else:
            c.merged += 1
    return c
