"""Journal writes. SPEC §4 journal; only the orchestrator calls this (CLAUDE.md rule 6).

Every change is one row. Values are stored as JSON so a replay gets the same type
back. Staging is rebuilt from norm_* plus these rows (SPEC §4), so a run is rolled
back by deleting its journal rows and rebuilding.

Ops:
  merge    target record is absorbed into new_value (the survivor)
  repoint  a ref field of target record changes from old_value to new_value
"""

import json
import sqlite3

from . import schema


def next_change_no(con: sqlite3.Connection, run_id: str) -> int:
    (n,) = con.execute("SELECT COUNT(*) FROM journal WHERE run_id = ?", (run_id,)).fetchone()
    return n + 1


def write(con, run_id, case_id, op, table, target_id, field, old, new, decided_by, rule, at) -> str:
    change_id = f"CH-{next_change_no(con, run_id):04d}"
    con.execute(
        """INSERT INTO journal (run_id, change_id, case_id, op, target_table, target_id, field,
                                old_value, new_value, decided_by, rule, at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (run_id, change_id, case_id, op, table, target_id, field,
         json.dumps(old), json.dumps(new), decided_by, rule, at),
    )
    return change_id


def merge(con: sqlite3.Connection, run_id: str, case_id: str, records: list[str], survivor: str,
          decided_by: str, rule: str, at: str) -> list[str]:
    """Absorb every record but the survivor, and re-point every link to them."""
    table, survivor_id = survivor.split(":", 1)
    changes = []
    for rec in records:
        t, rid = rec.split(":", 1)
        if rec == survivor:
            continue
        assert t == table, f"cannot merge {rec} into {survivor}"
        changes.append(write(con, run_id, case_id, "merge", table, rid, None, rid, survivor_id,
                             decided_by, rule, at))
        for (src_table, fld), target in schema.REFERENCES.items():
            if target != table:
                continue
            for (link_id,) in con.execute(
                    f"SELECT id FROM norm_{src_table} WHERE run_id = ? AND {fld} = ? ORDER BY id", (run_id, rid)):
                changes.append(write(con, run_id, case_id, "repoint", src_table, link_id, fld, rid, survivor_id,
                                     decided_by, rule, at))
    return changes


def link_counts(con: sqlite3.Connection, run_id: str, table: str) -> dict[str, int]:
    """'table:id' -> how many records of the export point at it."""
    counts: dict[str, int] = {}
    for (src_table, fld), target in schema.REFERENCES.items():
        if target != table:
            continue
        for rid, n in con.execute(
                f"SELECT {fld}, COUNT(*) FROM norm_{src_table} WHERE run_id = ? AND {fld} IS NOT NULL GROUP BY {fld}",
                (run_id,)):
            counts[f"{table}:{rid}"] = counts.get(f"{table}:{rid}", 0) + n
    return counts
