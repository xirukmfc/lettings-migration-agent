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
    con.execute("DELETE FROM our_links WHERE run_id = ?", (run_id,))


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


def load_norm(con: sqlite3.Connection, run_id: str) -> dict[str, dict[str, dict]]:
    """table -> id -> record (lineage fields plus schema fields), in a stable order."""
    state: dict[str, dict[str, dict]] = {}
    for table, fields in schema.TABLES.items():
        cols = ["source_file", "source_row"] + list(fields)
        state[table] = {r[2]: dict(zip(cols, r)) for r in con.execute(
            f"SELECT {', '.join(cols)} FROM norm_{table} WHERE run_id = ? ORDER BY source_file, source_row, id",
            (run_id,))}
    return state


def replay(con: sqlite3.Connection, run_id: str, state: dict[str, dict[str, dict]]) -> dict[tuple[str, str], str]:
    """Apply the journal to the norm records in change order. Every step is checked
    against the record as it is at that moment; a row that does not fit stops the build.
    Returns absorbed: (table, id) -> survivor id."""
    absorbed: dict[tuple[str, str], str] = {}
    for change_id, op, table, rid, fld, old, new in con.execute(
        "SELECT change_id, op, target_table, target_id, field, old_value, new_value FROM journal "
        "WHERE run_id = ? ORDER BY change_id", (run_id,)
    ):
        old, new = json.loads(old), json.loads(new)
        recs = state.get(table)
        if recs is None:
            raise JournalMismatch(f"{change_id}: unknown table {table!r}")
        if op == "create":
            if rid in recs or (table, rid) in absorbed:
                raise JournalMismatch(f"{change_id}: {table}:{rid} already exists")
            if not isinstance(new, dict) or new.get("id") != rid:
                raise JournalMismatch(f"{change_id}: create needs the whole record")
            recs[rid] = {c: new.get(c) for c in ["source_file", "source_row"] + list(schema.TABLES[table])}
            continue
        if rid not in recs:
            raise JournalMismatch(f"{change_id}: journal changes records that do not exist: {table}:{rid}")
        if op == "link":  # SPEC §9: the record is one of ours; build() writes our_links
            continue
        if op == "merge":
            if new not in recs or new == rid:
                raise JournalMismatch(f"{change_id}: survivor {table}:{new} does not exist")
            absorbed[(table, rid)] = new
            del recs[rid]
        elif op in ("repoint", "set_field"):
            if fld not in schema.TABLES[table] or fld == "id":
                raise JournalMismatch(f"{change_id}: {table} has no field {fld!r} to change")
            if recs[rid][fld] != old:
                raise JournalMismatch(f"{change_id}: {table}:{rid}.{fld} is {recs[rid][fld]!r}, "
                                      f"journal expects {old!r}")
            recs[rid][fld] = new
        else:
            raise JournalMismatch(f"{change_id}: unknown op {op!r}")
    return absorbed


def build(con: sqlite3.Connection, run_id: str, unconfirmed_ledger: list[str]) -> StageResult:
    """Rebuild staging for the run. Caller (the orchestrator) owns the transaction."""
    clear(con, run_id)
    flags = row_flags(con, run_id)
    by_case = case_flags(con, run_id)
    state = load_norm(con, run_id)
    absorbed = replay(con, run_id, state)
    unconfirmed = set(unconfirmed_ledger)
    accepted = {k: True for (k,) in con.execute(
        "SELECT item FROM review_decisions WHERE run_id = ? AND item LIKE 'record:%' AND choice = 'accept'", (run_id,))}
    res = StageResult()

    for table, fields in schema.TABLES.items():
        cols = ["source_file", "source_row"] + list(fields)
        all_cols = ["run_id"] + cols + ["review_status", "review_reason"]
        clean = flagged = 0
        for rid, rec in state[table].items():
            reasons = list(flags.get((rec["source_file"], rec["source_row"]), []))
            reasons += by_case.get((table, rid), [])
            if table == "ledger" and rid in unconfirmed:
                reasons.append(UNCONFIRMED)  # SPEC §7 Reconciliation, decisions 2026-11-28
            if accepted.get(f"record:{table}:{rid}"):  # SPEC §13 To review: a person took it as it is
                reasons = []
            status = "flagged" if reasons else "clean"
            con.execute(
                f"INSERT INTO stg_{table} ({', '.join(all_cols)}) VALUES ({', '.join('?' * len(all_cols))})",
                [run_id] + [rec[c] for c in cols] + [status, "; ".join(reasons) or None],
            )
            con.execute("INSERT INTO id_map (run_id, source_table, source_id, target_id) VALUES (?, ?, ?, ?)",
                        (run_id, table, rid, rid))
            if reasons:
                flagged += 1
            else:
                clean += 1
        merged = 0
        for (t, rid), survivor in absorbed.items():
            if t != table:
                continue
            while (t, survivor) in absorbed:  # merged into a record that was merged later
                survivor = absorbed[(t, survivor)]
            con.execute("INSERT INTO id_map (run_id, source_table, source_id, target_id) VALUES (?, ?, ?, ?)",
                        (run_id, table, rid, survivor))
            merged += 1
        res.clean[table], res.flagged[table], res.merged[table] = clean, flagged, merged
    write_links(con, run_id, state, absorbed)
    return res


def write_links(con: sqlite3.Connection, run_id: str, state: dict[str, dict[str, dict]],
                absorbed: dict[tuple[str, str], str]) -> None:
    """SPEC §9 Our existing data: our_links from the journal's 'link' changes. A link of a record
    merged into another passes to the survivor, unless the survivor has its own."""
    links: dict[tuple[str, str], dict] = {}
    for table, rid, new in con.execute(
            "SELECT target_table, target_id, new_value FROM journal WHERE run_id = ? AND op = 'link' "
            "ORDER BY change_id", (run_id,)):
        while (table, rid) in absorbed:
            rid = absorbed[(table, rid)]
        if rid in state.get(table, {}):
            links.setdefault((table, rid), json.loads(new))
    for (table, rid), v in sorted(links.items()):
        con.execute("INSERT INTO our_links (run_id, source_table, source_id, our_id, version, matched_by) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (run_id, table, rid, v["our_id"], v["version"],
                                                  ", ".join(v["matched_by"])))


# --- SPEC §7 conservation check ---------------------------------------------------------

@dataclass
class Conservation:
    records_in: int       # raw rows in table files
    moved: int            # rows whose staged records are all clean
    merged: int           # rows whose records were all absorbed into another record
    # (a row split into several people is still one row in: it counts once, as moved or flagged)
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
    not_routed = {(f, r) for f, r in con.execute(
        "SELECT file_id, row_no FROM parse_problems WHERE run_id = ? AND error LIKE 'row not routed%'", (run_id,))}
    merged_ids = {(t, i) for t, i in con.execute(
        "SELECT target_table, target_id FROM journal WHERE run_id = ? AND op = 'merge'", (run_id,))}
    created: dict[str, list[tuple[str, str, int]]] = defaultdict(list)  # table -> (id, file, row)
    for t, i, new in con.execute(
            "SELECT target_table, target_id, new_value FROM journal WHERE run_id = ? AND op = 'create'", (run_id,)):
        rec = json.loads(new)
        created[t].append((i, rec.get("source_file"), rec.get("source_row")))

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
        for i, f, r in created[t]:  # a created record belongs to the row it was split from
            per_row[(f, r)].append(staged.get(i, "lost"))
        # a row assembled into a record of another file's row shares that record's fate (SPEC §6)
        for f, r, i in con.execute("SELECT file_id, row_no, record_id FROM assembled WHERE run_id = ? AND table_name = ?",
                                   (run_id, t)):
            per_row[(f, r)].append("merged" if (t, i) in merged_ids else staged.get(i, "lost"))
        if n_norm - n_merged + len(created[t]) != len(staged):
            mismatch[t] = (n_norm, n_merged, len(staged))

    c = Conservation(len(raw), 0, 0, 0, 0, table_mismatch=mismatch)
    for file_id, row_no in raw:
        fates = per_row.get((file_id, row_no), [])
        if file_id not in mapped or ((file_id, row_no) in not_routed and not fates):
            c.rejected += 1   # a row nothing could take: reported, not migrated
        elif not fates or "lost" in fates:
            c.lost.append((file_id, row_no))
        elif "flagged" in fates:
            c.flagged += 1
        elif "clean" in fates:
            c.moved += 1
        else:
            c.merged += 1
    return c
