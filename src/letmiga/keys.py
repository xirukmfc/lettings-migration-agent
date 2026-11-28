"""Strong keys and their canonical form. SPEC §7 Merge: bank key, email, phone,
company number. Two records share a key only when the canonical forms are equal.
A value too short to identify anyone is not a key (returns None).
"""

import re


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
