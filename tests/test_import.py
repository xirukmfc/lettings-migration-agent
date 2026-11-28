"""Import into our existing data, by code only. SPEC §9 Our existing data: adds and fills,
never overwrites or deletes; re-points to our IDs; refuses when ours moved; can be undone."""

import json
from pathlib import Path

import pytest

from letmiga import db, handover, normalize, orchestrator
from letmiga.generator.cli import main as generate
from letmiga.generator.ours import build_ours
from letmiga.generator.portfolio import build
from letmiga.handover import local_target
from letmiga.sandbox import Store

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


@pytest.fixture(scope="module")
def ours():
    return build_ours(build())


def waiting(generated, data):
    """Package A checked against our data and waiting at staging (manual import)."""
    store = Store()
    store.load_ours(data)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=local_target(store), auto_import=False)
    assert res.status == "done" and res.handover is None
    return store, con, res.run_id


def all_ours(store) -> dict[str, dict[str, dict]]:
    return {t: {r["id"]: r for r in store.handle("GET", f"/ours?table={t}", None)[1]["records"]}
            for t in ("landlords", "tenants", "properties")}


def case(answer, name):
    e = next(x for x in answer["expected"] if x["case"] == name)
    return e["incoming"].split(":")[1], e["our_ids"]


def test_import_adds_new_records_with_our_ids_and_never_duplicates_ours(generated, ours):
    data, answer = ours
    store, con, run_id = waiting(generated, data)
    before = all_ours(store)
    h = orchestrator.import_run(con, run_id, local_target(store), NOW)
    assert h["status"] == "sent", h
    after = all_ours(store)
    for t in ("landlords", "tenants", "properties"):
        (clean,) = con.execute(f"SELECT COUNT(*) FROM stg_{t} WHERE run_id = ? AND review_status = 'clean'",
                               (run_id,)).fetchone()
        (linked_clean,) = con.execute(
            f"SELECT COUNT(*) FROM our_links l JOIN stg_{t} s ON s.run_id = l.run_id AND s.id = l.source_id "
            f"WHERE l.run_id = ? AND l.source_table = ? AND s.review_status = 'clean'", (run_id, t)).fetchone()
        assert len(after[t]) == len(before[t]) + clean - linked_clean, t
        assert set(before[t]) <= set(after[t]), t                    # nothing of ours deleted
        assert all(not i.startswith(("L-", "P-", "TN-")) for i in after[t]), t   # only our IDs
    assert "our data:" in h["detail"] and "already ours" in h["detail"]


def test_a_clean_linked_record_fills_only_its_empty_fields(generated, ours):
    data, answer = ours
    store, con, run_id = waiting(generated, data)
    orchestrator.import_run(con, run_id, local_target(store), NOW)
    after = all_ours(store)["landlords"]
    _, (oid,) = case(answer, "fill_empty")
    assert after[oid]["phone"] and after[oid]["version"] == 2
    _, (oid,) = case(answer, "exact")
    mine = next(r for r in data["landlords"] if r["id"] == oid)
    assert {k: after[oid][k] for k in mine if k != "updated_at"} == {k: v for k, v in mine.items() if k != "updated_at"}
    assert after[oid]["version"] == 1                                           # nothing to fill, nothing changed


def test_a_flagged_linked_record_changes_nothing_of_ours(generated, ours):
    data, answer = ours
    store, con, run_id = waiting(generated, data)
    orchestrator.import_run(con, run_id, local_target(store), NOW)
    after = all_ours(store)["landlords"]
    for name in ("bank_differs", "name_spelling", "company"):
        _, (oid,) = case(answer, name)
        mine = next(r for r in data["landlords"] if r["id"] == oid)
        assert after[oid]["version"] == 1 and after[oid]["bank"] == mine["bank"] \
            and after[oid]["full_name"] == mine["full_name"], name


def test_references_and_balances_point_at_our_ids(generated, ours):
    data, answer = ours
    store, con, run_id = waiting(generated, data)
    orchestrator.import_run(con, run_id, local_target(store), NOW)
    after = all_ours(store)
    our_landlords = set(after["landlords"])
    props = after["properties"].values()
    assert all(p["landlord_id"] in our_landlords or p["landlord_id"].startswith("pending:landlords:") for p in props)
    exact, (oid,) = case(answer, "exact")
    assert any(p["landlord_id"] == oid for p in props)          # the export's properties of a known landlord
    rows = {t: [json.loads(d) for (d,) in store.con.execute(
        "SELECT data FROM records WHERE run_id = ? AND table_name = ?", (run_id, t))]
        for t in ("tenancies", "opening_balances")}
    assert all(r["property_id"] in after["properties"] or r["property_id"].startswith("pending:")
               for r in rows["tenancies"])
    bal = [b for b in rows["opening_balances"] if b["kind"] == "landlord"]
    assert bal and all(b["client_id"] in our_landlords or b["client_id"].startswith("pending:") for b in bal)
    assert any(b["client_id"] == oid for b in bal)


def test_review_tasks_carry_our_id(generated, ours):
    data, answer = ours
    store, con, run_id = waiting(generated, data)
    orchestrator.import_run(con, run_id, local_target(store), NOW)
    rid, (oid,) = case(answer, "bank_differs")
    (raw,) = store.con.execute("SELECT data FROM review_tasks WHERE run_id = ? AND record_id = ?", (run_id, rid)).fetchone()
    assert json.loads(raw)["our_id"] == oid                      # the person sees which client of ours it is
    new, _ = case(answer, "look_alike")                          # not linked: no our ID
    (raw,) = store.con.execute("SELECT data FROM review_tasks WHERE run_id = ? AND record_id = ?", (run_id, new)).fetchone()
    assert "our_id" not in json.loads(raw)


def test_a_record_of_ours_that_moved_blocks_the_import_and_nothing_is_written(generated, ours):
    data, answer = ours
    store, con, run_id = waiting(generated, data)
    _, (moved,) = case(answer, "tenant")                       # the last table the import writes
    store.con.execute("UPDATE ours SET version = 5 WHERE our_id = ?", (moved,))
    store.con.commit()
    before = all_ours(store)
    h = orchestrator.import_run(con, run_id, local_target(store), NOW)
    assert h["status"] == "failed" and moved in h["detail"] and "nothing was written" in h["detail"]
    assert all_ours(store) == before


def test_two_incoming_records_on_one_of_ours_block_the_import(generated, ours):
    data, _ = ours
    store, con, run_id = waiting(generated, data)
    (t, s, o, v, m) = con.execute("SELECT source_table, source_id, our_id, version, matched_by FROM our_links "
                                  "WHERE run_id = ? AND source_table = 'landlords' LIMIT 1", (run_id,)).fetchone()
    con.execute("INSERT INTO our_links VALUES (?, ?, ?, ?, ?, ?)", (run_id, t, "L-999", o, v, m))
    h = orchestrator.import_run(con, run_id, local_target(store), NOW)
    assert h["status"] == "blocked" and f"link to our {o}" in h["detail"]


def test_sending_again_makes_no_copies(generated, ours):
    data, _ = ours
    store, con, run_id = waiting(generated, data)
    handover.send(con, run_id, local_target(store), lambda: False, NOW)
    once = all_ours(store)
    # filled records of ours are at version 2 now: the links follow, as a fresh check would see them
    for recs in once.values():
        for i, r in recs.items():
            con.execute("UPDATE our_links SET version = ? WHERE run_id = ? AND our_id = ?", (r["version"], run_id, i))
    handover.send(con, run_id, local_target(store), lambda: False, NOW)
    assert {t: set(v) for t, v in all_ours(store).items()} == {t: set(v) for t, v in once.items()}


def test_undo_puts_our_data_back_and_the_run_can_import_again(generated, ours):
    data, _ = ours
    store, con, run_id = waiting(generated, data)
    before = all_ours(store)
    orchestrator.import_run(con, run_id, local_target(store), NOW)
    u = orchestrator.unimport_run(con, run_id, local_target(store))
    assert u["removed"] > 0 and u["restored"] > 0
    back = all_ours(store)
    strip = lambda d: {t: {i: {k: v for k, v in r.items() if k not in ("version", "updated_at")}
                           for i, r in recs.items()} for t, recs in d.items()}
    assert strip(back) == strip(before)
    assert store.handle("GET", "/summary", None)[1]["runs"] == {}
    assert con.execute("SELECT COUNT(*) FROM handovers WHERE run_id = ?", (run_id,)).fetchone()[0] == 0


def test_undo_refuses_when_someone_changed_an_imported_record(generated, ours):
    data, _ = ours
    store, con, run_id = waiting(generated, data)
    orchestrator.import_run(con, run_id, local_target(store), NOW)
    (oid,) = store.con.execute("SELECT our_id FROM import_log WHERE run_id = ? AND op = 'create' LIMIT 1",
                               (run_id,)).fetchone()
    store.con.execute("UPDATE ours SET version = version + 1 WHERE our_id = ?", (oid,))
    store.con.commit()
    with pytest.raises(orchestrator.ImportRefused, match=oid):
        orchestrator.unimport_run(con, run_id, local_target(store))
