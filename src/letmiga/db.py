"""SQLite storage. SPEC §4.

Run, raw, mapping and normalised layers so far. Later layers are added with the
steps that write them.
"""

import sqlite3
from pathlib import Path

from .schema import norm_table_sql

SCHEMA = """
-- SPEC §4 Run
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    source_folder TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('running', 'stopped', 'done', 'reverted')),
    stop_reason   TEXT
);

-- SPEC §4 Raw layer. kind: 'table' (rows), 'doc' (text) or 'unknown' (kept, not parsed)
CREATE TABLE IF NOT EXISTS raw_files (
    run_id    TEXT NOT NULL REFERENCES runs(run_id),
    file_id   TEXT NOT NULL,
    name      TEXT NOT NULL,
    sha256    TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    kind      TEXT NOT NULL CHECK (kind IN ('table', 'doc', 'unknown')),
    PRIMARY KEY (run_id, file_id)
);

-- SPEC §4: one generic row table, not one table per file. The format is unknown in advance.
CREATE TABLE IF NOT EXISTS raw_rows (
    run_id  TEXT NOT NULL,
    file_id TEXT NOT NULL,
    row_no  INTEGER NOT NULL,
    data    TEXT NOT NULL,
    PRIMARY KEY (run_id, file_id, row_no),
    FOREIGN KEY (run_id, file_id) REFERENCES raw_files(run_id, file_id)
);

CREATE TABLE IF NOT EXISTS raw_docs (
    run_id  TEXT NOT NULL,
    file_id TEXT NOT NULL,
    text    TEXT NOT NULL,
    PRIMARY KEY (run_id, file_id),
    FOREIGN KEY (run_id, file_id) REFERENCES raw_files(run_id, file_id)
);

-- SPEC §4 Mapping. status: 'accepted' or 'rejected' by the code checks of SPEC §6
CREATE TABLE IF NOT EXISTS field_map (
    run_id       TEXT NOT NULL,
    file_id      TEXT NOT NULL,
    source_field TEXT,
    target_table TEXT,
    target_field TEXT,
    transform    TEXT,
    confidence   REAL,
    status       TEXT NOT NULL CHECK (status IN ('accepted', 'rejected')),
    FOREIGN KEY (run_id, file_id) REFERENCES raw_files(run_id, file_id)
);

-- Money gate result, one row per run. SPEC §7 Reconciliation; added 2026-11-28 for the report.
-- as_of / ledger / bank / difference are for the first statement date that fails, else the last one.
CREATE TABLE IF NOT EXISTS money_gate (
    run_id            TEXT PRIMARY KEY REFERENCES runs(run_id),
    passed            INTEGER NOT NULL,
    verdict           TEXT NOT NULL CHECK (verdict IN ('match', 'partial_match', 'no_match', 'blocked')),
    coverage          TEXT CHECK (coverage IN ('full', 'partial', 'unknown')),
    as_of             TEXT,
    ledger_pence      INTEGER,
    bank_pence        INTEGER,
    difference_pence  INTEGER,
    unconfirmed_count INTEGER NOT NULL,
    unconfirmed_pence INTEGER NOT NULL,
    details           TEXT NOT NULL
);
"""

# CLAUDE.md rule 10: raw tables are read-only after load. Inserts stay allowed
# (that is the load); updates and deletes are refused by the database itself.
RAW_TABLES = ("raw_files", "raw_rows", "raw_docs")


def _read_only_triggers() -> str:
    out = []
    for t in RAW_TABLES:
        for op in ("UPDATE", "DELETE"):
            out.append(
                f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t} "
                f"BEGIN SELECT RAISE(ABORT, '{t} is read-only after load'); END;"
            )
    return "\n".join(out)


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA + norm_table_sql() + _read_only_triggers())
    return con
