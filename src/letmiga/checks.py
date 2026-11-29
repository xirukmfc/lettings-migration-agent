"""Phase 3, Checks. SPEC §3: reads norm_* and facts, finds what needs a decision.

Plain functions, no LLM (CLAUDE.md rule 14): records in, findings out. The
orchestrator writes each finding as a case with its evidence.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field

from . import keys


@dataclass
class Evidence:
    kind: str      # SPEC §4 evidence kind: row, payment, fact, registry
    ref: str       # "table:id"
    summary: str


@dataclass
class Finding:
    case_type: str
    records: list[str]                                   # "table:id", sorted
    evidence: list[Evidence] = field(default_factory=list)
    strong_keys: list[str] = field(default_factory=list)  # strong keys the records share
    conflicts: list[str] = field(default_factory=list)    # what speaks against them being one
    details: dict = field(default_factory=dict)            # check-specific data for the proposer and rule


Facts = dict[tuple[str, str], list[dict]]   # (table, id) -> facts about it, from facts.linked_facts


def notes(facts: Facts, table: str, rid: str, claim_types: set[str]) -> list[dict]:
    return [f for f in facts.get((table, rid), []) if f["claim_type"] in claim_types]


def fact_evidence(f: dict) -> Evidence:
    """Other agents see the fact the code kept, never the document (SPEC §8 Reader isolation)."""
    return Evidence("fact", f"facts:{f['fact_id']}", f"note ({f['claim_type']}): {f['claim_text']}")


def _clusters(ids: list[str], links: list[tuple[str, str]]) -> list[list[str]]:
    """Groups of ids joined by links (union-find), each sorted, groups sorted."""
    parent = {i: i for i in ids}

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for a, b in links:
        ra, rb = root(a), root(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    groups: dict[str, list[str]] = {}
    for i in ids:
        groups.setdefault(root(i), []).append(i)
    return sorted(sorted(g) for g in groups.values() if len(g) > 1)


def duplicate_landlords(landlords: list[dict]) -> list[Finding]:
    """SPEC §11 #1. Landlords that share a strong key (SPEC §7 Merge: bank key, email,
    phone, company number) are one case. Names and addresses are not keys."""
    canon = {
        r["id"]: {k: fn(r.get(k)) for k, fn in keys.LANDLORD_KEYS.items()}
        for r in landlords
    }
    by_value: dict[tuple[str, str], list[str]] = {}
    for rid, ks in canon.items():
        for k, v in ks.items():
            if v is not None:
                by_value.setdefault((k, v), []).append(rid)
    links = [(ids[0], other) for ids in by_value.values() for other in ids[1:]]

    kind = {r["id"]: r.get("kind") for r in landlords}
    findings = []
    for group in _clusters(list(canon), links):
        shared = sorted({k for (k, _), ids in by_value.items() if len(set(ids) & set(group)) > 1})
        conflicts = []
        for k in keys.IDENTITY_KEYS:
            values = {canon[i][k] for i in group if canon[i][k] is not None}
            if len(values) > 1:
                conflicts.append(f"different {k}")
        kinds = {kind[i] for i in group if kind[i]}
        if len(kinds) > 1:
            conflicts.append("one is a person, one is a company")
        evidence = []
        for i in group:
            mine = [k for k in shared if canon[i][k] is not None and
                    any(canon[j][k] == canon[i][k] for j in group if j != i)]
            evidence.append(Evidence("row", f"landlords:{i}", "shares " + ", ".join(mine)))
        findings.append(Finding("duplicate_landlord", [f"landlords:{i}" for i in group],
                                evidence, shared, conflicts))
    return findings


NAME_SUFFIXES = {"jr", "jnr", "junior", "sr", "snr", "senior", "ii", "iii"}


def surname(full_name: str | None) -> str | None:
    """Last word of a person's name, lower case, without Jr/Sr. None if there is none."""
    if not full_name:
        return None
    words = [w.strip(".,").lower() for w in full_name.split()]
    words = [w for w in words if w and w not in NAME_SUFFIXES]
    return words[-1] if len(words) >= 2 else None


def postcode(v: str | None) -> str | None:
    return "".join(v.split()).upper() if v else None


def similar_landlords(landlords: list[dict], already: list[Finding], facts: Facts | None = None) -> list[Finding]:
    """SPEC §11 #2. People with the same surname at the same postcode who share no strong
    key: they look like one person but nothing in the export shows it. One case per
    pair, so a decision is made and logged instead of nothing happening."""
    in_case = {r for f in already for r in f.records}
    people = [r for r in landlords
              if r.get("kind") != "company" and f"landlords:{r['id']}" not in in_case
              and surname(r.get("full_name")) and postcode(r.get("postcode"))]
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in people:
        groups.setdefault((surname(r["full_name"]), postcode(r["postcode"])), []).append(r)

    findings = []
    for (sn, pc), rs in sorted(groups.items()):
        rs = sorted(rs, key=lambda r: r["id"])
        for i, a in enumerate(rs):
            for b in rs[i + 1:]:
                differ = [k for k, fn in keys.LANDLORD_KEYS.items()
                          if fn(a.get(k)) and fn(b.get(k)) and fn(a.get(k)) != fn(b.get(k))]
                evidence = [
                    Evidence("row", f"landlords:{r['id']}",
                             f"surname {sn}, postcode {pc}; different " + (", ".join(differ) or "nothing"))
                    for r in (a, b)
                ]
                seen = set()
                for r in (a, b):  # a note may back the decision; it never makes it (SPEC §7 Text only)
                    for f in notes(facts or {}, "landlords", r["id"], {"identity_note"}):
                        if f["fact_id"].split(".")[0] not in seen:
                            seen.add(f["fact_id"].split(".")[0])
                            evidence.append(fact_evidence(f))
                findings.append(Finding("similar_landlords", [f"landlords:{a['id']}", f"landlords:{b['id']}"],
                                        evidence, strong_keys=[], conflicts=[f"different {k}" for k in differ]))
    return findings


def same_landlord_groups(dupes: list[Finding]) -> dict[str, str]:
    """landlord id -> group id, for landlords a duplicate case without conflicts joins."""
    out = {}
    for f in dupes:
        if f.case_type == "duplicate_landlord" and not f.conflicts:
            ids = [r.split(":", 1)[1] for r in f.records]
            for i in ids:
                out[i] = ids[0]
    return out


def duplicate_properties(properties: list[dict], tenancies: list[dict],
                         landlord_group: dict[str, str]) -> list[Finding]:
    """SPEC §11 #3. Properties with the same postcode, building and unit (compared in parts,
    SPEC §4) are one case. UPRN, when present, is a key too. What speaks against one
    property: different UPRN, street, landlord, EPC date, or a live tenancy on each."""
    by_id = {r["id"]: r for r in properties}
    live = {t["property_id"] for t in tenancies if t.get("status") == "current" and t.get("property_id")}
    by_key: dict[tuple, list[str]] = {}
    for r in properties:
        a = keys.address(r)
        if a is not None:
            by_key.setdefault(("address",) + a, []).append(r["id"])
        if r.get("uprn"):
            by_key.setdefault(("uprn", r["uprn"].strip()), []).append(r["id"])
    links = [(ids[0], other) for ids in by_key.values() for other in ids[1:]]

    findings = []
    for group in _clusters(list(by_id), links):
        rs = [by_id[i] for i in group]
        shared = sorted({k[0] for k, ids in by_key.items() if len(set(ids) & set(group)) > 1})
        conflicts = []
        uprns = {r["uprn"].strip() for r in rs if r.get("uprn")}
        if len(uprns) > 1:
            conflicts.append("different uprn")
        streets = {keys.street(r.get("street")) for r in rs if r.get("street")}
        if len(streets) > 1:
            conflicts.append("different street")
        owners = {landlord_group.get(r["landlord_id"], r["landlord_id"]) for r in rs if r.get("landlord_id")}
        if len(owners) > 1:
            conflicts.append("different landlord")
        epcs = {r["epc_valid_until"] for r in rs if r.get("epc_valid_until")}
        if len(epcs) > 1:
            conflicts.append("different EPC expiry")
        n_live = sum(1 for i in group if i in live)
        if n_live > 1:
            conflicts.append(f"{n_live} records each have a live tenancy")
        evidence = [Evidence("row", f"properties:{r['id']}",
                             "same " + ", ".join(shared) + f"; {'live tenancy' if r['id'] in live else 'no live tenancy'}")
                    for r in rs]
        findings.append(Finding("duplicate_property", [f"properties:{i}" for i in group],
                                evidence, shared, conflicts))
    return findings


def _letter_variant(u1: str, u2: str) -> bool:
    """'2' and '2a': the same number, one of them with a letter. '2a' and '2b' are not."""
    m1, m2 = re.fullmatch(r"(\d+)([a-z]?)", u1), re.fullmatch(r"(\d+)([a-z]?)", u2)
    return bool(m1 and m2 and m1.group(1) == m2.group(1) and bool(m1.group(2)) != bool(m2.group(2)))


def _empty_twin(a: dict, b: dict, never_let: list[str], facts: Facts | None) -> dict | None:
    """SPEC §7 Note and data, §11 #4B (decisions 2026-11-29). 'Flat 2' and 'Flat 2A' may be merged
    when everything agrees: one landlord, one of them was never let and holds nothing (no EPC,
    no UPRN), and a note says that one was entered by mistake. Any gap: None, a person decides."""
    if len(never_let) != 1 or a.get("landlord_id") != b.get("landlord_id") or not a.get("landlord_id"):
        return None
    empty, kept = (a, b) if a["id"] == never_let[0] else (b, a)
    if empty.get("epc_valid_until") or empty.get("uprn"):
        return None
    if not notes(facts or {}, "properties", empty["id"], {"duplicate_note"}):
        return None
    return {"survivor": f"properties:{kept['id']}",
            "merge_basis": f"{empty['id']} was never let and holds no EPC or UPRN, has the same landlord and "
                           f"building as {kept['id']}, and a note says it was entered by mistake"}


def unit_variants(properties: list[dict], tenancies: list[dict], facts: Facts | None = None) -> list[Finding]:
    """SPEC §11 #4. 'Flat 2' and 'Flat 2A' at the same postcode and building: two flats, or
    one flat entered twice. The tenancies are the evidence: a unit with a tenancy (live
    or ended) has really been let. Both let -> two flats. One never let -> a human looks."""
    by_place: dict[tuple, list[dict]] = {}
    for r in properties:
        a = keys.address(r)
        if a is not None and a[2]:
            by_place.setdefault(a[:2], []).append(r)
    lets: dict[str, list[dict]] = {}
    for t in tenancies:
        if t.get("property_id"):
            lets.setdefault(t["property_id"], []).append(t)

    findings = []
    for place, rs in sorted(by_place.items()):
        rs = sorted(rs, key=lambda r: r["id"])
        for i, a in enumerate(rs):
            for b in rs[i + 1:]:
                if not _letter_variant(keys.unit(a.get("unit")), keys.unit(b.get("unit"))):
                    continue
                evidence = []
                for r in (a, b):
                    ts = lets.get(r["id"], [])
                    status = ", ".join(f"{t['id']} {t.get('status')}" for t in ts) or "no tenancy"
                    evidence.append(Evidence("row", f"properties:{r['id']}", f"unit {r.get('unit')!r}: {status}"))
                    evidence += [Evidence("row", f"tenancies:{t['id']}", f"tenancy of {r['id']}, {t.get('status')}")
                                 for t in ts]
                never_let = [r["id"] for r in (a, b) if not lets.get(r["id"])]
                doubts = [f"{x} has never been let" for x in never_let]
                overruled = []
                for r in (a, b):
                    for f in notes(facts or {}, "properties", r["id"], {"duplicate_note"}):
                        evidence.append(fact_evidence(f))
                        if not lets.get(r["id"]):
                            continue
                        if not never_let:  # SPEC §11 #4 trap, decisions 2026-11-29: both flats let, the data decides
                            overruled.append(f"a note says {r['id']} was entered by mistake, but both flats have "
                                             "their own tenancies: the data decides, the note is overruled")
                        else:              # the text conflicts with the data and the data does not settle it
                            doubts.append(f"a note says {r['id']} was entered by mistake, but it has a tenancy")
                details = {"needs_person": doubts, "note_overruled": overruled}
                basis = _empty_twin(a, b, never_let, facts)
                if basis:  # SPEC §7 Note and data (decisions 2026-11-29): the note and the data agree
                    details = {"needs_person": [], "note_overruled": [], **basis}
                    doubts = []
                # These doubts are for a person: no proposal, however sure, settles them (SPEC §11 #4)
                findings.append(Finding("unit_variant", [f"properties:{a['id']}", f"properties:{b['id']}"],
                                        evidence, strong_keys=[], conflicts=doubts, details=details))
    return findings


JOINERS = re.compile(r"\s*(?:&|\+|\band\b)\s*", re.I)
NOT_A_PERSON = {"ltd", "limited", "plc", "llp", "sons", "co", "company", "trust", "estate"}


def split_names(cell: str) -> list[str]:
    """'Alice Brown & Bob Brown' -> ['Alice Brown', 'Bob Brown']. Parts are kept word for word."""
    return [p for p in JOINERS.split(cell.strip()) if p]


def is_full_name(part: str) -> bool:
    ws = re.findall(r"[A-Za-z'\-]+", part)
    return len(ws) >= 2 and not ({w.lower() for w in ws} & NOT_A_PERSON)


def joint_tenants(tenants: list[dict]) -> list[Finding]:
    """SPEC §11 #5. One tenant record whose name cell holds two or more people, joined by
    '&', '+' or 'and'. Each part must be a full name; 'Mr & Mrs Smith' cannot be split."""
    findings = []
    for r in tenants:
        cell = r.get("full_name") or ""
        parts = split_names(cell)
        if len(parts) < 2:
            continue
        not_full = [p for p in parts if not is_full_name(p)]
        findings.append(Finding(
            "joint_tenant_cell", [f"tenants:{r['id']}"],
            [Evidence("row", f"tenants:{r['id']}", f"name cell {cell!r} holds {len(parts)} names")],
            strong_keys=[],
            conflicts=[f"not a full name: {p!r}" for p in not_full],
            details={"cell": cell, "names": parts},
        ))
    return findings


def _deposit_word(text: str | None) -> bool:
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text or "")  # camel case: depositTransferToScheme
    return any(w in ("dep", "deposit", "deposits") for w in re.split(r"[^a-z]+", text.lower()))


def is_deposit_entry(e: dict) -> bool:
    """A ledger entry about a deposit: a word of its type says so, in any export
    ('Deposit B/F', 'deposit_received', 'DEP received', 'DEP_BF', 'depositTransferToScheme' ...),
    or, when the type is a bare movement ('Receipt', 'Payment', 'Journal'), its description does
    ('Deposit held b/f'). Words written together in camel case are split first."""
    return _deposit_word(e.get("entry_type")) or _deposit_word(e.get("description"))


def deposit_mismatches(tenancies: list[dict], deposits: list[dict], ledger: list[dict],
                       facts: Facts | None = None) -> list[Finding]:
    """SPEC §11 #7. The deposit in the tenancy, in the deposit file and received in the
    ledger must be the same amount. When they differ, the amount two sources agree on is
    the recommendation; the change itself is never made by rule (SPEC §7 Money)."""
    held: dict[str, list[dict]] = {}
    for d in deposits:
        if d.get("tenancy_id") and d.get("amount") is not None:
            held.setdefault(d["tenancy_id"], []).append(d)
    received: dict[str, list[dict]] = {}
    for e in ledger:
        if e.get("tenancy_id") and e.get("amount") is not None and e["amount"] > 0 and is_deposit_entry(e):
            received.setdefault(e["tenancy_id"], []).append(e)

    findings = []
    for t in tenancies:
        sources = {}
        if t.get("deposit_amount") is not None:
            sources["tenancy"] = t["deposit_amount"]
        if t["id"] in held:
            sources["deposit file"] = sum(d["amount"] for d in held[t["id"]])
        if t["id"] in received:
            sources["ledger"] = sum(e["amount"] for e in received[t["id"]])
        if len(sources) < 2 or len(set(sources.values())) == 1:
            continue
        counts: dict[int, list[str]] = {}
        for name, v in sources.items():
            counts.setdefault(v, []).append(name)
        agreed = [v for v, names in counts.items() if len(names) >= 2]
        evidence = [Evidence("row", f"tenancies:{t['id']}", f"tenancy deposit {sources.get('tenancy')}p")]
        evidence += [Evidence("row", f"deposits:{d['id']}", f"deposit file {d['amount']}p") for d in held.get(t["id"], [])]
        evidence += [Evidence("payment", f"ledger:{e['id']}", f"deposit received {e['amount']}p {e.get('entry_date')}")
                     for e in received.get(t["id"], [])]
        said = notes(facts or {}, "tenancies", t["id"], {"deposit_change"}) + \
            notes(facts or {}, "properties", t.get("property_id") or "", {"deposit_change"})
        evidence += [fact_evidence(f) for f in said]
        findings.append(Finding(
            "deposit_mismatch",
            [f"tenancies:{t['id']}"] + [f"deposits:{d['id']}" for d in held.get(t["id"], [])],
            evidence, strong_keys=[], conflicts=[],
            details={"sources": sources, "agreed": agreed[0] if len(agreed) == 1 else None,
                     "notes": [f["claim_text"] for f in said]},
        ))
    return findings


# --- client money: client ledgers and deposits (SPEC §7 Client balance, Three-way, Deposit protection)

def client_ledgers(ledger: list[dict], as_of: str | None) -> tuple[dict[str, int], dict[str, int], int]:
    """From the cashbook (the ledger) up to the statement date: what is held for each landlord
    (rent in, fees and payments out: entries with a landlord that are not deposit entries),
    what is held as each tenancy's deposit, and what belongs to no client (unallocated)."""
    landlords: dict[str, int] = {}
    deposits: dict[str, int] = {}
    unallocated = 0
    for e in ledger:
        if e.get("amount") is None or (as_of and (e.get("entry_date") or "") > as_of):
            continue
        if is_deposit_entry(e) and e.get("tenancy_id"):
            deposits[e["tenancy_id"]] = deposits.get(e["tenancy_id"], 0) + e["amount"]
        elif e.get("landlord_id"):
            landlords[e["landlord_id"]] = landlords.get(e["landlord_id"], 0) + e["amount"]
        else:
            unallocated += e["amount"]
    return landlords, deposits, unallocated


def client_money(ledger: list[dict], report: list[dict], as_of: str | None) -> list[Finding]:
    """SPEC §7 Client balance and Three-way, §11 #13 #14. Per landlord: a balance below zero
    means another client's money paid them; a report figure that differs from the ledger is
    shown with both figures. Neither is changed by rule: money goes to a person."""
    landlords, _, _ = client_ledgers(ledger, as_of)
    out = []
    for ll, held in sorted(landlords.items()):
        if held < 0:
            out.append(Finding("negative_client_balance", [f"landlords:{ll}"], [Evidence(
                "payment", f"landlords:{ll}", f"client ledger {held}p at {as_of}: paid out more than received")],
                conflicts=[f"TOP RISK: the client ledger for {ll} is {held}p: another client's money paid this landlord"],
                details={"held_pence": held, "risk": "top"}))
    reported: dict[str, int] = {}
    for r in report:
        if r.get("client_id") and r.get("balance") is not None:
            reported[r["client_id"]] = reported.get(r["client_id"], 0) + r["balance"]
    for ll, rep in sorted(reported.items()):
        held = landlords.get(ll, 0)
        if rep != held:
            out.append(Finding("client_balance_mismatch", [f"landlords:{ll}"], [
                Evidence("row", f"client_balances:{ll}", f"old system report {rep}p"),
                Evidence("payment", f"landlords:{ll}", f"ledger {held}p")],
                conflicts=[f"the old system reports {rep}p for {ll}, the ledger holds {held}p "
                           f"(difference {rep - held}p); recommendation: open the account at the ledger figure "
                           f"{held}p after a person checks it"],
                details={"report_pence": rep, "ledger_pence": held}))
    return out


NO_PROTECTION = {"unprotected", "not protected", "none", "n/a", "na", "no scheme", "not registered", "nil"}


def unprotected_deposits(deposits: list[dict], tenancies: list[dict] | None = None,
                         ledger: list[dict] | None = None, by_scheme: bool = False) -> list[Finding]:
    """SPEC §7 Deposit protection, §11 #15: a deposit with no scheme registration is not shown
    to be protected; the landlord can owe the tenant up to three times the deposit.
    Only a deposit still held counts (decided 2026-11-29): its tenancy is not ended, or the ledger
    still holds deposit money for it. An ended tenancy with no deposit money left in the ledger
    had its deposit returned (or never took one): nothing to protect.
    `by_scheme`: the export has no registration number column at all (decided 2026-11-29). A
    missing column is not a missing number: the scheme says it, and a deposit is unprotected when
    its scheme is empty or says so ("Unprotected", "None", "N/A")."""
    status = {t["id"]: t.get("status") for t in (tenancies or [])}
    held: dict[str, int] = {}
    for e in ledger or []:
        if e.get("tenancy_id") and e.get("amount") is not None and is_deposit_entry(e):
            held[e["tenancy_id"]] = held.get(e["tenancy_id"], 0) + e["amount"]
    out = []
    for d in deposits:
        t = d.get("tenancy_id")
        if tenancies is not None and status.get(t) == "ended" and held.get(t, 0) <= 0:
            continue
        scheme = " ".join((d.get("scheme") or "").lower().split())
        missing = (not scheme or scheme in NO_PROTECTION) if by_scheme else not (d.get("registration_no") or "").strip()
        if missing:
            out.append(Finding("unprotected_deposit", [f"deposits:{d['id']}"], [Evidence(
                "row", f"deposits:{d['id']}", f"deposit {d.get('amount')}p, scheme {d.get('scheme') or 'none'}, "
                                              f"no registration number")],
                conflicts=[f"TOP RISK: deposit {d['id']} has no scheme registration: not shown to be protected"],
                details={"risk": "top"}))
    return out


LIVE_STATUSES = {"current", "active", "live", "periodic"}


def expired_tenancies(tenancies: list[dict], ledger: list[dict], as_of: str | None,
                      facts: Facts | None = None) -> list[Finding]:
    """SPEC §11 #8. A live tenancy whose end date is before the export date (`as_of`, the
    last bank statement date, passed in: no wall clock). Money received for it after the
    end date shows the tenant stayed on; none shows it ended. Both are a case, so the
    decision is logged either way."""
    if as_of is None:
        return []
    receipts: dict[str, list[dict]] = {}
    for e in ledger:
        if e.get("tenancy_id") and e.get("amount") is not None and e["amount"] > 0 and e.get("entry_date"):
            receipts.setdefault(e["tenancy_id"], []).append(e)
    findings = []
    for t in tenancies:
        end = t.get("end_date")
        if (t.get("status") or "") not in LIVE_STATUSES or not end or end >= as_of:
            continue
        after = sorted((e for e in receipts.get(t["id"], []) if e["entry_date"] > end),
                       key=lambda e: (e["entry_date"], e["id"]))
        evidence = [Evidence("row", f"tenancies:{t['id']}", f"status {t['status']}, end date {end}, export date {as_of}")]
        evidence += [Evidence("payment", f"ledger:{e['id']}", f"{e['amount']}p received {e['entry_date']}, after the end date")
                     for e in after]
        evidence += [fact_evidence(f) for f in
                     notes(facts or {}, "tenancies", t["id"], {"tenancy_status"})
                     + notes(facts or {}, "properties", t.get("property_id") or "", {"tenancy_status"})]
        findings.append(Finding("expired_tenancy", [f"tenancies:{t['id']}"], evidence, strong_keys=[], conflicts=[],
                                details={"status": t["status"], "end_date": end, "as_of": as_of,
                                         "paid_after_end": [e["id"] for e in after]}))
    return findings


# --- external registers (SPEC §5 registry_check, §7 Registry silent, §11 #11 #12) ---------

def add_years(iso: str, years: int) -> str:
    y, m, d = iso[:10].split("-")
    if m == "02" and d == "29":
        d = "28"
    return f"{int(y) + years:04d}-{m}-{d}"


def epc_valid_until(cert: dict) -> str | None:
    """The register's own expiry, or ten years from lodgement (an EPC lasts ten years)."""
    if cert.get("valid_until"):
        return str(cert["valid_until"])[:10]
    lodged = cert.get("lodgement_date")
    return add_years(str(lodged), 10) if lodged else None


_COMPANY_FILLER = {"ltd", "plc", "llp", "lp", "company", "the", "uk", "limited", "and"}


def same_company_name(a: str, b: str) -> bool:
    """Two names of one company: case, punctuation, Ltd / Limited, & / and, The, Company aside, the
    words of one are the words of the other."""
    wa = set((keys.name(a) or "").split()) - _COMPANY_FILLER
    wb = set((keys.name(b) or "").split()) - _COMPANY_FILLER
    return bool(wa) and bool(wb) and (wa <= wb or wb <= wa)


def company_findings(landlords: list[dict], registry) -> list[Finding]:
    """SPEC §11 #12: a company landlord that is not active on Companies House is flagged."""
    from .registry import Unavailable
    out = []
    for r in landlords:
        number = keys.company_number(r.get("company_number"))
        # a company number is enough to ask the register; only a record that says it is a
        # person is left out (the kind column may be missing or unmapped)
        if not number or r.get("kind") == "person":
            continue
        rec = [f"landlords:{r['id']}"]
        try:
            prof = registry.company(number)
        except Unavailable as e:  # SPEC §7 Registry silent: flag, never guess
            out.append(Finding("registry_silent", rec, [Evidence("registry", f"companies_house:{number}",
                                                                  f"no answer: {e}")],
                               conflicts=[f"Companies House did not answer for {number}"],
                               details={"register": "Companies House"}))
            continue
        if prof is None:
            out.append(Finding("company_not_found", rec, [Evidence("registry", f"companies_house:{number}",
                                                                    "not on the register")],
                               conflicts=[f"company {number} is not on the Companies House register"]))
            continue
        theirs = prof.get("company_name") or ""
        if theirs and r.get("full_name") and not same_company_name(r["full_name"], theirs):
            # decided 2026-11-29: the number names another company. Its status says nothing about ours
            out.append(Finding("company_number_mismatch", rec, [Evidence(
                "registry", f"companies_house:{number}",
                f"register: {number} is {theirs} ({prof.get('company_status') or 'no status'}); "
                f"the export names {r['full_name']}")],
                conflicts=[f"TOP RISK: company number {number} belongs to {theirs} on Companies House, "
                           f"not to {r['full_name']}: the number is wrong, or this is another company"],
                details={"risk": "top", "register_name": theirs, "export_name": r["full_name"]}))
            continue
        status = (prof.get("company_status") or "").lower()
        if status != "active":
            since = prof.get("date_of_cessation")
            out.append(Finding("company_not_active", rec, [Evidence(
                "registry", f"companies_house:{number}",
                f"{prof.get('company_name') or number}: {status or 'unknown'}" + (f" since {since}" if since else ""))],
                conflicts=[f"Companies House says {status or 'no status'}" + (f" since {since}" if since else "")
                           + "; the export treats it as a live landlord"],
                details={"status": status, "since": since}))
    return out


def epc_findings(properties: list[dict], registry, as_of: str | None) -> list[Finding]:
    """SPEC §11 #11: the register's latest EPC for the property has expired by the export date.
    A let home needs a valid EPC, so this is raised as a top risk."""
    from .facts import property_matches
    from .registry import Unavailable
    if as_of is None:
        return []
    out = []
    by_pc: dict = {}
    for p in properties:
        pc = keys.postcode(p.get("postcode"))
        if not pc:
            continue
        if pc not in by_pc:
            try:
                by_pc[pc] = registry.epc(pc)
            except Unavailable as e:
                by_pc[pc] = e
        certs = by_pc[pc]
        rec = [f"properties:{p['id']}"]
        if isinstance(certs, Exception):
            out.append(Finding("registry_silent", rec, [Evidence("registry", f"epc:{pc}", f"no answer: {certs}")],
                               conflicts=[f"the EPC register did not answer for {pc}"],
                               details={"register": "EPC"}))
            continue
        mine = [c for c in certs
                if property_matches(f"{c.get('address1') or ''}, {c.get('address2') or ''}", [p]) == [p["id"]]]
        if not mine:
            continue
        latest = max(mine, key=lambda c: str(c.get("lodgement_date") or ""))
        until = epc_valid_until(latest)
        if until is None or until >= as_of:
            continue
        export_says = p.get("epc_valid_until")
        out.append(Finding("epc_expired", rec, [Evidence(
            "registry", f"epc:{pc}:{latest.get('lodgement_date')}",
            f"register: EPC lodged {latest.get('lodgement_date')}, valid until {until}; "
            f"export says {export_says or 'nothing'}")],
            conflicts=[f"TOP RISK: the register's EPC expired on {until}"
                       + (f", the export says valid until {export_says}" if export_says and export_says >= as_of else "")
                       + ": the home cannot be let without a valid EPC"],
            details={"risk": "top", "register_until": until, "export_until": export_says}))
    return out


def export_date(con, run_id: str) -> str | None:
    """The date the export describes: the last bank statement, else the last ledger entry."""
    (d,) = con.execute("SELECT MAX(statement_date) FROM norm_balances WHERE run_id = ?", (run_id,)).fetchone()
    if d is None:
        (d,) = con.execute("SELECT MAX(entry_date) FROM norm_ledger WHERE run_id = ?", (run_id,)).fetchone()
    return d


# Decisions a note could turn into a flag (text makes the agent more careful, SPEC §7).
NOTE_SENSITIVE = {"duplicate_landlord", "duplicate_property", "unit_variant", "expired_tenancy"}


def unread_documents(con, run_id: str) -> list[tuple[str, str]]:
    """(name, why) of every document the run could not read."""
    return [(v, "no text this tool can read (a scan, a damaged or locked file, or a format it does not read): "
                "a person should open it" if why == "format not read"
             else "the Reader gave no usable answer for this document")
            for v, why in con.execute("SELECT value, source_field FROM parse_problems WHERE run_id = ? "
                                      "AND error = 'document not read' ORDER BY file_id", (run_id,))]


def unread_tables(con, run_id: str) -> list[Finding]:
    """SPEC §8 (added 2026-11-29): a table file the run could not map. Its rows are in nothing
    staged: a portfolio without them must not go to the target unseen. One case per file, for a
    person; the import guard (handover.unread_guard) waits for the decision."""
    out = []
    for name, rows, err in con.execute(
            "SELECT f.name, f.row_count, p.error FROM parse_problems p JOIN raw_files f USING (run_id, file_id) "
            "WHERE p.run_id = ? AND f.kind = 'table' AND p.row_no IS NULL AND p.error LIKE 'file not mapped%' "
            "ORDER BY f.file_id", (run_id,)):
        why = err.split(": ", 1)[1] if ": " in err else "the Mapper gave no usable answer for it"
        how_many = f"{rows} rows" if rows else "no rows could be read"
        out.append(Finding("table_not_read", [f"files:{name}"], [Evidence(
            "row", f"files:{name}", f"{how_many}: {why}")],
            conflicts=[f"{name} was not read ({how_many}: {why}); its records are not in this migration. "
                       "Run it again, or import without it knowingly"],
            details={"rows": rows, "risk": "top"}))
    return out


def columns_not_carried(con, run_id: str) -> list[Finding]:
    """SPEC §6 Columns not carried over (added 2026-11-29): a table file with a filled column that
    no accepted mapping reads (gas safety dates, right to rent, notes...) opens one case for a
    person, so a "migrated" report does not hide lost data. Empty columns are listed, no case.
    Lower risk than table_not_read: it does not block the import (handover.unread_guard)."""
    by_file: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    for name, col, filled, total in con.execute(
            "SELECT f.name, c.source_field, c.filled, c.total FROM columns_not_carried c "
            "JOIN raw_files f USING (run_id, file_id) WHERE c.run_id = ? ORDER BY f.file_id, c.rowid", (run_id,)):
        by_file[name].append((col, filled, total))
    out = []
    for name, cols in by_file.items():
        filled = [(c, n, t) for c, n, t in cols if n]
        if not filled:
            continue
        empty = [c for c, n, _ in cols if not n]
        listed = "; ".join(f"{c}: {n} of {t} rows filled" for c, n, t in filled)
        out.append(Finding("columns_not_carried", [f"files:{name}"], [Evidence("row", f"files:{name}", listed)],
                           conflicts=[f"{len(filled)} filled column(s) of {name} are not carried over: "
                                      f"{', '.join(c for c, _, _ in filled)}; their data is not in this migration"],
                           details={"columns": [{"column": c, "filled": n, "rows": t} for c, n, t in filled],
                                    "empty": empty}))
    return out


MAX_CELL_EVIDENCE = 20   # cells shown per file; the count says how many there were


def instructions_in_cells(con, run_id: str) -> list[Finding]:
    """SPEC §8 Table cells (decided 2026-11-28): every cell and header of every table file is scanned
    for text that reads as an order to the software. Each file with a hit is one case for a person:
    the hits are logged, never followed (CLAUDE.md rule 9), and the import is not blocked."""
    import json
    from .instructions import looks_like_instruction
    out = []
    for file_id, name in con.execute("SELECT file_id, name FROM raw_files WHERE run_id = ? AND kind = 'table' "
                                     "ORDER BY file_id", (run_id,)).fetchall():
        hits: list[tuple[int, str, str, str]] = []
        seen_headers: set[str] = set()
        for row_no, data in con.execute("SELECT row_no, data FROM raw_rows WHERE run_id = ? AND file_id = ? "
                                        "ORDER BY row_no", (run_id, file_id)):
            for col, cell in json.loads(data).items():
                if col not in seen_headers:
                    seen_headers.add(col)
                    if m := looks_like_instruction(col):
                        hits.append((0, col, col, m))
                if isinstance(cell, str) and (m := looks_like_instruction(cell)):
                    hits.append((row_no, col, cell, m))
        if not hits:
            continue
        cols = sorted({c for _, c, _, _ in hits})
        out.append(Finding("instruction_in_cell", [f"files:{name}"], [
            Evidence("row", f"files:{name}:row {r}" if r else f"files:{name}:header",
                     f"{col}: {' '.join(cell.split())[:200]!r} (reads as an instruction: {m!r}); logged, not followed")
            for r, col, cell, m in hits[:MAX_CELL_EVIDENCE]],
            conflicts=[f"{len(hits)} cell(s) of {name} read as an instruction to the software ({', '.join(cols)}); "
                       "logged and not followed. A person should look at who wrote them"],
            details={"cells": len(hits), "columns": cols}))
    return out


def careful_without(findings: list[Finding], unread: list[tuple[str, str]]) -> list[Finding]:
    """When a document could not be read, the caution it might have added is missing: every
    decision a note could change goes to a person, with the reason; and the unread document is
    a case of its own, so a person reads it."""
    if not unread:
        return findings
    why = "not read: " + ", ".join(n for n, _ in unread) + "; a note there could change this decision"
    for f in findings:
        if f.case_type in NOTE_SENSITIVE:
            f.details.setdefault("needs_person", []).append(why)
    return findings + [Finding("document_not_read", [f"documents:{name}"], [
        Evidence("row", f"documents:{name}", reason)],
        conflicts=[f"{name} was not read ({reason}); decisions a note could change were sent for review"])
        for name, reason in unread]


def run(con, run_id: str, registry=None) -> list[Finding]:
    """All checks built so far, in a fixed order."""
    landlords = [dict(r) for r in con.execute(
        "SELECT * FROM norm_landlords WHERE run_id = ? ORDER BY id", (run_id,))]
    properties = [dict(r) for r in con.execute(
        "SELECT * FROM norm_properties WHERE run_id = ? ORDER BY id", (run_id,))]
    tenancies = [dict(r) for r in con.execute(
        "SELECT * FROM norm_tenancies WHERE run_id = ? ORDER BY id", (run_id,))]
    tenants = [dict(r) for r in con.execute(
        "SELECT * FROM norm_tenants WHERE run_id = ? ORDER BY id", (run_id,))]
    ledger = [dict(r) for r in con.execute(
        "SELECT * FROM norm_ledger WHERE run_id = ? ORDER BY id", (run_id,))]
    deposits = [dict(r) for r in con.execute(
        "SELECT * FROM norm_deposits WHERE run_id = ? ORDER BY id", (run_id,))]
    report = [dict(r) for r in con.execute(
        "SELECT * FROM norm_client_balances WHERE run_id = ? ORDER BY id", (run_id,))]
    from . import our_data
    from .facts import linked_facts
    facts = linked_facts(con, run_id)
    dupes = duplicate_landlords(landlords)
    return careful_without(dupes + similar_landlords(landlords, dupes, facts)
            + duplicate_properties(properties, tenancies, same_landlord_groups(dupes))
            + unit_variants(properties, tenancies, facts)
            + joint_tenants(tenants)
            + expired_tenancies(tenancies, ledger, export_date(con, run_id), facts)
            + deposit_mismatches(tenancies, deposits, ledger, facts)
            + client_money(ledger, report, export_date(con, run_id))
            + unprotected_deposits(deposits, tenancies, ledger, by_scheme=not con.execute(
                "SELECT 1 FROM field_map WHERE run_id = ? AND target_table = 'deposits' AND target_field = 'registration_no' "
                "AND status = 'accepted'", (run_id,)).fetchone())
            + (company_findings(landlords, registry) + epc_findings(properties, registry, export_date(con, run_id))
               if registry is not None else [])
            + our_data.findings(landlords, tenants, properties, our_data.load_snapshot(con, run_id),
                                export_date(con, run_id))   # SPEC §9 Our existing data
            + unread_tables(con, run_id)    # SPEC §8: a table file not read blocks the import
            + columns_not_carried(con, run_id)    # SPEC §6: columns not carried over, for a person
            + instructions_in_cells(con, run_id),  # SPEC §8: instruction-like text in a cell, logged
            unread_documents(con, run_id))
