"""Phase 1, Intake. SPEC §3, §4 raw layer, CLAUDE.md rules 10 and 17."""

import csv
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from letmiga import db, orchestrator
from letmiga.generator.cli import main as generate

NOW = "2026-11-28T12:00:00+00:00"


@pytest.fixture(scope="module")
def package_a(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    return out / "format1" / "handover_A"


@pytest.fixture
def con() -> sqlite3.Connection:
    return db.connect(":memory:")


def write(folder: Path, name: str, content: str | bytes) -> Path:
    p = folder / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return p


def rows_of(con, run_id, name) -> list[dict]:
    q = """SELECT r.data FROM raw_rows r JOIN raw_files f USING (run_id, file_id)
           WHERE r.run_id = ? AND f.name = ? ORDER BY r.row_no"""
    return [json.loads(d) for (d,) in con.execute(q, (run_id, name))]


# --- the generated package goes in whole and unchanged ---------------------------------

def test_package_a_every_row_and_doc_is_stored_as_is(con, package_a):
    res = orchestrator.run_folder(con, package_a, NOW)

    for path in sorted(package_a.rglob("*.csv")):
        name = path.relative_to(package_a).as_posix()
        with open(path, newline="", encoding="utf-8-sig") as f:
            expected = list(csv.DictReader(f))
        assert rows_of(con, res.run_id, name) == expected, name

    docs = dict(con.execute(
        "SELECT f.name, d.text FROM raw_docs d JOIN raw_files f USING (run_id, file_id) WHERE d.run_id = ?",
        (res.run_id,),
    ).fetchall())
    expected_docs = {p.relative_to(package_a).as_posix(): p.read_text("utf-8")
                     for p in package_a.rglob("*.txt")}
    assert docs == expected_docs


def test_sha256_matches_file_bytes(con, package_a):
    res = orchestrator.run_folder(con, package_a, NOW)
    for name, sha in con.execute("SELECT name, sha256 FROM raw_files WHERE run_id = ?", (res.run_id,)):
        assert sha == hashlib.sha256((package_a / name).read_bytes()).hexdigest()


# --- runs ------------------------------------------------------------------------------

def test_run_row_records_folder_and_passed_in_time(con, tmp_path):
    write(tmp_path, "a.csv", "x,y\n1,2\n")
    res = orchestrator.run_folder(con, tmp_path, NOW)
    run = con.execute("SELECT * FROM runs WHERE run_id = ?", (res.run_id,)).fetchone()
    assert (run["source_folder"], run["started_at"]) == (str(tmp_path), NOW)


def test_run_without_mapper_stops_never_done(con, tmp_path):
    # SPEC §7 Reconciliation: no run is 'done' without the money gate
    write(tmp_path, "a.csv", "x,y\n1,2\n")
    res = orchestrator.run_folder(con, tmp_path, NOW)
    run = con.execute("SELECT status, stop_reason FROM runs").fetchone()
    assert res.status == run["status"] == "stopped"
    assert "money gate not run" in run["stop_reason"]


def test_each_run_gets_its_own_id_and_rows(con, tmp_path):
    write(tmp_path, "a.csv", "x,y\n1,2\n")
    r1 = orchestrator.run_folder(con, tmp_path, NOW)
    r2 = orchestrator.run_folder(con, tmp_path, NOW)
    assert (r1.run_id, r2.run_id) == ("run-0001", "run-0002")
    assert rows_of(con, r1.run_id, "a.csv") == rows_of(con, r2.run_id, "a.csv") == [{"x": "1", "y": "2"}]


def test_same_folder_gives_same_file_ids(tmp_path):
    for n in ("b.csv", "a.csv", "notes/z.txt"):
        write(tmp_path, n, "x,y\n1,2\n" if n.endswith(".csv") else "hello")
    ids = []
    for _ in range(2):
        c = db.connect(":memory:")
        res = orchestrator.run_folder(c, tmp_path, NOW)
        ids.append([(f.file_id, f.name) for f in res.files])
    assert ids[0] == ids[1] == [("F-001", "a.csv"), ("F-002", "b.csv"), ("F-003", "notes/z.txt")]


def test_failed_intake_stops_run_and_writes_no_raw_rows(con, tmp_path, monkeypatch):
    write(tmp_path, "a.csv", "x,y\n1,2\n")

    def boom(*a, **k):
        con.execute("INSERT INTO raw_files VALUES ('run-0001', 'F-001', 'a.csv', 'h', 1, 'table')")
        raise OSError("disk gone")

    monkeypatch.setattr(orchestrator.intake, "load_folder", boom)
    with pytest.raises(OSError):
        orchestrator.run_folder(con, tmp_path, NOW)
    run = con.execute("SELECT status, stop_reason FROM runs").fetchone()
    assert run["status"] == "stopped" and "disk gone" in run["stop_reason"]
    assert con.execute("SELECT COUNT(*) FROM raw_files").fetchone()[0] == 0


def test_missing_folder_is_an_error(con, tmp_path):
    with pytest.raises(NotADirectoryError):
        orchestrator.run_folder(con, tmp_path / "nope", NOW)


# --- CLAUDE.md rule 10: raw tables are read-only after load ----------------------------

@pytest.mark.parametrize("sql", [
    "UPDATE raw_rows SET data = '{}'",
    "DELETE FROM raw_rows",
    "UPDATE raw_files SET sha256 = 'x'",
    "DELETE FROM raw_files",
    "UPDATE raw_docs SET text = 'x'",
    "DELETE FROM raw_docs",
])
def test_raw_tables_refuse_update_and_delete(con, tmp_path, sql):
    write(tmp_path, "a.csv", "x,y\n1,2\n")
    write(tmp_path, "n.txt", "a note")
    orchestrator.run_folder(con, tmp_path, NOW)
    with pytest.raises(sqlite3.IntegrityError, match="read-only"):
        con.execute(sql)


# --- what counts as a table, a doc, or unknown -----------------------------------------
# Detection looks at content, not file names: the export format is unknown (CLAUDE.md rule 8).

def kinds(con, tmp_path) -> dict:
    res = orchestrator.run_folder(con, tmp_path, NOW)
    return {f.name: (f.kind, f.row_count) for f in res.files}


def test_prose_with_commas_is_a_doc_not_a_table(con, tmp_path):
    write(tmp_path, "email.txt", "Hi team,\nplease see attached, thanks.\nOne more thing, two, three, four.\n")
    assert kinds(con, tmp_path) == {"email.txt": ("doc", 0)}


def test_other_delimiters_are_tables(con, tmp_path):
    write(tmp_path, "semi.txt", "a;b;c\n1;2;3\n4;5;6\n")
    write(tmp_path, "tabs.dat", "a\tb\n1\t2\n")
    assert kinds(con, tmp_path) == {"semi.txt": ("table", 2), "tabs.dat": ("table", 1)}


def test_binary_file_is_kept_as_unknown(con, tmp_path):
    write(tmp_path, "scan.pdf", b"%PDF\x00\x01\x02")
    assert kinds(con, tmp_path) == {"scan.pdf": ("unknown", 0)}


def test_hidden_files_are_skipped(con, tmp_path):
    write(tmp_path, ".DS_Store", b"\x00\x00")
    write(tmp_path, "a.csv", "x,y\n1,2\n")
    assert kinds(con, tmp_path) == {"a.csv": ("table", 1)}


def test_title_lines_above_the_header_are_skipped_and_kept(con, tmp_path):
    # report-style export: a title, a period line, a blank line, then the table
    write(tmp_path, "bank.csv", 'Bank Statement Summary\nPeriod: 1 May 2026 to 20 Nov 2026\n\n'
                                '"Account","Date","Balance"\n"Client","20 Nov 2026","£1,000.00"\n')
    res = orchestrator.run_folder(con, tmp_path, NOW)
    assert kinds(db.connect(":memory:"), tmp_path) == {"bank.csv": ("table", 1)}
    assert rows_of(con, res.run_id, "bank.csv") == [{"Account": "Client", "Date": "20 Nov 2026", "Balance": "£1,000.00"}]
    (kept,) = con.execute("SELECT text FROM raw_docs WHERE run_id = ?", (res.run_id,)).fetchone()
    assert kept.startswith("Bank Statement Summary") and "Period" in kept


def test_a_title_line_is_never_read_as_a_document(con, tmp_path):
    write(tmp_path, "t.csv", "Report\n\na,b\n1,2\n")
    write(tmp_path, "note.txt", "Just a note.\n")
    calls = []
    orchestrator.run_folder(con, tmp_path, NOW, mapper=lambda n, h, s: {"file_kind": "unknown", "mappings": []},
                            reader=lambda name, text: calls.append(name))
    assert calls == ["note.txt"]                       # the real document is read, the title line is not


def test_a_real_row_above_stops_the_title_search(con, tmp_path):
    # two filled cells on the first line: that is the header, not a title, so this is no table
    write(tmp_path, "x.txt", "Dear team, hello\n\na,b,c\n1,2,3\n")
    assert kinds(con, tmp_path) == {"x.txt": ("doc", 0)}


# --- rows are stored as they are, nothing lost -----------------------------------------

def test_cells_are_not_trimmed_or_retyped(con, tmp_path):
    write(tmp_path, "a.csv", 'Name,Amount\n"  Mohammed  Gibson ",0012.50\n')
    res = orchestrator.run_folder(con, tmp_path, NOW)
    assert rows_of(con, res.run_id, "a.csv") == [{"Name": "  Mohammed  Gibson ", "Amount": "0012.50"}]


def test_bom_crlf_and_cp1252_are_read(con, tmp_path):
    write(tmp_path, "bom.csv", b"\xef\xbb\xbfRef,Amount\r\nA,1\r\n")
    write(tmp_path, "win.csv", "Ref,Amount\nA,£250\n".encode("cp1252"))
    res = orchestrator.run_folder(con, tmp_path, NOW)
    assert rows_of(con, res.run_id, "bom.csv") == [{"Ref": "A", "Amount": "1"}]
    assert rows_of(con, res.run_id, "win.csv") == [{"Ref": "A", "Amount": "£250"}]


def test_blank_lines_are_not_rows_but_keep_row_numbers(con, tmp_path):
    write(tmp_path, "a.csv", "x,y\n1,2\n\n,\n3,4\n")
    res = orchestrator.run_folder(con, tmp_path, NOW)
    got = con.execute("SELECT row_no FROM raw_rows WHERE run_id = ? ORDER BY row_no", (res.run_id,)).fetchall()
    assert [r[0] for r in got] == [1, 4]
    assert res.files[0].row_count == 2


def test_repeated_and_blank_headers_keep_every_cell(con, tmp_path):
    write(tmp_path, "a.csv", "Name,Name,,x\nA,B,C,D\n")
    res = orchestrator.run_folder(con, tmp_path, NOW)
    assert rows_of(con, res.run_id, "a.csv") == [{"Name": "A", "Name (2)": "B", "column_3": "C", "x": "D"}]


def test_ragged_row_keeps_extra_cells(con, tmp_path):
    lines = ["a,b"] + ["1,2"] * 10 + ["3,4,5"]
    write(tmp_path, "a.csv", "\n".join(lines) + "\n")
    res = orchestrator.run_folder(con, tmp_path, NOW)
    assert rows_of(con, res.run_id, "a.csv")[-1] == {"a": "3", "b": "4", "_extra_1": "5"}


def test_an_older_database_gets_the_new_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, source_folder TEXT NOT NULL, started_at TEXT NOT NULL, "
                "status TEXT NOT NULL, stop_reason TEXT)")
    old.execute("INSERT INTO runs VALUES ('run-0001', 'x', 't', 'done', NULL)")
    old.commit()
    old.close()
    con = db.connect(path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
    assert "phase" in cols
    assert con.execute("SELECT run_id, status FROM runs").fetchone()[:] == ("run-0001", "done")


def test_run_records_its_phase(tmp_path):
    write(tmp_path, "a.csv", "x,y\n1,2\n")
    con = db.connect(":memory:")
    orchestrator.run_folder(con, tmp_path, NOW)
    assert con.execute("SELECT phase FROM runs").fetchone()[0] == "intake"
