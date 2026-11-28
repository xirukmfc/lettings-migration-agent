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


def decode(raw: bytes) -> str | None:
    """Text of the file, or None when it is binary."""
    if b"\x00" in raw:
        return None
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def parse_table(text: str) -> tuple[list[str], list[list[str]]] | None:
    """Header and rows if the text is a delimited table, else None."""
    best = None
    for d in DELIMITERS:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=d))
        if not rows or len(rows[0]) < 2:
            continue
        header, body = rows[0], rows[1:]
        filled = [r for r in body if any(c.strip() for c in r)]
        if not filled:
            continue
        share = sum(len(r) == len(header) for r in filled) / len(filled)
        if share >= TABLE_MIN_SHARE and (best is None or len(header) > len(best[0])):
            best = (header, body)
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
        text = decode(raw)
        table = parse_table(text) if text is not None else None

        if table is not None:
            kind = "table"
            names = column_names(table[0])
            rows = [
                (row_no, row_data(names, cells))
                for row_no, cells in enumerate(table[1], start=1)
                if any(c.strip() for c in cells)  # blank lines are not rows
            ]
        elif text is not None:
            kind, rows = "doc", []
        else:
            kind, rows = "unknown", []

        con.execute(
            "INSERT INTO raw_files (run_id, file_id, name, sha256, row_count, kind) VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, file_id, name, hashlib.sha256(raw).hexdigest(), len(rows), kind),
        )
        con.executemany(
            "INSERT INTO raw_rows (run_id, file_id, row_no, data) VALUES (?, ?, ?, ?)",
            [(run_id, file_id, n, json.dumps(d, ensure_ascii=False)) for n, d in rows],
        )
        if kind == "doc":
            con.execute(
                "INSERT INTO raw_docs (run_id, file_id, text) VALUES (?, ?, ?)", (run_id, file_id, text)
            )
        loaded.append(Loaded(file_id, name, kind, len(rows)))
    return loaded
