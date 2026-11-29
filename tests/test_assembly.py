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


# --- cases found by the re-cut formats, eval 2026-11-29 ---------------------------------

TERMS = "tid,start\nT-1,2026-01-01\nT-2,2026-02-01\n"
TERMS_ANS = {"file_kind": "tenancies", "mappings": [m("tid", "tenancies.id"), m("start", "tenancies.start_date", "date_iso")]}


def test_a_file_of_another_kind_adds_fields_to_records_it_names_by_id(tmp_path):
    """Rent kept beside the deposit, in a file about deposits: it joins its tenancy by the id."""
    money = "dep,tid,rent,freq,held\nD-1,T-1,900.00,Monthly,1000.00\nD-2,T-2,800.00,Monthly,950.00\n"
    ans = {"file_kind": "deposits", "mappings": [
        m("dep", "deposits.id"), m("tid", "deposits.tenancy_id"), m("held", "deposits.amount", "pounds_to_pence"),
        m("tid", "tenancies.id"), m("rent", "tenancies.rent_amount", "pounds_to_pence"),
        m("freq", "tenancies.rent_frequency")]}
    for order in ({"a.csv": TERMS, "b.csv": money}, {"a.csv": money, "b.csv": TERMS}):  # either file first
        (tmp_path / str(len(order["a.csv"]))).mkdir()
        names = {"a.csv": TERMS_ANS if order["a.csv"] is TERMS else ans,
                 "b.csv": TERMS_ANS if order["b.csv"] is TERMS else ans}
        con, res = run_files(tmp_path / str(len(order["a.csv"])), order, names)
        assert [tuple(r) for r in rows(con, "tenancies", "id", "start_date", "rent_monthly")] == [
            ("T-1", "2026-01-01", 90000), ("T-2", "2026-02-01", 80000)]
        assert len(rows(con, "deposits", "id")) == 2
        assert not [p for p in res.problems if "rejected" in p.error]


def test_adding_fields_never_makes_a_second_record(tmp_path):
    """The other file disagrees on a value: reported, and no 'T-1#2' appears."""
    money = "dep,tid,start,held\nD-1,T-1,2025-12-25,1000.00\nD-9,T-9,2026-01-01,1.00\n"
    ans = {"file_kind": "deposits", "mappings": [
        m("dep", "deposits.id"), m("tid", "deposits.tenancy_id"), m("held", "deposits.amount", "pounds_to_pence"),
        m("tid", "tenancies.id"), m("start", "tenancies.start_date", "date_iso")]}
    con, res = run_files(tmp_path, {"a.csv": TERMS + "T-9,2026-01-01\n" + "T-8,2026-01-01\nT-7,2026-01-01\n",
                                    "b.csv": money + "D-8,T-8,2026-01-01,1.00\nD-7,T-7,2026-01-01,1.00\n"},
                         {"a.csv": TERMS_ANS, "b.csv": ans})
    assert [r[0] for r in rows(con, "tenancies", "id")] == ["T-1", "T-2", "T-7", "T-8", "T-9"]
    assert rows(con, "tenancies", "start_date")[0][0] == "2026-01-01"  # the tenancies file's own value stays
    assert any("these values not used" in p.error for p in res.problems)


def test_an_amount_in_a_rejected_column_is_reported_on_every_row(tmp_path):
    con, res = run_files(tmp_path, {"t.csv": "tid,rent\nT-1,900.00\nT-2,\n"}, {"t.csv": {
        "file_kind": "tenancies", "mappings": [m("tid", "tenancies.id"),
                                               m("rent", "tenancies.rent_amount", "date_iso")]}})
    lost = [p for p in res.problems if "not read" in p.error]
    assert [(p.row_no, p.value) for p in lost] == [(1, "900.00")]


@pytest.mark.parametrize("cell,unit,building", [
    ("Flat 29, Raphael Court", "Flat 29", "Raphael Court"),
    ("Flat 3, 7", "Flat 3", "7"),
    ("Flat 15, Felix Court, 23A", "Flat 15", "Felix Court, 23A"),
    ("Apartment 2003, The Robinson Building", "Apartment 2003", "The Robinson Building"),
    ("Flat 2A", "Flat 2A", None),
    ("2003, The Robinson Building", "2003", "The Robinson Building"),   # a bare number before a name
    ("7A, Coopers Court", "7A", "Coopers Court"),
    ("Felix Court, 23A", None, "Felix Court, 23A"),                     # a name, then its street number
    ("Raphael Court", None, "Raphael Court"),
    ("53", None, "53"),
])
def test_a_flat_inside_the_building_cell_goes_to_unit(cell, unit, building):
    rec = {"building_no": cell, "unit": None}
    normalize.derive("properties", rec)
    assert (rec["unit"], rec["building_no"]) == (unit, building)


def test_a_unit_column_is_never_overwritten():
    rec = {"building_no": "Flat 9, Court", "unit": "Flat 2"}
    normalize.derive("properties", rec)
    assert rec == {"building_no": "Flat 9, Court", "unit": "Flat 2"}


def test_a_column_naming_a_tenancy_or_a_landlord_fills_each_field_where_it_points(tmp_path):
    """A ledger "Posted to" column with tenancy refs and landlord refs mixed."""
    files = {"ll.csv": "ref,name\nL-1,Ann Lee\n", "ten.csv": "id,start\nT-1,2026-01-01\n",
             "led.csv": "id,date,to,amt\nE1,2026-05-01,T-1,900.00\nE2,2026-05-02,L-1,-800.00\n"}
    ans = {"ll.csv": {"file_kind": "landlords", "mappings": [m("ref", "landlords.id"), m("name", "landlords.full_name")]},
           "ten.csv": TERMS_ANS | {"mappings": [m("id", "tenancies.id"), m("start", "tenancies.start_date", "date_iso")]},
           "led.csv": {"file_kind": "ledger", "mappings": [
               m("id", "ledger.id"), m("date", "ledger.entry_date", "date_iso"),
               m("amt", "ledger.amount", "pounds_to_pence"),
               m("to", "ledger.tenancy_id"), m("to", "ledger.landlord_id")]}}
    con, res = run_files(tmp_path, files, ans)
    assert [tuple(r) for r in rows(con, "ledger", "id", "tenancy_id", "landlord_id")] == [
        ("E1", "T-1", None), ("E2", None, "L-1")]
    assert not [p for p in res.problems if "rejected" in p.error]


# --- two identifiers of one record (SPEC §6 alt_id) -------------------------------------

LL_TWO = "LandlordID,LandlordRef,Name\n1623328,L-1,Ann Lee\n6891364,L-2,Bob Ray\n"
LL_TWO_ANS = {"file_kind": "landlords", "mappings": [m("LandlordRef", "landlords.id"), m("LandlordID", "landlords.alt_id"),
                                                     m("Name", "landlords.full_name")]}


def test_a_reference_by_the_other_identifier_is_repointed(tmp_path):
    files = {"ll.csv": LL_TWO, "pr.csv": "id,owner\nP-1,1623328\nP-2,L-2\nP-3,9999999\nP-4,6891364\nP-5,L-1\n"}
    ans = {"ll.csv": LL_TWO_ANS, "pr.csv": {"file_kind": "properties", "mappings": [
        m("id", "properties.id"), m("owner", "properties.landlord_id")]}}
    con, res = run_files(tmp_path, files, ans)
    assert [tuple(r) for r in rows(con, "properties", "id", "landlord_id")] == [
        ("P-1", "L-1"), ("P-2", "L-2"), ("P-3", "9999999"),     # an unknown number is left as written
        ("P-4", "L-2"), ("P-5", "L-1")]
    assert not [p for p in res.problems if "rejected" in p.error]  # both names count as ids of landlords
    assert con.execute("SELECT COUNT(*) FROM norm_landlords").fetchone()[0] == 2  # alt_id made no column, no record


def test_a_file_keyed_by_the_other_identifier_joins_the_same_record(tmp_path):
    """The bank file knows the landlord only by the system number; it is listed first on purpose."""
    files = {"a_bank.csv": "LandlordID,Bank\n1623328,11-22-33 12345678\n6891364,44-55-66 87654321\n",
             "b_ll.csv": LL_TWO}
    ans = {"b_ll.csv": LL_TWO_ANS, "a_bank.csv": {"file_kind": "landlords", "mappings": [
        m("LandlordID", "landlords.id"), m("Bank", "landlords.bank_key")]}}
    con, _ = run_files(tmp_path, files, ans)
    assert [tuple(r) for r in rows(con, "landlords", "id", "full_name", "bank_key")] == [
        ("L-1", "Ann Lee", "11-22-33 12345678"), ("L-2", "Bob Ray", "44-55-66 87654321")]


def test_alt_id_exists_only_where_a_record_can_be_pointed_at():
    assert schema.field_type("landlords.alt_id") == "ref" and schema.field_type("tenancies.alt_id") == "ref"
    assert schema.field_type("ledger.alt_id") is None and schema.field_type("deposits.alt_id") is None
    assert "landlords.alt_id" in mapper_role.render_prompt(6)


def two_ids_mapper(saved: dict):
    """Format 1's mappings, with the system-number column of each record as its other identifier
    and the links that use the number mapped to the reference fields."""
    extra = {"Landlord ID": {"landlords": "landlords.alt_id", "properties": "properties.landlord_id",
                             "balances": "client_balances.client_id"},
             "Property ID": {"properties": "properties.alt_id", "tenancies": "tenancies.property_id"},
             "Tenancy ID": {"tenancies": "tenancies.alt_id", "deposits": "deposits.tenancy_id"}}

    def answer(name, headers, sample):
        a = saved[name]
        ms = [x for x in a["mappings"] if x["source_field"] in headers]
        kind = "balances" if name == "client_balances.csv" else a["file_kind"]
        ms += [m(h, extra[h][kind]) for h in headers if h in extra and kind in extra[h]]
        return {"file_kind": a["file_kind"], "mappings": ms, "split_by": None}
    return answer


def test_format1_with_two_identifiers_parses_into_the_same_records(tmp_path_factory):
    out = tmp_path_factory.mktemp("two")
    for f in ("format1", "format1_two_ids"):
        assert generate(["--format", f, "--out", str(out)]) == 0
    saved = json.loads(FIXTURE.read_text())
    plain = load_run(out / "format1" / "handover_A", normalize.fixture_mapper(FIXTURE))
    two = load_run(out / "format1_two_ids" / "handover_A", two_ids_mapper(saved))
    a, b = norm_state(plain, "r"), norm_state(two, "r")
    for t in schema.TABLES:
        assert a[t] == b[t], t
    assert two.execute("SELECT COUNT(*) FROM id_aliases").fetchone()[0] == 60 + 120 + 110


def test_a_ledger_line_posted_to_a_tenancy_belongs_to_its_landlord(tmp_path):
    """Eval 2026-11-29 (Street as Excel): rent posted to tenancies with no landlord was counted as
    unallocated money, and every landlord's client ledger came out negative."""
    files = {"ll.csv": "ref,name\nL-1,Ann Lee\n", "pr.csv": "id,owner\nP-1,L-1\n",
             "ten.csv": "id,prop\nT-1,P-1\n",
             "led.csv": "id,date,to,amt\nE1,2026-05-01,T-1,900.00\nE2,2026-05-02,L-1,-800.00\n"
                        + "".join(f"E{n},2026-06-0{n - 2},T-1,1.00\n" for n in range(3, 10)) + "E10,2026-07-01,T-9,5.00\n"}
    ans = {"ll.csv": {"file_kind": "landlords", "mappings": [m("ref", "landlords.id"), m("name", "landlords.full_name")]},
           "pr.csv": {"file_kind": "properties", "mappings": [m("id", "properties.id"), m("owner", "properties.landlord_id")]},
           "ten.csv": {"file_kind": "tenancies", "mappings": [m("id", "tenancies.id"), m("prop", "tenancies.property_id")]},
           "led.csv": {"file_kind": "ledger", "mappings": [
               m("id", "ledger.id"), m("date", "ledger.entry_date", "date_iso"),
               m("amt", "ledger.amount", "pounds_to_pence"),
               m("to", "ledger.tenancy_id"), m("to", "ledger.landlord_id")]}}
    con, _ = run_files(tmp_path, files, ans)
    got = {r[0]: (r[1], r[2]) for r in rows(con, "ledger", "id", "tenancy_id", "landlord_id")}
    assert got["E1"] == ("T-1", "L-1") and got["E2"] == (None, "L-1")
    assert got["E10"] == (None, None)  # a tenancy nothing holds: not a tenancy, no landlord, unallocated
    from letmiga.checks import client_ledgers
    held, _, unallocated = client_ledgers([dict(r) for r in con.execute(
        "SELECT * FROM norm_ledger WHERE run_id = 'r'")], None)
    assert held == {"L-1": 90000 - 80000 + 700} and unallocated == 500


def test_a_deposit_whose_scheme_cell_says_none_is_still_a_deposit(tmp_path):
    """Eval 2026-11-29 (Alto-like): scheme "None" was read as empty, every deposit field came out
    empty and the record was dropped, so the one unprotected deposit was never flagged."""
    text = "ten,scheme,reg\nT-1,None,\nT-2,DPS,DPS-1\nT-3,,\n"
    con, _ = run_files(tmp_path, {"t.csv": text}, {"t.csv": {"file_kind": "tenancies", "mappings": [
        m("ten", "tenancies.id"), m("ten", "deposits.tenancy_id"),
        m("scheme", "deposits.scheme", values={"None": "", "DPS": "DPS"}), m("reg", "deposits.registration_no")]}})
    assert [tuple(r) for r in rows(con, "deposits", "tenancy_id", "scheme", "registration_no")] == [
        ("T-1", None, None), ("T-2", "DPS", "DPS-1")]   # T-3 wrote nothing: no deposit


def test_a_row_with_no_id_and_nothing_but_references_is_no_record(tmp_path):
    """Eval 2026-11-29 (format 2 re-cut): deposits beside the rent in a file named a deposits file;
    a tenancy with no deposit made an empty deposit record, flagged unprotected."""
    text = "tenancy_id,deposit_id,amount,scheme_ref\nT-1,D-1,1000.00,DPS-1\nT-2,,,\n"
    con, _ = run_files(tmp_path, {"d.csv": text}, {"d.csv": {"file_kind": "deposits", "mappings": [
        m("deposit_id", "deposits.id"), m("tenancy_id", "deposits.tenancy_id"),
        m("amount", "deposits.amount", "pounds_to_pence"), m("scheme_ref", "deposits.registration_no")]}})
    assert [r[0] for r in rows(con, "deposits", "id")] == ["D-1"]


# --- required fields left empty (decided 2026-11-29) ---------------------------------------

CONTACTS = ("id,companyName,forename,surname,email\nC1,,Ann,Lee,a@x.org\nC2,Wexcombe Rentals Ltd,,,w@x.org\n"
            "C3,,Bob,Ray,b@x.org\nC4,Tidewell Estates Ltd,,,t@x.org\nC5,,Kim,Ho,k@x.org\n")


def test_a_record_with_an_empty_required_field_is_reported_on_its_row(tmp_path):
    """Eval 2026-11-29 (Alto-like): the company-name column was used only for the kind; eight
    companies had no name and nothing said so."""
    ans = {"c.csv": {"file_kind": "landlords", "mappings": [
        m("id", "landlords.id"), m(["forename", "surname"], "landlords.full_name", join=" "),
        m("email", "landlords.email")]}}
    con, res = run_files(tmp_path, {"c.csv": CONTACTS}, ans)
    empty = sorted((p.row_no, p.value) for p in res.problems if "is empty in this record" in p.error)
    assert empty == [(2, "C2"), (4, "C4")]
    from letmiga.staging import row_flags
    flags = row_flags(con, "r")
    assert any("landlords.full_name" in why for (f, row), whys in flags.items() if row == 2 for why in whys)


def test_the_mapper_is_told_which_column_fills_the_empty_rows():
    from letmiga.normalize import cross_file_problems
    import csv, io
    rows_ = list(csv.DictReader(io.StringIO(CONTACTS)))
    resp = {"file_kind": "landlords", "mappings": [
        m("id", "landlords.id"), m(["forename", "surname"], "landlords.full_name", join=" "), m("email", "landlords.email")]}
    got = cross_file_problems([("c.csv", "c.csv", list(rows_[0]), resp)], lambda f: rows_)["c.csv"]
    assert got[0]["advice"] and "'companyName' is written in 2 of those rows" in got[0]["reason"]
    resp["mappings"][1] = m(["companyName", "forename", "surname"], "landlords.full_name", join=" ")
    left = cross_file_problems([("c.csv", "c.csv", list(rows_[0]), resp)], lambda f: rows_).get("c.csv", [])
    assert not [x for x in left if "is empty in" in x["reason"]]


def test_a_name_that_comes_from_another_file_is_not_empty(tmp_path):
    con, res = run_files(tmp_path, {"a.csv": LL_A, "b.csv": LL_B}, {"a.csv": ANS_A, "b.csv": ANS_B})
    assert not [p for p in res.problems if "is empty in this record" in p.error]


def test_a_company_name_column_gives_the_name_and_the_kind(tmp_path):
    """Eval 2026-11-29 (Alto-like): companyName went into the name, nothing said who is a company."""
    ans = {"c.csv": {"file_kind": "landlords", "mappings": [
        m("id", "landlords.id"), m(["companyName", "forename", "surname"], "landlords.full_name", join=" "),
        m("companyName", "landlords.kind", "company_if_filled"), m("email", "landlords.email")]}}
    con, res = run_files(tmp_path, {"c.csv": CONTACTS}, ans)
    assert [tuple(r) for r in rows(con, "landlords", "id", "full_name", "kind")] == [
        ("C1", "Ann Lee", "person"), ("C2", "Wexcombe Rentals Ltd", "company"), ("C3", "Bob Ray", "person"),
        ("C4", "Tidewell Estates Ltd", "company"), ("C5", "Kim Ho", "person")]
    assert not [p for p in res.problems if "rejected" in p.error]


def test_the_mapper_is_told_a_partly_written_name_column_may_be_the_kind():
    from letmiga.normalize import cross_file_problems
    import csv, io
    rows_ = list(csv.DictReader(io.StringIO(CONTACTS)))
    resp = {"file_kind": "landlords", "mappings": [
        m("id", "landlords.id"), m(["companyName", "forename", "surname"], "landlords.full_name", join=" "),
        m("email", "landlords.email")]}
    got = cross_file_problems([("c.csv", "c.csv", list(rows_[0]), resp)], lambda f: rows_)["c.csv"]
    assert got[0]["advice"] and "company_if_filled" in got[0]["reason"] and "'companyName'" in got[0]["reason"]
    resp["mappings"].append(m("companyName", "landlords.kind", "company_if_filled"))
    assert cross_file_problems([("c.csv", "c.csv", list(rows_[0]), resp)], lambda f: rows_) == {}


def test_a_name_written_surname_first_in_another_file_is_the_same_record():
    """Decided 2026-11-29 (format4 run): the bank file wrote 'SMITH, Karen' for 'Karen SMITH' and the
    landlord was kept apart as a third record, so its duplicate went to a person in 2 runs of 3."""
    from letmiga import keys
    from letmiga.normalize import _conflicts
    assert keys.same_name("SMITH, Karen", "Karen Smith") and not keys.same_name("Karen Jones", "Karen Smith")
    assert _conflicts("landlords", {"full_name": "Karen SMITH", "email": "k@x.net"}, {"full_name": "SMITH, Karen"}) == []
    assert _conflicts("landlords", {"full_name": "Karen SMITH"}, {"full_name": "Karen JONES"})       # still kept apart
