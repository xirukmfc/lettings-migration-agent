"""Trigger. SPEC §3: a new folder appears in `inbox/`. No button.

The watcher polls the inbox. A folder is taken when it has files and has not
changed for `settle` seconds (so a folder still being copied is not read half
way). A folder is new when its content is new: the fingerprint is built from the
sha256 of its files, the same hashes intake stores in `raw_files`. A changed
folder with the same name is a new run; the same content again is skipped.

Time is passed in (CLAUDE.md rule 17): `Watcher.tick(now)` is plain logic, the
loop in `watch()` owns the clock and the sleeping.
"""

import hashlib
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import intake, normalize, orchestrator


def fingerprint(entries: list[tuple[str, str]]) -> str:
    """(file name, sha256) pairs -> one hash for the folder."""
    text = "\n".join(f"{name}\t{sha}" for name, sha in sorted(entries))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def folder_fingerprint(folder: Path) -> str:
    return fingerprint([
        (p.relative_to(folder).as_posix(), hashlib.sha256(p.read_bytes()).hexdigest())
        for p in intake.list_files(folder)
    ])


def known_fingerprints(con: sqlite3.Connection) -> set[str]:
    """Fingerprints of every folder already taken in, from raw_files. A file with several tables
    (workbook sheets, JSON record lists) is stored once per table as "<file> [<part>]" with the
    file's own sha256: it counts once, under the file's name."""
    by_run: dict[str, set[tuple[str, str]]] = {}
    for run_id, name, sha in con.execute("SELECT run_id, name, sha256 FROM raw_files"):
        base = intake.PART.sub("", name)
        by_run.setdefault(run_id, set()).add((base, sha))
    return {fingerprint(list(v)) for v in by_run.values()}


def snapshot(folder: Path) -> tuple:
    """What the folder looks like now: names, sizes, change times."""
    out = []
    for p in intake.list_files(folder):
        st = p.stat()
        out.append((p.relative_to(folder).as_posix(), st.st_size, st.st_mtime_ns))
    return tuple(out)


class Watcher:
    def __init__(self, inbox: Path, settle: float, seen: set[str]):
        self.inbox = inbox
        self.settle = settle
        self.seen = seen
        self._last: dict[Path, tuple[tuple, float]] = {}  # folder -> (snapshot, since)

    def tick(self, now: float) -> list[tuple[Path, str]]:
        """Folders ready to process now, with their fingerprints."""
        ready = []
        if not self.inbox.is_dir():
            return ready
        for folder in sorted(p for p in self.inbox.iterdir() if p.is_dir() and not p.name.startswith(".")):
            snap = snapshot(folder)
            if not snap:
                continue  # empty: nothing copied yet
            last = self._last.get(folder)
            if last is None or last[0] != snap:
                self._last[folder] = (snap, now)  # new or still changing: wait
                continue
            if now - last[1] < self.settle:
                continue
            fp = folder_fingerprint(folder)
            if fp not in self.seen:
                ready.append((folder, fp))
        return ready


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def watch(con: sqlite3.Connection, inbox: Path, mapper: normalize.MapperFn | None,
          report: Callable[[orchestrator.RunResult], None], log: Callable[[str], None] = print,
          interval: float = 2.0, settle: float = 3.0,
          clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
          now_iso: Callable[[], str] = utc_now, max_ticks: int | None = None, llm=None, reader=None,
          target=None, killed: Callable[[], bool] = lambda: False, registry=None, identity=None,
          progress=None, money=None, verifier=None, auto_import: bool = True) -> None:
    """Poll the inbox until interrupted. One folder failing never stops the watcher."""
    inbox.mkdir(parents=True, exist_ok=True)
    w = Watcher(inbox, settle, known_fingerprints(con))
    log(f"watching {inbox}/ ...")
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        for folder, fp in w.tick(clock()):
            if killed():  # SPEC §8: no new run while the switch is on; the folder waits
                log(f"kill switch is on: not starting {folder}")
                break
            log(f"new folder: {folder}")
            try:
                report(orchestrator.run_folder(con, folder, now_iso(), mapper, llm=llm, reader=reader, target=target,
                                               killed=killed, registry=registry, identity=identity,
                                               progress=progress, money=money, verifier=verifier,
                                               auto_import=auto_import))
            except Exception as e:  # the orchestrator has already marked the run stopped
                log(f"FAILED {folder}: {type(e).__name__}: {e}")
            w.seen.add(fp)  # tried once; a changed folder gets a new fingerprint
            log(f"watching {inbox}/ ...")
        ticks += 1
        sleep(interval)
