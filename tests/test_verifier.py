"""The Verifier, offline. SPEC §5 (after writing, fixes nothing itself), §6 (an unjustified
change is reverted and its records flagged; code keeps the run whole)."""

import json
from pathlib import Path

import pytest

from letmiga import db, llm, normalize, orchestrator
from letmiga.agents import verifier as verifier_role
from letmiga.generator.cli import main as generate

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"
ENV = {"OPENAI_API_KEY": "sk-openai-test-secret-0000000000", "DEEPSEEK_API_KEY": "sk-deepseek-test-1111111111"}


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def reply(content):
    return 200, {"choices": [{"message": {"role": "assistant", "content": content}}],
                 "usage": {"prompt_tokens": 2000, "completion_tokens": 300}}


def judge(bad_case_types=()):
    """Calls every listed change justified, except those of the given case types."""
    def model(url, headers, body):
        written = json.loads(body["messages"][1]["content"].split("<written>\n", 1)[1].split("\n</written>")[0])
        checked = [{"change_id": t["change_id"],
                    "finding": "unjustified" if t["case_type"] in bad_case_types else "justified",
                    "note": "looked"} for t in written["changes to check"]]
        return reply(json.dumps({"verdict": "revert" if bad_case_types else "ok", "checked": checked, "issues": []}))
    return model


def run(generated, model):
    c = llm.LLMClient(env=dict(ENV), transport=model, trace_dir=None)
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / "handover_A", NOW, normalize.fixture_mapper(FIXTURE),
                                  llm=c, verifier=lambda con_, rid: verifier_role.LLMVerifier(c, con_, rid))
    return con, res


def test_all_justified_changes_nothing(generated):
    con, res = run(generated, judge())
    v = con.execute("SELECT verdict, reverted, checked FROM verifications").fetchone()
    assert res.status == "done" and v["verdict"] == "ok" and json.loads(v["reverted"]) == []
    assert len(json.loads(v["checked"])) == 11                       # one main change per applied case
    assert con.execute("SELECT COUNT(*) FROM stg_landlords").fetchone()[0] == 57


def test_an_unjustified_merge_is_undone_and_its_records_flagged(generated):
    con, res = run(generated, judge({"duplicate_landlord"}))
    assert res.status == "done" and res.conservation.ok
    assert con.execute("SELECT COUNT(*) FROM stg_landlords").fetchone()[0] == 60      # merges undone
    assert con.execute("SELECT COUNT(*) FROM journal WHERE op = 'merge' AND target_table = 'landlords'"
                       ).fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM stg_properties").fetchone()[0] == 117    # others kept
    cases = dict(con.execute("SELECT case_type, status FROM cases WHERE case_type = 'duplicate_landlord'").fetchall())
    assert cases == {"duplicate_landlord": "flagged"}
    reason = con.execute("SELECT review_reason FROM stg_landlords WHERE id = 'L-006'").fetchone()[0]
    assert "SPEC §6 Verifier: unjustified" in reason
    assert json.loads(con.execute("SELECT reverted FROM verifications").fetchone()[0]) == ["C-0001", "C-0002", "C-0003"]


def test_no_usable_answer_leaves_the_changes_and_says_so(generated):
    con, res = run(generated, lambda u, h, b: reply("not json"))
    v = con.execute("SELECT verdict, error FROM verifications").fetchone()
    assert res.status == "done" and v["verdict"] == "error" and "invalid answer" in v["error"]
    assert con.execute("SELECT COUNT(*) FROM stg_landlords").fetchone()[0] == 57


def test_a_change_id_not_in_the_list_is_an_issue_not_an_action(generated):
    def model(url, headers, body):
        return reply(json.dumps({"verdict": "revert", "checked": [
            {"change_id": "CH-9999", "finding": "unjustified", "note": "?"}], "issues": []}))
    con, res = run(generated, model)
    issues = json.loads(con.execute("SELECT issues FROM verifications").fetchone()[0])
    assert any("CH-9999 is not one of the changes" in i for i in issues)
    assert any(i.startswith("not checked:") for i in issues)
    assert con.execute("SELECT COUNT(*) FROM stg_landlords").fetchone()[0] == 57


def test_verifier_answer_format_and_read_only_views(generated):
    assert verifier_role.validate({"verdict": "ok", "checked": [], "issues": []}) == []
    assert verifier_role.validate({"verdict": "fix", "checked": [], "issues": []})
    assert verifier_role.validate({"verdict": "ok", "checked": [{"change_id": "CH-1", "finding": "fine"}]})
    con, _ = run(generated, judge())
    before = con.total_changes
    v = verifier_role.Views(con, "run-0001")
    assert v.count_by_layer("landlords") == {"exported": 60, "staged": 57, "merged": 3, "created": 0}
    d = v.diff_record("landlords:L-006")
    assert d["staged"] is None and d["now_part_of"] == "L-033"
    assert len(v.sample_journal(op="merge")) == 6
    assert con.total_changes == before
