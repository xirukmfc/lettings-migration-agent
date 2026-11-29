"""SQLite storage. SPEC §4.

All SPEC §4 layers: run, raw, mapping, normalised, facts, cases, journal, staging. Later layers are added with the
steps that write them.
"""

import sqlite3
import threading
from pathlib import Path

from .schema import norm_table_sql, stg_table_sql

SCHEMA = """
-- SPEC §4 Run
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    source_folder TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('running', 'stopped', 'done', 'reverted')),
    stop_reason   TEXT,
    phase         TEXT,         -- added 2026-11-28: the phase now running, for the run screen (SPEC §8)
    langfuse_url  TEXT          -- added 2026-11-28: the run's LangFuse trace, when LangFuse is on (SPEC §13)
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
    detail       TEXT,  -- JSON: columns joined, value map, sign column (SPEC §6, added 2026-11-29)
    FOREIGN KEY (run_id, file_id) REFERENCES raw_files(run_id, file_id)
);

-- SPEC §4 Facts, written in phase 2 by code from Reader output. quote: added 2026-11-28,
-- the word-for-word text the fact rests on (SPEC §6 Reader code check).
CREATE TABLE IF NOT EXISTS facts (
    run_id         TEXT NOT NULL,
    fact_id        TEXT NOT NULL,
    subject_table  TEXT,
    subject_id     TEXT,
    claim_type     TEXT NOT NULL,
    claim_text     TEXT NOT NULL,
    quote          TEXT NOT NULL,
    source_file    TEXT NOT NULL,
    fact_date      TEXT,
    status         TEXT NOT NULL CHECK (status IN ('current', 'superseded', 'disputed', 'unlinked')),
    is_instruction INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, fact_id)
);

-- SPEC §4 Cases, written in phases 3 and 4 by the orchestrator.
CREATE TABLE IF NOT EXISTS cases (
    run_id    TEXT NOT NULL,
    case_id   TEXT NOT NULL,
    case_type TEXT NOT NULL,
    status    TEXT NOT NULL CHECK (status IN ('open', 'investigating', 'proposed', 'applied',
                                              'flagged', 'no_action', 'reverted')),
    opened_by TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id)
);

CREATE TABLE IF NOT EXISTS case_records (
    run_id     TEXT NOT NULL,
    case_id    TEXT NOT NULL,
    table_name TEXT NOT NULL,
    record_id  TEXT NOT NULL,
    PRIMARY KEY (run_id, case_id, table_name, record_id)
);

CREATE TABLE IF NOT EXISTS evidence (
    run_id      TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    case_id     TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('row', 'payment', 'fact', 'registry')),
    ref         TEXT NOT NULL,
    summary     TEXT,
    PRIMARY KEY (run_id, evidence_id)
);

CREATE TABLE IF NOT EXISTS proposals (
    run_id       TEXT NOT NULL,
    proposal_id  TEXT NOT NULL,
    case_id      TEXT NOT NULL,
    agent        TEXT NOT NULL,
    model        TEXT,
    action       TEXT NOT NULL CHECK (action IN ('merge', 'keep_separate', 'set_field', 'split', 'flag', 'link')),
    payload      TEXT,
    rationale    TEXT,
    rule_applied TEXT,
    outcome      TEXT,
    PRIMARY KEY (run_id, proposal_id)
);

-- Phase 2 problems: unreadable cells, bad rows, rejected mappings. Added 2026-11-28 so
-- staging can flag the records they belong to. row_no NULL = about the whole file.
-- SPEC §6 Columns not carried over (added 2026-11-29): per table file, each column no accepted
-- mapping reads, with how many rows fill it. Phase 2 writes it; checks open columns_not_carried.
CREATE TABLE IF NOT EXISTS columns_not_carried (
    run_id       TEXT NOT NULL,
    file_id      TEXT NOT NULL,
    source_field TEXT NOT NULL,
    filled       INTEGER NOT NULL,
    total        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS parse_problems (
    run_id       TEXT NOT NULL,
    file_id      TEXT NOT NULL,
    row_no       INTEGER,
    source_field TEXT,
    value        TEXT,
    error        TEXT NOT NULL
);

-- SPEC §6 assembly (added 2026-11-29): a source row whose fields went into a record made from a
-- row of another file (one landlord over two files). Phase 2 writes it; the conservation check
-- counts the row with that record.
-- SPEC §6 (added 2026-11-29): another identifier of a record in the export (a system number
-- beside the agency's reference). A reference by it is re-pointed to the record's id.
CREATE TABLE IF NOT EXISTS id_aliases (
    run_id       TEXT NOT NULL,
    table_name   TEXT NOT NULL,
    alias        TEXT NOT NULL,
    record_id    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assembled (
    run_id       TEXT NOT NULL,
    file_id      TEXT NOT NULL,
    row_no       INTEGER NOT NULL,
    table_name   TEXT NOT NULL,
    record_id    TEXT NOT NULL
);

-- SPEC §4 Journal and result. Written only by the orchestrator (CLAUDE.md rule 6).
CREATE TABLE IF NOT EXISTS journal (
    run_id       TEXT NOT NULL,
    change_id    TEXT NOT NULL,
    case_id      TEXT,
    op           TEXT NOT NULL,
    target_table TEXT NOT NULL,
    target_id    TEXT NOT NULL,
    field        TEXT,
    old_value    TEXT,
    new_value    TEXT,
    decided_by   TEXT NOT NULL,
    rule         TEXT NOT NULL,
    at           TEXT NOT NULL,
    PRIMARY KEY (run_id, change_id)
);

CREATE TABLE IF NOT EXISTS id_map (
    run_id       TEXT NOT NULL,
    source_table TEXT NOT NULL,
    source_id    TEXT NOT NULL,
    target_id    TEXT NOT NULL,
    PRIMARY KEY (run_id, source_table, source_id)
);

-- SPEC §9 Our existing data. The snapshot of our data the checks compared against: read once
-- in phase 3, read-only after load, like the raw layer.
CREATE TABLE IF NOT EXISTS our_snapshot (
    run_id     TEXT NOT NULL REFERENCES runs(run_id),
    table_name TEXT NOT NULL,
    our_id     TEXT NOT NULL,
    data       TEXT NOT NULL,
    version    INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, table_name, our_id)
);

-- SPEC §13 To review: what a person decided about an item (a case id, or record:<table>:<id>).
CREATE TABLE IF NOT EXISTS review_decisions (
    run_id TEXT NOT NULL,
    item   TEXT NOT NULL,
    choice TEXT NOT NULL,
    label  TEXT NOT NULL,
    person TEXT NOT NULL,
    at     TEXT NOT NULL,
    imported_at TEXT,
    PRIMARY KEY (run_id, item)
);

-- SPEC §9 import: the ID our data gave each record a run created there (for later imports' references).
CREATE TABLE IF NOT EXISTS import_ids (
    run_id       TEXT NOT NULL,
    source_table TEXT NOT NULL,
    source_id    TEXT NOT NULL,
    our_id       TEXT NOT NULL,
    PRIMARY KEY (run_id, source_table, source_id)
);

-- Which staged record is which of ours, built with staging from the journal's 'link' changes.
CREATE TABLE IF NOT EXISTS our_links (
    run_id       TEXT NOT NULL,
    source_table TEXT NOT NULL,
    source_id    TEXT NOT NULL,
    our_id       TEXT NOT NULL,
    version      INTEGER NOT NULL,
    matched_by   TEXT NOT NULL,
    PRIMARY KEY (run_id, source_table, source_id)
);

-- LLM usage, one row per task given to a role (SPEC §8 live monitoring: tokens and cost).
-- Written by the orchestrator from the client's records. Cost in integer nano-dollars.
CREATE TABLE IF NOT EXISTS llm_calls (
    run_id            TEXT NOT NULL,
    call_id           TEXT NOT NULL,
    role              TEXT NOT NULL,
    provider          TEXT NOT NULL,
    model             TEXT NOT NULL,
    steps             INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost_nanos        INTEGER NOT NULL,
    ok                INTEGER NOT NULL,
    error             TEXT,
    trace             TEXT,
    tool_calls        TEXT NOT NULL,
    PRIMARY KEY (run_id, call_id)
);

-- Phase 6 handover, one row per run that reached it. SPEC §8: the irreversible action.
CREATE TABLE IF NOT EXISTS handovers (
    run_id       TEXT PRIMARY KEY REFERENCES runs(run_id),
    target       TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('sent', 'blocked', 'failed')),
    records_sent INTEGER NOT NULL,
    tasks_sent   INTEGER NOT NULL,
    detail       TEXT NOT NULL
);

-- SPEC §5 Verifier result, one row per run it checked. verdict: ok, revert, error (no usable answer).
CREATE TABLE IF NOT EXISTS verifications (
    run_id   TEXT PRIMARY KEY REFERENCES runs(run_id),
    verdict  TEXT NOT NULL CHECK (verdict IN ('ok', 'revert', 'error')),
    checked  TEXT NOT NULL,
    issues   TEXT NOT NULL,
    reverted TEXT NOT NULL,
    error    TEXT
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
RAW_TABLES = ("raw_files", "raw_rows", "raw_docs", "our_snapshot")


def _read_only_triggers() -> str:
    out = []
    for t in RAW_TABLES:
        for op in ("UPDATE", "DELETE"):
            out.append(
                f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t} "
                f"BEGIN SELECT RAISE(ABORT, '{t} is read-only after load'); END;"
            )
    return "\n".join(out)


LOCK = threading.RLock()


class Rows:
    """Query results read in full while the lock is held, so no cursor crosses threads."""

    def __init__(self, rows: list):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class Locked:
    """A read view of a connection for tools that run in parallel threads."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con

    def execute(self, sql: str, args=()) -> Rows:
        with LOCK:
            return Rows(self.con.execute(sql, args).fetchall())

    @property
    def total_changes(self) -> int:
        return self.con.total_changes


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # Model calls of one phase may run in parallel threads; they share this connection through
    # LOCK (see Locked), never at the same time.
    con = sqlite3.connect(path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA + norm_table_sql() + stg_table_sql() + _read_only_triggers())
    migrate(con)
    return con


# Columns added after a database may already exist: (table, column, SQL type).
ADDED_COLUMNS = [
    ("runs", "phase", "TEXT"),
    ("runs", "langfuse_url", "TEXT"),
    ("norm_balances", "statement_date", "TEXT"),
    ("stg_balances", "statement_date", "TEXT"),
    ("norm_tenancies", "deposit_amount", "INTEGER"),
    ("stg_tenancies", "deposit_amount", "INTEGER"),
    ("handovers", "ours_created", "INTEGER"),   # SPEC §9 import into our data
    ("handovers", "ours_linked", "INTEGER"),
    ("handovers", "ours_filled", "INTEGER"),
    ("review_decisions", "imported_at", "TEXT"),   # SPEC §13 To review: sent by an import
    ("field_map", "detail", "TEXT"),   # SPEC §6 joined columns, value map, sign column
]


def migrate(con: sqlite3.Connection) -> None:
    """An older run database gets the columns added since; nothing is dropped or changed."""
    for table, col, sql_type in ADDED_COLUMNS:
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {sql_type}")
    # SPEC §9 Our existing data adds the 'link' action; SQLite cannot widen a CHECK in place,
    # so an older proposals table is copied into the new shape, rows unchanged.
    (sql,) = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'proposals'").fetchone()
    if "'link'" not in sql:
        con.execute("ALTER TABLE proposals RENAME TO proposals_old")
        con.executescript(SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS proposals"):
                                 SCHEMA.index(");", SCHEMA.index("CREATE TABLE IF NOT EXISTS proposals")) + 2])
        con.execute("INSERT INTO proposals SELECT * FROM proposals_old")
        con.execute("DROP TABLE proposals_old")
    con.commit()
