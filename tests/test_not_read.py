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


def pdf(*lines: str) -> bytes:
    stream = "BT /F1 12 Tf 72 760 Td 16 TL " + " ".join(f"({l}) Tj T*" for l in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
            "/Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    x = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()


def test_a_pdf_with_text_is_read_and_one_without_is_not():
    got = intake.decode(pdf("Tenancy agreement for Flat 2", "Deposit 1,500.00 GBP"), ".pdf")
    assert got == "Tenancy agreement for Flat 2\nDeposit 1,500.00 GBP"
    assert intake.decode(pdf(), ".pdf") is None                 # a page with no text: like a scan
    assert intake.decode(b"%PDF-1.4 damaged", ".pdf") is None


PLAIN_EML = (b"From: Ana Lee <ana@example.com>\r\nTo: lettings@example.org\r\nSubject: Flat 2 keys\r\n"
             b"Date: Mon, 2 Nov 2026 09:00:00 +0000\r\nX-Hidden: not shown to a person\r\n"
             b"Content-Type: text/plain; charset=utf-8\r\n\r\nThe keys for Flat 2 are with the porter.\r\n")


def test_an_email_is_read_for_its_headers_and_body():
    got = intake.decode(PLAIN_EML, ".eml")
    assert got == ("From: Ana Lee <ana@example.com>\nTo: lettings@example.org\n"
                   "Date: Mon, 02 Nov 2026 09:00:00 +0000\nSubject: Flat 2 keys\n\n"
                   "The keys for Flat 2 are with the porter.")
    assert "X-Hidden" not in got


def test_an_email_prefers_plain_text_names_attachments_and_falls_back_to_html():
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"], m["Subject"] = "a@example.com", "Rent"
    m.set_content("Rent paid on the 1st.")
    m.add_alternative("<p>Rent paid on the <b>1st</b>.</p>", subtype="html")
    m.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="statement.pdf")
    got = intake.decode(m.as_bytes(), ".eml")
    assert "Rent paid on the 1st." in got and "<b>" not in got
    assert got.endswith("Attachment (not read): statement.pdf")
    h = EmailMessage()
    h["Subject"] = "Only HTML"
    h.set_content("<p>Hello</p>", subtype="html")
    assert "<p>Hello</p>" in intake.decode(h.as_bytes(), ".eml")
    assert intake.decode(b"Subject: empty\r\n\r\n", ".eml") is None     # no text body: a person opens it
    assert intake.decode(b"\x00\x01", ".msg") is None                    # Outlook .msg is still not read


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
    (folder / "documents" / "agreement.pdf").write_bytes(pdf("Tenancy agreement for Flat 2, 19 Brigstocke Road"))
    path = tmp_path_factory.mktemp("db") / "run.db"
    con = db.connect(path)
    res = orchestrator.run_folder(con, folder, NOW, normalize.fixture_mapper(FIXTURE))
    return con, res, path


def test_each_unread_file_is_kept_and_becomes_a_case_for_a_person(run_with_files):
    con, res, _ = run_with_files
    kinds = dict(con.execute("SELECT name, kind FROM raw_files WHERE run_id = ? AND name LIKE 'documents/%'",
                             (res.run_id,)).fetchall())
    assert kinds == {"documents/lease.pdf": "unknown", "documents/letter.docx": "unknown",
                     "documents/note.docx": "doc", "documents/agreement.pdf": "doc"}   # read like notes
    cases = {r for (r,) in con.execute(
        "SELECT r.record_id FROM cases c JOIN case_records r USING (run_id, case_id) "
        "WHERE c.run_id = ? AND c.case_type = 'document_not_read' AND c.status = 'flagged'", (res.run_id,))}
    assert cases == {"documents/lease.pdf", "documents/letter.docx"}
    ev = [s for (s,) in con.execute("SELECT e.summary FROM evidence e JOIN cases c USING (run_id, case_id) "
                                    "WHERE c.run_id = ? AND c.case_type = 'document_not_read'", (res.run_id,))]
    assert all("a person should open it" in s for s in ev)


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
