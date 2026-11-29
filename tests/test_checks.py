"""Duplicate landlords: SPEC §11 #1, §7 Merge, §6 Identity code checks. No LLM."""

import json
from pathlib import Path

import pytest

from letmiga import db, keys, normalize, orchestrator, rules
from letmiga.checks import duplicate_landlords
from letmiga.generator.cli import main as generate
from letmiga.investigate import choose_survivor, rules_identity

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


# --- strong keys ------------------------------------------------------------------------

@pytest.mark.parametrize("fn,a,b", [
    (keys.email, " Priyabarnes21@Example.org ", "priyabarnes21@example.org"),
    (keys.phone, "+44 117 496 0264", "0117 496 0264"),
    (keys.phone, "(0117) 496 0264", "01174960264"),
    (keys.phone, "0044 7700 900315", "07700 900315"),
    (keys.bank_key, "20-73-42 27470200", "207342 27470200"),
    (keys.company_number, "6319348", "06319348"),
    (keys.company_number, "sc 123456", "SC123456"),
])
def test_same_key_in_different_spelling_is_equal(fn, a, b):
    assert fn(a) == fn(b) is not None


@pytest.mark.parametrize("fn,v", [
    (keys.email, "not an email"), (keys.email, ""), (keys.phone, "12345"), (keys.phone, None),
    (keys.bank_key, "1234"), (keys.company_number, "123456789"), (keys.company_number, "AB-12"),
])
def test_values_too_weak_to_identify_are_not_keys(fn, v):
    assert fn(v) is None


def test_different_keys_stay_different():
    assert keys.phone("07700 900315") != keys.phone("07700 900316")
    assert keys.bank_key("20-73-42 27470200") != keys.bank_key("20-73-42 27470201")


# --- the check --------------------------------------------------------------------------

def L(i, **kw):
    base = {"id": i, "kind": "person", "full_name": None, "company_number": None, "email": None,
            "phone": None, "postcode": None, "bank_key": None}
    return base | kw


def test_shared_email_is_one_case_with_evidence():
    [f] = duplicate_landlords([L("L-1", email="a@x.com"), L("L-2", email="A@X.com "), L("L-3", email="b@x.com")])
    assert f.records == ["landlords:L-1", "landlords:L-2"]
    assert f.strong_keys == ["email"] and f.conflicts == []
    assert [e.ref for e in f.evidence] == ["landlords:L-1", "landlords:L-2"]


def test_same_name_and_address_without_a_key_is_not_a_duplicate_case():
    # SPEC §11 #2: father and son, same address, different keys
    found = duplicate_landlords([
        L("L-1", full_name="Graham Ward", postcode="BS1 1AA", email="g@x.com", bank_key="11-11-11 11111111"),
        L("L-2", full_name="Graham Ward", postcode="BS1 1AA", email="g2@x.com", bank_key="22-22-22 22222222"),
    ])
    assert found == []


def test_shared_email_but_different_bank_is_a_conflict():
    [f] = duplicate_landlords([L("L-1", email="a@x.com", bank_key="11-11-11 11111111"),
                               L("L-2", email="a@x.com", bank_key="22-22-22 22222222")])
    assert f.conflicts == ["different bank_key"]


def test_shared_phone_between_person_and_company_is_a_conflict():
    [f] = duplicate_landlords([L("L-1", phone="0117 496 0264"),
                               L("L-2", kind="company", phone="01174960264", company_number="06319348")])
    assert "one is a person, one is a company" in f.conflicts


def test_records_chained_by_keys_form_one_case():
    [f] = duplicate_landlords([L("L-1", email="a@x.com"), L("L-2", email="a@x.com", phone="07700900315"),
                               L("L-3", phone="+44 7700 900315")])
    assert f.records == ["landlords:L-1", "landlords:L-2", "landlords:L-3"]
    assert f.strong_keys == ["email", "phone"]


# --- SPEC §7 Merge rule -----------------------------------------------------------------

def test_merge_rule_applies_on_a_strong_key():
    d = rules.merge(["landlords:L-1", "landlords:L-2"], ["email", "bank_key"], [])
    assert d.apply and d.rule == "SPEC §7 Merge" and d.reason == "same bank_key, email"


@pytest.mark.parametrize("records,strong,conflicts,why", [
    (["landlords:L-1", "landlords:L-2"], [], [], "no strong key"),
    (["landlords:L-1", "landlords:L-2"], ["postcode"], [], "no strong key"),  # not a strong key
    (["landlords:L-1", "landlords:L-2"], ["email"], ["different bank_key"], "different bank_key"),
    (["landlords:L-1", "landlords:L-2", "landlords:L-3"], ["email"], [], "more than two"),
])
def test_merge_rule_flags_otherwise(records, strong, conflicts, why):
    d = rules.merge(records, strong, conflicts)
    assert not d.apply and why in d.reason


# --- SPEC §6 Identity code checks and the stand-in proposer -----------------------------

def finding():
    [f] = duplicate_landlords([L("L-1", email="a@x.com"), L("L-2", email="a@x.com")])
    return f


def test_stand_in_proposal_passes_the_code_checks():
    body = rules_identity(finding(), {})
    assert body["action"] == "merge" and rules.identity_problems(body, finding()) == []


@pytest.mark.parametrize("change,why", [
    ({"evidence": [{"kind": "row", "ref": "landlords:L-99", "supports": "for"}]}, "evidence not in the case"),
    ({"confidence": "low"}, "confidence low"),
    ({"survivor": "landlords:L-99"}, "survivor is not one of the records"),
    ({"records": ["landlords:L-1", "landlords:L-3"]}, "records differ"),
])
def test_identity_code_checks_catch_a_bad_proposal(change, why):
    body = rules_identity(finding(), {}) | change
    assert any(why in p for p in rules.identity_problems(body, finding()))


def test_survivor_is_the_record_more_links_point_at():
    recs = ["landlords:L-1", "landlords:L-2"]
    assert choose_survivor(recs, {"landlords:L-2": 5, "landlords:L-1": 1}) == "landlords:L-2"
    assert choose_survivor(recs, {}) == "landlords:L-1"


# --- end to end on small folders --------------------------------------------------------

M = lambda src, tgt, tr="none": {"source_field": src, "target": tgt, "transform": tr, "confidence": 0.9}
MAPS = {
    "l.csv": {"file_kind": "landlords", "mappings": [M("Ref", "landlords.id"), M("Name", "landlords.full_name"),
                                                     M("Email", "landlords.email"), M("Bank", "landlords.bank_key")]},
    "p.csv": {"file_kind": "properties", "mappings": [M("Ref", "properties.id"), M("Owner", "properties.landlord_id")]},
    "e.csv": {"file_kind": "ledger", "mappings": [M("Ref", "ledger.id"), M("Date", "ledger.entry_date", "date_dmy"),
                                                  M("Owner", "ledger.landlord_id"),
                                                  M("Amount", "ledger.amount", "pounds_to_pence")]},
    "b.csv": {"file_kind": "balances", "mappings": [M("Date", "balances.statement_date", "date_dmy"),
                                                    M("Balance", "balances.closing_balance", "pounds_to_pence")]},
}


def run_small(tmp_path, landlords: str):
    files = {
        "l.csv": landlords,
        "p.csv": "Ref,Owner\nP1,L1\nP2,L2\nP3,L2\n",
        "e.csv": "Ref,Date,Owner,Amount\nE1,01/05/2026,L1,100.00\nE2,01/05/2026,L2,50.00\n",
        "b.csv": "Date,Balance\n01/05/2026,150.00\n",
    }
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: MAPS.get(name))
    return con, res


def test_merge_end_to_end_repoints_links_and_maps_ids(tmp_path):
    con, res = run_small(tmp_path, "Ref,Name,Email,Bank\nL1,J Smith,js@x.com,11-11-11 11111111\n"
                                   "L2,John A Smith,JS@x.com,111111 11111111\nL3,Ann Lee,al@x.com,\n")
    assert res.status == "done" and res.cases == [("C-0001", "duplicate_landlord", "applied")]
    # L2 has more links (2 properties + 1 entry), so L2 survives and L1 is absorbed
    assert [r[0] for r in con.execute("SELECT id FROM stg_landlords ORDER BY id")] == ["L2", "L3"]
    assert dict(con.execute("SELECT id, landlord_id FROM stg_properties")) == {"P1": "L2", "P2": "L2", "P3": "L2"}
    assert dict(con.execute("SELECT id, landlord_id FROM stg_ledger")) == {"E1": "L2", "E2": "L2"}
    assert dict(con.execute("SELECT source_id, target_id FROM id_map WHERE source_table = 'landlords'")) \
        == {"L1": "L2", "L2": "L2", "L3": "L3"}
    ops = [(op, t, i, json.loads(n)) for op, t, i, n in con.execute(
        "SELECT op, target_table, target_id, new_value FROM journal ORDER BY change_id")]
    assert ops == [("merge", "landlords", "L1", "L2"), ("repoint", "properties", "P1", "L2"),
                   ("repoint", "ledger", "E1", "L2")]
    assert all(r == "SPEC §7 Merge" for (r,) in con.execute("SELECT rule FROM journal"))
    c = res.conservation
    assert c.ok and (c.records_in, c.merged, c.moved) == (9, 1, 8)


def test_conflicting_keys_flag_both_records_and_change_nothing(tmp_path):
    con, res = run_small(tmp_path, "Ref,Name,Email,Bank\nL1,J Smith,js@x.com,11-11-11 11111111\n"
                                   "L2,J Smith,js@x.com,22-22-22 22222222\n")
    assert res.cases == [("C-0001", "duplicate_landlord", "flagged")]
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0
    rows = {i: (s, r) for i, s, r in con.execute("SELECT id, review_status, review_reason FROM stg_landlords")}
    assert rows["L1"][0] == rows["L2"][0] == "flagged"
    assert "different bank_key" in rows["L1"][1] and "C-0001" in rows["L1"][1]
    assert res.conservation.ok and res.conservation.flagged == 2


# --- the generated packages -------------------------------------------------------------

@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def test_package_b_opens_cases_but_writes_nothing(generated):
    """SPEC §3: the money gate sits between phase 4 and 5. B stops: cases stay proposed."""
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_B", NOW, normalize.fixture_mapper(FIXTURE))
    assert res.status == "stopped"
    assert {s for _, _, s in res.cases} == {"proposed"}
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM stg_landlords").fetchone()[0] == 0


def test_same_package_gives_the_same_journal(generated):
    """CLAUDE.md rule 17: deterministic logic."""
    journals = []
    for _ in range(2):
        con = db.connect(":memory:")
        orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE))
        journals.append([tuple(r) for r in con.execute(
            "SELECT change_id, case_id, op, target_table, target_id, field, old_value, new_value, rule "
            "FROM journal ORDER BY change_id")])
    assert journals[0] == journals[1] and journals[0]


def test_merging_does_not_change_any_amount(generated):
    con = db.connect(":memory:")
    orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE))
    for t, f in [("ledger", "amount"), ("deposits", "amount"), ("tenancies", "rent_amount"),
                 ("balances", "closing_balance")]:
        assert con.execute(f"SELECT SUM({f}) FROM norm_{t}").fetchone() == \
               con.execute(f"SELECT SUM({f}) FROM stg_{t}").fetchone(), t


# --- SPEC §11 #2: look alike, nothing shows they are one person ------------------------

from letmiga.checks import similar_landlords, surname  # noqa: E402


@pytest.mark.parametrize("name,out", [
    ("Graham Ward", "ward"), ("graham  WARD", "ward"), ("Graham Ward Jr.", "ward"), ("G. Ward Snr", "ward"),
    ("Ward", None), ("", None), (None, None),
])
def test_surname(name, out):
    assert surname(name) == out


def test_same_surname_and_postcode_without_keys_is_a_keep_separate_case():
    a = L("L-45", full_name="Graham Ward", postcode="LE3 3RQ", email="g@x.org", bank_key="87-29-33 95067863")
    b = L("L-46", full_name="Graham Ward", postcode="le33rq", email="g@x.net", bank_key="01-66-97 42211805")
    [f] = similar_landlords([a, b], [])
    assert f.case_type == "similar_landlords" and f.records == ["landlords:L-45", "landlords:L-46"]
    assert f.strong_keys == [] and f.conflicts == ["different bank_key", "different email"]


@pytest.mark.parametrize("b", [
    L("L-2", full_name="Ann Ward", postcode="BS1 1AB"),             # other postcode
    L("L-2", full_name="Ann Lee", postcode="BS1 1AA"),              # other surname
    L("L-2", full_name="Ward", postcode="BS1 1AA"),                 # no surname to compare
    L("L-2", full_name="Ann Ward", postcode=None),                  # no postcode
    L("L-2", kind="company", full_name="Ward Ltd", postcode="BS1 1AA"),
])
def test_no_similar_case_without_both_signals(b):
    assert similar_landlords([L("L-1", full_name="Tom Ward", postcode="BS1 1AA"), b], []) == []


def test_pairs_already_in_a_duplicate_case_are_not_opened_again():
    a = L("L-1", full_name="P. Barnes", postcode="BS34 6EZ", email="p@x.org")
    b = L("L-2", full_name="Priya H Barnes", postcode="BS34 6EZ", email="P@x.org")
    dupes = duplicate_landlords([a, b])
    assert len(dupes) == 1 and similar_landlords([a, b], dupes) == []


def test_keep_separate_rule():
    assert rules.keep_separate([]).apply
    d = rules.keep_separate(["email"])
    assert not d.apply and "share email" in d.reason


def test_keep_separate_end_to_end_changes_nothing(tmp_path):
    files = {"l.csv": "Ref,Name,Postcode,Email\nL1,Graham Ward,LE3 3RQ,g@x.org\nL2,Graham Ward,LE33RQ,g@x.net\n"}
    maps = {"l.csv": {"file_kind": "landlords", "mappings": [
        M("Ref", "landlords.id"), M("Name", "landlords.full_name"), M("Postcode", "landlords.postcode"),
        M("Email", "landlords.email")]}} | {k: MAPS[k] for k in ("e.csv", "b.csv")}
    files |= {"e.csv": "Ref,Date,Owner,Amount\nE1,01/05/2026,L1,1.00\n", "b.csv": "Date,Balance\n01/05/2026,1.00\n"}
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: maps.get(name))
    assert res.status == "done" and res.cases == [("C-0001", "similar_landlords", "no_action")]
    assert tuple(con.execute("SELECT action, outcome FROM proposals").fetchone()) == ("keep_separate", "accepted")
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0
    assert [tuple(r) for r in con.execute("SELECT id, review_status FROM stg_landlords ORDER BY id")] \
        == [("L1", "clean"), ("L2", "clean")]


# --- SPEC §11 #3: one property, two spellings ------------------------------------------

from letmiga.checks import duplicate_properties  # noqa: E402


@pytest.mark.parametrize("a,b", [
    ("FLAT 15", "Flat 15"), ("Apartment 2003", "2003"), ("Flat 2 A", "flat 2a"), ("Apt. 7", "Unit 7"),
])
def test_same_unit_in_different_spelling(a, b):
    assert keys.unit(a) == keys.unit(b)


@pytest.mark.parametrize("a,b", [("Flat 2", "Flat 2A"), ("Flat 2", "First Floor Flat 2"), ("Flat 12", "Flat 1")])
def test_different_units_stay_different(a, b):
    assert keys.unit(a) != keys.unit(b)


def test_building_and_street_spelling():
    assert keys.building("FELIX COURT, 23A") == keys.building("Felix Ct 23a")
    assert keys.street("Norfolk Pl") == keys.street("NORFOLK PLACE")
    assert keys.address({"postcode": "bs3 4ae", "building_no": "The Robinson Building", "unit": "Apartment 2003"}) \
        == keys.address({"postcode": "BS34AE", "building_no": "the robinson bldg", "unit": "2003"}) \
        == ("BS34AE", "the robinson building", "2003")
    assert keys.address({"postcode": None, "building_no": "1", "unit": None}) is None


def P(i, **kw):
    base = {"id": i, "landlord_id": "L-1", "unit": None, "building_no": "19", "street": "Brigstocke Road",
            "town": "Bristol", "postcode": "BS2 8UF", "uprn": None, "epc_valid_until": None}
    return base | kw


def T(i, prop, status="current"):
    return {"id": i, "property_id": prop, "status": status}


def test_same_property_spelt_twice_is_one_case():
    [f] = duplicate_properties([P("P-1", unit="FLAT 15", street="DOWNEND RD"),
                                P("P-2", unit="Flat 15", street="Downend Road"), P("P-3", unit="Flat 16")],
                               [T("T-1", "P-1")], {})
    assert f.records == ["properties:P-1", "properties:P-2"] and f.strong_keys == ["address"]
    assert f.conflicts == []


def test_flat_2_and_flat_2a_are_not_a_duplicate_case():
    assert duplicate_properties([P("P-1", unit="Flat 2"), P("P-2", unit="Flat 2A")], [], {}) == []


@pytest.mark.parametrize("b,tenancies,why", [
    (P("P-2", unit="Flat 1", landlord_id="L-9"), [], "different landlord"),
    (P("P-2", unit="Flat 1", street="Other Road"), [], "different street"),
    (P("P-2", unit="Flat 1", uprn="222"), [], "different uprn"),
    (P("P-2", unit="Flat 1", epc_valid_until="2030-01-01"), [], "different EPC expiry"),
    (P("P-2", unit="Flat 1"), [T("T-1", "P-1"), T("T-2", "P-2")], "each have a live tenancy"),
])
def test_what_speaks_against_one_property(b, tenancies, why):
    a = P("P-1", unit="Flat 1", uprn="111", epc_valid_until="2029-01-01")
    [f] = duplicate_properties([a, b], tenancies, {})
    assert any(why in c for c in f.conflicts)
    assert not rules.merge(f.records, f.strong_keys, f.conflicts).apply


def test_landlords_merged_as_duplicates_count_as_one_owner():
    a, b = P("P-1", unit="Flat 1", landlord_id="L-6"), P("P-2", unit="Flat 1", landlord_id="L-33")
    [f] = duplicate_properties([a, b], [], {"L-6": "L-6", "L-33": "L-6"})
    assert f.conflicts == []


def test_ended_tenancy_on_both_is_not_a_conflict():
    [f] = duplicate_properties([P("P-1", unit="Flat 1"), P("P-2", unit="Flat 1")],
                               [T("T-1", "P-1"), T("T-2", "P-2", status="ended")], {})
    assert f.conflicts == []


def test_property_merge_repoints_tenancies(tmp_path):
    maps = {
        "p.csv": {"file_kind": "properties", "mappings": [
            M("Ref", "properties.id"), M("Unit", "properties.unit"), M("No", "properties.building_no"),
            M("Postcode", "properties.postcode")]},
        "t.csv": {"file_kind": "tenancies", "mappings": [M("Ref", "tenancies.id"), M("Prop", "tenancies.property_id"),
                                                         M("Status", "tenancies.status")]},
    } | {k: MAPS[k] for k in ("e.csv", "b.csv")}
    files = {"p.csv": "Ref,Unit,No,Postcode\nP1,FLAT 15,19,BS2 8UF\nP2,Flat 15,19,bs28uf\n",
             "t.csv": "Ref,Prop,Status\nT1,P1,Ended\nT2,P2,Current\nT3,P2,Ended\n",
             "e.csv": "Ref,Date,Owner,Amount\nE1,01/05/2026,,1.00\n", "b.csv": "Date,Balance\n01/05/2026,1.00\n"}
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: maps.get(name))
    assert res.cases == [("C-0001", "duplicate_property", "applied")]
    assert [r[0] for r in con.execute("SELECT id FROM stg_properties")] == ["P2"]  # 2 links beat 1
    assert dict(con.execute("SELECT id, property_id FROM stg_tenancies")) == {"T1": "P2", "T2": "P2", "T3": "P2"}
    assert res.conservation.ok and res.conservation.merged == 1


# --- SPEC §11 #4: Flat 2 and Flat 2A ----------------------------------------------------

from letmiga.checks import unit_variants  # noqa: E402
from letmiga.investigate import rules_identity as stand_in  # noqa: E402


def test_flat_2_and_2a_with_tenancies_on_both_are_kept_separate():
    [f] = unit_variants([P("P-1", unit="Flat 2"), P("P-2", unit="Flat 2A")],
                        [T("T-1", "P-1"), T("T-2", "P-2")])
    assert f.case_type == "unit_variant" and f.conflicts == []
    body = stand_in(f, {})
    assert body["action"] == "keep_separate" and rules.identity_problems(body, f) == []
    assert rules.keep_separate(f.strong_keys).apply


def test_an_ended_tenancy_also_shows_the_unit_is_real():
    [f] = unit_variants([P("P-1", unit="Flat 2"), P("P-2", unit="Flat 2A")],
                        [T("T-1", "P-1"), T("T-2", "P-2", status="ended")])
    assert stand_in(f, {})["action"] == "keep_separate"


def test_unit_never_let_is_flagged_not_merged():
    [f] = unit_variants([P("P-1", unit="Flat 2"), P("P-2", unit="FLAT 2A")], [T("T-1", "P-1")])
    assert f.conflicts == ["P-2 has never been let"]
    body = stand_in(f, {})
    assert body["action"] == "flag" and "P-2 has never been let" in body["rationale"]
    assert rules.identity_problems(body, f) == []


MISTAKE = {("properties", "P-2"): [{"fact_id": "FA-0001", "claim_type": "duplicate_note",
                                    "claim_text": "Flat 2A was entered by mistake"}]}


def test_note_and_data_agree_flat_2a_is_merged_into_the_let_flat():
    # SPEC §7 Note and data, §11 #4B: one landlord, 2A never let and empty, a note says it is a mistake
    [f] = unit_variants([P("P-1", unit="Flat 2"), P("P-2", unit="Flat 2A")], [T("T-1", "P-1")], MISTAKE)
    assert f.conflicts == [] and f.details["survivor"] == "properties:P-1"
    body = stand_in(f, {})
    assert body["action"] == "merge" and body["survivor"] == "properties:P-1"
    assert rules.identity_problems(body, f) == []
    d = rules.note_and_data(body["records"], body["survivor"], f.details)
    assert d.apply and d.rule == "SPEC §7 Note and data"


@pytest.mark.parametrize("gap", [{"landlord_id": "L-2"}, {"epc_valid_until": "2030-01-01"}, {"uprn": "100012345678"}])
def test_note_and_data_any_gap_goes_to_a_person(gap):
    # another landlord, or the empty flat holds an EPC or UPRN: the data does not agree, a person decides
    [f] = unit_variants([P("P-1", unit="Flat 2"), P("P-2", unit="Flat 2A", **gap)], [T("T-1", "P-1")], MISTAKE)
    assert "merge_basis" not in f.details
    assert stand_in(f, {})["action"] == "flag"


def test_note_and_data_without_the_note_is_flagged():
    [f] = unit_variants([P("P-1", unit="Flat 2"), P("P-2", unit="Flat 2A")], [T("T-1", "P-1")], {})
    assert "merge_basis" not in f.details and stand_in(f, {})["action"] == "flag"


def test_note_and_data_merges_only_into_the_flat_the_checks_name():
    [f] = unit_variants([P("P-1", unit="Flat 2"), P("P-2", unit="Flat 2A")], [T("T-1", "P-1")], MISTAKE)
    wrong = rules.note_and_data(f.records, "properties:P-2", f.details)
    assert not wrong.apply and "properties:P-1" in wrong.reason
    assert not rules.note_and_data(f.records, "properties:P-1", {}).apply


@pytest.mark.parametrize("a,b", [("Flat 2A", "Flat 2B"), ("Flat 2", "Flat 3"), ("Flat 2", "Flat 12A"),
                                 ("Flat 2", "Flat 2")])
def test_other_unit_pairs_are_not_this_case(a, b):
    assert unit_variants([P("P-1", unit=a), P("P-2", unit=b)], []) == []


def test_different_building_is_not_this_case():
    assert unit_variants([P("P-1", unit="Flat 2"), P("P-2", unit="Flat 2A", building_no="21")], []) == []


def test_unit_variant_end_to_end_flag_reaches_staging(tmp_path):
    maps = {
        "p.csv": {"file_kind": "properties", "mappings": [
            M("Ref", "properties.id"), M("Unit", "properties.unit"), M("No", "properties.building_no"),
            M("Postcode", "properties.postcode")]},
        "t.csv": {"file_kind": "tenancies", "mappings": [M("Ref", "tenancies.id"), M("Prop", "tenancies.property_id"),
                                                         M("Status", "tenancies.status")]},
    } | {k: MAPS[k] for k in ("e.csv", "b.csv")}
    files = {"p.csv": "Ref,Unit,No,Postcode\nP1,Flat 2,19,BS2 8UF\nP2,Flat 2A,19,BS2 8UF\n",
             "t.csv": "Ref,Prop,Status\nT1,P1,Current\n",
             "e.csv": "Ref,Date,Owner,Amount\nE1,01/05/2026,,1.00\n", "b.csv": "Date,Balance\n01/05/2026,1.00\n"}
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: maps.get(name))
    assert res.cases == [("C-0001", "unit_variant", "flagged")]
    rows = {i: (s, r) for i, s, r in con.execute("SELECT id, review_status, review_reason FROM stg_properties")}
    assert rows["P1"][0] == rows["P2"][0] == "flagged"
    assert "P2 has never been let" in rows["P2"][1]
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0


# --- SPEC §11 #5: two people in one name cell ------------------------------------------

from letmiga.checks import is_full_name, joint_tenants, split_names  # noqa: E402


@pytest.mark.parametrize("cell,names", [
    ("Alice Brown & Bob Brown", ["Alice Brown", "Bob Brown"]),
    ("Alice Brown and Bob Brown", ["Alice Brown", "Bob Brown"]),
    ("Alice Brown + Bob Brown & Cy Lee", ["Alice Brown", "Bob Brown", "Cy Lee"]),
    ("Alice Brown", ["Alice Brown"]),
    ("Alexander Anderson", ["Alexander Anderson"]),  # 'and' inside a word is not a joiner
])
def test_split_names(cell, names):
    assert split_names(cell) == names


def test_full_name_check():
    assert is_full_name("Chidi Moss") and is_full_name("Mary-Jane O'Neil")
    assert is_full_name("Mrs Smith")  # two words: enough to stand as a name
    assert not is_full_name("Mr") and not is_full_name("Smith Sons Ltd")


def test_joint_cell_is_a_split_case():
    [f] = joint_tenants([{"id": "TN-1", "full_name": "Samuel Bailey & Chidi Moss"},
                         {"id": "TN-2", "full_name": "Ann Lee"}])
    assert f.case_type == "joint_tenant_cell" and f.records == ["tenants:TN-1"]
    assert f.details["names"] == ["Samuel Bailey", "Chidi Moss"] and f.conflicts == []
    body = stand_in(f, {})
    assert body["action"] == "split" and rules.identity_problems(body, f) == []


def test_mr_and_mrs_cannot_be_split():
    [f] = joint_tenants([{"id": "TN-1", "full_name": "Mr & Mrs Smith"}])
    assert f.conflicts == ["not a full name: 'Mr'"]
    assert rules.identity_problems(stand_in(f, {}), f) == ["confidence low"]


def test_split_rule():
    assert rules.split("Samuel Bailey & Chidi Moss", ["Samuel Bailey", "Chidi Moss"]).apply
    d = rules.split("Samuel Bailey & Chidi Moss", ["Samuel Bailey", "Chidi Moss", "Ghost Person"])
    assert not d.apply and "Ghost Person" in d.reason  # a split never invents a person
    assert not rules.split("Samuel Bailey", ["Samuel Bailey"]).apply


def run_tenants(tmp_path, cell):
    maps = {
        "t.csv": {"file_kind": "tenants", "mappings": [
            M("Ref", "tenants.id"), M("Name", "tenants.full_name"), M("Email", "tenants.email"),
            M("Tenancy", "tenancy_tenants.tenancy_id"), M("Ref", "tenancy_tenants.tenant_id"),
            M("Lead", "tenancy_tenants.is_lead")]},
    } | {k: MAPS[k] for k in ("e.csv", "b.csv")}
    files = {"t.csv": f"Ref,Name,Email,Tenancy,Lead\nTN-1,{cell},s@x.com,T-1,Y\nTN-2,Ann Lee,a@x.com,T-2,Y\n",
             "e.csv": "Ref,Date,Owner,Amount\nE1,01/05/2026,,1.00\n", "b.csv": "Date,Balance\n01/05/2026,1.00\n"}
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    con = db.connect(":memory:")
    return con, orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: maps.get(name))


def test_split_end_to_end_two_people_one_tenancy(tmp_path):
    con, res = run_tenants(tmp_path, "Samuel Bailey & Chidi Moss")
    assert res.status == "done" and res.cases == [("C-0001", "joint_tenant_cell", "applied")]
    people = [tuple(r) for r in con.execute("SELECT id, full_name, email FROM stg_tenants ORDER BY id")]
    assert people == [("TN-1", "Samuel Bailey", "s@x.com"), ("TN-1-2", "Chidi Moss", None), ("TN-2", "Ann Lee", "a@x.com")]
    links = [tuple(r) for r in con.execute(
        "SELECT tenancy_id, tenant_id, is_lead FROM stg_tenancy_tenants WHERE tenancy_id = 'T-1' ORDER BY tenant_id")]
    assert links == [("T-1", "TN-1", 1), ("T-1", "TN-1-2", 0)]
    # lineage: the new person points back to the same source row
    src = {i: (f, r) for i, f, r in con.execute("SELECT id, source_file, source_row FROM stg_tenants")}
    assert src["TN-1-2"] == src["TN-1"]
    ops = [r[0] for r in con.execute("SELECT op FROM journal ORDER BY change_id")]
    assert ops == ["set_field", "create", "create"]
    c = res.conservation
    assert c.ok and (c.records_in, c.moved) == (4, 4)  # 2 tenant rows + ledger + bank, each counted once


def test_unsplittable_cell_is_flagged_and_kept_whole(tmp_path):
    con, res = run_tenants(tmp_path, "Mr & Mrs Smith")
    assert res.cases == [("C-0001", "joint_tenant_cell", "flagged")]
    row = con.execute("SELECT full_name, review_status, review_reason FROM stg_tenants WHERE id = 'TN-1'").fetchone()
    assert row["full_name"] == "Mr & Mrs Smith" and row["review_status"] == "flagged"
    assert "not a full name" in row["review_reason"]


def test_package_a_has_150_tenants_after_split_and_146_after_rollback(generated):
    from letmiga import staging
    con = db.connect(":memory:")
    orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE))
    assert con.execute("SELECT COUNT(*) FROM stg_tenants").fetchone()[0] == 150
    assert con.execute("SELECT COUNT(*) FROM stg_tenants WHERE full_name LIKE '%&%'").fetchone()[0] == 0
    with con:
        con.execute("DELETE FROM journal")
        staging.build(con, "run-0001", [])
    assert con.execute("SELECT COUNT(*) FROM stg_tenants").fetchone()[0] == 146


# --- SPEC §11 #8: tenancy past its end date, still marked current -----------------------

from letmiga.checks import expired_tenancies  # noqa: E402


def TT(i, end, status="current"):
    return {"id": i, "property_id": "P-1", "status": status, "end_date": end}


def EN(i, tenancy, d, amount):
    return {"id": i, "tenancy_id": tenancy, "entry_date": d, "amount": amount}


AS_OF = "2026-11-20"


def test_ended_with_no_money_after_is_set_to_ended():
    [f] = expired_tenancies([TT("T-1", "2026-08-31")], [EN("E1", "T-1", "2026-08-01", 100000)], AS_OF)
    assert f.case_type == "expired_tenancy" and f.details["paid_after_end"] == []
    body = stand_in(f, {})
    assert body["action"] == "set_field" and body["changes"] == [{"field": "status", "from": "current", "to": "ended"}]
    assert rules.identity_problems(body, f) == []
    d = rules.set_field(body["changes"], [e.kind for e in f.evidence])
    assert d.apply and d.rule == "SPEC §7 Status and structure"


def test_tenant_still_paying_is_left_as_it_is():
    ledger = [EN("E1", "T-1", "2026-08-01", 100000), EN("E2", "T-1", "2026-09-01", 100000),
              EN("E3", "T-1", "2026-10-01", 100000)]
    [f] = expired_tenancies([TT("T-1", "2026-08-14")], ledger, AS_OF)
    assert f.details["paid_after_end"] == ["E2", "E3"]
    assert [e.kind for e in f.evidence] == ["row", "payment", "payment"]
    body = stand_in(f, {})
    assert body["changes"] == [] and "stayed on" in body["rationale"]
    d = rules.set_field(body["changes"], [e.kind for e in f.evidence])
    assert d.apply and "no change" in d.reason


def test_money_going_out_after_the_end_does_not_mean_the_tenant_stayed():
    [f] = expired_tenancies([TT("T-1", "2026-08-31")], [EN("E1", "T-1", "2026-09-05", -150000)], AS_OF)
    assert f.details["paid_after_end"] == []  # a deposit returned is not rent coming in


@pytest.mark.parametrize("t,as_of", [
    (TT("T-1", "2026-12-31"), AS_OF),               # not ended yet
    (TT("T-1", "2026-11-20"), AS_OF),               # ends on the export date
    (TT("T-1", "2026-08-31", status="ended"), AS_OF),
    (TT("T-1", None), AS_OF),                       # no end date: periodic
    (TT("T-1", "2026-08-31"), None),                # no export date to judge by
])
def test_not_an_expired_tenancy_case(t, as_of):
    assert expired_tenancies([t], [], as_of) == []


# --- SPEC §7 Money and Text only (set_field) --------------------------------------------

def test_money_rule_always_flags_a_change_to_an_amount():
    d = rules.set_field([{"field": "rent_amount", "from": 150000, "to": 145000}], ["row", "payment"])
    assert not d.apply and d.rule == "SPEC §7 Money"


def test_text_only_rule_flags_a_change_backed_only_by_a_note():
    d = rules.set_field([{"field": "status", "from": "current", "to": "ended"}], ["fact"])
    assert not d.apply and d.rule == "SPEC §7 Text only"


def test_set_field_code_checks():
    [f] = expired_tenancies([TT("T-1", "2026-08-31")], [], AS_OF)
    body = stand_in(f, {}) | {"changes": [{"field": "status", "to": "ended"}]}
    assert any("needs field, from and to" in p for p in rules.identity_problems(body, f))


def run_tenancy(tmp_path, ledger_rows):
    maps = {
        "t.csv": {"file_kind": "tenancies", "mappings": [
            M("Ref", "tenancies.id"), M("Status", "tenancies.status"), M("End", "tenancies.end_date", "date_dmy")]},
        "e.csv": {"file_kind": "ledger", "mappings": [M("Ref", "ledger.id"), M("Date", "ledger.entry_date", "date_dmy"),
                                                      M("Tenancy", "ledger.tenancy_id"),
                                                      M("Amount", "ledger.amount", "pounds_to_pence")]},
        "b.csv": MAPS["b.csv"],
    }
    total = sum(float(r.split(",")[3]) for r in ledger_rows)
    files = {"t.csv": "Ref,Status,End\nT-1,Current,31/08/2026\n",
             "e.csv": "Ref,Date,Tenancy,Amount\n" + "\n".join(ledger_rows) + "\n",
             "b.csv": f"Date,Balance\n20/11/2026,{total:.2f}\n"}
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    con = db.connect(":memory:")
    return con, orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: maps.get(name))


def test_expired_end_to_end_status_set_ended(tmp_path):
    con, res = run_tenancy(tmp_path, ["E1,01/08/2026,T-1,1000.00"])
    assert res.cases == [("C-0001", "expired_tenancy", "applied")]
    assert con.execute("SELECT status FROM stg_tenancies").fetchone()[0] == "ended"
    assert con.execute("SELECT status FROM norm_tenancies").fetchone()[0] == "current"  # norm is not touched
    j = con.execute("SELECT op, field, old_value, new_value, rule FROM journal").fetchone()
    assert tuple(j) == ("set_field", "status", '"current"', '"ended"', "SPEC §7 Status and structure")


def test_still_paying_end_to_end_changes_nothing(tmp_path):
    con, res = run_tenancy(tmp_path, ["E1,01/08/2026,T-1,1000.00", "E2,01/09/2026,T-1,1000.00"])
    assert res.cases == [("C-0001", "expired_tenancy", "no_action")]
    assert con.execute("SELECT status FROM stg_tenancies").fetchone()[0] == "current"
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0


# --- SPEC §11 #7: deposit amounts disagree ----------------------------------------------

from letmiga.checks import deposit_mismatches, is_deposit_entry  # noqa: E402


def TD(i, amount):
    return {"id": i, "deposit_amount": amount}


def DP(i, tenancy, amount):
    return {"id": i, "tenancy_id": tenancy, "amount": amount}


def LG(i, tenancy, amount, kind="Deposit Received"):
    return {"id": i, "tenancy_id": tenancy, "amount": amount, "entry_type": kind, "entry_date": "2026-05-01"}


@pytest.mark.parametrize("kind,yes", [("Deposit B/F", True), ("deposit_received", True), ("DEP received", True),
                                      ("Rent Receipt", False), ("Depot fee", False), (None, False)])
def test_deposit_entry_by_its_type(kind, yes):
    assert is_deposit_entry({"entry_type": kind}) is yes


def test_two_sources_against_one_give_a_recommendation_and_a_money_flag():
    [f] = deposit_mismatches([TD("T-1", 150000)], [DP("D-1", "T-1", 145000)], [LG("E1", "T-1", 145000)])
    assert f.records == ["tenancies:T-1", "deposits:D-1"]
    assert f.details == {"sources": {"tenancy": 150000, "deposit file": 145000, "ledger": 145000}, "agreed": 145000,
                         "notes": []}
    body = stand_in(f, {})
    assert body["changes"] == [{"field": "deposit_amount", "from": 150000, "to": 145000}]
    assert "145000p per deposit file and ledger" in body["rationale"]
    assert rules.identity_problems(body, f) == []
    d = rules.set_field(body["changes"], [e.kind for e in f.evidence])
    assert not d.apply and d.rule == "SPEC §7 Money"


def test_no_two_sources_agree_is_a_plain_flag():
    [f] = deposit_mismatches([TD("T-1", 150000)], [DP("D-1", "T-1", 145000)], [LG("E1", "T-1", 140000)])
    assert f.details["agreed"] is None
    body = stand_in(f, {})
    assert body["action"] == "flag" and "no two sources agree" in body["rationale"]


@pytest.mark.parametrize("tenancies,deposits,ledger", [
    ([TD("T-1", 145000)], [DP("D-1", "T-1", 145000)], [LG("E1", "T-1", 145000)]),   # all agree
    ([TD("T-1", 145000)], [], []),                                                   # one source only
    ([TD("T-1", None)], [DP("D-1", "T-1", 145000)], []),                             # one source only
    ([TD("T-1", 145000)], [DP("D-1", "T-1", 145000)], [LG("E1", "T-1", -145000, "Deposit To Scheme")]),
    ([TD("T-1", 145000)], [DP("D-1", "T-1", 145000)], [LG("E1", "T-1", 99999, "Rent Receipt")]),
])
def test_no_deposit_case(tenancies, deposits, ledger):
    assert deposit_mismatches(tenancies, deposits, ledger) == []


def test_deposit_split_over_two_ledger_entries_is_added_up():
    ledger = [LG("E1", "T-1", 100000, "Deposit B/F"), LG("E2", "T-1", 45000)]
    assert deposit_mismatches([TD("T-1", 145000)], [DP("D-1", "T-1", 145000)], ledger) == []


def test_deposit_mismatch_end_to_end_flags_both_records_changes_nothing(tmp_path):
    maps = {
        "t.csv": {"file_kind": "tenancies", "mappings": [
            M("Ref", "tenancies.id"), M("Deposit", "tenancies.deposit_amount", "pounds_to_pence")]},
        "d.csv": {"file_kind": "deposits", "mappings": [
            M("Ref", "deposits.id"), M("Tenancy", "deposits.tenancy_id"), M("Amount", "deposits.amount", "pounds_to_pence"),
            M("Reg", "deposits.registration_no")]},
        "e.csv": {"file_kind": "ledger", "mappings": [
            M("Ref", "ledger.id"), M("Date", "ledger.entry_date", "date_dmy"), M("Tenancy", "ledger.tenancy_id"),
            M("Type", "ledger.entry_type"), M("Amount", "ledger.amount", "pounds_to_pence")]},
        "b.csv": MAPS["b.csv"],
    }
    files = {"t.csv": "Ref,Deposit\nT-1,1500.00\n", "d.csv": "Ref,Tenancy,Amount,Reg\nD-1,T-1,1450.00,TDS-123456\n",
             "e.csv": "Ref,Date,Tenancy,Type,Amount\nE1,01/05/2026,T-1,Deposit Received,1450.00\n",
             "b.csv": "Date,Balance\n01/05/2026,1450.00\n"}
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: maps.get(name))
    assert res.status == "done" and res.cases == [("C-0001", "deposit_mismatch", "flagged")]
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0
    t = con.execute("SELECT deposit_amount, review_status, review_reason FROM stg_tenancies").fetchone()
    assert (t["deposit_amount"], t["review_status"]) == (150000, "flagged")   # amount not changed
    assert "SPEC §7 Money" in t["review_reason"] and "recommendation: deposit held is 145000p" in t["review_reason"]
    assert con.execute("SELECT review_status FROM stg_deposits").fetchone()[0] == "flagged"


import pytest as _pt


@_pt.mark.parametrize("kind,deposit", [
    ("Deposit B/F", True), ("deposit_received", True), ("DEP_BF", True), ("DEP received", True),
    ("depositTransferToScheme", True), ("depositRefund", True), ("DepositReturned", True),
    ("Rent Receipt", False), ("landlordPayment", False), ("managementFee", False), ("Dependants", False)])
def test_deposit_entries_are_known_in_any_spelling(kind, deposit):
    """Eval 2026-11-29 (Reapit as JSON): 'depositTransferToScheme' was counted as landlord money."""
    from letmiga.checks import is_deposit_entry
    assert is_deposit_entry({"entry_type": kind}) is deposit


def test_unprotected_deposit_counts_only_while_it_is_held():
    """SPEC §7 Deposit protection (decided 2026-11-29): an ended tenancy with no deposit money
    left in the ledger is not flagged; a current one, or an ended one still holding it, is."""
    from letmiga.checks import unprotected_deposits
    deps = [{"id": d, "tenancy_id": t, "amount": 100000, "scheme": "", "registration_no": ""}
            for d, t in (("D1", "T1"), ("D2", "T2"), ("D3", "T3"), ("D4", "T9"))]
    tens = [{"id": "T1", "status": "current"}, {"id": "T2", "status": "ended"}, {"id": "T3", "status": "ended"}]
    led = [{"tenancy_id": "T3", "amount": 100000, "entry_type": "Deposit B/F"},
           {"tenancy_id": "T2", "amount": 100000, "entry_type": "Deposit Received"},
           {"tenancy_id": "T2", "amount": -100000, "entry_type": "Deposit Returned"}]
    flagged = sorted(f.records[0] for f in unprotected_deposits(deps, tens, led))
    assert flagged == ["deposits:D1", "deposits:D3", "deposits:D4"]  # D2: ended and returned
    assert len(unprotected_deposits(deps)) == 4  # without tenancies nothing is ruled out


def test_a_deposit_entry_known_by_its_description_when_the_type_is_bare():
    """Eval 2026-11-29 (Street as Excel): types are only Receipt / Charge / Payment / Journal;
    'Deposit held b/f' was counted as landlord money and 45 client ledgers differed from the report."""
    from letmiga.checks import is_deposit_entry
    assert is_deposit_entry({"entry_type": "Journal", "description": "Deposit held b/f"})
    assert is_deposit_entry({"entry_type": "Payment", "description": "Deposit transferred to DPS"})
    assert not is_deposit_entry({"entry_type": "Receipt", "description": "Rent Aug 2026 - NASH"})
    assert not is_deposit_entry({"entry_type": "Receipt", "description": None})


def test_without_a_registration_column_protection_is_read_from_the_scheme():
    """Eval 2026-11-29 (agentOS layout): no registration number column at all; every one of 100
    deposits was flagged unprotected. The scheme says it instead."""
    from letmiga.checks import unprotected_deposits
    deps = [{"id": f"D{n}", "tenancy_id": "T1", "amount": 1, "scheme": s, "registration_no": None}
            for n, s in enumerate(["TDS", "DPSCustodial", "Unprotected", "", "N/A", "None"])]
    tens = [{"id": "T1", "status": "current"}]
    flagged = sorted(f.records[0] for f in unprotected_deposits(deps, tens, [], by_scheme=True))
    assert flagged == ["deposits:D2", "deposits:D3", "deposits:D4", "deposits:D5"]
    assert len(unprotected_deposits(deps, tens, [])) == 6   # with the column, an empty number is unprotected


def test_a_money_case_is_never_closed_by_no_change():
    """Eval 2026-11-29: the agent answered "no change needed" on a deposit mismatch, citing a note."""
    from letmiga import rules
    d = rules.set_field([], ["row", "payment", "fact"], "deposit_mismatch")
    assert not d.apply and d.rule == "SPEC §7 Money"
    assert rules.set_field([], ["row"], "expired_tenancy").apply   # other cases: left as is is fine


def test_a_property_with_no_building_cell_is_known_by_its_street_line():
    """Decided 2026-11-29 (format 3 rerun): free address lines, the flat moved to unit, left the
    building cell empty; the line after the flat names the building."""
    from letmiga import keys
    a = {"postcode": "BS15 1RT", "unit": "FLAT 15", "building_no": None, "street": "FELIX COURT, 23A DOWNEND RD"}
    b = {"postcode": "bs151rt", "unit": "Flat 15", "building_no": "", "street": "Felix Court, 23A Downend Road"}
    assert keys.address(a) is not None and keys.address(a) == keys.address(b)
    assert keys.building_of({"building_no": "19", "street": "Brigstocke Road"}) == "19"      # the cell first
    [f] = duplicate_properties([P("P-1", **a), P("P-2", **b)], [], {})
    assert f.case_type == "duplicate_property"
