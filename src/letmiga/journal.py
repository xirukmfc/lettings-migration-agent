"""Journal writes. SPEC §4 journal; only the orchestrator calls this (CLAUDE.md rule 6).

Every change is one row. Values are stored as JSON so a replay gets the same type
back. Staging is rebuilt from norm_* plus these rows (SPEC §4), so a run is rolled
back by deleting its journal rows and rebuilding.

Ops:
  merge      target record is absorbed into new_value (the survivor)
  repoint    a ref field of target record changes from old_value to new_value
  set_field  a field of target record changes from old_value to new_value
  create     a new record; new_value holds all its fields, incl. source_file and source_row
  link       target record is one of ours (SPEC §9): new_value = {our_id, version, matched_by};
             nothing in the record changes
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


def _free_id(con, run_id: str, table: str, wanted: str) -> str:
    """An id not used in norm_ nor created earlier in this run's journal."""
    rid, n = wanted, 1
    while (con.execute(f"SELECT 1 FROM norm_{table} WHERE run_id = ? AND id = ?", (run_id, rid)).fetchone()
           or con.execute("SELECT 1 FROM journal WHERE run_id = ? AND op = 'create' AND target_table = ? "
                          "AND target_id = ?", (run_id, table, rid)).fetchone()):
        n += 1
        rid = f"{wanted}.{n}"
    return rid


def split_person(con: sqlite3.Connection, run_id: str, case_id: str, record: str, names: list[str],
                 decided_by: str, rule: str, at: str) -> list[str]:
    """One tenant record holding several people becomes one record per person.
    The first person keeps the record (and its email, phone and lead flag); each other
    person is a new tenant with the same tenancies, not lead. SPEC §11 #5."""
    table, rid = record.split(":", 1)
    rec = dict(con.execute(f"SELECT * FROM norm_{table} WHERE run_id = ? AND id = ?", (run_id, rid)).fetchone())
    changes = [write(con, run_id, case_id, "set_field", table, rid, "full_name", rec["full_name"], names[0],
                     decided_by, rule, at)]
    links = [dict(r) for r in con.execute(
        "SELECT * FROM norm_tenancy_tenants WHERE run_id = ? AND tenant_id = ? ORDER BY id", (run_id, rid))]
    for k, name in enumerate(names[1:], start=2):
        new_id = _free_id(con, run_id, table, f"{rid}-{k}")
        person = {f: None for f in schema.TABLES[table]} | {
            "id": new_id, "full_name": name, "source_file": rec["source_file"], "source_row": rec["source_row"]}
        changes.append(write(con, run_id, case_id, "create", table, new_id, None, None, person,
                             decided_by, rule, at))
        for link in links:
            link_id = _free_id(con, run_id, "tenancy_tenants", f"{link['id']}-{k}")
            new_link = {f: link[f] for f in schema.TABLES["tenancy_tenants"]} | {
                "id": link_id, "tenant_id": new_id, "is_lead": 0,
                "source_file": link["source_file"], "source_row": link["source_row"]}
            changes.append(write(con, run_id, case_id, "create", "tenancy_tenants", link_id, None, None, new_link,
                                 decided_by, rule, at))
    return changes
