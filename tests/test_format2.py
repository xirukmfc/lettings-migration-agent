"""Format 2 (SPEC §10): contacts with a role column (split_by), weekly rent, ISO dates,
other labels. Nothing in the agent code knows the format: these tests feed it saved Mapper
answers, as the Mapper would give them."""

import json
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator, transforms
from letmiga.checks import is_deposit_entry
from letmiga.generator.cli import main as generate
from letmiga.registry import replay

NOW = "2026-11-28T12:00:00+00:00"
FIX2 = Path(__file__).parent / "fixtures" / "format2_field_map.json"


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen2")
    assert generate(["--format", "format2", "--out", str(out)]) == 0
    return out


@pytest.fixture(scope="module")
def run_a(generated):
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format2" / "handover_A", NOW, normalize.fixture_mapper(FIX2),
                                  registry=replay(generated / "registry.json"))
    return con, res


def test_generator_writes_one_contacts_file_with_roles(generated):
    import csv
    rows = list(csv.DictReader(open(generated / "format2" / "handover_A" / "contacts.csv")))
    roles = {r["role"] for r in rows}
    assert roles == {"LL", "TN"} and len(rows) == 60 + 150
    t = next(csv.DictReader(open(generated / "format2" / "handover_A" / "tenancies.csv")))
    assert "rent_pw" in t and len(t["begins"]) == 10 and t["begins"][4] == "-"


def test_contacts_are_split_by_role_into_landlords_and_tenants(run_a):
    con, res = run_a
    assert res.status == "done"
    assert [p.error for p in res.parse.problems] == ["row not routed: a total line, not a record"]
    n = lambda t: con.execute(f"SELECT COUNT(*) FROM norm_{t}").fetchone()[0]
    assert (n("landlords"), n("tenants"), n("tenancy_tenants")) == (60, 150, 150)
    assert con.execute("SELECT COUNT(*) FROM norm_landlords WHERE id LIKE 'TN-%'").fetchone()[0] == 0
    assert con.execute("SELECT kind FROM norm_landlords WHERE id = 'L-001'").fetchone()[0] == "person"


def test_weekly_rent_becomes_the_true_monthly_rent(run_a, generated):
    from letmiga.generator.portfolio import build
    con, _ = run_a
    truth = {t.ref: t.rent_monthly for t in build(json.loads((generated / "answers.json").read_text())["seed"]).tenancies}
    got = dict(con.execute("SELECT id, rent_monthly FROM norm_tenancies").fetchall())
    assert got == truth


def test_the_same_checks_find_the_same_errors(run_a):
    con, res = run_a
    found = {}
    for _, t, s in res.cases:
        found[t] = found.get(t, 0) + 1
    assert found["duplicate_landlord"] == 3 and found["duplicate_property"] == 3
    assert found["deposit_mismatch"] == 2 and found["expired_tenancy"] == 2
    assert "joint_tenant_cell" not in found          # format 2 writes joint tenants as rows


def test_a_role_not_in_split_by_is_rejected_and_counted(tmp_path):
    (tmp_path / "c.csv").write_text("id,role,name\nL1,LL,Ann Lee\nT1,TN,Bob Lee\nX1,ZZ,Who Knows\n")
    ans = {"file_kind": "contacts", "split_by": {"field": "role", "values": {"LL": "landlords", "TN": "tenants"}},
           "mappings": [{"source_field": s, "target": t, "transform": "none", "confidence": 1} for s, t in
                        [("id", "landlords.id"), ("name", "landlords.full_name"), ("id", "tenants.id"),
                         ("name", "tenants.full_name")]]}
    (tmp_path / "b.csv").write_text("Date,Balance\n01/05/2026,0.00\n")
    bank = {"file_kind": "balances", "mappings": [
        {"source_field": "Date", "target": "balances.statement_date", "transform": "date_dmy", "confidence": 1},
        {"source_field": "Balance", "target": "balances.closing_balance", "transform": "pounds_to_pence",
         "confidence": 1}]}
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: {"c.csv": ans, "b.csv": bank}.get(name))
    assert [tuple(r) for r in con.execute("SELECT id, full_name FROM norm_landlords")] == [("L1", "Ann Lee")]
    assert [tuple(r) for r in con.execute("SELECT id FROM norm_tenants")] == [("T1",)]
    assert any("row not routed" in p.error and p.value == "ZZ" for p in res.parse.problems)
    c = res.conservation
    assert c.ok and (c.records_in, c.rejected) == (4, 1)


def test_a_split_by_on_a_missing_column_maps_nothing(tmp_path):
    (tmp_path / "c.csv").write_text("id,name\nL1,Ann Lee\n")
    ans = {"file_kind": "contacts", "split_by": {"field": "role", "values": {"LL": "landlords"}},
           "mappings": [{"source_field": "id", "target": "landlords.id", "transform": "none", "confidence": 1}]}
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: ans)
    assert any("split_by field not in the file" in p.error for p in res.parse.problems)
    assert con.execute("SELECT COUNT(*) FROM norm_landlords").fetchone()[0] == 0


@pytest.mark.parametrize("word,status", [("Active", "current"), ("LIVE", "current"), ("Terminated", "ended"),
                                         ("Ended", "ended"), ("holding over", "holding over")])
def test_status_words_from_other_systems(word, status):
    assert transforms.to_type(word, "status") == status


@pytest.mark.parametrize("kind,yes", [("DEP_BF", True), ("DEP_TO_SCHEME", True), ("RENT_IN", False),
                                      ("MISC_IN", False), ("deposits returned", True)])
def test_deposit_entry_words(kind, yes):
    assert is_deposit_entry({"entry_type": kind}) is yes


def test_mapper_sees_rows_from_across_the_file_and_a_column_profile():
    rows = [{"id": f"L{i}", "role": "LL"} for i in range(60)] + [{"id": f"T{i}", "role": "TN"} for i in range(150)]
    sample = normalize.spread_sample(rows)
    assert len(sample) == 20 and {r["role"] for r in sample} == {"LL", "TN"}
    p = normalize.profile(rows, ["id", "role"])
    assert p["role"] == {"filled": 210, "empty": 0, "distinct": 2, "values": {"TN": 150, "LL": 60}}
    assert "values" not in p["id"] and p["id"]["distinct"] == 210


def test_llm_mapper_gets_the_profile_in_its_message(generated):
    from letmiga import llm
    from letmiga.agents.mapper import LLMMapper
    seen = []

    def model(url, headers, body):
        seen.append(body["messages"][1]["content"])
        return 200, {"choices": [{"message": {"role": "assistant", "content": json.dumps(
            {"file_kind": "unknown", "mappings": [], "split_by": None, "unmapped_fields": []})}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    c = llm.LLMClient(env={"OPENAI_API_KEY": "sk-openai-test-secret-0000000000"}, transport=model, trace_dir=None)
    con = db.connect(":memory:")
    orchestrator.run_folder(con, generated / "format2" / "handover_A", NOW, LLMMapper(c), llm=c)
    contacts = next(m for m in seen if m.startswith("File name: contacts.csv"))
    assert '"role": {"filled": 210' in contacts and '"TN": 150' in contacts
