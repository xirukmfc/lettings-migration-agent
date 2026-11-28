"""letmiga run <folder>  — process one handover folder. Exit code 1 when the run stopped."""

import argparse
from datetime import datetime, timezone
from pathlib import Path

from . import db, normalize, orchestrator

DEFAULT_DB = Path("state/letmiga.db")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="letmiga", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="process one handover folder")
    run.add_argument("folder", type=Path)
    run.add_argument("--db", type=Path, default=DEFAULT_DB)
    run.add_argument("--field-map", type=Path,
                     help="saved Mapper responses (JSON); stand-in until the Mapper exists")
    args = ap.parse_args(argv)

    con = db.connect(args.db)
    # Wall-clock time is read here, at the edge, and passed in (CLAUDE.md rule 17).
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    mapper = normalize.fixture_mapper(args.field_map) if args.field_map else None
    res = orchestrator.run_folder(con, args.folder, now, mapper)

    print(f"{res.run_id}, {len(res.files)} files, db {args.db}")
    for f in res.files:
        rows = f"{f.row_count} rows" if f.kind == "table" else f.kind
        print(f"  {f.file_id}  {f.name:<32} {rows}")
    if res.parse:
        print("normalised:")
        for table, n in res.parse.counts.items():
            print(f"  norm_{table:<16} {n}")
        print(f"problems: {len(res.parse.problems)}")
        for p in res.parse.problems[:20]:
            print(f"  {p.file_id} row {p.row_no} {p.source_field!r}: {p.error}")
    if res.gate:
        g = res.gate
        print(f"money gate: {g.verdict}, coverage {g.coverage}, ledger period {g.ledger_period}")
        for p in g.points:
            print(f"  as of {p.as_of}: ledger {p.ledger_pence}p, bank {p.bank_pence}p, "
                  f"difference {p.difference_pence}p")
        if g.unconfirmed:
            print(f"  {len(g.unconfirmed)} entries after the statement date, {g.unconfirmed_pence}p, "
                  f"not confirmed by the bank")
        for b in g.blocked_by:
            print(f"  blocked: {b}")
    if res.staged:
        print("staging (clean / flagged):")
        for t in res.staged.clean:
            print(f"  stg_{t:<16} {res.staged.clean[t]:>5} / {res.staged.flagged[t]}")
    if res.conservation:
        c = res.conservation
        print(f"conservation: {c.line()} -> {'ok' if c.ok else 'FAILED'}")
    # The result goes last, where it is seen. Exit code 1 when the run did not finish.
    print()
    if res.status in ("stopped", "reverted"):
        print(f"{res.status.upper()} {res.run_id}: {res.stop_reason}")
        return 1
    print(f"DONE {res.run_id}")
    return 0
