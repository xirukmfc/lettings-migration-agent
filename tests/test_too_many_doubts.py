"""SPEC §7 Too many doubts: a run whose share of flagged cases is far above normal stops before
staging and import (threshold set 2026-11-29). Offline, no LLM."""

from pathlib import Path

import pytest

from letmiga import db, investigate, normalize, orchestrator, rules
from letmiga.generator.cli import main as generate
from letmiga.handover import local_target
from letmiga.revert import revert_run
from letmiga.sandbox import Store

NOW = "2026-11-29T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


@pytest.mark.parametrize("flagged, total, stops", [
    (13, 39, False),    # a normal run: a third of the cases go to a person
    (24, 40, False),    # exactly 60%: not above the limit
    (25, 40, True),     # above it
    (39, 39, True),
    (9, 9, False),      # too few cases to call it a failure across the run
    (0, 0, False),
])
def test_the_limit(flagged, total, stops):
    assert (rules.too_many_doubts(flagged, total) is not None) == stops


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def test_a_normal_run_is_not_stopped(generated):
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE))
    assert res.status == "done"


def test_a_run_where_everything_went_to_a_person_stops_before_staging_and_import(generated, monkeypatch):
    def flag_all(f, links):   # as if the investigator failed on every case
        return {"action": "flag", "records": f.records, "survivor": None, "changes": [],
                "rationale": "no usable answer", "evidence": [], "confidence": "low", "missing": None}
    monkeypatch.setattr(investigate, "rules_identity", flag_all)
    store = Store()
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  target=local_target(store))
    assert res.status == "stopped" and res.stop_reason.startswith("too many doubts:")
    assert "above the 60% limit" in res.stop_reason
    assert con.execute("SELECT COUNT(*) FROM stg_landlords WHERE run_id = ?", (res.run_id,)).fetchone()[0] == 0
    assert store.summary()[1]["runs"] == {}                      # nothing reached the target
    assert revert_run(con, res.run_id, NOW).run_id == res.run_id  # a person can clear it and run again
