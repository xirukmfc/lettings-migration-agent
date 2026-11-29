"""Phase 1, Intake. SPEC §3: reads the handover folder, writes `raw_*`.

Stores every file exactly as it came. Nothing is interpreted here: a table row is
kept as {column header: cell text}, a document as its full text. What the columns
mean is decided later by the Mapper (CLAUDE.md rule 8).
"""

import csv
import hashlib
import io
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

DELIMITERS = (",", ";", "\t", "|")
# A file is a table when most rows have as many cells as the header.
TABLE_MIN_SHARE = 0.9
# Title lines a report-style export may have above its header.
MAX_PREAMBLE = 10
# Key for cells beyond the header: '_extra_1', '_extra_2', ...
EXTRA_PREFIX = "_extra_"


@dataclass
class Loaded:
    file_id: str
    name: str
    kind: str
    row_count: int


def list_files(folder: Path) -> list[Path]:
    """All files under the folder, sorted, hidden files skipped. Sorting keeps file ids stable."""
    return sorted(
        p for p in folder.rglob("*")
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(folder).parts)
    )


# Formats this tool does not read (yet). Known by name, so a PDF without a zero byte is never taken
# for a text and handed to the Reader as noise. Kept as they came, and sent to a person.
NOT_READ = {".doc", ".rtf", ".odt", ".xls", ".ods", ".png", ".jpg", ".jpeg", ".gif",
            ".heic", ".tif", ".tiff", ".zip", ".msg"}


EML_HEADERS = ("From", "To", "Cc", "Reply-To", "Date", "Subject")


def eml_text(raw: bytes) -> str | None:
    """The text of an email saved as .eml (added 2026-11-29, Trap Pack run 1: four unread emails sent
    ten decisions to a person). The headers a person sees, then the body: the plain text part, or
    the HTML part as it is when there is no plain one (an .html note is read the same way).
    Attachments are named, not read. Standard library only. None when there is no text body."""
    import email
    import email.policy
    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        head = [f"{h}: {msg[h]}" for h in EML_HEADERS if msg[h]]
        part = msg.get_body(preferencelist=("plain", "html"))
        body = part.get_content() if part is not None else ""
        files = [p.get_filename() for p in msg.iter_attachments() if p.get_filename()]
    except Exception:  # a damaged message, a bad charset: all of them mean "not read"
        return None
    if not body.strip():
        return None
    tail = [f"Attachment (not read): {f}" for f in files]
    return "\n".join(head + [""] + [body.strip()] + ([""] + tail if tail else []))


def docx_text(raw: bytes) -> str | None:
    """The text of a Word .docx: it is a zip of XML; paragraphs become lines. Standard library only.
    None when the file is not a readable .docx."""
    import io
    import re
    import zipfile
    from xml.etree import ElementTree as ET
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            root = ET.fromstring(z.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        return None
    lines = []
    for para in root.iter(w + "p"):
        parts = []
        for node in para.iter():
            if node.tag == w + "t" and node.text:
                parts.append(node.text)
            elif node.tag in (w + "tab",):
                parts.append("\t")
            elif node.tag in (w + "br", w + "cr"):
                parts.append("\n")
        lines.append("".join(parts))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return text or None


def pdf_text(raw: bytes) -> str | None:
    """The text of a PDF, page by page (pypdf, chosen 2026-11-28: PDF needs a real reader). None for a
    scan with no text layer, a damaged file or one locked with a password: those go to a person."""
    import io
    import logging
    import re
    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)   # a damaged file is said once, as "not read"
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted and not reader.decrypt(""):
            return None
        pages = [(pg.extract_text() or "").strip() for pg in reader.pages]
    except Exception:  # pypdf raises many kinds on a damaged file; all of them mean "not read"
        return None
    text = re.sub(r"\n{3,}", "\n\n", "\n\n".join(p for p in pages if p)).strip()
    return text if len(re.findall(r"[A-Za-z0-9]", text)) >= 20 else None   # a scan has no real text


# --- tables that are not delimited text: Excel workbooks and JSON ------------------------
# Both end as the same thing a CSV does: a header and rows of text cells. A workbook's sheets and
# a JSON file's record lists are separate tables. Nothing is interpreted beyond the cell's own
# type: an Excel date cell is written as an ISO date, a number as its digits.

_XL = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XL_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_DATE_FORMATS = set(range(14, 23)) | set(range(27, 37)) | {45, 46, 47} | set(range(50, 59))


def _number_text(v: str) -> str:
    """A stored number as plain digits: 1755, 550.5. Binary float noise (1234.5600000000001) is
    rounded away; no float is used (CLAUDE.md rule 7)."""
    from decimal import Decimal, InvalidOperation
    try:
        d = Decimal(v)
    except InvalidOperation:
        return v
    d = d.quantize(Decimal("1e-9")).normalize()
    return format(d, "f") if d != 0 else "0"


def _excel_date(v: str) -> str:
    """An Excel serial day number to an ISO date, or an ISO datetime when it has a time part."""
    from datetime import datetime, timedelta
    from decimal import Decimal
    serial = Decimal(v)
    days = int(serial)
    seconds = int(((serial - days) * 86400).to_integral_value())
    moment = datetime(1899, 12, 30) + timedelta(days=days, seconds=seconds)
    return moment.date().isoformat() if seconds == 0 else moment.isoformat()


def _date_styles(z) -> set[int]:
    """Indexes of the cell styles that show a number as a date or a time."""
    import re
    from xml.etree import ElementTree as ET
    try:
        root = ET.fromstring(z.read("xl/styles.xml"))
    except KeyError:
        return set()
    custom = {}
    for f in root.iter(_XL + "numFmt"):
        code = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", f.get("formatCode", "")).lower()
        custom[int(f.get("numFmtId"))] = bool(re.search(r"[dmyhs]", code)) and "general" not in code
    out = set()
    xfs = root.find(_XL + "cellXfs")
    for i, xf in enumerate(xfs if xfs is not None else []):
        fid = int(xf.get("numFmtId", "0"))
        if fid in _DATE_FORMATS or custom.get(fid):
            out.add(i)
    return out


def _column_index(ref: str) -> int:
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1


def xlsx_sheets(raw: bytes) -> list[tuple[str, list[list[str]]]] | None:
    """(sheet name, rows of text cells) for every sheet of a workbook, in workbook order. None when
    the file is not a readable .xlsx. Standard library only."""
    import io
    import zipfile
    from xml.etree import ElementTree as ET
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
        book = ET.fromstring(z.read("xl/workbook.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        return None
    try:
        strings = ["".join(t.text or "" for t in si.iter(_XL + "t"))
                   for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(_XL + "si")]
    except KeyError:
        strings = []
    try:
        rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels")).iter(_PKG_REL + "Relationship")}
    except KeyError:
        rels = {}
    dates = _date_styles(z)
    out = []
    for n, sheet in enumerate(book.iter(_XL + "sheet"), start=1):
        target = rels.get(sheet.get(_XL_REL + "id")) or f"worksheets/sheet{n}.xml"
        path = target.lstrip("/") if target.startswith("/") else "xl/" + target
        try:
            root = ET.fromstring(z.read(path))
        except (KeyError, ET.ParseError):
            continue
        rows = []
        for row in root.iter(_XL + "row"):
            cells: list[str] = []
            for c in row.iter(_XL + "c"):
                i = _column_index(c.get("r", "")) if c.get("r") else len(cells)
                while len(cells) <= i:
                    cells.append("")
                v, kind = c.find(_XL + "v"), c.get("t", "n")
                if kind == "inlineStr":
                    text = "".join(t.text or "" for t in c.iter(_XL + "t"))
                elif v is None or v.text is None:
                    text = ""
                elif kind == "s":
                    text = strings[int(v.text)] if int(v.text) < len(strings) else ""
                elif kind == "b":
                    text = "true" if v.text == "1" else "false"
                elif kind == "n":
                    try:
                        text = _excel_date(v.text) if int(c.get("s", "0")) in dates else _number_text(v.text)
                    except (ValueError, ArithmeticError, OverflowError):
                        text = v.text
                else:
                    text = v.text
                cells[i] = text
            rows.append(cells)
        width = max((len(r) for r in rows), default=0)
        out.append((sheet.get("name") or f"Sheet{n}", [r + [""] * (width - len(r)) for r in rows]))
    return out


JSON_JOIN = "_"   # a nested key: address.line1 -> address_line1


def _flatten(value, prefix: str, out: dict) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            _flatten(v, f"{prefix}{JSON_JOIN}{k}" if prefix else str(k), out)
    elif isinstance(value, list):
        if value and all(isinstance(x, dict) for x in value):
            for n, item in enumerate(value, start=1):  # the first item is the main one: plain names
                _flatten(item, prefix if n == 1 else f"{prefix}{JSON_JOIN}{n}", out)
        else:
            out[prefix] = "; ".join(_scalar(x) for x in value)
    else:
        out[prefix] = _scalar(value)


def _scalar(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return _number_text(repr(v))
    return str(v) if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False)


def _record_lists(data, name: str = "", depth: int = 0) -> list[tuple[str, list[dict]]]:
    """The lists of records in a JSON value: the value itself, or lists found under its keys
    (an API page keeps them under a key such as _embedded, items, data)."""
    if isinstance(data, list):
        return [(name, data)] if data and all(isinstance(x, dict) for x in data) else []
    if isinstance(data, dict) and depth < 3:
        found = []
        for k, v in data.items():
            found += _record_lists(v, str(k), depth + 1)
        return found
    return []


def json_tables(text: str) -> list[tuple[str, list[list[str]]]] | None:
    """(name, rows of text cells with the header first) for each list of records in a JSON file.
    Nested objects become columns joined by "_"; None when the text is not JSON or holds no list
    of records."""
    try:
        data = json.loads(text, parse_float=lambda x: x, parse_int=lambda x: x)
    except (ValueError, RecursionError):
        return None
    out = []
    for name, records in _record_lists(data):
        flat = []
        for rec in records:
            row: dict = {}
            _flatten(rec, "", row)
            flat.append(row)
        header = list(dict.fromkeys(k for row in flat for k in row))
        if len(header) < 2:
            continue
        out.append((name, [header] + [[row.get(h, "") for h in header] for row in flat]))
    return out or None


def _grid_table(grid: list[list[str]]) -> tuple[list[str], list[list[str]], int] | None:
    """The header and rows of a grid of cells, with the same rules as a delimited file (title
    lines above the header are skipped)."""
    buf = io.StringIO(newline="")
    csv.writer(buf).writerows(grid)
    return parse_table(buf.getvalue())


def tables_of(raw: bytes, suffix: str) -> list[tuple[str, tuple, str]] | None:
    """Every table in a file: (part name, (header, rows, title lines), text of the title lines).
    The part name is empty for a file that is one table; a workbook with several sheets or a JSON
    file with several record lists gives one part each. None when the file holds no table."""
    suffix = suffix.lower()
    if suffix == ".xlsx":
        sheets = xlsx_sheets(raw)
        if sheets is None:
            return None
        parts = []
        for name, grid in sheets:
            t = _grid_table(grid)
            if t is not None:
                title = "\n".join(",".join(r) for r in grid[:t[2]]) if t[2] else ""
                parts.append((name, t, title))
        if len(parts) == 1:
            parts = [("", parts[0][1], parts[0][2])]
        return parts or None
    if suffix in (".docx", ".pdf"):
        return None  # a Word or PDF document is always a document: its text is never a table
    text = decode(raw, suffix)
    if text is None:
        return None
    if suffix == ".json" or text.lstrip()[:1] in ("{", "["):
        found = json_tables(text)
        if found is not None:
            parts = [(name, (grid[0], grid[1:], 0), "") for name, grid in found]
            if len(parts) == 1:
                parts = [("", parts[0][1], "")]
            return parts
    t = parse_table(text)
    if t is None:
        return None
    return [("", t, "\n".join(text.splitlines()[:t[2]]) if t[2] else "")]


def is_table_file(path: Path) -> bool:
    return tables_of(path.read_bytes(), path.suffix) is not None


def decode(raw: bytes, suffix: str = "") -> str | None:
    """Text of the file, or None when it is binary or a format that is not read. Word .docx and PDF are
    read for their text (the Reader reads them like notes); one with no text stays not read."""
    if suffix.lower() == ".docx":
        return docx_text(raw)
    if suffix.lower() == ".pdf":
        return pdf_text(raw)
    if suffix.lower() == ".eml":
        return eml_text(raw)
    if suffix.lower() in NOT_READ or suffix.lower() == ".xlsx" or b"\x00" in raw:
        return None  # a workbook is read as tables (tables_of) or not at all: never as text
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def _filled(row: list[str]) -> int:
    return sum(1 for c in row if c.strip())


def parse_table(text: str) -> tuple[list[str], list[list[str]], int] | None:
    """Header, rows and the number of title lines above the header, if the text is a
    delimited table, else None. Report-style exports often start with a title, a period
    line and a blank line before the header; those lines (blank or one filled cell, at
    most MAX_PREAMBLE of them) are skipped, not taken as the header."""
    best = None
    for d in DELIMITERS:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=d))
        for start in range(min(MAX_PREAMBLE, len(rows) - 1) + 1):
            if start and _filled(rows[start - 1]) > 1:
                break                                   # a real row above: no more title lines
            header, body = rows[start], rows[start + 1:]
            if len(header) < 2 or _filled(header) < 2:
                continue
            filled = [r for r in body if any(c.strip() for c in r)]
            if not filled:
                continue
            share = sum(len(r) == len(header) for r in filled) / len(filled)
            if share >= TABLE_MIN_SHARE:
                if best is None or len(header) > len(best[0]):
                    best = (header, body, start)
                break
    return best


def column_names(header: list[str]) -> list[str]:
    """Header cells as JSON keys: blanks get a position name, repeats get a suffix."""
    out, seen = [], {}
    for i, h in enumerate(header, start=1):
        name = h if h.strip() else f"column_{i}"
        seen[name] = seen.get(name, 0) + 1
        out.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    return out


def row_data(names: list[str], cells: list[str]) -> dict:
    data = dict(zip(names, cells))
    for i, extra in enumerate(cells[len(names):], start=1):
        data[f"{EXTRA_PREFIX}{i}"] = extra  # more cells than headers: kept, not dropped
    return data


PART = re.compile(r" \[[^\]]*\]$")   # "<file> [<part>]": one table of a file with several


# A file whose name says it is a table. When no table can be read from it, it is a table file not
# read, never a note: decided 2026-11-29 after the Trap Pack review (a bank export with an unclosed
# quote and a JSON file cut off were read as notes, the Reader found nothing, nobody was told).
TABLE_SUFFIXES = {".csv", ".tsv", ".json", ".xlsx"}


def not_a_table(name: str, text: str | None) -> str:
    """Why no table could be read from a file whose name says it holds one: for a person."""
    suffix = Path(name).suffix.lower()
    if suffix == ".xlsx" or text is None:
        return "the file could not be opened as a workbook" if suffix == ".xlsx" else "the file has no text"
    if suffix == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as e:
            return f"the JSON does not parse ({e.msg}, line {e.lineno}): cut off or damaged"
        return "the JSON holds no list of records"
    if text.count('"') % 2:
        return "a quote is opened and never closed, so the rows run together"
    if len([line for line in text.splitlines() if line.strip()]) < 2:
        return "no rows under the header"
    return "its rows do not line up under one header"


def load_folder(con: sqlite3.Connection, run_id: str, folder: Path) -> list[Loaded]:
    """Write every file of the folder into the raw layer. Caller owns the transaction. A file
    with several tables (workbook sheets, JSON record lists) is stored as one raw file per table,
    named "<file> [<part>]"."""
    loaded = []
    n = 0
    for path in list_files(folder):
        raw = path.read_bytes()
        name = path.relative_to(folder).as_posix()
        sha = hashlib.sha256(raw).hexdigest()
        parts = tables_of(raw, path.suffix)
        entries = []
        if parts is not None:
            for part, table, title in parts:
                names = column_names(table[0])
                rows = [(row_no, row_data(names, cells))
                        for row_no, cells in enumerate(table[1], start=1)
                        if any(c.strip() for c in cells)]  # blank lines are not rows
                entries.append((f"{name} [{part}]" if part else name, "table", rows, title or None))
        elif path.suffix.lower() in TABLE_SUFFIXES:   # a table that cannot be read: kept, no rows
            entries.append((name, "table", [], decode(raw, path.suffix)))
        else:
            text = decode(raw, path.suffix)
            entries.append((name, "doc", [], text) if text is not None else (name, "unknown", [], None))
        for entry_name, kind, rows, preamble in entries:
            n += 1
            file_id = f"F-{n:03d}"
            con.execute(
                "INSERT INTO raw_files (run_id, file_id, name, sha256, row_count, kind) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, file_id, entry_name, sha, len(rows), kind),
            )
            con.executemany(
                "INSERT INTO raw_rows (run_id, file_id, row_no, data) VALUES (?, ?, ?, ?)",
                [(run_id, file_id, r, json.dumps(d, ensure_ascii=False)) for r, d in rows],
            )
            if preamble is not None:  # a document's text, or a table's title lines: kept as they came
                con.execute(
                    "INSERT INTO raw_docs (run_id, file_id, text) VALUES (?, ?, ?)", (run_id, file_id, preamble)
                )
            loaded.append(Loaded(file_id, entry_name, kind, len(rows)))
    return loaded
