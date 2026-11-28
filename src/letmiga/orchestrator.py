"""The orchestrator. SPEC §3: plain code that owns the order of the phases.

Phases so far: 1 Intake, 2 Parse (tables only; the Reader for documents comes later),
then the money gate, then phase 5 staging with the conservation check. SPEC §3 puts the
gate after phase 4; it moves there when phases 3 and 4 exist.
"""

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import intake, money_gate, normalize, staging


@dataclass
class RunResult:
    run_id: str
    status: str
    files: list[intake.Loaded]
    parse: normalize.ParseResult | None = None
    gate: money_gate.GateResult | None = None
    stop_reason: str | None = None
    staged: staging.StageResult | None = None
    conservation: staging.Conservation | None = None


def new_run_id(con: sqlite3.Connection) -> str:
    (n,) = con.execute("SELECT COUNT(*) FROM runs").fetchone()
    return f"run-{n + 1:04d}"


def stop(con: sqlite3.Connection, run_id: str, reason: str) -> None:
    with con:
        con.execute("UPDATE runs SET status = 'stopped', stop_reason = ? WHERE run_id = ?", (reason, run_id))


def run_folder(con: sqlite3.Connection, folder: Path, now: str,
               mapper: normalize.MapperFn | None = None) -> RunResult:
    """Process one handover folder. `now` is passed in (CLAUDE.md rule 17).

    Without a mapper the run stops after intake: it is never 'done' without the money gate."""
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
        # A run is never 'done' without the money gate (SPEC §7 Reconciliation).
        reason = "no mapper: tables not parsed, money gate not run"
        stop(con, run_id, reason)
        return RunResult(run_id, "stopped", files, stop_reason=reason)

    try:
        with con:  # SPEC §3 phase 2 writes field_map and norm_* together
            parsed = normalize.run(con, run_id, mapper)
    except Exception as e:
        stop(con, run_id, f"parse failed: {type(e).__name__}: {e}")
        raise

    # SPEC §7 Reconciliation: any difference stops the run and nothing is written after it.
    gate = money_gate.decide(*money_gate.load(con, run_id))
    with con:
        save_gate(con, run_id, gate)
    if not gate.passed:
        stop(con, run_id, gate.reason())
        return RunResult(run_id, "stopped", files, parsed, gate, gate.reason())

    # SPEC §3 phase 5: staging, then the conservation check. If it fails, the run is reverted.
    try:
        with con:
            staged = staging.build(con, run_id, gate.unconfirmed)
            cons = staging.conservation(con, run_id)
    except Exception as e:
        stop(con, run_id, f"staging failed: {type(e).__name__}: {e}")
        raise
    if not cons.ok:
        reason = f"conservation check failed: {cons.line()}, lost {len(cons.lost)} rows, " \
                 f"table mismatch {cons.table_mismatch}"
        with con:
            staging.clear(con, run_id)
            con.execute("UPDATE runs SET status = 'reverted', stop_reason = ? WHERE run_id = ?", (reason, run_id))
        return RunResult(run_id, "reverted", files, parsed, gate, reason, staged, cons)

    with con:
        con.execute("UPDATE runs SET status = 'done' WHERE run_id = ?", (run_id,))
    return RunResult(run_id, "done", files, parsed, gate, None, staged, cons)


def save_gate(con: sqlite3.Connection, run_id: str, g: money_gate.GateResult) -> None:
    bad = [p for p in g.points if p.difference_pence != 0]
    shown = bad[0] if bad else g.latest
    details = {
        "points": [{"as_of": p.as_of, "ledger_pence": p.ledger_pence, "bank_pence": p.bank_pence,
                    "difference_pence": p.difference_pence} for p in g.points],
        "blocked_by": g.blocked_by,
        "unconfirmed": g.unconfirmed,
        "ledger_period": g.ledger_period,
    }
    con.execute(
        """INSERT INTO money_gate (run_id, passed, verdict, coverage, as_of, ledger_pence, bank_pence,
                                   difference_pence, unconfirmed_count, unconfirmed_pence, details)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (run_id, int(g.passed), g.verdict, g.coverage,
         shown.as_of if shown else None, shown.ledger_pence if shown else None,
         shown.bank_pence if shown else None, shown.difference_pence if shown else None,
         len(g.unconfirmed), g.unconfirmed_pence, json.dumps(details)),
    )
