"""Strong keys and their canonical form. SPEC §7 Merge: bank key, email, phone,
company number. Two records share a key only when the canonical forms are equal.
A value too short to identify anyone is not a key (returns None).
"""

import re


def record_id(v: str | None) -> str | None:
    """One record's id written the way another system writes it (decided 2026-11-29): case,
    spaces and leading zeros aside, 'L-2', 'l-002', 'L002' and 'L-002 ' are one id. Letters and
    numbers are kept apart, so '1-23' and '12-3' stay two ids. Used only where an id was not found
    as written, and only when it names exactly one record."""
    if not v:
        return None
    parts = re.findall(r"[A-Za-z]+|\d+", v)
    return "|".join(p.upper() if p.isalpha() else str(int(p)) for p in parts) or None


def email(v: str | None) -> str | None:
    if not v:
        return None
    s = v.strip().lower()
    return s if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s) else None


def phone(v: str | None) -> str | None:
    """UK numbers: +44 / 0044 / 44 prefix becomes 0. At least 10 digits."""
    if not v:
        return None
    d = re.sub(r"\D", "", v)
    if d.startswith("0044"):
        d = "0" + d[4:]
    elif d.startswith("44") and len(d) >= 12:
        d = "0" + d[2:]
    return d if len(d) >= 10 else None


def bank_key(v: str | None) -> str | None:
    """Sort code and account number, digits only. At least 8 digits."""
    if not v:
        return None
    d = re.sub(r"\D", "", v)
    return d if len(d) >= 8 else None


def company_number(v: str | None) -> str | None:
    """Companies House numbers are 8 characters; digits-only numbers are zero padded."""
    if not v:
        return None
    s = re.sub(r"\s", "", v).upper()
    if s.isdigit():
        s = s.zfill(8)
    return s if re.fullmatch(r"[A-Z0-9]{8}", s) else None


LANDLORD_KEYS = {"bank_key": bank_key, "email": email, "phone": phone, "company_number": company_number}

# Keys that name one legal person or one account. If two records both have one of these
# and the values differ, they are not shown to be the same person (SPEC §7 Merge).
# Email and phone are left out: one person often has two.
IDENTITY_KEYS = ("bank_key", "company_number")


# --- property address -------------------------------------------------------------------
# SPEC §4: addresses are stored in parts and compared in parts. SPEC §11 #3: same
# postcode, building and unit is the same property, whatever the spelling.

ABBREVIATIONS = {
    "rd": "road", "st": "street", "pl": "place", "cl": "close", "ct": "court", "ave": "avenue",
    "av": "avenue", "ln": "lane", "dr": "drive", "sq": "square", "cres": "crescent", "ter": "terrace",
    "terr": "terrace", "gdns": "gardens", "hse": "house", "ho": "house", "bldg": "building",
}
UNIT_WORDS = {"flat", "apartment", "apt", "unit", "no", "number"}


def words(v: str | None) -> list[str]:
    """Lower case words, punctuation dropped, abbreviations spelt out."""
    if not v:
        return []
    return [ABBREVIATIONS.get(w, w) for w in re.findall(r"[a-z0-9]+", v.lower())]


def postcode(v: str | None) -> str | None:
    s = re.sub(r"\s", "", v).upper() if v else ""
    return s or None


def unit(v: str | None) -> str:
    """'FLAT 2A', 'Flat 2 A', 'Apartment 2a' -> '2a'. Floor words are kept: 'first floor 2'."""
    ws = [w for w in words(v) if w not in UNIT_WORDS]
    out: list[str] = []
    for w in ws:  # '2 a' -> '2a'
        if out and len(w) == 1 and w.isalpha() and out[-1].isdigit():
            out[-1] += w
        else:
            out.append(w)
    return " ".join(out)


def building(v: str | None) -> str:
    return " ".join(words(v))


def street(v: str | None) -> str:
    return " ".join(words(v))


def building_of(r: dict) -> str:
    """The building of a property record: its building cell, or, when that is empty, its street
    line (decided 2026-11-29). Exports in free address lines ('Flat 29' | 'Raphael Court, Somerset
    Street') leave the building cell empty once the flat is moved to unit; the line after the flat
    then names the building. One file's records are all read the same way, so they compare."""
    return building(r.get("building_no")) or building(r.get("street"))


def address(r: dict) -> tuple[str, str, str] | None:
    """(postcode, building, unit), or None without a postcode and a building."""
    pc, b = postcode(r.get("postcode")), building_of(r)
    if not pc or not b:
        return None
    return pc, b, unit(r.get("unit"))


# --- names and our data's lookup keys (SPEC §9 Our existing data) -------------------------

NAME_SYNONYMS = {"limited": "ltd", "&": "and", "co": "company"}


def name(v: str | None) -> str | None:
    """Names compare by their words, case and punctuation aside; 'Ltd' and 'Limited' are one.
    Not a strong key: it only finds candidates for a person to look at."""
    w = [NAME_SYNONYMS.get(x, x) for x in re.findall(r"[a-z0-9&]+", (v or "").lower())]
    return " ".join(w) or None


def same_name(a: str | None, b: str | None) -> bool:
    """One name written two ways (decided 2026-11-29): the same words, in any order, case and
    punctuation aside. 'SMITH, Karen' is 'Karen Smith'; 'Karen Jones' is not."""
    na, nb = name(a), name(b)
    return bool(na) and bool(nb) and sorted(na.split()) == sorted(nb.split())


def address_key(r: dict) -> str | None:
    a = address(r)
    return "|".join(a) if a else None


# How our data is looked up, per table: key type -> (our field, canonical form). A field of None
# means the form takes the whole record. The run asks for these keys of the export's records and
# gets back only what matches; it never reads our data whole.
OUR_KEYS = {
    "landlords": {"email": ("email", email), "phone": ("phone", phone), "bank_key": ("bank", bank_key),
                  "company_number": ("company_number", company_number), "name": ("full_name", name)},
    "tenants": {"email": ("email", email), "phone": ("phone", phone)},
    "properties": {"address": (None, address_key)},
}


def our_keys(table: str, r: dict) -> list[tuple[str, str]]:
    """(key type, canonical value) of one record of ours."""
    out = []
    for kind, (fld, fn) in OUR_KEYS.get(table, {}).items():
        v = fn(r) if fld is None else fn(r.get(fld) if isinstance(r.get(fld), str) or r.get(fld) is None
                                         else str(r.get(fld)))
        if v:
            out.append((kind, v))
    return out
