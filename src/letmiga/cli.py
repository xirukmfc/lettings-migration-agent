"""letmiga run <folder>  — process one handover folder."""

import argparse
from datetime import datetime, timezone
from pathlib import Path

from . import db, orchestrator

DEFAULT_DB = Path("state/letmiga.db")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="letmiga", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="process one handover folder")
    run.add_argument("folder", type=Path)
    run.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = ap.parse_args(argv)

    con = db.connect(args.db)
    # Wall-clock time is read here, at the edge, and passed in (CLAUDE.md rule 17).
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    res = orchestrator.run_folder(con, args.folder, now)

    print(f"{res.run_id}: {res.status}, {len(res.files)} files, db {args.db}")
    for f in res.files:
        rows = f"{f.row_count} rows" if f.kind == "table" else f.kind
        print(f"  {f.file_id}  {f.name:<32} {rows}")
    return 0
