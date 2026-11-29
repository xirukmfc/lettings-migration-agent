"""Value transforms and type checks for the normalised layer.

A transform turns source text into the target form (SPEC §6 Mapper `transform`).
Then the value is checked against the target field type (`schema.py`).
Both raise ValueError on a value they cannot read: nothing is guessed.
No floats anywhere: money is integer pence (CLAUDE.md rule 7).
"""

import re
from datetime import date


def clean(value: str | None) -> str | None:
    """Trim and collapse inner whitespace; empty becomes None."""
    if value is None:
        return None
    s = " ".join(value.split())
    return s or None


# --- transforms (SPEC §6) ---------------------------------------------------------------

_MONEY = re.compile(r"^(-)?£?(-)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?$")


def pounds_to_pence(s: str) -> int:
    t = s.replace(" ", "")
    neg = t.startswith("(") and t.endswith(")")  # accounting style (250.00)
    if neg:
        t = t[1:-1]
    m = _MONEY.match(t)
    if not m or (m.group(1) and m.group(2)):
        raise ValueError(f"not an amount in pounds: {s!r}")
    pounds = int(m.group(3).replace(",", ""))
    pence = int((m.group(4) or "0").ljust(2, "0"))
    total = pounds * 100 + pence
    return -total if (neg or m.group(1) or m.group(2)) else total


def weekly_to_monthly(s: str) -> int:
    """Weekly rent in pounds to monthly pence. SPEC §11 #6: x 52 / 12."""
    return per_month(pounds_to_pence(s), "weekly")


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


# A time after the date, as exports of other systems write it: 09:00, 09:00:00, 09:00:00.123,
# then Z or an offset. The date is kept as written; the time is dropped (a date field holds a day).
_TIME = r"(?:[T ](?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"


def date_dmy(s: str) -> str:
    """Day first: 20/11/2026, 20-11-2026, 20.11.2026, or with the month in words:
    20 Nov 2026, 20 November 2026, 20-Nov-2026. A time after it is dropped."""
    m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})" + _TIME, s)
    if m:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
    m = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?[ -]([A-Za-z]{3,9})\.?[ -](\d{4})", s.strip())
    month = _MONTHS.get(m.group(2)[:3].lower()) if m else None
    if not m or month is None or (len(m.group(2)) > 3 and not _full_month(m.group(2), month)):
        raise ValueError(f"not a d/m/Y date: {s!r}")
    return date(int(m.group(3)), month, int(m.group(1))).isoformat()


def _full_month(word: str, month: int) -> bool:
    return date(2000, month, 1).strftime("%B").lower().startswith(word.lower()) or word.lower() == "sept"


def date_iso(s: str) -> str:
    """Year first: 2026-11-20, or a datetime 2026-11-20T09:00:00Z / 2024-03-01T00:00:00: the time
    is dropped."""
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})" + _TIME, s)
    if not m:
        raise ValueError(f"not a Y-m-d date: {s!r}")
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()


def negative_pounds_to_pence(s: str) -> int:
    """A money-out column written as a positive figure: it is money leaving, so negative."""
    return -pounds_to_pence(s)


def epc_issued_to_expiry(s: str) -> str:
    """The day an EPC was made (issued, lodged, created) to the day it runs out: an EPC is valid
    for ten years. Reads a year-first or a day-first date."""
    try:
        d = date.fromisoformat(date_iso(s))
    except ValueError:
        d = date.fromisoformat(date_dmy(s))
    try:
        return d.replace(year=d.year + 10).isoformat()
    except ValueError:  # 29 February
        return d.replace(year=d.year + 10, day=28).isoformat()


def company_flag(s: str) -> str:
    """A yes/no column that says whether the party is a company ("is business: true")."""
    key = s.strip().lower()
    if key in _YES:
        return "company"
    if key in _NO:
        return "person"
    raise ValueError(f"not a yes/no value: {s!r}")


TRANSFORMS = {
    "none": lambda s: s,
    "company_flag": company_flag,
    # handled in normalize.read_value: it reads an empty cell too (empty means a person)
    "company_if_filled": lambda s: "company" if s else "person",
    "epc_issued_to_expiry": epc_issued_to_expiry,
    "negative_pounds_to_pence": negative_pounds_to_pence,
    "date_dmy": date_dmy,
    "date_iso": date_iso,
    "pounds_to_pence": pounds_to_pence,
    "weekly_to_monthly": weekly_to_monthly,
}
# Listed in SPEC §6 but they create or split records. Added with planted errors #5 and
# address handling, one at a time (CLAUDE.md rule 11). Until then a mapping using them
# is rejected, not silently ignored.
NOT_YET = {"split_names", "split_address"}


# --- target field types (schema.py) -----------------------------------------------------

_YES = {"y", "yes", "true", "1", "lead"}
_NO = {"n", "no", "false", "0"}
_KIND = {
    "person": "person", "individual": "person", "private": "person", "sole trader": "person",
    "company": "company", "ltd": "company", "limited": "company", "limited company": "company",
    "plc": "company", "llp": "company", "corporate": "company",
    "contact": "person", "business": "company", "organisation": "company", "organization": "company",
}
# Tenancy status words from different systems, to the two the checks know. Others stay as written.
_STATUS = {
    "current": "current", "active": "current", "live": "current", "ongoing": "current", "let": "current",
    "periodic": "current", "statutory periodic": "current", "in tenancy": "current",
    "ended": "ended", "terminated": "ended", "expired": "ended", "finished": "ended", "closed": "ended",
    "vacated": "ended", "former": "ended", "past": "ended",
}
_FREQUENCY = {
    "monthly": "monthly", "month": "monthly", "pcm": "monthly", "per month": "monthly", "m": "monthly",
    "weekly": "weekly", "week": "weekly", "pw": "weekly", "per week": "weekly", "w": "weekly",
    "annual": "annual", "annually": "annual", "yearly": "annual", "pa": "annual", "per annum": "annual",
    "per calendar month": "monthly", "calendar month": "monthly", "calendar monthly": "monthly",
    "per year": "annual", "weekly rent": "weekly", "monthly rent": "monthly",
}


def to_type(value, ftype: str):
    """Check a transformed value against its field type and return it in canonical form."""
    if value is None:
        return None
    if ftype in ("ref", "text"):
        return str(value)
    if ftype == "pence":
        if isinstance(value, bool) or not isinstance(value, int):
            if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
                return int(value)
            raise ValueError(f"pence must be an integer, got {value!r}")
        return value
    if ftype == "date":
        return date_iso(str(value))
    key = str(value).strip().lower()
    if ftype == "bool":
        if key in _YES:
            return 1
        if key in _NO:
            return 0
        raise ValueError(f"not a yes/no value: {value!r}")
    if ftype == "kind":
        if key in _KIND:
            return _KIND[key]
        raise ValueError(f"not person or company: {value!r}")
    if ftype == "frequency":
        if key in _FREQUENCY:
            return _FREQUENCY[key]
        raise ValueError(f"unknown rent frequency: {value!r}")
    if ftype == "status":
        return _STATUS.get(key, key)
    raise ValueError(f"unknown field type {ftype!r}")


# --- rent per month ---------------------------------------------------------------------

def per_month(pence: int, frequency: str) -> int:
    """Rent per month in pence, rounded half up. SPEC §11 #6: weekly x 52 / 12."""
    num, den = {"monthly": (1, 1), "weekly": (52, 12), "annual": (1, 12)}[frequency]
    q, r = divmod(pence * num, den)
    return q + 1 if 2 * r >= den else q
