"""Money gate. SPEC §3 (between phase 4 and 5), §7 Reconciliation.

The ledger is compared with the bank only over a comparable period: ledger entries
up to and including each statement date, against the closing balance on that date.
Any difference, by any amount, stops the run. Plain function, no LLM (CLAUDE.md
rule 14). Integer pence only (rule 7).

Outcomes:
  coverage  full     statement date is on or after the last ledger entry
            partial  some ledger entries come after the last statement date: the
                     bank does not confirm them yet; they are listed as unconfirmed
            unknown  the balance has no date: compared with the whole ledger
  verdict   match          every statement date reconciles to the penny
            partial_match  some dates reconcile, some do not
            no_match       no date reconciles
            blocked        cannot be checked: unreadable amount or date, no balance
  passed    only for verdict 'match'
"""

from dataclasses import dataclass, field


@dataclass
class Entry:
    id: str
    entry_date: str | None  # ISO date
    amount: int | None      # pence


@dataclass
class Balance:
    id: str
    account: str | None
    statement_date: str | None
    closing_balance: int | None


@dataclass
class Point:
    as_of: str | None       # None: undated balance, whole ledger
    ledger_pence: int
    bank_pence: int

    @property
    def difference_pence(self) -> int:
        return self.ledger_pence - self.bank_pence


@dataclass
class GateResult:
    passed: bool
    verdict: str
    coverage: str | None
    points: list[Point] = field(default_factory=list)
    blocked_by: list[str] = field(default_factory=list)
    unconfirmed: list[str] = field(default_factory=list)  # ledger ids after the last statement date
    unconfirmed_pence: int = 0
    ledger_period: tuple[str, str] | None = None

    @property
    def latest(self) -> Point | None:
        return self.points[-1] if self.points else None

    def reason(self) -> str:
        """One line for runs.stop_reason and the screen."""
        if self.verdict == "blocked":
            return "money gate blocked: " + "; ".join(self.blocked_by)
        bad = [p for p in self.points if p.difference_pence != 0]
        if not bad:
            return f"money gate passed at {self.latest.as_of or 'undated balance'}"
        p = bad[0]
        return (f"money gate {self.verdict}: ledger {p.ledger_pence}p, bank {p.bank_pence}p, "
                f"difference {p.difference_pence}p at {p.as_of or 'undated balance'}")


def decide(entries: list[Entry], balances: list[Balance]) -> GateResult:
    # SPEC §7 Reconciliation. Anything we cannot read blocks the check: nothing is guessed.
    blocked = []
    no_amount = [e.id for e in entries if e.amount is None]
    no_date = [e.id for e in entries if e.entry_date is None]
    if no_amount:
        blocked.append(f"{len(no_amount)} ledger entries without a readable amount: {', '.join(no_amount[:5])}")
    if no_date:
        blocked.append(f"{len(no_date)} ledger entries without a readable date: {', '.join(no_date[:5])}")
    if not balances:
        blocked.append("no bank balance in the export")
    no_bal = [b.id for b in balances if b.closing_balance is None]
    if no_bal:
        blocked.append(f"{len(no_bal)} bank balances without a readable amount: {', '.join(no_bal[:5])}")
    dated = [b for b in balances if b.statement_date is not None]
    if dated and len(dated) != len(balances):
        blocked.append("some bank balances have a date and some do not")

    dates = sorted(e.entry_date for e in entries if e.entry_date is not None)
    period = (dates[0], dates[-1]) if dates else None
    if blocked:
        return GateResult(False, "blocked", None, blocked_by=blocked, ledger_period=period)

    # Bank side: total of all accounts on each statement date. The ledger has no account
    # field, so it is compared with the sum of the accounts.
    if dated:
        by_date: dict[str, int] = {}
        for b in dated:
            by_date[b.statement_date] = by_date.get(b.statement_date, 0) + b.closing_balance
        points = [
            Point(d, sum(e.amount for e in entries if e.entry_date <= d), bank)
            for d, bank in sorted(by_date.items())
        ]
        last = points[-1].as_of
        after = [e for e in entries if e.entry_date > last]
        coverage = "partial" if after else "full"
    else:
        points = [Point(None, sum(e.amount for e in entries), sum(b.closing_balance for b in balances))]
        after, coverage = [], "unknown"

    ok = [p.difference_pence == 0 for p in points]
    verdict = "match" if all(ok) else "partial_match" if any(ok) else "no_match"
    return GateResult(
        passed=verdict == "match", verdict=verdict, coverage=coverage, points=points,
        unconfirmed=[e.id for e in after], unconfirmed_pence=sum(e.amount for e in after),
        ledger_period=period,
    )


# --- three-way reconciliation (SPEC §7 Three-way, added 2026-11-28) ---------------------

def three_way(entries_rows: list[dict], report: list[dict], bank_pence: int | None, as_of: str | None) -> dict:
    """Bank, cashbook and the total of client ledgers at one date (RICS, Propertymark). The
    client ledgers are rebuilt from the cashbook per client; the old system's own client report
    is a fourth figure, compared client by client."""
    from .checks import client_ledgers
    landlords, deposits, unallocated = client_ledgers(entries_rows, as_of)
    cashbook = sum(e["amount"] for e in entries_rows
                   if e.get("amount") is not None and (not as_of or (e.get("entry_date") or "") <= as_of))
    clients = sum(landlords.values()) + sum(deposits.values()) + unallocated
    reported: dict[str, int] = {}
    for r in report:
        if r.get("client_id") and r.get("balance") is not None:
            reported[r["client_id"]] = reported.get(r["client_id"], 0) + r["balance"]
    differ = sorted(c for c in set(reported) | set(landlords) if c in reported and reported[c] != landlords.get(c, 0))
    return {"as_of": as_of, "bank_pence": bank_pence, "cashbook_pence": cashbook,
            "client_ledgers_pence": clients, "landlords_pence": sum(landlords.values()),
            "deposits_pence": sum(deposits.values()), "unallocated_pence": unallocated,
            "negative_clients": sorted(c for c, v in landlords.items() if v < 0),
            "report_pence": sum(reported.values()) if reported else None,
            "report_differs": differ,
            "agree": bank_pence == cashbook == clients and not differ}


# --- database edge: read norm_*, the orchestrator writes the result ---------------------

def load(con, run_id: str) -> tuple[list[Entry], list[Balance]]:
    entries = [Entry(*r) for r in con.execute(
        "SELECT id, entry_date, amount FROM norm_ledger WHERE run_id = ? ORDER BY source_file, source_row",
        (run_id,))]
    balances = [Balance(*r) for r in con.execute(
        "SELECT id, account, statement_date, closing_balance FROM norm_balances WHERE run_id = ? "
        "ORDER BY source_file, source_row", (run_id,))]
    return entries, balances
