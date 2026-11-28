"""To review: a person decides with fixed choices; the orchestrator writes it. SPEC §13 To review."""

from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, ui
from letmiga.generator.cli import main as generate
from letmiga.generator.ours import build_ours
from letmiga.generator.portfolio import build
from letmiga.handover import local_target
from letmiga.review import Refused, question
from letmiga.sandbox import Store

NOW = "2026-11-29T10:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


@pytest.fixture
def waiting(generated):
    store = Store()
    store.load_ours(build_ours(build())[0])
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=local_target(store), auto_import=False)
    return con, res.run_id


def case_of(con, run_id, case_type, n=0):
    return [c for (c,) in con.execute("SELECT case_id FROM cases WHERE run_id = ? AND case_type = ? AND status = 'flagged' "
                                      "ORDER BY case_id", (run_id, case_type))][n]


def status(con, run_id, case_id):
    return con.execute("SELECT status FROM cases WHERE run_id = ? AND case_id = ?", (run_id, case_id)).fetchone()[0]


def staged(con, run_id, ref):
    t, rid = ref.split(":")
    r = con.execute(f"SELECT review_status FROM stg_{t} WHERE run_id = ? AND id = ?", (run_id, rid)).fetchone()
    return r[0] if r else "absent"


def test_one_flat_merges_by_the_persons_choice_and_undo_puts_it_back(waiting):
    con, run = waiting
    cid = case_of(con, run, "unit_variant")
    q = question(con, run, cid)
    keep = next(c for c in q["choices"] if c["choice"].startswith("merge:"))["choice"]
    survivor = keep.split(":", 1)[1]
    other = next(c["choice"].split(":", 1)[1] for c in q["choices"] if c["choice"].startswith("merge:") and c["choice"] != keep)
    orchestrator.review_decide(con, run, cid, keep, "Pavel", NOW)
    assert status(con, run, cid) == "applied" and staged(con, run, other) == "absent"
    assert con.execute("SELECT COUNT(*) FROM journal WHERE run_id = ? AND case_id = ? AND decided_by = 'person:Pavel'",
                       (run, cid)).fetchone()[0] > 0
    assert staged(con, run, survivor) == "clean"
    orchestrator.review_undo(con, run, cid)
    assert status(con, run, cid) == "flagged" and staged(con, run, other) == "flagged"


def test_a_deposit_amount_is_one_the_evidence_holds(waiting):
    con, run = waiting
    cid = case_of(con, run, "deposit_mismatch")
    amounts = [c["choice"] for c in question(con, run, cid)["choices"] if c["choice"].startswith("amount:")]
    assert len(amounts) == 2
    with pytest.raises(Refused):
        orchestrator.review_decide(con, run, cid, "amount:1", "Pavel", NOW)          # not an amount offered
    orchestrator.review_decide(con, run, cid, amounts[1], "Pavel", NOW)
    value = int(amounts[1].split(":")[1])
    recs = [f"{t}:{i}" for t, i in con.execute("SELECT table_name, record_id FROM case_records WHERE run_id = ? "
                                                "AND case_id = ?", (run, cid))]
    ten = next(r for r in recs if r.startswith("tenancies:")).split(":")[1]
    dep = next(r for r in recs if r.startswith("deposits:")).split(":")[1]
    assert con.execute("SELECT deposit_amount FROM stg_tenancies WHERE run_id = ? AND id = ?", (run, ten)).fetchone()[0] == value
    assert con.execute("SELECT amount FROM stg_deposits WHERE run_id = ? AND id = ?", (run, dep)).fetchone()[0] == value


def test_a_maybe_ours_is_linked_by_a_person_or_kept_new(waiting):
    con, run = waiting
    cid = case_of(con, run, "maybe_in_ours")
    link = next(c["choice"] for c in question(con, run, cid)["choices"] if c["choice"].startswith("link:"))
    orchestrator.review_decide(con, run, cid, link, "Pavel", NOW)
    (rid,) = con.execute("SELECT record_id FROM case_records WHERE run_id = ? AND case_id = ?", (run, cid)).fetchone()
    assert tuple(con.execute("SELECT our_id, matched_by FROM our_links WHERE run_id = ? AND source_id = ?",
                             (run, rid)).fetchone()) == (link.split(":")[1], "person")
    orchestrator.review_undo(con, run, cid)
    orchestrator.review_decide(con, run, cid, "new", "Pavel", NOW)
    assert status(con, run, cid) == "no_action" and con.execute(
        "SELECT COUNT(*) FROM our_links WHERE run_id = ? AND source_id = ?", (run, rid)).fetchone()[0] == 0


def test_new_bank_details_need_the_tick(waiting):
    con, run = waiting
    bank = next(c for (c,) in con.execute("SELECT case_id FROM evidence WHERE run_id = ? AND summary LIKE 'bank:%'", (run,)))
    with pytest.raises(Refused, match="tick"):
        orchestrator.review_decide(con, run, bank, "take_export", "Pavel", NOW)
    orchestrator.review_decide(con, run, bank, "take_export", "Pavel", NOW, confirmed=True)
    assert status(con, run, bank) == "no_action"


def test_accept_clears_the_record_and_hold_keeps_it_waiting(waiting):
    con, run = waiting
    risk = case_of(con, run, "negative_client_balance")
    (rec,) = [f"{t}:{i}" for t, i in con.execute("SELECT table_name, record_id FROM case_records WHERE run_id = ? "
                                                  "AND case_id = ?", (run, risk))]
    orchestrator.review_decide(con, run, risk, "hold", "Pavel", NOW)
    assert status(con, run, risk) == "flagged" and staged(con, run, rec) == "flagged"
    orchestrator.review_undo(con, run, risk)
    orchestrator.review_decide(con, run, risk, "accept", "Pavel", NOW)
    assert status(con, run, risk) == "no_action" and staged(con, run, rec) == "clean"


def test_a_decision_needs_a_name_and_only_one_per_item(waiting):
    con, run = waiting
    risk = case_of(con, run, "unprotected_deposit")
    with pytest.raises(Refused, match="name"):
        orchestrator.review_decide(con, run, risk, "accept", "  ", NOW)
    orchestrator.review_decide(con, run, risk, "accept", "Pavel", NOW)
    with pytest.raises(Refused, match="already decided"):
        orchestrator.review_decide(con, run, risk, "hold", "Pavel", NOW)


def test_the_list_shows_decided_items_with_who_and_counts_only_what_waits(waiting, tmp_path):
    con, run = waiting
    before = sum(1 for i in ui.review_items(con, run) if not i["decision"])
    risk = case_of(con, run, "client_balance_mismatch")
    orchestrator.review_decide(con, run, risk, "accept", "Pavel", NOW)
    items = {i["key"]: i for i in ui.review_items(con, run)}
    assert items[risk]["decision"]["person"] == "Pavel"
    assert sum(1 for i in items.values() if not i["decision"]) == before - 1
