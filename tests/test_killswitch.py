"""Kill switch. SPEC §8: one action; cancels pending model calls without waiting; forbids
any further write; works mid-run."""

import json
import threading
import time
from pathlib import Path

import pytest

from letmiga import db, llm, normalize, orchestrator, schema, watch
from letmiga.agents.mapper import LLMMapper
from letmiga.generator.cli import main as generate
from letmiga.killswitch import Killed, KillSwitch

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"
ENV = {"OPENAI_API_KEY": "sk-openai-test-secret-0000000000", "DEEPSEEK_API_KEY": "sk-deepseek-test-1111111111"}


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def written(con) -> dict[str, int]:
    tables = ["journal", "cases", "facts", "handovers"] + [f"stg_{t}" for t in schema.TABLES] + \
             [f"norm_{t}" for t in schema.TABLES]
    return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


def test_switch_is_a_file_any_process_can_see(tmp_path):
    ks = KillSwitch(tmp_path)
    assert not ks()
    ks.on("test")
    assert ks() and KillSwitch(tmp_path).is_on()  # another instance, same file
    ks.off()
    assert not ks()
    ks.off()  # releasing twice is fine


def test_switch_on_before_a_run_starts_nothing(generated):
    con = db.connect(":memory:")
    with pytest.raises(Killed):
        orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW,
                                normalize.fixture_mapper(FIXTURE), killed=lambda: True)
    assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_model_call_is_cancelled_without_waiting(generated):
    """The model hangs for 30 s; the switch is pressed after 0.3 s; the run is stopped at once."""
    switch = {"on": False}

    def hanging_model(url, headers, body):
        time.sleep(30)
        raise AssertionError("never reached")

    c = llm.LLMClient(env=dict(ENV), transport=hanging_model, trace_dir=None)
    con = db.connect(":memory:")
    threading.Timer(0.3, lambda: switch.update(on=True)).start()
    t0 = time.monotonic()
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, LLMMapper(c), llm=c,
                                  killed=lambda: switch["on"])
    assert time.monotonic() - t0 < 3
    assert res.status == "stopped" and "model call cancelled" in res.stop_reason
    # the open phase 2 write was rolled back; nothing after it was written
    assert all(n == 0 for n in written(con).values())
    (err,) = con.execute("SELECT error FROM llm_calls").fetchone()
    assert err == "cancelled by the kill switch"
    assert con.execute("SELECT status FROM runs").fetchone()[0] == "stopped"


def test_switch_pressed_during_checks_writes_nothing_after(generated, monkeypatch):
    switch = {"on": False}
    real = orchestrator.checks.run

    def press_then_check(con, run_id, registry=None):
        switch["on"] = True
        return real(con, run_id, registry)

    monkeypatch.setattr(orchestrator.checks, "run", press_then_check)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW,
                                  normalize.fixture_mapper(FIXTURE), killed=lambda: switch["on"])
    assert res.status == "stopped" and "stopped before the money gate" in res.stop_reason
    w = written(con)
    assert w["norm_ledger"] > 0                      # written before the switch
    assert w["journal"] == 0 and all(w[f"stg_{t}"] == 0 for t in schema.TABLES)
    assert con.execute("SELECT COUNT(*) FROM money_gate").fetchone()[0] == 0


def test_watcher_starts_no_run_while_the_switch_is_on(tmp_path, generated):
    import shutil
    inbox = tmp_path / "inbox"
    shutil.copytree(generated / "format1" / "handover_A", inbox / "handover_A")
    con, logs, results = db.connect(":memory:"), [], []
    clock = {"t": 0.0}
    watch.watch(con, inbox, normalize.fixture_mapper(FIXTURE), results.append, log=logs.append,
                interval=2, settle=3, clock=lambda: clock["t"], sleep=lambda s: clock.update(t=clock["t"] + s),
                now_iso=lambda: NOW, max_ticks=5, killed=lambda: True)
    assert results == [] and any("kill switch is on" in line for line in logs)
    assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_cli_kill_command_and_a_run_refused_while_on(tmp_path, generated, capsys):
    from letmiga.cli import main
    db_path = str(tmp_path / "state" / "t.db")
    assert main(["kill", "--db", db_path]) == 0
    assert "ON" in capsys.readouterr().out
    assert main(["run", str(generated / "format1" / "handover_A"), "--field-map", str(FIXTURE),
                 "--db", db_path]) == 1
    assert "kill switch is on" in capsys.readouterr().out
    assert main(["kill", "--off", "--db", db_path]) == 0
    assert "off" in capsys.readouterr().out
    assert main(["kill", "--status", "--db", db_path]) == 0
    assert "off" in capsys.readouterr().out
