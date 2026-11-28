"""Address rows from data/addresses_sample.csv (HM Land Registry Price Paid Data)."""

import csv
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parents[3] / "data" / "addresses_sample.csv"

STREET_ABBREVIATIONS = {
    "ROAD": "RD", "STREET": "ST", "AVENUE": "AVE", "CRESCENT": "CRES",
    "CLOSE": "CL", "DRIVE": "DR", "LANE": "LN", "GROVE": "GR",
    "PLACE": "PL", "PARADE": "PDE", "SQUARE": "SQ", "WALK": "WLK",
}


@dataclass(frozen=True)
class Address:
    postcode: str
    property_type: str   # D, S, T, F (Land Registry codes)
    saon: str            # unit, e.g. "FLAT 2"
    paon: str            # building name and/or number
    street: str
    locality: str
    town: str

    def with_unit(self, saon: str) -> "Address":
        return Address(self.postcode, self.property_type, saon, self.paon,
                       self.street, self.locality, self.town)


def load(path: Path = DEFAULT_PATH) -> list[Address]:
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return [Address(r["postcode"], r["property_type"], r["saon"], r["paon"],
                    r["street"], r["locality"], r["town"]) for r in rows]


def title(text: str) -> str:
    """Title case that keeps tokens like 23A and leaves blanks blank."""
    return " ".join(w.capitalize() if not w[:1].isdigit() else w.upper()
                    for w in text.split()) if text else ""


def short_line(a: Address) -> str:
    """'Flat 2A, 19 Brigstocke Road' or 'Apartment 129, The Crescent, Hannover Quay'."""
    paon = title(a.paon)
    numbered = paon[-1:].isdigit() or paon[-1:].isalpha() and paon[-2:-1].isdigit()
    building = f"{paon} {title(a.street)}" if numbered else f"{paon}, {title(a.street)}"
    return ", ".join(([title(a.saon)] if a.saon else []) + [building])


def one_line(a: Address) -> str:
    """'Flat 2, The Cloisters, 22 College Road, Bristol'."""
    return f"{short_line(a)}, {title(a.town)}"
