"""SPEC §6 Columns not carried over (added 2026-11-29): a column no accepted mapping reads is
listed per file with how many rows fill it; a filled one opens a case for a person; it does not
block the import. Offline, no model calls."""

from letmiga import db, normalize, orchestrator
from letmiga.handover import local_target
from letmiga.normalize import Mapping, not_carried, used_columns
from letmiga.review import question
from letmiga.sandbox import Store

NOW = "2026-11-29T12:00:00+00:00"


def M(src, target, transform="none"):
    return {"source_field": src, "target": target, "transform": transform, "confidence": 0.9}


def mp(src, target, **kw):
    t, f = target.split(".")
    return Mapping(src, t, f, kw.pop("transform", "none"), **kw)


ROWS = [{"Ref": "L1", "First": "Ann", "Last": "Lee", "Gas Safety Due": "01/03/2027", "Spare": "", "Dir": "in"},
        {"Ref": "L2", "First": "Bob", "Last": "Kay", "Gas Safety Due": "", "Spare": "", "Dir": "out"}]


def test_columns_no_accepted_mapping_reads_are_listed_with_their_filled_rows():
    used = used_columns([mp("Ref", "landlords.id"), mp("First + Last", "landlords.full_name", sources=("First", "Last"))])
    got = not_carried(list(ROWS[0]), used, ROWS)
    assert got == [{"column": "Gas Safety Due", "filled": 1, "rows": 2}, {"column": "Spare", "filled": 0, "rows": 2},
                   {"column": "Dir", "filled": 2, "rows": 2}]          # "Ref", "First", "Last" are read


def test_a_sign_column_a_split_column_and_the_double_entry_columns_count_as_read():
    used = used_columns([mp("Amount", "ledger.amount", sign_by={"field": "Dir", "negative": ["out"], "positive": ["in"]})],
                        split={"field": "Role", "values": {}}, double_entry={"transaction": "Tx", "account": "Acct", "bank": ["1"]})
    assert used == {"Amount", "Dir", "Role", "Tx", "Acct"}


def run(tmp_path, landlords: str, target=None):
    files = {"l.csv": landlords, "e.csv": "Ref,Date,Owner,Amount\nE1,01/05/2026,L1,100.00\n",
             "b.csv": "Date,Balance\n01/05/2026,100.00\n"}
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    maps = {"l.csv": {"file_kind": "landlords", "mappings": [M("Ref", "landlords.id"), M("Name", "landlords.full_name")]},
            "e.csv": {"file_kind": "ledger", "mappings": [M("Ref", "ledger.id"), M("Date", "ledger.entry_date", "date_dmy"),
                                                          M("Owner", "ledger.landlord_id"),
                                                          M("Amount", "ledger.amount", "pounds_to_pence")]},
            "b.csv": {"file_kind": "balances", "mappings": [M("Date", "balances.statement_date", "date_dmy"),
                                                            M("Balance", "balances.closing_balance", "pounds_to_pence")]}}
    con = db.connect(":memory:")
    return con, orchestrator.run_folder(con, tmp_path, NOW, lambda name, h, s: maps.get(name), target=target)


def test_a_filled_column_opens_one_case_for_a_person_and_does_not_block_the_import(tmp_path):
    store = Store()
    con, res = run(tmp_path, "Ref,Name,Gas Safety Due,Right To Rent,Spare\nL1,Ann Lee,01/03/2027,,\nL2,Bob Kay,,yes,\n",
                   target=local_target(store))
    cases = [(c, s) for c, t, s in res.cases if t == "columns_not_carried"]
    assert len(cases) == 1 and cases[0][1] == "flagged"                       # one case per file
    (summary,) = con.execute("SELECT summary FROM evidence WHERE case_id = ?", (cases[0][0],)).fetchone()
    assert summary == "Gas Safety Due: 1 of 2 rows filled; Right To Rent: 1 of 2 rows filled"
    assert res.status == "done" and res.handover["status"] == "sent"         # it does not block the import
    q = question(con, res.run_id, cases[0][0])
    assert [c["label"] for c in q["choices"]] == ["Known, import without these columns"]
    orchestrator.review_decide(con, res.run_id, cases[0][0], "accept", "Pavel", NOW)
    assert [r[0] for r in store.con.execute("SELECT COUNT(*) FROM review_tasks WHERE table_name = 'files'")] == [0]


def test_only_empty_columns_are_listed_without_a_case(tmp_path):
    con, res = run(tmp_path, "Ref,Name,Spare\nL1,Ann Lee,\nL2,Bob Kay,\n")
    assert not [t for _, t, _ in res.cases if t == "columns_not_carried"]
    assert [tuple(r) for r in con.execute("SELECT source_field, filled, total FROM columns_not_carried")] == [("Spare", 0, 2)]


def test_every_column_carried_lists_nothing(tmp_path):
    con, _ = run(tmp_path, "Ref,Name\nL1,Ann Lee\n")
    assert con.execute("SELECT COUNT(*) FROM columns_not_carried").fetchone()[0] == 0
