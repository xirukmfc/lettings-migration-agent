"""Phase 5 staging and the conservation check. SPEC §3, §4 stg_*, §7 conservation."""

import json
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, schema, staging
from letmiga.generator.cli import main as generate

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


def m(src, target, transform="none"):
    return {"source_field": src, "target": target, "transform": transform, "confidence": 0.9}


LEDGER_MAP = {"file_kind": "ledger", "mappings": [
    m("Ref", "ledger.id"), m("Date", "ledger.entry_date", "date_dmy"),
    m("Amount", "ledger.amount", "pounds_to_pence")]}
BANK_MAP = {"file_kind": "balances", "mappings": [
    m("Account", "balances.account"), m("Date", "balances.statement_date", "date_dmy"),
    m("Balance", "balances.closing_balance", "pounds_to_pence")]}
TENANT_MAP = {"file_kind": "tenants", "mappings": [m("Ref", "tenants.id"), m("Name", "tenants.full_name")]}


def run_with(tmp_path, files: dict[str, str], responses: dict[str, dict]):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: responses.get(name))
    return con, res


# 10 good rows and one with an extra cell: still a table (intake TABLE_MIN_SHARE)
TENANTS = "Ref,Name\n" + "".join(f"TN{i},Ann\n" for i in range(1, 11)) + "TN11,Bob,extra\n"
LEDGER = "Ref,Date,Amount\nE1,01/05/2026,100.00\nE2,01/06/2026,50.00\n"
BANK = "Account,Date,Balance\nClient,01/06/2026,150.00\n"


# --- generated package A ----------------------------------------------------------------

@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def run_package(generated, pkg):
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / f"handover_{pkg}", NOW,
                                  normalize.fixture_mapper(FIXTURE))
    return con, res


def test_package_a_is_staged_whole_and_conserved(generated):
    con, res = run_package(generated, "A")
    assert res.status == "done"
    created = dict(con.execute("SELECT target_table, COUNT(*) FROM journal WHERE op = 'create' GROUP BY 1").fetchall())
    for t in schema.TABLES:
        n_norm = con.execute(f"SELECT COUNT(*) FROM norm_{t}").fetchone()[0]
        assert res.staged.clean[t] + res.staged.flagged[t] + res.staged.merged[t] == n_norm + created.get(t, 0), t
    c = res.conservation
    (raw,) = con.execute("SELECT SUM(row_count) FROM raw_files WHERE kind = 'table'").fetchone()
    assert c.ok and c.records_in == raw == c.moved + c.merged + c.flagged
    (n_merge,) = con.execute("SELECT COUNT(*) FROM journal WHERE op = 'merge'").fetchone()
    assert c.merged == sum(res.staged.merged.values()) == n_merge


def test_package_a_staged_values_are_norm_plus_journal(generated):
    """Every staged value is the norm value, unless the journal changed exactly that field."""
    con, _ = run_package(generated, "A")
    changed = {(t, i, f): json.loads(new) for t, i, f, new in con.execute(
        "SELECT target_table, target_id, field, new_value FROM journal WHERE op IN ('repoint', 'set_field')")}
    created = {(t, i): json.loads(new) for t, i, new in con.execute(
        "SELECT target_table, target_id, new_value FROM journal WHERE op = 'create'")}
    merged = {(t, i) for t, i in con.execute("SELECT target_table, target_id FROM journal WHERE op = 'merge'")}
    assert changed and merged
    for t, fields in schema.TABLES.items():
        stg = {r["id"]: dict(r) for r in con.execute(f"SELECT * FROM stg_{t}")}
        for r in con.execute(f"SELECT * FROM norm_{t}"):
            if (t, r["id"]) in merged:
                assert r["id"] not in stg
                continue
            for f in ["source_file", "source_row"] + list(fields):
                assert stg[r["id"]][f] == changed.get((t, r["id"], f), r[f]), (t, r["id"], f)
        for (ct, i), rec in created.items():
            if ct == t:
                assert {f: stg[i][f] for f in rec} == rec, (t, i)


def test_package_a_id_map_covers_every_record(generated):
    con, _ = run_package(generated, "A")
    (n_map,) = con.execute("SELECT COUNT(*) FROM id_map").fetchone()
    n_norm = sum(con.execute(f"SELECT COUNT(*) FROM norm_{t}").fetchone()[0] for t in schema.TABLES)
    (n_created,) = con.execute("SELECT COUNT(*) FROM journal WHERE op = 'create'").fetchone()
    assert n_map == n_norm + n_created  # absorbed records map to their survivor


def test_package_b_never_reaches_staging(generated):
    con, res = run_package(generated, "B")
    assert res.status == "stopped" and res.staged is None
    assert sum(con.execute(f"SELECT COUNT(*) FROM stg_{t}").fetchone()[0] for t in schema.TABLES) == 0


# --- flags ------------------------------------------------------------------------------

def test_record_with_a_parse_problem_is_flagged_with_its_reason(tmp_path):
    con, res = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK, "t.csv": TENANTS},
                        {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP, "t.csv": TENANT_MAP})
    assert res.status == "done"
    rows = {r["id"]: (r["review_status"], r["review_reason"]) for r in con.execute("SELECT * FROM stg_tenants")}
    assert rows["TN1"] == ("clean", None)
    assert rows["TN11"] == ("flagged", "row has 3 cells, header has 2")
    assert res.conservation.ok and res.conservation.flagged == 1


def test_parse_problems_are_kept_in_the_database(tmp_path):
    con, _ = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK, "t.csv": TENANTS},
                      {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP, "t.csv": TENANT_MAP})
    rows = con.execute("SELECT file_id, row_no, error FROM parse_problems").fetchall()
    assert [tuple(r) for r in rows] == [("F-003", 11, "row has 3 cells, header has 2")]


def test_ledger_entry_after_the_statement_is_flagged_unconfirmed(tmp_path):
    ledger = LEDGER + "E3,05/06/2026,20.00\n"  # after the 1 June statement
    con, res = run_with(tmp_path, {"l.csv": ledger, "b.csv": BANK}, {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    assert res.status == "done"
    rows = {r["id"]: (r["review_status"], r["review_reason"]) for r in con.execute("SELECT * FROM stg_ledger")}
    assert rows["E1"][0] == rows["E2"][0] == "clean"
    assert rows["E3"] == ("flagged", staging.UNCONFIRMED)


# --- conservation: in = moved + merged + flagged + rejected -----------------------------

def test_rows_of_an_unmapped_file_count_as_rejected(tmp_path):
    con, res = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK, "x.csv": "a,b\n1,2\n3,4\n"},
                        {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    c = res.conservation
    assert c.ok and (c.records_in, c.moved, c.rejected) == (5, 3, 2)


def test_a_lost_row_fails_the_check(tmp_path):
    con, _ = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK}, {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    con.execute("DELETE FROM stg_ledger WHERE id = 'E2'")
    c = staging.conservation(con, "run-0001")
    assert not c.ok
    assert c.lost == [("F-002", 2)]
    assert c.table_mismatch == {"ledger": (2, 0, 1)}


def test_a_duplicated_record_fails_the_check(tmp_path):
    con, _ = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK}, {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    con.execute("""INSERT INTO stg_ledger (run_id, id, source_file, source_row, amount, review_status)
                   VALUES ('run-0001', 'E2-copy', 'F-002', 2, 5000, 'clean')""")
    c = staging.conservation(con, "run-0001")
    assert not c.ok and c.table_mismatch == {"ledger": (2, 0, 3)}


def test_failed_conservation_reverts_the_run_and_clears_staging(tmp_path, monkeypatch):
    real = staging.conservation

    def lossy(con, run_id):
        con.execute("DELETE FROM stg_ledger WHERE id = 'E2'")
        return real(con, run_id)

    monkeypatch.setattr(orchestrator.staging, "conservation", lossy)
    con, res = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK}, {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    assert res.status == "reverted"
    run = con.execute("SELECT status, stop_reason FROM runs").fetchone()
    assert run["status"] == "reverted" and "conservation check failed" in run["stop_reason"]
    assert con.execute("SELECT COUNT(*) FROM stg_ledger").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM id_map").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM norm_ledger").fetchone()[0] == 2  # earlier layers stay


# --- rebuild ----------------------------------------------------------------------------

def test_rebuild_gives_the_same_staging(tmp_path):
    con, _ = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK}, {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    before = [tuple(r) for r in con.execute("SELECT * FROM stg_ledger ORDER BY id")]
    with con:
        staging.build(con, "run-0001", [])
    assert [tuple(r) for r in con.execute("SELECT * FROM stg_ledger ORDER BY id")] == before
    assert con.execute("SELECT COUNT(*) FROM id_map").fetchone()[0] == 3


def journal_row(con, change_id, op, table, target, field, old, new):
    con.execute("""INSERT INTO journal (run_id, change_id, op, target_table, target_id, field, old_value,
                   new_value, decided_by, rule, at) VALUES ('run-0001', ?, ?, ?, ?, ?, ?, ?, 'code', 'test', ?)""",
                (change_id, op, table, target, field, json.dumps(old), json.dumps(new), NOW))


@pytest.mark.parametrize("row,why", [
    (("CH-0001", "teleport", "ledger", "E1", None, None, None), "unknown op"),
    (("CH-0001", "repoint", "ledger", "E1", "tenancy_id", "T-9", "T-1"), "journal expects 'T-9'"),
    (("CH-0001", "repoint", "ledger", "E-404", "tenancy_id", None, "T-1"), "do not exist"),
    (("CH-0001", "merge", "ledger", "E-404", None, "E-404", "E1"), "do not exist"),
    (("CH-0001", "merge", "ledger", "E1", None, "E1", "E-404"), "survivor"),
    (("CH-0001", "set_field", "ledger", "E1", "colour", None, "red"), "no field"),
    (("CH-0001", "create", "ledger", "E1", None, None, {"id": "E1"}), "already exists"),
    (("CH-0001", "create", "ledger", "E9", None, None, {"id": "E8"}), "whole record"),
])
def test_build_refuses_a_journal_that_does_not_fit(tmp_path, row, why):
    con, _ = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK}, {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    journal_row(con, *row)
    with pytest.raises(staging.JournalMismatch, match=why):
        staging.build(con, "run-0001", [])


def test_rollback_is_delete_journal_and_rebuild(generated):
    """SPEC §4: rollback of a run = delete its journal rows and rebuild."""
    con, _ = run_package(generated, "A")
    assert con.execute("SELECT COUNT(*) FROM stg_landlords").fetchone()[0] == 57
    with con:
        con.execute("DELETE FROM journal")
        staging.build(con, "run-0001", [])
    assert con.execute("SELECT COUNT(*) FROM stg_landlords").fetchone()[0] == 60
    norm = [tuple(r) for r in con.execute("SELECT id, landlord_id FROM norm_properties ORDER BY id")]
    assert [tuple(r) for r in con.execute("SELECT id, landlord_id FROM stg_properties ORDER BY id")] == norm
