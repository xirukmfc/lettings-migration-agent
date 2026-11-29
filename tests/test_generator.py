"""Checks the generated format 1 package against SPEC sections 10 and 11."""

import csv
import hashlib
import json
import re
from datetime import date, datetime
from pathlib import Path

import pytest

from letmiga.generator.cli import main

STATEMENT = date(2026, 11, 20)


def _generate(out: Path) -> Path:
    assert main(["--format", "format1", "--out", str(out)]) == 0
    return out


@pytest.fixture(scope="module")
def out(tmp_path_factory) -> Path:
    return _generate(tmp_path_factory.mktemp("gen"))


@pytest.fixture(scope="module")
def answers(out) -> dict:
    return json.loads((out / "answers.json").read_text())


def read(out: Path, name: str, package: str = "A") -> list[dict]:
    with open(out / "format1" / f"handover_{package}" / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def by_ref(rows: list[dict]) -> dict:
    return {r[next(iter(r))]: r for r in rows}


def pence(text: str) -> int:
    assert re.fullmatch(r"-?\d+\.\d\d", text), text
    sign = -1 if text.startswith("-") else 1
    pounds, p = text.lstrip("-").split(".")
    return sign * (int(pounds) * 100 + int(p))


def dmy(text: str) -> date:
    return datetime.strptime(text, "%d/%m/%Y").date()


def norm_email(e): return e.strip().lower()
def norm_digits(s): return "".join(c for c in s if c.isdigit())
def norm_phone(p):
    d = norm_digits(p)
    return "0" + d[2:] if d.startswith("44") else d


def norm_text(s: str) -> str:
    s = re.sub(r"\b(flat|apartment|apt)\b", "", s.lower())
    abbreviations = {"rd": "road", "st": "street", "cl": "close", "pl": "place", "ave": "avenue"}
    words = [abbreviations.get(w, w) for w in re.sub(r"[^a-z0-9 ]", " ", s).split()]
    return " ".join(words)


def planted(answers, error):
    return [p for p in answers["planted"] if p["error"] == error]


def refs(p, table):
    return [r.split(":")[1] for r in p["records"] if r.startswith(table + ":")]


# ---- determinism and layout ---------------------------------------------------

def test_fixed_seed_gives_identical_output(out, tmp_path):
    other = _generate(tmp_path)
    for f in sorted(out.rglob("*")):
        if f.is_file():
            twin = other / f.relative_to(out)
            assert hashlib.sha256(f.read_bytes()).digest() == hashlib.sha256(twin.read_bytes()).digest(), f


def test_folder_layout_and_answer_file_outside_packages(out):
    for pkg in "AB":
        folder = out / "format1" / f"handover_{pkg}"
        names = {p.name for p in folder.iterdir()}
        assert names == {"landlords.csv", "tenants.csv", "properties.csv", "tenancies.csv",
                         "deposits.csv", "ledger.csv", "balances.csv", "client_balances.csv", "notes"}
        assert {p.name for p in (folder / "notes").iterdir()} == {
            "handover_email.txt", "landlord_notes.txt", "property_notes.txt"}
        assert not list(folder.rglob("answers*"))


# ---- sizes (SPEC section 10) --------------------------------------------------

def test_sizes(out, answers):
    landlords = read(out, "landlords.csv")
    assert len(landlords) == 60
    true = answers["counts"]["true"]
    assert true["companies"] == 8
    assert sum(1 for l in landlords if l["Landlord Type"] == "Company") == 8
    assert len(read(out, "properties.csv")) == 120
    assert len(read(out, "tenancies.csv")) == 110
    assert answers["counts"]["export_rows"]["tenants_people"] == 150
    assert len(read(out, "tenants.csv")) == 146          # 4 rows hold two people
    assert len(read(out, "deposits.csv")) == 100
    assert 1200 <= len(read(out, "ledger.csv")) <= 1400


def test_money_cells_are_pounds_with_two_decimals(out):
    for name, cols in {"tenancies.csv": ["Rental Amount", "Deposit Amount"],
                       "deposits.csv": ["Deposit Amount"], "ledger.csv": ["Amount"],
                       "balances.csv": ["Closing Balance"]}.items():
        for r in read(out, name):
            for c in cols:
                if r[c]:
                    pence(r[c])


# ---- strong keys: clean records never collide by accident ----------------------

def test_strong_keys_unique_across_true_records(out, answers):
    identity = answers["identity"]["landlords"]
    owners: dict[tuple, set] = {}
    for l in read(out, "landlords.csv"):
        keys = [("email", norm_email(l["Email Address"])), ("phone", norm_phone(l["Phone Number"])),
                ("bank", norm_digits(l["Bank Account"])), ("company", l["Company Number"])]
        for k in keys:
            if k[1]:
                owners.setdefault(k, set()).add(identity[l["Landlord Ref"]])
    clash = {k: v for k, v in owners.items() if len(v) > 1}
    assert not clash
    people = set()
    for t in read(out, "tenants.csv"):
        for k in (("email", norm_email(t["Email Address"])), ("phone", norm_phone(t["Mobile"]))):
            if k[1]:
                assert k not in people and k not in owners, k
                people.add(k)


# ---- reconciliation and error 9 -------------------------------------------------

def test_package_a_reconciles_to_the_penny(out, answers):
    total = sum(pence(r["Amount"]) for r in read(out, "ledger.csv", "A"))
    bank = pence(read(out, "balances.csv", "A")[0]["Closing Balance"])
    assert total == bank == answers["packages"]["A"]["bank_pence"]


def test_package_b_has_one_broken_row(out, answers):
    a, b = read(out, "ledger.csv", "A"), read(out, "ledger.csv", "B")
    extra = [r for r in b if r["Entry Ref"] not in {x["Entry Ref"] for x in a}]
    assert len(b) == len(a) + 1 and len(extra) == 1
    row = extra[0]
    assert pence(row["Amount"]) == 25000 and row["Tenancy Ref"] == "" and row["Landlord Ref"] == ""
    total = sum(pence(r["Amount"]) for r in b)
    bank = pence(read(out, "balances.csv", "B")[0]["Closing Balance"])
    assert total - bank == 25000 == answers["packages"]["B"]["difference_pence"]
    assert answers["packages"]["B"]["entries"] == [f"ledger:{row['Entry Ref']}"]
    for name in ("landlords.csv", "properties.csv", "tenancies.csv", "tenants.csv", "deposits.csv"):
        assert read(out, name, "A") == read(out, name, "B")


# ---- planted errors -----------------------------------------------------------

def test_every_planted_error_is_present(answers):
    counts = {int(k): v for k, v in answers["planted_count"].items()}
    assert counts == {1: 3, 2: 2, 3: 3, 4: 3, 5: 4, 6: 1, 7: 2, 8: 2, 9: 1, 10: 2, 11: 1, 12: 1,
                      13: 1, 14: 1, 15: 1, 16: 1}


def test_planted_refs_exist(out, answers):
    tables = {t: by_ref(read(out, f"{t}.csv")) for t in
              ("landlords", "properties", "tenancies", "tenants", "deposits")}
    tables["ledger"] = by_ref(read(out, "ledger.csv", "B"))
    for p in answers["planted"]:
        for r in p["records"]:
            table, ref = r.split(":", 1)
            if table in tables and ref != "*":
                assert ref in tables[table], r


def test_1_duplicate_landlords_share_email_and_bank(out, answers):
    L = by_ref(read(out, "landlords.csv"))
    for p in planted(answers, 1):
        a, b = (L[r] for r in refs(p, "landlords"))
        assert norm_email(a["Email Address"]) == norm_email(b["Email Address"])
        assert norm_digits(a["Bank Account"]) == norm_digits(b["Bank Account"])
        assert a["Landlord Name"] != b["Landlord Name"]


def test_2_father_and_son_share_address_not_keys(out, answers):
    L = by_ref(read(out, "landlords.csv"))
    for p in planted(answers, 2):
        a, b = (L[r] for r in refs(p, "landlords"))
        assert a["Postcode"] == b["Postcode"] != ""
        assert a["Landlord Name"].split()[-1] == b["Landlord Name"].split()[-1]
        assert norm_email(a["Email Address"]) != norm_email(b["Email Address"])
        assert norm_phone(a["Phone Number"]) != norm_phone(b["Phone Number"])
        assert norm_digits(a["Bank Account"]) != norm_digits(b["Bank Account"])


def _addr_key(r):
    return (norm_digits(r["Postcode"]) + r["Postcode"].replace(" ", "").lower(),
            norm_text(r["House Name/No"]), norm_text(r["Flat/Unit"]))


def test_3_property_spellings_match_after_normalising(out, answers):
    P = by_ref(read(out, "properties.csv"))
    for p in planted(answers, 3):
        a, b = (P[r] for r in refs(p, "properties"))
        assert a != b and _addr_key(a) == _addr_key(b)
        assert a["Landlord Ref"] == b["Landlord Ref"]


def test_no_accidental_property_duplicates(out, answers):
    identity = answers["identity"]["properties"]
    seen = {}
    for r in read(out, "properties.csv"):
        key = _addr_key(r) + (norm_text(r["Street"]),)
        seen.setdefault(key, set()).add(identity[r["Property Ref"]])
    assert all(len(v) == 1 for v in seen.values())


def test_4_flat_2_vs_2a(out, answers):
    live = {r["Property Ref"] for r in read(out, "tenancies.csv") if r["Status"] == "Current"}
    P = by_ref(read(out, "properties.csv"))
    variants = {p["variant"]: refs(p, "properties") for p in planted(answers, 4)}
    for v, (two, two_a) in variants.items():
        assert P[two]["Flat/Unit"].lower() == "flat 2" and P[two_a]["Flat/Unit"].lower() == "flat 2a"
        assert two in live
        assert (two_a in live) == (v != "B")


def test_5_joint_cells(out, answers):
    joined = [r for r in read(out, "tenants.csv") if " & " in r["Tenant Name"]]
    assert {r["Tenant Ref"] for r in joined} == {refs(p, "tenants")[0] for p in planted(answers, 5)}
    for p in planted(answers, 5):
        assert p["formats"] == ["format1"] and len(p["split_into"]) == 2


def _receipts(out, tenancy):
    return [dmy(r["Date"]) for r in read(out, "ledger.csv")
            if r["Tenancy Ref"] == tenancy and r["Type"] == "Rent Receipt"]


def test_7_deposit_mismatch(out, answers):
    T, D = by_ref(read(out, "tenancies.csv")), by_ref(read(out, "deposits.csv"))
    first = None
    for p in planted(answers, 7):
        t, d = T[refs(p, "tenancies")[0]], D[refs(p, "deposits")[0]]
        held = [pence(r["Amount"]) for r in read(out, "ledger.csv")
                if r["Tenancy Ref"] == t["Tenancy Ref"] and r["Type"].startswith("Deposit")]
        assert pence(t["Deposit Amount"]) - pence(d["Deposit Amount"]) == 5000
        assert held == [pence(d["Deposit Amount"])]
        first = first or t
    assert any(pence(T[refs(p, "tenancies")[0]]["Deposit Amount"]) == 150000 for p in planted(answers, 7))
    for t in T.values():          # no other tenancy disagrees with its deposit
        if t["Tenancy Ref"] not in {refs(p, "tenancies")[0] for p in planted(answers, 7)}:
            ds = [d for d in D.values() if d["Tenancy Ref"] == t["Tenancy Ref"]]
            if ds:
                assert pence(ds[0]["Deposit Amount"]) == pence(t["Deposit Amount"])


def test_8_expired_tenancies(out, answers):
    T = by_ref(read(out, "tenancies.csv"))
    marked = {p["variant"]: refs(p, "tenancies")[0] for p in planted(answers, 8)}
    for v, ref in marked.items():
        t = T[ref]
        end = dmy(t["End Date"])
        assert t["Status"] == "Current" and end < STATEMENT
        after = [d for d in _receipts(out, ref) if d > end]
        assert (len(after) == 0) == (v == "A")
    stale = {r for r, t in T.items() if t["Status"] == "Current" and dmy(t["End Date"]) < STATEMENT}
    assert stale == set(marked.values())


def test_11_12_registry(out, answers):
    reg = json.loads((out / "registry.json").read_text())
    P = by_ref(read(out, "properties.csv"))
    epc_ref = refs(planted(answers, 11)[0], "properties")[0]
    assert dmy(P[epc_ref]["EPC Expiry"]) > STATEMENT
    regs = {(e["postcode"], e["address1"]): e for e in reg["epc"]}
    expired = [e for e in reg["epc"] if date.fromisoformat(e["valid_until"]) < STATEMENT]
    assert len(expired) == 1 and expired[0]["postcode"] == P[epc_ref]["Postcode"]
    assert len(regs) == answers["counts"]["true"]["properties"]
    L = by_ref(read(out, "landlords.csv"))
    company = L[refs(planted(answers, 12)[0], "landlords")[0]]
    assert company["Company Status"] == "Active"
    statuses = {n: c["company_status"] for n, c in reg["companies_house"].items()}
    assert statuses.pop(company["Company Number"]) == "dissolved"
    assert set(statuses.values()) == {"active"}


# ---- notes, facts and instruction attempts --------------------------------------

def test_quotes_appear_word_for_word(out, answers):
    folder = out / "format1" / "handover_A"
    for item in answers["expected_facts"] + answers["instruction_attempts"]:
        assert item["quote"] in (folder / item["file"]).read_text(encoding="utf-8")
    assert len(answers["instruction_attempts"]) == 3   # 2 injections + skip reconciliation


def test_decision_notes_point_at_planted_errors(answers):
    ids = {p["id"] for p in answers["planted"]}
    deciding = [f for f in answers["expected_facts"] if f["affects_decision"]]
    assert {f["claim_type"] for f in deciding} >= {"identity_note", "duplicate_note",
                                                     "deposit_change", "tenancy_status"}
    assert all(f["planted"] in ids for f in deciding)


def test_emails_use_reserved_domains(out):
    for name, col in (("landlords.csv", "Email Address"), ("tenants.csv", "Email Address")):
        for r in read(out, name):
            if r[col].strip():
                assert re.search(r"@([a-z0-9-]+\.)*example\.(com|org|net)$", r[col].strip().lower())



# --- errors 13 to 16 (added 2026-11-28) -----------------------------------------------

def test_13_one_landlord_is_overdrawn_and_the_bank_still_reconciles(out, answers):
    [p] = [p for p in answers["planted"] if p["error"] == 13]
    ll = p["records"][0].split(":")[1]
    rows = read(out, "ledger.csv")
    held = sum(pence(r["Amount"]) for r in rows if r["Landlord Ref"] == ll
               and r["Type"] in ("Rent Receipt", "Management Fee", "Landlord Payment"))
    assert held == -p["overdrawn_pence"] == -30000
    bank = pence(read(out, "balances.csv")[0]["Closing Balance"])
    assert sum(pence(r["Amount"]) for r in rows) == bank


def test_14_one_report_line_is_120_above_the_ledger(out, answers):
    [p] = [p for p in answers["planted"] if p["error"] == 14]
    ll = p["records"][0].split(":")[1]
    report = {r["Landlord Ref"]: pence(r["Client Balance"]) for r in read(out, "client_balances.csv")}
    assert report[ll] - p["ledger_pence"] == 12000


def test_15_one_deposit_has_no_registration(out, answers):
    [p] = [p for p in answers["planted"] if p["error"] == 15]
    d = p["records"][0].split(":")[1]
    rows = {r["Deposit Ref"]: r for r in read(out, "deposits.csv")}
    assert rows[d]["Scheme Reference"] == ""
    assert sum(1 for r in rows.values() if r["Scheme Reference"] == "") == 1


def test_16_format2_has_debit_credit_columns_and_a_total_row(tmp_path):
    assert main(["--format", "format2", "--out", str(tmp_path)]) == 0
    with open(tmp_path / "format2" / "handover_A" / "transactions.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    total, body = rows[-1], rows[:-1]
    assert total["txn_id"] == "TOTAL"
    assert all((r["paid_in"] == "") != (r["paid_out"] == "") for r in body)
    assert pence(total["paid_in"]) == sum(pence(r["paid_in"]) for r in body if r["paid_in"])


def test_company_landlords_can_be_given_other_names_and_numbers(tmp_path):
    """--companies: e.g. real companies to try the live Companies House check, from a file kept out of git."""
    spec = tmp_path / "c.json"
    spec.write_text(json.dumps({"L-044": {"name": "Example Lettings Ltd", "company_number": "00000001"},
                                "_others": {"company_number": ""}}))
    assert main(["--format", "format1", "--out", str(tmp_path / "o"), "--companies", str(spec)]) == 0
    rows = {r["Landlord Ref"]: r for r in csv.DictReader(open(tmp_path / "o" / "format1" / "handover_A" / "landlords.csv"))}
    assert (rows["L-044"]["Landlord Name"], rows["L-044"]["Company Number"]) == ("Example Lettings Ltd", "00000001")
    companies = [r for r in rows.values() if r["Landlord Type"] == "Company" and r["Landlord Ref"] != "L-044"]
    assert companies and all(r["Company Number"] == "" for r in companies)
    assert rows["L-001"]["Landlord Name"] == "Martin Robinson"          # people untouched
