"""Client account ledger and the planted reconciliation break (error 9)."""

from collections import defaultdict
from datetime import date, timedelta

from . import config as C
from .model import Entry

TYPE_ORDER = ["deposit_bf", "rent_receipt", "deposit_receipt", "other_receipt",
              "deposit_to_scheme", "deposit_return", "management_fee", "landlord_payment"]

UNALLOCATED = (date(2026, 9, 14), 25000, "BACS receipt ref 7741902")


def _months(start: date, end: date):
    d = start.replace(day=1)
    while d <= end:
        yield d
        d = date(d.year + d.month // 12, d.month % 12 + 1, 1)


def build_ledger(b) -> dict[str, list[Entry]]:
    rng = b.rng
    props = {p.ref: p for p in b.properties}
    leads = {t.tenancy_ref: t for t in b.tenants if t.is_lead}
    rows: list[tuple] = []   # (date, type, tenancy_ref, landlord_ref, amount, description)

    receipts = defaultdict(list)
    for t in b.tenancies:
        landlord = props[t.property_ref].landlord_ref
        surname = b.clean_names[leads[t.ref].ref].split()[-1].upper()
        for m in _months(C.WINDOW_START, C.STATEMENT_DATE):
            due = m.replace(day=t.due_day)
            if due < t.start or (t.true_status == "ended" and due > t.end):
                continue
            paid = due + timedelta(days=rng.randint(0, 3))
            if paid > C.STATEMENT_DATE:
                continue
            rows.append((paid, "rent_receipt", t.ref, landlord, t.rent_monthly,
                         f"Rent {due:%b %Y} - {surname}"))
            receipts[landlord].append((paid, t.rent_monthly))

    prev = C.WINDOW_START - timedelta(days=1)
    for m in _months(C.WINDOW_START, C.STATEMENT_DATE):
        payday = m.replace(day=C.PAYOUT_DAY)
        if payday > C.STATEMENT_DATE:
            break
        for landlord in sorted(receipts):
            total = sum(a for d, a in receipts[landlord] if prev < d <= payday)
            if not total:
                continue
            assert total * C.FEE_PERCENT % 100 == 0
            fee = total * C.FEE_PERCENT // 100
            rows.append((payday, "management_fee", "", landlord, -fee,
                         f"Management fee {C.FEE_PERCENT}% {payday:%b %Y}"))
            rows.append((payday, "landlord_payment", "", landlord, -(total - fee),
                         f"Payment to landlord {payday:%b %Y}"))
        prev = payday

    tenancies = {t.ref: t for t in b.tenancies}
    for dep in b.deposits:
        t = tenancies[dep.tenancy_ref]
        landlord = props[t.property_ref].landlord_ref
        if dep.held_by == "agent":
            if t.start < C.WINDOW_START:
                rows.append((C.WINDOW_START, "deposit_bf", t.ref, landlord, dep.amount,
                             "Deposit held b/f"))
            else:
                rows.append((t.start, "deposit_receipt", t.ref, landlord, dep.amount,
                             "Deposit received"))
        elif t.start >= C.WINDOW_START:
            rows.append((t.start, "deposit_receipt", t.ref, landlord, dep.amount, "Deposit received"))
            sent = t.start + timedelta(days=5)
            if sent <= C.STATEMENT_DATE:
                rows.append((sent, "deposit_to_scheme", t.ref, landlord, -dep.amount,
                             f"Deposit transferred to {dep.scheme}"))
    # tenancies that ended inside the window: deposit held, then returned
    for t in b.tenancies:
        if t.status == "ended" and t.end >= C.WINDOW_START:
            landlord = props[t.property_ref].landlord_ref
            rows.append((C.WINDOW_START, "deposit_bf", t.ref, landlord, t.deposit_agreed,
                         "Deposit held b/f"))
            rows.append((t.end + timedelta(days=10), "deposit_return", t.ref, landlord,
                         -t.deposit_agreed, "Deposit returned to tenant"))

    # error 13: one landlord is paid more than was received for them (an advance from the
    # pooled client account). The bank paid it too, so the ledger still reconciles.
    held = defaultdict(int)
    for d, kind, ten, ll, amount, desc in rows:
        if ll and kind in ("rent_receipt", "management_fee", "landlord_payment"):
            held[ll] += amount
    over = next(ll for ll in sorted(held) if held[ll] > 0 and ll not in b.special)
    b.special.add(over)
    overdrawn = 30000
    rows.append((date(2026, 11, 16), "landlord_payment", "", over, -(held[over] + overdrawn),
                 "Payment to landlord - advance"))
    b.plant(13, "negative_client_balance", [f"landlords:{over}"], "flag", overdrawn_pence=overdrawn,
            risk="top")

    rows.sort(key=lambda r: (r[0], TYPE_ORDER.index(r[1]), r[2], r[3]))
    ledger_a = [Entry(f"E-{i:04d}", d, ten, ll, kind, amount, desc)
                for i, (d, kind, ten, ll, amount, desc) in enumerate(rows, 1)]

    # package B: the same ledger plus one receipt with no tenancy that never hit the bank
    d, amount, desc = UNALLOCATED
    extra = Entry(f"E-{len(ledger_a) + 1:04d}", d, "", "", "other_receipt", amount, desc)
    pos = next(i for i, e in enumerate(ledger_a) if e.entry_date > d)
    ledger_b = ledger_a[:pos] + [extra] + ledger_a[pos:]
    b.unallocated = extra
    return {"A": ledger_a, "B": ledger_b}
