"""Phase 6, Handover. SPEC §3: stg_* where clean -> target sandbox; flagged -> review tasks.

SPEC §8 guardrail: the handover is the one irreversible action. It is blocked unless
reconciliation passed, the conservation check passed and the kill switch is off. The
guard is a plain function (rule 14); the orchestrator calls it right before sending.
"""

import json
import re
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
        except urllib.error.HTTPError as e:   # a refusal carries its reasons (which records moved): keep them
            try:
                return e.code, json.loads(e.read() or b"{}")
            except (ValueError, OSError):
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
    created: int = 0     # SPEC §9: new records of ours
    linked: int = 0      # records that were already ours
    filled: int = 0      # empty fields of ours that the import filled
    ids: dict = field(default_factory=dict)   # (table, source id) -> our ID given by this import


# --- SPEC §9 Our existing data: what goes into our data, and how -------------------------

OURS = ("landlords", "tenants", "properties")        # in this order: a property needs its landlord
OUR_FIELDS = {
    "landlords": ("kind", "full_name", "company_number", "email", "phone", "postcode", "bank"),
    "tenants": ("full_name", "email", "phone"),
    "properties": ("landlord_id", "unit", "building_no", "street", "town", "postcode", "uprn", "epc_valid_until"),
}


def unread_guard(con: sqlite3.Connection, run_id: str) -> list[str]:
    """SPEC §8 (added 2026-11-29): a table file not read blocks the import until a person decides
    to import without it (its case then leaves 'flagged'). Held, or not decided yet: blocked."""
    return [f"{rid} was not read: a person must decide first (To review)" for rid, in con.execute(
        "SELECT r.record_id FROM cases c JOIN case_records r USING (run_id, case_id) "
        "WHERE c.run_id = ? AND c.case_type = 'table_not_read' AND c.status = 'flagged' ORDER BY 1", (run_id,))]


def our_guard(con: sqlite3.Connection, run_id: str) -> list[str]:
    """SPEC §9 import guard: one record of ours may be the target of only one incoming record
    of a table; a shared office email matching everyone is a wrong match, not a merge."""
    return [f"{n} records of {t} link to our {oid}" for t, oid, n in con.execute(
        "SELECT source_table, our_id, COUNT(*) FROM our_links WHERE run_id = ? GROUP BY 1, 2 HAVING COUNT(*) > 1 "
        "ORDER BY 1, 2", (run_id,))]


def _bank(v):
    """Our data keeps bank details as 'sort code account'; the export gives the digits."""
    d = "".join(ch for ch in str(v or "") if ch.isdigit())
    return f"{d[0:2]}-{d[2:4]}-{d[4:6]} {d[6:]}" if len(d) == 14 else (d or None)


def _ours_record(table: str, r: dict) -> dict:
    rec = dict(r)
    if table == "landlords":
        rec["bank"] = _bank(rec.pop("bank_key", None))
    return {k: rec[k] for k in OUR_FIELDS[table] if rec.get(k) not in (None, "")}


def _ours_call(target: Target, run_id: str, table: str, at: str, ops: list[dict]) -> dict:
    status, data = target.send("POST", "/ours/import", {"run_id": run_id, "table": table, "at": at, "ops": ops})
    if status == 409:
        moved = [f"{x['our_id']} (version {x['checked']} -> {x['now']})" for x in data.get("stale", [])]
        raise HandoverFailed(f"our {table} changed since the run checked them: "
                             + ", ".join(moved + [f"{m} is gone" for m in data.get("missing", [])])
                             + "; nothing was written; run the folder again")
    if status != 200:
        raise HandoverFailed(f"target refused our {table}: HTTP {status} {data.get('error', '')}")
    return data


def _repoint(table: str, r: dict, ids: dict[tuple[str, str], str]) -> dict:
    """References to landlords, tenants and properties become our IDs. One whose record is not
    ours yet (flagged, waiting for a person) is marked pending, never left to look like ours."""
    out = dict(r)
    for (src, fld), to in schema.REFERENCES.items():
        if src == table and to in OURS and out.get(fld):
            out[fld] = ids.get((to, out[fld])) or f"pending:{to}:{out[fld]}"
    return out


RULE_REF = re.compile(r"SPEC §[\d.]+(?: [^:;]+)?: ")


def for_person(reason: str) -> str:
    """A review task's reason as the person in the target reads it: the problem, the evidence and
    the recommendation, without the SPEC rule names (those stay in the journal and the cases)."""
    return RULE_REF.sub("", reason)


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
                tasks.append({"table": table, "record_id": rec["id"], "reason": for_person(r[-1] or "flagged"),
                              "record": rec})
    # a document nobody could read goes to a person too (it is not a record, so not staged)
    for name, reason in con.execute(
            """SELECT r.record_id, p.rule_applied FROM cases c
               JOIN case_records r ON r.run_id = c.run_id AND r.case_id = c.case_id
               LEFT JOIN proposals p ON p.run_id = c.run_id AND p.case_id = c.case_id AND p.outcome = 'flagged'
               WHERE c.run_id = ? AND c.status = 'flagged' AND r.table_name = 'documents'""", (run_id,)):
        tasks.append({"table": "documents", "record_id": name, "reason": for_person(reason or "document not read"),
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


def send(con: sqlite3.Connection, run_id: str, target: Target, cancelled: Callable[[], bool], at: str,
         only: set[tuple[str, str]] | None = None, replace: frozenset = frozenset(),
         close: list[tuple[str, str]] | None = None) -> Sent:
    """Send everything; stop between calls if the kill switch is pressed. Sending again is safe:
    our data gives the same ID to a record sent twice, and the sandbox keeps one copy of the rest.

    SPEC §9: landlords, tenants and properties go into our data: a linked record fills only the
    empty fields of ours (checked against the version the run saw), a new one gets our ID, and a
    flagged one that is linked is still checked. Every other table goes with its references
    re-pointed to our IDs; review tasks carry our ID when the record is ours.

    SPEC §13 To review, import of decisions: `only` limits the send to the records the decisions
    touched (already imported records are not sent again); `replace` holds the records whose
    values a person chose over ours (the one way a filled field of ours is overwritten); `close`
    names the review tasks the decisions settled."""
    records, tasks = payload(con, run_id)
    out = Sent()
    links = {(t, s): (o, v) for t, s, o, v in con.execute(
        "SELECT source_table, source_id, our_id, version FROM our_links WHERE run_id = ?", (run_id,))}
    ids = {k: o for k, (o, _) in links.items()}
    ids.update({(t, s): o for t, s, o in con.execute(
        "SELECT source_table, source_id, our_id FROM import_ids WHERE run_id = ?", (run_id,))})
    if only is not None:
        links = {k: v for k, v in links.items() if k in only}
        records = {t: [r for r in recs if (t, r["id"]) in only] for t, recs in records.items()}
        tasks = []
    # Before any write: every record of ours the run linked must still be as the run saw it.
    for table in OURS:
        checks = [{"op": "check", "our_id": o, "version": v} for (t, _), (o, v) in sorted(links.items()) if t == table]
        if checks:
            _ours_call(target, run_id, table, at, checks)
    for table in OURS:
        if cancelled():
            raise HandoverFailed("kill switch pressed during handover")
        clean = records.pop(table, [])
        sent = {r["id"] for r in clean}
        ops = []
        for r in clean:
            rec = _ours_record(table, _repoint(table, r, ids))
            if (table, r["id"]) in links:
                oid, v = links[(table, r["id"])]
                ops.append({"op": "update" if (table, r["id"]) in replace else "fill", "our_id": oid, "version": v,
                            "fields": rec} | ({"decided_by": "person"} if (table, r["id"]) in replace else {}))
            else:
                ops.append({"op": "create", "source_id": r["id"], "record": rec})
        ops += [{"op": "check", "our_id": o, "version": v} for (t, s), (o, v) in sorted(links.items())
                if t == table and s not in sent]
        if not ops:
            continue
        data = _ours_call(target, run_id, table, at, ops)
        ids.update({(table, s): o for s, o in data.get("created", {}).items()})
        out.ids.update({(table, s): o for s, o in data.get("created", {}).items()})
        out.records[table] = len(clean)
        out.created += len(data.get("created", {}))
        out.linked += sum(1 for o in ops if o["op"] != "create")
        out.filled += sum(len(f) for f in data.get("filled", {}).values())
    records = {t: [_repoint(t, r, ids) for r in recs] for t, recs in records.items()}
    records["opening_balances"] = [b | ({"client_id": ids.get(("landlords", b["client_id"]))
                                         or f"pending:landlords:{b['client_id']}"} if b.get("client_id") else {})
                                   for b in opening_balances(con, run_id)]
    tasks = [t | {"record": (_repoint(t["table"], t["record"], ids) if t["table"] in schema.TABLES else t["record"])
                  | ({"our_id": ids[(t["table"], t["record_id"])]} if (t["table"], t["record_id"]) in ids else {})}
             for t in tasks]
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
    if close:
        status, data = target.send("POST", "/review-tasks/close", {"run_id": run_id, "items": [
            {"table": t, "record_id": r} for t, r in close]})
        if status != 200:
            raise HandoverFailed(f"target refused to close review tasks: HTTP {status} {data.get('error', '')}")
    return out
