"""Rollback of a run. SPEC §4: delete the run's journal rows and rebuild staging."""

from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, schema
from letmiga.generator.cli import main as generate
from letmiga.handover import local_target
from letmiga.revert import RevertRefused, revert_run
from letmiga.sandbox import Store

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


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


def test_revert_puts_staging_back_to_the_export(generated):
    con, res = run(generated)                       # no target: staged, not handed over
    (n_journal,) = con.execute("SELECT COUNT(*) FROM journal").fetchone()
    (n_applied,) = con.execute("SELECT COUNT(*) FROM cases WHERE status = 'applied'").fetchone()
    assert n_journal > 0 and n_applied > 0
    r = revert_run(con, res.run_id, NOW)
    assert (r.changes_removed, r.cases_reverted) == (n_journal, n_applied)
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0
    for t in schema.TABLES:  # every norm record is back, unchanged
        cols = ", ".join(["id"] + [f for f in schema.TABLES[t] if f != "id"])
        assert [tuple(x) for x in con.execute(f"SELECT {cols} FROM stg_{t} ORDER BY id")] == \
               [tuple(x) for x in con.execute(f"SELECT {cols} FROM norm_{t} ORDER BY id")], t
    run_row = con.execute("SELECT status, stop_reason FROM runs").fetchone()
    assert run_row["status"] == "reverted" and "journal changes removed" in run_row["stop_reason"]
    assert {s for (s,) in con.execute("SELECT DISTINCT status FROM cases WHERE case_type = 'duplicate_landlord'")} \
        == {"reverted"}


def test_revert_keeps_the_evidence(generated):
    con, res = run(generated)
    before = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("raw_rows", "norm_ledger", "cases", "evidence", "proposals")}
    revert_run(con, res.run_id, NOW)
    assert before == {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}


def test_revert_refused_after_handover(generated):
    con, res = run(generated, target=local_target(Store()))
    assert res.handover["status"] == "sent"
    with pytest.raises(RevertRefused, match="handed over"):
        revert_run(con, res.run_id, NOW)
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] > 0   # untouched


def test_revert_refused_twice_and_for_unknown_runs(generated):
    con, res = run(generated)
    revert_run(con, res.run_id, NOW)
    with pytest.raises(RevertRefused, match="already reverted"):
        revert_run(con, res.run_id, NOW)
    with pytest.raises(RevertRefused, match="no run"):
        revert_run(con, "run-9999", NOW)


def test_stopped_run_can_be_reverted(generated):
    con, res = run(generated, "B")                  # stopped at the money gate, nothing written
    r = revert_run(con, res.run_id, NOW)
    assert r.changes_removed == 0
    assert con.execute("SELECT status FROM runs").fetchone()[0] == "reverted"


def test_cli_revert(generated, tmp_path, capsys):
    from letmiga.cli import main
    db_path = tmp_path / "t.db"
    con, res = run(generated)
    con.execute(f"VACUUM INTO '{db_path}'")
    assert main(["revert", res.run_id, "--db", str(db_path)]) == 0
    assert capsys.readouterr().out.startswith("REVERTED run-0001")
    assert main(["revert", res.run_id, "--db", str(db_path)]) == 1
    assert "REFUSED" in capsys.readouterr().out
