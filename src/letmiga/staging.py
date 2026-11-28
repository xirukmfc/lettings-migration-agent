"""Phase 5, Write (staging part). SPEC §3, §4 stg_*, §7 conservation check.

Staging holds the final version of every record before handover. Each record is
`clean` (goes to the target system) or `flagged` (goes as a review task, with its
reason). Quarantine is a flag, not a separate place (SPEC §4).

Staging is rebuilt, never edited by hand: norm_* plus journal. Until the first
fix rule exists the journal is empty, so staging is norm_* with flags.
"""

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from . import schema

UNCONFIRMED = "ledger entry after the last bank statement date: not confirmed by the bank"


@dataclass
class StageResult:
    clean: dict[str, int] = field(default_factory=dict)
    flagged: dict[str, int] = field(default_factory=dict)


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


def build(con: sqlite3.Connection, run_id: str, unconfirmed_ledger: list[str]) -> StageResult:
    """Rebuild staging for the run. Caller (the orchestrator) owns the transaction."""
    (n,) = con.execute("SELECT COUNT(*) FROM journal WHERE run_id = ?", (run_id,)).fetchone()
    if n:
        # No fix rule writes the journal yet. Building staging without applying it
        # would silently drop decisions, so refuse instead.
        raise NotImplementedError("journal replay is not built yet")

    clear(con, run_id)
    flags = row_flags(con, run_id)
    unconfirmed = set(unconfirmed_ledger)
    res = StageResult()

    for table, fields in schema.TABLES.items():
        cols = ["source_file", "source_row"] + list(fields)
        rows = con.execute(
            f"SELECT {', '.join(cols)} FROM norm_{table} WHERE run_id = ? ORDER BY source_file, source_row, id",
            (run_id,),
        ).fetchall()
        clean = flagged = 0
        for r in rows:
            rec = dict(zip(cols, r))
            reasons = list(flags.get((rec["source_file"], rec["source_row"]), []))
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
        res.clean[table], res.flagged[table] = clean, flagged
    return res


# --- SPEC §7 conservation check ---------------------------------------------------------

@dataclass
class Conservation:
    records_in: int       # raw rows in table files
    moved: int            # rows whose staged records are all clean
    merged: int           # rows absorbed into another record by a merge (none until merges exist)
    flagged: int          # rows with at least one flagged staged record
    rejected: int         # rows of files with no accepted mapping: not migrated, reported
    lost: list[tuple[str, int]] = field(default_factory=list)   # rows that vanished
    table_mismatch: dict[str, tuple[int, int]] = field(default_factory=dict)  # table: (norm, stg)

    @property
    def ok(self) -> bool:
        return (self.records_in == self.moved + self.merged + self.flagged + self.rejected
                and not self.lost and not self.table_mismatch)

    def line(self) -> str:
        return (f"in {self.records_in} = moved {self.moved} + merged {self.merged} + "
                f"flagged {self.flagged} + rejected {self.rejected}")


def conservation(con: sqlite3.Connection, run_id: str) -> Conservation:
    """Counts every source row once. Rejected is taken from the field map, independently of
    staging, so a row that vanished between layers shows up as lost."""
    mapped = {f for (f,) in con.execute(
        "SELECT DISTINCT file_id FROM field_map WHERE run_id = ? AND status = 'accepted'", (run_id,))}
    raw = con.execute(
        "SELECT r.file_id, r.row_no FROM raw_rows r JOIN raw_files f USING (run_id, file_id) "
        "WHERE r.run_id = ? AND f.kind = 'table'", (run_id,)
    ).fetchall()

    staged: dict[tuple[str, int], set[str]] = defaultdict(set)
    mismatch = {}
    for t in schema.TABLES:
        (n_norm,) = con.execute(f"SELECT COUNT(*) FROM norm_{t} WHERE run_id = ?", (run_id,)).fetchone()
        (n_stg,) = con.execute(f"SELECT COUNT(*) FROM stg_{t} WHERE run_id = ?", (run_id,)).fetchone()
        if n_norm != n_stg:
            mismatch[t] = (n_norm, n_stg)
        for f, r, status in con.execute(
            f"SELECT source_file, source_row, review_status FROM stg_{t} WHERE run_id = ?", (run_id,)
        ):
            staged[(f, r)].add(status)

    c = Conservation(len(raw), 0, 0, 0, 0, table_mismatch=mismatch)
    for file_id, row_no in raw:
        if file_id not in mapped:
            c.rejected += 1
        elif (file_id, row_no) not in staged:
            c.lost.append((file_id, row_no))
        elif "flagged" in staged[(file_id, row_no)]:
            c.flagged += 1
        else:
            c.moved += 1
    return c
