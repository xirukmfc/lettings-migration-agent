"""The one LLM client (CLAUDE.md rule 15). Every model call goes through here.

It does: provider and model per role from config/models.toml (roles never know the
provider, SPEC §5), retries on network errors, strict JSON output checked by the
caller's validator with one retry (SPEC §5), tool calls with a step limit, token and
cost counting, and a local JSON trace per task in traces/ (SPEC §13).

Both providers speak the same chat-completions API, so one HTTP path serves both and
no SDK is needed (rule 13). Keys come only from the environment / .env (rule 5) and
are never written to a trace, a log or an error message.

The client never touches the database: the orchestrator writes its usage records.
"""

import json
import os
import re
import threading
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from .killswitch import Killed

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "models.toml"
PROMPTS = ROOT / "prompts"
TRACE_DIR = ROOT / "traces"   # real run traces only (rule 25); tests point this elsewhere

RETRY_STATUS = {429, 500, 502, 503, 504}
NETWORK_TRIES = 3
TIMEOUT_S = 45  # per try, socket timeout; with 3 tries a dead provider costs at most ~2.5 minutes
# A provider may also set `answer_within_s`: a try that has no answer by then is given up and
# retried. For OpenAI: a sound answer takes 2-15 s, a hung one waited the full 45 s (traces 2026-11-29).
# Not for DeepSeek: it keeps the line open while it writes, and sound answers took up to 76 s.


class LLMError(Exception):
    """The model could not give a usable answer. The caller flags the case."""


class Unavailable(LLMError):
    """The provider did not answer (network, 5xx, 429) after the retries."""


class InvalidOutput(LLMError):
    """The answer was not valid JSON of the expected form, even after one retry.
    `answer` keeps the last parsed answer, if any, for a caller that can still use part of it."""

    def __init__(self, message: str, answer: Any = None):
        super().__init__(message)
        self.answer = answer


class StepLimit(LLMError):
    """The role used up its step limit (SPEC §5) without a final answer."""


# --- config and environment -------------------------------------------------------------

def load_env(path: Path = ROOT / ".env", environ: dict | None = None) -> dict[str, str]:
    """os.environ plus KEY=VALUE lines from .env (the environment wins)."""
    env = dict(os.environ if environ is None else environ)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in env:
                env[k] = v
    return env


def load_config(path: Path = CONFIG) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def prompt(name: str) -> str:
    """Prompts live in files, not in code (rule 15)."""
    return (PROMPTS / f"{name}.md").read_text(encoding="utf-8")


def secret_values(env: dict[str, str]) -> list[str]:
    return [v for k, v in env.items() if re.search(r"(KEY|TOKEN|SECRET)$", k) and v and len(v) >= 8]


# --- tasks of one role at once ----------------------------------------------------------

def in_order(fn: Callable, items: list, workers: int = 1) -> list:
    """[fn(x) for x in items], up to `workers` at a time; the results keep the order of items,
    so nothing downstream depends on timing. The first error (a Killed too) is raised once the
    tasks before it are done; tasks not started yet are cancelled."""
    if workers <= 1 or len(items) <= 1:
        return [fn(x) for x in items]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fn, x) for x in items]
        try:
            return [f.result() for f in futures]
        except BaseException:
            for f in futures:
                f.cancel()
            raise


# --- HTTP -------------------------------------------------------------------------------

Transport = Callable[[str, dict, dict], tuple[int, dict]]


def http_transport(url: str, headers: dict, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode())
        except Exception:
            detail = {}
        return e.code, detail


# --- usage records ----------------------------------------------------------------------

@dataclass
class Call:
    """One task given to a role: all its model requests and tool steps together."""
    call_id: str
    role: str
    provider: str
    model: str
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_nanos: int = 0          # nano-dollars: integer, no float money
    ok: bool = False
    error: str | None = None
    trace: str | None = None
    tool_calls: list[str] = field(default_factory=list)


def nanos_per_token(usd_per_million: str) -> int:
    """'0.40' USD per 1M tokens = 400 nano-dollars per token."""
    return int(Decimal(usd_per_million) * 1000)


# --- the client -------------------------------------------------------------------------

Validator = Callable[[Any], list[str]]          # answer -> list of problems, empty when fine
ToolImpl = Callable[..., Any]


class LLMClient:
    def __init__(self, config: dict | None = None, env: dict[str, str] | None = None,
                 transport: Transport | None = None, trace_dir: Path | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        self.config = config if config is not None else load_config()
        self.env = env if env is not None else load_env()
        # looked up when the client is made, so tests can switch the network off for everything
        self.transport = transport or globals()["http_transport"]
        self.trace_dir = trace_dir if trace_dir is not None else TRACE_DIR
        self.sleep = sleep
        self.clock = clock
        self._lock = threading.Lock()   # tasks of one phase may run in parallel threads
        self.run_id = "no-run"
        self.session: str | None = None   # trace folder prefix, so runs never overwrite each other
        self.killed: Callable[[], bool] = lambda: False   # SPEC §8 kill switch, set by the caller
        self.on_call: Callable[[Call], None] | None = None  # the orchestrator records each task as it ends
        self._calls: list[Call] = []
        self._n = 0
        self._secrets = secret_values(self.env)
        if not any(self._has_key(p) for p in self.config["providers"]):
            raise LLMError("no LLM key: set DEEPSEEK_API_KEY in .env (see .env.example)")
        from . import langfuse
        self.sink = langfuse.Sink(self.env, self._redact)   # SPEC §13: LangFuse when its keys are set

    # which model a role uses
    def _has_key(self, provider: str) -> bool:
        p = self.config["providers"].get(provider)
        return bool(p and self.env.get(p["key_env"]))

    def model_for(self, role: str) -> tuple[str, str]:
        spec = self.config["roles"][role]
        provider, model = spec.split(":", 1)
        if not self._has_key(provider):
            provider, model = self.config["fallback"].split(":", 1)
            if not self._has_key(provider):
                raise LLMError(f"no key for {spec} nor for the fallback {self.config['fallback']}")
        return provider, model

    def models_by_role(self) -> dict[str, str]:
        return {r: ":".join(self.model_for(r)) for r in self.config["roles"]}

    def begin_run(self, run_id: str) -> None:
        self.run_id = run_id
        self._n = 0
        label = f"{self.session}_{run_id}" if self.session else run_id
        if self.sink.enabled:
            models = {}
            for role in self.config["roles"]:
                try:
                    models[role] = ":".join(self.model_for(role))
                except LLMError:
                    models[role] = "no key"
            self.sink.start_run(label, {"run_id": run_id, "session": self.session, "models": models})

    def drain(self) -> list[Call]:
        """Usage records since the last drain; the orchestrator writes them."""
        with self._lock:
            out, self._calls = self._calls, []
        return out

    def parallel(self, role: str) -> int:
        """How many tasks of a role may run at once (config [parallel]); 1 when not set."""
        return max(1, int(self.config.get("parallel", {}).get(role, 1)))

    # the one entry point
    def ask_json(self, role: str, system: str, user: str, validate: Validator,
                 tools: list[dict] | None = None, tool_impl: dict[str, ToolImpl] | None = None) -> Any:
        provider, model = self.model_for(role)
        limit = int(self.config["steps"][role])
        with self._lock:
            self._n += 1
            call = Call(f"{self.run_id}-L{self._n:03d}", role, provider, model)
            self._calls.append(call)
        messages: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        from .langfuse import now_iso
        trace = {"call_id": call.call_id, "run_id": self.run_id, "role": role, "provider": provider,
                 "model": model, "step_limit": limit, "started": now_iso(), "steps": []}
        retried = False
        try:
            while True:
                if call.steps >= limit + int(retried):  # the one retry on invalid output is extra
                    raise StepLimit(f"{role}: step limit {limit} reached without a final answer")
                call.steps += 1
                body = {"model": model, "messages": messages, "temperature": 0,
                        "response_format": {"type": "json_object"}} | self.config["providers"][provider].get("extra", {})
                if tools:
                    body["tools"] = tools
                t0, started = self.clock(), now_iso()
                resp = self._post(provider, body)
                self._count(call, provider, model, resp.get("usage") or {})
                msg = (resp.get("choices") or [{}])[0].get("message") or {}
                step = {"request_messages": len(messages), "response": msg, "usage": resp.get("usage"),
                        "seconds": round(self.clock() - t0, 3), "started": started, "ended": now_iso()}
                if resp.get("_fallback"):
                    step["fallback"] = resp["_fallback"]
                    call.tool_calls.append("(fallback model)")
                trace["steps"].append(step)

                if msg.get("tool_calls"):
                    messages.append({"role": "assistant", "content": msg.get("content"),
                                     "tool_calls": msg["tool_calls"]})
                    for tc in msg["tool_calls"]:
                        name = tc.get("function", {}).get("name", "")
                        result = self._run_tool(name, tc.get("function", {}).get("arguments"), tool_impl or {})
                        call.tool_calls.append(name)
                        step.setdefault("tool_results", []).append({"name": name, "result": result})
                        messages.append({"role": "tool", "tool_call_id": tc.get("id"),
                                         "content": json.dumps(result, ensure_ascii=False)})
                    continue

                content = msg.get("content") or ""
                try:
                    answer = json.loads(content)
                    problems = validate(answer)
                except json.JSONDecodeError as e:
                    answer, problems = None, [f"not JSON: {e.msg}"]
                if not problems:
                    call.ok = True
                    trace["answer"] = answer
                    return answer
                step["problems"] = problems
                if retried:  # SPEC §5: one retry on invalid output, then the case is flagged
                    raise InvalidOutput(f"{role}: invalid answer after one retry: {'; '.join(problems)[:300]}", answer)
                retried = True
                messages.append({"role": "assistant", "content": content})
                messages.append({"role": "user", "content": "Your answer is not valid: " + "; ".join(problems)
                                 + ". Reply again with only the JSON object in the required format."})
        except LLMError as e:
            call.error = self._redact(str(e))
            trace["error"] = call.error
            raise
        except Killed:
            call.error = trace["error"] = "cancelled by the kill switch"
            raise
        finally:
            trace["usage"] = {"steps": call.steps, "prompt_tokens": call.prompt_tokens,
                              "completion_tokens": call.completion_tokens, "cost_nanos": call.cost_nanos,
                              "tool_calls": call.tool_calls, "ok": call.ok}
            call.trace = self._write_trace(call, trace)
            self.sink.task(call, trace)
            if self.on_call is not None:
                self.on_call(call)

    # helpers
    def _post(self, provider: str, body: dict) -> dict:
        """A provider that does not answer is tried once more through the fallback model
        (config `fallback`): a network failure should not cost a task. A refused request
        (bad key, bad input) is not retried elsewhere."""
        try:
            return self._post_one(provider, body)
        except Unavailable as e:
            fb_provider, fb_model = self.config["fallback"].split(":", 1)
            if (fb_provider, fb_model) == (provider, body.get("model")) or not self._has_key(fb_provider):
                raise
            alt = {k: v for k, v in body.items() if k not in self.config["providers"][provider].get("extra", {})}
            alt = alt | {"model": fb_model} | self.config["providers"][fb_provider].get("extra", {})
            data = self._post_one(fb_provider, alt)
            data["_fallback"] = f"{provider} unavailable ({e}); answered by {fb_provider}:{fb_model}"
            return data

    def _post_one(self, provider: str, body: dict) -> dict:
        p = self.config["providers"][provider]
        url = p["base_url"].rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.env[p['key_env']]}"}
        last = ""
        for attempt in range(NETWORK_TRIES):
            if self.killed():
                raise Killed("model call not sent")
            try:
                status, data = self._transport_cancellable(url, headers, body, p.get("answer_within_s"))
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                status, data, last = 0, {}, f"network error: {type(e).__name__}"
            if status == 200:
                return data
            if status:
                err = (data.get("error") or {}) if isinstance(data, dict) else {}
                last = f"HTTP {status}: {err.get('message', '') if isinstance(err, dict) else err}"[:300]
            if status and status not in RETRY_STATUS:
                raise LLMError(self._redact(f"{provider} refused the request: {last}"))
            if attempt < NETWORK_TRIES - 1:
                self.sleep(2 ** attempt)
        raise Unavailable(self._redact(f"{provider} unavailable after {NETWORK_TRIES} tries: {last}"))

    def _transport_cancellable(self, url: str, headers: dict, body: dict,
                               within_s: float | None = None) -> tuple[int, dict]:
        """SPEC §8: the kill switch cancels a pending model call and does not wait for it.
        The request runs in a daemon thread; the switch is looked at every 0.1 s. With `within_s`,
        a try still unanswered by then is left behind like a cancelled one (TimeoutError: retried)."""
        box: dict = {}

        def work():
            try:
                box["r"] = self.transport(url, headers, body)
            except BaseException as e:  # handed back to the caller below
                box["e"] = e

        t = threading.Thread(target=work, daemon=True)
        t.start()
        until = time.monotonic() + float(within_s) if within_s else None
        while t.is_alive():
            t.join(0.1)
            if t.is_alive() and self.killed():
                raise Killed("model call cancelled, not waited for")
            if t.is_alive() and until is not None and time.monotonic() > until:
                raise TimeoutError(f"no answer within {within_s} s")
        if "e" in box:
            raise box["e"]
        return box["r"]

    def _count(self, call: Call, provider: str, model: str, usage: dict) -> None:
        pin, pout = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
        call.prompt_tokens += pin
        call.completion_tokens += pout
        price = self.config.get("prices", {}).get(f"{provider}:{model}")
        if price:
            call.cost_nanos += pin * nanos_per_token(price["input"]) + pout * nanos_per_token(price["output"])

    @staticmethod
    def _run_tool(name: str, arguments: str | None, impl: dict[str, ToolImpl]) -> Any:
        """Tools are read-only (SPEC §5). A bad call returns an error to the model, not a crash."""
        if name not in impl:
            return {"error": f"unknown tool {name!r}"}
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                return {"error": "arguments must be a JSON object"}
            return impl[name](**args)
        except (json.JSONDecodeError, TypeError, ValueError, KeyError) as e:
            return {"error": f"{type(e).__name__}: {e}"}

    def _redact(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, "***")
        return text

    def _write_trace(self, call: Call, trace: dict) -> str | None:
        if self.trace_dir is None:
            return None
        d = self.trace_dir / (f"{self.session}_{self.run_id}" if self.session else self.run_id)
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{call.call_id}-{call.role}.json"
        path.write_text(self._redact(json.dumps(trace, ensure_ascii=False, indent=2)), encoding="utf-8")
        return str(path)
