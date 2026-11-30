"""Write a dataset as a handover folder, driven by a format description (TOML).

The writer knows column kinds (text, date, money, rent, rent_period, const) and a
few layout options. Headers, order, value labels and formats all come from
the description file. Derived fields (`View`) let a description lay the same records
out the way other systems do: names in parts, address lines, a deposit inside its
tenancy, a signed amount as a direction and a size.
"""

import csv
import hashlib
import re
import tomllib
from pathlib import Path

from . import reshape, writers
from .model import Dataset
from .reshape import Table

FORMATS_DIR = Path(__file__).parent / "formats"
TABLE_TYPES = {"csv", "tsv", "xlsx", "json"}


def load_format(name_or_path: str) -> dict:
    """A format description. `extends = "<base>"` takes the base's files and options; the
    format's own options override them and its `[[reshape]]` operations re-cut the base's
    files (generator/reshape.py)."""
    path = Path(name_or_path)
    if not path.suffix:
        path = FORMATS_DIR / f"{name_or_path}.toml"
    with open(path, "rb") as f:
        fmt = tomllib.load(f)
    if "extends" in fmt:
        base = load_format(fmt["extends"])
        fmt = {**base, **{k: v for k, v in fmt.items() if k not in ("options", "files")},
               "options": {**base["options"], **fmt.get("options", {})},
               # a file of the same name replaces the base's; a new name is added
               "files": [next((f for f in fmt.get("files", []) if f["name"] == b["name"]), b) for b in base["files"]]
                        + [f for f in fmt.get("files", []) if f["name"] not in {b["name"] for b in base["files"]}],
               "reshape": base.get("reshape", []) + fmt.get("reshape", []),
               "not_representable": {**base.get("not_representable", {}), **fmt.get("not_representable", {})}}
    opts = fmt["options"]
    opts.setdefault("file_type", "csv")
    for key, allowed in {"money": {"pounds_2dp", "pounds_number"}, "rent_period": {"monthly", "weekly"},
                         "people": {"separate", "contacts"}, "joint_tenants": {"cell", "rows"},
                         "file_type": TABLE_TYPES}.items():
        if opts[key] not in allowed:
            raise NotImplementedError(f"{fmt['name']}: {key} = {opts[key]!r} is not supported yet")
    # format1_mixed: a file type per table file, and per note (SPEC §10)
    for key, allowed in (("file_types", TABLE_TYPES), ("note_types", set(writers.NOTE_WRITERS))):
        for name, kind in opts.get(key, {}).items():
            if kind not in allowed:
                raise NotImplementedError(f"{fmt['name']}: {key} {name} = {kind!r} is not supported yet")
    return fmt


def file_type(fmt: dict, name: str) -> str:
    """The type a table file is written as: its own in `file_types`, else the format's `file_type`."""
    return fmt["options"].get("file_types", {}).get(name, fmt["options"].get("file_type", "csv"))


def note_name(fmt: dict, name: str) -> str:
    """The name a note is written under: `note_types` may give it another type (and extension)."""
    kind = fmt["options"].get("note_types", {}).get(name)
    return str(Path(name).with_suffix("." + kind)) if kind else name


def pounds(pence: int, style: str = "pounds_2dp") -> str:
    sign = "-" if pence < 0 else ""
    out = f"{sign}{abs(pence) // 100}.{abs(pence) % 100:02d}"
    if style == "pounds_number":  # a JSON number written out: 650, 550.5
        out = out.rstrip("0").rstrip(".")
    return out


def traits(fmt: dict) -> dict:
    """What a format does to the data, for deciding which planted errors it can show."""
    opts = fmt["options"]
    ledger = [f for f in fmt["files"] if f["source"] == "ledger"]
    return {"joint_tenants": opts["joint_tenants"], "rent_period": opts["rent_period"],
            "ledger_total_row": any(f.get("total_row") for f in ledger),
            "ledger_two_columns": any(c.get("kind") in ("money_in", "money_out")
                                      for f in ledger for c in f["columns"]),
            # many CRM exports give no landlord bank details: a bank that differs from ours cannot show
            "landlord_bank": any(c.get("field") in ("bank", "sort_code", "account_number")
                                 for f in fmt["files"] if f["source"] in ("landlords", "contacts") for c in f["columns"])}


def _opaque(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:6].upper()


def system_id(ref: str) -> str:
    """The id a system gives a record by itself: a number that says nothing (a database key).
    Fixed for a ref, so every file of an export names the record the same way, and the evaluation
    can tell which record of the portfolio it is."""
    if not ref:
        return ""
    return str(1_000_000 + int(hashlib.sha256(f"sys|{ref}".encode()).hexdigest()[:12], 16) % 8_999_999)


class _Sys:
    """`sys.<field>` in a description: the system id of the record that field names."""

    def __init__(self, view):
        self.view = view

    def __getattr__(self, name):
        return system_id(getattr(self.view, name) or "")


_MOBILE = re.compile(r"^(\+44|0044|0)\s*7")


class View:
    """A record with derived fields. Unknown names fall through to the record itself."""

    def __init__(self, rec, ds: Dataset | None = None):
        self.rec, self.ds = rec, ds

    def __getattr__(self, name):
        if name in ("rec", "ds"):
            raise AttributeError(name)
        if name == "sys":
            return _Sys(self)
        derived = getattr(type(self), "d_" + name, None)
        if derived is not None:
            return derived(self)
        return getattr(self.rec, name)  # a typo in a description fails loudly

    # people
    def _is_company(self) -> bool:
        return getattr(self.rec, "kind", "person") == "company"

    def _parts(self) -> list[str]:
        """Name words in reading order. "SMITH, Karen" is surname first: a system with a forename
        and a surname field holds it as Karen / SMITH."""
        if self._is_company():
            return []
        name = self.rec.name
        if "," in name:
            last, _, first = name.partition(",")
            name = f"{first} {last}"
        return name.split()

    def d_forename(self):
        return " ".join(self._parts()[:-1])

    def d_surname(self):
        parts = self._parts()
        return parts[-1] if parts else ""

    def d_company_name(self):
        return self.rec.name if self._is_company() else ""

    def d_surname_or_company(self):  # systems with no company field keep it in the surname
        return self.rec.name if self._is_company() else self.d_surname()

    def d_mobile(self):
        return self.rec.phone if _MOBILE.match(self.rec.phone or "") else ""

    def d_landline(self):
        return "" if _MOBILE.match(self.rec.phone or "") else self.rec.phone

    def _lines(self) -> list[str]:
        return [x.strip() for x in (getattr(self.rec, "address", "") or "").split(",") if x.strip()]

    def _line(self, i: int) -> str:
        lines = self._lines()
        if len(lines) > 4:  # keep four lines: the extra ones join the first
            lines = [", ".join(lines[:len(lines) - 3])] + lines[-3:]
        return lines[i] if i < len(lines) else ""

    def d_addr_line1(self): return self._line(0)
    def d_addr_line2(self): return self._line(1)
    def d_addr_line3(self): return self._line(2)
    def d_addr_line4(self): return self._line(3)

    # property address: the building cell holds a name, a number or "Name, 23A"
    def _building(self) -> tuple[str, str]:
        b = (getattr(self.rec, "building", "") or "").strip()
        parts = [x.strip() for x in b.split(",")]
        number = parts[-1] if parts and parts[-1][:1].isdigit() else ""
        name = ", ".join(parts[:-1] if number else parts)
        return name, number

    def d_building_name(self): return self._building()[0]
    def d_building_number(self): return self._building()[1]

    def d_unit_and_building_name(self):
        return ", ".join(x for x in (self.rec.unit, self._building()[0]) if x)

    def d_building_ref(self):  # a block of flats as its own record, as unit-based systems keep it
        name, number = self._building()
        return "B-" + _opaque(name or number, self.rec.street.upper(), self.rec.postcode.replace(" ", "").upper())

    def d_epc_created(self):  # an EPC is valid for ten years from the day it was made
        d = self.rec.epc_valid_until
        return d.replace(year=d.year - 10) if d else None

    # tenancy and deposit
    def d_deposit(self):
        return next((View(d, self.ds) for d in self.ds.deposits if d.tenancy_ref == self.rec.ref), None)

    def _tenancy_ref(self) -> str:
        return getattr(self.rec, "tenancy_ref", "") or (self.rec.ref if hasattr(self.rec, "property_ref") else "")

    def d_tenancy(self):
        ref = self._tenancy_ref()
        return next((View(t, self.ds) for t in self.ds.tenancies if t.ref == ref), None)

    def d_property(self):  # of a tenancy, or of a ledger entry through its tenancy
        ref = getattr(self.rec, "property_ref", "") or (self.d_tenancy().property_ref if self._tenancy_ref() else "")
        return next((View(p, self.ds) for p in self.ds.properties if p.ref == ref), None)

    def d_landlord(self):
        ref = getattr(self.rec, "landlord_ref", "")
        return next((View(x, self.ds) for x in self.ds.landlords if x.ref == ref), None)

    def d_address_line(self):  # a property as one line of text
        parts = [self.rec.unit, self.rec.building, self.rec.street, self.rec.town, self.rec.postcode]
        return ", ".join(x.strip() for x in parts if x and x.strip())

    def _tenants(self) -> list:
        ref = self._tenancy_ref()
        return sorted((t for t in self.ds.tenants if t.tenancy_ref == ref), key=lambda t: (not t.is_lead, t.ref))

    def d_tenant_names(self):
        return ", ".join(t.name.strip() for t in self._tenants())

    def d_lead_tenant_name(self):
        lead = [t for t in self._tenants() if t.is_lead]
        return lead[0].name.strip() if lead else ""

    def d_protected(self):
        return bool(self.rec.registration_no)

    def d_registered_on(self):
        t = self.d_tenancy()
        return t.start if t and self.rec.registration_no else None

    def d_scheme_held(self):  # scheme and who holds the money, or no protection at all
        return f"{self.rec.scheme}|{self.rec.held_by}" if self.rec.registration_no else "unprotected"

    def _bank_digits(self) -> str:
        return "".join(c for c in (self.rec.bank or "") if c.isdigit())

    def d_sort_code(self):  # however the export wrote it (20-45-77, 20 45 77): six digits, then eight
        return self._bank_digits()[:6]

    def d_account_number(self):
        return self._bank_digits()[6:]

    def d_link_ref(self):
        return f"R-{self.rec.tenancy_ref}-{self.rec.ref}"

    # ledger
    def d_amount_abs(self):
        return abs(self.rec.amount)

    def d_direction(self):
        return "in" if self.rec.amount >= 0 else "out"

    def d_posted_to(self):
        return self.rec.tenancy_ref or self.rec.landlord_ref

    def d_ledger_kind(self):
        return "tenant" if self.rec.tenancy_ref else "landlord"


class Contact:
    """A landlord or a tenant as one row of a shared contacts file. Fields the other kind of
    person has are blank."""

    def __init__(self, role: str, person):
        self.role, self.person = role, person

    def __getattr__(self, name):
        return getattr(self.person, name, "")


def _get(obj, field: str):
    for part in field.split("."):
        if obj is None or obj == "":
            return None
        obj = getattr(obj, part)
    return obj


def _cell(obj, col: dict, opts: dict) -> str:
    kind = col.get("kind", "text")
    if kind == "rent_period":
        value = opts["rent_period"]
    elif kind == "const":
        value = col["value"]
    else:
        value = _get(obj, col["field"])
    if value is None or value == "":
        out = ""
    elif kind == "date":
        out = value.strftime(col.get("date_format", opts["date_format"]))
    elif kind == "money":
        out = pounds(value, opts["money"])
    elif kind == "money_in":      # debit/credit layouts: money in, blank (or `empty`) otherwise
        out = pounds(value, opts["money"]) if value > 0 else col.get("empty", "")
    elif kind == "money_out":     # money out as a positive figure, blank (or `empty`) otherwise
        out = pounds(-value, opts["money"]) if value < 0 else col.get("empty", "")
    elif kind == "rent":
        if opts["rent_period"] == "weekly":
            assert value * 12 % 52 == 0, "weekly rent must be exact in pence"
            value = value * 12 // 52
        out = pounds(value, opts["money"])
    else:
        out = value
    if "map" in col:
        key = str(out).lower() if isinstance(out, bool) else str(out)
        out = col["map"].get(key, "") if key == "" else col["map"][key]
    return str(out)


def _rows(ds: Dataset, source: str, package: str, opts: dict) -> list:
    return [View(r, ds) for r in _records(ds, source, package, opts)]


def _records(ds: Dataset, source: str, package: str, opts: dict) -> list:
    if source == "contacts":  # people = contacts: landlords and tenants in one file, with a role
        landlords = [Contact("landlord", r) for r in sorted(ds.landlords, key=lambda r: r.ref)]
        tenants = [Contact("tenant", r) for r in _records(ds, "tenants", package, opts)]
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
            out.append(pounds(-total if kind == "money_out" else total, opts["money"]))
        else:
            out.append("TOTAL" if i == 0 else "")
    return out


def tables(ds: Dataset, fmt: dict, package: str) -> list[Table]:
    """The files of one package as tables, re-cut by the format's reshape operations."""
    opts = fmt["options"]
    out = []
    for spec in fmt["files"]:
        rows = _rows(ds, spec["source"], package, opts)
        body = [[_cell(row, c, opts) for c in spec["columns"]] for row in rows]
        if spec.get("total_row"):  # error 16: a TOTAL line under the data, as exports often have
            body.append(_total_row(rows, spec["columns"], opts))
        out.append(Table(spec["name"], [c["header"] for c in spec["columns"]], body, bool(spec.get("total_row"))))
    return reshape.apply(out, fmt.get("reshape", []), fmt["name"])


def file_names(fmt: dict) -> dict[str, str]:
    """File name before naming -> name written. With `neutral_names` the table files are written
    as export_1.csv, export_2.csv, ... in a shuffled but fixed order and with no folders, so a
    file's name, place and position say nothing about what it holds. Documents keep their names."""
    empty = [Table(f["name"], [c["header"] for c in f["columns"]]) for f in fmt["files"]]
    names = [t.name for t in reshape.apply(empty, fmt.get("reshape", []), fmt["name"])]
    if not fmt["options"].get("neutral_names"):
        return {n: str(Path(n).with_suffix("." + file_type(fmt, n))) for n in names}
    order = sorted(names, key=lambda n: hashlib.sha256(f"{fmt['name']}|{n}".encode()).hexdigest())
    return {n: f"export_{i}.{file_type(fmt, n)}" for i, n in enumerate(order, start=1)}


def date_formats(fmt: dict) -> list[str]:
    """The date-only formats a format writes: its own and its columns' (for typed Excel cells)."""
    out = [fmt["options"]["date_format"]] + [c["date_format"] for f in fmt["files"] for c in f["columns"]
                                             if "date_format" in c]
    return [f for f in dict.fromkeys(out) if "%H" not in f and "T" not in f]


def export(ds: Dataset, fmt: dict, out_dir: Path) -> list[Path]:
    opts = fmt["options"]
    written = file_names(fmt)
    folders = []
    for package in sorted(ds.ledger):
        folder = Path(out_dir) / fmt["name"] / f"handover_{package}"
        folder.mkdir(parents=True, exist_ok=True)
        made = tables(ds, fmt, package)
        if opts["file_type"] == "xlsx" and opts.get("one_workbook"):
            # every table a sheet of one workbook; a sheet is named after the file it would have been
            sheets = [(Path(written[t.name]).stem, t) for t in made]
            (folder / "export.xlsx").write_bytes(writers.xlsx_bytes(sheets, date_formats(fmt)))
            made = []
        for t in made:
            path = folder / written[t.name]
            path.parent.mkdir(parents=True, exist_ok=True)  # exports of two systems
            kind = file_type(fmt, t.name)
            if kind == "xlsx":
                path.write_bytes(writers.xlsx_bytes([("Sheet1", t)], date_formats(fmt)))
            elif kind == "json":
                path.write_text(writers.json_text(t, opts.get("json_nest", "_"), opts.get("json_envelope", "_embedded")),
                                encoding="utf-8")
            else:
                with open(path, "w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f, delimiter="\t" if kind == "tsv" else ",")
                    w.writerow(t.headers)
                    w.writerows(t.rows)
        notes = folder / opts["notes_dir"]
        notes.mkdir(exist_ok=True)
        for name, text in ds.notes.items():
            kind = opts.get("note_types", {}).get(name, "txt")
            (notes / note_name(fmt, name)).write_bytes(writers.NOTE_WRITERS[kind](text))
        folders.append(folder)
    return folders
