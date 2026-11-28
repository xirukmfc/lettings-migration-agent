"""Client money, added 2026-11-28: SPEC §7 Client balance, Three-way, Deposit protection; §9 opening
balances; §11 #13 to #16. Plain code, no LLM."""

import json
from pathlib import Path

import pytest

from letmiga import db, money_gate, normalize, orchestrator, rules
from letmiga.agents.mapper import validate as mapper_validate
from letmiga.checks import client_ledgers, client_money, unprotected_deposits
from letmiga.generator.cli import main as generate
from letmiga.handover import local_target, opening_balances
from letmiga.sandbox import Store

NOW = "2026-11-28T12:00:00+00:00"
FIX1 = Path(__file__).parent / "fixtures" / "format1_field_map.json"
AS_OF = "2026-11-20"


def E(i, amount, ll="", ten="", kind="Rent Receipt", d="2026-11-01"):
    return {"id": i, "amount": amount, "landlord_id": ll or None, "tenancy_id": ten or None,
            "entry_type": kind, "entry_date": d}


LEDGER = [E("E1", 100000, "L-1", "T-1"), E("E2", -10000, "L-1", kind="Management Fee"),
          E("E3", -90000, "L-1", kind="Landlord Payment"), E("E4", 50000, "L-2", "T-2"),
          E("E5", 150000, "L-2", "T-2", kind="Deposit B/F"), E("E6", 25000), E("E7", 9999, "L-2", d="2026-12-01")]


def test_client_ledgers_are_rebuilt_from_the_cashbook():
    landlords, deposits, unallocated = client_ledgers(LEDGER, AS_OF)
    assert landlords == {"L-1": 0, "L-2": 50000} and deposits == {"T-2": 150000} and unallocated == 25000


def test_overdrawn_landlord_is_a_top_risk():
    over = LEDGER + [E("E8", -30000, "L-1", kind="Landlord Payment")]
    [f] = client_money(over, [], AS_OF)
    assert f.case_type == "negative_client_balance" and f.records == ["landlords:L-1"]
    assert f.details["held_pence"] == -30000 and f.conflicts[0].startswith("TOP RISK")


def test_a_report_line_that_differs_shows_both_figures_and_recommends_the_ledger():
    [f] = client_money(LEDGER, [{"client_id": "L-2", "balance": 62000}, {"client_id": "L-1", "balance": 0}], AS_OF)
    assert f.case_type == "client_balance_mismatch" and f.records == ["landlords:L-2"]
    assert f.details == {"report_pence": 62000, "ledger_pence": 50000}
    assert "open the account at the ledger figure 50000p" in f.conflicts[0]


def test_a_matching_report_raises_nothing():
    assert client_money(LEDGER, [{"client_id": "L-2", "balance": 50000}], AS_OF) == []


def test_deposit_without_registration_is_unprotected():
    found = unprotected_deposits([{"id": "D-1", "amount": 1, "scheme": "TDS", "registration_no": "TDS-1"},
                                  {"id": "D-2", "amount": 1, "scheme": "TDS", "registration_no": " "},
                                  {"id": "D-3", "amount": 1, "scheme": None, "registration_no": None}])
    assert [f.records for f in found] == [["deposits:D-2"], ["deposits:D-3"]]


def test_three_way_agrees_only_when_all_legs_and_every_client_agree():
    t = money_gate.three_way(LEDGER, [], 225000, AS_OF)
    assert (t["bank_pence"], t["cashbook_pence"], t["client_ledgers_pence"]) == (225000, 225000, 225000)
    assert t["agree"] and t["unallocated_pence"] == 25000
    t = money_gate.three_way(LEDGER, [{"client_id": "L-2", "balance": 1}], 225000, AS_OF)
    assert not t["agree"] and t["report_differs"] == ["L-2"]
    assert not money_gate.three_way(LEDGER, [], 224999, AS_OF)["agree"]


# --- #16 messy accounting: money in and out in two columns, a TOTAL row --------------------

def M(src, tgt, tr="none"):
    return {"source_field": src, "target": tgt, "transform": tr, "confidence": 1}


LEDGER_MAP = {"file_kind": "ledger", "mappings": [
    M("Ref", "ledger.id"), M("Date", "ledger.entry_date", "date_iso"), M("In", "ledger.amount", "pounds_to_pence"),
    M("Out", "ledger.amount", "negative_pounds_to_pence")]}
BANK_MAP = {"file_kind": "balances", "mappings": [
    M("Date", "balances.statement_date", "date_iso"), M("Balance", "balances.closing_balance", "pounds_to_pence")]}


def test_money_in_and_out_columns_make_one_signed_amount_and_the_total_line_is_skipped(tmp_path):
    (tmp_path / "l.csv").write_text("Ref,Date,In,Out\nE1,2026-05-01,100.00,\nE2,2026-05-02,,30.00\n"
                                    "E3,2026-05-03,5.00,\nTOTAL,,105.00,30.00\n")
    (tmp_path / "b.csv").write_text("Date,Balance\n2026-05-03,75.00\n")
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda n, h, s: {"l.csv": LEDGER_MAP, "b.csv": BANK_MAP}[n])
    assert dict(con.execute("SELECT id, amount FROM norm_ledger").fetchall()) == {"E1": 10000, "E2": -3000, "E3": 500}
    assert res.status == "done" and res.gate.verdict == "match"
    assert res.conservation.ok and res.conservation.rejected == 1          # the total line: reported, not migrated
    assert any("total line" in p.error for p in res.parse.problems)


def test_the_mapper_may_fill_one_amount_from_two_signed_columns_but_not_from_two_plain_ones():
    ok = {"file_kind": "ledger", "split_by": None, "unmapped_fields": [], "mappings": LEDGER_MAP["mappings"]}
    assert mapper_validate(ok) == []
    plain = dict(ok, mappings=[M("In", "ledger.amount", "pounds_to_pence"), M("Out", "ledger.amount", "pounds_to_pence")])
    assert any("filled by 2 columns" in p for p in mapper_validate(plain))


def test_a_real_row_that_mentions_total_is_kept():
    assert not normalize.summary_row({"Ref": "E9", "Desc": "Total refund to tenant"}, ["Ref"])
    assert normalize.summary_row({"Ref": "", "Desc": "Grand total"}, ["Ref"])
    assert normalize.summary_row({"Ref": "TOTAL", "X": ""}, ["Ref"])


# --- package A: three-way figures and opening balances -----------------------------------

@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def test_package_a_opening_balances_add_up_to_the_bank(generated):
    store = Store()
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIX1),
                                  target=local_target(store))
    ob = opening_balances(con, res.run_id)
    bank = con.execute("SELECT closing_balance FROM norm_balances").fetchone()[0]
    assert sum(o["balance_pence"] for o in ob) == bank
    sent = [json.loads(d) for (d,) in store.con.execute("SELECT data FROM records WHERE table_name = 'opening_balances'")]
    assert len(sent) == len(ob)
    merged = {i for (i,) in con.execute("SELECT target_id FROM journal WHERE op = 'merge' AND target_table = 'landlords'")}
    assert not {o.get("client_id") for o in ob} & merged       # absorbed landlords' money sits with their survivor


def test_money_cases_are_never_changed_by_rule():
    d = rules.set_field([{"field": "balance", "from": 62000, "to": 50000}], ["row", "payment"])
    assert not d.apply and d.rule == "SPEC §7 Money"
