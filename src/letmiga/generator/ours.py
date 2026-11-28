"""Our existing data: what our system already holds before any import. SPEC §9 Our existing data.

Built after the export dataset, from its own random stream, so the export and its answers do
not change. Most records are our own clients; a few are planted overlaps with the export:

  exact        same person, same strong keys (our names are tidy)  -> link
  format_only  same person, phone written another way             -> link, no conflict
  fill_empty   same person, our phone is empty                    -> link, fill phone
  name_spelling same email, our name spelled differently          -> link, conflict full_name (newer wins as advice)
  bank_differs same email, different bank details                 -> link, conflict bank (top risk)
  company      same company number, name written another way      -> link, conflict full_name (ask the register)
  shared_email two of ours share the email of one incoming person -> flag: our own duplicate
  look_alike   same name and postcode, no strong key in common    -> identity case, a person decides
  property     same full address and unit                          -> link
  tenant       same email                                          -> link

The expected outcomes go to answers.json (`ours`), which only the evaluation reads.
"""

import random
from datetime import date

from . import config as C
from .addresses import Address, load, title
from .names import FIRST_NAMES, SURNAMES
from .portfolio import ascii_slug, phone_digits

STREAM = 7919                 # offset of our random stream from the dataset seed
OWN_LANDLORDS = 25            # our clients that are not in the export
OWN_PROPERTIES = 40
OWN_TENANTS = 30
OLD = (date(2023, 1, 1), date(2025, 12, 31))   # when our records were last changed


def _day(rng: random.Random) -> str:
    lo, hi = OLD
    return str(date.fromordinal(rng.randint(lo.toordinal(), hi.toordinal())))


def _plus44(phone: str) -> str:
    """'07700 900315' -> '+44 7700 900315': the same number written another way."""
    return "+44 " + phone.lstrip("0") if phone.startswith("0") else phone


def build_ours(ds, seed: int = C.SEED, addresses: list[Address] | None = None) -> tuple[dict, dict]:
    """Returns (our data, expected outcomes). Our data: {table: [record, ...]}."""
    rng = random.Random(seed + STREAM)
    planted = {r for p in ds.answers.get("planted", []) for r in p["records"]}
    used_names = {l.name.lower() for l in ds.landlords} | {t.name.lower() for t in ds.tenants}
    used_emails = {l.email.lower() for l in ds.landlords} | {t.email.lower() for t in ds.tenants}
    used_phones = {phone_digits(x.phone) for x in [*ds.landlords, *ds.tenants] if x.phone}
    used_banks = {l.bank for l in ds.landlords}

    clean = [l for l in ds.landlords if l.ref == l.true_ref and f"landlords:{l.ref}" not in planted]
    people = sorted((l for l in clean if l.kind == "person" and l.phone), key=lambda l: l.ref)
    companies = sorted((l for l in clean if l.kind == "company"), key=lambda l: l.ref)
    pick = rng.sample(people, 8)

    landlords, properties, tenants, expected = [], [], [], []
    n = {"OL": 0, "OP": 0, "OT": 0}

    def our_id(prefix: str) -> str:
        n[prefix] += 1
        return f"{prefix}-{n[prefix]:04d}"

    def landlord(src, **over) -> dict:
        name = src.name if src.kind == "company" else " ".join(w.capitalize() for w in src.name.split())
        r = {"id": our_id("OL"), "kind": src.kind, "full_name": name, "company_number": src.company_number,
             "email": src.email, "phone": src.phone, "postcode": src.postcode, "bank": src.bank,
             "updated_at": _day(rng)}
        r.update(over)
        landlords.append(r)
        return r

    def expect(case: str, incoming: str, result: str, our: list[str], **extra) -> None:
        expected.append({"case": case, "incoming": incoming, "expected": result, "our_ids": our, **extra})

    # --- planted overlaps with the export -------------------------------------------------
    for src in pick[:3]:
        r = landlord(src)
        expect("exact", f"landlords:{src.ref}", "link", [r["id"]])
    src = pick[3]
    r = landlord(src, phone=_plus44(src.phone))
    expect("format_only", f"landlords:{src.ref}", "link", [r["id"]])
    src = pick[4]
    r = landlord(src, phone="")
    expect("fill_empty", f"landlords:{src.ref}", "link", [r["id"]], fill=["phone"])
    src = pick[5]
    first, last = src.name.split(" ", 1)
    r = landlord(src, full_name=f"{first[0]}. {last}", bank="", phone="")
    expect("name_spelling", f"landlords:{src.ref}", "link", [r["id"]], fill=["phone", "bank"],
           conflicts={"full_name": "newer"})
    src = pick[6]
    sc = "-".join(f"{rng.randint(0, 99):02d}" for _ in range(3))
    acc = str(rng.randint(10_000_000, 99_999_999))
    r = landlord(src, bank=f"{sc} {acc}", phone="")
    expect("bank_differs", f"landlords:{src.ref}", "link", [r["id"]], fill=["phone"],
           conflicts={"bank": "top_risk"})
    if companies:
        src = companies[0]
        name = src.name.replace(" Limited", " Ltd") if src.name.endswith(" Limited") \
            else src.name.replace(" Ltd", " Limited")
        r = landlord(src, full_name=name)
        expect("company", f"landlords:{src.ref}", "link", [r["id"]], conflicts={"full_name": "register"})
    src = pick[7]
    office = []
    for _ in range(2):
        f, s = _new_name(rng, used_names)
        office.append(landlord(src, full_name=f"{f} {s}", phone="", bank=_new_bank(rng, used_banks)))
    expect("shared_email", f"landlords:{src.ref}", "flag_ours_duplicate", [o["id"] for o in office])
    src = next(l for l in people if l not in pick and l.postcode)
    r = landlord(src, email=_new_email(rng, src.name, used_emails), phone="", bank=_new_bank(rng, used_banks))
    expect("look_alike", f"landlords:{src.ref}", "identity_case", [r["id"]])

    linked = {e["incoming"].split(":")[1]: e["our_ids"][0] for e in expected if e["expected"] == "link"}
    prop = next((p for p in sorted(ds.properties, key=lambda p: p.ref)
                 if p.landlord_ref in linked and p.ref == p.true_ref and f"properties:{p.ref}" not in planted), None)
    if prop:
        a = prop.addr
        pr = {"id": our_id("OP"), "landlord_id": linked[prop.landlord_ref], "unit": title(a.saon),
              "building_no": title(a.paon), "street": title(a.street), "town": title(a.town),
              "postcode": a.postcode, "updated_at": _day(rng)}
        properties.append(pr)
        expect("property", f"properties:{prop.ref}", "link", [pr["id"]])
    ten = next(t for t in sorted(ds.tenants, key=lambda t: t.ref)
               if not t.cell_partner and f"tenants:{t.ref}" not in planted and t.email)
    tr = {"id": our_id("OT"), "full_name": " ".join(w.capitalize() for w in ten.name.split()), "email": ten.email, "phone": ten.phone, "updated_at": _day(rng)}
    tenants.append(tr)
    expect("tenant", f"tenants:{ten.ref}", "link", [tr["id"]])

    # --- our own clients, unrelated to the export ------------------------------------------
    own = []
    for _ in range(OWN_LANDLORDS):
        f, s = _new_name(rng, used_names)
        own.append({"id": our_id("OL"), "kind": "person", "full_name": f"{f} {s}", "company_number": "",
                    "email": _new_email(rng, f"{f} {s}", used_emails), "phone": _new_phone(rng, used_phones),
                    "postcode": "", "bank": _new_bank(rng, used_banks), "updated_at": _day(rng)})
    landlords += own
    taken = {(p.addr.postcode, p.addr.saon, p.addr.paon, p.addr.street) for p in ds.properties}
    free = [a for a in (addresses or load()) if (a.postcode, a.saon, a.paon, a.street) not in taken]
    for a in rng.sample(free, min(OWN_PROPERTIES, len(free))):
        properties.append({"id": our_id("OP"), "landlord_id": rng.choice(own)["id"], "unit": title(a.saon),
                           "building_no": title(a.paon), "street": title(a.street), "town": title(a.town),
                           "postcode": a.postcode, "updated_at": _day(rng)})
    for _ in range(OWN_TENANTS):
        f, s = _new_name(rng, used_names)
        tenants.append({"id": our_id("OT"), "full_name": f"{f} {s}", "email": _new_email(rng, f"{f} {s}", used_emails),
                        "phone": _new_phone(rng, used_phones), "updated_at": _day(rng)})

    ours = {"landlords": landlords, "properties": properties, "tenants": tenants}
    return ours, {"seed": seed + STREAM, "counts": {t: len(v) for t, v in ours.items()}, "expected": expected}


def _new_name(rng: random.Random, used: set[str]) -> tuple[str, str]:
    while True:
        f, s = rng.choice(FIRST_NAMES), rng.choice(SURNAMES)
        if f"{f} {s}".lower() not in used:
            used.add(f"{f} {s}".lower())
            return f, s


def _new_email(rng: random.Random, name: str, used: set[str]) -> str:
    f, s = (ascii_slug(x) for x in name.split(" ", 1))
    while True:
        e = f"{f}.{s}{rng.randint(100, 999)}@ours.example.com"
        if e not in used:
            used.add(e)
            return e


def _new_phone(rng: random.Random, used: set[str]) -> str:
    """Only Ofcom's numbers for drama: 07700 900000-900999, 0117 496 0000-0999."""
    pool = [f"07700 {n}" for n in range(900000, 901000)] + [f"0117 496 0{n:03d}" for n in range(1000)]
    free = [p for p in pool if phone_digits(p) not in used]
    p = rng.choice(free)
    used.add(phone_digits(p))
    return p


def _new_bank(rng: random.Random, used: set[str]) -> str:
    while True:
        b = "-".join(f"{rng.randint(0, 99):02d}" for _ in range(3)) + f" {rng.randint(10_000_000, 99_999_999)}"
        if b not in used:
            used.add(b)
            return b
