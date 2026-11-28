"""The orchestrator. SPEC §3: plain code that owns the order of the phases.

Phases so far: 1 Intake, 2 Parse (tables only; the Reader for documents comes later).
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import intake, normalize


@dataclass
class RunResult:
    run_id: str
    status: str
    files: list[intake.Loaded]
    parse: normalize.ParseResult | None = None


def new_run_id(con: sqlite3.Connection) -> str:
    (n,) = con.execute("SELECT COUNT(*) FROM runs").fetchone()
    return f"run-{n + 1:04d}"


def stop(con: sqlite3.Connection, run_id: str, reason: str) -> None:
    with con:
        con.execute("UPDATE runs SET status = 'stopped', stop_reason = ? WHERE run_id = ?", (reason, run_id))


def run_folder(con: sqlite3.Connection, folder: Path, now: str,
               mapper: normalize.MapperFn | None = None) -> RunResult:
    """Process one handover folder. `now` is passed in (CLAUDE.md rule 17).

    Without a mapper the run ends after intake."""
    folder = Path(folder)
    if not folder.is_dir():
        raise NotADirectoryError(folder)

    run_id = new_run_id(con)
    with con:
        con.execute(
            "INSERT INTO runs (run_id, source_folder, started_at, status) VALUES (?, ?, ?, 'running')",
            (run_id, str(folder), now),
        )

    try:
        with con:  # all of intake lands, or none of it
            files = intake.load_folder(con, run_id, folder)
    except Exception as e:
        stop(con, run_id, f"intake failed: {type(e).__name__}: {e}")
        raise

    if mapper is None:
        with con:
            con.execute("UPDATE runs SET status = 'done' WHERE run_id = ?", (run_id,))
        return RunResult(run_id, "done", files)

    try:
        with con:  # SPEC §3 phase 2 writes field_map and norm_* together
            parsed = normalize.run(con, run_id, mapper)
    except Exception as e:
        stop(con, run_id, f"parse failed: {type(e).__name__}: {e}")
        raise

    with con:
        con.execute("UPDATE runs SET status = 'done' WHERE run_id = ?", (run_id,))
    return RunResult(run_id, "done", files, parsed)
