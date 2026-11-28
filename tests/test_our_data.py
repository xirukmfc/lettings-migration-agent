"""Matching the export against our existing data in phase 3. SPEC §9 Our existing data."""

import sqlite3
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, our_data
from letmiga.generator.cli import main as generate
from letmiga.generator.ours import build_ours
from letmiga.generator.portfolio import build
from letmiga.handover import local_target
from letmiga.sandbox import Store

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"
AS_OF = "2026-11-20"


def ours_ll(**kw) -> dict:
    r = {"id": "OL-1", "kind": "person", "full_name": "Ann Lee", "email": "ann@x.example.com", "phone": "07700 900001",
         "postcode": "BS1 1AA", "bank": "11-22-33 12345678", "company_number": "", "version": 1,
         "updated_at": "2025-01-01"}
    return r | kw


def theirs_ll(**kw) -> dict:
    r = {"id": "L-1", "kind": "person", "full_name": "ANN LEE", "email": "Ann@X.example.com", "phone": "+44 7700 900001",
         "postcode": "bs11aa", "bank_key": "1122331234567 8".replace(" ", ""), "company_number": None}
    return r | kw


# --- compare: where the truth is likely to be -------------------------------------------

def test_only_the_format_differs_is_no_conflict():
    assert our_data.compare("landlords", theirs_ll(), ours_ll(), AS_OF) == ([], [])


def test_our_empty_field_is_filled_and_their_empty_field_is_ignored():
    fill, conflicts = our_data.compare("landlords", theirs_ll(email=None), ours_ll(phone=""), AS_OF)
    assert fill == ["phone"] and conflicts == []


def test_other_bank_details_are_top_risk():
    _, conflicts = our_data.compare("landlords", theirs_ll(bank_key="99887766554433"), ours_ll(), AS_OF)
    (c,) = conflicts
    assert c["field"] == "bank" and c["kind"] == "top_risk" and "never applied" in c["advice"]


def test_a_company_name_goes_to_the_register():
    _, (c,) = our_data.compare("landlords", theirs_ll(kind="company", full_name="Wexcombe Rentals Ltd"),
                               ours_ll(kind="company", full_name="Wexcombe Property Group Ltd"), AS_OF)
    assert c["kind"] == "register" and "Companies House" in c["advice"]


def test_ltd_and_limited_are_one_name():
    assert our_data.name_key("Wexcombe Rentals Limited") == our_data.name_key("WEXCOMBE RENTALS LTD.")


@pytest.mark.parametrize("ours_date,likely", [("2025-01-01", "export"), ("2026-11-25", "ours")])
def test_the_newer_value_is_advised(ours_date, likely):
    _, (c,) = our_data.compare("landlords", theirs_ll(full_name="Anne Lee"), ours_ll(updated_at=ours_date), AS_OF)
    assert c["kind"] == "newer" and c["advice"].split(" (")[0].endswith(likely)


# --- findings -----------------------------------------------------------------------------

def test_one_strong_key_links_and_a_difference_opens_a_second_case():
    fs = our_data.findings([theirs_ll(full_name="Anne Lee")], [], [], {"landlords": [ours_ll()]}, AS_OF)
    assert [f.case_type for f in fs] == ["in_ours", "differs_from_ours"]
    assert fs[0].details["our_id"] == "OL-1" and {"email", "phone", "bank_key"} <= set(fs[0].strong_keys)


def test_a_key_shared_by_two_of_ours_is_our_duplicate_and_not_linked():
    snap = {"landlords": [ours_ll(id="OL-1", phone="", bank=""), ours_ll(id="OL-2", full_name="Bob Ray", phone="",
                                                                         bank="")]}
    (f,) = our_data.findings([theirs_ll(phone=None, bank_key=None)], [], [], snap, AS_OF)
    assert f.case_type == "ours_duplicate" and f.details["our_ids"] == ["OL-1", "OL-2"]


def test_same_name_and_postcode_without_a_key_is_only_a_maybe():
    snap = {"landlords": [ours_ll(email="other@x.example.com", phone="07700 900999", bank="99-99-99 99999999")]}
    (f,) = our_data.findings([theirs_ll()], [], [], snap, AS_OF)
    assert f.case_type == "maybe_in_ours" and "no strong key" in f.conflicts[0]


def test_a_property_links_on_its_address_and_a_new_owner_is_a_difference():
    snap = {"landlords": [ours_ll()],
            "properties": [{"id": "OP-1", "landlord_id": "OL-9", "unit": "Flat 2", "building_no": "19",
                            "street": "Brigstocke Road", "town": "Bristol", "postcode": "BS2 8UF", "version": 1,
                            "updated_at": "2025-01-01"}]}
    prop = {"id": "P-1", "landlord_id": "L-1", "unit": "FLAT 2", "building_no": "19", "street": "BRIGSTOCKE ROAD",
            "town": "Bristol", "postcode": "BS28UF"}
    fs = [f for f in our_data.findings([theirs_ll()], [], [prop], snap, AS_OF) if f.records == ["properties:P-1"]]
    assert [f.case_type for f in fs] == ["in_ours", "differs_from_ours"] and "owner differs" in fs[1].conflicts[0]


def test_bank_details_are_masked_in_the_evidence():
    fs = our_data.findings([theirs_ll(bank_key="99887766554433")], [], [], {"landlords": [ours_ll()]}, AS_OF)
    text = " ".join(e.summary for f in fs for e in f.evidence)
    assert "12345678" not in text and "99887766554433" not in text and "…5678" in text


# --- a whole run against our data -------------------------------------------------------

@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


@pytest.fixture(scope="module")
def ours():
    return build_ours(build())


def run_a(generated, store, **kw):
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=local_target(store), auto_import=False, **kw)
    return con, res


def cases_of(con, run_id, ref):
    table, rid = ref.split(":")
    return {t: s for t, s in con.execute(
        "SELECT c.case_type, c.status FROM cases c JOIN case_records r ON r.run_id = c.run_id AND r.case_id = c.case_id "
        "WHERE c.run_id = ? AND r.table_name = ? AND r.record_id = ?", (run_id, table, rid))}


def test_every_planted_overlap_gets_its_outcome(generated, ours):
    data, answer = ours
    store = Store()
    store.load_ours(data)
    con, res = run_a(generated, store)
    assert res.status == "done"
    links = {(t, s): o for t, s, o in con.execute(
        "SELECT source_table, source_id, our_id FROM our_links WHERE run_id = ?", (res.run_id,))}
    for e in answer["expected"]:
        got = cases_of(con, res.run_id, e["incoming"])
        table, rid = e["incoming"].split(":")
        if e["expected"] == "link":
            assert got.get("in_ours") == "applied", e
            assert links[(table, rid)] == e["our_ids"][0], e
            if e.get("conflicts"):
                assert got.get("differs_from_ours") == "flagged", e
            else:
                assert "differs_from_ours" not in got, e
        elif e["expected"] == "flag_ours_duplicate":
            assert got.get("ours_duplicate") == "flagged" and (table, rid) not in links, e
        elif e["expected"] == "identity_case":
            assert got.get("maybe_in_ours") == "flagged" and (table, rid) not in links, e
    # nothing else of ours was touched: every link is a planted one
    planted = {tuple(e["incoming"].split(":")) for e in answer["expected"] if e["expected"] == "link"}
    assert set(links) == planted


def test_our_data_is_only_read(generated, ours):
    data, _ = ours
    store = Store()
    store.load_ours(data)
    before = store.handle("GET", "/ours?table=landlords", None)[1]
    con, res = run_a(generated, store)
    assert store.handle("GET", "/ours?table=landlords", None)[1] == before
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("UPDATE our_snapshot SET version = 2")


def test_without_our_data_nothing_changes(generated):
    con, res = run_a(generated, Store())
    kinds = {t for (t,) in con.execute("SELECT case_type FROM cases WHERE run_id = ?", (res.run_id,))}
    assert not kinds & {"in_ours", "differs_from_ours", "ours_duplicate", "maybe_in_ours"}


def test_revert_drops_the_links(generated, ours):
    from letmiga.revert import revert_run
    data, _ = ours
    store = Store()
    store.load_ours(data)
    con, res = run_a(generated, store)
    assert con.execute("SELECT COUNT(*) FROM our_links WHERE run_id = ?", (res.run_id,)).fetchone()[0] > 0
    revert_run(con, res.run_id, NOW)
    assert con.execute("SELECT COUNT(*) FROM our_links WHERE run_id = ?", (res.run_id,)).fetchone()[0] == 0


def test_an_older_database_gets_the_link_action(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE proposals (run_id TEXT NOT NULL, proposal_id TEXT NOT NULL, case_id TEXT NOT NULL,
        agent TEXT NOT NULL, model TEXT,
        action TEXT NOT NULL CHECK (action IN ('merge', 'keep_separate', 'set_field', 'split', 'flag')),
        payload TEXT, rationale TEXT, rule_applied TEXT, outcome TEXT, PRIMARY KEY (run_id, proposal_id))""")
    old.execute("INSERT INTO proposals (run_id, proposal_id, case_id, agent, action) VALUES ('r', 'P-1', 'C-1', 'x', 'flag')")
    old.commit()
    old.close()
    con = db.connect(path)
    con.execute("INSERT INTO proposals (run_id, proposal_id, case_id, agent, action) VALUES ('r', 'P-2', 'C-2', 'x', 'link')")
    assert [r[0] for r in con.execute("SELECT proposal_id FROM proposals ORDER BY 1")] == ["P-1", "P-2"]


def test_target_without_our_data_stops_the_run_clearly(generated):
    from letmiga.handover import Target
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=Target("t", lambda m, p, b: (404, {"error": "no GET /ours"})))
    assert res.status == "stopped" and res.stop_reason.startswith("could not read our data")


# --- scale: our data is looked up, never read whole --------------------------------------

def test_lookups_go_in_batches_and_ask_only_for_the_export_keys():
    calls = []

    class T:
        def send(self, method, path, body):
            calls.append((method, path, sum(len(v) for v in body["keys"].values())))
            return 200, {"records": []}

    wanted = {"landlords": {"email": [f"p{i}@x.example" for i in range(1200)]}}
    assert our_data.read_snapshot(T(), wanted) == {"landlords": [], "tenants": [], "properties": []}
    assert [c[2] for c in calls] == [500, 500, 200] and {c[:2] for c in calls} == {("POST", "/ours/lookup")}


def test_a_hundred_thousand_of_ours_cost_only_the_matches(generated, ours):
    import time
    data, answer = ours
    big = dict(data)
    big["landlords"] = data["landlords"] + [
        {"id": f"OL-9{i:06d}", "kind": "person", "full_name": f"Client Number {i}", "company_number": "",
         "email": f"client{i}@scale.example.com", "phone": "", "postcode": "", "bank": f"00-00-00 {i:08d}",
         "updated_at": "2024-01-01"} for i in range(100_000)]
    store = Store()
    store.load_ours(big)
    t0 = time.perf_counter()
    con, res = run_a(generated, store)
    took = time.perf_counter() - t0
    kept = con.execute("SELECT COUNT(*) FROM our_snapshot WHERE run_id = ?", (res.run_id,)).fetchone()[0]
    assert res.status == "done" and kept < 40, kept        # the matches, not 100,000 records
    assert took < 10, f"{took:.1f}s"
    links = {(t, s) for t, s in con.execute("SELECT source_table, source_id FROM our_links WHERE run_id = ?",
                                            (res.run_id,))}
    assert links == {tuple(e["incoming"].split(":")) for e in answer["expected"] if e["expected"] == "link"}
