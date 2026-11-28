"""python -m letmiga.generator --format format1 --out generated"""

import argparse
import json
from pathlib import Path

from . import config as C
from .export import export, load_format
from .ours import build_ours
from .portfolio import build


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="letmiga.generator", description=__doc__)
    ap.add_argument("--format", default="format1", help="format name or path to a .toml description")
    ap.add_argument("--out", default="generated", type=Path)
    ap.add_argument("--seed", default=C.SEED, type=int)
    args = ap.parse_args(argv)

    fmt = load_format(args.format)
    ds = build(args.seed)
    folders = export(ds, fmt, args.out)
    ours, ours_expected = build_ours(ds, args.seed)   # SPEC §9 Our existing data
    ds.answers["ours"] = ours_expected
    # shared by all formats; kept outside every handover folder
    (args.out / "answers.json").write_text(json.dumps(ds.answers, indent=2, ensure_ascii=False) + "\n")
    (args.out / "registry.json").write_text(json.dumps(ds.registry, indent=2) + "\n")
    (args.out / "ours.json").write_text(json.dumps(ours, indent=2, ensure_ascii=False) + "\n")

    a = ds.answers
    print(f"format {fmt['name']}, seed {args.seed}")
    for f in folders:
        print(f"  {f}")
    print(f"  export rows: {a['counts']['export_rows']}")
    print(f"  planted: {a['planted_count']}")
    print(f"  our data: {a['ours']['counts']}, {len(a['ours']['expected'])} overlaps with the export")
    for pkg, p in a["packages"].items():
        print(f"  package {pkg}: ledger {p['ledger_total_pence']}p, bank {p['bank_pence']}p, "
              f"difference {p['difference_pence']}p -> {p['expected']}")
    return 0
