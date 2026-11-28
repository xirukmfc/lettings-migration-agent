"""Trigger: a new folder in inbox/ starts a run. SPEC §3. Time is passed in (rule 17)."""

import shutil
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, watch
from letmiga.generator.cli import main as generate
from letmiga.watch import Watcher, folder_fingerprint, known_fingerprints

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


def put(folder: Path, name: str, text: str) -> None:
    p = folder / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


@pytest.fixture
def inbox(tmp_path) -> Path:
    d = tmp_path / "inbox"
    d.mkdir()
    return d


# --- Watcher.tick: when is a folder ready ----------------------------------------------

def test_folder_is_taken_only_after_it_stops_changing(inbox):
    w = Watcher(inbox, settle=3, seen=set())
    put(inbox / "pkg", "a.csv", "x,y\n1,2\n")
    assert w.tick(0) == []          # first seen
    assert w.tick(2) == []          # unchanged, but not long enough
    put(inbox / "pkg", "b.csv", "x,y\n3,4\n")
    assert w.tick(4) == []          # changed: the clock restarts
    assert w.tick(6) == []
    ready = w.tick(7.5)
    assert [f.name for f, _ in ready] == ["pkg"]


def test_empty_folder_is_not_taken(inbox):
    w = Watcher(inbox, settle=0, seen=set())
    (inbox / "pkg").mkdir()
    assert w.tick(0) == [] and w.tick(10) == []


def test_files_and_hidden_folders_in_the_inbox_are_ignored(inbox):
    w = Watcher(inbox, settle=0, seen=set())
    (inbox / ".gitkeep").write_text("")
    put(inbox / ".hidden", "a.csv", "x,y\n1,2\n")
    assert w.tick(0) == [] and w.tick(1) == []


def test_same_content_is_skipped_changed_content_is_new(inbox):
    put(inbox / "pkg", "a.csv", "x,y\n1,2\n")
    fp = folder_fingerprint(inbox / "pkg")
    w = Watcher(inbox, settle=0, seen={fp})
    w.tick(0)
    assert w.tick(1) == []          # already processed
    put(inbox / "pkg", "a.csv", "x,y\n1,3\n")
    w.tick(2)
    assert [f.name for f, _ in w.tick(3)] == ["pkg"]


def test_known_fingerprints_come_from_raw_files(inbox):
    put(inbox / "pkg", "a.csv", "x,y\n1,2\n")
    put(inbox / "pkg", "notes/n.txt", "hello")
    con = db.connect(":memory:")
    orchestrator.run_folder(con, inbox / "pkg", NOW)
    assert known_fingerprints(con) == {folder_fingerprint(inbox / "pkg")}


# --- the loop ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run_watch(con, inbox, mapper=None, ticks=5, **kw):
    clock, results, logs = FakeClock(), [], []
    watch.watch(con, inbox, mapper, results.append, log=logs.append, interval=2, settle=3,
                clock=clock, sleep=clock.sleep, now_iso=lambda: NOW, max_ticks=ticks, **kw)
    return results, logs


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def test_dropping_packages_a_and_b_runs_each_once(inbox, generated):
    shutil.copytree(generated / "format1" / "handover_A", inbox / "handover_A")
    shutil.copytree(generated / "format1" / "handover_B", inbox / "handover_B")
    con = db.connect(":memory:")
    results, logs = run_watch(con, inbox, normalize.fixture_mapper(FIXTURE), ticks=6)
    runs = [(Path(folder).name, status) for folder, status in
            con.execute("SELECT source_folder, status FROM runs ORDER BY run_id")]
    assert runs == [("handover_A", "done"), ("handover_B", "stopped")]
    assert [r.status for r in results] == ["done", "stopped"]
    assert sum("new folder" in line for line in logs) == 2


def test_restart_does_not_run_old_folders_again(inbox, generated):
    shutil.copytree(generated / "format1" / "handover_A", inbox / "handover_A")
    con = db.connect(":memory:")
    first, _ = run_watch(con, inbox, normalize.fixture_mapper(FIXTURE))
    again, _ = run_watch(con, inbox, normalize.fixture_mapper(FIXTURE))
    assert len(first) == 1 and again == []


def test_a_failing_folder_does_not_stop_the_watcher(inbox, monkeypatch):
    put(inbox / "bad", "a.csv", "x,y\n1,2\n")
    put(inbox / "good", "a.csv", "x,y\n1,2\n")
    real = orchestrator.run_folder

    def flaky(con, folder, now, mapper=None, llm=None, reader=None):
        if folder.name == "bad":
            raise RuntimeError("boom")
        return real(con, folder, now, mapper, llm=llm, reader=reader)

    monkeypatch.setattr(watch.orchestrator, "run_folder", flaky)
    con = db.connect(":memory:")
    results, logs = run_watch(con, inbox)
    assert any(line.startswith("FAILED") and "boom" in line for line in logs)
    assert len(results) == 1  # 'good' still ran


def test_inbox_is_created_if_missing(tmp_path):
    con = db.connect(":memory:")
    run_watch(con, tmp_path / "inbox", ticks=1)
    assert (tmp_path / "inbox").is_dir()
