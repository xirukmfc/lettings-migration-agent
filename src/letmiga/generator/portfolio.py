"""Build the correct portfolio, then inject the planted errors (SPEC section 11).

Every planted error is recorded in `self.planted` at the moment it is
injected, so the answer file cannot drift from the data.
"""

import calendar
import random
import unicodedata
from datetime import date, timedelta

from . import config as C
from .addresses import STREET_ABBREVIATIONS, Address, load, one_line, title
from .ledger import build_ledger
from .model import Balance, Dataset, Deposit, Landlord, Property, Tenancy, Tenant
from .names import COMPANY_NAMES, FIRST_NAMES, MAIL_DOMAINS, SURNAMES
from .notes import build_notes


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def rand_date(rng: random.Random, lo: date, hi: date) -> date:
    return lo + timedelta(days=rng.randint(0, (hi - lo).days))


def ascii_slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return "".join(ch for ch in text.lower() if ch.isalnum())


def phone_digits(phone: str) -> str:
    d = "".join(ch for ch in phone if ch.isdigit())
    return "0" + d[2:] if d.startswith("44") else d


class Builder:
    def __init__(self, seed: int, addresses: list[Address]):
        self.rng = random.Random(seed)
        self.seed = seed
        self.addresses = addresses
        self.planted: list[dict] = []
        self.special: set[str] = set()     # refs already used by a planted error
        self.used_names: set[str] = set()
        self.used_emails: set[str] = set()
        self.used_phones: set[str] = set()
        self.used_accounts: set[str] = set()
        self.used_numbers: set[str] = set()
        self._mobiles = self.rng.sample(range(900000, 901000), 1000)
        self._landlines = {"BS": self.rng.sample(range(0, 1000), 1000),
                           "LE": self.rng.sample(range(0, 1000), 1000)}
        self.pools = {k: self._pool(p, n, w) for k, (p, n, w) in {
            "L": ("L", 60, 3), "P": ("P", C.PROPERTY_ROWS, 3), "T": ("T", C.TENANCIES, 3),
            "TN": ("TN", C.TENANTS, 3), "D": ("D", C.DEPOSITS, 3)}.items()}

    # ---- unique value helpers -------------------------------------------------

    def _pool(self, prefix: str, n: int, width: int):
        refs = [f"{prefix}-{i:0{width}d}" for i in range(1, n + 1)]
        self.rng.shuffle(refs)
        return iter(refs)

    def ref(self, kind: str) -> str:
        return next(self.pools[kind])

    def person_name(self, surname: str | None = None, first: str | None = None) -> tuple[str, str]:
        for _ in range(1000):
            f = first or self.rng.choice(FIRST_NAMES)
            s = surname or self.rng.choice(SURNAMES)
            if f"{f} {s}".lower() not in self.used_names:
                self.used_names.add(f"{f} {s}".lower())
                return f, s
        raise RuntimeError("ran out of names")

    def email(self, first: str, last: str) -> str:
        f, s = ascii_slug(first), ascii_slug(last)
        patterns = [f"{f}.{s}", f"{f}{s}", f"{f[0]}.{s}", f"{f}_{s}"]
        for _ in range(1000):
            local = self.rng.choice(patterns)
            if self.rng.random() < 0.3:
                local += str(self.rng.randint(1, 99))
            e = f"{local}@{self.rng.choice(MAIL_DOMAINS)}"
            if e not in self.used_emails:
                self.used_emails.add(e)
                return e
        raise RuntimeError("ran out of emails")

    def mobile(self) -> str:
        p = f"07700 {self._mobiles.pop()}"
        self.used_phones.add(phone_digits(p))
        return p

    def landline(self, postcode: str) -> str:
        area = "LE" if postcode.startswith("LE") else "BS"
        code = "0116" if area == "LE" else "0117"
        p = f"{code} 496 0{self._landlines[area].pop():03d}"
        self.used_phones.add(phone_digits(p))
        return p

    def bank(self) -> str:
        while True:
            acc = f"{self.rng.randint(10_000_000, 99_999_999)}"
            if acc not in self.used_accounts:
                self.used_accounts.add(acc)
                sc = "-".join(f"{self.rng.randint(0, 99):02d}" for _ in range(3))
                return f"{sc} {acc}"

    def company_number(self) -> str:
        while True:
            n = f"{self.rng.randint(4_000_000, 15_999_999):08d}"
            if n not in self.used_numbers:
                self.used_numbers.add(n)
                return n

    def plant(self, error: int, name: str, records: list[str], expected: str, **extra) -> None:
        entry = {"id": f"E{error:02d}-{sum(1 for p in self.planted if p['error'] == error) + 1}",
                 "error": error, "name": name, "records": records, "expected": expected,
                 "expected_without_notes": extra.pop("expected_without_notes", expected),
                 "formats": extra.pop("formats", "all"), "packages": extra.pop("packages", ["A", "B"])}
        entry.update(extra)
        self.planted.append(entry)

    # ---- build -----------------------------------------------------------------

    def run(self) -> Dataset:
        self.pick_addresses()
        self.make_landlords()
        self.make_properties()
        self.make_tenancies()
        self.make_tenants()
        self.make_deposits()
        self.inject_errors()
        self.apply_noise()
        ledger = build_ledger(self)
        bank = sum(e.amount for e in ledger["A"])
        balances = {pkg: [Balance(C.CLIENT_ACCOUNT, C.STATEMENT_DATE, bank)] for pkg in ledger}
        self.registry = self.make_registry()
        notes, facts, attempts = build_notes(self)
        ds = Dataset(self.landlords, self.properties, self.tenancies, self.tenants,
                     self.deposits, ledger, balances, notes, self.registry)
        report = self.client_report(ledger["A"])   # the report predates the unallocated receipt of B
        ds.client_balances = {pkg: report for pkg in ledger}
        from .answers import build_answers
        ds.answers = build_answers(self, ds, facts, attempts)
        return ds

    def pick_addresses(self) -> None:
        flat2 = [a for a in self.addresses if a.saon == "FLAT 2"]
        assert len(flat2) == 3, "planted error 4 needs three 'FLAT 2' rows"
        rest = [a for a in self.addresses if a not in flat2]
        self.rng.shuffle(rest)
        n_true = C.PROPERTY_ROWS - 4 - 2   # 4 duplicate rows, 2 synthetic 2A units
        self.flat2 = flat2
        self.property_addrs = flat2 + rest[: n_true - 3]
        self.landlord_addrs = rest[n_true - 3:]

    def make_landlords(self) -> None:
        rng = self.rng
        self.landlords: list[Landlord] = []
        for name in COMPANY_NAMES:
            slug = "-".join(ascii_slug(w) for w in name.split()[:2])
            e = f"accounts@{slug}.example.com"
            self.used_emails.add(e)
            ref = self.ref("L")
            self.landlords.append(Landlord(
                ref, "company", name, e, self.landline("BS"), self.bank(),
                company_number=self.company_number(), company_status="active", true_ref=ref))

        surnames = rng.sample(SURNAMES, C.PERSON_LANDLORDS)
        addrs = iter(self.landlord_addrs)
        self.persons: list[Landlord] = []
        i = 0
        while len(self.persons) < C.PERSON_LANDLORDS:
            idx = len(self.persons)
            # idx 3-4 and 5-6 are father and son pairs (planted error 2)
            if idx in (3, 5):
                first, last = self.person_name(surname=surnames[i])
                a = next(addrs)
                father = self._person(f"{first} {last}", first, last, a)
                son_name = f"{first} {last}" if idx == 3 else f"{first[0]}. {last}"
                self.used_names.add(son_name.lower())
                son = self._person(son_name, first, last, a)
                self.persons += [father, son]
            else:
                first, last = self.person_name(surname=surnames[i])
                if idx == 0:
                    initial = rng.choice("ABCDEFGHJKLMPRSTW")
                    name = f"{first} {initial} {last}"
                else:
                    name = f"{first} {last}"
                self.persons.append(self._person(name, first, last, next(addrs, None)))
            i += 1
        self.landlords += self.persons
        self.companies = self.landlords[: len(COMPANY_NAMES)]

    def _person(self, name: str, first: str, last: str, addr: Address | None) -> Landlord:
        ref = self.ref("L")
        postcode = addr.postcode if addr else ""
        line = one_line(addr) if addr else ""
        phone = self.mobile() if self.rng.random() < 0.8 else self.landline(postcode or "BS")
        return Landlord(ref, "person", name, self.email(first, last), phone, self.bank(),
                        address=line, postcode=postcode, true_ref=ref)

    def make_properties(self) -> None:
        rng = self.rng
        addrs = list(self.property_addrs)
        rng.shuffle(addrs)
        owners: list[Landlord] = list(self.landlords)
        owners += [c for c in self.companies for _ in range(4)]
        extra = len(addrs) - len(owners)
        dup_targets = self.persons[0:3]          # planted error 1 targets need >= 2 properties
        owners += dup_targets
        owners += [rng.choice(self.persons) for _ in range(extra - len(dup_targets))]
        rng.shuffle(owners)
        assert len(owners) == len(addrs)
        self.properties: list[Property] = []
        self.flat2_props: dict[str, Property] = {}
        for owner, a in zip(owners, addrs):
            p = self._property(owner.ref, a)
            if a in self.flat2:
                self.flat2_props[a.postcode] = p
        # genuine Flat 2A units next to two of the Flat 2 rows (error 4 A and trap)
        f2 = [self.flat2_props[a.postcode] for a in self.flat2]
        self.f4 = {"A": f2[0], "B": f2[1], "trap": f2[2]}
        self.f4_2a = {}
        for k in ("A", "trap"):
            self.f4_2a[k] = self._property(self.f4[k].landlord_ref, self.f4[k].addr.with_unit("FLAT 2A"))
        self.true_properties = list(self.properties)

    def _property(self, landlord_ref: str, a: Address, epc: date | None = None, true_ref: str = "") -> Property:
        ref = self.ref("P")
        if epc is None and not true_ref:
            epc = add_months(rand_date(self.rng, date(2017, 1, 1), date(2025, 12, 28)), 120)
        p = Property(ref, landlord_ref, a, epc, true_ref or ref,
                     title(a.saon), title(a.paon), title(a.street), title(a.locality),
                     title(a.town), a.postcode)
        self.properties.append(p)
        return p

    def _weekly(self, p: Property) -> int:
        k = self.rng.randint(12, 30) if p.addr.property_type == "F" else self.rng.randint(18, 40)
        return 15 * k                      # pounds; multiple of 15 so x52/12 is exact

    def _tenancy(self, p: Property, start: date, end: date, status: str, true_status: str,
                 weekly: int | None = None) -> Tenancy:
        w = weekly or self._weekly(p)
        monthly = w * 100 * 52 // 12
        assert monthly * 12 == w * 100 * 52
        t = Tenancy(self.ref("T"), p.ref, status, true_status, start, end, monthly, w * 5 * 100)
        self.tenancies.append(t)
        return t

    def _current_term(self, start: date) -> date:
        n = 1
        while add_months(start, 12 * n) - timedelta(days=1) <= C.STATEMENT_DATE:
            n += 1
        return add_months(start, 12 * n) - timedelta(days=1)

    def make_tenancies(self) -> None:
        rng = self.rng
        self.tenancies: list[Tenancy] = []
        props = list(self.true_properties)
        forced = [self.f4["A"], self.f4_2a["A"], self.f4["B"], self.f4["trap"], self.f4_2a["trap"]]
        others = [p for p in props if p not in forced]
        rng.shuffle(others)
        n_current = C.CURRENT_TENANCIES
        current_props = forced + others[: n_current - len(forced)]
        vacant = others[n_current - len(forced):]
        self.current_props = current_props

        for p in current_props:
            start = rand_date(rng, date(2021, 1, 1), date(2026, 10, 31)).replace(day=rng.randint(1, 28))
            self._tenancy(p, start, self._current_term(start), "current", "current")

        # ended tenancies on vacant properties: 5 before the ledger window, 3 inside it
        for i, p in enumerate(vacant[:C.TENANCIES - n_current]):
            if i < 5:
                start = rand_date(rng, date(2022, 1, 1), date(2024, 5, 28)).replace(day=rng.randint(1, 28))
                end = add_months(start, 12 * rng.choice([1, 2])) - timedelta(days=1)
                end = min(end, date(2026, 5, 20))
            else:
                end = rand_date(rng, date(2026, 6, 20), date(2026, 10, 15))
                start = add_months(end + timedelta(days=1), -12)
            self._tenancy(p, start, end, "ended", "ended")
        self.by_property = {t.property_ref: t for t in self.tenancies if t.status == "current"}

    def make_tenants(self) -> None:
        rng = self.rng
        self.tenants: list[Tenant] = []
        current = [t for t in self.tenancies if t.status == "current"]
        free = [t for t in current if t.property_ref not in
                {p.ref for p in [*self.f4.values(), *self.f4_2a.values()]}]
        rng.shuffle(free)
        self.joint_cell = free[:4]               # planted error 5
        self.free_tenancies = free[4:]
        counts = {t.ref: 1 for t in self.tenancies}
        for t in self.joint_cell:
            counts[t.ref] = 2
        pool = [t for t in self.tenancies if t not in self.joint_cell]
        twos = rng.sample(pool, 33)
        for t in twos:
            counts[t.ref] += 1
        for t in rng.sample(twos, 3):
            counts[t.ref] += 1
        assert sum(counts.values()) == C.TENANTS
        for t in self.tenancies:
            lead_first, lead_last = self.person_name()
            members = [(lead_first, lead_last)]
            for _ in range(counts[t.ref] - 1):
                members.append(self.person_name(surname=lead_last if rng.random() < 0.5 else None))
            rows = []
            for j, (f, s) in enumerate(members):
                lead = j == 0
                email = self.email(f, s) if lead or rng.random() < 0.8 else ""
                phone = self.mobile() if lead or rng.random() < 0.7 else ""
                rows.append(Tenant(self.ref("TN"), t.ref, f"{f} {s}", email, phone, lead))
            if t in self.joint_cell:
                rows[0].cell_partner = rows[1].ref
            self.tenants += rows

    def make_deposits(self) -> None:
        rng = self.rng
        self.deposits: list[Deposit] = []
        current = [t for t in self.tenancies if t.status == "current"]
        self.no_deposit = self.free_tenancies[:2]
        for t in self.no_deposit:
            t.deposit_agreed = None
        self.free_tenancies = self.free_tenancies[2:]
        used_reg: set[str] = set()
        for t in current:
            if t.deposit_agreed is None:
                continue
            scheme = rng.choice(["DPS", "TDS", "mydeposits"])
            held = "scheme" if scheme == "DPS" else "agent"
            while True:
                reg = {"DPS": f"DPS{rng.randint(1_000_000, 9_999_999)}",
                       "TDS": f"TDS-{rng.randint(100_000, 999_999)}",
                       "mydeposits": f"MYD{rng.randint(10_000_000, 99_999_999)}"}[scheme]
                if reg not in used_reg:
                    used_reg.add(reg)
                    break
            self.deposits.append(Deposit(self.ref("D"), t.ref, t.deposit_agreed, scheme, reg, held))
        assert len(self.deposits) == C.DEPOSITS

    # ---- planted errors ---------------------------------------------------------

    def take_free_tenancy(self) -> Tenancy:
        t = self.free_tenancies.pop()
        self.special.add(t.ref)
        return t

    def prop(self, ref: str) -> Property:
        return next(p for p in self.properties if p.ref == ref)

    def landlord(self, ref: str) -> Landlord:
        return next(l for l in self.landlords if l.ref == ref)

    def inject_errors(self) -> None:
        self.inject_1_duplicate_landlords()
        self.inject_2_father_and_son()
        self.inject_3_property_spellings()
        self.inject_4_flat_2a()
        self.inject_5_joint_cells()
        self.inject_6_weekly_rent()
        self.inject_7_deposit_mismatch()
        self.inject_8_expired_current()
        self.inject_11_epc()
        self.inject_12_dissolved()
        self.inject_15_unprotected_deposit()
        # error 16 lives in the format description (debit/credit columns, a TOTAL row)
        self.plant(16, "messy_accounting_export", ["ledger:*"], "reconcile", formats=["format2"],
                   when={"ledger_total_row": True, "ledger_two_columns": True},
                   detail="money in and out in two columns and a TOTAL row: one signed amount, total skipped")

    def inject_1_duplicate_landlords(self) -> None:
        self.dup_landlords = []
        for i, true in enumerate(self.persons[0:3]):
            first, *_, last = true.name.split()
            sort_code, account = true.bank.split()
            if i == 0:
                name, phone, postcode = f"{first[0]}. {last}", "", true.postcode
                email = true.email.capitalize()
                bank = f"{sort_code.replace('-', '')} {account}"
            elif i == 1:
                name, postcode = f"{last.upper()}, {first}", ""
                email = true.email.upper()
                d = phone_digits(true.phone)
                phone = f"+44 {d[1:5]} {d[5:]}" if d.startswith("07") else d
                bank = f"{sort_code.replace('-', ' ')} {account}"
            else:
                name, postcode = true.name.lower(), true.postcode
                email = f" {true.email}"
                phone = self.landline(true.postcode or "BS")
                bank = f"{sort_code}-{account}"
            dup = Landlord(self.ref("L"), "person", name, email, phone, bank,
                           address=true.address if postcode else "", postcode=postcode,
                           true_ref=true.ref)
            self.landlords.append(dup)
            # re-point one of the true landlord's let properties to the duplicate row
            owned = [p for p in self.true_properties if p.landlord_ref == true.ref
                     and p.ref in self.by_property and p.ref not in self.special
                     and self.by_property[p.ref] in self.free_tenancies]
            moved = owned[0]
            moved.landlord_ref = dup.ref
            self.special.add(moved.ref)
            self.free_tenancies.remove(self.by_property[moved.ref])
            self.special |= {true.ref, dup.ref}
            self.dup_landlords.append((true, dup, moved))
            self.plant(1, "duplicate_landlord", [f"landlords:{true.ref}", f"landlords:{dup.ref}"],
                       "merge", survivor=f"landlords:{true.ref}",
                       strong_keys=["email", "bank_key"] + (["phone"] if i == 1 else []),
                       repointed=[f"properties:{moved.ref}"])

    def inject_2_father_and_son(self) -> None:
        self.father_son = []
        for k in (3, 5):
            father, son = self.persons[k], self.persons[k + 1]
            self.special |= {father.ref, son.ref}
            self.father_son.append((father, son))
            self.plant(2, "false_duplicate_landlord",
                       [f"landlords:{father.ref}", f"landlords:{son.ref}"], "keep_separate",
                       note=k == 3)

    def inject_3_property_spellings(self) -> None:
        self.dup_props = []
        candidates = [p for p in self.true_properties if p.addr.saon
                      and any(ch.isalpha() for ch in p.addr.paon)
                      and p.ref in self.by_property and p.ref not in self.special
                      and self.by_property[p.ref] in self.free_tenancies]
        for i, true in enumerate(candidates[:3]):
            a = true.addr
            street = " ".join(STREET_ABBREVIATIONS.get(w, w) for w in a.street.split())
            dup = self._property(true.landlord_ref, a, epc=true.epc_valid_until, true_ref=true.ref)
            if i == 0:
                dup.unit, dup.building, dup.street = a.saon, a.paon, street
                dup.postcode = a.postcode.replace(" ", "")
            elif i == 1:
                dup.unit = a.saon.split()[-1]
                dup.street = title(street)
                dup.postcode = a.postcode.lower()
            else:
                dup.unit = title(a.saon).replace("Apartment", "Apt").replace("Flat", "Flat ")
                dup.building, dup.street = a.paon.lower(), street.lower()
            t = self.by_property[true.ref]
            self.free_tenancies.remove(t)
            if i == 0:                       # the live tenancy sits on the misspelt row
                t.property_ref = dup.ref
            self.special |= {true.ref, dup.ref}
            self.dup_props.append((true, dup))
            self.plant(3, "duplicate_property", [f"properties:{true.ref}", f"properties:{dup.ref}"],
                       "merge", survivor=f"properties:{true.ref}",
                       repointed=[f"tenancies:{t.ref}"] if i == 0 else [])

    def inject_4_flat_2a(self) -> None:
        b = self.f4["B"]
        mistake = self._property(b.landlord_ref, b.addr.with_unit("FLAT 2A"), true_ref=b.ref)
        mistake.epc_valid_until = None
        self.f4_2a["B"] = mistake
        for k in ("A", "B", "trap"):
            self.special |= {self.f4[k].ref, self.f4_2a[k].ref}
        pair = lambda k: [f"properties:{self.f4[k].ref}", f"properties:{self.f4_2a[k].ref}"]
        self.plant(4, "flat_2_vs_2a", pair("A"), "keep_separate", variant="A",
                   detail="both units have a live tenancy")
        self.plant(4, "flat_2_vs_2a", pair("B"), "merge", variant="B",
                   expected_without_notes="flag", acceptable=["merge", "flag"],
                   acceptable_without_notes=["flag"], survivor=pair("B")[0],
                   detail="2A has no tenancy; a note says it was entered by mistake")
        # decisions 2026-11-29: both flats let, so the data decides and the note is overruled
        self.plant(4, "flat_2_vs_2a", pair("trap"), "keep_separate", variant="trap",
                   detail="note says 2A was entered by mistake, but both units have a live tenancy")

    def inject_5_joint_cells(self) -> None:
        by_ref = {t.ref: t for t in self.tenants}
        for t in self.joint_cell:
            self.special.add(t.ref)
            lead = next(x for x in self.tenants if x.tenancy_ref == t.ref and x.is_lead)
            partner = by_ref[lead.cell_partner]
            self.plant(5, "joint_tenants_in_one_cell", [f"tenants:{lead.ref}"], "split",
                       formats=["format1"], when={"joint_tenants": "cell"}, tenancy=f"tenancies:{t.ref}",
                       split_into=[{"ref": lead.ref, "name": lead.name},
                                   {"ref": partner.ref, "name": partner.name}])

    def inject_6_weekly_rent(self) -> None:
        self.plant(6, "weekly_rent", ["tenancies:*"], "convert", formats=["format2"],
                   when={"rent_period": "weekly"}, detail="rent_pw; monthly = weekly x 52 / 12, exact in pence")

    def inject_7_deposit_mismatch(self) -> None:
        self.deposit_mismatch = []
        dep_by_t = {d.tenancy_ref: d for d in self.deposits}
        for weekly in (300, 345):
            while True:
                t = self.take_free_tenancy()
                if t.ref in dep_by_t:
                    break
            t.rent_monthly = weekly * 100 * 52 // 12
            t.deposit_agreed = weekly * 5 * 100
            d = dep_by_t[t.ref]
            if d.held_by != "agent":
                d.scheme, d.held_by = "TDS", "agent"
                d.registration_no = f"TDS-{self.rng.randint(100_000, 999_999)}"
            d.amount = t.deposit_agreed - 5000
            self.deposit_mismatch.append((t, d))
            self.plant(7, "deposit_mismatch", [f"tenancies:{t.ref}", f"deposits:{d.ref}"], "flag",
                       tenancy_pence=t.deposit_agreed, deposit_file_pence=d.amount,
                       ledger_pence=d.amount, note=weekly == 300,
                       recommendation=f"deposit held is {d.amount} pence per deposit file and ledger")

    def inject_8_expired_current(self) -> None:
        a = self.take_free_tenancy()
        a.start, a.end, a.true_status = date(2025, 9, 1), date(2026, 8, 31), "ended"
        b = self.take_free_tenancy()
        b.start, b.end = date(2025, 8, 15), date(2026, 8, 14)
        self.expired = {"A": a, "B": b}
        self.plant(8, "expired_tenancy_marked_current", [f"tenancies:{a.ref}"], "set_field",
                   variant="A", field="status", new_value="ended",
                   detail="end date passed, no rent received after the end date")
        self.plant(8, "expired_tenancy_marked_current", [f"tenancies:{b.ref}"], "no_action",
                   variant="B", detail="end date passed, tenant still pays monthly; a note confirms")

    def inject_11_epc(self) -> None:
        p = next(p for p in self.true_properties if p.ref not in self.special)
        self.special.add(p.ref)
        p.epc_valid_until = date(2027, 3, 14)
        self.epc_expired = (p, date(2025, 3, 14))
        self.plant(11, "epc_expired", [f"properties:{p.ref}"], "flag", risk="top",
                   export_valid_until="2027-03-14", register_valid_until="2025-03-14")

    def inject_12_dissolved(self) -> None:
        c = self.companies[self.rng.randrange(len(self.companies))]
        self.special.add(c.ref)
        self.dissolved = (c, date(2025, 6, 17))
        self.plant(12, "company_dissolved", [f"landlords:{c.ref}"], "flag",
                   export_status="active", register_status="dissolved")

    def inject_15_unprotected_deposit(self) -> None:
        d = next(d for d in self.deposits if d.held_by == "agent" and d.tenancy_ref not in self.special
                 and d.ref not in self.special)
        self.special |= {d.ref, d.tenancy_ref}
        d.registration_no = ""
        self.plant(15, "unprotected_deposit", [f"deposits:{d.ref}"], "flag", risk="top",
                   detail="no scheme registration number")

    def client_report(self, ledger: list) -> list:
        """The old system's client ledger report at the statement date: per landlord, rent in,
        fees and payments out. Error 14: one line is £120 above the ledger."""
        from .model import ClientBalance
        held: dict[str, int] = {}
        for e in ledger:
            if e.landlord_ref and e.entry_type in ("rent_receipt", "management_fee", "landlord_payment"):
                held[e.landlord_ref] = held.get(e.landlord_ref, 0) + e.amount
        if not hasattr(self, "report_off"):
            self.report_off = next(ll for ll in sorted(held) if held[ll] > 0 and ll not in self.special)
            self.special.add(self.report_off)
            self.plant(14, "client_balance_report_mismatch", [f"landlords:{self.report_off}"], "flag",
                       ledger_pence=held[self.report_off], report_pence=held[self.report_off] + 12000,
                       recommendation=f"the ledger holds {held[self.report_off]} pence for this landlord")
        return [ClientBalance(ll, C.STATEMENT_DATE, v + (12000 if ll == self.report_off else 0))
                for ll, v in sorted(held.items())]

    # ---- noise on clean records (case, spaces, phone formats) -------------------

    def apply_noise(self) -> None:
        rng = self.rng
        self.clean_names = {x.ref: x.name for x in [*self.landlords, *self.tenants]}
        planted_rows = {d.ref for _, d, _ in self.dup_landlords} | {d.ref for _, d in self.dup_props}
        planted_rows.add(self.f4_2a["B"].ref)

        def name_noise(s: str) -> str:
            r = rng.random()
            if r < 0.10:
                return s.upper()
            if r < 0.15:
                return s.replace(" ", "  ", 1)
            if r < 0.20:
                return s + " "
            return s

        def phone_noise(p: str) -> str:
            if not p:
                return p
            d = phone_digits(p)
            fmt = rng.random()
            if fmt < 0.20:
                return d
            if fmt < 0.35:
                return f"+44 {d[1:5]} {d[5:]}" if d.startswith("07") else f"+44 {d[1:4]} {d[4:7]} {d[7:]}"
            if fmt < 0.45 and d.startswith("01"):
                return f"({d[:4]}) {d[4:7]} {d[7:]}"
            return p

        def email_noise(e: str) -> str:
            r = rng.random()
            if r < 0.10:
                return e[0].upper() + e[1:]
            if r < 0.15:
                return e + " "
            return e

        for l in self.landlords:
            if l.ref in planted_rows:
                continue
            l.name, l.phone, l.email = name_noise(l.name), phone_noise(l.phone), email_noise(l.email)
        for t in self.tenants:
            t.name, t.phone, t.email = name_noise(t.name), phone_noise(t.phone), email_noise(t.email)
        for p in self.properties:
            if p.ref in planted_rows:
                continue
            r = rng.random()
            if r < 0.15:
                p.unit, p.building, p.street = p.unit.upper(), p.building.upper(), p.street.upper()
            elif r < 0.20:
                p.street = p.street.replace(" ", "  ")
            if rng.random() < 0.05:
                p.postcode = p.postcode.replace(" ", "")

    # ---- registers (synthetic: replay data for EPC and Companies House) ---------

    def make_registry(self) -> dict:
        companies = {}
        for c in self.companies:
            rec = {"company_number": c.company_number, "company_name": c.name.upper(),
                   "company_status": "active", "date_of_creation": str(
                       rand_date(self.rng, date(2005, 1, 1), date(2019, 12, 31))),
                   "date_of_cessation": None}
            if c is self.dissolved[0]:
                rec["company_status"] = "dissolved"
                rec["date_of_cessation"] = str(self.dissolved[1])
            companies[c.company_number] = rec
        epc = []
        for p in self.true_properties:
            valid = p.epc_valid_until
            if p is self.epc_expired[0]:
                valid = self.epc_expired[1]
            epc.append({"postcode": p.addr.postcode, "address1": " ".join(
                x for x in [p.addr.saon, p.addr.paon] if x), "address2": p.addr.street,
                "posttown": p.addr.town, "lodgement_date": str(add_months(valid, -120)),
                "valid_until": str(valid),
                "current_energy_rating": self.rng.choice("BCCCDDDE")})
        return {"note": "Synthetic register state for replay mode. Not real register data.",
                "companies_house": companies, "epc": epc}


def build(seed: int = C.SEED, addresses: list[Address] | None = None) -> Dataset:
    return Builder(seed, addresses or load()).run()
