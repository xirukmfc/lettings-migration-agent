"""The Money agent, offline. SPEC §5 (only when reconciliation fails, no action), §6 Money code
checks (entries exist, their sum equals explained_pence; code does the arithmetic)."""

import json
from pathlib import Path

import pytest

from letmiga import db, llm, normalize, orchestrator
from letmiga.agents import money as money_role
from letmiga.generator.cli import main as generate

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"
ENV = {"OPENAI_API_KEY": "sk-openai-test-secret-0000000000", "DEEPSEEK_API_KEY": "sk-deepseek-test-1111111111"}


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def reply(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return 200, {"choices": [{"message": msg}], "usage": {"prompt_tokens": 600, "completion_tokens": 90}}


class Detective:
    """Asks for entries with no tenancy, then explains with what the tool returned."""

    def __init__(self, claim_pence=None):
        self.found, self.claim = None, claim_pence

    def __call__(self, url, headers, body):
        msgs = body["messages"]
        if msgs[-1]["role"] == "user":
            return reply(None, [{"id": "t1", "type": "function", "function": {
                "name": "ledger_query", "arguments": json.dumps({"unallocated": True})}}])
        rows = json.loads(msgs[-1]["content"])
        total = sum(r["amount_pence"] for r in rows)
        return reply(json.dumps({"explained": True, "cause_type": "unallocated_payment",
                                 "explanation": "A receipt with no tenancy is in the ledger but not in the bank.",
                                 "entries": [r["ref"] for r in rows],
                                 "explained_pence": self.claim if self.claim is not None else total,
                                 "remaining_pence": 0}))


def run(generated, pkg, model):
    c = llm.LLMClient(env=dict(ENV), transport=model, trace_dir=None)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / f"handover_{pkg}", NOW,
                                  normalize.fixture_mapper(FIXTURE), llm=c,
                                  money=lambda con_, rid: money_role.LLMMoney(c, con_, rid))
    return con, res


def test_package_b_difference_is_explained_and_checked_by_code(generated):
    con, res = run(generated, "B", Detective())
    assert res.status == "stopped"                                  # still stopped: nothing is written
    assert "Money agent: unallocated_payment" in res.stop_reason
    assert "account for the whole difference" in res.stop_reason
    details = json.loads(con.execute("SELECT details FROM money_gate").fetchone()[0])
    m = details["money_agent"]
    assert m["check"]["explains_all"] and m["check"]["sum_pence"] == 25000
    assert con.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 0
    assert con.execute("SELECT role FROM llm_calls").fetchall()[0][0] == "money"


def test_wrong_arithmetic_is_caught_by_code(generated):
    con, res = run(generated, "B", Detective(claim_pence=30000))
    m = json.loads(con.execute("SELECT details FROM money_gate").fetchone()[0])["money_agent"]
    assert not m["check"]["explains_all"]
    assert "add up to 25000p, the answer says 30000p" in m["check"]["problems"][0]
    assert "the entries add up to 25000p" in res.stop_reason


def test_money_agent_is_not_called_when_the_money_reconciles(generated):
    calls = []
    con, res = run(generated, "A", lambda u, h, b: calls.append(1) or reply("{}"))
    assert res.status == "done" and calls == []


def test_money_agent_failure_keeps_the_run_stopped(generated):
    con, res = run(generated, "B", lambda u, h, b: reply("not json"))
    assert res.status == "stopped" and "money gate no_match" in res.stop_reason
    m = json.loads(con.execute("SELECT details FROM money_gate").fetchone()[0])["money_agent"]
    assert m["answer"] is None and "no usable answer" in m["check"]["problems"][0]


def test_answer_with_an_action_is_refused():
    good = {"explained": True, "cause_type": "timing", "explanation": "x", "entries": [], "explained_pence": 0,
            "remaining_pence": 0}
    assert money_role.validate(good) == []
    assert any("proposes no action" in p for p in money_role.validate(good | {"action": "set_field"}))
    assert money_role.validate(good | {"explained_pence": 250.0})


def test_ledger_tools_are_read_only_and_filter(generated):
    con = db.connect(":memory:")
    orchestrator.run_folder(con, generated / "format1" / "handover_B", NOW, normalize.fixture_mapper(FIXTURE))
    led = money_role.Ledger(con, "run-0001")
    before = con.total_changes
    orphans = led.query(unallocated=True)
    assert len(orphans) == 1 and orphans[0]["amount_pence"] == 25000 and "description" not in orphans[0]
    assert led.sum(unallocated=True) == {"count": 1, "sum_pence": 25000}
    assert led.sum(no_tenancy=True)["count"] == 605      # fees and landlord payments have no tenancy
    assert led.sum()["sum_pence"] == 24790500 and led.balances()[0]["closing_balance_pence"] == 24765500
    assert con.total_changes == before
