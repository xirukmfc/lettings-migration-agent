"""Matching the export against our existing data. SPEC §9 Our existing data.

Phase 3 (Checks): plain functions, no LLM (CLAUDE.md rule 14). Our data may hold hundreds of
thousands of records, so it is never read whole: the run collects the lookup keys of the
export's records (keys.OUR_KEYS: canonical email, phone, bank, company number, name, address),
asks the target only for records holding one of them (POST /ours/lookup, read-only, in
batches), and keeps what came back in `our_snapshot`. Every incoming landlord, tenant and
property is compared with that.

  in_ours            one of ours shares a strong key        -> link to our ID (rule applies)
  differs_from_ours  linked, but a filled field differs      -> flag, with where the truth likely is
  ours_duplicate     a strong key hits two or more of ours   -> flag: our own data has a duplicate
  maybe_in_ours      same name and postcode, no strong key   -> flag, a person decides
"""

import json
import re

from . import keys
from .checks import Evidence, Finding

TABLES = ("landlords", "tenants", "properties")
# SPEC §7 Merge strong keys, per table: (incoming field, our field, canonical form)
STRONG = {
    "landlords": [("email", "email", keys.email), ("phone", "phone", keys.phone),
                  ("bank_key", "bank", keys.bank_key), ("company_number", "company_number", keys.company_number)],
    "tenants": [("email", "email", keys.email), ("phone", "phone", keys.phone)],
}
# Fields compared after a link: (incoming field, our field, canonical form for "only the format differs")
COMPARED = {
    "landlords": [("full_name", "full_name", "name"), ("email", "email", keys.email), ("phone", "phone", keys.phone),
                  ("postcode", "postcode", keys.postcode), ("bank_key", "bank", keys.bank_key)],
    "tenants": [("full_name", "full_name", "name"), ("email", "email", keys.email), ("phone", "phone", keys.phone)],
    "properties": [("street", "street", keys.street), ("town", "town", keys.street)],
}
TOP_RISK = {"bank_key"}            # SPEC §9 Conflicts: a changed bank account is the classic fraud route
BATCH = 500                        # values per lookup call (the target's limit)
INCOMING = {"landlords": {"email": "email", "phone": "phone", "bank_key": "bank_key",
                          "company_number": "company_number", "name": "full_name"},
            "tenants": {"email": "email", "phone": "phone"},
            "properties": {"address": None}}   # our key type -> incoming field (None: the whole record)


# --- reading our data ---------------------------------------------------------------------

def lookup(target):
    """The read-only lookup the Identity agent's find_in_ours uses (SPEC §9 Access)."""
    return lambda table, ask: target.send("POST", "/ours/lookup", {"table": table, "keys": ask})


def wanted_keys(con, run_id: str) -> dict[str, dict[str, list[str]]]:
    """The lookup keys of the export's records: {table: {key type: [canonical values]}}."""
    out: dict[str, dict[str, set[str]]] = {}
    for table, fields in INCOMING.items():
        for r in con.execute(f"SELECT * FROM norm_{table} WHERE run_id = ?", (run_id,)):
            r = dict(r)
            for kind, fld in fields.items():
                _, fn = keys.OUR_KEYS[table][kind]
                v = fn(r) if fld is None else fn(r.get(fld) if r.get(fld) is None else str(r.get(fld)))
                if v:
                    out.setdefault(table, {}).setdefault(kind, set()).add(v)
    return {t: {k: sorted(v) for k, v in ks.items()} for t, ks in out.items()}


def read_snapshot(target, wanted: dict[str, dict[str, list[str]]]) -> dict[str, list[dict]]:
    """Only our records that hold one of the wanted keys: {table: [record with id, version,
    updated_at]}. Lookups only (read-only); the checks never write to our data, and never see
    the rest of it. The number of calls grows with the export, not with our data."""
    out: dict[str, dict[str, dict]] = {t: {} for t in TABLES}
    for table, by_kind in wanted.items():
        flat = [(k, v) for k, vs in by_kind.items() for v in vs]
        for i in range(0, len(flat), BATCH):
            ask: dict[str, list[str]] = {}
            for k, v in flat[i:i + BATCH]:
                ask.setdefault(k, []).append(v)
            status, body = target.send("POST", "/ours/lookup", {"table": table, "keys": ask})
            if status != 200:
                raise RuntimeError(f"could not look up our {table}: HTTP {status} {body.get('error', '')}")
            for r in body.get("records", []):
                out[table][r["id"]] = r
    return {t: [recs[i] for i in sorted(recs)] for t, recs in out.items()}


def save_snapshot(con, run_id: str, snap: dict[str, list[dict]]) -> int:
    """Phase 3 writes the snapshot once; it is read-only after load (SPEC §4 raw layer rule)."""
    rows = [(run_id, t, r["id"], json.dumps(r, ensure_ascii=False), int(r["version"]), str(r["updated_at"]))
            for t, recs in snap.items() for r in recs]
    con.executemany("INSERT INTO our_snapshot (run_id, table_name, our_id, data, version, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)", rows)
    return len(rows)


def load_snapshot(con, run_id: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {t: [] for t in TABLES}
    for t, data in con.execute("SELECT table_name, data FROM our_snapshot WHERE run_id = ? ORDER BY table_name, our_id",
                               (run_id,)):
        out.setdefault(t, []).append(json.loads(data))
    return out


# --- comparing ----------------------------------------------------------------------------

name_key = keys.name


def _canon(fn, v):
    if fn == "name":
        return name_key(v)
    if isinstance(v, str):
        v = v.strip()
    return fn(v) if v not in (None, "") else None


def mask(field: str, v) -> str:
    """Bank details are shown by their last four digits only."""
    if v in (None, ""):
        return "empty"
    if field in ("bank_key", "bank"):
        d = re.sub(r"\D", "", str(v))
        return f"…{d[-4:]}" if d else "empty"
    return repr(v)


def compare(table: str, theirs: dict, ours: dict, as_of: str | None) -> tuple[list[str], list[dict]]:
    """Field by field after a link (SPEC §9 Conflicts). Returns (fields ours lacks and theirs has,
    conflicts). A conflict says where the truth likely is and why; it never decides."""
    fill, conflicts = [], []
    for f_in, f_our, fn in COMPARED.get(table, []):
        a, b = _canon(fn, theirs.get(f_in)), _canon(fn, ours.get(f_our))
        if a is None or a == b:
            continue              # theirs empty, or only the format differs
        if b is None:
            fill.append(f_our)    # ours is empty: filled at import
            continue
        c = {"field": f_our, "ours": ours.get(f_our), "theirs": theirs.get(f_in),
             "ours_date": ours.get("updated_at"), "theirs_date": as_of}
        if f_in in TOP_RISK:
            c["kind"] = "top_risk"
            c["advice"] = "bank details differ: confirm with the client before any payment; never applied"
        elif table == "landlords" and f_in == "full_name" and (theirs.get("kind") or ours.get("kind")) == "company":
            c["kind"] = "register"
            c["advice"] = "a company name: check Companies House and keep the name it holds"
        elif as_of and c["ours_date"] and as_of > str(c["ours_date"]):
            c["kind"] = "newer"
            c["advice"] = f"the export ({as_of}) is newer than ours ({c['ours_date']}): its value is likely current"
        else:
            c["kind"] = "newer"
            c["advice"] = f"ours ({c['ours_date']}) is not older than the export ({as_of}): ours is likely current"
        conflicts.append(c)
    return fill, conflicts


def _strong_hits(table: str, rec: dict, index: dict) -> tuple[set[str], list[str]]:
    """Our IDs that share a strong key with `rec`, and which keys matched."""
    ids, by = set(), []
    for f_in, _, fn in STRONG.get(table, []):
        v = _canon(fn, rec.get(f_in))
        if v and (f_in, v) in index:
            ids |= index[(f_in, v)]
            by.append(f_in)
    return ids, by


def _index(table: str, ours: list[dict]) -> dict:
    idx: dict[tuple[str, str], set[str]] = {}
    for r in ours:
        for f_in, f_our, fn in STRONG.get(table, []):
            v = _canon(fn, r.get(f_our))
            if v:
                idx.setdefault((f_in, v), set()).add(r["id"])
    return idx


def findings(landlords: list[dict], tenants: list[dict], properties: list[dict],
             snap: dict[str, list[dict]], as_of: str | None) -> list[Finding]:
    """SPEC §9 Our existing data, phase 3. One finding per incoming record that touches ours."""
    out: list[Finding] = []
    linked: dict[str, str] = {}   # incoming landlord id -> our id, for re-pointed properties
    for table, recs in (("landlords", landlords), ("tenants", tenants)):
        ours = {r["id"]: r for r in snap.get(table, [])}
        idx = _index(table, list(ours.values()))
        for rec in recs:
            ref = f"{table}:{rec['id']}"
            ids, by = _strong_hits(table, rec, idx)
            if len(ids) > 1:
                out.append(Finding("ours_duplicate", [ref], [Evidence("row", f"ours:{table}:{i}", _brief(ours[i]))
                                                            for i in sorted(ids)],
                                   strong_keys=by, conflicts=[f"{', '.join(by)} match {len(ids)} of our records: "
                                                              + ", ".join(sorted(ids))],
                                   details={"our_ids": sorted(ids)}))
            elif ids:
                (oid,) = ids
                out += _linked(table, rec, ours[oid], by, as_of)
                if table == "landlords":
                    linked[rec["id"]] = oid
            elif table == "landlords":
                out += _maybe(rec, list(ours.values()))
    out += _properties(properties, snap.get("properties", []), linked, as_of)
    return out


def _brief(r: dict) -> str:
    return ", ".join(f"{k} {mask(k, v)}" for k, v in r.items()
                     if k in ("full_name", "email", "phone", "postcode", "bank", "updated_at") and v)


def _linked(table: str, rec: dict, our: dict, by: list[str], as_of: str | None) -> list[Finding]:
    ref, oref = f"{table}:{rec['id']}", f"ours:{table}:{our['id']}"
    fill, conflicts = compare(table, rec, our, as_of)
    link = Finding("in_ours", [ref], [Evidence("row", oref, f"same {', '.join(by)} as our {our['id']} "
                                                             f"(version {our['version']}, {our['updated_at']})")],
                   strong_keys=by, details={"our_id": our["id"], "version": our["version"], "matched_by": by,
                                            "fill": fill})
    if not conflicts:
        return [link]
    differs = Finding("differs_from_ours", [ref],
                      [Evidence("row", oref, f"{c['field']}: ours {mask(c['field'], c['ours'])} ({c['ours_date']}), "
                                             f"export {mask(c['field'], c['theirs'])} ({c['theirs_date']}); "
                                             f"{c['advice']}") for c in conflicts],
                      strong_keys=by,
                      conflicts=[("TOP RISK: " if c["kind"] == "top_risk" else "") + f"{c['field']} differs from our "
                                 f"{our['id']}: {c['advice']}" for c in conflicts],
                      details={"our_id": our["id"], "conflicts": [c | {"ours": mask(c["field"], c["ours"]),
                                                                       "theirs": mask(c["field"], c["theirs"])}
                                                                  if c["kind"] == "top_risk" else c
                                                                  for c in conflicts]})
    return [link, differs]


def _maybe(rec: dict, ours: list[dict]) -> list[Finding]:
    """Same name, same postcode (or one missing), no strong key: maybe the same client."""
    n, pc = name_key(rec.get("full_name")), keys.postcode(rec.get("postcode"))
    if not n:
        return []
    hits = [r for r in ours if name_key(r.get("full_name")) == n
            and (not pc or not keys.postcode(r.get("postcode")) or keys.postcode(r.get("postcode")) == pc)]
    if not hits:
        return []
    doubt = (f"same name{' and postcode' if pc else ''} as our " + ", ".join(r["id"] for r in hits)
             + ", but no strong key in common")
    # SPEC §9: the agent may recommend; whatever it proposes, a person decides (needs_person)
    return [Finding("maybe_in_ours", [f"landlords:{rec['id']}"],
                    [Evidence("row", f"ours:landlords:{r['id']}", _brief(r)) for r in hits],
                    conflicts=[doubt], details={"our_ids": [r["id"] for r in hits], "needs_person": [doubt]})]


def _properties(props: list[dict], ours: list[dict], linked: dict[str, str], as_of: str | None) -> list[Finding]:
    """Properties match on the full address with its unit (SPEC §11 #3 'address')."""
    by_addr: dict[tuple, list[dict]] = {}
    for r in ours:
        a = keys.address(r)
        if a:
            by_addr.setdefault(a, []).append(r)
    out = []
    for p in props:
        a = keys.address(p)
        hits = by_addr.get(a, []) if a else []
        ref = f"properties:{p['id']}"
        if len(hits) > 1:
            out.append(Finding("ours_duplicate", [ref], [Evidence("row", f"ours:properties:{r['id']}", r["id"])
                                                        for r in hits],
                               strong_keys=["address"],
                               conflicts=[f"address matches {len(hits)} of our properties: "
                                          + ", ".join(r["id"] for r in hits)],
                               details={"our_ids": [r["id"] for r in hits]}))
        elif hits:
            our = hits[0]
            fs = _linked("properties", p, our, ["address"], as_of)
            owner = linked.get(p.get("landlord_id") or "")
            if owner and our.get("landlord_id") and owner != our["landlord_id"]:
                c = (f"owner differs: the export's landlord is our {owner}, our property belongs to "
                     f"{our['landlord_id']}; a person checks the sale or transfer")
                if len(fs) == 1:
                    fs.append(Finding("differs_from_ours", [ref], [Evidence("row", f"ours:properties:{our['id']}", c)],
                                      strong_keys=["address"], conflicts=[c], details={"our_id": our["id"]}))
                else:
                    fs[1].conflicts.append(c)
            out += fs
    return out
