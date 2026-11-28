"""Phase 5 staging and the conservation check. SPEC §3, §4 stg_*, §7 conservation."""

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
    for t in schema.TABLES:
        n_norm = con.execute(f"SELECT COUNT(*) FROM norm_{t}").fetchone()[0]
        assert res.staged.clean[t] + res.staged.flagged[t] == n_norm, t
    c = res.conservation
    (raw,) = con.execute("SELECT SUM(row_count) FROM raw_files WHERE kind = 'table'").fetchone()
    assert c.ok and c.records_in == raw == c.moved + c.flagged
    assert sum(res.staged.flagged.values()) == 0  # no checks yet, no parse problems in A


def test_package_a_staged_values_equal_norm(generated):
    con, _ = run_package(generated, "A")
    for t, fields in schema.TABLES.items():
        cols = ", ".join(["source_file", "source_row"] + list(fields))
        norm = con.execute(f"SELECT {cols} FROM norm_{t} ORDER BY id").fetchall()
        stg = con.execute(f"SELECT {cols} FROM stg_{t} ORDER BY id").fetchall()
        assert [tuple(r) for r in norm] == [tuple(r) for r in stg], t


def test_package_a_id_map_covers_every_record(generated):
    con, _ = run_package(generated, "A")
    (n_map,) = con.execute("SELECT COUNT(*) FROM id_map").fetchone()
    n_stg = sum(con.execute(f"SELECT COUNT(*) FROM stg_{t}").fetchone()[0] for t in schema.TABLES)
    assert n_map == n_stg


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
    assert c.table_mismatch == {"ledger": (2, 1)}


def test_a_duplicated_record_fails_the_check(tmp_path):
    con, _ = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK}, {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    con.execute("""INSERT INTO stg_ledger (run_id, id, source_file, source_row, amount, review_status)
                   VALUES ('run-0001', 'E2-copy', 'F-002', 2, 5000, 'clean')""")
    c = staging.conservation(con, "run-0001")
    assert not c.ok and c.table_mismatch == {"ledger": (2, 3)}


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


def test_build_refuses_a_journal_it_cannot_replay_yet(tmp_path):
    con, _ = run_with(tmp_path, {"l.csv": LEDGER, "b.csv": BANK}, {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP})
    con.execute("""INSERT INTO journal (run_id, change_id, op, target_table, target_id, decided_by, rule, at)
                   VALUES ('run-0001', 'C-0001', 'set_field', 'tenancies', 'T1', 'code', 'test', ?)""", (NOW,))
    with pytest.raises(NotImplementedError):
        staging.build(con, "run-0001", [])
