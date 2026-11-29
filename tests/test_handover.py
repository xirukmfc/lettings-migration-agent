"""Phase 6 handover and the target sandbox. SPEC §3, §8 guardrail, §9."""

import json
import urllib.request
from pathlib import Path

import pytest

from letmiga import db, handover, normalize, orchestrator
from letmiga.generator.cli import main as generate
from letmiga.handover import Target, guard, local_target
from letmiga.sandbox import Store

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


# --- the sandbox ------------------------------------------------------------------------

def test_sandbox_takes_records_and_tasks_and_sums_them_up():
    s = Store()
    assert s.handle("POST", "/records", {"run_id": "r1", "table": "landlords",
                                         "records": [{"id": "L-1"}, {"id": "L-2"}]}) == (200, {"accepted": 2})
    assert s.handle("POST", "/review-tasks", {"run_id": "r1", "tasks": [
        {"table": "tenancies", "record_id": "T-1", "reason": "deposit mismatch"}]})[0] == 200
    assert s.handle("GET", "/summary", None) == (200, {"runs": {"r1": {"records": {"landlords": 2},
                                                                        "review_tasks": 1}}})


def test_sandbox_keeps_one_copy_when_sent_twice():
    s = Store()
    for _ in range(2):
        s.handle("POST", "/records", {"run_id": "r1", "table": "landlords", "records": [{"id": "L-1"}]})
    assert s.handle("GET", "/summary", None)[1]["runs"]["r1"]["records"] == {"landlords": 1}


@pytest.mark.parametrize("path,body", [
    ("/records", {"run_id": "r1", "table": "landlords", "records": [{"name": "no id"}]}),
    ("/records", {"table": "landlords", "records": []}),
    ("/review-tasks", {"run_id": "r1", "tasks": [{"table": "t", "record_id": "x"}]}),  # no reason
])
def test_sandbox_refuses_bad_input(path, body):
    assert Store().handle("POST", path, body)[0] == 400


def test_sandbox_unknown_path():
    assert Store().handle("GET", "/nope", None)[0] == 404


# --- SPEC §8 guard ----------------------------------------------------------------------

def test_guard_needs_all_three():
    assert guard(True, True, False) == []
    assert guard(False, True, False) == ["reconciliation did not pass"]
    assert guard(True, False, False) == ["conservation check did not pass"]
    assert guard(True, True, True) == ["kill switch is on"]
    assert len(guard(False, False, True)) == 3


# --- end to end -------------------------------------------------------------------------

@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def run(generated, pkg="A", **kw):
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / f"handover_{pkg}", NOW,
                                  normalize.fixture_mapper(FIXTURE), **kw)
    return con, res


def test_package_a_clean_records_arrive_flagged_become_review_tasks(generated):
    store = Store()
    con, res = run(generated, target=local_target(store))
    assert res.status == "done" and res.handover["status"] == "sent"
    summary = store.handle("GET", "/summary", None)[1]
    got = summary["runs"]["run-0001"]
    for t in ("landlords", "properties", "tenants", "tenancies", "tenancy_tenants", "deposits", "ledger", "balances"):
        (n,) = con.execute(f"SELECT COUNT(*) FROM stg_{t} WHERE review_status = 'clean'").fetchone()
        # SPEC §9: landlords, tenants and properties become records of ours; the rest stay with the run
        assert (summary["ours"].get(t, 0) if t in handover.OURS else got["records"].get(t, 0)) == n, t
    flagged = sum(con.execute(f"SELECT COUNT(*) FROM stg_{t} WHERE review_status = 'flagged'").fetchone()[0]
                  for t in ("landlords", "properties", "tenants", "tenancies", "tenancy_tenants", "deposits",
                            "ledger", "balances"))
    assert got["review_tasks"] == flagged == res.handover["tasks_sent"] > 0
    # a review task carries the reason a human needs
    reasons = [r for (r,) in store.con.execute("SELECT reason FROM review_tasks WHERE record_id = 'T-013'")]
    assert reasons and "recommendation" in reasons[0]
    # ...in its own words: the SPEC rule names stay in our journal, not in the buyer's task list
    every = [r for (r,) in store.con.execute("SELECT reason FROM review_tasks")]
    assert every and not any("SPEC" in r for r in every)
    staged = con.execute("SELECT review_reason FROM stg_deposits WHERE review_status = 'flagged'").fetchone()[0]
    assert "SPEC §" in staged                                          # the audit keeps the rule


def test_a_reason_for_a_person_drops_only_the_rule_names():
    assert handover.for_person("C-0018 deposit_mismatch: SPEC §7 Money: changes an amount: deposit_amount; "
                               "recommendation: 145000p") == \
        "C-0018 deposit_mismatch: changes an amount: deposit_amount; recommendation: 145000p"
    assert handover.for_person("C-1 x: SPEC §6 Identity flag: TOP RISK: EPC expired; C-2 y: SPEC §7 Note and data: "
                               "P-2 never let") == "C-1 x: TOP RISK: EPC expired; C-2 y: P-2 never let"


def test_package_b_never_reaches_the_target(generated):
    store = Store()
    con, res = run(generated, "B", target=local_target(store))
    assert res.status == "stopped" and res.handover is None
    assert store.handle("GET", "/summary", None)[1] == {"runs": {}}


def test_kill_switch_pressed_after_staging_blocks_the_handover(generated, monkeypatch):
    store, switch = Store(), {"on": False}
    real = orchestrator.staging.conservation

    def then_press(con, run_id):
        out = real(con, run_id)
        switch["on"] = True  # pressed right after staging: the guard is the next thing to look
        return out

    monkeypatch.setattr(orchestrator.staging, "conservation", then_press)
    con, res = run(generated, target=local_target(store), killed=lambda: switch["on"])
    assert res.status == "stopped" and "kill switch is on" in res.stop_reason
    assert res.handover["status"] == "blocked" and res.handover["records_sent"] == 0
    assert store.handle("GET", "/summary", None)[1] == {"runs": {}}


def test_kill_switch_during_the_handover_stops_between_batches(generated):
    store, switch, sent = Store(), {"on": False}, []

    def send(method, path, body):
        if path.startswith("/ours"):  # looking up our data (SPEC §9) is not a handover batch
            return store.handle(method, path, body)
        sent.append(path)
        if len(sent) == 2:
            switch["on"] = True  # pressed while the second batch is on its way
        return store.handle(method, path, body)

    con, res = run(generated, target=Target("t", send), killed=lambda: switch["on"])
    assert res.status == "stopped" and "kill switch pressed during handover" in res.stop_reason
    assert len(sent) == 2 and res.handover["status"] == "failed"


def test_target_down_stops_the_run_with_a_clear_message(generated):
    con, res = run(generated, target=handover.http_target("http://127.0.0.1:9"))  # nothing listens there
    assert res.status == "stopped" and "unreachable" in res.stop_reason
    assert "uv run letmiga sandbox" in res.stop_reason


def test_target_refusal_stops_the_run(generated):
    con, res = run(generated, target=Target("t", lambda m, p, b: (500, {"error": "disk full"})))
    assert res.status == "stopped" and "HTTP 500 disk full" in res.stop_reason


def test_handover_over_http_to_a_real_sandbox(generated, sandbox_url):
    con, res = run(generated, target=handover.http_target(sandbox_url))
    assert res.status == "done"
    with urllib.request.urlopen(sandbox_url + "/summary") as r:
        summary = json.loads(r.read())
    # 57 landlords after merges; L-001 (overdrawn) and L-002 (report differs) go as review tasks
    assert summary["ours"]["landlords"] == 55
    assert summary["runs"]["run-0001"]["records"]["opening_balances"] > 0
    assert summary["runs"]["run-0001"]["review_tasks"] == res.handover["tasks_sent"]


# --- SPEC §3 Import mode, manual -----------------------------------------------------------

def test_manual_mode_ends_at_staging_and_sends_nothing(generated):
    store = Store()
    con, res = run(generated, target=local_target(store), auto_import=False)
    assert res.status == "done" and res.handover is None
    assert store.handle("GET", "/summary", None)[1] == {"runs": {}}


def test_import_sends_a_finished_run_once(generated):
    store = Store()
    con, res = run(generated, target=local_target(store), auto_import=False)
    h = orchestrator.import_run(con, res.run_id, local_target(store), NOW)
    assert h["status"] == "sent" and h["records_sent"] > 0 and h["tasks_sent"] > 0
    assert store.handle("GET", "/summary", None)[1]["runs"][res.run_id]["review_tasks"] == h["tasks_sent"]
    with pytest.raises(orchestrator.ImportRefused, match="already imported"):
        orchestrator.import_run(con, res.run_id, local_target(store), NOW)


def test_import_is_blocked_by_the_kill_switch_and_can_be_tried_again(generated):
    store = Store()
    con, res = run(generated, target=local_target(store), auto_import=False)
    h = orchestrator.import_run(con, res.run_id, local_target(store), NOW, killed=lambda: True)
    assert h["status"] == "blocked" and "kill switch is on" in h["detail"]
    assert store.handle("GET", "/summary", None)[1] == {"runs": {}}
    assert orchestrator.import_run(con, res.run_id, local_target(store), NOW)["status"] == "sent"


def test_a_stopped_run_cannot_be_imported(generated):
    store = Store()
    con, res = run(generated, "B", target=local_target(store), auto_import=False)
    with pytest.raises(orchestrator.ImportRefused, match="only a finished run"):
        orchestrator.import_run(con, res.run_id, local_target(store), NOW)
    assert store.handle("GET", "/summary", None)[1] == {"runs": {}}
