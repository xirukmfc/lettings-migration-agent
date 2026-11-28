"""Phase 1, Intake. SPEC §3: reads the handover folder, writes `raw_*`.

Stores every file exactly as it came. Nothing is interpreted here: a table row is
kept as {column header: cell text}, a document as its full text. What the columns
mean is decided later by the Mapper (CLAUDE.md rule 8).
"""

import csv
import hashlib
import io
import json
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
NOT_READ = {".doc", ".rtf", ".odt", ".xls", ".xlsx", ".ods", ".png", ".jpg", ".jpeg", ".gif",
            ".heic", ".tif", ".tiff", ".zip", ".msg", ".eml"}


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


def decode(raw: bytes, suffix: str = "") -> str | None:
    """Text of the file, or None when it is binary or a format that is not read. Word .docx and PDF are
    read for their text (the Reader reads them like notes); one with no text stays not read."""
    if suffix.lower() == ".docx":
        return docx_text(raw)
    if suffix.lower() == ".pdf":
        return pdf_text(raw)
    if suffix.lower() in NOT_READ or b"\x00" in raw:
        return None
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


def load_folder(con: sqlite3.Connection, run_id: str, folder: Path) -> list[Loaded]:
    """Write every file of the folder into the raw layer. Caller owns the transaction."""
    loaded = []
    for i, path in enumerate(list_files(folder), start=1):
        raw = path.read_bytes()
        file_id = f"F-{i:03d}"
        name = path.relative_to(folder).as_posix()
        text = decode(raw, path.suffix)
        # a Word or PDF document is always a document: its text is never read as a table
        table = parse_table(text) if text is not None and path.suffix.lower() not in (".docx", ".pdf") else None

        if table is not None:
            kind = "table"
            names = column_names(table[0])
            rows = [
                (row_no, row_data(names, cells))
                for row_no, cells in enumerate(table[1], start=1)
                if any(c.strip() for c in cells)  # blank lines are not rows
            ]
            preamble = "\n".join(text.splitlines()[:table[2]]) if table[2] else None
        elif text is not None:
            kind, rows, preamble = "doc", [], text
        else:
            kind, rows, preamble = "unknown", [], None

        con.execute(
            "INSERT INTO raw_files (run_id, file_id, name, sha256, row_count, kind) VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, file_id, name, hashlib.sha256(raw).hexdigest(), len(rows), kind),
        )
        con.executemany(
            "INSERT INTO raw_rows (run_id, file_id, row_no, data) VALUES (?, ?, ?, ?)",
            [(run_id, file_id, n, json.dumps(d, ensure_ascii=False)) for n, d in rows],
        )
        if preamble is not None:  # a document's text, or a table's title lines: kept as they came
            con.execute(
                "INSERT INTO raw_docs (run_id, file_id, text) VALUES (?, ?, ?)", (run_id, file_id, preamble)
            )
        loaded.append(Loaded(file_id, name, kind, len(rows)))
    return loaded
