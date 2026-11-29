"""SPEC §6: fields over several columns, a column's own words, an amount and its direction, link
files, records assembled from several files. No LLM calls."""

import json
import re
from pathlib import Path

import pytest

from letmiga import db, intake, normalize, schema
from letmiga.agents import mapper as mapper_role
from letmiga.generator.cli import main as generate

FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


def m(src, target, transform="none", **extra):
    d = {"target": target, "transform": transform, "confidence": 0.9, **extra}
    if isinstance(src, list):
        d["source_fields"] = src
    else:
        d["source_field"] = src
    return d


def run_files(tmp_path, files: dict[str, str], answers: dict[str, dict]):
    folder = tmp_path / "in"
    folder.mkdir()
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    con = db.connect(":memory:")
    con.execute("INSERT INTO runs (run_id, source_folder, started_at, status) VALUES ('r', 'x', 't', 'running')")
    intake.load_folder(con, "r", folder)
    res = normalize.write(con, "r", normalize.ask_mapper(con, "r", lambda name, h, s: answers.get(name)))
    return con, res


def rows(con, table, *cols):
    return con.execute(f"SELECT {', '.join(cols)} FROM norm_{table} WHERE run_id = 'r' ORDER BY id").fetchall()


# --- reading one field ------------------------------------------------------------------

def test_a_name_over_two_columns_is_joined(tmp_path):
    con, _ = run_files(tmp_path, {"t.csv": "id,first,last\nTN-1,Ann,Lee\nTN-2,,Khan\n"},
                       {"t.csv": {"file_kind": "tenants", "mappings": [
                           m("id", "tenants.id"), m(["first", "last"], "tenants.full_name", join=" ")]}})
    assert [tuple(r) for r in rows(con, "tenants", "id", "full_name")] == [("TN-1", "Ann Lee"), ("TN-2", "Khan")]
    (src, detail) = con.execute("SELECT source_field, detail FROM field_map WHERE target_field = 'full_name'").fetchone()
    assert src == "first + last" and json.loads(detail)["source_fields"] == ["first", "last"]


def test_status_flags_read_through_the_columns_own_words(tmp_path):
    con, _ = run_files(tmp_path, {"t.csv": "OID,IsEnded\nT-1,false\nT-2,true\nT-3,maybe\n"},
                       {"t.csv": {"file_kind": "tenancies", "mappings": [
                           m("OID", "tenancies.id"),
                           m("IsEnded", "tenancies.status", values={"true": "ended", "false": "current"})]}})
    assert [tuple(r) for r in rows(con, "tenancies", "id", "status")] == [
        ("T-1", "current"), ("T-2", "ended"), ("T-3", None)]
    err = con.execute("SELECT error FROM parse_problems WHERE value = 'maybe'").fetchone()[0]
    assert "not in the mapping's values" in err  # an unlisted value is never guessed


def test_an_amount_takes_its_sign_from_the_direction_column(tmp_path):
    con, _ = run_files(tmp_path, {"l.csv": "id,date,dir,net\nE1,2026-05-01,credit,850\nE2,2026-05-02,debit,100.5\n"
                                           "E3,2026-05-03,void,1\n"},
                       {"l.csv": {"file_kind": "ledger", "mappings": [
                           m("id", "ledger.id"), m("date", "ledger.entry_date", "date_iso"),
                           m("net", "ledger.amount", "pounds_to_pence",
                             sign_by={"field": "dir", "negative": ["debit"], "positive": ["credit"]})]}})
    assert [tuple(r) for r in rows(con, "ledger", "id", "amount")] == [("E1", 85000), ("E2", -10050), ("E3", None)]


def test_sign_by_is_only_for_amounts():
    a = {"file_kind": "tenants", "mappings": [m("n", "tenants.full_name", sign_by={"field": "d", "negative": ["x"]})]}
    assert any("only for an amount" in p for p in mapper_role.validate_format(a))


def test_values_that_do_not_cover_the_column_are_sent_back():
    a = {"mappings": [m("s", "tenancies.status", values={"finished": "ended"})]}
    got = mapper_role.trial_problems(a, [{"s": "finished"}, {"s": "current"}, {"s": "finished"}])
    assert got and "'current'" in got[0]


def test_a_mapping_naming_a_missing_column_is_rejected(tmp_path):
    con, res = run_files(tmp_path, {"t.csv": "id,first\nTN-1,Ann\n"},
                         {"t.csv": {"file_kind": "tenants", "mappings": [
                             m("id", "tenants.id"), m(["first", "nope"], "tenants.full_name")]}})
    assert any("not in file: 'nope'" in p.error for p in res.problems)


# --- records over several files ---------------------------------------------------------

LL_A = "ref,name,email\nL-1,Ann Lee,ann@x.org\nL-2,Bob Ray,bob@x.org\n"
LL_B = "ref,bank\nL-1,11-22-33 12345678\nL-2,44-55-66 87654321\n"
ANS_A = {"file_kind": "landlords", "mappings": [m("ref", "landlords.id"), m("name", "landlords.full_name"),
                                                m("email", "landlords.email")]}
ANS_B = {"file_kind": "landlords", "mappings": [m("ref", "landlords.id"), m("bank", "landlords.bank_key")]}


def test_a_record_split_by_columns_is_assembled_into_one(tmp_path):
    con, res = run_files(tmp_path, {"a.csv": LL_A, "b.csv": LL_B}, {"a.csv": ANS_A, "b.csv": ANS_B})
    assert [tuple(r) for r in rows(con, "landlords", "id", "full_name", "bank_key")] == [
        ("L-1", "Ann Lee", "11-22-33 12345678"), ("L-2", "Bob Ray", "44-55-66 87654321")]
    assert not [p for p in res.problems if "required" in p.error]  # full_name comes from the other file


def test_same_id_with_other_values_is_kept_apart_not_assembled(tmp_path):
    """Two branches numbered alike: L-1 is Ann in one file, Bob in the other. Never one record."""
    other = "ref,name\nL-1,Bob Ray\n"
    con, res = run_files(tmp_path, {"a.csv": LL_A, "b.csv": other},
                         {"a.csv": ANS_A, "b.csv": {"file_kind": "landlords", "mappings": [
                             m("ref", "landlords.id"), m("name", "landlords.full_name")]}})
    assert [r[0] for r in rows(con, "landlords", "id")] == ["L-1", "L-1#2", "L-2"]
    assert any("kept apart, not assembled" in p.error for p in res.problems)


def test_a_cell_problem_in_the_second_file_flags_the_assembled_record(tmp_path):
    ans_b = {"file_kind": "landlords", "mappings": [
        m("ref", "landlords.id"), m("bank", "landlords.kind")]}
    con, res = run_files(tmp_path, {"a.csv": LL_A, "b.csv": "ref,bank\nL-1,maybe\nL-2,company\n"},
                         {"a.csv": ANS_A, "b.csv": ans_b})
    (fid_a,) = con.execute("SELECT file_id FROM raw_files WHERE name = 'a.csv'").fetchone()
    flagged = [(p.file_id, p.row_no) for p in res.problems if p.value == "maybe"]
    src = con.execute("SELECT source_file, source_row FROM norm_landlords WHERE id = 'L-1'").fetchone()
    assert flagged == [(fid_a, src[1])] == [tuple(src)]


def test_a_deposit_beside_its_tenancy_makes_no_empty_deposit(tmp_path):
    text = "ten,dep_amount,scheme\nT-1,1200.00,DPS\nT-2,,\n"
    con, _ = run_files(tmp_path, {"t.csv": text}, {"t.csv": {"file_kind": "tenancies", "mappings": [
        m("ten", "tenancies.id"), m("ten", "deposits.tenancy_id"),
        m("dep_amount", "deposits.amount", "pounds_to_pence"), m("scheme", "deposits.scheme")]}})
    assert [tuple(r) for r in rows(con, "deposits", "tenancy_id", "amount")] == [("T-1", 120000)]
    assert len(rows(con, "tenancies", "id")) == 2


def test_a_link_file_is_a_kind_of_its_own(tmp_path):
    files = {"links.csv": "tenancyId,associatedId,isMain\nT-1,TN-1,true\nT-1,TN-2,false\n",
             "ten.csv": "id\nT-1\n", "tn.csv": "id,name\nTN-1,Ann\nTN-2,Bob\n"}
    ans = {"links.csv": {"file_kind": "tenancy_tenants", "mappings": [
               m("tenancyId", "tenancy_tenants.tenancy_id"), m("associatedId", "tenancy_tenants.tenant_id"),
               m("isMain", "tenancy_tenants.is_lead")]},
           "ten.csv": {"file_kind": "tenancies", "mappings": [m("id", "tenancies.id")]},
           "tn.csv": {"file_kind": "tenants", "mappings": [m("id", "tenants.id"), m("name", "tenants.full_name")]}}
    assert "tenancy_tenants" in mapper_role.FILE_KINDS
    con, res = run_files(tmp_path, files, ans)
    got = con.execute("SELECT tenancy_id, tenant_id, is_lead FROM norm_tenancy_tenants ORDER BY tenant_id").fetchall()
    assert [tuple(r) for r in got] == [("T-1", "TN-1", 1), ("T-1", "TN-2", 0)]


# --- format 1 re-cut gives the very same records ----------------------------------------

def header_mapper(saved: dict, folder: Path):
    """Stand-in Mapper for a re-cut format 1: each file gets the format 1 mappings whose columns it
    has. It knows nothing of the cut; only what is in each file decides."""
    by_kind = list(saved.values())

    def answer(name, headers, sample):
        best, kind = [], None
        for a in by_kind:
            ms = [x for x in a["mappings"] if x["source_field"] in headers]
            if len(ms) > len(best):
                best, kind = ms, a["file_kind"]
        extra = []
        if "Deposit Held" in headers:  # the deposit columns beside the tenancy
            extra = [m("Tenancy Ref", "deposits.tenancy_id"), m("Deposit Ref", "deposits.id"),
                     m("Deposit Held", "deposits.amount", "pounds_to_pence"), m("Scheme", "deposits.scheme"),
                     m("Scheme Reference", "deposits.registration_no"), m("Held By", "deposits.held_by")]
        return {"file_kind": kind, "mappings": best + extra, "split_by": None}
    return answer


def norm_state(con, run_id):
    """Every record's fields. An id made from file and row (F-001:1) says where the row sat, which
    a re-cut changes by design; it is blanked."""
    out = {}
    for t, fields in schema.TABLES.items():
        out[t] = sorted(tuple("" if (f == "id" and re.fullmatch(r"F-\d+:\d+", str(v))) else v
                              for f, v in zip(fields, r))
                        for r in con.execute(f"SELECT {', '.join(fields)} FROM norm_{t} WHERE run_id = ?", (run_id,)))
    return out


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    out = tmp_path_factory.mktemp("gen")
    for f in ("format1", "format1_reshaped"):
        assert generate(["--format", f, "--out", str(out)]) == 0
    return out


def load_run(folder: Path, mapper):
    con = db.connect(":memory:")
    con.execute("INSERT INTO runs (run_id, source_folder, started_at, status) VALUES ('r', 'x', 't', 'running')")
    intake.load_folder(con, "r", folder)
    normalize.write(con, "r", normalize.ask_mapper(con, "r", mapper))
    return con


def test_reshaped_format1_parses_into_the_same_records(generated):
    saved = json.loads(FIXTURE.read_text())
    plain = load_run(generated / "format1" / "handover_A", normalize.fixture_mapper(FIXTURE))
    cut_folder = generated / "format1_reshaped" / "handover_A"
    cut = load_run(cut_folder, header_mapper(saved, cut_folder))
    a, b = norm_state(plain, "r"), norm_state(cut, "r")
    for t in schema.TABLES:
        assert a[t] == b[t], t
    assert not cut.execute("SELECT COUNT(*) FROM parse_problems WHERE run_id = 'r' AND error LIKE '%kept apart%'"
                           ).fetchone()[0]


def test_reshaped_format1_runs_end_to_end_like_format1(generated):
    """The whole pipeline, offline: the same money gate, the conservation check counts every row
    (a row assembled into another file's record included), the same staged records."""
    from letmiga.evaluate import run_one
    from letmiga.registry import replay
    saved = json.loads(FIXTURE.read_text())
    reg = replay(generated / "registry.json")
    results = {}
    for fmt, mapper in (("format1", normalize.fixture_mapper(FIXTURE)),
                        ("format1_reshaped", header_mapper(saved, generated / "format1_reshaped" / "handover_A"))):
        con, rid = run_one(generated / fmt / "handover_A", mapper, registry=reg)
        status, why = con.execute("SELECT status, stop_reason FROM runs WHERE run_id = ?", (rid,)).fetchone()
        gate = con.execute("SELECT verdict FROM money_gate WHERE run_id = ?", (rid,)).fetchone()[0]
        lost = con.execute("SELECT COUNT(*) FROM parse_problems WHERE run_id = ? AND error LIKE '%lost%'", (rid,)).fetchone()[0]
        staged = {t: con.execute(f"SELECT COUNT(*), SUM(review_status = 'clean') FROM stg_{t} WHERE run_id = ?",
                                 (rid,)).fetchone() for t in ("landlords", "properties", "tenancies", "deposits", "ledger")}
        results[fmt] = (status, why, gate, lost, {t: tuple(v) for t, v in staged.items()})
    assert results["format1_reshaped"] == results["format1"]
    assert results["format1"][2] == "match"


def test_sign_by_on_amounts_that_already_carry_a_sign_is_refused():
    """Eval 2026-11-29: a signed Amount column with Type as direction; one type put on the wrong
    side flipped money out into money in and the run did not reconcile."""
    rows_ = [{"Amount": "1300.00", "Type": "Rent"}, {"Amount": "-200.00", "Type": "Deposit To Scheme"}]
    signed = m("Amount", "ledger.amount", "pounds_to_pence",
               sign_by={"field": "Type", "negative": [], "positive": ["Rent", "Deposit To Scheme"]})
    assert "already carries its sign" in normalize.sign_problem(signed, rows_)
    assert any("already carries its sign" in p for p in mapper_role.trial_problems({"mappings": [signed]}, rows_))
    itself = m("Amount", "ledger.amount", "pounds_to_pence", sign_by={"field": "Amount", "negative": ["-200.00"]})
    assert "amount column itself" in normalize.sign_problem(itself, rows_)


def test_code_reads_a_signed_column_as_written_when_sign_by_is_left_in(tmp_path):
    text = "id,date,Type,Amount\nE1,2026-05-01,Rent,1300.00\nE2,2026-05-02,Deposit To Scheme,-200.00\n"
    con, res = run_files(tmp_path, {"l.csv": text}, {"l.csv": {"file_kind": "ledger", "mappings": [
        m("id", "ledger.id"), m("date", "ledger.entry_date", "date_iso"),
        m("Amount", "ledger.amount", "pounds_to_pence",
          sign_by={"field": "Type", "negative": [], "positive": ["Rent", "Deposit To Scheme"]})]}})
    assert [tuple(r) for r in rows(con, "ledger", "id", "amount")] == [("E1", 130000), ("E2", -20000)]
    assert any("sign_by not used" in p.error for p in res.problems)
