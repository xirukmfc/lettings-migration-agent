"""The generator can re-cut any format's files (generator/reshape.py) without losing a cell."""

from collections import Counter

import pytest

from letmiga.generator import config as C
from letmiga.generator import reshape
from letmiga.generator.export import file_names, load_format, tables
from letmiga.generator.portfolio import build
from letmiga.generator.reshape import Table


def t(name, headers, *rows, total=False):
    return Table(name, list(headers), [list(r) for r in rows], total)


LL = t("ll.csv", ["Ref", "Name", "Bank"], ["L1", "Ann", "11"], ["L2", "Bob", "22"])


def test_split_columns_repeats_the_key_in_every_part():
    out = reshape.split_columns([LL], {"file": "ll.csv", "key": ["Ref"], "parts": [
        {"name": "a.csv", "columns": ["Name"]}, {"name": "b.csv", "columns": "rest"}]})
    assert [(x.name, x.headers, x.rows) for x in out] == [
        ("a.csv", ["Ref", "Name"], [["L1", "Ann"], ["L2", "Bob"]]),
        ("b.csv", ["Ref", "Bank"], [["L1", "11"], ["L2", "22"]])]


def test_split_columns_names_a_missing_column():
    with pytest.raises(KeyError, match="Nope"):
        reshape.split_columns([LL], {"file": "ll.csv", "key": ["Ref"], "parts": [{"name": "a", "columns": ["Nope"]}]})


def test_split_rows_keeps_the_total_line_in_the_last_part():
    led = t("led.csv", ["Ref", "Amount"], ["E1", "1"], ["E2", "2"], ["E3", "3"], ["TOTAL", "6"], total=True)
    a, b = reshape.split_rows([led], {"file": "led.csv", "parts": ["a.csv", "b.csv"]})
    assert a.rows == [["E1", "1"], ["E2", "2"]] and not a.total_row
    assert b.rows == [["E3", "3"], ["TOTAL", "6"]] and b.total_row


def test_join_puts_each_right_row_beside_its_left_row():
    ten = t("ten.csv", ["Tenancy", "Rent"], ["T1", "900"], ["T2", "800"])
    dep = t("dep.csv", ["Dep", "Tenancy", "Amount"], ["D9", "T2", "1000"])
    (j,) = reshape.join([ten, dep], {"left": "ten.csv", "right": "dep.csv", "left_key": "Tenancy",
                                     "right_key": "Tenancy", "name": "j.csv", "rename": {"Amount": "Held"}})
    assert j.headers == ["Tenancy", "Rent", "Dep", "Held"]
    assert j.rows == [["T1", "900", "", ""], ["T2", "800", "D9", "1000"]]


def test_join_never_drops_a_right_row():
    ten = t("ten.csv", ["Tenancy"], ["T1"])
    dep = t("dep.csv", ["Dep", "Tenancy"], ["D9", "T7"])
    with pytest.raises(ValueError, match="would be lost"):
        reshape.join([ten, dep], {"left": "ten.csv", "right": "dep.csv", "left_key": "Tenancy",
                                  "right_key": "Tenancy", "name": "j.csv"})


def test_shuffle_is_fixed_and_moves_columns():
    wide = t("w.csv", [f"c{i}" for i in range(8)], [str(i) for i in range(8)])
    a = reshape.shuffle_columns([wide], {"files": "all"}, "salt")[0]
    b = reshape.shuffle_columns([wide], {"files": "all"}, "salt")[0]
    assert a.headers == b.headers != wide.headers
    assert dict(zip(a.headers, a.rows[0])) == dict(zip(wide.headers, wide.rows[0]))


# --- format1_reshaped carries every cell of format 1 ------------------------------------

@pytest.fixture(scope="module")
def ds():
    return build(C.SEED)


def cells(tabs: list[Table]) -> Counter:
    """Every filled cell as (header, value). Blank cells carry nothing (a tenancy with no deposit)."""
    return Counter((h, r[i]) for x in tabs for r in x.rows for i, h in enumerate(x.headers) if r[i] != "")


RESHAPED = ["format1_reshaped", "format2_reshaped", "crm_street_reshaped", "crm_reapit_reshaped",
            "format1_split_rows", "format1_landlord_3_tables"]  # see also test_file_types


@pytest.mark.parametrize("name", RESHAPED)
@pytest.mark.parametrize("package", ["A", "B"])
def test_reshaped_format_loses_nothing(ds, package, name):
    """Every filled cell of the base format is in the re-cut one, once (a key column once per part)."""
    import tomllib
    from letmiga.generator.export import FORMATS_DIR
    with open(FORMATS_DIR / f"{name}.toml", "rb") as f:
        base_name = tomllib.load(f)["extends"]
    fmt = load_format(name)
    base = tables(ds, load_format(base_name), package)
    got = tables(ds, fmt, package)
    expected = cells(base)
    work = list(base)  # the tables as each operation finds them
    for op in fmt["reshape"]:
        if op["op"] == "split_columns":  # the key is repeated in every extra part
            src = next(x for x in work if x.name == op["file"])
            for _ in op["parts"][1:]:
                for k in op["key"]:
                    expected.update((k, r[src.headers.index(k)]) for r in src.rows)
        if op["op"] == "join":  # the right key is dropped, right columns may be renamed
            right = next(x for x in work if x.name == op["right"])
            for r in right.rows:
                for i, h in enumerate(right.headers):
                    if r[i] == "":
                        continue
                    expected[(h, r[i])] -= 1
                    if h != op["right_key"]:
                        expected[(op.get("rename", {}).get(h, h), r[i])] += 1
        work = reshape.apply(work, [op], fmt["name"])
    assert cells(got) == +expected


def test_reshaped_deposit_sits_beside_its_own_tenancy(ds):
    (j,) = [x for x in tables(ds, load_format("format1_reshaped"), "A") if x.name == "tenancies_and_deposits.csv"]
    for r in j.rows:
        row = dict(zip(j.headers, r))
        d = next((d for d in ds.deposits if d.ref == row["Deposit Ref"]), None)
        assert (d.tenancy_ref if d else row["Tenancy Ref"]) == row["Tenancy Ref"]
    assert sum(1 for r in j.rows if dict(zip(j.headers, r))["Deposit Ref"]) == len(ds.deposits)


def test_reshaped_files_have_neutral_names():
    names = file_names(load_format("format1_reshaped"))
    assert set(names) == {"landlord_contacts.csv", "landlord_accounts.csv", "tenants.csv", "properties_1.csv",
                          "properties_2.csv", "tenancies_and_deposits.csv", "ledger_1.csv", "ledger_2.csv",
                          "client_balances.csv", "balances.csv"}
    assert sorted(names.values()) == sorted(f"export_{i}.csv" for i in range(1, 11))


def test_reshaped_format_keeps_the_base_layout_errors():
    from letmiga.generator.export import traits
    assert traits(load_format("format1_reshaped")) == traits(load_format("format1"))


# --- an accounts export in double entry, and ids written another way (decided 2026-11-29) --------

DE = {"op": "double_entry", "file": "ledger.csv", "ref": "Ref", "amount": "Amount", "type": "Type",
      "refs": ["Tenancy", "Landlord"], "account": "Account", "transaction": "Tx", "debit": "Dr", "credit": "Cr",
      "bank": "1200 Bank", "accounts": {"landlord": "2100 Landlords", "deposit": "2200 Deposits", "unallocated": "2300 Suspense"}}


def test_double_entry_writes_each_line_on_the_client_account_and_the_bank():
    t = Table("ledger.csv", ["Ref", "Tenancy", "Landlord", "Type", "Amount"],
              [["E1", "T-1", "L-1", "Rent Receipt", "950.00"], ["E2", "", "L-1", "Landlord Payment", "-855.00"],
               ["E3", "T-1", "L-1", "Deposit Received", "1200.00"], ["E4", "", "", "Receipt", "250.00"]])
    [out] = reshape.apply([t], [DE], "s")
    rows = [dict(zip(out.headers, r)) for r in out.rows]
    assert len(rows) == 8 and {r["Tx"] for r in rows} == {"TX-00001", "TX-00002", "TX-00003", "TX-00004"}
    client = [r for r in rows if r["Account"] != "1200 Bank"]
    assert [r["Account"] for r in client] == ["2100 Landlords", "2100 Landlords", "2200 Deposits", "2300 Suspense"]
    assert (client[0]["Cr"], client[0]["Dr"], client[1]["Dr"]) == ("950.00", "0.00", "855.00")
    bank = [r for r in rows if r["Account"] == "1200 Bank"]
    assert all(r["Tenancy"] == r["Landlord"] == "" for r in bank) and bank[0]["Ref"] == "E1B" and bank[0]["Dr"] == "950.00"


def test_unpad_ids_writes_a_share_of_refs_another_way_and_keeps_their_form():
    from letmiga.keys import record_id
    t = Table("ledger.csv", ["Ref", "Landlord"], [[f"E{i}", f"L-{i:03d}"] for i in range(1, 201)])
    [out] = reshape.apply([t], [{"op": "unpad_ids", "share": 0.35, "columns": {"ledger.csv": ["Landlord"]}}], "s")
    changed = [(a[1], b[1]) for a, b in zip(t.rows, out.rows) if a[1] != b[1]]
    assert 40 < len(changed) < 100 and all(record_id(a) == record_id(b) for a, b in changed)
    assert [r[0] for r in out.rows] == [r[0] for r in t.rows]          # the record ids themselves stay
