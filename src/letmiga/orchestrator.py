"""The orchestrator. SPEC §3: plain code that owns the order of the phases.

Only phase 1 (Intake) exists so far.
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import intake


@dataclass
class RunResult:
    run_id: str
    status: str
    files: list[intake.Loaded]


def new_run_id(con: sqlite3.Connection) -> str:
    (n,) = con.execute("SELECT COUNT(*) FROM runs").fetchone()
    return f"run-{n + 1:04d}"


def run_folder(con: sqlite3.Connection, folder: Path, now: str) -> RunResult:
    """Process one handover folder. `now` is passed in (CLAUDE.md rule 17)."""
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
        with con:
            con.execute(
                "UPDATE runs SET status = 'stopped', stop_reason = ? WHERE run_id = ?",
                (f"intake failed: {type(e).__name__}: {e}", run_id),
            )
        raise

    with con:
        con.execute("UPDATE runs SET status = 'done' WHERE run_id = ?", (run_id,))
    return RunResult(run_id, "done", files)
