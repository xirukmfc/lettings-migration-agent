"""Target sandbox. SPEC §9: a small separate service that plays the buyer's platform.

  POST /records       clean records          {"run_id", "table", "records": [ {...}, ... ]}
  POST /review-tasks  one task per flagged   {"run_id", "tasks": [ {"table", "record_id", "reason", "record"} ]}
  GET  /summary       what arrived, per run and table; how many records of ours
  POST /ours/lookup   {"table", "keys": {"email": [...], "phone": [...], ...}} -> only our records
                      that hold one of those keys, with version and updated_at, and which key hit
                      which of ours. At most 500 values per call. Read-only. (SPEC §9 Our existing data)
  GET  /ours?table=landlords[&field=email&value=x]
                      our data whole, read-only: for debugging and tests, never used by a run

It has its own storage (its own SQLite file). Receiving the same record twice keeps
one copy, so a handover that was cut off can be sent again. Standard library only.

  uv run letmiga sandbox --port 8765 [--ours generated/ours.json]
"""

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from . import keys

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    run_id TEXT NOT NULL, table_name TEXT NOT NULL, record_id TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (run_id, table_name, record_id));
CREATE TABLE IF NOT EXISTS review_tasks (
    run_id TEXT NOT NULL, table_name TEXT NOT NULL, record_id TEXT NOT NULL, reason TEXT NOT NULL,
    data TEXT NOT NULL, PRIMARY KEY (run_id, table_name, record_id));
CREATE TABLE IF NOT EXISTS ours (
    table_name TEXT NOT NULL, our_id TEXT NOT NULL, data TEXT NOT NULL,
    version INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (table_name, our_id));
CREATE TABLE IF NOT EXISTS our_keys (
    table_name TEXT NOT NULL, key_type TEXT NOT NULL, key_value TEXT NOT NULL, our_id TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS our_keys_lookup ON our_keys (table_name, key_type, key_value);
"""
MAX_LOOKUP = 500      # values per lookup call
MAX_HITS = 50         # our records returned per value; more means the value names no one
OUR_TABLES = ("landlords", "properties", "tenants")


class Store:
    """The sandbox's own storage and the logic of its three endpoints."""

    def __init__(self, path: Path | str = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(path, check_same_thread=False)
        self.con.executescript(SCHEMA)
        self.lock = threading.Lock()

    def post_records(self, body: dict) -> tuple[int, dict]:
        run_id, table, records = body.get("run_id"), body.get("table"), body.get("records")
        if not isinstance(run_id, str) or not isinstance(table, str) or not isinstance(records, list):
            return 400, {"error": "need run_id, table and a list of records"}
        if any(not isinstance(r, dict) or not r.get("id") for r in records):
            return 400, {"error": "every record needs an id"}
        with self.lock, self.con:
            self.con.executemany(
                "INSERT OR REPLACE INTO records (run_id, table_name, record_id, data) VALUES (?, ?, ?, ?)",
                [(run_id, table, str(r["id"]), json.dumps(r, ensure_ascii=False)) for r in records])
        return 200, {"accepted": len(records)}

    def post_review_tasks(self, body: dict) -> tuple[int, dict]:
        run_id, tasks = body.get("run_id"), body.get("tasks")
        if not isinstance(run_id, str) or not isinstance(tasks, list):
            return 400, {"error": "need run_id and a list of tasks"}
        for t in tasks:
            if not isinstance(t, dict) or not all(isinstance(t.get(k), str) and t.get(k)
                                                  for k in ("table", "record_id", "reason")):
                return 400, {"error": "every task needs table, record_id and reason"}
        with self.lock, self.con:
            self.con.executemany(
                "INSERT OR REPLACE INTO review_tasks (run_id, table_name, record_id, reason, data) "
                "VALUES (?, ?, ?, ?, ?)",
                [(run_id, t["table"], t["record_id"], t["reason"], json.dumps(t.get("record") or {}, ensure_ascii=False))
                 for t in tasks])
        return 200, {"accepted": len(tasks)}

    def load_ours(self, data: dict) -> dict:
        """Replace our existing data with `data` ({table: [record]}); every record starts at version 1."""
        rows = []
        for table, records in data.items():
            if table not in OUR_TABLES:
                raise ValueError(f"our data has no table {table}")
            for r in records:
                if not r.get("id") or not r.get("updated_at"):
                    raise ValueError(f"every record of ours needs an id and updated_at: {r}")
                rows.append((table, str(r["id"]), json.dumps(r, ensure_ascii=False), 1, str(r["updated_at"])))
        key_rows = [(table, str(r["id"]), kind, v) for table, records in data.items() for r in records
                    for kind, v in keys.our_keys(table, r)]
        with self.lock, self.con:
            self.con.execute("DELETE FROM ours")
            self.con.execute("DELETE FROM our_keys")
            self.con.executemany("INSERT INTO ours (table_name, our_id, data, version, updated_at) "
                                 "VALUES (?, ?, ?, ?, ?)", rows)
            self.con.executemany("INSERT INTO our_keys (table_name, our_id, key_type, key_value) "
                                 "VALUES (?, ?, ?, ?)", key_rows)
        return {t: sum(1 for r in rows if r[0] == t) for t in OUR_TABLES}

    def lookup_ours(self, body: dict) -> tuple[int, dict]:
        """Only our records that hold one of the asked keys (canonical forms, see keys.OUR_KEYS)."""
        table, asked = body.get("table"), body.get("keys")
        if table not in OUR_TABLES or not isinstance(asked, dict):
            return 400, {"error": f"need table (one of {', '.join(OUR_TABLES)}) and keys"}
        if any(k not in keys.OUR_KEYS[table] or not isinstance(v, list) for k, v in asked.items()):
            return 400, {"error": f"{table} is looked up by {', '.join(keys.OUR_KEYS[table])} (lists of values)"}
        if sum(len(v) for v in asked.values()) > MAX_LOOKUP:
            return 400, {"error": f"at most {MAX_LOOKUP} values per call"}
        hits: dict[str, dict[str, list[str]]] = {}
        too_many: list[str] = []
        ids: set[str] = set()
        with self.lock:
            for kind, values in asked.items():
                for v in values:
                    found = [i for (i,) in self.con.execute(
                        "SELECT DISTINCT our_id FROM our_keys WHERE table_name = ? AND key_type = ? AND key_value = ? "
                        "ORDER BY our_id LIMIT ?", (table, kind, str(v), MAX_HITS + 1))]
                    if len(found) > MAX_HITS:
                        too_many.append(f"{kind}={v}")
                        continue
                    if found:
                        hits.setdefault(kind, {})[str(v)] = found
                        ids.update(found)
            recs = []
            for our_id in sorted(ids):
                data, version, updated_at = self.con.execute(
                    "SELECT data, version, updated_at FROM ours WHERE table_name = ? AND our_id = ?",
                    (table, our_id)).fetchone()
                recs.append(json.loads(data) | {"id": our_id, "version": version, "updated_at": updated_at})
        return 200, {"table": table, "records": recs, "hits": hits, "too_many": too_many}

    def get_ours(self, query: dict) -> tuple[int, dict]:
        table, fld, value = query.get("table"), query.get("field"), query.get("value")
        if table not in OUR_TABLES:
            return 400, {"error": f"table must be one of {', '.join(OUR_TABLES)}"}
        if (fld is None) != (value is None):
            return 400, {"error": "give field and value together"}
        with self.lock:
            rows = self.con.execute("SELECT our_id, data, version, updated_at FROM ours WHERE table_name = ? "
                                    "ORDER BY our_id", (table,)).fetchall()
        out = []
        for our_id, data, version, updated_at in rows:
            r = json.loads(data)
            if fld is not None and str(r.get(fld) or "").strip().lower() != value.strip().lower():
                continue
            out.append(r | {"id": our_id, "version": version, "updated_at": updated_at})
        return 200, {"table": table, "records": out}

    def summary(self) -> tuple[int, dict]:
        with self.lock:
            out: dict = {}
            for run_id, table, n in self.con.execute(
                    "SELECT run_id, table_name, COUNT(*) FROM records GROUP BY 1, 2 ORDER BY 1, 2"):
                out.setdefault(run_id, {"records": {}, "review_tasks": 0})["records"][table] = n
            for run_id, n in self.con.execute("SELECT run_id, COUNT(*) FROM review_tasks GROUP BY 1"):
                out.setdefault(run_id, {"records": {}, "review_tasks": 0})["review_tasks"] = n
            ours = dict(self.con.execute("SELECT table_name, COUNT(*) FROM ours GROUP BY 1").fetchall())
        return 200, {"runs": out} | ({"ours": ours} if ours else {})

    def handle(self, method: str, path: str, body: dict | None, query: dict | None = None) -> tuple[int, dict]:
        if "?" in path:  # an in-process caller passes the query in the path, as HTTP does
            path, qs = path.split("?", 1)
            query = {k: v[0] for k, v in parse_qs(qs).items()} | (query or {})
        if method == "POST" and path == "/records":
            return self.post_records(body or {})
        if method == "POST" and path == "/ours/lookup":
            return self.lookup_ours(body or {})
        if method == "POST" and path == "/review-tasks":
            return self.post_review_tasks(body or {})
        if method == "GET" and path == "/summary":
            return self.summary()
        if method == "GET" and path == "/ours":
            return self.get_ours(query or {})
        return 404, {"error": f"no {method} {path}"}


def make_handler(store: Store):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, data: dict) -> None:
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path, _, qs = self.path.partition("?")
            self._send(*store.handle("GET", path, None, {k: v[0] for k, v in parse_qs(qs).items()}))

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "body must be JSON"})
            self._send(*store.handle("POST", self.path.split("?")[0], body))

        def log_message(self, fmt, *args):  # quiet: the run screen shows what matters
            pass

    return Handler


def serve(port: int, db_path: Path, ours: dict | None = None) -> ThreadingHTTPServer:
    store = Store(db_path)
    if ours is not None:
        store.load_ours(ours)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(store))
    return server
