"""Matching the export against our existing data. SPEC §9 Our existing data.

Phase 3 (Checks): plain functions, no LLM (CLAUDE.md rule 14). The snapshot of our data is
read from the target once per run (read-only) and kept in `our_snapshot`; every incoming
landlord, tenant and property is compared with it.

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
COMPANY_SUFFIX = {"limited": "ltd", "&": "and", "co": "company"}


# --- reading our data ---------------------------------------------------------------------

def read_snapshot(target) -> dict[str, list[dict]]:
    """Our data as the target holds it now: {table: [record with id, version, updated_at]}.
    GET only: the checks never write to our data."""
    out = {}
    for t in TABLES:
        status, body = target.send("GET", f"/ours?table={t}", None)
        if status != 200:
            raise RuntimeError(f"could not read our {t}: HTTP {status} {body.get('error', '')}")
        out[t] = body.get("records", [])
    return out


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

def name_key(v: str | None) -> str | None:
    """Names compare by their words, case and punctuation aside; 'Ltd' and 'Limited' are one."""
    w = [COMPANY_SUFFIX.get(x, x) for x in re.findall(r"[a-z0-9&]+", (v or "").lower())]
    return " ".join(w) or None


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
    return [Finding("maybe_in_ours", [f"landlords:{rec['id']}"],
                    [Evidence("row", f"ours:landlords:{r['id']}", _brief(r)) for r in hits],
                    conflicts=[f"same name{' and postcode' if pc else ''} as our "
                               + ", ".join(r["id"] for r in hits) + ", but no strong key in common"],
                    details={"our_ids": [r["id"] for r in hits]})]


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
