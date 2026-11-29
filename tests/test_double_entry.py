"""An accounts export in double entry, with refs that write ids another way (decided 2026-11-29).
Format 1's records and money as format1_double_entry writes them: the run must come out as format 1
does. Offline: saved Mapper answers, no model calls."""

import json
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator
from letmiga.generator.cli import main as generate

NOW = "2026-11-29T12:00:00+00:00"
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "format1_field_map.json").read_text())


def m(src, target, transform="none"):
    return {"source_field": src, "target": target, "transform": transform, "confidence": 0.9}


LEDGER = {"file_kind": "ledger", "split_by": None, "unmapped_fields": ["Transaction ID", "Nominal Account"],
          "double_entry": {"transaction": "Transaction ID", "account": "Nominal Account",
                           "bank": ["1200 Client Bank Current Account"]},
          "mappings": [m("Entry Ref", "ledger.id"), m("Date", "ledger.entry_date", "date_dmy"),
                       m("Tenancy Ref", "ledger.tenancy_id"), m("Landlord Ref", "ledger.landlord_id"),
                       m("Type", "ledger.entry_type"), m("Credit", "ledger.amount", "pounds_to_pence"),
                       m("Debit", "ledger.amount", "negative_pounds_to_pence"), m("Description", "ledger.description")]}


@pytest.fixture(scope="module")
def out(tmp_path_factory) -> Path:
    o = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(o)]) == 0
    assert generate(["--format", "format1_double_entry", "--out", str(o)]) == 0
    return o


def run(folder, answers):
    con = db.connect(":memory:")
    return con, orchestrator.run_folder(con, folder, NOW, lambda name, h, s: answers.get(name))


def test_a_double_entry_ledger_comes_out_as_its_cashbook(out):
    con1, plain = run(out / "format1" / "handover_A", FIXTURE)
    con2, de = run(out / "format1_double_entry" / "handover_A", FIXTURE | {"ledger.csv": LEDGER})
    assert de.status == plain.status == "done"
    assert de.gate.passed
    # the same ledger lines, money and cases as format 1 (the bank side left out, the refs found)
    q = "SELECT id, entry_date, tenancy_id, landlord_id, amount FROM norm_ledger ORDER BY id"
    assert [tuple(r) for r in con2.execute(q)] == [tuple(r) for r in con1.execute(q)]
    assert sorted((t, s) for _, t, s in de.cases) == sorted((t, s) for _, t, s in plain.cases)
    assert de.conservation.ok


def test_package_b_still_stops_on_the_unallocated_receipt(out):
    _, res = run(out / "format1_double_entry" / "handover_B", FIXTURE | {"ledger.csv": LEDGER})
    assert res.status == "stopped" and "money gate" in res.stop_reason and "25000p" in res.stop_reason


def test_without_double_entry_the_money_gate_stops_the_run(out):
    """Read as written, every transaction adds up to zero: the gate sees the bank's money unmatched."""
    _, res = run(out / "format1_double_entry" / "handover_A", FIXTURE | {"ledger.csv": {**LEDGER, "double_entry": None}})
    assert res.status == "stopped" and "money gate" in res.stop_reason
