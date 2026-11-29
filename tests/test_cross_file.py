"""SPEC §6 Mapper code checks across files: references point at records another file holds, and
a table with a file of its own is filled only from that file. No LLM calls."""

import json

from letmiga import db, intake, normalize
from letmiga.normalize import cross_file_problems

LANDLORDS = [{"ref": "L-1", "name": "Ann"}, {"ref": "L-2", "name": "Bob"}]
UNITS = [{"id": "P-1", "block": "B-9", "owner": "L-1"}, {"id": "P-2", "block": "B-9", "owner": "L-2"}]


def m(src, target):
    return {"source_field": src, "target": target, "transform": "none", "confidence": 0.9}


def answers(*files):
    return [(name, name, list(rows[0]), resp) for name, rows, resp in files]


def rows_of(files):
    data = {name: rows for name, rows, _ in files}
    return lambda fid: data[fid]


LL_FILE = ("landlords.csv", LANDLORDS, {"file_kind": "landlords",
                                        "mappings": [m("ref", "landlords.id"), m("name", "landlords.full_name")]})


def test_a_reference_to_real_records_passes():
    units = ("units.csv", UNITS, {"file_kind": "properties",
                                  "mappings": [m("id", "properties.id"), m("owner", "properties.landlord_id")]})
    files = [LL_FILE, units]
    assert cross_file_problems(answers(*files), rows_of(files)) == {}


def test_a_column_that_points_elsewhere_is_caught():
    units = ("units.csv", UNITS, {"file_kind": "properties",
                                  "mappings": [m("id", "properties.id"), m("block", "properties.landlord_id")]})
    files = [LL_FILE, units]
    got = cross_file_problems(answers(*files), rows_of(files))
    assert [(x["source_field"], x["target"]) for x in got["units.csv"]] == [("block", "properties.landlord_id")]
    assert "0 of 2" in got["units.csv"][0]["reason"] and "'B-9'" in got["units.csv"][0]["reason"]


def test_a_file_may_not_create_records_of_a_table_with_its_own_file():
    units = ("units.csv", UNITS, {"file_kind": "properties", "mappings": [
        m("id", "properties.id"), m("owner", "landlords.id")]})
    files = [LL_FILE, units]
    got = cross_file_problems(answers(*files), rows_of(files))["units.csv"]
    assert got[0]["target"] == "landlords.id"
    assert "landlords records come from landlords.csv" in got[0]["reason"]
    assert "properties.landlord_id" in got[0]["reason"]  # where it belongs


def test_a_table_without_its_own_file_may_come_from_another():
    """A deposit kept inside its tenancy (no deposits file): the tenancies file fills deposits."""
    ten = ("tenancies.csv", [{"id": "T-1", "dep": "1200.00"}], {"file_kind": "tenancies", "mappings": [
        m("id", "tenancies.id"), m("id", "deposits.tenancy_id"), m("dep", "deposits.amount")]})
    assert cross_file_problems(answers(ten), rows_of([ten])) == {}


def test_bank_statement_taken_for_client_report_gets_the_hint():
    bank = ("export_3.csv", [{"Account": "Client Current Account", "Balance": "10.00"}],
            {"file_kind": "balances", "mappings": [m("Account", "client_balances.client_id"),
                                                   m("Balance", "client_balances.balance")]})
    files = [LL_FILE, bank]
    reason = cross_file_problems(answers(*files), rows_of(files))["export_3.csv"][0]["reason"]
    assert "bank statement" in reason and "balances.*" in reason


def test_link_table_from_a_people_file_is_fine():
    tenants = ("tenants.csv", [{"id": "TN-1", "name": "Ann", "ten": "T-1"}], {"file_kind": "tenants", "mappings": [
        m("id", "tenants.id"), m("name", "tenants.full_name"), m("id", "tenancy_tenants.tenant_id"),
        m("ten", "tenancy_tenants.tenancy_id")]})
    ten = ("tenancies.csv", [{"id": "T-1"}], {"file_kind": "tenancies", "mappings": [m("id", "tenancies.id")]})
    files = [tenants, ten]
    assert cross_file_problems(answers(*files), rows_of(files)) == {}


# --- the Mapper is asked once more, then code rejects what still does not fit ---------------

class FakeMapper:
    """First answer wrong for units.csv; with feedback, it either fixes it or repeats it."""

    def __init__(self, fixes: bool):
        self.fixes, self.feedback, self.calls = fixes, None, []

    def set_feedback(self, feedback):
        self.feedback = feedback

    def __call__(self, name, headers, sample):
        self.calls.append((name, bool(self.feedback)))
        if name == "landlords.csv":
            return LL_FILE[2]
        col = "owner" if self.feedback and self.fixes else "block"
        return {"file_kind": "properties", "mappings": [m("id", "properties.id"), m(col, "properties.landlord_id")]}


def load(tmp_path):
    for name, rows in (("landlords.csv", LANDLORDS), ("units.csv", UNITS)):
        with open(tmp_path / name, "w", encoding="utf-8") as f:
            f.write(",".join(rows[0]) + "\n" + "\n".join(",".join(r.values()) for r in rows) + "\n")
    con = db.connect(":memory:")
    con.execute("INSERT INTO runs (run_id, source_folder, started_at, status) VALUES ('r', 'x', 't', 'running')")
    intake.load_folder(con, "r", tmp_path)
    return con


def test_mapper_gets_the_reasons_and_fixes_its_answer(tmp_path):
    con, mapper = load(tmp_path), FakeMapper(fixes=True)
    answers_ = normalize.ask_mapper(con, "r", mapper)
    assert ("units.csv", True) in mapper.calls and ("landlords.csv", True) not in mapper.calls
    assert mapper.feedback is None  # cleared after the second round
    normalize.write(con, "r", answers_)
    assert dict(con.execute("SELECT id, landlord_id FROM norm_properties WHERE run_id = 'r'").fetchall()) == \
        {"P-1": "L-1", "P-2": "L-2"}


def test_what_still_does_not_fit_is_rejected_not_written(tmp_path):
    con, mapper = load(tmp_path), FakeMapper(fixes=False)
    normalize.write(con, "r", normalize.ask_mapper(con, "r", mapper))
    assert [r[0] for r in con.execute("SELECT landlord_id FROM norm_properties WHERE run_id = 'r'")] == [None, None]
    status = con.execute("SELECT status FROM field_map WHERE run_id = 'r' AND source_field = 'block'").fetchone()[0]
    assert status == "rejected"
    problem = con.execute("SELECT error FROM parse_problems WHERE run_id = 'r' AND source_field = 'block'").fetchone()
    assert "points at something else" in problem[0]


def test_a_mapper_without_feedback_support_is_still_checked(tmp_path):
    """The fixture mapper (offline tests) cannot be asked again: code still rejects the bad column."""
    con = load(tmp_path)
    bad = {"file_kind": "properties", "mappings": [m("id", "properties.id"), m("block", "properties.landlord_id")]}
    saved = {"landlords.csv": LL_FILE[2], "units.csv": bad}
    normalize.write(con, "r", normalize.ask_mapper(con, "r", lambda name, h, s: saved[name]))
    assert [r[0] for r in con.execute("SELECT landlord_id FROM norm_properties WHERE run_id = 'r'")] == [None, None]


def test_store_keeps_one_reading_of_a_column_read_twice(tmp_path):
    con = load(tmp_path)
    resp = {"mappings": [
        {"source_field": "Amount", "target": "ledger.amount", "transform": "pounds_to_pence", "confidence": 0.9},
        {"source_field": "Amount", "target": "ledger.amount", "transform": "negative_pounds_to_pence",
         "confidence": 0.5}]}
    (fid,) = con.execute("SELECT file_id FROM raw_files WHERE run_id = 'r' LIMIT 1").fetchone()
    accepted, problems = normalize.store_field_map(con, "r", fid, ["Amount"], resp)
    assert [(a.source_field, a.transform) for a in accepted] == [("Amount", "pounds_to_pence")]
    assert "another transform" in problems[0].error


# --- cases seen in the eval of 2026-11-29 -----------------------------------------------

def test_people_file_taken_for_links_gets_advice_not_rejection():
    """A tenants file (names, emails) named a links file: nothing holds the tenants it points at."""
    tn = ("tn.csv", [{"Tenant Ref": "TN-1", "Tenancy Ref": "T-1", "Tenant Name": "Ann"}],
          {"file_kind": "tenancy_tenants", "mappings": [m("Tenant Ref", "tenancy_tenants.tenant_id"),
                                                        m("Tenancy Ref", "tenancy_tenants.tenancy_id")]})
    ten = ("ten.csv", [{"Tenancy Ref": "T-1", "Rent": "900"}], {"file_kind": "tenancies", "mappings": [
        m("Tenancy Ref", "tenancies.id")]})
    got = cross_file_problems(answers(tn, ten), rows_of([tn, ten]))["tn.csv"]
    assert got[0]["advice"] and "no file holds tenants" in got[0]["reason"] and "'tenants'" in got[0]["reason"]


def test_bank_statement_without_client_column_is_told_so():
    """A bank file put in client_balances with no client column: another file's client column does
    not count, as no id joins the two."""
    report = ("rep.csv", [{"Landlord": "L1", "Balance": "1.00"}], {"file_kind": "client_balances", "mappings": [
        m("Landlord", "client_balances.client_id"), m("Balance", "client_balances.balance")]})
    bank = ("bank.csv", [{"Account": "Client Current Account", "Closing Balance": "10.00"}],
            {"file_kind": "client_balances", "mappings": [m("Closing Balance", "client_balances.balance")]})
    files = [LL_FILE, report, bank]
    got = cross_file_problems(answers(*files), rows_of(files))["bank.csv"]
    assert got[0]["advice"] and "needs client_id" in got[0]["reason"] and "bank statement" in got[0]["reason"]


def test_money_out_column_left_out_beside_the_amount_is_pointed_out():
    led = ("led.csv", [{"id": "E1", "date": "2026-05-01", "credit": "100.00", "debit": "0.00"},
                       {"id": "E2", "date": "2026-05-02", "credit": "0.00", "debit": "40.00"}],
           {"file_kind": "ledger", "mappings": [m("id", "ledger.id"), {**m("date", "ledger.entry_date"), "transform": "date_iso"},
                                                {**m("credit", "ledger.amount"), "transform": "pounds_to_pence"}]})
    got = cross_file_problems(answers(led), rows_of([led]))["led.csv"]
    assert got[0]["source_field"] == "debit" and "negative_pounds_to_pence" in got[0]["reason"]
    led[2]["mappings"].append({**m("debit", "ledger.amount"), "transform": "negative_pounds_to_pence"})
    assert cross_file_problems(answers(led), rows_of([led])) == {}


def test_a_column_joined_into_one_field_and_used_for_another_is_caught():
    pr = ("p.csv", [{"id": "P1", "Flat": "Flat 2", "No": "14", "Street": "High St"}],
          {"file_kind": "properties", "mappings": [m("id", "properties.id"),
                                                   {"source_fields": ["Flat", "No"], "join": " ",
                                                    "target": "properties.unit", "transform": "none"},
                                                   m("No", "properties.building_no")]})
    got = cross_file_problems(answers(pr), rows_of([pr]))["p.csv"]
    assert not got[0].get("advice") and "'No' is joined into properties.unit" in got[0]["reason"]


def test_ids_that_are_another_tables_ids_are_caught():
    """A landlord address file (landlord ref + address lines) taken for a properties file."""
    addr = ("addr.csv", [{"id": "L-1", "line1": "1 High St"}, {"id": "L-2", "line1": "2 Low St"}],
            {"file_kind": "properties", "mappings": [m("id", "properties.id"), m("line1", "properties.street")]})
    props = ("props.csv", [{"id": "P-1", "owner": "L-1"}], {"file_kind": "properties", "mappings": [
        m("id", "properties.id"), m("owner", "properties.landlord_id")]})
    files = [LL_FILE, addr, props]
    got = cross_file_problems(answers(*files), rows_of(files))
    assert "props.csv" not in got
    reason = got["addr.csv"][0]["reason"]
    assert "ids of landlords" in reason and "file_kind 'landlords'" in reason and "properties.landlord_id" in reason


def test_fields_added_by_id_to_another_files_records_pass():
    dep = ("dep.csv", [{"d": "D-1", "t": "T-1", "rent": "900", "held": "1000"}], {"file_kind": "deposits", "mappings": [
        m("d", "deposits.id"), m("t", "deposits.tenancy_id"), m("held", "deposits.amount"),
        m("t", "tenancies.id"), m("rent", "tenancies.rent_amount")]})
    ten = ("ten.csv", [{"id": "T-1", "s": "x"}], {"file_kind": "tenancies", "mappings": [
        m("id", "tenancies.id"), m("s", "tenancies.status")]})
    assert cross_file_problems(answers(dep, ten), rows_of([dep, ten])) == {}
    dep[2]["mappings"] = [x for x in dep[2]["mappings"] if x["target"] != "tenancies.id"]
    reason = cross_file_problems(answers(dep, ten), rows_of([dep, ten]))["dep.csv"][0]["reason"]
    assert "tenancies.id as well" in reason


def test_a_column_of_two_kinds_of_ref_mapped_to_one_field_is_told_to_use_both():
    led = ("led.csv", [{"id": "E1", "to": "T-1"}, {"id": "E2", "to": "L-1"}, {"id": "E3", "to": "L-2"}],
           {"file_kind": "ledger", "mappings": [m("id", "ledger.id"), m("to", "ledger.tenancy_id")]})
    ten = ("ten.csv", [{"id": "T-1", "s": "x"}], {"file_kind": "tenancies", "mappings": [
        m("id", "tenancies.id"), m("s", "tenancies.status")]})
    files = [LL_FILE, ten, led]
    got = [x for x in cross_file_problems(answers(*files), rows_of(files))["led.csv"] if not x.get("advice")]
    assert "both ledger.tenancy_id and ledger.landlord_id" in got[0]["reason"]
    led[2]["mappings"].append(m("to", "ledger.landlord_id"))
    assert not [x for x in cross_file_problems(answers(*files), rows_of(files)).get("led.csv", []) if not x.get("advice")]


def test_a_report_keyed_by_landlord_id_does_not_turn_the_landlords_file_into_a_report():
    """Eval 2026-11-29 (Alto-like): the balance report put the landlord number in client_balances.id;
    the landlords file was then told its ids were client balance ids, and the Mapper's correct
    first answer was spoiled. Only a table others point at is matched, and the report is told to
    use its reference field."""
    rep = ("rep.csv", [{"contactId": "L-1", "balance": "10"}, {"contactId": "L-2", "balance": "20"}],
           {"file_kind": "client_balances", "mappings": [m("contactId", "client_balances.id"),
                                                         m("balance", "client_balances.balance")]})
    files = [LL_FILE, rep]
    got = cross_file_problems(answers(*files), rows_of(files))
    assert "landlords.csv" not in got
    hard = [x for x in got["rep.csv"] if not x.get("advice")]
    assert "map this column to client_balances.client_id" in hard[0]["reason"]


def test_money_in_and_out_columns_are_not_told_to_take_the_date():
    """A check of 2026-11-29 on format 2: with money in / money out in two columns, each is empty
    where the other is written; the advice proposed joining the date column into the amount."""
    led = ("led.csv", [{"id": "E1", "posted": "2026-05-01", "in": "10.00", "out": ""},
                       {"id": "E2", "posted": "2026-05-02", "in": "", "out": "4.00"}],
           {"file_kind": "ledger", "mappings": [
               m("id", "ledger.id"), {**m("posted", "ledger.entry_date"), "transform": "date_iso"},
               {**m("in", "ledger.amount"), "transform": "pounds_to_pence"},
               {**m("out", "ledger.amount"), "transform": "negative_pounds_to_pence"}]})
    assert cross_file_problems(answers(led), rows_of([led])) == {}
