"""To review: a person decides with fixed choices; the orchestrator writes it. SPEC §13 To review."""

import re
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


def test_each_item_says_in_a_few_words_what_does_not_match(waiting):
    """The To review list shows the problem short, built from the records, not the agent's wording."""
    con, run = waiting
    from letmiga.review import items
    by = {it["key"]: it for it in items(con, run)}
    dep = by[case_of(con, run, "deposit_mismatch")]["problem"]
    assert dep.startswith("Tenancy says £") and "deposit file says £" in dep
    flat = by[case_of(con, run, "unit_variant")]["problem"]
    assert flat.endswith("may be one flat") and " and " in flat
    assert by[case_of(con, run, "unprotected_deposit")]["problem"] == "No deposit scheme registration"
    assert by[case_of(con, run, "negative_client_balance")]["problem"].startswith("Landlord balance is -£")
    differs = [by[c]["problem"] for (c,) in con.execute("SELECT case_id FROM cases WHERE run_id = ? AND "
                                                         "case_type = 'differs_from_ours' AND status = 'flagged'", (run,))]
    assert differs and all(" from ours OL-" in p for p in differs)
    assert all(it["problem"] and "SPEC §" not in it["problem"] and not re.search(r"\d+p\b", it["problem"])
               for it in by.values())                                    # no rule names, no pence


def test_the_list_shows_decided_items_with_who_and_counts_only_what_waits(waiting, tmp_path):
    con, run = waiting
    before = sum(1 for i in ui.review_items(con, run) if not i["decision"])
    risk = case_of(con, run, "client_balance_mismatch")
    orchestrator.review_decide(con, run, risk, "accept", "Pavel", NOW)
    items = {i["key"]: i for i in ui.review_items(con, run)}
    assert items[risk]["decision"]["person"] == "Pavel"
    assert sum(1 for i in items.values() if not i["decision"]) == before - 1


# --- step 3: import what people decided ------------------------------------------------------

@pytest.fixture
def imported(generated):
    store = Store()
    store.load_ours(build_ours(build())[0])
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=local_target(store), auto_import=False)
    assert orchestrator.import_run(con, res.run_id, local_target(store), NOW)["status"] == "sent"
    return store, con, res.run_id


def test_decisions_are_imported_once_and_only_what_they_touched(imported):
    store, con, run = imported
    tasks = lambda: {r for (r,) in store.con.execute("SELECT record_id FROM review_tasks WHERE run_id = ?", (run,))}
    before_tasks = tasks()
    risk = case_of(con, run, "negative_client_balance")
    dep = case_of(con, run, "deposit_mismatch")
    maybe = case_of(con, run, "maybe_in_ours")
    bank = next(c for (c,) in con.execute("SELECT case_id FROM evidence WHERE run_id = ? AND summary LIKE 'bank:%'", (run,)))
    held = case_of(con, run, "unprotected_deposit")
    amount = next(c["choice"] for c in question(con, run, dep)["choices"] if c["choice"].startswith("amount:"))
    link = next(c["choice"] for c in question(con, run, maybe)["choices"] if c["choice"].startswith("link:"))
    for key, choice, kw in ((risk, "accept", {}), (dep, amount, {}), (maybe, link, {}),
                            (bank, "take_export", {"confirmed": True}), (held, "hold", {})):
        orchestrator.review_decide(con, run, key, choice, "Pavel", NOW, **kw)
    our_bank = lambda oid: store.handle("GET", f"/ours?table=landlords&field=id&value={oid}", None)[1]["records"][0]
    (bank_rec,) = con.execute("SELECT record_id FROM case_records WHERE run_id = ? AND case_id = ?", (run, bank)).fetchone()
    oid = con.execute("SELECT our_id FROM our_links WHERE run_id = ? AND source_id = ?", (run, bank_rec)).fetchone()[0]
    old_bank = our_bank(oid)["bank"]

    out = orchestrator.import_reviewed(con, run, local_target(store), "2026-11-29T11:00:00+00:00")
    assert out["decisions"] == 4 and out["held"] == 1                      # the held one is not sent
    assert our_bank(oid)["bank"] != old_bank                               # a person chose the export's bank details
    assert store.con.execute("SELECT COUNT(*) FROM import_log WHERE run_id = ? AND op = 'update' AND field = 'bank'",
                             (run,)).fetchone()[0] == 1                    # with its before-image
    (maybe_rec,) = con.execute("SELECT record_id FROM case_records WHERE run_id = ? AND case_id = ?", (run, maybe)).fetchone()
    (held_rec,) = con.execute("SELECT record_id FROM case_records WHERE run_id = ? AND case_id = ?", (run, held)).fetchone()
    assert maybe_rec not in tasks() and bank_rec not in tasks() and held_rec in tasks() and tasks() < before_tasks
    with pytest.raises(Refused, match="imported"):
        orchestrator.review_undo(con, run, risk)
    with pytest.raises(orchestrator.ImportRefused, match="no decision"):
        orchestrator.import_reviewed(con, run, local_target(store), NOW)


def test_before_the_first_import_decisions_ride_with_it(generated):
    store = Store()
    store.load_ours(build_ours(build())[0])
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=local_target(store), auto_import=False)
    risk = case_of(con, res.run_id, "negative_client_balance")
    orchestrator.review_decide(con, res.run_id, risk, "accept", "Pavel", NOW)
    orchestrator.import_run(con, res.run_id, local_target(store), NOW)
    assert con.execute("SELECT imported_at FROM review_decisions WHERE run_id = ? AND item = ?",
                       (res.run_id, risk)).fetchone()[0] == NOW
    assert orchestrator.reviewed_pending(con, res.run_id) == []


def test_our_data_refuses_an_overwrite_no_person_asked_for():
    s = Store()
    s.load_ours({"landlords": [{"id": "OL-1", "bank": "11-22-33 12345678", "updated_at": "2025-01-01"}]})
    body = {"run_id": "r", "table": "landlords", "at": NOW,
            "ops": [{"op": "update", "our_id": "OL-1", "version": 1, "fields": {"bank": "99-99-99 99999999"}}]}
    assert s.handle("POST", "/ours/import", body)[0] == 400


def test_taking_the_import_back_makes_decisions_open_again(imported):
    store, con, run = imported
    risk = case_of(con, run, "negative_client_balance")
    orchestrator.review_decide(con, run, risk, "accept", "Pavel", NOW)
    orchestrator.import_reviewed(con, run, local_target(store), NOW)
    orchestrator.unimport_run(con, run, local_target(store))
    assert con.execute("SELECT COUNT(*) FROM import_ids WHERE run_id = ?", (run,)).fetchone()[0] == 0
    orchestrator.review_undo(con, run, risk)                       # no longer imported: it can be undone
    assert status(con, run, risk) == "flagged"


# --- a table file not read blocks the import (SPEC §8, added 2026-11-29) ---------------------

def test_a_table_file_not_read_blocks_the_import_until_a_person_decides(generated):
    """Seen in the run screen: a provider timeout left the tenancies file unmapped, and the run was
    done with an Import button for a portfolio with no tenancies."""
    import json
    saved = json.loads(FIXTURE.read_text())
    saved.pop("tenancies.csv")                       # the Mapper gave nothing for this file
    store = Store()
    store.load_ours(build_ours(build())[0])
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW,
                                  lambda name, h, s: saved.get(name), target=local_target(store), auto_import=False)
    assert res.status == "done"
    cid = case_of(con, res.run_id, "table_not_read")
    from letmiga.review import items
    item = {i["key"]: i for i in items(con, res.run_id)}[cid]
    assert item["problem"] == "tenancies.csv was not read: 110 rows are not in this migration"
    assert [c["choice"] for c in question(con, res.run_id, cid)["choices"]] == ["accept", "hold"]

    blocked = orchestrator.import_run(con, res.run_id, local_target(store), NOW)
    assert blocked["status"] == "blocked" and "tenancies.csv was not read" in blocked["detail"]
    orchestrator.review_decide(con, res.run_id, cid, "hold", "Pavel", NOW)
    assert orchestrator.import_run(con, res.run_id, local_target(store), NOW)["status"] == "blocked"
    orchestrator.review_undo(con, res.run_id, cid)
    orchestrator.review_decide(con, res.run_id, cid, "accept", "Pavel", NOW)   # import without it, knowingly
    assert orchestrator.import_run(con, res.run_id, local_target(store), NOW)["status"] == "sent"


def test_a_damaged_table_file_blocks_the_import_with_its_reason(generated, tmp_path):
    """Decided 2026-11-29 (Trap Pack review): a CSV that does not parse is a table file not read,
    not a note: a case for a person, and the import waits, as for an unmapped table."""
    import shutil
    folder = tmp_path / "handover_A"
    shutil.copytree(generated / "format1" / "handover_A", folder)
    (folder / "notes" / "bank_export.csv").write_text('Date,Payee,Amount\n01/05/2026,"Smith,120.00\n', encoding="utf-8")
    store = Store()
    store.load_ours(build_ours(build())[0])
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, folder, NOW, normalize.fixture_mapper(FIXTURE),
                                  target=local_target(store), auto_import=False)
    assert res.status == "done"
    cid = case_of(con, res.run_id, "table_not_read")
    from letmiga.review import items
    item = {i["key"]: i for i in items(con, res.run_id)}[cid]
    assert item["problem"] == ("notes/bank_export.csv was not read: "
                               "a quote is opened and never closed, so the rows run together")
    assert not con.execute("SELECT 1 FROM raw_files WHERE run_id = ? AND kind = 'doc' AND name = ?",
                           (res.run_id, "notes/bank_export.csv")).fetchone()     # never given to the Reader
    assert orchestrator.import_run(con, res.run_id, local_target(store), NOW)["status"] == "blocked"
    orchestrator.review_decide(con, res.run_id, cid, "accept", "Pavel", NOW)
    assert orchestrator.import_run(con, res.run_id, local_target(store), NOW)["status"] == "sent"


def test_a_run_with_every_table_read_has_no_such_case(waiting):
    con, run = waiting
    assert not con.execute("SELECT 1 FROM cases WHERE run_id = ? AND case_type = 'table_not_read'", (run,)).fetchone()


# --- SPEC §3 Import mode auto (the default): the same import as the Import button -----------------

def test_auto_import_keeps_our_ids_so_later_decisions_import_too(generated):
    store = Store()
    store.load_ours(build_ours(build())[0])
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=local_target(store))
    assert res.status == "done" and res.handover["status"] == "sent"
    assert con.execute("SELECT COUNT(*) FROM import_ids WHERE run_id = ?", (res.run_id,)).fetchone()[0] > 0
    risk = case_of(con, res.run_id, "negative_client_balance")
    orchestrator.review_decide(con, res.run_id, risk, "accept", "Pavel", NOW)
    assert orchestrator.import_reviewed(con, res.run_id, local_target(store), NOW)["decisions"] == 1


def test_auto_import_blocked_for_a_person_leaves_the_run_done_to_import_later(generated):
    """A table file not read: the run is done, the import waits for the person's decision."""
    import json
    saved = json.loads(FIXTURE.read_text())
    saved.pop("tenancies.csv")
    store = Store()
    store.load_ours(build_ours(build())[0])
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW,
                                  lambda name, h, s: saved.get(name), target=local_target(store))
    assert res.status == "done" and res.handover["status"] == "blocked"
    assert "tenancies.csv was not read" in res.handover["detail"]
    orchestrator.review_decide(con, res.run_id, case_of(con, res.run_id, "table_not_read"), "accept", "Pavel", NOW)
    assert orchestrator.import_run(con, res.run_id, local_target(store), NOW)["status"] == "sent"


def test_auto_import_that_fails_is_tried_again_by_import(generated):
    """The target answers lookups of our data but refuses the import once: recorded, the run done."""
    from letmiga.handover import Target
    store, down = Store(), {"on": True}
    store.load_ours(build_ours(build())[0])

    def send(method, path, body):
        if down["on"] and method == "POST" and path != "/ours/lookup":
            return 503, {"error": "busy"}
        return store.handle(method, path, body)

    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=Target("t", send))
    assert res.status == "done" and res.handover["status"] == "failed" and "503" in res.handover["detail"]
    down["on"] = False
    assert orchestrator.import_run(con, res.run_id, Target("t", send), NOW)["status"] == "sent"
