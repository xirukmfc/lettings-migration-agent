"""LangFuse tracing (SPEC §13), offline: a fake HTTP side records what would be sent."""

import json
import threading

from letmiga import langfuse, llm

ENV = {"LANGFUSE_HOST": "https://lf.example.test", "LANGFUSE_PUBLIC_KEY": "pk-lf-test-0000",
       "LANGFUSE_SECRET_KEY": "sk-lf-test-secret-0000", "OPENAI_API_KEY": "sk-openai-test-secret-0000000000",
       "DEEPSEEK_API_KEY": "sk-deepseek-test-1111111111"}


class FakeLF:
    def __init__(self, status=200):
        self.batches, self.status, self.headers = [], status, []

    def post(self, url, headers, body):
        assert url == "https://lf.example.test/api/public/otel/v1/traces"
        self.headers.append(headers)
        self.batches.append(body)
        return self.status, {}

    def get(self, url, headers):
        return 200, {"data": [{"id": "proj-1", "name": "letmiga"}]}

    def spans(self):
        return [sp for b in self.batches for rs in b["resourceSpans"] for ss in rs["scopeSpans"] for sp in ss["spans"]]


def attrs(span):
    out = {}
    for a in span["attributes"]:
        v = a["value"]
        out[a["key"]] = v.get("stringValue", v.get("intValue", v.get("boolValue")))
    return out


def reply(content):
    return 200, {"choices": [{"message": {"role": "assistant", "content": content}}],
                 "usage": {"prompt_tokens": 120, "completion_tokens": 30}}


def client(fake, env=ENV):
    c = llm.LLMClient(env=dict(env), transport=lambda u, h, b: reply('{"x": 1}'), trace_dir=None)
    c.sink = langfuse.Sink(c.env, c._redact, post=fake.post, get=fake.get)
    return c


def test_off_without_keys():
    s = langfuse.Sink({"LANGFUSE_HOST": "https://x"})
    assert not s.enabled and s.start_run("r", {}) is None and s.trace_url() is None
    s.flush()  # no thread, no error


def test_a_run_becomes_a_trace_of_otel_spans():
    fake = FakeLF()
    c = client(fake)
    c.session = "s1"
    c.begin_run("run-0001")
    c.ask_json("mapper", "sys", "user", lambda a: [])
    c.sink.end_run({"status": "done"})
    c.sink.flush()
    task, gen, root = fake.spans()
    assert {sp["traceId"] for sp in (task, gen, root)} == {c.sink.trace_id} and len(c.sink.trace_id) == 32
    assert "parentSpanId" not in root and task["parentSpanId"] == root["spanId"] and gen["parentSpanId"] == task["spanId"]
    a_root, a_task, a_gen = attrs(root), attrs(task), attrs(gen)
    assert a_root["langfuse.trace.name"] == "letmiga s1_run-0001" and "langfuse.trace.metadata.models" in a_root
    assert a_task["langfuse.observation.type"] == "span" and a_gen["langfuse.observation.type"] == "generation"
    assert a_gen["gen_ai.request.model"] == "gpt-4.1-mini"
    assert (a_gen["gen_ai.usage.input_tokens"], a_gen["gen_ai.usage.output_tokens"]) == ("120", "30")
    assert int(gen["endTimeUnixNano"]) >= int(gen["startTimeUnixNano"]) > 10 ** 18
    assert fake.headers[0]["x-langfuse-ingestion-version"] == "4"
    assert c.sink.trace_url() == f"https://lf.example.test/project/proj-1/traces/{c.sink.trace_id}"
    assert c.sink.errors == [] and c.sink.sent == 3


def test_no_key_is_ever_sent():
    fake = FakeLF()
    c = llm.LLMClient(env=dict(ENV), transport=lambda u, h, b: reply(json.dumps({"leak": ENV["OPENAI_API_KEY"]})),
                      trace_dir=None)
    c.sink = langfuse.Sink(c.env, c._redact, post=fake.post, get=fake.get)
    c.begin_run("run-0001")
    c.ask_json("mapper", "s", "u", lambda a: [])
    c.sink.flush()
    text = json.dumps(fake.batches)
    assert all(ENV[k] not in text for k in ENV if k.endswith("_KEY")) and "***" in text


def test_langfuse_down_never_breaks_the_run():
    def boom(url, headers, body):
        raise OSError("down")

    c = llm.LLMClient(env=dict(ENV), transport=lambda u, h, b: reply('{"x": 1}'), trace_dir=None)
    c.sink = langfuse.Sink(c.env, c._redact, post=boom, get=lambda u, h: (500, {}))
    c.begin_run("run-0001")
    assert c.ask_json("mapper", "s", "u", lambda a: []) == {"x": 1}
    c.sink.flush()
    assert c.sink.errors and "OSError" in c.sink.errors[0]


def test_a_refused_status_is_recorded():
    fake = FakeLF(status=410)
    c = client(fake)
    c.begin_run("run-0001")
    c.ask_json("mapper", "s", "u", lambda a: [])
    c.sink.flush()
    assert c.sink.errors == ["OTLP HTTP 410"]


def test_sending_does_not_block_the_caller():
    gate = threading.Event()

    def slow(url, headers, body):
        gate.wait(5)
        return 207, {}

    c = llm.LLMClient(env=dict(ENV), transport=lambda u, h, b: reply('{"x": 1}'), trace_dir=None)
    c.sink = langfuse.Sink(c.env, c._redact, post=slow, get=lambda u, h: (200, {"data": []}))
    import time
    t0 = time.monotonic()
    c.begin_run("run-0001")
    c.ask_json("mapper", "s", "u", lambda a: [])
    assert time.monotonic() - t0 < 1          # the model answer did not wait for LangFuse
    gate.set()
    c.sink.flush()
