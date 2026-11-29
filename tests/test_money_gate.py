"""Money gate. SPEC §7 Reconciliation: any difference stops the run.
Compared over a comparable period: ledger up to each statement date."""

import json
from pathlib import Path

import pytest

from letmiga import db, normalize, orchestrator
from letmiga.generator.cli import main as generate
from letmiga.money_gate import Balance, Entry, decide

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"


def E(i, d, amount):
    return Entry(f"E{i}", d, amount)


def B(d, pence, account="Client"):
    return Balance(f"B-{d}-{account}", account, d, pence)


LEDGER = [E(1, "2026-05-01", 10000), E(2, "2026-06-01", 5000), E(3, "2026-07-01", -3000)]  # 120.00


# --- decide(): the rule as a plain function --------------------------------------------

def test_full_statement_that_matches_passes():
    g = decide(LEDGER, [B("2026-07-01", 12000)])
    assert (g.passed, g.verdict, g.coverage) == (True, "match", "full")
    assert g.ledger_period == ("2026-05-01", "2026-07-01")


def test_one_penny_difference_stops():
    g = decide(LEDGER, [B("2026-07-01", 11999)])
    assert (g.passed, g.verdict) == (False, "no_match")
    assert g.latest.difference_pence == 1
    assert "difference 1p at 2026-07-01" in g.reason()


def test_entries_after_statement_are_not_counted_but_listed_unconfirmed():
    # bank statement on 15 June: E3 (1 July) is not in the bank balance yet
    g = decide(LEDGER, [B("2026-06-15", 15000)])
    assert (g.passed, g.verdict, g.coverage) == (True, "match", "partial")
    assert (g.unconfirmed, g.unconfirmed_pence) == (["E3"], -3000)


def test_entry_on_the_statement_date_is_counted():
    g = decide(LEDGER, [B("2026-06-01", 15000)])
    assert g.passed and g.unconfirmed == ["E3"]


def test_statement_later_than_ledger_is_full():
    g = decide(LEDGER, [B("2026-11-20", 12000)])
    assert (g.passed, g.coverage) == (True, "full")


def test_several_dates_all_match():
    g = decide(LEDGER, [B("2026-05-31", 10000), B("2026-06-30", 15000), B("2026-07-31", 12000)])
    assert (g.passed, g.verdict) == (True, "match")
    assert [p.as_of for p in g.points] == ["2026-05-31", "2026-06-30", "2026-07-31"]


def test_early_dates_match_late_do_not_is_partial_match_and_stops_at_first_bad_date():
    g = decide(LEDGER, [B("2026-05-31", 10000), B("2026-06-30", 15000), B("2026-07-31", 12500)])
    assert (g.passed, g.verdict) == (False, "partial_match")
    assert "at 2026-07-31" in g.reason()


def test_no_date_matches_is_no_match():
    g = decide(LEDGER, [B("2026-05-31", 1), B("2026-07-31", 2)])
    assert g.verdict == "no_match" and not g.passed


def test_accounts_on_the_same_date_are_added_up():
    g = decide(LEDGER, [B("2026-07-01", 8000, "Current"), B("2026-07-01", 4000, "Deposit")])
    assert g.passed and g.points[0].bank_pence == 12000


def test_undated_balance_is_compared_with_whole_ledger():
    g = decide(LEDGER, [Balance("B1", "Client", None, 12000)])
    assert (g.passed, g.coverage) == (True, "unknown")


@pytest.mark.parametrize("entries,balances,why", [
    (LEDGER + [E(4, "2026-07-02", None)], [B("2026-07-31", 12000)], "without a readable amount"),
    (LEDGER + [E(4, None, 500)], [B("2026-07-31", 12500)], "without a readable date"),
    (LEDGER, [], "no bank balance"),
    (LEDGER, [Balance("B1", "Client", "2026-07-31", None)], "bank balances without a readable amount"),
    (LEDGER, [B("2026-07-31", 12000), Balance("B2", "x", None, 0)], "some bank balances have a date"),
])
def test_what_cannot_be_read_blocks_the_gate(entries, balances, why):
    g = decide(entries, balances)
    assert (g.passed, g.verdict) == (False, "blocked")
    assert why in g.reason()


def test_unreadable_amount_blocks_even_when_the_rest_would_match():
    # the readable entries add up to the bank: still blocked, nothing is guessed
    g = decide(LEDGER + [E(4, "2026-07-02", None)], [B("2026-07-31", 12000)])
    assert g.verdict == "blocked"


# --- the generated packages: A passes, B stops (SPEC §11 #9) ---------------------------

@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out


def run_package(generated, pkg):
    con = db.connect(":memory:")
    res = orchestrator.run_folder(con, generated / "format1" / f"handover_{pkg}", NOW,
                                  normalize.fixture_mapper(FIXTURE))
    return con, res


def test_package_a_passes(generated):
    con, res = run_package(generated, "A")
    assert res.status == "done"
    row = con.execute("SELECT * FROM money_gate").fetchone()
    assert (row["passed"], row["verdict"], row["coverage"], row["difference_pence"]) == (1, "match", "full", 0)


def test_package_b_stops_with_the_planted_difference(generated):
    answers = json.loads((generated / "answers.json").read_text())["packages"]["B"]
    con, res = run_package(generated, "B")
    assert res.status == "stopped"
    run = con.execute("SELECT status, stop_reason FROM runs").fetchone()
    assert run["status"] == "stopped"
    assert f"difference {answers['difference_pence']}p" in run["stop_reason"]
    row = con.execute("SELECT * FROM money_gate").fetchone()
    assert (row["passed"], row["verdict"]) == (0, "no_match")
    assert (row["ledger_pence"], row["bank_pence"]) == (answers["ledger_total_pence"], answers["bank_pence"])


# --- the command line makes the result hard to miss ------------------------------------

def test_cli_ends_with_the_result_and_exit_code(generated, tmp_path, capsys, sandbox_url):
    from letmiga.cli import main
    db_path = str(tmp_path / "t.db")
    base = ["run", "--field-map", str(FIXTURE), "--db", db_path, "--target", sandbox_url,
            "--registry", "replay", "--registry-file", str(generated / "registry.json")]   # never the repo's own
    assert main(base[:1] + [str(generated / "format1" / "handover_A")] + base[1:]) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "DONE run-0001"
    assert main(base[:1] + [str(generated / "format1" / "handover_B")] + base[1:]) == 1
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert last.startswith("STOPPED run-0002: money gate no_match") and "difference 25000p" in last


def test_cli_says_when_the_recorded_register_answers_are_missing(generated, tmp_path, capsys, sandbox_url):
    """Found by CI on a clean machine: without the replay file every register check is silent,
    every company and property goes to a person, and the run stops as too many doubts."""
    from letmiga.cli import main
    main(["run", str(generated / "format1" / "handover_A"), "--field-map", str(FIXTURE),
          "--db", str(tmp_path / "t.db"), "--target", sandbox_url,
          "--registry", "replay", "--registry-file", str(tmp_path / "none.json")])
    out = capsys.readouterr().out
    assert "warning: no recorded register answers at" in out and "Run the generator first" in out
    assert out.strip().splitlines()[-1].startswith("STOPPED run-0001: too many doubts:")



def test_cli_without_field_map_and_without_key_says_so(generated, tmp_path, capsys, monkeypatch):
    from letmiga import llm
    from letmiga.cli import main
    monkeypatch.setattr(llm, "load_env", lambda *a, **k: {})  # no keys at all
    code = main(["run", str(generated / "format1" / "handover_A"), "--db", str(tmp_path / "t.db")])
    assert code == 1
    assert "no LLM key" in capsys.readouterr().out.strip().splitlines()[-1]
