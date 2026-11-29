"""The CRM-like test formats (generator/formats/crm_*.toml) carry the same portfolio as format 1.

These checks read the files back by hand, the way each description lays them out, to prove the
export lost nothing a migration needs: if a run then misses something, the system missed it,
not the generator. They do not teach the product anything about these layouts (CLAUDE.md rule 8).
"""

import csv
import json
from pathlib import Path

import pytest

from letmiga.evaluate import applies
from letmiga.generator import config as C
from letmiga.generator.cli import main
from letmiga.generator.export import file_names, load_format, traits
from letmiga.generator.portfolio import build

FORMATS = ["crm_reapit", "crm_agentos", "crm_street", "crm_arthur_payprop"]


@pytest.fixture(scope="module")
def ds():
    return build(C.SEED)


@pytest.fixture(scope="module")
def out(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("crm")
    for f in FORMATS:
        assert main(["--format", f, "--out", str(out)]) == 0
    return out


def read(out: Path, fmt: str, name: str, package: str = "A") -> list[dict]:
    """A file by its name in the description; on disk it may be export_N.csv."""
    name = file_names(load_format(fmt))[name]
    with open(out / fmt / f"handover_{package}" / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def pence(s: str) -> int:
    sign = -1 if s.startswith("-") else 1
    whole, _, frac = s.lstrip("-").partition(".")
    return sign * (int(whole) * 100 + int((frac + "00")[:2]))


def file_of(fmt: str, source: str) -> str:
    return next(f["name"] for f in load_format(fmt)["files"] if f["source"] == source)


@pytest.mark.parametrize("fmt", FORMATS)
def test_every_file_has_rows_and_unique_headers(out, fmt):
    for spec in load_format(fmt)["files"]:
        rows = read(out, fmt, spec["name"])
        assert rows, spec["name"]
        headers = [c["header"] for c in spec["columns"]]
        assert len(headers) == len(set(headers)), spec["name"]


@pytest.mark.parametrize("fmt", FORMATS)
def test_table_files_have_neutral_names(out, fmt):
    tables = sorted(p.name for p in (out / fmt / "handover_A").iterdir() if p.is_file())
    n = len(load_format(fmt)["files"])
    assert tables == sorted(f"export_{i}.csv" for i in range(1, n + 1))
    written = file_names(load_format(fmt))
    assert [written[f["name"]] for f in load_format(fmt)["files"]] != [f"export_{i}.csv" for i in range(1, n + 1)]


@pytest.mark.parametrize("fmt", FORMATS)
def test_notes_are_in_the_package(out, fmt, ds):
    notes = out / fmt / "handover_A" / load_format(fmt)["options"]["notes_dir"]
    assert sorted(p.name for p in notes.iterdir()) == sorted(ds.notes)


@pytest.mark.parametrize("fmt,amount", [
    ("crm_reapit", lambda r: pence(r["netAmount"]) * (1 if r["transactionType"] == "credit" else -1)),
    ("crm_agentos", lambda r: pence(r["TransactionAmount"])),
    ("crm_street", lambda r: pence(r["Amount"])),
    ("crm_arthur_payprop", lambda r: pence(r["credit_amount"]) - pence(r["debit_amount"])),
])
@pytest.mark.parametrize("package", ["A", "B"])
def test_ledger_total_matches_the_portfolio(out, fmt, amount, package, ds):
    rows = read(out, fmt, file_of(fmt, "ledger"), package)
    assert len(rows) == len(ds.ledger[package])
    assert sum(amount(r) for r in rows) == sum(e.amount for e in ds.ledger[package])


@pytest.mark.parametrize("fmt,first,last,company", [
    ("crm_reapit", "related_forename", "related_surname", None),
    ("crm_street", "first_name", "last_name", None),
    ("crm_arthur_payprop", "first_name", "last_name", "business_name"),
])
def test_names_in_parts_join_back(out, fmt, first, last, company, ds):
    rows = {r[next(iter(r))]: r for r in read(out, fmt, file_of(fmt, "landlords"))}
    for ll in ds.landlords:
        r = rows[ll.ref]
        if ll.kind == "company":
            assert not r[first] and not r[last]
            if company:
                assert r[company] == ll.name
        else:
            words = " ".join(ll.name.split())
            if "," in words:  # "SMITH, Karen" is held as Karen / SMITH
                a, _, b = words.partition(",")
                words = f"{b.strip()} {a.strip()}"
            assert f"{r[first]} {r[last]}".strip() == words


def test_agentos_company_name_sits_in_surname(out, ds):
    rows = {r["OID"]: r for r in read(out, "crm_agentos", "Landlords.csv")}
    for ll in ds.landlords:
        if ll.kind == "company":
            assert rows[ll.ref]["Surname"] == ll.name and rows[ll.ref]["LandlordIsBusiness"] == "true"


def test_reapit_joint_tenants_are_a_link_file(out, ds):
    links = read(out, "crm_reapit", "tenancy_relationships.csv")
    assert {(r["tenancyId"], r["associatedId"]) for r in links} == {(t.tenancy_ref, t.ref) for t in ds.tenants}
    assert sum(r["isMain"] == "true" for r in links) == len(ds.tenancies)


def test_reapit_deposit_lives_in_the_tenancy(out, ds):
    rows = {r["id"]: r for r in read(out, "crm_reapit", "tenancies.csv")}
    for d in ds.deposits:
        assert rows[d.tenancy_ref]["depositProtection_registrationNumber"] == d.registration_no
    with_deposit = {d.tenancy_ref for d in ds.deposits}
    for t in ds.tenancies:
        if t.ref not in with_deposit:
            assert rows[t.ref]["deposit_heldBy"] == ""


def test_agentos_status_is_flags(out, ds):
    rows = {r["OID"]: r for r in read(out, "crm_agentos", "Tenancies.csv")}
    for t in ds.tenancies:
        assert rows[t.ref]["IsTenancyEnded"] == ("true" if t.status == "ended" else "false")


@pytest.mark.parametrize("fmt,file,scheme_col,unprotected", [
    ("crm_agentos", "TenancyDeposits.csv", "DepositScheme", "Unprotected"),
    ("crm_street", "exports/Deposits.csv", "Scheme", "Held by Agent"),
    ("crm_arthur_payprop", "arthur/deposits.csv", "deposit_scheme", "N/A"),
])
def test_unprotected_deposit_reads_as_such(out, fmt, file, scheme_col, unprotected, ds):
    """Error 15 must still be visible where a format has no registration number column."""
    n = sum(1 for r in read(out, fmt, file) if r[scheme_col] == unprotected)
    assert n == sum(1 for d in ds.deposits if not d.registration_no) >= 1


@pytest.mark.parametrize("fmt,file,agreed,held", [
    ("crm_agentos", "TenancyDeposits.csv", "DepositRequired", "DepositAmountToProtect"),
    ("crm_arthur_payprop", "arthur/deposits.csv", "deposit_required", "deposit_registered_amount"),
])
def test_deposit_mismatch_is_visible_in_one_row(out, fmt, file, agreed, held, ds):
    """Error 7: the agreed and the held amount side by side."""
    differ = sum(1 for r in read(out, fmt, file) if r[agreed] != r[held])
    assert differ == sum(1 for t in ds.tenancies for d in ds.deposits
                         if d.tenancy_ref == t.ref and t.deposit_agreed != d.amount) >= 1


def test_arthur_units_share_a_block_id(out, ds):
    rows = read(out, "crm_arthur_payprop", "arthur/units.csv")
    blocks = {}
    for r in rows:
        blocks.setdefault(r["property_id"], set()).add((r["address_line_1"].upper(), r["postcode"].replace(" ", "")))
    assert len(blocks) < len(rows)  # some flats are in the same block
    tenancies = read(out, "crm_arthur_payprop", "arthur/tenancies.csv")
    unit_block = {r["id"]: r["property_id"] for r in rows}
    assert all(t["property_id"] == unit_block[t["unit_id"]] for t in tenancies)


def test_layout_dependent_errors_follow_the_format_not_its_name(out):
    answers = json.loads((out / "answers.json").read_text())
    by_error = {p["error"]: p for p in answers["planted"]}
    for fmt in FORMATS:
        tr = traits(load_format(fmt))
        assert not applies(by_error[5], fmt, "A", tr)   # joint tenants are rows here
        assert not applies(by_error[6], fmt, "A", tr)   # rent is monthly here
        assert not applies(by_error[16], fmt, "A", tr)  # no TOTAL row
        assert not applies(by_error[12], fmt, "A", tr, frozenset({12}))
        assert applies(by_error[1], fmt, "A", tr)
    assert applies(by_error[5], "format1", "A", traits(load_format("format1")))
    assert applies(by_error[6], "format2", "A", traits(load_format("format2")))
    assert applies(by_error[16], "format2", "A", traits(load_format("format2")))


def test_payprop_bank_is_six_and_eight_digits_however_the_portfolio_wrote_it(out, ds):
    """Eval 2026-11-29: a bank written "81 49 55 84513624" was cut into "81" and "49"."""
    rows = {r["id"]: r for r in read(out, "crm_arthur_payprop", "payprop/beneficiaries.csv")}
    for ll in ds.landlords:
        digits = "".join(c for c in ll.bank if c.isdigit())
        r = rows[ll.ref]
        assert r["bank_account_branch_code"] + r["bank_account_account_number"] == digits
        assert len(r["bank_account_branch_code"]) == 6 and len(r["bank_account_account_number"]) == 8
