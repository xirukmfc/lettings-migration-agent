"""The run screen: its JSON answers and its two actions. SPEC §8 live monitoring, §13."""

import json
import threading
import urllib.request
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, ui
from letmiga.generator.cli import main as generate
from letmiga.handover import local_target
from letmiga.sandbox import Store

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


@pytest.fixture
def screen(tmp_path, generated):
    """Runs A (handed over) and B (stopped) in a database, and the run screen over it."""
    path = tmp_path / "state" / "run.db"
    con = db.connect(path)
    for pkg in ("A", "B"):
        orchestrator.run_folder(con, generated / "format1" / f"handover_{pkg}", NOW,
                                normalize.fixture_mapper(FIXTURE), target=local_target(Store()))
    con.close()
    server = ui.serve(0, path, lambda: NOW)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", path
    server.shutdown()
    server.server_close()


def get(url):
    with urllib.request.urlopen(url) as r:
        return json.loads(r.read())


def post(url, header=True):
    req = urllib.request.Request(url, data=b"", method="POST",
                                 headers={ui.ACTION_HEADER: "1"} if header else {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_page_is_served_and_builds_text_not_html(screen):
    url, _ = screen
    with urllib.request.urlopen(url + "/") as r:
        page = r.read().decode()
        assert "Content-Security-Policy" in r.headers
    assert "<title>" in page and "innerHTML" not in page  # data never parsed as HTML


def test_runs_list(screen):
    url, _ = screen
    d = get(url + "/api/runs")
    assert [(r["run_id"], r["status"]) for r in d["runs"]] == [("run-0002", "stopped"), ("run-0001", "done")]
    assert d["kill"] is False


def test_run_state_has_what_the_screen_shows(screen):
    url, _ = screen
    s = get(url + "/api/run/run-0001")
    assert s["run"]["status"] == "done" and s["run"]["phase"] == "staging"
    assert s["gate"]["verdict"] == "match" and s["gate"]["difference_pence"] == 0
    assert s["conservation"]["ok"] and s["conservation"]["in"] == 1935
    assert s["handover"]["status"] == "sent"
    assert sum(s["cases"].values()) == 22 and s["decisions"]["merge"] == 6
    tw = s["gate"]["details"]["three_way"]
    assert tw["bank_pence"] == tw["cashbook_pence"] == tw["client_ledgers_pence"]
    assert tw["negative_clients"] == ["L-001"] and tw["report_differs"] == ["L-002"]
    b = get(url + "/api/run/run-0002")
    assert b["gate"]["difference_pence"] == 25000 and b["handover"] is None


def test_case_list_and_case_detail(screen):
    url, _ = screen
    cases = get(url + "/api/run/run-0001/cases")["cases"]
    c1 = cases[0]
    assert c1["case_type"] == "duplicate_landlord" and c1["rule_applied"].startswith("SPEC §7 Merge")
    d = get(url + "/api/run/run-0001/case/" + c1["case_id"])
    absorbed = [r for r in d["records"] if r["after"] is None]
    assert len(absorbed) == 1 and absorbed[0]["target_id"]            # merged into the survivor
    assert absorbed[0]["source"].startswith("landlords.csv, row")
    assert d["changes"][0]["op"] == "merge" and d["evidence"]


def test_missing_things_are_404(screen):
    url, _ = screen
    for path in ("/api/run/run-9999", "/api/run/run-0001/case/C-9999", "/api/nope"):
        with pytest.raises(urllib.error.HTTPError) as e:
            get(url + path)
        assert e.value.code == 404


def test_actions_need_the_screen_header(screen):
    url, path = screen
    assert post(url + "/api/kill", header=False)[0] == 403
    assert not (path.parent / "KILL").exists()


def test_stop_button_is_the_kill_switch(screen):
    url, path = screen
    assert post(url + "/api/kill") == (200, {"kill": True})
    assert (path.parent / "KILL").exists() and get(url + "/api/runs")["kill"] is True
    assert post(url + "/api/kill/off") == (200, {"kill": False})
    assert not (path.parent / "KILL").exists()


def test_revert_button(screen):
    url, _ = screen
    status, body = post(url + "/api/run/run-0001/revert")
    assert status == 409 and "handed over" in body["error"]      # A went to the target
    status, body = post(url + "/api/run/run-0002/revert")
    assert status == 200 and body["reverted"] == "run-0002"
    assert get(url + "/api/run/run-0002")["run"]["status"] == "reverted"


def test_screen_reads_the_database_read_only(screen):
    _, path = screen
    con = ui.read_only(path)
    with pytest.raises(Exception):
        con.execute("DELETE FROM runs")
