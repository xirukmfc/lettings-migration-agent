"""Phase 6, Handover. SPEC §3: stg_* where clean -> target sandbox; flagged -> review tasks.

SPEC §8 guardrail: the handover is the one irreversible action. It is blocked unless
reconciliation passed, the conservation check passed and the kill switch is off. The
guard is a plain function (rule 14); the orchestrator calls it right before sending.
"""

import json
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

from . import schema

BATCH = 500

# (method, path, body) -> (status, data)
Send = Callable[[str, str, dict | None], tuple[int, dict]]


class HandoverFailed(Exception):
    pass


@dataclass
class Target:
    """Where the handover goes. `send` is HTTP to the sandbox, or a direct call in tests."""
    name: str
    send: Send


def http_target(url: str, timeout: float = 30) -> Target:
    base = url.rstrip("/")

    def send(method: str, path: str, body: dict | None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise HandoverFailed(f"target {base} unreachable ({type(e).__name__}); "
                                 f"start it with: uv run letmiga sandbox") from e

    return Target(base, send)


def local_target(store) -> Target:
    """The sandbox store called in-process: for tests and the evaluation script."""
    return Target("local sandbox", lambda method, path, body: store.handle(method, path, body))


# --- SPEC §8 guard ----------------------------------------------------------------------

def guard(gate_passed: bool, conservation_ok: bool, killed: bool) -> list[str]:
    """Why the handover may not happen now; empty when it may."""
    why = []
    if not gate_passed:
        why.append("reconciliation did not pass")
    if not conservation_ok:
        why.append("conservation check did not pass")
    if killed:
        why.append("kill switch is on")
    return why


# --- what is sent -----------------------------------------------------------------------

@dataclass
class Sent:
    records: dict[str, int] = field(default_factory=dict)
    tasks: int = 0


def payload(con: sqlite3.Connection, run_id: str) -> tuple[dict[str, list[dict]], list[dict]]:
    """Clean records per table, and one review task per flagged record with its reason."""
    records: dict[str, list[dict]] = {}
    tasks: list[dict] = []
    for table, fields in schema.TABLES.items():
        cols = list(fields)
        for r in con.execute(f"SELECT {', '.join(cols)}, review_status, review_reason FROM stg_{table} "
                             f"WHERE run_id = ? ORDER BY id", (run_id,)):
            rec = dict(zip(cols, r[:len(cols)]))
            if r[-2] == "clean":
                records.setdefault(table, []).append(rec)
            else:
                tasks.append({"table": table, "record_id": rec["id"], "reason": r[-1] or "flagged", "record": rec})
    # a document nobody could read goes to a person too (it is not a record, so not staged)
    for name, reason in con.execute(
            """SELECT r.record_id, p.rule_applied FROM cases c
               JOIN case_records r ON r.run_id = c.run_id AND r.case_id = c.case_id
               LEFT JOIN proposals p ON p.run_id = c.run_id AND p.case_id = c.case_id AND p.outcome = 'flagged'
               WHERE c.run_id = ? AND c.status = 'flagged' AND r.table_name = 'documents'""", (run_id,)):
        tasks.append({"table": "documents", "record_id": name, "reason": reason or "document not read",
                      "record": {"document": name}})
    return records, tasks


def opening_balances(con: sqlite3.Connection, run_id: str) -> list[dict]:
    """SPEC §9 (added 2026-11-28): what the buyer owes each client on day one, from the staged
    ledger (so merged landlords are already one) up to the statement date: per landlord, per
    deposit held by the agent, and any unallocated money."""
    import json as _json
    from .checks import client_ledgers
    g = con.execute("SELECT details FROM money_gate WHERE run_id = ?", (run_id,)).fetchone()
    as_of = (_json.loads(g[0]).get("three_way") or {}).get("as_of") if g else None
    rows = [dict(r) for r in con.execute("SELECT * FROM stg_ledger WHERE run_id = ?", (run_id,))]
    landlords, deposits, unallocated = client_ledgers(rows, as_of)
    out = [{"id": f"landlord:{k}", "kind": "landlord", "client_id": k, "balance_pence": v, "as_of": as_of}
           for k, v in sorted(landlords.items())]
    out += [{"id": f"deposit:{k}", "kind": "deposit", "tenancy_id": k, "balance_pence": v, "as_of": as_of}
            for k, v in sorted(deposits.items()) if v]
    if unallocated:
        out.append({"id": "unallocated", "kind": "unallocated", "balance_pence": unallocated, "as_of": as_of})
    return out


def send(con: sqlite3.Connection, run_id: str, target: Target, cancelled: Callable[[], bool]) -> Sent:
    """Send everything; stop between batches if the kill switch is pressed. Sending again is
    safe: the sandbox keeps one copy of each record."""
    records, tasks = payload(con, run_id)
    records["opening_balances"] = opening_balances(con, run_id)
    out = Sent()
    for table, recs in records.items():
        for i in range(0, len(recs), BATCH):
            if cancelled():
                raise HandoverFailed("kill switch pressed during handover")
            status, data = target.send("POST", "/records", {"run_id": run_id, "table": table,
                                                             "records": recs[i:i + BATCH]})
            if status != 200:
                raise HandoverFailed(f"target refused records of {table}: HTTP {status} {data.get('error', '')}")
            out.records[table] = out.records.get(table, 0) + len(recs[i:i + BATCH])
    for i in range(0, len(tasks), BATCH):
        if cancelled():
            raise HandoverFailed("kill switch pressed during handover")
        status, data = target.send("POST", "/review-tasks", {"run_id": run_id, "tasks": tasks[i:i + BATCH]})
        if status != 200:
            raise HandoverFailed(f"target refused review tasks: HTTP {status} {data.get('error', '')}")
        out.tasks += len(tasks[i:i + BATCH])
    return out
