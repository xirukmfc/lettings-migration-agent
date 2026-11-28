"""Write a dataset as a handover folder, driven by a format description (TOML).

The writer knows column kinds (text, date, money, rent, rent_period) and a
few layout options. Headers, order, value labels and formats all come from
the description file.
"""

import csv
import tomllib
from pathlib import Path

from .model import Dataset

FORMATS_DIR = Path(__file__).parent / "formats"


def load_format(name_or_path: str) -> dict:
    path = Path(name_or_path)
    if not path.suffix:
        path = FORMATS_DIR / f"{name_or_path}.toml"
    with open(path, "rb") as f:
        fmt = tomllib.load(f)
    opts = fmt["options"]
    for key, allowed in {"money": {"pounds_2dp"}, "rent_period": {"monthly", "weekly"},
                         "people": {"separate", "contacts"}, "joint_tenants": {"cell", "rows"}}.items():
        if opts[key] not in allowed:
            raise NotImplementedError(f"{fmt['name']}: {key} = {opts[key]!r} is not supported yet")
    return fmt


def pounds(pence: int) -> str:
    sign = "-" if pence < 0 else ""
    return f"{sign}{abs(pence) // 100}.{abs(pence) % 100:02d}"


class Contact:
    """A landlord or a tenant as one row of a shared contacts file. Fields the other kind of
    person has are blank."""

    def __init__(self, role: str, person):
        self.role, self.person = role, person

    def __getattr__(self, name):
        return getattr(self.person, name, "")


def _get(obj, field: str):
    for part in field.split("."):
        obj = getattr(obj, part)
    return obj


def _cell(obj, col: dict, opts: dict) -> str:
    kind = col.get("kind", "text")
    if kind == "rent_period":
        value = opts["rent_period"]
    else:
        value = _get(obj, col["field"])
    if value is None or value == "":
        out = ""
    elif kind == "date":
        out = value.strftime(opts["date_format"])
    elif kind == "money":
        out = pounds(value)
    elif kind == "money_in":      # debit/credit layouts: money in, blank otherwise
        out = pounds(value) if value > 0 else ""
    elif kind == "money_out":     # money out as a positive figure, blank otherwise
        out = pounds(-value) if value < 0 else ""
    elif kind == "rent":
        if opts["rent_period"] == "weekly":
            assert value * 12 % 52 == 0, "weekly rent must be exact in pence"
            value = value * 12 // 52
        out = pounds(value)
    else:
        out = value
    if "map" in col:
        key = str(out).lower() if isinstance(out, bool) else str(out)
        out = col["map"].get(key, "") if key == "" else col["map"][key]
    return str(out)


def _rows(ds: Dataset, source: str, package: str, opts: dict) -> list:
    if source == "contacts":  # people = contacts: landlords and tenants in one file, with a role
        landlords = [Contact("landlord", r) for r in sorted(ds.landlords, key=lambda r: r.ref)]
        tenants = [Contact("tenant", r) for r in _rows(ds, "tenants", package, opts)]
        return landlords + tenants
    if source == "tenants":
        if opts["joint_tenants"] == "rows":
            return sorted(ds.tenants, key=lambda t: t.ref)
        by_ref = {t.ref: t for t in ds.tenants}
        partners = {t.cell_partner for t in ds.tenants if t.cell_partner}
        rows = []
        for t in ds.tenants:
            if t.ref in partners:
                continue
            if t.cell_partner:
                name = f"{t.name.strip()}{opts['joint_separator']}{by_ref[t.cell_partner].name.strip()}"
                t = type(t)(**{**t.__dict__, "name": name})
            rows.append(t)
        return sorted(rows, key=lambda t: t.ref)
    if source == "ledger":
        return ds.ledger[package]
    if source == "client_balances":
        return ds.client_balances[package]
    if source == "balances":
        return ds.balances[package]
    return sorted(getattr(ds, source), key=lambda r: r.ref)


def _total_row(rows: list, columns: list[dict], opts: dict) -> list[str]:
    out = []
    for i, c in enumerate(columns):
        kind = c.get("kind", "text")
        if kind in ("money", "money_in", "money_out"):
            vals = [_get(r, c["field"]) or 0 for r in rows]
            total = sum(v for v in vals if (kind != "money_in" or v > 0) and (kind != "money_out" or v < 0))
            out.append(pounds(-total if kind == "money_out" else total))
        else:
            out.append("TOTAL" if i == 0 else "")
    return out


def export(ds: Dataset, fmt: dict, out_dir: Path) -> list[Path]:
    opts = fmt["options"]
    folders = []
    for package in sorted(ds.ledger):
        folder = Path(out_dir) / fmt["name"] / f"handover_{package}"
        folder.mkdir(parents=True, exist_ok=True)
        for spec in fmt["files"]:
            with open(folder / spec["name"], "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([c["header"] for c in spec["columns"]])
                rows = _rows(ds, spec["source"], package, opts)
                for row in rows:
                    w.writerow([_cell(row, c, opts) for c in spec["columns"]])
                if spec.get("total_row"):  # error 16: a TOTAL line under the data, as exports often have
                    w.writerow(_total_row(rows, spec["columns"], opts))
        notes = folder / opts["notes_dir"]
        notes.mkdir(exist_ok=True)
        for name, text in ds.notes.items():
            (notes / name).write_text(text, encoding="utf-8")
        folders.append(folder)
    return folders
