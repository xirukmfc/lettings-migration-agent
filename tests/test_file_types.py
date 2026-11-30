"""Intake reads tables from Excel workbooks and JSON as it does from CSV (SPEC §3 phase 1).
The generator writes the same formats in those file types; nothing is lost on the way back."""

import json
import re
from pathlib import Path
from datetime import datetime

import pytest

from letmiga import db, intake
from letmiga.generator import config as C
from letmiga.generator import writers
from letmiga.generator.cli import main as generate
from letmiga.generator.export import date_formats, file_names, load_format, tables
from letmiga.generator.portfolio import build
from letmiga.generator.reshape import Table


@pytest.fixture(scope="module")
def ds():
    return build(C.SEED)


@pytest.fixture(scope="module")
def out(tmp_path_factory):
    out = tmp_path_factory.mktemp("types")
    for f in ("format1_xlsx", "crm_reapit_json", "crm_street_xlsx", "format1_mixed"):
        assert generate(["--format", f, "--out", str(out)]) == 0
    return out


def as_read(cell: str, formats: list[str], typed_dates: bool) -> str:
    """What a cell written by the generator should come back as."""
    if typed_dates:
        for f in formats:
            try:
                return datetime.strptime(cell, f).date().isoformat()
            except ValueError:
                pass
    if re.fullmatch(r"-?(0|[1-9]\d*)(\.\d+)?", cell):
        return intake._number_text(cell)
    return cell


def loaded(folder):
    con = db.connect(":memory:")
    con.execute("INSERT INTO runs (run_id, source_folder, started_at, status) VALUES ('r', 'x', 't', 'running')")
    files = intake.load_folder(con, "r", folder)
    return con, files


def rows_of(con, file_id):
    return [json.loads(d) for (d,) in con.execute(
        "SELECT data FROM raw_rows WHERE run_id = 'r' AND file_id = ? ORDER BY row_no", (file_id,))]


def test_one_workbook_becomes_one_table_per_sheet(out, ds):
    fmt = load_format("format1_xlsx")
    con, files = loaded(out / "format1_xlsx" / "handover_A")
    names = file_names(fmt)
    by_sheet = {f.name: f for f in files if f.kind == "table"}
    made = tables(ds, fmt, "A")
    assert len(by_sheet) == len(made)
    for t in made:
        f = by_sheet[f"export.xlsx [{names[t.name].removesuffix('.xlsx')}]"]
        got = rows_of(con, f.file_id)
        assert len(got) == len(t.rows) == f.row_count
        for want, have in zip(t.rows, got):
            assert [have[h] for h in t.headers] == [as_read(c, date_formats(fmt), True) for c in want]
    assert sum(f.kind == "doc" for f in files) == len(ds.notes)


def test_excel_dates_and_amounts_come_back_as_text_the_mapper_can_read(out):
    con, files = loaded(out / "format1_xlsx" / "handover_A")
    cells = [v for f in files if f.kind == "table" for r in rows_of(con, f.file_id) for v in r.values()]
    assert any(re.fullmatch(r"20\d\d-\d\d-\d\d", v) for v in cells)       # a date cell, not 46115
    assert not any(re.fullmatch(r"4[5-7]\d{3}", v) for v in cells)         # no bare serial numbers
    assert any(v.startswith("0") and len(v) > 5 for v in cells)            # phone numbers kept their zero


@pytest.mark.parametrize("fmt_name,typed_dates", [("crm_reapit_json", False), ("crm_street_xlsx", True)])
def test_one_file_per_table_reads_back_cell_for_cell(out, ds, fmt_name, typed_dates):
    fmt = load_format(fmt_name)
    con, files = loaded(out / fmt_name / "handover_A")
    names = file_names(fmt)
    by_name = {f.name: f for f in files}
    for t in tables(ds, fmt, "A"):
        f = by_name[names[t.name]]
        assert f.kind == "table", f.name
        got = rows_of(con, f.file_id)
        assert len(got) == len(t.rows)
        for want, have in zip(t.rows, got):
            assert [have.get(h, "") for h in t.headers] == [as_read(c, date_formats(fmt), typed_dates) for c in want]


def test_json_is_nested_and_typed_as_an_api_writes_it(out):
    fmt = load_format("crm_reapit_json")
    path = out / "crm_reapit_json" / "handover_A" / file_names(fmt)["tenancies.csv"]
    page = json.loads(path.read_text())
    rec = page["_embedded"][1]
    assert set(page) >= {"_embedded", "pageNumber", "totalCount"}
    assert isinstance(rec["rent"], (int, float)) and isinstance(rec["deposit"], dict) and rec["isPeriodic"] is False
    assert "depositProtection" in rec and "registrationNumber" in rec["depositProtection"]


# --- every file type in one folder (format1_mixed) -------------------------------------

def test_mixed_folder_holds_every_file_type_and_reads_back_cell_for_cell(out, ds):
    fmt = load_format("format1_mixed")
    folder = out / "format1_mixed" / "handover_A"
    con, files = loaded(folder)
    names = file_names(fmt)
    by_name = {f.name: f for f in files}
    made = tables(ds, fmt, "A")
    assert {Path(names[t.name]).suffix for t in made} == {".csv", ".tsv", ".xlsx", ".json"}
    for t in made:
        f = by_name[names[t.name]]
        assert f.kind == "table", f.name
        kind = Path(f.name).suffix
        got = rows_of(con, f.file_id)
        assert len(got) == len(t.rows)
        for want, have in zip(t.rows, got):
            expect = [as_read(c, date_formats(fmt), True) for c in want] if kind == ".xlsx" else want
            assert [have.get(h, "") for h in t.headers] == expect, f.name


def test_mixed_notes_are_an_email_a_pdf_and_a_word_file_with_the_same_text(out, ds):
    folder = out / "format1_mixed" / "handover_A"
    con, files = loaded(folder)
    docs = {Path(f.name).name: f for f in files if f.kind == "doc"}
    assert set(docs) == {"handover_email.eml", "landlord_notes.pdf", "property_notes.docx"}
    for name, text in ds.notes.items():
        f = next(d for n, d in docs.items() if Path(n).stem == Path(name).stem)
        (read,) = con.execute("SELECT text FROM raw_docs WHERE run_id = 'r' AND file_id = ?", (f.file_id,)).fetchone()
        flat = " ".join(read.split())
        for line in text.splitlines():
            if line.strip() and not line.startswith("Date:"):   # the .eml date gains seconds and a zone
                assert " ".join(line.split()) in flat, (name, line)


def test_every_type_a_format_names_is_a_file_it_writes(ds):
    for name in ("format1_mixed",):
        fmt = load_format(name)
        assert set(fmt["options"].get("file_types", {})) <= set(file_names(fmt)), name
        assert set(fmt["options"].get("note_types", {})) <= set(ds.notes), name


# --- shapes other systems write ---------------------------------------------------------

def test_json_shapes():
    plain = intake.json_tables('[{"id": 1, "name": "A"}, {"id": 2, "name": "B", "extra": null}]')
    assert plain == [("", [["id", "name", "extra"], ["1", "A", ""], ["2", "B", ""]])]
    page = intake.json_tables('{"meta": {"totalItems": 1}, "items": [{"id": 5, "address": {"street": "High St"}}]}')
    assert page == [("items", [["id", "address_street"], ["5", "High St"]])]
    two = intake.json_tables('{"landlords": [{"id": "L1", "n": "A"}], "tenants": [{"id": "T1", "n": "B"}]}')
    assert [name for name, _ in two] == ["landlords", "tenants"]
    assert intake.json_tables('{"note": "not a table"}') is None and intake.json_tables("hello") is None


def test_json_lists_inside_a_record():
    text = json.dumps([{"id": "T1", "related": [{"forename": "Ann", "isMain": True}, {"forename": "Bob", "isMain": False}],
                        "tags": ["a", "b"], "rent": 650.5}])
    ((_, grid),) = intake.json_tables(text)
    assert dict(zip(grid[0], grid[1])) == {
        "id": "T1", "related_forename": "Ann", "related_isMain": "true",       # the first item: plain names
        "related_2_forename": "Bob", "related_2_isMain": "false", "tags": "a; b", "rent": "650.5"}


def test_money_never_goes_through_a_float():
    assert intake._number_text("1234.5600000000001") == "1234.56"
    assert intake._number_text("1755.00") == "1755" and intake._number_text("0.10") == "0.1"
    text = writers.json_text(Table("t", ["id", "amount"], [["E1", "1450.10"]]))
    assert '"amount": 1450.10' in text


def test_workbook_with_shared_strings_title_lines_and_a_date_format(tmp_path):
    """A workbook as Excel itself saves it: shared strings, a title above the header, a custom
    date format, a cell with a time."""
    import zipfile
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    p = tmp_path / "book.xlsx"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                                      '<sheets><sheet name="Tenancies" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                                 '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/sharedStrings.xml", f'<sst {ns}><si><t>Tenancy report</t></si><si><t>Ref</t></si><si><t>Start</t></si>'
                                           '<si><t>Rent</t></si><si><r><t>T-</t></r><r><t>1</t></r></si></sst>')
        z.writestr("xl/styles.xml", f'<styleSheet {ns}><numFmts><numFmt numFmtId="164" formatCode="dd/mm/yyyy"/></numFmts>'
                                    '<cellXfs><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="22"/></cellXfs></styleSheet>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet {ns}><sheetData>'
                   '<row r="1"><c r="A1" t="s"><v>0</v></c></row><row r="2"/>'
                   '<row r="3"><c r="A3" t="s"><v>1</v></c><c r="B3" t="s"><v>2</v></c><c r="C3" t="s"><v>3</v></c></row>'
                   '<row r="4"><c r="A4" t="s"><v>4</v></c><c r="B4" s="1"><v>46115</v></c><c r="C4"><v>1755.5</v></c></row>'
                   '<row r="5"><c r="A5" t="str"><v>T-2</v></c><c r="B5" s="2"><v>46115.5</v></c></row>'
                   '</sheetData></worksheet>')
    ((part, (header, body, title_lines), title),) = intake.tables_of(p.read_bytes(), ".xlsx")
    assert part == "" and header == ["Ref", "Start", "Rent"] and title_lines == 2 and "Tenancy report" in title
    assert body == [["T-1", "2026-04-03", "1755.5"], ["T-2", "2026-04-03T12:00:00", ""]]


def test_a_broken_workbook_is_a_table_file_not_read(tmp_path):
    """Decided 2026-11-29: a file whose name says it is a table is never taken for a note."""
    (tmp_path / "x.xlsx").write_bytes(b"PK\x03\x04 not a workbook")
    con, files = loaded(tmp_path)
    assert [(f.name, f.kind, f.row_count) for f in files] == [("x.xlsx", "table", 0)]
    assert intake.not_a_table("x.xlsx", None) == "the file could not be opened as a workbook"


def test_a_damaged_csv_or_json_is_a_table_with_no_rows_not_a_note(tmp_path):
    """Trap Pack review: a bank export with an unclosed quote and a JSON file cut off were read as
    notes; the Reader found nothing and nobody was told."""
    damaged = {
        "bank.csv": 'Date,Payee,Amount\n01/05/2026,"Smith & Co,120.00\n02/05/2026,Jones,80.00\n',
        "list.json": '{"items": [{"title": "A", "year": 2020}, {"title": "B, cut off here',
        "empty.csv": "Date,Payee,Amount\n",
        "notes.txt": "Ordinary note, stays a document.",
    }
    for name, text in damaged.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    con, files = loaded(tmp_path)
    assert {f.name: (f.kind, f.row_count) for f in files} == {
        "bank.csv": ("table", 0), "list.json": ("table", 0), "empty.csv": ("table", 0), "notes.txt": ("doc", 0)}
    assert intake.not_a_table("bank.csv", damaged["bank.csv"]) == \
        "a quote is opened and never closed, so the rows run together"
    assert intake.not_a_table("list.json", damaged["list.json"]).startswith("the JSON does not parse (")
    assert intake.not_a_table("empty.csv", damaged["empty.csv"]) == "no rows under the header"


# --- an export that knows records only by system numbers (crm_alto) ---------------------

def test_alto_like_export_names_every_record_by_a_system_number(tmp_path, ds):
    from letmiga.generator.export import system_id
    assert generate(["--format", "crm_alto", "--out", str(tmp_path)]) == 0
    fmt = load_format("crm_alto")
    con, files = loaded(tmp_path / "crm_alto" / "handover_A")
    by = {names_: f for names_, f in ((f.name, f) for f in files)}
    names = file_names(fmt)
    assert all(by[names[t.name]].kind == "table" for t in tables(ds, fmt, "A"))
    owners = rows_of(con, by[names["owners.json"]].file_id)
    assert {(r["property_id"], r["contact_id"]) for r in owners} == {
        (system_id(p.ref), system_id(p.landlord_ref)) for p in ds.properties}
    text = " ".join(json.dumps(r) for f in files if f.kind == "table" for r in rows_of(con, f.file_id))
    assert not re.search(r'"(L|P|T|TN|E|D)-\d{3,4}"', text)  # no generator ref anywhere in the tables
    contact = rows_of(con, by[names["contacts.json"]].file_id)[0]
    assert {"people_forename", "people_surname", "people_emailAddresses_address", "address_postcode"} <= set(contact)


def test_eval_reads_the_answers_in_the_runs_ids():
    from letmiga.evaluate import answers_for_run, in_run_ids
    from letmiga.generator.export import system_id
    a = {"planted": [{"records": ["landlords:L-007", "landlords:L-055"], "survivor": "landlords:L-007",
                      "repointed": ["properties:P-038"]}, {"records": ["ledger:*"]}],
         "identity": {"landlords": {"L-055": "L-007"}, "properties": {"P-1": "P-1"}},
         "ours": {"expected": [{"incoming": "landlords:L-049", "our_ids": ["OL-0001"]}]}}
    got = answers_for_run(a, {"landlords"})
    assert got["planted"][0]["records"] == [f"landlords:{system_id('L-007')}", f"landlords:{system_id('L-055')}"]
    assert got["planted"][0]["repointed"] == ["properties:P-038"] and got["planted"][1]["records"] == ["ledger:*"]
    assert got["identity"] == {"landlords": {system_id("L-055"): system_id("L-007")}, "properties": {"P-1": "P-1"}}
    assert got["ours"]["expected"][0] == {"incoming": f"landlords:{system_id('L-049')}", "our_ids": ["OL-0001"]}
    assert in_run_ids(a, set()) == a


def test_watcher_knows_a_workbook_folder_it_has_already_taken(out):
    """A workbook is stored as one raw file per sheet; the folder must still count as seen."""
    from letmiga import watch
    folder = out / "format1_xlsx" / "handover_A"
    con, _ = loaded(folder)
    assert watch.folder_fingerprint(folder) in watch.known_fingerprints(con)
