"""Rollback of a run. SPEC §4: rollback of a run = delete journal rows for that run_id and
rebuild staging. SPEC §16: rollback is per run, never to a date.

A run whose records were already handed over cannot be rolled back here: the handover
is the irreversible action (SPEC §8). Raw, norm, facts and cases stay as evidence; the
cases whose changes were undone are marked `reverted`.
"""

import json
import sqlite3
from dataclasses import dataclass

from . import staging


class RevertRefused(Exception):
    pass


@dataclass
class Reverted:
    run_id: str
    changes_removed: int
    cases_reverted: int


def revert_run(con: sqlite3.Connection, run_id: str, now: str) -> Reverted:
    run = con.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if run is None:
        raise RevertRefused(f"no run {run_id}")
    if run["status"] == "running":
        raise RevertRefused(f"{run_id} is still running: press the kill switch first")
    if run["status"] == "reverted":
        raise RevertRefused(f"{run_id} is already reverted")
    sent = con.execute("SELECT 1 FROM handovers WHERE run_id = ? AND status IN ('sent', 'failed')",
                       (run_id,)).fetchone()
    if sent:
        raise RevertRefused(f"{run_id} was handed over to the target: that cannot be undone here")

    with con:  # one transaction: all of it, or nothing
        (n,) = con.execute("SELECT COUNT(*) FROM journal WHERE run_id = ?", (run_id,)).fetchone()
        cases = con.execute("UPDATE cases SET status = 'reverted' WHERE run_id = ? AND status = 'applied'",
                            (run_id,)).rowcount
        con.execute("UPDATE proposals SET outcome = 'reverted' WHERE run_id = ? AND outcome = 'applied'", (run_id,))
        con.execute("DELETE FROM journal WHERE run_id = ?", (run_id,))
        staged = con.execute("SELECT COUNT(*) FROM stg_landlords WHERE run_id = ?", (run_id,)).fetchone()[0]
        if staged:  # rebuild: staging is norm_* plus a now empty journal
            gate = con.execute("SELECT details FROM money_gate WHERE run_id = ?", (run_id,)).fetchone()
            unconfirmed = json.loads(gate["details"]).get("unconfirmed", []) if gate else []
            staging.build(con, run_id, unconfirmed)
        con.execute("UPDATE runs SET status = 'reverted', stop_reason = ? WHERE run_id = ?",
                    (f"reverted at {now}: {n} journal changes removed", run_id))
    return Reverted(run_id, n, cases)
