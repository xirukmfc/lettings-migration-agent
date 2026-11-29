"""The Identity agent, offline with a fake model. SPEC §5 (tools read-only, step limit),
§6 Identity code checks (evidence refs seen, money never set by rule, merge needs a strong key)."""

import json
from pathlib import Path

import pytest

from letmiga import db, llm, normalize, orchestrator, rules
from letmiga.agents import identity as identity_role
from letmiga.checks import duplicate_landlords, similar_landlords
from letmiga.generator.cli import main as generate
from letmiga.registry import replay

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"
ENV = {"OPENAI_API_KEY": "sk-openai-test-secret-0000000000", "DEEPSEEK_API_KEY": "sk-deepseek-test-1111111111"}


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


@pytest.fixture(scope="module")
def run_a(generated):
    con = db.connect(":memory:")
    orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE))
    return con


# --- tools: read-only, scoped to the run, refs remembered -------------------------------

def test_tools_read_records_relations_payments_and_remember_refs(run_a, generated):
    t = identity_role.Tools(run_a, "run-0001", replay(generated / "registry.json"))
    r = t.get_record("landlords:L-006")
    assert r["ref"] == "landlords:L-006" and "bank_key" in r
    rel = t.find_related("landlords:L-006")
    assert any(x.get("ref") == "properties:P-113" for x in rel) and any(x.get("relation") == "ledger entries" for x in rel)
    pays = t.get_payments("tenancies:T-109", after="2026-08-14")
    assert len(pays) == 4 and all(p["amount_pence"] > 0 for p in pays) and "description" not in pays[0]
    found = t.search_records("landlords", "email", " PRIYABARNES21@example.org ")
    assert {x["ref"] for x in found} == {"landlords:L-006", "landlords:L-033"}
    assert t.registry_check("companies_house", "00000000") == {"found": False}
    assert {"landlords:L-006", "properties:P-113", "ledger:" + pays[0]["ref"].split(":")[1]} <= t.seen


@pytest.mark.parametrize("call", [
    lambda t: t.get_record("nosuch:X"), lambda t: t.search_records("landlords", "password", "x"),
    lambda t: t.get_payments("properties:P-001"),
])
def test_bad_tool_calls_return_errors_or_raise_to_the_model(run_a, call):
    t = identity_role.Tools(run_a, "run-0001")
    try:
        out = call(t)
    except ValueError:
        return
    assert "error" in out


def test_no_tool_can_write(run_a):
    t = identity_role.Tools(run_a, "run-0001")
    before = run_a.total_changes
    t.find_related("properties:P-014")
    t.search_records("tenants", "full_name", "x'; DROP TABLE norm_tenants; --")
    assert run_a.total_changes == before
    assert run_a.execute("SELECT COUNT(*) FROM norm_tenants").fetchone()[0] == 146


# --- answer format and code checks ------------------------------------------------------

GOOD = {"action": "merge", "records": ["landlords:L-1", "landlords:L-2"], "survivor": "landlords:L-1",
        "changes": [], "rationale": "same email", "evidence": [{"kind": "row", "ref": "landlords:L-2",
                                                                 "supports": "for"}],
        "confidence": "high", "missing": None}


def test_identity_answer_format():
    assert identity_role.validate(GOOD) == []
    assert identity_role.validate(GOOD | {"action": "delete"})
    assert identity_role.validate(GOOD | {"confidence": "sure"})
    assert identity_role.validate(GOOD | {"evidence": [{"kind": "rumour", "ref": "x", "supports": "for"}]})


def L(i, **kw):
    return {"id": i, "kind": "person", "full_name": "Ann Lee", "company_number": None, "email": None,
            "phone": None, "postcode": "BS1 1AA", "bank_key": None} | kw


def test_evidence_must_come_from_the_case_or_a_tool():
    [f] = duplicate_landlords([L("L-1", email="a@x.com"), L("L-2", email="a@x.com")])
    body = GOOD | {"evidence": [{"kind": "payment", "ref": "ledger:E-0412", "supports": "for"}]}
    assert any("evidence not in the case" in p for p in rules.identity_problems(body, f))
    assert rules.identity_problems(body, f, known={"ledger:E-0412"}) == []


def test_a_merge_proposed_without_a_strong_key_is_flagged_by_rule():
    [f] = similar_landlords([L("L-1", full_name="Ann Ward", email="a@x"), L("L-2", full_name="Bob Ward", email="b@x")],
                            [])
    d = rules.merge(f.records, f.strong_keys, f.conflicts)
    assert not d.apply and "no strong key" in d.reason


# --- the agent in a run -----------------------------------------------------------------

def reply(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return 200, {"choices": [{"message": msg}], "usage": {"prompt_tokens": 800, "completion_tokens": 120}}


class CaseModel:
    """Looks at the case, calls one tool, then answers what a careful investigator would."""

    def __call__(self, url, headers, body):
        msgs = body["messages"]
        case = json.loads(msgs[1]["content"].split("<case>\n", 1)[1].split("\n</case>")[0])
        if msgs[-1]["role"] == "user":
            return reply(None, [{"id": "t1", "type": "function", "function": {
                "name": "get_record", "arguments": json.dumps({"ref": case["records"][0]})}}])
        recs, kind = case["records"], case["case_type"]
        ev = [{"kind": "row", "ref": recs[0], "supports": "for"}]
        if kind == "duplicate_landlord" or kind == "duplicate_property":
            a = {"action": "merge", "records": recs, "survivor": recs[-1]}
        elif kind == "joint_tenant_cell":
            a = {"action": "split", "records": recs,
                 "changes": [{"field": "full_name", "into": case["details"]["names"]}]}
        elif kind in ("similar_landlords",):
            a = {"action": "keep_separate", "records": recs}
        else:
            a = {"action": "flag", "records": recs}
        return reply(json.dumps({"survivor": None, "changes": [], "rationale": "looked", "evidence": ev,
                                 "confidence": "high", "missing": None} | a))


def run_with_identity(generated, transport):
    c = llm.LLMClient(env=dict(ENV), transport=transport, trace_dir=None)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(
        con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE), llm=c,
        registry=replay(generated / "registry.json"),
        identity=lambda con_, rid, reg: identity_role.LLMIdentity(c, con_, rid, reg))
    return con, res


def test_identity_agent_proposes_and_rules_decide(generated):
    con, res = run_with_identity(generated, CaseModel())
    assert res.status == "done"
    agents = dict(con.execute("SELECT agent, COUNT(*) FROM proposals GROUP BY 1").fetchall())
    # register and client money cases (deposits too) stay with code; so do the two files with columns
    # not carried over (landlords: Company Status, Correspondence Address; properties: Area, Property Type)
    assert agents == {"identity": 17, "rules": 9}
    by_type = {}
    for _, t, s in res.cases:
        by_type.setdefault(t, set()).add(s)
    assert by_type["duplicate_landlord"] == {"applied"} and by_type["joint_tenant_cell"] == {"applied"}
    assert by_type["similar_landlords"] == {"no_action"}
    calls = con.execute("SELECT role, model, ok FROM llm_calls").fetchall()
    assert {(r, m, ok) for r, m, ok in calls} == {("identity", "deepseek-flash", 1)} and len(calls) == 17


def test_identity_failure_flags_the_case_never_guesses(generated):
    con, res = run_with_identity(generated, lambda u, h, b: reply("not json"))
    # every case went to a person: SPEC §7 Too many doubts stops the run before staging and import
    assert res.status == "stopped" and res.stop_reason.startswith("too many doubts:")
    statuses = {s for _, t, s in res.cases}
    assert statuses == {"flagged"}                      # every case, including the register ones
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0
    reasons = [r for (r,) in con.execute("SELECT rationale FROM proposals WHERE agent = 'identity'")]
    assert all("no usable answer" in r for r in reasons)


def test_a_wrong_from_value_is_flagged_not_written(run_a):
    assert rules.set_field_mismatch(run_a, "run-0001", "tenancies:T-027",
                                    [{"field": "status", "from": "ended", "to": "current"}])
    assert rules.set_field_mismatch(run_a, "run-0001", "tenancies:T-027",
                                    [{"field": "colour", "from": None, "to": "red"}])
    assert rules.set_field_mismatch(run_a, "run-0001", "tenancies:T-027",
                                    [{"field": "status", "from": "current", "to": "ended"}]) is None


def test_a_made_up_ref_gets_one_retry_then_the_case_is_flagged(generated, run_a):
    from letmiga.checks import joint_tenants
    [f] = joint_tenants([{"id": "TN-007", "full_name": "Isaac Doyle & Harry Burton"}])
    made_up = {"action": "split", "records": ["tenants:TN-007"], "survivor": None,
               "changes": [{"field": "full_name", "into": ["Isaac Doyle", "Harry Burton"]}],
               "rationale": "two people", "evidence": [{"kind": "fact", "ref": "facts:TN-007", "supports": "for"}],
               "confidence": "medium", "missing": None}
    fixed = made_up | {"evidence": [{"kind": "row", "ref": "tenants:TN-007", "supports": "for"}]}
    answers = [reply(json.dumps(made_up)), reply(json.dumps(fixed))]
    seen = []

    def model(url, headers, body):
        seen.append(body["messages"][-1]["content"])
        return answers.pop(0)

    c = llm.LLMClient(env=dict(ENV), transport=model, trace_dir=None)
    body, _ = identity_role.LLMIdentity(c, run_a, "run-0001").propose(f)
    assert body == fixed and "facts:TN-007 was not given" in seen[1]

    c2 = llm.LLMClient(env=dict(ENV), transport=lambda u, h, b: reply(json.dumps(made_up)), trace_dir=None)
    with pytest.raises(llm.InvalidOutput):
        identity_role.LLMIdentity(c2, run_a, "run-0001").propose(f)


def test_a_doubt_found_by_the_checks_is_never_overruled(generated):
    """SPEC §11 #4: a doubt the checks leave for a person (a note against data that does not settle it).
    Even a confident keep_separate is flagged."""

    class SureModel(CaseModel):
        def __call__(self, url, headers, body):
            msgs = body["messages"]
            case = json.loads(msgs[1]["content"].split("<case>\n", 1)[1].split("\n</case>")[0])
            if case["case_type"] == "unit_variant":
                return reply(json.dumps({"action": "keep_separate", "records": case["records"], "survivor": None,
                                         "changes": [], "rationale": "two flats",
                                         "evidence": [{"kind": "row", "ref": case["records"][0], "supports": "for"}],
                                         "confidence": "high", "missing": None}))
            return super().__call__(url, headers, body)

    from letmiga.checks import Evidence, Finding
    con = db.connect(":memory:")
    f = Finding("unit_variant", ["properties:P-1", "properties:P-2"], [Evidence("row", "properties:P-1", "x")],
                details={"needs_person": ["a note says P-2 was entered by mistake, but it has a tenancy"]})
    c = llm.LLMClient(env=dict(ENV), transport=SureModel(), trace_dir=None)
    asked = orchestrator.ask_proposals(con, "run-0001", [orchestrator.OpenCase("C-0001", f)],
                                       identity_role.LLMIdentity(c, con, "run-0001"))
    con.execute("INSERT INTO runs (run_id, source_folder, started_at, status) VALUES ('run-0001', 'x', 't', 'running')")
    con.execute("INSERT INTO cases VALUES ('run-0001', 'C-0001', 'unit_variant', 'open', 'checks')")
    props = orchestrator.propose(con, "run-0001", asked)
    orchestrator.decide(con, "run-0001", props, NOW)
    row = con.execute("SELECT status FROM cases").fetchone()[0]
    rule = con.execute("SELECT rule_applied FROM proposals").fetchone()[0]
    assert row == "flagged" and "a person must decide" in rule


# --- cases in parallel ------------------------------------------------------------------

class SlowCaseModel(CaseModel):
    """Answers late and in a scrambled order, to show the result does not depend on timing."""

    def __init__(self, delays):
        self.delays = delays

    def __call__(self, url, headers, body):
        import time
        case = json.loads(body["messages"][1]["content"].split("<case>\n", 1)[1].split("\n</case>")[0])
        time.sleep(self.delays.get(case["records"][0], 0.0))
        return super().__call__(url, headers, body)


def test_parallel_cases_give_the_same_result_as_one_by_one(generated):
    import random
    rnd = random.Random(7)
    delays = {r: rnd.uniform(0, 0.05) for r in ("landlords:L-006", "landlords:L-007", "properties:P-004",
                                                 "tenants:TN-007", "tenancies:T-027", "properties:P-014")}
    con_p, res_p = run_with_identity(generated, SlowCaseModel(delays))
    c = llm.LLMClient(env=dict(ENV), transport=CaseModel(), trace_dir=None)
    c.config = dict(c.config) | {"parallel": {"identity": 1}}
    con_s = db.connect(":memory:")
    res_s = orchestrator.run_folder(
        con_s, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE), llm=c,
        registry=replay(generated / "registry.json"),
        identity=lambda con_, rid, reg: identity_role.LLMIdentity(c, con_, rid, reg))
    assert res_p.cases == res_s.cases
    q = "SELECT proposal_id, case_id, action, outcome FROM proposals ORDER BY proposal_id"
    assert [tuple(r) for r in con_p.execute(q)] == [tuple(r) for r in con_s.execute(q)]
    q = "SELECT change_id, op, target_table, target_id, field, new_value FROM journal ORDER BY change_id"
    assert [tuple(r) for r in con_p.execute(q)] == [tuple(r) for r in con_s.execute(q)]
    assert con_p.execute("SELECT COUNT(*) FROM llm_calls WHERE role = 'identity'").fetchone()[0] == 17


def test_kill_switch_stops_all_parallel_cases_at_once(generated):
    import threading
    import time
    switch = {"on": False}

    def hang(url, headers, body):
        time.sleep(30)

    c = llm.LLMClient(env=dict(ENV), transport=hang, trace_dir=None)
    con = db.connect(":memory:")
    threading.Timer(0.3, lambda: switch.update(on=True)).start()
    t0 = time.monotonic()
    res = orchestrator.run_folder(
        con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE), llm=c,
        killed=lambda: switch["on"],
        identity=lambda con_, rid, reg: identity_role.LLMIdentity(c, con_, rid, reg))
    assert time.monotonic() - t0 < 3
    assert res.status == "stopped" and "kill switch" in res.stop_reason
    assert con.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0


# --- SPEC §9 Our existing data: find_in_ours, read-only, and a person decides ------------

def ours_store():
    from letmiga.sandbox import Store
    s = Store()
    s.load_ours({"landlords": [
        {"id": "OL-1", "kind": "person", "full_name": "Ann Lee", "email": "ann@x.example.com", "phone": "",
         "postcode": "BS1 1AA", "bank": "11-22-33 12345678", "company_number": "", "updated_at": "2025-01-01"}]
        + [{"id": f"OL-S{i}", "full_name": "John Smith", "updated_at": "2025-01-01"} for i in range(60)]})
    return s


def test_find_in_ours_masks_bank_details_and_remembers_refs(run_a):
    from letmiga.handover import local_target
    from letmiga.our_data import lookup
    t = identity_role.Tools(run_a, "run-0001", ours=lookup(local_target(ours_store())))
    [r] = t.find_in_ours("landlords", "email", " ANN@X.example.com ")
    assert r["ref"] == "ours:landlords:OL-1" and r["bank"] == "…5678" and "12345678" not in json.dumps(r)
    assert "ours:landlords:OL-1" in t.seen
    assert "error" in t.find_in_ours("landlords", "name", "John Smith")       # names no one
    assert "error" in t.find_in_ours("landlords", "address", "x")
    assert "error" in t.find_in_ours("ledger", "email", "x")
    assert "error" in identity_role.Tools(run_a, "run-0001").find_in_ours("landlords", "email", "ann@x.example.com")


class OursModel(CaseModel):
    """For a 'maybe ours' case: look our data up by name, then recommend a link."""

    def __call__(self, url, headers, body):
        import re
        msgs = body["messages"]
        case = json.loads(msgs[1]["content"].split("<case>\n", 1)[1].split("\n</case>")[0])
        if case["case_type"] != "maybe_in_ours":
            return super().__call__(url, headers, body)
        if msgs[-1]["role"] == "user":
            name = re.search(r"full_name '([^']+)'", case["evidence"][0]["summary"]).group(1)
            return reply(None, [{"id": "t1", "type": "function", "function": {
                "name": "find_in_ours", "arguments": json.dumps({"table": "landlords", "by": "name", "value": name})}}])
        found = json.loads(msgs[-1]["content"])
        return reply(json.dumps({"action": "link", "records": case["records"], "survivor": found[0]["ref"],
                                 "changes": [], "rationale": "same name and postcode as our client",
                                 "evidence": [{"kind": "row", "ref": found[0]["ref"], "supports": "for"}],
                                 "confidence": "medium", "missing": "no strong key in common"}))


def test_the_agent_recommends_a_link_and_a_person_decides(generated):
    from letmiga.generator.ours import build_ours
    from letmiga.generator.portfolio import build
    from letmiga.handover import local_target
    from letmiga.sandbox import Store
    data, answer = build_ours(build())
    store = Store()
    store.load_ours(data)
    before = store.handle("GET", "/ours?table=landlords", None)[1]
    c = llm.LLMClient(env=dict(ENV), transport=OursModel(), trace_dir=None)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(
        con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE), llm=c,
        registry=replay(generated / "registry.json"), target=local_target(store), auto_import=False,
        identity=lambda con_, rid, reg: identity_role.LLMIdentity(c, con_, rid, reg))
    look = next(e for e in answer["expected"] if e["case"] == "look_alike")
    rid = look["incoming"].split(":")[1]
    agent, action, rule, status = con.execute(
        "SELECT p.agent, p.action, p.rule_applied, c.status FROM proposals p JOIN cases c USING (run_id, case_id) "
        "JOIN case_records r USING (run_id, case_id) WHERE c.case_type = 'maybe_in_ours' AND r.record_id = ?",
        (rid,)).fetchone()
    assert agent == "identity" and action == "link" and status == "flagged" and "a person must decide" in rule
    assert con.execute("SELECT COUNT(*) FROM our_links WHERE source_id = ?", (rid,)).fetchone()[0] == 0
    # the strong-key cases stay with code; our data is unchanged
    agents = {a for (a,) in con.execute("SELECT DISTINCT p.agent FROM proposals p JOIN cases c USING (run_id, case_id) "
                                        "WHERE c.case_type IN ('in_ours', 'differs_from_ours', 'ours_duplicate')")}
    assert agents == {"rules"}
    assert store.handle("GET", "/ours?table=landlords", None)[1] == before
