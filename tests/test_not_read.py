"""Files in a format this tool does not read (PDF, Word, ...): kept as they came, never taken for
text, and sent to a person as a document not read. SPEC §16 (no PDF parsing), §7 careful mode."""

import shutil
from pathlib import Path

import pytest

from letmiga import db, intake, normalize, orchestrator, ui
from letmiga.generator.cli import main as generate

NOW = "2026-11-28T12:00:00+00:00"
FIXTURE = Path(__file__).parent / "fixtures" / "format1_field_map.json"
PDF_WITHOUT_ZERO_BYTES = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"


def docx(*paragraphs: str) -> bytes:
    import io
    import zipfile
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
                                        f'2006/main"><w:body>{body}</w:body></w:document>')
    return buf.getvalue()


def test_a_word_document_is_read_for_its_text_and_never_as_a_table():
    assert intake.decode(docx("Hello, world", "a,b,c"), ".docx") == "Hello, world\na,b,c"
    assert intake.decode(b"PK\x03\x04 broken", ".docx") is None


def test_a_pdf_is_never_taken_for_text_even_without_a_zero_byte():
    assert intake.decode(PDF_WITHOUT_ZERO_BYTES, ".pdf") is None
    assert intake.decode(PDF_WITHOUT_ZERO_BYTES, ".PDF") is None
    assert intake.decode(b"a,b\n1,2\n", ".csv") == "a,b\n1,2\n"


@pytest.fixture(scope="module")
def run_with_files(tmp_path_factory):
    out = tmp_path_factory.mktemp("gen")
    assert generate(["--format", "format1", "--out", str(out)]) == 0
    folder = out / "with_files"
    shutil.copytree(out / "format1" / "handover_A", folder)
    (folder / "documents").mkdir()
    (folder / "documents" / "lease.pdf").write_bytes(PDF_WITHOUT_ZERO_BYTES)
    (folder / "documents" / "letter.docx").write_bytes(b"PK\x03\x04\x00\x00not a real docx")
    (folder / "documents" / "note.docx").write_bytes(docx("Dear agent, my phone is now 07700 900999.", "Kind regards"))
    path = tmp_path_factory.mktemp("db") / "run.db"
    con = db.connect(path)
    res = orchestrator.run_folder(con, folder, NOW, normalize.fixture_mapper(FIXTURE))
    return con, res, path


def test_each_unread_file_is_kept_and_becomes_a_case_for_a_person(run_with_files):
    con, res, _ = run_with_files
    kinds = dict(con.execute("SELECT name, kind FROM raw_files WHERE run_id = ? AND name LIKE 'documents/%'",
                             (res.run_id,)).fetchall())
    assert kinds == {"documents/lease.pdf": "unknown", "documents/letter.docx": "unknown",
                     "documents/note.docx": "doc"}                 # a real .docx is read like a note
    cases = {r for (r,) in con.execute(
        "SELECT r.record_id FROM cases c JOIN case_records r USING (run_id, case_id) "
        "WHERE c.run_id = ? AND c.case_type = 'document_not_read' AND c.status = 'flagged'", (res.run_id,))}
    assert cases == {"documents/lease.pdf", "documents/letter.docx"}
    ev = [s for (s,) in con.execute("SELECT e.summary FROM evidence e JOIN cases c USING (run_id, case_id) "
                                    "WHERE c.run_id = ? AND c.case_type = 'document_not_read'", (res.run_id,))]
    assert all("format this tool does not read" in s for s in ev)


def test_the_screen_says_it_cannot_read_the_file(run_with_files, monkeypatch):
    con, res, path = run_with_files
    ro = ui.read_only(path)
    files = {f["name"]: f for f in ui.files(ro, res.run_id)}
    assert files["documents/lease.pdf"]["state"] == "not read" and files["documents/lease.pdf"]["format"] == "PDF"
    d = ui.file_content(ro, res.run_id, files["documents/letter.docx"]["file_id"])
    assert d["kind"] == "unknown" and d["format"] == "DOCX" and "text" not in d and "rows" not in d
    opened = []
    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kw: opened.append(cmd))
    ok, shown = ui.reveal(ro, res.run_id, files["documents/lease.pdf"]["file_id"], open_it=True)
    assert ok and shown.endswith("lease.pdf") and "-R" not in opened[-1]          # opened, not revealed
