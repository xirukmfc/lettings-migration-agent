"""Write tables as an Excel workbook or as JSON, the way real exports do: Excel with dates and
numbers as typed cells, JSON with nested objects under an API page envelope. Standard library only.
The product reads these back in letmiga.intake; tests/test_file_types.py checks nothing is lost."""

import io
import json
import re
import zipfile
from datetime import date, datetime
from xml.sax.saxutils import escape

from .reshape import Table

_NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?")
_EPOCH = date(1899, 12, 30)


def _cell_xml(ref: str, text: str, date_formats: list[str]) -> str:
    if text == "":
        return ""
    for f in date_formats:
        try:
            d = datetime.strptime(text, f).date()
        except ValueError:
            continue
        return f'<c r="{ref}" s="1"><v>{(d - _EPOCH).days}</v></c>'  # a real date cell
    if _NUMBER.fullmatch(text):
        return f'<c r="{ref}"><v>{text}</v></c>'
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'


def _col(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def xlsx_bytes(sheets: list[tuple[str, Table]], date_formats: list[str]) -> bytes:
    """A workbook with one sheet per table. Cells that read as a date in one of `date_formats`
    (formats with no time part) are Excel dates; plain numbers are number cells; the header and
    everything else is text. A phone number with a leading zero stays text."""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{n}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                             for n in range(1, len(sheets) + 1)) + "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml",
                   f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>'
                   + "".join(f'<sheet name="{escape(name)}" sheetId="{n}" r:id="rId{n}"/>'
                             for n, (name, _) in enumerate(sheets, start=1)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{n}" Type="{rel}/worksheet" Target="worksheets/sheet{n}.xml"/>'
                             for n in range(1, len(sheets) + 1))
                   + f'<Relationship Id="rId{len(sheets) + 1}" Type="{rel}/styles" Target="styles.xml"/></Relationships>')
        z.writestr("xl/styles.xml",
                   f'<?xml version="1.0" encoding="UTF-8"?><styleSheet xmlns="{ns}"><fonts count="1"><font/></fonts>'
                   '<fills count="1"><fill/></fills><borders count="1"><border/></borders>'
                   '<cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0"/>'
                   '<xf numFmtId="14" applyNumberFormat="1"/></cellXfs></styleSheet>')
        for n, (_, t) in enumerate(sheets, start=1):
            rows = [f'<row r="1">' + "".join(
                f'<c r="{_col(i)}1" t="inlineStr"><is><t xml:space="preserve">{escape(h)}</t></is></c>'
                for i, h in enumerate(t.headers)) + "</row>"]
            for r, cells in enumerate(t.rows, start=2):
                rows.append(f'<row r="{r}">' + "".join(_cell_xml(f"{_col(i)}{r}", c, date_formats)
                                                      for i, c in enumerate(cells)) + "</row>")
            z.writestr(f"xl/worksheets/sheet{n}.xml",
                       f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{ns}"><sheetData>'
                       + "".join(rows) + "</sheetData></worksheet>")
    return buf.getvalue()


_RAW = "\u0001num:"   # marks a number to be written as its own digits, never through a float


def _typed(text: str):
    if text == "":
        return None
    if text in ("true", "false"):
        return text == "true"
    if _NUMBER.fullmatch(text):
        return _RAW + text
    return text


def json_text(t: Table, nest: str = "_", envelope: str = "_embedded") -> str:
    """The table as a page of an API: {"<envelope>": [records], "pageNumber": 1, ...}. A header
    "a_b_c" becomes {"a": {"b": {"c": value}}}; numbers and true / false are typed; an empty cell
    is null."""
    records = []
    for cells in t.rows:
        rec: dict = {}
        for h, c in zip(t.headers, cells):
            node, parts = rec, h.split(nest) if nest else [h]
            for p in parts[:-1]:
                node = node.setdefault(p, {})
            node[parts[-1]] = _typed(c)
        records.append(rec)
    page = {envelope: records, "pageNumber": 1, "pageSize": len(records), "pageCount": len(records),
            "totalPageCount": 1, "totalCount": len(records)}
    text = json.dumps(page, indent=1, ensure_ascii=False)
    return re.sub(r'"\\u0001num:(-?[0-9.]+)"', r"\1", text) + "\n"


# --- documents: a note written as an email, a PDF or a Word file (format1_mixed) ----------------

def eml_bytes(text: str) -> bytes:
    """A note that starts with mail headers ("From: ...", a blank line, the body) as a real .eml.
    A Date without seconds or zone gets ":00 +0000" so it is a valid RFC 5322 date."""
    from email.message import EmailMessage
    head, _, body = text.partition("\n\n")
    msg = EmailMessage()
    for line in head.splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        if key.strip() == "Date":
            value = re.sub(r"(\d\d:\d\d)$", r"\1:00 +0000", value)
        msg[key.strip()] = value
    msg.set_content(body.strip() + "\n")
    return msg.as_bytes()


def docx_bytes(text: str) -> bytes:
    """A Word .docx with one paragraph per line of the text."""
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    paras = "".join(f'<w:p><w:r><w:t xml:space="preserve">{escape(line)}</w:t></w:r></w:p>'
                    for line in text.splitlines())
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml",
                   f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{w}"><w:body>{paras}</w:body></w:document>')
    return buf.getvalue()


def _pdf_string(s: str) -> str:
    out = []
    for b in s.encode("cp1252", errors="replace"):   # WinAnsi: keeps £ and dashes
        c = chr(b)
        out.append("\\" + c if c in "\\()" else c if 32 <= b < 127 else f"\\{b:03o}")
    return "(" + "".join(out) + ")"


def pdf_bytes(text: str, width: int = 100) -> bytes:
    """A one-page PDF of the text in Helvetica, long lines wrapped at `width` characters."""
    lines = []
    for line in text.splitlines():
        while len(line) > width:
            cut = line.rfind(" ", 0, width)
            cut = cut if cut > 0 else width
            lines.append(line[:cut])
            line = line[cut:].lstrip()
        lines.append(line)
    stream = "BT /F1 9 Tf 12 TL 50 790 Td\n" + "".join(f"{_pdf_string(s)} Tj T*\n" for s in lines) + "ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            f"<< /Length {len(stream.encode('latin-1'))} >>\nstream\n{stream}\nendstream"]
    out, offsets = "%PDF-1.4\n", []
    for n, o in enumerate(objs, start=1):
        offsets.append(len(out.encode("latin-1")))
        out += f"{n} 0 obj\n{o}\nendobj\n"
    xref = len(out.encode("latin-1"))
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("latin-1")


NOTE_WRITERS = {"txt": lambda text: text.encode("utf-8"), "eml": eml_bytes, "pdf": pdf_bytes, "docx": docx_bytes}
