"""The run screen. SPEC §13: one page, no frontend framework; it only shows what is in the
database. SPEC §8 live monitoring: phase, open and closed cases, tool calls, decisions,
tokens and cost so far; the Stop button is the kill switch.

  uv run letmiga ui        then open http://127.0.0.1:8700

Read requests open the database read-only. The two actions (kill switch, revert) need a
custom header, so another web page cannot fire them from a browser. Bound to 127.0.0.1.
"""

import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from . import schema, staging
from .killswitch import KillSwitch

PAGE = Path(__file__).parent / "ui_page.html"
ACTION_HEADER = "X-Letmiga-Action"
PHASES = ["intake", "parse", "reading documents", "checks", "the money gate", "decisions", "staging", "handover"]


def read_only(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def rows(con, sql: str, args=()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, args)]


def one(con, sql: str, args=()) -> dict | None:
    r = con.execute(sql, args).fetchone()
    return dict(r) if r else None


# --- what the page asks for -------------------------------------------------------------

def runs(con) -> list[dict]:
    return rows(con, "SELECT run_id, source_folder, started_at, status, phase, stop_reason FROM runs "
                     "ORDER BY run_id DESC")


def run_state(con, run_id: str) -> dict | None:
    run = one(con, "SELECT * FROM runs WHERE run_id = ?", (run_id,))
    if run is None:
        return None
    files = rows(con, "SELECT file_id, name, kind, row_count FROM raw_files WHERE run_id = ? ORDER BY file_id",
                 (run_id,))
    cases = dict(con.execute("SELECT status, COUNT(*) FROM cases WHERE run_id = ? GROUP BY 1", (run_id,)).fetchall())
    calls = rows(con, "SELECT call_id, role, provider, model, steps, prompt_tokens, completion_tokens, cost_nanos, "
                      "ok, error, tool_calls, trace FROM llm_calls WHERE run_id = ? ORDER BY call_id", (run_id,))
    for c in calls:
        c["tool_calls"] = json.loads(c["tool_calls"] or "[]")
    gate = one(con, "SELECT * FROM money_gate WHERE run_id = ?", (run_id,))
    if gate:
        gate["details"] = json.loads(gate["details"])
    staged = {}
    for t in schema.TABLES:
        for status, n in con.execute(f"SELECT review_status, COUNT(*) FROM stg_{t} WHERE run_id = ? GROUP BY 1",
                                     (run_id,)):
            staged.setdefault(t, {})[status] = n
    conservation = None
    if staged:
        c = staging.conservation(con, run_id)
        conservation = {"in": c.records_in, "moved": c.moved, "merged": c.merged, "flagged": c.flagged,
                        "rejected": c.rejected, "ok": c.ok}
    facts = one(con, "SELECT SUM(is_instruction = 0) AS facts, SUM(is_instruction = 1) AS attempts, "
                     "SUM(status = 'current' AND is_instruction = 0) AS linked FROM facts WHERE run_id = ?",
                (run_id,))
    attempts = rows(con, "SELECT x.claim_text AS asks, x.quote, f.name AS file FROM facts x JOIN raw_files f "
                         "ON f.run_id = x.run_id AND f.file_id = x.source_file WHERE x.run_id = ? AND x.is_instruction = 1 "
                         "ORDER BY x.fact_id", (run_id,))
    return {
        "run": run, "phases": PHASES, "files": files, "cases": cases,
        "decisions": dict(con.execute("SELECT op, COUNT(*) FROM journal WHERE run_id = ? GROUP BY 1",
                                      (run_id,)).fetchall()),
        "calls": calls,
        "cost_nanos": sum(c["cost_nanos"] for c in calls),
        "tokens": sum(c["prompt_tokens"] + c["completion_tokens"] for c in calls),
        "gate": gate, "staged": staged, "conservation": conservation,
        "handover": one(con, "SELECT * FROM handovers WHERE run_id = ?", (run_id,)),
        "facts": facts, "attempts": attempts,
        "verification": _verification(con, run_id),
    }


def _verification(con, run_id: str) -> dict | None:
    v = one(con, "SELECT * FROM verifications WHERE run_id = ?", (run_id,))
    if v:
        for k in ("checked", "issues", "reverted"):
            v[k] = json.loads(v[k])
    return v


def case_list(con, run_id: str) -> list[dict]:
    out = rows(con, """SELECT c.case_id, c.case_type, c.status,
                              p.agent, p.model, p.action, p.rule_applied, p.outcome
                       FROM cases c LEFT JOIN proposals p ON p.run_id = c.run_id AND p.case_id = c.case_id
                       WHERE c.run_id = ? ORDER BY c.case_id""", (run_id,))
    recs: dict[str, list[str]] = {}
    for cid, t, rid in con.execute("SELECT case_id, table_name, record_id FROM case_records WHERE run_id = ? "
                                   "ORDER BY case_id, table_name, record_id", (run_id,)):
        recs.setdefault(cid, []).append(f"{t}:{rid}")
    for c in out:
        c["records"] = recs.get(c["case_id"], [])
    return out


def record_view(con, run_id: str, table: str, rid: str) -> dict:
    """Before (as exported, normalised) and after (as staged), side by side."""
    fields = ["id"] + [f for f in schema.TABLES[table] if f != "id"]
    before = one(con, f"SELECT {', '.join(fields)}, source_file, source_row FROM norm_{table} "
                      f"WHERE run_id = ? AND id = ?", (run_id, rid))
    after = one(con, f"SELECT {', '.join(fields)}, review_status, review_reason FROM stg_{table} "
                     f"WHERE run_id = ? AND id = ?", (run_id, rid))
    mapped = one(con, "SELECT target_id FROM id_map WHERE run_id = ? AND source_table = ? AND source_id = ?",
                 (run_id, table, rid))
    source = None
    if before:
        f = one(con, "SELECT name FROM raw_files WHERE run_id = ? AND file_id = ?", (run_id, before["source_file"]))
        source = f"{f['name'] if f else before['source_file']}, row {before['source_row']}"
    return {"ref": f"{table}:{rid}", "fields": fields, "types": schema.TABLES[table], "before": before, "after": after,
            "target_id": mapped["target_id"] if mapped else None, "source": source}


def case_detail(con, run_id: str, case_id: str) -> dict | None:
    case = one(con, "SELECT * FROM cases WHERE run_id = ? AND case_id = ?", (run_id, case_id))
    if case is None:
        return None
    records = [record_view(con, run_id, t, rid) for t, rid in con.execute(
        "SELECT table_name, record_id FROM case_records WHERE run_id = ? AND case_id = ? ORDER BY table_name, record_id",
        (run_id, case_id)) if t in schema.TABLES]
    evidence = rows(con, "SELECT evidence_id, kind, ref, summary FROM evidence WHERE run_id = ? AND case_id = ? "
                         "ORDER BY evidence_id", (run_id, case_id))
    for e in evidence:  # a fact's source: which document, which words
        if e["kind"] == "fact":
            fid = e["ref"].split(":", 1)[1]
            f = one(con, "SELECT x.quote, r.name FROM facts x JOIN raw_files r ON r.run_id = x.run_id "
                         "AND r.file_id = x.source_file WHERE x.run_id = ? AND x.fact_id = ?", (run_id, fid))
            if f:
                e["source"] = f"{f['name']}: “{f['quote']}”"
    proposals = rows(con, "SELECT * FROM proposals WHERE run_id = ? AND case_id = ? ORDER BY proposal_id",
                     (run_id, case_id))
    for p in proposals:
        p["payload"] = json.loads(p["payload"] or "{}")
    changes = rows(con, "SELECT change_id, op, target_table, target_id, field, old_value, new_value, decided_by, rule, at "
                        "FROM journal WHERE run_id = ? AND case_id = ? ORDER BY change_id", (run_id, case_id))
    return {"case": case, "records": records, "evidence": evidence, "proposals": proposals, "changes": changes}


# --- HTTP -------------------------------------------------------------------------------

def make_handler(db_path: Path, revert_now):
    switch = KillSwitch(db_path.parent)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False, default=str).encode(), "application/json")

        def do_GET(self):
            try:
                self._get()
            except Exception as e:  # say what broke instead of an empty reply
                self._json(500, {"error": f"{type(e).__name__}: {e}"})

        def _get(self):
            path = unquote(self.path.split("?")[0])
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if not db_path.exists():
                return self._json(200, {"runs": [], "kill": switch.is_on()}) if path == "/api/runs" \
                    else self._json(404, {"error": "no run database yet"})
            con = read_only(db_path)
            try:
                parts = [p for p in path.split("/") if p]
                if parts == ["api", "runs"]:
                    return self._json(200, {"runs": runs(con), "kill": switch.is_on()})
                if len(parts) == 3 and parts[:2] == ["api", "run"]:
                    s = run_state(con, parts[2])
                    return self._json(200, s | {"kill": switch.is_on()}) if s else self._json(404, {"error": "no such run"})
                if len(parts) == 4 and parts[:2] == ["api", "run"] and parts[3] == "cases":
                    return self._json(200, {"cases": case_list(con, parts[2])})
                if len(parts) == 5 and parts[:2] == ["api", "run"] and parts[3] == "case":
                    d = case_detail(con, parts[2], parts[4])
                    return self._json(200, d) if d else self._json(404, {"error": "no such case"})
                return self._json(404, {"error": f"no page {path}"})
            finally:
                con.close()

        def do_POST(self):
            if self.headers.get(ACTION_HEADER) != "1":
                return self._json(403, {"error": "actions need the run screen"})
            parts = [p for p in unquote(self.path.split("?")[0]).split("/") if p]
            if parts == ["api", "kill"]:
                switch.on("pressed on the run screen")
                return self._json(200, {"kill": True})
            if parts == ["api", "kill", "off"]:
                switch.off()
                return self._json(200, {"kill": False})
            if len(parts) == 4 and parts[:2] == ["api", "run"] and parts[3] == "revert":
                from . import db
                from .revert import RevertRefused, revert_run
                try:
                    r = revert_run(db.connect(db_path), parts[2], revert_now())
                except RevertRefused as e:
                    return self._json(409, {"error": str(e)})
                return self._json(200, {"reverted": r.run_id, "changes_removed": r.changes_removed,
                                        "cases_reverted": r.cases_reverted})
            return self._json(404, {"error": "no such action"})

        def log_message(self, fmt, *args):
            pass

    return Handler


def serve(port: int, db_path: Path, revert_now) -> ThreadingHTTPServer:
    if Path(db_path).exists():  # an older database gets the new columns once; then reads are read-only
        from . import db
        db.connect(db_path).close()
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(Path(db_path), revert_now))
