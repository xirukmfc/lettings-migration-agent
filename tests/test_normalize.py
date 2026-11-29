"""Phase 2, Parse (tables). SPEC §3, §4 normalised layer, §6 Mapper code checks.
CLAUDE.md rules 7 (pence), 8 (no format code)."""

import json
import sqlite3
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, schema
from letmiga.generator.cli import main as generate
from letmiga.transforms import date_dmy, date_iso, per_month, pounds_to_pence, to_type, weekly_to_monthly

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


@pytest.fixture(scope="module")
def run_a(generated):
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW,
                                  normalize.fixture_mapper(FIXTURE))
    return con, res


def m(src, target, transform="none"):
    return {"source_field": src, "target": target, "transform": transform, "confidence": 0.9}


def run_with(tmp_path, files: dict[str, str], responses: dict[str, dict]):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: responses.get(name))
    return con, res


# --- transforms -------------------------------------------------------------------------

@pytest.mark.parametrize("text,pence", [
    ("1755.00", 175500), ("0.05", 5), ("250", 25000), ("12.5", 1250), ("-250.00", -25000),
    ("£1,450.00", 145000), ("-£250.00", -25000), ("£-250.00", -25000), ("(250.00)", -25000),
    ("1 755.00", 175500),
])
def test_pounds_to_pence(text, pence):
    assert pounds_to_pence(text) == pence


@pytest.mark.parametrize("text", ["12.345", "abc", "1,45.00", "--5", "-£-5", "1.2.3", ""])
def test_pounds_to_pence_refuses_what_it_cannot_read(text):
    with pytest.raises(ValueError):
        pounds_to_pence(text)


def test_weekly_rent_becomes_monthly_x52_div12():
    # SPEC §11 #6. £300 pw = 1300.00 pcm exactly; £1 pw = 433.33p -> 433p
    assert weekly_to_monthly("300.00") == 130000
    assert weekly_to_monthly("1.00") == 433
    assert per_month(120000, "annual") == 10000
    assert per_month(6, "annual") == 1   # 0.5p rounds half up
    assert per_month(5, "annual") == 0


def test_dates():
    assert date_dmy("03/04/2026") == "2026-04-03"   # d/m, not m/d
    assert date_dmy("3.4.2026") == "2026-04-03"
    assert date_iso("2026-04-03") == "2026-04-03"
    for bad, fn in [("31/02/2026", date_dmy), ("2026/04/03", date_dmy), ("03/04/26", date_dmy),
                    ("03/04/2026", date_iso)]:
        with pytest.raises(ValueError):
            fn(bad)


@pytest.mark.parametrize("value,ftype,out", [
    ("Individual", "kind", "person"), ("Company", "kind", "company"), ("Ltd", "kind", "company"),
    ("Y", "bool", 1), ("n", "bool", 0), ("Monthly", "frequency", "monthly"), ("pw", "frequency", "weekly"),
    ("Current", "status", "current"), ("175500", "pence", 175500), ("2026-01-02", "date", "2026-01-02"),
])
def test_field_types(value, ftype, out):
    assert to_type(value, ftype) == out


@pytest.mark.parametrize("value,ftype", [
    ("Trust", "kind"), ("maybe", "bool"), ("fortnightly", "frequency"),
    ("1755.00", "pence"), ("03/04/2026", "date"),
])
def test_field_types_refuse_unknown_values(value, ftype):
    with pytest.raises(ValueError):
        to_type(value, ftype)


# --- format 1 package A, end to end through phase 2 -------------------------------------

def test_package_a_has_no_problems(run_a):
    _, res = run_a
    assert res.status == "done"
    assert res.parse.problems == []


def test_package_a_every_raw_row_gives_one_record_per_target_table(run_a):
    con, res = run_a
    raw = dict(con.execute("SELECT name, row_count FROM raw_files WHERE kind = 'table'").fetchall())
    assert res.parse.counts == {
        "balances": raw["balances.csv"], "deposits": raw["deposits.csv"], "landlords": raw["landlords.csv"],
        "ledger": raw["ledger.csv"], "properties": raw["properties.csv"], "tenancies": raw["tenancies.csv"],
        "tenants": raw["tenants.csv"], "tenancy_tenants": raw["tenants.csv"],
        "client_balances": raw["client_balances.csv"],
    }


def test_package_a_money_is_integer_pence_and_ledger_matches_answer(run_a, generated):
    con, _ = run_a
    answers = json.loads((generated / "answers.json").read_text())
    for table, fields in schema.TABLES.items():
        for f, t in fields.items():
            if t == "pence":
                bad = con.execute(f"SELECT COUNT(*) FROM norm_{table} WHERE {f} IS NOT NULL "
                                  f"AND typeof({f}) != 'integer'").fetchone()[0]
                assert bad == 0, f"{table}.{f}"
    (ledger,) = con.execute("SELECT SUM(amount) FROM norm_ledger").fetchone()
    (bank,) = con.execute("SELECT closing_balance FROM norm_balances").fetchone()
    assert ledger == answers["packages"]["A"]["ledger_total_pence"]
    assert bank == answers["packages"]["A"]["bank_pence"]


def test_package_a_record_points_back_to_its_raw_row(run_a):
    con, _ = run_a
    rec = con.execute("SELECT * FROM norm_tenancies WHERE id = 'T-001'").fetchone()
    (data,) = con.execute("SELECT data FROM raw_rows WHERE file_id = ? AND row_no = ?",
                          (rec["source_file"], rec["source_row"])).fetchone()
    raw = json.loads(data)
    assert raw["Tenancy Ref"] == "T-001"
    assert rec["rent_amount"] == pounds_to_pence(raw["Rental Amount"])
    assert rec["start_date"] == date_dmy(raw["Start Date"])
    assert rec["rent_monthly"] == rec["rent_amount"]  # monthly rent stays as it is


def test_package_a_field_map_is_stored(run_a):
    con, _ = run_a
    rows = con.execute("SELECT status, COUNT(*) FROM field_map GROUP BY status").fetchall()
    assert dict(rows) == {"accepted": 50}


# --- SPEC §6 code checks on a Mapper response -------------------------------------------

def test_bad_mappings_are_rejected_and_logged_good_ones_still_load(tmp_path):
    con, res = run_with(tmp_path, {"t.csv": "Ref,Rent,Odd\nT1,100.00,x\n"}, {"t.csv": {
        "file_kind": "tenancies", "mappings": [
            m("Ref", "tenancies.id"),
            m("Rent", "tenancies.rent_amount", "pounds_to_pence"),
            m("Odd", "tenancies.colour"),                      # not in schema
            m("Rent", "tenancies.rent_monthly", "guess"),      # unknown transform
            m("Missing", "tenancies.status"),                  # not in the file
            m("Odd", "tenants.full_name", "split_names"),      # not supported yet
        ]}})
    status = [r[0] for r in con.execute("SELECT status FROM field_map ORDER BY rowid")]
    assert status == ["accepted", "accepted", "rejected", "rejected", "rejected", "rejected"]
    # 4 rejected mappings + the rent period is unknown + the rent that was in a rejected column
    # is reported on its row, so the money does not vanish without a word
    assert len(res.parse.problems) == 6
    assert sum("amount for tenancies." in p.error for p in res.parse.problems) == 1
    assert res.parse.problems[-1].error.startswith("rent period unknown")
    rec = con.execute("SELECT id, rent_amount, rent_monthly FROM norm_tenancies").fetchone()
    assert tuple(rec) == ("T1", 10000, None)
    assert con.execute("SELECT COUNT(*) FROM norm_tenants").fetchone()[0] == 0


def test_unreadable_cell_is_left_empty_and_reported_not_guessed(tmp_path):
    con, res = run_with(tmp_path, {"l.csv": "Ref,Amount,Date\nE1,ten pounds,31/02/2026\nE2,5.00,01/03/2026\n"},
                        {"l.csv": {"file_kind": "ledger", "mappings": [
                            m("Ref", "ledger.id"), m("Amount", "ledger.amount", "pounds_to_pence"),
                            m("Date", "ledger.entry_date", "date_dmy")]}})
    rows = [tuple(r) for r in con.execute("SELECT id, amount, entry_date FROM norm_ledger ORDER BY id")]
    assert rows == [("E1", None, None), ("E2", 500, "2026-03-01")]
    assert [(p.row_no, p.source_field) for p in res.parse.problems] == [(1, "Amount"), (1, "Date")]


def test_wrong_transform_for_type_is_reported(tmp_path):
    # pounds text with transform none cannot become pence
    _, res = run_with(tmp_path, {"d.csv": "Ref,Amt\nD1,1450.00\n"},
                      {"d.csv": {"file_kind": "deposits", "mappings": [m("Ref", "deposits.id"),
                                                                       m("Amt", "deposits.amount")]}})
    # SPEC §6 trial load: a transform that cannot read most cells is rejected as a mapping
    assert any("trial load failed: 1 of 1 cells unreadable" in p.error for p in res.parse.problems)
    assert any(p.error == "required field not covered" and p.value == "deposits.tenancy_id"
               for p in res.parse.problems)


def test_one_bad_cell_does_not_fail_the_trial_load(tmp_path):
    lines = "Ref,Amount\n" + "".join(f"E{i},{i}.00\n" for i in range(1, 10)) + "E10,ten pounds\n"
    con, res = run_with(tmp_path, {"l.csv": lines}, {"l.csv": {"file_kind": "ledger", "mappings": [
        m("Ref", "ledger.id"), m("Amount", "ledger.amount", "pounds_to_pence")]}})
    assert con.execute("SELECT status FROM field_map WHERE source_field = 'Amount'").fetchone()[0] == "accepted"
    assert [p.row_no for p in res.parse.problems if p.source_field == "Amount"] == [10]


def test_file_without_mapping_is_reported(tmp_path):
    _, res = run_with(tmp_path, {"a.csv": "x,y\n1,2\n", "b.csv": "x,y\n1,2\n"},
                      {"b.csv": {"file_kind": "unknown", "mappings": []}})
    assert [(p.file_id, p.error) for p in res.parse.problems] == [("F-001", "file not mapped"),
                                                                    ("F-002", "file not mapped")]


def test_repeated_ref_is_kept_apart_not_overwritten(tmp_path):
    con, res = run_with(tmp_path, {"l.csv": "Ref,Name\nL1,Ann\nL1,Bob\n"},
                        {"l.csv": {"file_kind": "landlords", "mappings": [
                            m("Ref", "landlords.id"), m("Name", "landlords.full_name")]}})
    rows = [tuple(r) for r in con.execute("SELECT id, full_name FROM norm_landlords ORDER BY source_row")]
    assert rows == [("L1", "Ann"), ("L1#2", "Bob")]
    assert "repeated" in res.parse.problems[0].error


def test_record_without_ref_gets_a_row_based_id(tmp_path):
    con, _ = run_with(tmp_path, {"b.csv": "Account,Balance\nClient,10.00\n"},
                      {"b.csv": {"file_kind": "balances", "mappings": [
                          m("Account", "balances.account"), m("Balance", "balances.closing_balance", "pounds_to_pence")]}})
    assert tuple(con.execute("SELECT id, closing_balance FROM norm_balances").fetchone()) == ("F-001:1", 1000)


def test_weekly_rent_gets_monthly_from_frequency(tmp_path):
    con, _ = run_with(tmp_path, {"t.csv": "Ref,Rent,Freq\nT1,300.00,Weekly\n"},
                      {"t.csv": {"file_kind": "tenancies", "mappings": [
                          m("Ref", "tenancies.id"), m("Rent", "tenancies.rent_amount", "pounds_to_pence"),
                          m("Freq", "tenancies.rent_frequency")]}})
    assert tuple(con.execute("SELECT rent_amount, rent_frequency, rent_monthly FROM norm_tenancies").fetchone()) \
        == (30000, "weekly", 130000)


def test_text_is_trimmed_and_blank_becomes_null(tmp_path):
    con, _ = run_with(tmp_path, {"t.csv": "Ref,Name,Email\nTN1,  Mohammed   Gibson ,\n"},
                      {"t.csv": {"file_kind": "tenants", "mappings": [
                          m("Ref", "tenants.id"), m("Name", "tenants.full_name"), m("Email", "tenants.email")]}})
    assert tuple(con.execute("SELECT full_name, email FROM norm_tenants").fetchone()) == ("Mohammed Gibson", None)


def test_raw_rows_are_unchanged_by_parse(run_a):
    con, _ = run_a
    (data,) = con.execute("SELECT r.data FROM raw_rows r JOIN raw_files f USING (run_id, file_id) "
                          "WHERE f.name = 'tenants.csv' AND r.row_no = 1").fetchone()
    assert "Mohammed  Gibson" in data  # the double space stays in raw


def test_parse_failure_stops_run_and_writes_nothing(tmp_path, monkeypatch):
    (tmp_path / "a.csv").write_text("x,y\n1,2\n")
    con = db.connect(":memory:")

    def boom(con_, run_id, answers):
        con_.execute("INSERT INTO field_map (run_id, file_id, status) VALUES (?, 'F-001', 'accepted')", (run_id,))
        raise RuntimeError("mapper down")

    monkeypatch.setattr(orchestrator.normalize, "write", boom)
    with pytest.raises(RuntimeError):
        orchestrator.run_folder(con, tmp_path, NOW, lambda *a: None)
    assert con.execute("SELECT status FROM runs").fetchone()[0] == "stopped"
    assert con.execute("SELECT COUNT(*) FROM field_map").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM raw_rows").fetchone()[0] == 1  # intake stays


def test_short_row_is_reported_and_its_record_kept(tmp_path):
    lines = ["Ref,Date,Tenancy,Amount"] + [f"E{i},01/05/2026,T-001,250.00" for i in range(1, 11)]
    lines.insert(5, "Orange cat hit me")
    con, res = run_with(tmp_path, {"l.csv": "\n".join(lines) + "\n"}, {"l.csv": {
        "file_kind": "ledger", "mappings": [
            m("Ref", "ledger.id"), m("Date", "ledger.entry_date", "date_dmy"),
            m("Tenancy", "ledger.tenancy_id"), m("Amount", "ledger.amount", "pounds_to_pence")]}})
    rec = con.execute("SELECT id, entry_date, amount, source_row FROM norm_ledger WHERE source_row = 5").fetchone()
    assert tuple(rec) == ("Orange cat hit me", None, None, 5)
    assert [(p.row_no, p.error) for p in res.parse.problems] == [(5, "row has 1 cells, header has 4")]
    assert con.execute("SELECT COUNT(*) FROM norm_ledger").fetchone()[0] == 11


def test_long_row_is_reported(tmp_path):
    lines = ["a,b"] + [f"TN{i},Ann" for i in range(10)] + ["TN10,Bob,5"]
    _, res = run_with(tmp_path, {"t.csv": "\n".join(lines) + "\n"}, {"t.csv": {
        "file_kind": "tenants", "mappings": [m("a", "tenants.id"), m("b", "tenants.full_name")]}})
    assert [(p.row_no, p.error) for p in res.parse.problems] == [(11, "row has 3 cells, header has 2")]
