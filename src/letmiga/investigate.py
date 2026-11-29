"""Phase 4, Investigation. SPEC §3: one case at a time, writes proposals.

Until the Identity agent exists, `rules_identity` stands in for it: it answers
in the SPEC §6 Identity format, from the check's own evidence only. The
orchestrator writes the proposal; the decision is made later by `rules`.
"""

from .checks import Finding


def choose_survivor(records: list[str], links: dict[str, int]) -> str:
    """The record more of the export points at survives; tie -> the first ref.
    Keeps the number of re-pointed links small."""
    return sorted(records, key=lambda r: (-links.get(r, 0), r))[0]


def rules_identity(f: Finding, links: dict[str, int]) -> dict:
    """Stand-in for the Identity agent (SPEC §6 Identity response)."""
    if f.case_type == "in_ours":  # SPEC §9 Our existing data: a strong key ties it to one of ours
        return {
            "action": "link",
            "records": f.records,
            "survivor": f.details["our_id"],
            "changes": [],
            "rationale": f"same {', '.join(f.strong_keys)} as our {f.details['our_id']}",
            "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "for"} for e in f.evidence],
            "confidence": "high",
            "missing": None,
        }
    if f.case_type in ("company_not_active", "company_not_found", "company_number_mismatch", "epc_expired", "registry_silent",
                       "negative_client_balance", "client_balance_mismatch", "unprotected_deposit",
                       "document_not_read", "table_not_read", "columns_not_carried", "instruction_in_cell", "differs_from_ours",
                       "ours_duplicate",
                       "maybe_in_ours"):
        # a register fact the export cannot settle: a person decides (SPEC §11 #11, #12; §7 Registry silent)
        return {
            "action": "flag",
            "records": f.records,
            "survivor": None,
            "changes": [],
            "rationale": "; ".join(f.conflicts),
            "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "for"} for e in f.evidence],
            "confidence": "high",
            "missing": None,
        }
    if f.case_type == "deposit_mismatch":
        src, agreed = f.details["sources"], f.details["agreed"]
        tenancy = f.records[0]
        said = ", ".join(f"{k} {v}p" for k, v in src.items())
        if agreed is not None and src.get("tenancy") not in (None, agreed):
            changes = [{"field": "deposit_amount", "from": src["tenancy"], "to": agreed}]
            why = f"deposit held is {agreed}p per " + " and ".join(k for k, v in src.items() if v == agreed) \
                  + f"; the tenancy says {src['tenancy']}p ({said})"
            if f.details.get("notes"):  # SPEC §11 #7: still flagged; the note goes with the reason
                why += "; note: " + "; ".join(f.details["notes"])
        else:
            changes, why = [], f"deposit amounts disagree and no two sources agree ({said})"
        return {
            "action": "set_field" if changes else "flag",
            "records": [tenancy],
            "survivor": None,
            "changes": changes,
            "rationale": why,
            "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "for"} for e in f.evidence],
            "confidence": "high" if changes else "low",
            "missing": None if changes else "which deposit amount is right",
        }
    if f.case_type == "expired_tenancy":
        d = f.details
        if d["paid_after_end"]:
            changes, why = [], (f"end date {d['end_date']} has passed, but {len(d['paid_after_end'])} payments "
                                f"came after it: the tenant stayed on, status left as {d['status']!r}")
        else:
            changes = [{"field": "status", "from": d["status"], "to": "ended"}]
            why = f"end date {d['end_date']} has passed and no money came in after it"
        return {
            "action": "set_field",
            "records": f.records,
            "survivor": None,
            "changes": changes,
            "rationale": why,
            "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "for"} for e in f.evidence],
            "confidence": "high",
            "missing": None,
        }
    if f.case_type == "joint_tenant_cell":
        names = f.details["names"]
        return {
            "action": "split",
            "records": f.records,
            "survivor": None,
            "changes": [{"field": "full_name", "into": names}],
            "rationale": f"name cell holds {len(names)} people: " + "; ".join(names),
            "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "for"} for e in f.evidence],
            "confidence": "low" if f.conflicts else "high",
            "missing": None,
        }
    if f.case_type == "unit_variant" and f.details.get("merge_basis"):
        # SPEC §7 Note and data: the empty unit is the mistaken second entry
        return {
            "action": "merge",
            "records": f.records,
            "survivor": f.details["survivor"],
            "changes": [],
            "rationale": f.details["merge_basis"],
            "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "for"} for e in f.evidence],
            "confidence": "high",
            "missing": None,
        }
    if f.case_type == "unit_variant":
        # both units let -> two flats; a unit never let may be a second entry of the other
        flag = bool(f.conflicts)
        return {
            "action": "flag" if flag else "keep_separate",
            "records": f.records,
            "survivor": None,
            "changes": [],
            "rationale": ("; ".join(f.conflicts) + ": may be the same flat entered twice, nothing in the "
                          "export shows which") if flag else "both units have tenancies: two flats",
            "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "for" if flag else "against"}
                         for e in f.evidence],
            "confidence": "medium" if flag else "high",
            "missing": "which of the two units is real" if flag else None,
        }
    if f.case_type == "similar_landlords":
        return {
            "action": "keep_separate",
            "records": f.records,
            "survivor": None,
            "changes": [],
            "rationale": "same surname and postcode, but no strong key shared"
                         + (("; " + "; ".join(f.conflicts)) if f.conflicts else ""),
            "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "against"} for e in f.evidence],
            "confidence": "high",
            "missing": None,
        }
    return {
        "action": "merge",
        "records": f.records,
        "survivor": choose_survivor(f.records, links),
        "changes": [],
        "rationale": "shared strong keys: " + ", ".join(f.strong_keys)
                     + (("; against: " + "; ".join(f.conflicts)) if f.conflicts else ""),
        "evidence": [{"kind": e.kind, "ref": e.ref, "supports": "for"} for e in f.evidence],
        "confidence": "high" if not f.conflicts else "low",
        "missing": None,
    }
