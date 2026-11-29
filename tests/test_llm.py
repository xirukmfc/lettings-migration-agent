"""The LLM client and the Mapper role, offline: a fake transport stands in for the API.
CLAUDE.md rules 5 (no secrets in traces), 15 (one client), 18 (offline); SPEC §5, §6."""

import json
from pathlib import Path

import pytest

from letmiga import db, llm, normalize, orchestrator
from letmiga.agents import mapper as mapper_role
from letmiga.generator.cli import main as generate

SECRET_O = "sk-openai-test-secret-0000000000"
SECRET_D = "sk-deepseek-test-secret-11111111"
ENV = {"OPENAI_API_KEY": SECRET_O, "DEEPSEEK_API_KEY": SECRET_D}
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"
NOW = "2026-11-28T12:00:00+00:00"


def reply(content=None, tool_calls=None, pin=100, pout=20):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return 200, {"choices": [{"message": msg}], "usage": {"prompt_tokens": pin, "completion_tokens": pout}}


class Fake:
    """Answers in order; records every request."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, url, headers, body):
        self.requests.append({"url": url, "headers": headers, "body": json.loads(json.dumps(body))})
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def client(fake, env=ENV, tmp_path=None, sleeps=None):
    return llm.LLMClient(env=dict(env), transport=fake, trace_dir=tmp_path,
                         sleep=(sleeps.append if sleeps is not None else (lambda s: None)))


ok = lambda a: [] if isinstance(a, dict) and a.get("x") == 1 else ["x must be 1"]


# --- config, keys, models ---------------------------------------------------------------

def test_config_file_roles():
    """config/models.toml as shipped: the Mapper on DeepSeek flash (decisions 2026-11-29), and every
    role's model has a price, so the cost of a run is never under-reported."""
    import tomllib
    with open(llm.CONFIG, "rb") as f:
        cfg = tomllib.load(f)
    assert cfg["roles"]["mapper"] == "deepseek:deepseek-flash"
    assert all(m in cfg["prices"] for m in list(cfg["roles"].values()) + [cfg["fallback"]])


def test_roles_use_their_configured_models():
    c = client(Fake())
    assert c.model_for("mapper") == ("openai", "gpt-4.1-mini")
    assert c.model_for("identity") == ("deepseek", "deepseek-flash")


def test_without_openai_key_every_role_falls_back_to_deepseek():
    c = client(Fake(), env={"DEEPSEEK_API_KEY": SECRET_D})
    assert {c.model_for(r) for r in c.config["roles"]} == {("deepseek", "deepseek-flash")}


def test_without_any_key_the_client_says_so():
    with pytest.raises(llm.LLMError, match="no LLM key"):
        client(Fake(), env={})


def test_load_env_reads_dotenv_and_the_environment_wins(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# comment\nA=1\nB='two'\nC=\"3\"\n\nbroken line\n")
    assert llm.load_env(f, environ={"A": "env"}) | {} == {"A": "env", "B": "two", "C": "3"}


def test_prompts_live_in_files():
    assert "{{SCHEMA}}" in llm.prompt("mapper")
    text = mapper_role.render_prompt(6)
    assert "ledger.amount (pence)" in text and "{{" not in text


# --- ask_json ---------------------------------------------------------------------------

def test_valid_answer_and_usage(tmp_path):
    fake = Fake(reply('{"x": 1}', pin=1000, pout=100))
    c = client(fake, tmp_path=tmp_path)
    c.begin_run("run-0001")
    assert c.ask_json("mapper", "sys", "user", ok) == {"x": 1}
    [call] = c.drain()
    assert (call.ok, call.steps, call.prompt_tokens, call.completion_tokens) == (True, 1, 1000, 100)
    assert call.cost_nanos == 1000 * 400 + 100 * 1600          # gpt-4.1-mini $0.40 / $1.60 per 1M
    body = fake.requests[0]["body"]
    assert body["model"] == "gpt-4.1-mini" and body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"} and body["seed"] == 20261127
    assert fake.requests[0]["url"] == "https://api.openai.com/v1/chat/completions"


def test_invalid_answer_gets_exactly_one_retry():
    fake = Fake(reply("not json"), reply('{"x": 1}'))
    c = client(fake)
    assert c.ask_json("mapper", "s", "u", ok) == {"x": 1}
    assert "not valid" in fake.requests[1]["body"]["messages"][-1]["content"]


def test_invalid_twice_raises_and_is_recorded():
    c = client(Fake(reply('{"x": 2}'), reply('{"x": 3}')))
    with pytest.raises(llm.InvalidOutput, match="x must be 1"):
        c.ask_json("mapper", "s", "u", ok)
    [call] = c.drain()
    assert not call.ok and "x must be 1" in call.error and call.steps == 2


def test_server_errors_are_retried_with_backoff():
    sleeps = []
    c = client(Fake((503, {}), OSError("reset"), reply('{"x": 1}')), sleeps=sleeps)
    assert c.ask_json("mapper", "s", "u", ok) == {"x": 1}
    assert sleeps == [1, 2]


def test_unavailable_after_three_tries_on_each_provider():
    fake = Fake((503, {}), (502, {}), (429, {}), (503, {}), (503, {}), (503, {}))
    c = client(fake)
    with pytest.raises(llm.LLMError, match="deepseek unavailable after 3 tries"):
        c.ask_json("mapper", "s", "u", ok)
    assert len(fake.requests) == 6


def test_refused_request_is_not_retried_and_never_shows_the_key():
    c = client(Fake((401, {"error": {"message": f"Incorrect API key provided: {SECRET_O}"}})))
    with pytest.raises(llm.LLMError) as e:
        c.ask_json("mapper", "s", "u", ok)
    assert SECRET_O not in str(e.value) and "***" in str(e.value)


def tool_call(name, args, i="t1"):
    return {"id": i, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_tool_calls_run_and_results_go_back_to_the_model():
    seen = []
    fake = Fake(reply(None, [tool_call("echo", {"v": 5})]), reply('{"x": 1}'))
    c = client(fake)
    assert c.ask_json("mapper", "s", "u", ok, tools=[{}], tool_impl={"echo": lambda v: seen.append(v) or {"v": v}}) \
        == {"x": 1}
    assert seen == [5]
    tool_msg = fake.requests[1]["body"]["messages"][-1]
    assert tool_msg["role"] == "tool" and json.loads(tool_msg["content"]) == {"v": 5}


def test_bad_tool_call_returns_an_error_to_the_model_not_a_crash():
    fake = Fake(reply(None, [tool_call("nope", {}), tool_call("echo", {"wrong": 1}, "t2")]), reply('{"x": 1}'))
    c = client(fake)
    c.ask_json("mapper", "s", "u", ok, tools=[{}], tool_impl={"echo": lambda v: v})
    results = [json.loads(m["content"]) for m in fake.requests[1]["body"]["messages"] if m["role"] == "tool"]
    assert "unknown tool" in results[0]["error"] and "TypeError" in results[1]["error"]


def test_step_limit():
    loop = [reply(None, [tool_call("echo", {"v": i}, f"t{i}")]) for i in range(10)]
    c = client(Fake(*loop))
    with pytest.raises(llm.StepLimit, match="step limit 6"):
        c.ask_json("mapper", "s", "u", ok, tools=[{}], tool_impl={"echo": lambda v: v})


def test_trace_is_written_and_has_no_secret(tmp_path):
    c = client(Fake(reply(f'{{"x": 1, "leak": "{SECRET_D}"}}')), tmp_path=tmp_path)
    c.session = "s1"
    c.begin_run("run-0007")
    c.ask_json("mapper", "s", "u", lambda a: [])
    [path] = list((tmp_path / "s1_run-0007").glob("*.json"))
    text = path.read_text()
    assert SECRET_D not in text and SECRET_O not in text and "***" in text
    t = json.loads(text)
    assert t["role"] == "mapper" and t["usage"]["ok"] and len(t["steps"]) == 1


# --- the Mapper role --------------------------------------------------------------------

def good_answer():
    return {"file_kind": "ledger", "mappings": [
        {"source_field": "Ref", "target": "ledger.id", "transform": "none", "confidence": 0.9},
        {"source_field": "Amount", "target": "ledger.amount", "transform": "pounds_to_pence", "confidence": 0.9}],
        "split_by": None, "unmapped_fields": []}


def test_a_table_filled_with_only_its_id_is_sent_back():
    # a contacts file whose Tenancy ID column was also taken as tenancies.id: empty tenancies
    a = {"file_kind": "tenants", "split_by": None, "unmapped_fields": [], "mappings": [
        {"source_field": "Contact ID", "target": "tenants.id", "transform": "none", "confidence": 1},
        {"source_field": "Name", "target": "tenants.full_name", "transform": "none", "confidence": 1},
        {"source_field": "Tenancy ID", "target": "tenancy_tenants.tenancy_id", "transform": "none", "confidence": 1},
        {"source_field": "Contact ID", "target": "tenancy_tenants.tenant_id", "transform": "none", "confidence": 1},
        {"source_field": "Tenancy ID", "target": "tenancies.id", "transform": "none", "confidence": 1}]}
    [why] = mapper_role.validate(a)
    assert "only tenancies.id" in why
    a["mappings"].pop()
    assert mapper_role.validate(a) == []


@pytest.mark.parametrize("change,why", [
    ({"file_kind": "spaceships"}, "file_kind"),
    ({"mappings": "Ref"}, "mappings must be a list"),
    ({"mappings": [{"source_field": "Ref", "target": "", "transform": "none", "confidence": 1}]}, "target"),
    ({"mappings": [{"source_field": "Ref", "target": "ledger.id", "transform": "none", "confidence": 2}]},
     "confidence"),
    ({"split_by": "role"}, "split_by"),
])
def test_mapper_answer_format_is_checked(change, why):
    assert any(why in p for p in mapper_role.validate(good_answer() | change))


def test_mapper_valid_answer_passes():
    assert mapper_role.validate(good_answer()) == []


def test_try_mapping_counts_cells_that_fail():
    rows = [{"Amount": "1.00"}, {"Amount": "x"}, {"Amount": "3.50"}]
    [r] = mapper_role.trial([{"source_field": "Amount", "target": "ledger.amount", "transform": "pounds_to_pence"}],
                            rows)
    assert (r["converted"], r["failed"]) == (2, 1) and r["examples_failed"][0]["value"] == "x"
    [r] = mapper_role.trial([{"source_field": "Amount", "target": "ledger.colour", "transform": "none"}], rows)
    assert "not in schema" in r["rejected"]


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


class FixtureModel:
    """A fake model that answers each Mapper task with the saved answer for that file,
    after one sample_rows call: the whole agent path without the network."""

    def __init__(self):
        self.saved = json.loads(FIXTURE.read_text())
        self.calls = 0

    def __call__(self, url, headers, body):
        self.calls += 1
        msgs = body["messages"]
        if msgs[-1]["role"] == "user":  # first step: ask for more rows
            return reply(None, [tool_call("sample_rows", {"offset": 20, "limit": 50})])
        name = msgs[1]["content"].split("\n", 1)[0].removeprefix("File name: ")
        assert len(json.loads(msgs[-1]["content"])) <= 20  # the tool caps the sample
        return reply(json.dumps(self.saved[name]))


def test_llm_mapper_end_to_end_matches_the_saved_map(generated):
    model = FixtureModel()
    c = llm.LLMClient(env=dict(ENV), transport=model, trace_dir=None)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, mapper_role.LLMMapper(c), llm=c)
    assert res.status == "done" and res.parse.problems == []
    ref = db.connect(":memory:")
    orchestrator.run_folder(ref, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE))
    for t in ("landlords", "ledger", "tenancies", "stg_ledger"):
        table = t if t.startswith("stg_") else f"norm_{t}"
        assert [tuple(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY id")] == \
               [tuple(r) for r in ref.execute(f"SELECT * FROM {table} ORDER BY id")]
    rows = con.execute("SELECT role, provider, model, steps, ok, tool_calls FROM llm_calls").fetchall()
    assert len(rows) == 8 and all(tuple(r)[:5] == ("mapper", "openai", "gpt-4.1-mini", 2, 1) for r in rows)
    assert all(json.loads(r["tool_calls"]) == ["sample_rows"] for r in rows)
    assert res.llm_calls and all(ok for _, _, ok, _, _ in res.llm_calls)


def test_mapper_failure_leaves_the_file_unmapped_and_the_run_safe(generated):
    c = llm.LLMClient(env=dict(ENV), transport=Fake(*[(503, {})] * 200), trace_dir=None, sleep=lambda s: None)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, mapper_role.LLMMapper(c), llm=c)
    assert res.status == "stopped" and "money gate blocked" in res.stop_reason
    assert {p.error for p in res.parse.problems} == {"file not mapped"}
    errors = [e for (e,) in con.execute("SELECT error FROM llm_calls")]
    assert len(errors) == 8 and all("unavailable" in e for e in errors)


# --- one column per target field ------------------------------------------------------

def dup_answer():
    return {"file_kind": "landlords", "mappings": [
        {"source_field": "Ref", "target": "landlords.id", "transform": "none", "confidence": 1},
        {"source_field": "Postcode", "target": "landlords.postcode", "transform": "none", "confidence": 0.95},
        {"source_field": "Correspondence Address", "target": "landlords.postcode", "transform": "none",
         "confidence": 0.6}], "split_by": None, "unmapped_fields": []}


def test_two_columns_on_one_field_get_a_retry_with_the_reason():
    fixed = dup_answer()
    fixed["mappings"].pop()
    fake = Fake(reply(json.dumps(dup_answer())), reply(json.dumps(fixed)))
    c = llm.LLMClient(env=dict(ENV), transport=fake, trace_dir=None)
    assert mapper_role.LLMMapper(c)("l.csv", ["Ref", "Postcode", "Correspondence Address"], []) == fixed
    hint = fake.requests[1]["body"]["messages"][-1]["content"]
    assert "landlords.postcode is filled by 2 columns" in hint


def test_still_two_columns_after_the_retry_keeps_the_answer_for_code_to_resolve():
    fake = Fake(reply(json.dumps(dup_answer())), reply(json.dumps(dup_answer())))
    c = llm.LLMClient(env=dict(ENV), transport=fake, trace_dir=None)
    assert mapper_role.LLMMapper(c)("l.csv", [], []) == dup_answer()


def test_code_keeps_the_most_confident_column_and_rejects_the_rest(tmp_path):
    (tmp_path / "l.csv").write_text("Ref,Postcode,Correspondence Address\nL1,BS1 1AA,\"1 High St, Bristol\"\n")
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda n, h, s: dup_answer())
    assert con.execute("SELECT postcode FROM norm_landlords").fetchone()[0] == "BS1 1AA"
    rows = dict(con.execute("SELECT source_field, status FROM field_map").fetchall())
    assert rows == {"Ref": "accepted", "Postcode": "accepted", "Correspondence Address": "rejected"}
    assert any("already filled by 'Postcode'" in p.error for p in res.parse.problems)


def test_one_column_into_two_fields_is_still_fine():
    a = good_answer()
    a["mappings"].append({"source_field": "Ref", "target": "tenancy_tenants.tenant_id", "transform": "none",
                          "confidence": 1})
    assert mapper_role.validate(a) == []


def test_rent_without_a_period_gets_a_retry_with_the_reason():
    a = {"file_kind": "tenancies", "split_by": None, "unmapped_fields": [], "mappings": [
        {"source_field": "Ref", "target": "tenancies.id", "transform": "none", "confidence": 1},
        {"source_field": "rent_pw", "target": "tenancies.rent_amount", "transform": "pounds_to_pence", "confidence": 1}]}
    assert any("nothing says what period" in p for p in mapper_role.validate(a))
    fixed = a | {"mappings": a["mappings"] + [{"source_field": "rent_pw", "target": "tenancies.rent_monthly",
                                                 "transform": "weekly_to_monthly", "confidence": 1}]}
    assert mapper_role.validate(fixed) == []
    with_freq = a | {"mappings": a["mappings"] + [{"source_field": "Freq", "target": "tenancies.rent_frequency",
                                                     "transform": "none", "confidence": 1}]}
    assert mapper_role.validate(with_freq) == []


def test_a_provider_that_does_not_answer_falls_back_to_the_other_once():
    sent = []

    def net(url, headers, body):
        sent.append((url, body["model"]))
        if "openai" in url:
            raise OSError("timeout")
        return reply('{"x": 1}')

    c = client(net)
    assert c.ask_json("mapper", "s", "u", ok) == {"x": 1}
    assert sent[-1] == ("https://api.deepseek.com/chat/completions", "deepseek-flash")
    assert sum(1 for u, _ in sent if "openai" in u) == 3          # its own three tries first
    [call] = c.drain()
    assert call.ok and "(fallback model)" in call.tool_calls


def test_a_refused_request_is_not_sent_to_the_fallback():
    sent = []

    def net(url, headers, body):
        sent.append(url)
        return 401, {"error": {"message": "bad key"}}

    c = client(net)
    with pytest.raises(llm.LLMError, match="refused"):
        c.ask_json("mapper", "s", "u", ok)
    assert sent == ["https://api.openai.com/v1/chat/completions"]


def test_mapper_may_not_put_a_per_client_report_into_the_bank_statement():
    a = {"file_kind": "balances", "split_by": None, "unmapped_fields": [], "mappings": [
        {"source_field": "Landlord Ref", "target": "balances.account", "transform": "none", "confidence": 1},
        {"source_field": "Client Balance", "target": "balances.closing_balance", "transform": "pounds_to_pence",
         "confidence": 1}]}
    assert mapper_role.bank_statement_size(a, 57)
    assert mapper_role.bank_statement_size(a, 2) == []


def test_a_client_report_still_mapped_as_the_bank_after_the_retry_is_not_used():
    bad = {"file_kind": "balances", "split_by": None, "unmapped_fields": [], "mappings": [
        {"source_field": "owner_id", "target": "balances.account", "transform": "none", "confidence": 1},
        {"source_field": "held_gbp", "target": "balances.closing_balance", "transform": "pounds_to_pence",
         "confidence": 1}]}
    c = llm.LLMClient(env=dict(ENV), transport=Fake(reply(json.dumps(bad)), reply(json.dumps(bad))), trace_dir=None)
    m = mapper_role.LLMMapper(c)
    m.set_profile({}, 56)
    assert m("landlord_balances.csv", ["owner_id", "held_gbp"], []) is None


def test_client_balances_is_a_file_kind_the_mapper_can_name():
    assert "client_balances" in mapper_role.FILE_KINDS


def test_mapper_second_round_carries_code_reasons_as_data():
    """SPEC §6 cross-file check: the reasons go to the Mapper with its first answer, then are cleared."""
    good = {"file_kind": "properties", "split_by": None, "unmapped_fields": [], "mappings": [
        {"source_field": "id", "target": "properties.id", "transform": "none", "confidence": 1},
        {"source_field": "pc", "target": "properties.postcode", "transform": "none", "confidence": 1}]}
    fake = Fake(reply(json.dumps(good)), reply(json.dumps(good)))
    m = mapper_role.LLMMapper(llm.LLMClient(env=dict(ENV), transport=fake, trace_dir=None))
    m.set_feedback([{"your_answer": good}, {"source_field": "block", "target": "properties.landlord_id",
                                            "reason": "only 0 of 2 values are ids of landlords"}])
    assert m("units.csv", ["id", "pc"], []) == good
    sent = json.dumps(fake.requests[0]["body"])
    assert "<check>" in sent and "only 0 of 2 values are ids of landlords" in sent
    m.set_feedback(None)
    m("units.csv", ["id", "pc"], [])
    assert "<check>" not in json.dumps(fake.requests[1]["body"])


def test_one_column_read_twice_into_one_field_is_sent_back():
    """Eval 2026-11-29: Amount -> ledger.amount as pounds_to_pence and as negative_pounds_to_pence;
    the second overwrote the first and every amount came out negative."""
    a = {"file_kind": "ledger", "split_by": None, "unmapped_fields": [], "mappings": [
        {"source_field": "Ref", "target": "ledger.id", "transform": "none", "confidence": 1},
        {"source_field": "Amount", "target": "ledger.amount", "transform": "pounds_to_pence", "confidence": 1},
        {"source_field": "Amount", "target": "ledger.amount", "transform": "negative_pounds_to_pence",
         "confidence": 1}]}
    assert any("fills ledger.amount twice" in p for p in mapper_role.validate(a))


def test_a_transform_that_cannot_read_the_cells_is_sent_back():
    a = {"file_kind": "balances", "mappings": [
        {"source_field": "Balance", "target": "balances.closing_balance", "transform": "none", "confidence": 1}]}
    rows = [{"Balance": "123456.78"}, {"Balance": "10.00"}]
    got = mapper_role.trial_problems(a, rows)
    assert got and "trial load failed: 2 of 2" in got[0]
    a["mappings"][0]["transform"] = "pounds_to_pence"
    assert mapper_role.trial_problems(a, rows) == []


# --- several tasks of one role at once (config [parallel]) ----------------------------

def test_in_order_keeps_the_order_whatever_finishes_first():
    import threading
    import time
    live, most, lock = [0], [0], threading.Lock()

    def work(x):
        with lock:
            live[0] += 1
            most[0] = max(most[0], live[0])
        time.sleep(0.05 * (4 - x))   # the last item finishes first
        with lock:
            live[0] -= 1
        return x * 10

    assert llm.in_order(work, [0, 1, 2, 3], workers=4) == [0, 10, 20, 30]
    assert most[0] > 1
    assert llm.in_order(work, [0, 1, 2], workers=1) == [0, 10, 20]


def test_in_order_raises_the_first_error():
    def work(x):
        if x == 2:
            raise llm.Killed("stop")
        return x

    with pytest.raises(llm.Killed):
        llm.in_order(work, list(range(8)), workers=3)


def test_a_try_with_no_answer_in_time_is_given_up_and_retried():
    """config answer_within_s: a hung try is not waited out (OpenAI hung 45 s in 1 Reader call of 10)."""
    import time
    calls = []

    def model(url, headers, body):
        calls.append(1)
        if len(calls) == 1:
            time.sleep(5)            # hangs
        return reply('{"x": 1}')

    c = client(model)
    for p in c.config["providers"].values():
        p["answer_within_s"] = 0.3
    t0 = time.monotonic()
    assert c.ask_json("mapper", "s", "u", ok) == {"x": 1}
    assert time.monotonic() - t0 < 2 and len(calls) == 2


class Interleaved(FixtureModel):
    """Like FixtureModel, but the files' tasks overlap and every step checks that the rows a
    tool handed back are rows of the file the task is about."""

    def __init__(self):
        super().__init__()
        import threading
        self.lock, self.live, self.most = threading.Lock(), 0, 0

    def __call__(self, url, headers, body):
        import time
        with self.lock:
            self.live += 1
            self.most = max(self.most, self.live)
        try:
            msgs = body["messages"]
            name = msgs[1]["content"].split("\n", 1)[0].removeprefix("File name: ")
            time.sleep(0.01 * (len(name) % 5))
            if msgs[-1]["role"] == "tool":
                heads = json.loads(msgs[1]["content"].split("Headers (exactly as in the file): ", 1)[1].split("\n", 1)[0])
                assert all(set(r) <= set(heads) for r in json.loads(msgs[-1]["content"])), name
            return super().__call__(url, headers, body)
        finally:
            with self.lock:
                self.live -= 1


def test_files_mapped_at_once_never_see_each_others_rows(generated):
    model = Interleaved()
    c = llm.LLMClient(env=dict(ENV), transport=model, trace_dir=None)
    assert c.parallel("mapper") > 1
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, mapper_role.LLMMapper(c), llm=c)
    assert res.status == "done" and res.parse.problems == []
    assert model.most > 1   # the files really were mapped at the same time
    ref = db.connect(":memory:")
    orchestrator.run_folder(ref, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE))
    for t in ("norm_landlords", "norm_properties", "norm_ledger", "field_map"):
        cols = "file_id, source_field, target_table, target_field, transform, status" if t == "field_map" else "*"
        assert [tuple(r) for r in con.execute(f"SELECT {cols} FROM {t} ORDER BY 1, 2, 3")] == \
               [tuple(r) for r in ref.execute(f"SELECT {cols} FROM {t} ORDER BY 1, 2, 3")], t
