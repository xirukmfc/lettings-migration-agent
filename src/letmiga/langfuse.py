"""LangFuse tracing. SPEC §13: LangFuse if keys are set, and always a local JSON trace in
traces/ (llm.py writes that). One LangFuse trace per run; each model task is a span with
one generation per model request (tokens, model, timing).

Sending happens on a background thread: a slow or absent LangFuse never slows or breaks a
run. Payloads go through the client's redaction, so no key leaves the machine. Spans go as
OpenTelemetry (OTLP/HTTP JSON) to Langfuse's OTel endpoint over plain HTTP (no SDK, rule 13).
"""

import base64
import json
import queue
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Callable

TIMEOUT_S = 15


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def http_post(url: str, headers: dict, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def http_get(url: str, headers: dict) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


OTLP_PATH = "/api/public/otel/v1/traces"   # the legacy /api/public/ingestion answers 410 since 2026-11-16


def nanos(iso: str | None) -> str:
    """ISO time -> OTLP unix nanoseconds (a string, as OTLP JSON wants)."""
    d = datetime.fromisoformat((iso or now_iso()).replace("Z", "+00:00"))
    return str(int(d.timestamp() * 1_000_000) * 1000)


def attr(key: str, value) -> dict:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, default=str)
    return {"key": key, "value": {"stringValue": value}}


class Sink:
    """Collects spans and sends them as OTLP/HTTP JSON in the background. Disabled without the
    three settings. Langfuse reads `langfuse.*` and `gen_ai.*` span attributes."""

    def __init__(self, env: dict[str, str], redact: Callable[[str], str] = lambda s: s,
                 post=None, get=None):
        self.host = (env.get("LANGFUSE_HOST") or "").rstrip("/")
        pub, sec = env.get("LANGFUSE_PUBLIC_KEY"), env.get("LANGFUSE_SECRET_KEY")
        self.enabled = bool(self.host and pub and sec)
        self.redact = redact
        self.post = post or globals()["http_post"]
        self.get = get or globals()["http_get"]
        self.errors: list[str] = []
        self.sent = 0
        self.project_id: str | None = None
        self.trace_id: str | None = None
        self._root: str | None = None
        self._root_start: str | None = None
        self._label = ""
        self._meta: dict = {}
        if not self.enabled:
            return
        self._auth = {"Authorization": "Basic " + base64.b64encode(f"{pub}:{sec}".encode()).decode(),
                      "Content-Type": "application/json", "x-langfuse-ingestion-version": "4"}
        self._q: queue.Queue = queue.Queue()
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()
        self._q.put(("project", None))

    # --- what the client calls --------------------------------------------------------

    def start_run(self, run_label: str, metadata: dict) -> str | None:
        if not self.enabled:
            return None
        self.trace_id, self._root = uuid.uuid4().hex, uuid.uuid4().hex[:16]
        self._root_start, self._label, self._meta = now_iso(), run_label, metadata
        return self.trace_id

    def task(self, call, trace: dict) -> None:
        """One model task as a span under the run, with one generation per model request."""
        if not self.enabled or self.trace_id is None:
            return
        span_id = uuid.uuid4().hex[:16]
        spans = [self._span(span_id, self._root, f"{call.role} {call.call_id}", trace.get("started"), now_iso(), [
            attr("langfuse.observation.type", "span"),
            attr("langfuse.observation.output", trace.get("answer")),
            attr("langfuse.observation.level", "DEFAULT" if call.ok else "ERROR"),
            attr("langfuse.observation.metadata.tool_calls", call.tool_calls),
            attr("langfuse.observation.metadata.steps", call.steps),
            attr("langfuse.observation.metadata.cost_nanos", call.cost_nanos),
            attr("langfuse.observation.metadata.local_trace", call.trace or ""),
        ] + ([attr("langfuse.observation.status_message", call.error)] if call.error else []), ok=call.ok)]
        for i, step in enumerate(trace.get("steps", []), start=1):
            usage = step.get("usage") or {}
            spans.append(self._span(uuid.uuid4().hex[:16], span_id, f"{call.role} step {i}",
                                    step.get("started"), step.get("ended"), [
                attr("langfuse.observation.type", "generation"),
                attr("gen_ai.request.model", call.model),
                attr("langfuse.observation.model.name", call.model),
                attr("gen_ai.usage.input_tokens", int(usage.get("prompt_tokens") or 0)),
                attr("gen_ai.usage.output_tokens", int(usage.get("completion_tokens") or 0)),
                attr("langfuse.observation.output", step.get("response")),
                attr("langfuse.observation.metadata.tool_results", step.get("tool_results") or []),
            ]))
        self._send(spans)

    def end_run(self, output: dict) -> None:
        """The run's root span, sent last because OTLP spans are sent finished."""
        if not (self.enabled and self.trace_id):
            return
        self._send([self._span(self._root, None, f"letmiga {self._label}", self._root_start, now_iso(), [
            attr("langfuse.trace.name", f"letmiga {self._label}"),
            attr("langfuse.trace.tags", ["letmiga"]),
            attr("langfuse.trace.output", output),
            attr("langfuse.observation.type", "span"),
        ] + [attr(f"langfuse.trace.metadata.{k}", v) for k, v in self._meta.items()],
            ok=output.get("status") == "done")])

    def flush(self, timeout: float = 30) -> None:
        """Wait until everything queued so far has been sent (or failed)."""
        if not self.enabled:
            return
        done = threading.Event()
        self._q.put(("flush", done))
        done.wait(timeout)

    def trace_url(self) -> str | None:
        if not self.enabled or not self.trace_id:
            return None
        if self.project_id:
            return f"{self.host}/project/{self.project_id}/traces/{self.trace_id}"
        return f"{self.host}/trace/{self.trace_id}"

    # --- internals ----------------------------------------------------------------------

    def _span(self, span_id: str, parent: str | None, name: str, start: str | None, end: str | None,
              attrs: list[dict], ok: bool = True) -> dict:
        s = {"traceId": self.trace_id, "spanId": span_id, "name": name, "kind": 1,
             "startTimeUnixNano": nanos(start), "endTimeUnixNano": nanos(end), "attributes": attrs,
             "status": {"code": 1 if ok else 2}}
        if parent:
            s["parentSpanId"] = parent
        return s

    def _send(self, spans: list[dict]) -> None:
        body = {"resourceSpans": [{
            "resource": {"attributes": [attr("service.name", "letmiga")]},
            "scopeSpans": [{"scope": {"name": "letmiga"}, "spans": spans}]}]}
        self._q.put(("batch", json.loads(self.redact(json.dumps(body, ensure_ascii=False, default=str)))))

    def _run(self) -> None:
        while True:
            kind, item = self._q.get()
            try:
                if kind == "flush":
                    item.set()
                elif kind == "project":
                    status, data = self.get(f"{self.host}/api/public/projects", self._auth)
                    if status == 200 and data.get("data"):
                        self.project_id = data["data"][0].get("id")
                else:
                    status, data = self.post(f"{self.host}{OTLP_PATH}", self._auth, item)
                    n = len(item["resourceSpans"][0]["scopeSpans"][0]["spans"])
                    if 200 <= status < 300:
                        self.sent += n
                        rejected = (data.get("partialSuccess") or {}).get("rejectedSpans") if isinstance(data, dict) else 0
                        if rejected:
                            self.errors.append(f"{rejected} spans refused: {data['partialSuccess'].get('errorMessage', '')}")
                    else:
                        self.errors.append(f"OTLP HTTP {status}")
            except Exception as e:  # never let tracing break a run
                self.errors.append(f"{type(e).__name__}: {e}")
