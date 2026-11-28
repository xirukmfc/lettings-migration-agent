"""Target sandbox. SPEC §9: a small separate service that plays the buyer's platform.

  POST /records       clean records          {"run_id", "table", "records": [ {...}, ... ]}
  POST /review-tasks  one task per flagged   {"run_id", "tasks": [ {"table", "record_id", "reason", "record"} ]}
  GET  /summary       what arrived, per run and table

It has its own storage (its own SQLite file). Receiving the same record twice keeps
one copy, so a handover that was cut off can be sent again. Standard library only.

  uv run letmiga sandbox --port 8765
"""

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    run_id TEXT NOT NULL, table_name TEXT NOT NULL, record_id TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (run_id, table_name, record_id));
CREATE TABLE IF NOT EXISTS review_tasks (
    run_id TEXT NOT NULL, table_name TEXT NOT NULL, record_id TEXT NOT NULL, reason TEXT NOT NULL,
    data TEXT NOT NULL, PRIMARY KEY (run_id, table_name, record_id));
"""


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

    def summary(self) -> tuple[int, dict]:
        with self.lock:
            out: dict = {}
            for run_id, table, n in self.con.execute(
                    "SELECT run_id, table_name, COUNT(*) FROM records GROUP BY 1, 2 ORDER BY 1, 2"):
                out.setdefault(run_id, {"records": {}, "review_tasks": 0})["records"][table] = n
            for run_id, n in self.con.execute("SELECT run_id, COUNT(*) FROM review_tasks GROUP BY 1"):
                out.setdefault(run_id, {"records": {}, "review_tasks": 0})["review_tasks"] = n
        return 200, {"runs": out}

    def handle(self, method: str, path: str, body: dict | None) -> tuple[int, dict]:
        if method == "POST" and path == "/records":
            return self.post_records(body or {})
        if method == "POST" and path == "/review-tasks":
            return self.post_review_tasks(body or {})
        if method == "GET" and path == "/summary":
            return self.summary()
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
            self._send(*store.handle("GET", self.path.split("?")[0], None))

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


def serve(port: int, db_path: Path) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(Store(db_path)))
    return server
