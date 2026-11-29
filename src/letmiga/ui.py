"""The run screen. SPEC §13: one page, no frontend framework; it only shows what is in the
database. SPEC §8 live monitoring: phase, open and closed cases, tool calls, decisions,
tokens and cost so far; the Stop button is the kill switch.

  uv run letmiga ui        then open http://127.0.0.1:8700

Read requests open the database read-only. The actions (kill switch, revert, import) need a
custom header, so another web page cannot fire them from a browser. Bound to 127.0.0.1.
"""

import getpass
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

from . import schema, staging
from .killswitch import KillSwitch

PAGE = Path(__file__).parent / "ui_page.html"
ACTION_HEADER = "X-Letmiga-Action"
PHASES = ["intake", "parse", "reading documents", "checks", "the money gate", "decisions", "staging", "handover"]


def read_only(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def rows(con, sql: str, args=()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, args)]


def one(con, sql: str, args=()) -> dict | None:
    r = con.execute(sql, args).fetchone()
    return dict(r) if r else None


# --- what the page asks for -------------------------------------------------------------

def runs(con) -> list[dict]:
    """Every run with what the runs list shows: its state, import, what waits for a person, cost."""
    out = rows(con, "SELECT r.run_id, r.source_folder, r.started_at, r.status, r.phase, r.stop_reason, "
                    "h.status AS import_status, h.tasks_sent, "
                    "(SELECT COUNT(*) FROM cases c WHERE c.run_id = r.run_id AND c.status = 'flagged') AS needs_review, "
                    "(SELECT COALESCE(SUM(cost_nanos), 0) FROM llm_calls l WHERE l.run_id = r.run_id) AS cost_nanos "
                    "FROM runs r LEFT JOIN handovers h ON h.run_id = r.run_id ORDER BY r.run_id DESC")
    for r in out:
        r["handover"] = {"status": r.pop("import_status"), "tasks_sent": r.pop("tasks_sent")} \
            if r.get("import_status") else None
        if r["status"] == "done":
            r |= _review_counts(con, r["run_id"])
    return out


MONEY_CASES = ("negative_client_balance", "client_balance_mismatch", "deposit_mismatch", "unprotected_deposit")


def _who(con, run_id: str, ref: str) -> str:
    table, rid = ref.split(":", 1)
    if table in ("landlords", "client_balances"):
        r = one(con, "SELECT full_name FROM norm_landlords WHERE run_id = ? AND id = ?", (run_id, rid))
        return f"{r['full_name']} ({rid})" if r else rid
    return f"{ {'tenancies': 'tenancy', 'deposits': 'deposit'}.get(table, table)} {rid}"


def money_cases(con, run_id: str) -> list[dict]:
    """One row per client money case: who it is about, the amounts its evidence names, and a
    person's decision on it (SPEC §13 To review)."""
    import re
    from .review import decisions
    decided = decisions(con, run_id)
    out = []
    for c in rows(con, f"SELECT case_id, case_type, status FROM cases WHERE run_id = ? AND case_type IN "
                       f"({', '.join('?' * len(MONEY_CASES))}) ORDER BY case_id", (run_id, *MONEY_CASES)):
        ev = rows(con, "SELECT ref, summary FROM evidence WHERE run_id = ? AND case_id = ? ORDER BY evidence_id",
                  (run_id, c["case_id"]))
        figures = []
        for e in ev:
            m = re.match(r"\s*([^\d-]*?)\s*(-?\d+)p\b", e["summary"] or "")
            if m:
                figures.append({"label": m.group(1).strip(" :,") or "amount", "pence": int(m.group(2))})
        note = (ev[0]["summary"] or "").split(",")[-1].strip() if ev else None   # e.g. "no registration number"
        out.append(c | {"who": _who(con, run_id, ev[0]["ref"]) if ev else "", "figures": figures,
                        "decision": decided.get(c["case_id"]),
                        "note": note if c["case_type"] == "unprotected_deposit" else None})
    return out


def flagged_clients(con, run_id: str, three: dict | None) -> dict:
    """SPEC §7 Client balance / Three-way: for each landlord the money check names, who it is and
    the figures behind it, so the screen can say it in words."""
    if not three:
        return {}
    from .checks import client_ledgers
    ids = sorted(set(three.get("negative_clients", [])) | set(three.get("report_differs", [])))
    if not ids:
        return {}
    ledger = rows(con, "SELECT entry_date, tenancy_id, landlord_id, entry_type, amount, description FROM norm_ledger "
                       "WHERE run_id = ?", (run_id,))
    held, _, _ = client_ledgers(ledger, three.get("as_of"))
    report = dict(con.execute("SELECT client_id, balance FROM norm_client_balances WHERE run_id = ?", (run_id,)).fetchall())
    out = {}
    for i in ids:
        r = one(con, "SELECT full_name FROM norm_landlords WHERE run_id = ? AND id = ?", (run_id, i))
        out[i] = {"name": r["full_name"] if r else None, "ledger_pence": held.get(i), "report_pence": report.get(i)}
    return out


def run_state(con, run_id: str) -> dict | None:
    run = one(con, "SELECT * FROM runs WHERE run_id = ?", (run_id,))
    if run is None:
        return None
    files = rows(con, "SELECT file_id, name, kind, row_count FROM raw_files WHERE run_id = ? ORDER BY file_id",
                 (run_id,))
    cases = dict(con.execute("SELECT status, COUNT(*) FROM cases WHERE run_id = ? GROUP BY 1", (run_id,)).fetchall())
    calls = rows(con, "SELECT call_id, role, provider, model, steps, prompt_tokens, completion_tokens, cost_nanos, "
                      "ok, error, tool_calls, trace FROM llm_calls WHERE run_id = ? ORDER BY call_id", (run_id,))
    for c in calls:
        c["tool_calls"] = json.loads(c["tool_calls"] or "[]")
    gate = one(con, "SELECT * FROM money_gate WHERE run_id = ?", (run_id,))
    if gate:
        gate["details"] = json.loads(gate["details"])
        gate["clients"] = flagged_clients(con, run_id, gate["details"].get("three_way"))
    staged = {}
    for t in schema.TABLES:
        for status, n in con.execute(f"SELECT review_status, COUNT(*) FROM stg_{t} WHERE run_id = ? GROUP BY 1",
                                     (run_id,)):
            staged.setdefault(t, {})[status] = n
    conservation = None
    if staged:
        c = staging.conservation(con, run_id)
        conservation = {"in": c.records_in, "moved": c.moved, "merged": c.merged, "flagged": c.flagged,
                        "rejected": c.rejected, "ok": c.ok}
    facts = one(con, "SELECT SUM(is_instruction = 0) AS facts, SUM(is_instruction = 1) AS attempts, "
                     "SUM(status = 'current' AND is_instruction = 0) AS linked FROM facts WHERE run_id = ?",
                (run_id,))
    attempts = rows(con, "SELECT x.claim_text AS asks, x.quote, f.name AS file FROM facts x JOIN raw_files f "
                         "ON f.run_id = x.run_id AND f.file_id = x.source_file WHERE x.run_id = ? AND x.is_instruction = 1 "
                         "ORDER BY x.fact_id", (run_id,))
    return {
        "run": run, "phases": PHASES, "files": files, "cases": cases,
        "decisions": dict(con.execute("SELECT op, COUNT(*) FROM journal WHERE run_id = ? GROUP BY 1",
                                      (run_id,)).fetchall()),
        "calls": calls,
        "cost_nanos": sum(c["cost_nanos"] for c in calls),
        "tokens": sum(c["prompt_tokens"] + c["completion_tokens"] for c in calls),
        "gate": gate, "staged": staged, "conservation": conservation,
        "handover": one(con, "SELECT * FROM handovers WHERE run_id = ?", (run_id,)),
        "facts": facts, "attempts": attempts,
        "verification": _verification(con, run_id),
        **_review_counts(con, run_id),
    }


def review_items(con, run_id: str) -> list[dict]:
    from . import review
    return review.items(con, run_id)


def _review_counts(con, run_id: str) -> dict:
    """SPEC §13 To review: what waits, what is held, what was decided but not imported yet."""
    from . import review
    waiting, held = review.counts(con, run_id)
    (pending,) = con.execute("SELECT COUNT(*) FROM review_decisions WHERE run_id = ? AND imported_at IS NULL "
                             "AND choice != 'hold'", (run_id,)).fetchone()
    return {"review_count": waiting, "review_held": held, "review_pending": pending}


def review_questions(con, run_id: str) -> list[dict]:
    """The To review list with, for each item, the question and its fixed choices (SPEC §13)."""
    from . import review
    out = []
    for it in review_items(con, run_id):
        try:
            q = review.question(con, run_id, it["key"])
        except Exception as e:  # an item the choices cannot be built for still shows, with why
            q = {"ask": f"cannot offer choices: {e}", "choices": []}
        out.append(it | q)
    return out


def _verification(con, run_id: str) -> dict | None:
    v = one(con, "SELECT * FROM verifications WHERE run_id = ?", (run_id,))
    if v:
        for k in ("checked", "issues", "reverted"):
            v[k] = json.loads(v[k])
    return v


def case_list(con, run_id: str) -> list[dict]:
    out = rows(con, """SELECT c.case_id, c.case_type, c.status,
                              p.agent, p.model, p.action, p.rule_applied, p.outcome
                       FROM cases c LEFT JOIN proposals p ON p.run_id = c.run_id AND p.case_id = c.case_id
                       WHERE c.run_id = ? ORDER BY c.case_id""", (run_id,))
    recs: dict[str, list[str]] = {}
    for cid, t, rid in con.execute("SELECT case_id, table_name, record_id FROM case_records WHERE run_id = ? "
                                   "ORDER BY case_id, table_name, record_id", (run_id,)):
        recs.setdefault(cid, []).append(f"{t}:{rid}")
    for c in out:
        c["records"] = recs.get(c["case_id"], [])
    return out


def record_view(con, run_id: str, table: str, rid: str) -> dict:
    """Before (as exported, normalised) and after (as staged), side by side."""
    fields = ["id"] + [f for f in schema.TABLES[table] if f != "id"]
    before = one(con, f"SELECT {', '.join(fields)}, source_file, source_row FROM norm_{table} "
                      f"WHERE run_id = ? AND id = ?", (run_id, rid))
    after = one(con, f"SELECT {', '.join(fields)}, review_status, review_reason FROM stg_{table} "
                     f"WHERE run_id = ? AND id = ?", (run_id, rid))
    mapped = one(con, "SELECT target_id FROM id_map WHERE run_id = ? AND source_table = ? AND source_id = ?",
                 (run_id, table, rid))
    source = None
    if before:
        f = one(con, "SELECT name FROM raw_files WHERE run_id = ? AND file_id = ?", (run_id, before["source_file"]))
        source = f"{f['name'] if f else before['source_file']}, row {before['source_row']}"
    return {"ref": f"{table}:{rid}", "fields": fields, "types": schema.TABLES[table], "before": before, "after": after,
            "target_id": mapped["target_id"] if mapped else None, "source": source}


def case_detail(con, run_id: str, case_id: str) -> dict | None:
    case = one(con, "SELECT * FROM cases WHERE run_id = ? AND case_id = ?", (run_id, case_id))
    if case is None:
        return None
    records = [record_view(con, run_id, t, rid) for t, rid in con.execute(
        "SELECT table_name, record_id FROM case_records WHERE run_id = ? AND case_id = ? ORDER BY table_name, record_id",
        (run_id, case_id)) if t in schema.TABLES]
    evidence = rows(con, "SELECT evidence_id, kind, ref, summary FROM evidence WHERE run_id = ? AND case_id = ? "
                         "ORDER BY evidence_id", (run_id, case_id))
    for e in evidence:  # a fact's source: which document, which words
        if e["kind"] == "fact":
            fid = e["ref"].split(":", 1)[1]
            f = one(con, "SELECT x.quote, r.name FROM facts x JOIN raw_files r ON r.run_id = x.run_id "
                         "AND r.file_id = x.source_file WHERE x.run_id = ? AND x.fact_id = ?", (run_id, fid))
            if f:
                e["source"] = f"{f['name']}: “{f['quote']}”"
    proposals = rows(con, "SELECT * FROM proposals WHERE run_id = ? AND case_id = ? ORDER BY proposal_id",
                     (run_id, case_id))
    for p in proposals:
        p["payload"] = json.loads(p["payload"] or "{}")
    changes = rows(con, "SELECT change_id, op, target_table, target_id, field, old_value, new_value, decided_by, rule, at "
                        "FROM journal WHERE run_id = ? AND case_id = ? ORDER BY change_id", (run_id, case_id))
    return {"case": case, "records": records, "evidence": evidence, "proposals": proposals, "changes": changes}


def overview(con, run_id: str) -> dict:
    """Before and after, for the overview: what the checks found, and where every record went."""
    found = dict(con.execute("SELECT case_type, COUNT(*) FROM cases WHERE run_id = ? GROUP BY 1 ORDER BY 2 DESC",
                             (run_id,)).fetchall())
    exported = {t: con.execute(f"SELECT COUNT(*) FROM norm_{t} WHERE run_id = ?", (run_id,)).fetchone()[0]
                for t in schema.TABLES}
    out = {"found": found, "exported": exported, "tables": {}}
    # SPEC §9 Our existing data: what the run found of ours, apart from the problems
    (linked,) = con.execute("SELECT COUNT(*) FROM our_links WHERE run_id = ?", (run_id,)).fetchone()
    out["ours"] = {"linked": linked} | {k: found.pop(k, 0) for k in
                                        ("in_ours", "differs_from_ours", "ours_duplicate", "maybe_in_ours")}
    # Client money cases get their own table under the money check, one row each, with the figures
    for k in MONEY_CASES:
        found.pop(k, None)
    out["money_cases"] = money_cases(con, run_id)
    for t in schema.TABLES:
        st = dict(con.execute(f"SELECT review_status, COUNT(*) FROM stg_{t} WHERE run_id = ? GROUP BY 1",
                              (run_id,)).fetchall())
        merged = con.execute("SELECT COUNT(*) FROM journal WHERE run_id = ? AND op = 'merge' AND target_table = ?",
                             (run_id, t)).fetchone()[0]
        created = con.execute("SELECT COUNT(*) FROM journal WHERE run_id = ? AND op = 'create' AND target_table = ?",
                              (run_id, t)).fetchone()[0]
        out["tables"][t] = {"exported": exported[t], "clean": st.get("clean", 0), "review": st.get("flagged", 0),
                            "merged": merged, "created": created}
    return out


def files(con, run_id: str) -> list[dict]:
    """Every file of the folder: what it was taken for and how it went."""
    out = []
    # the Reader ran in this run (it reads every text document): a document with no fact and no
    # instruction attempt was read and held nothing for us, not left unread (Trap Pack run 2)
    reader_ran = con.execute("SELECT 1 FROM llm_calls WHERE run_id = ? AND role = 'reader' LIMIT 1",
                             (run_id,)).fetchone() is not None
    for f in rows(con, "SELECT file_id, name, kind, row_count, sha256 FROM raw_files WHERE run_id = ? ORDER BY file_id",
                  (run_id,)):
        fm = rows(con, "SELECT source_field, target_table, target_field, transform, status FROM field_map "
                       "WHERE run_id = ? AND file_id = ?", (run_id, f["file_id"]))
        # the bank side of a double-entry ledger is left out by design (SPEC §6 double_entry): not a problem
        from .normalize import CONTRA, NOT_ROUTED
        contra = f"{NOT_ROUTED}: {CONTRA}"
        probs = rows(con, "SELECT row_no, source_field, value, error FROM parse_problems WHERE run_id = ? AND file_id = ? "
                          "AND error != ? ORDER BY rowid LIMIT 50", (run_id, f["file_id"], contra))
        (n_probs,) = con.execute("SELECT COUNT(*) FROM parse_problems WHERE run_id = ? AND file_id = ? AND error != ?",
                                 (run_id, f["file_id"], contra)).fetchone()
        (n_contra,) = con.execute("SELECT COUNT(*) FROM parse_problems WHERE run_id = ? AND file_id = ? AND error = ?",
                                  (run_id, f["file_id"], contra)).fetchone()
        tables = sorted({m["target_table"] for m in fm if m["status"] == "accepted"})
        if f["kind"] == "doc":
            n_facts = con.execute("SELECT COUNT(DISTINCT substr(fact_id, 1, 7)) FROM facts WHERE run_id = ? "
                                  "AND source_file = ? AND is_instruction = 0", (run_id, f["file_id"])).fetchone()[0]
            n_inj = con.execute("SELECT COUNT(*) FROM facts WHERE run_id = ? AND source_file = ? AND is_instruction = 1",
                                (run_id, f["file_id"])).fetchone()[0]
            unread = any(p["error"] == "document not read" for p in probs)
            state = ("not read" if unread else "read" if n_facts or n_inj
                     else "read, nothing found" if reader_ran else "not read yet")
            f |= {"state": state, "facts": n_facts, "instructions": n_inj}
        elif f["kind"] == "table":
            state = "mapped" if tables else "not mapped"
            f |= {"state": state, "tables": tables,
                  "columns": sorted({m["source_field"] for m in fm if m["status"] == "accepted"}),
                  "rejected": [m for m in fm if m["status"] == "rejected"],
                  # SPEC §6 Columns not carried over: filled ones first, empty ones apart
                  "not_carried": rows(con, "SELECT source_field AS column, filled, total AS rows FROM columns_not_carried "
                                           "WHERE run_id = ? AND file_id = ? ORDER BY rowid", (run_id, f["file_id"]))}
        else:   # a format this tool does not read (PDF, Word, images...): kept as it came, sent to a person
            f |= {"state": "not read", "format": Path(f["name"]).suffix.lstrip(".").upper() or "binary"}
        f |= {"problems": n_probs, "problem_sample": probs[:10], "bank_side": n_contra}
        out.append(f)
    return out


def doc_facts(con, run_id: str, file_id: str) -> dict:
    """What the Reader took from one document (SPEC §4 Facts): each fact with the record it is about,
    its quote and the cases that used it as evidence; and the instructions found and ignored."""
    used: dict[str, list[str]] = {}
    for ref, case_id in con.execute("SELECT ref, case_id FROM evidence WHERE run_id = ? AND kind = 'fact' "
                                    "ORDER BY case_id", (run_id,)):
        used.setdefault(ref.split(":", 1)[1], []).append(case_id)
    facts, ignored = [], []
    for r in rows(con, "SELECT fact_id, subject_table, subject_id, claim_type, claim_text, quote, fact_date, status, "
                       "is_instruction FROM facts WHERE run_id = ? AND source_file = ? ORDER BY fact_id", (run_id, file_id)):
        if r["is_instruction"]:
            ignored.append({"asks": r["claim_text"], "quote": r["quote"]})
        else:
            facts.append(r | {"cases": sorted(set(used.get(r["fact_id"], [])))})
    return {"facts": facts, "ignored": ignored}


def file_content(con, run_id: str, file_id: str, limit: int = 500) -> dict | None:
    """A file as the run stored it at intake (SPEC §4 raw layer): a table's rows, or a document's text.
    The page shows it as text only."""
    f = one(con, "SELECT file_id, name, kind, row_count FROM raw_files WHERE run_id = ? AND file_id = ?", (run_id, file_id))
    if f is None:
        return None
    if f["kind"] == "doc":
        d = one(con, "SELECT text FROM raw_docs WHERE run_id = ? AND file_id = ?", (run_id, file_id))
        return f | {"text": d["text"] if d else ""} | doc_facts(con, run_id, file_id)
    if f["kind"] == "unknown":
        return f | {"format": Path(f["name"]).suffix.lstrip(".").upper() or "binary"}
    out, columns = [], []
    for row_no, data in con.execute("SELECT row_no, data FROM raw_rows WHERE run_id = ? AND file_id = ? "
                                    "ORDER BY row_no LIMIT ?", (run_id, file_id, limit)):
        r = json.loads(data)
        if isinstance(r, dict):
            columns += [k for k in r if k not in columns]
            out.append({"row_no": row_no, "cells": r})
        else:
            out.append({"row_no": row_no, "cells": {"value": r}})
            columns += [] if "value" in columns else ["value"]
    (total,) = con.execute("SELECT COUNT(*) FROM raw_rows WHERE run_id = ? AND file_id = ?", (run_id, file_id)).fetchone()
    return f | {"columns": columns, "rows": out, "total": total}


TRANSFORM_SAYS = {"none": "as it is", "date_dmy": "day/month/year date", "date_iso": "ISO date",
                  "pounds_to_pence": "pounds to pence", "negative_pounds_to_pence": "pounds to pence, as money out",
                  "weekly_to_monthly": "weekly amount to monthly"}


def mapping(con, run_id: str, file_id: str) -> dict | None:
    """How the Mapper took one table file (SPEC §6 Mapper, code checks): each column matched to our
    field with its conversion, an example from the file, the Mapper's confidence; the proposals the
    code rejected and why; the columns nobody took."""
    from . import schema, transforms
    f = one(con, "SELECT file_id, name, kind, row_count FROM raw_files WHERE run_id = ? AND file_id = ?", (run_id, file_id))
    if f is None or f["kind"] != "table":
        return None
    headers: list[str] = []
    samples: dict[str, str] = {}
    for (data,) in con.execute("SELECT data FROM raw_rows WHERE run_id = ? AND file_id = ? ORDER BY row_no LIMIT 50",
                               (run_id, file_id)):
        r = json.loads(data)
        for k, v in (r.items() if isinstance(r, dict) else []):
            if k not in headers:
                headers.append(k)
            if k not in samples and v not in (None, ""):
                samples[k] = str(v)
    reasons = {}
    for src, err in con.execute("SELECT source_field, error FROM parse_problems WHERE run_id = ? AND file_id = ? "
                                "AND error LIKE 'mapping rejected:%'", (run_id, file_id)):
        reasons.setdefault(src, err.split(":", 1)[1].strip())
    matched, rejected, used = [], [], set()
    for m in rows(con, "SELECT source_field, target_table, target_field, transform, confidence, status FROM field_map "
                       "WHERE run_id = ? AND file_id = ? ORDER BY rowid", (run_id, file_id)):
        used.add(m["source_field"])
        item = {"column": m["source_field"], "target": f"{m['target_table']}.{m['target_field']}",
                "table": m["target_table"], "transform": m["transform"],
                "says": TRANSFORM_SAYS.get(m["transform"], m["transform"]), "confidence": m["confidence"]}
        if m["status"] == "accepted":
            raw = samples.get(m["source_field"])
            try:
                conv = transforms.to_type(transforms.TRANSFORMS[m["transform"]](transforms.clean(raw)),
                                          schema.TABLES[m["target_table"]][m["target_field"]]) if raw else None
            except Exception:
                conv = None
            matched.append(item | {"example": raw, "becomes": conv})
        else:
            rejected.append(item | {"reason": reasons.get(m["source_field"], "rejected by the code checks")})
    not_mapped = [e for (e,) in con.execute("SELECT error FROM parse_problems WHERE run_id = ? AND file_id = ? "
                                            "AND error LIKE 'file not mapped%'", (run_id, file_id))]
    return f | {"matched": matched, "rejected": rejected,
                "not_taken": [h for h in headers if h not in used], "file_problem": not_mapped[0] if not_mapped else None}


def reveal(con, run_id: str, file_id: str | None, open_it: bool = False) -> tuple[bool, str]:
    """Show the run's folder, or one of its files, in the file manager of this machine; or open the
    file in its own app (`open_it`). Only paths inside the run's own folder; no shell."""
    import subprocess
    import sys
    run = one(con, "SELECT source_folder FROM runs WHERE run_id = ?", (run_id,))
    if run is None:
        return False, "no such run"
    folder = Path(run["source_folder"]).resolve()
    target = folder
    if file_id:
        f = one(con, "SELECT name FROM raw_files WHERE run_id = ? AND file_id = ?", (run_id, file_id))
        if f is None:
            return False, "no such file"
        target = (folder / f["name"]).resolve()
        if not target.is_relative_to(folder):
            return False, "the file is outside the run's folder"
    if not target.exists():
        return False, f"{target} is no longer there"
    if open_it and file_id:
        cmd = ["open", str(target)] if sys.platform == "darwin" else \
            ["cmd", "/c", "start", "", str(target)] if sys.platform.startswith("win") else ["xdg-open", str(target)]
    elif sys.platform == "darwin":
        cmd = ["open", "-R", str(target)] if file_id else ["open", str(target)]
    elif sys.platform.startswith("win"):
        cmd = ["explorer", f"/select,{target}"] if file_id else ["explorer", str(target)]
    else:
        cmd = ["xdg-open", str(target if not file_id else target.parent)]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, str(target)


TREE_MAX = 40   # properties, or tenancies of a property, drawn at most; the rest are counted


def record_tree(con, run_id: str, table: str, rid: str) -> dict | None:
    """SPEC §13.3 Record lineage: the records around one record as staged, as a tree from its landlord:
    landlord -> properties -> tenancies -> tenants, deposit, payments. The record asked for is marked."""
    return records_tree(con, run_id, [(table, rid)])


def case_tree(con, run_id: str, case_id: str) -> dict | None:
    """SPEC §13.3 Record lineage for a case: the trees of all its records in one picture, and whether
    they are linked in the export (one landlord, one property, one tenancy) or stand apart."""
    refs = [(t, i) for t, i in con.execute("SELECT table_name, record_id FROM case_records WHERE run_id = ? "
                                            "AND case_id = ? ORDER BY 1, 2", (run_id, case_id)) if t in TREEABLE]
    return records_tree(con, run_id, refs) if refs else None


TREEABLE = ("landlords", "properties", "tenancies", "tenants", "deposits", "tenancy_tenants")


def records_tree(con, run_id: str, refs: list[tuple[str, str]]) -> dict | None:
    from .checks import is_deposit_entry

    def get(t, i):
        r = one(con, f"SELECT * FROM stg_{t} WHERE run_id = ? AND id = ?", (run_id, i)) if i else None
        if r is None and i:   # merged into another record: follow it
            m = one(con, "SELECT target_id FROM id_map WHERE run_id = ? AND source_table = ? AND source_id = ?",
                    (run_id, t, i))
            if m and m["target_id"] != i:
                return get(t, m["target_id"])
        return r

    landlords, path, marked, starts = [], set(), set(), []   # path: properties on the way (the rest stay folded)

    def add(lid):
        if lid and lid not in landlords:
            landlords.append(lid)

    for table, rid in refs:
        start = get(table, rid)
        if start is None:
            continue
        starts.append((table, start))
        marked.add(f"{table}:{start['id']}")
        if table == "landlords":
            add(start["id"])
        elif table == "properties":
            add(start["landlord_id"])
            path.add(start["id"])
        elif table in ("tenancies", "deposits", "tenancy_tenants"):
            ten = start if table == "tenancies" else get("tenancies", start["tenancy_id"])
            prop = get("properties", ten["property_id"]) if ten else None
            if prop:
                add(prop["landlord_id"])
                path.add(prop["id"])
        elif table == "tenants":
            for (tid,) in con.execute("SELECT tenancy_id FROM stg_tenancy_tenants WHERE run_id = ? AND tenant_id = ?",
                                      (run_id, start["id"])):
                ten = get("tenancies", tid)
                prop = get("properties", ten["property_id"]) if ten else None
                if prop:
                    path.add(prop["id"])
                    add(prop["landlord_id"])
    if not starts:
        return None
    ours = dict(con.execute("SELECT source_table || ':' || source_id, our_id FROM our_links WHERE run_id = ?",
                            (run_id,)).fetchall())

    def node(t, r, label, sub, kids=()):
        ref = f"{t}:{r['id']}"
        return {"ref": ref, "table": t, "label": label or r["id"], "sub": sub,
                "flagged": r.get("review_status") == "flagged", "here": ref in marked,
                "ours": ours.get(ref), "children": list(kids)}

    def money(p):
        return (f"-£{abs(p) // 100:,}.{abs(p) % 100:02d}" if p < 0 else f"£{p // 100:,}.{p % 100:02d}") if p is not None else ""

    def payments(tid):
        rows_ = [dict(r) for r in con.execute("SELECT entry_type, amount FROM stg_ledger WHERE run_id = ? AND tenancy_id = ?",
                                               (run_id, tid))]
        rent = [r["amount"] for r in rows_ if not is_deposit_entry(r) and (r["amount"] or 0) > 0]
        if not rows_:
            return []
        return [{"ref": None, "table": "ledger", "label": f"{len(rows_)} payments",
                 "sub": f"{money(sum(rent))} rent in" if rent else "no rent in", "flagged": False, "here": False,
                 "ours": None, "children": []}]

    def tenancy(t):
        kids = []
        for tt in con.execute("SELECT tenant_id, is_lead FROM stg_tenancy_tenants WHERE run_id = ? AND tenancy_id = ? "
                              "ORDER BY is_lead DESC, tenant_id", (run_id, t["id"])):
            tn = get("tenants", tt["tenant_id"])
            if tn:
                kids.append(node("tenants", tn, tn["full_name"], tn["id"] + (" · lead" if tt["is_lead"] else "")))
        for d in con.execute("SELECT * FROM stg_deposits WHERE run_id = ? AND tenancy_id = ?", (run_id, t["id"])):
            d = dict(d)
            kids.append(node("deposits", d, f"Deposit {money(d['amount'])}", f"{d['id']} · {d.get('scheme') or 'no scheme'}"))
        kids += payments(t["id"])
        span = f"{t.get('start_date') or '?'} → {t.get('end_date') or '…'}"
        return node("tenancies", t, f"{(t.get('status') or 'tenancy').capitalize()} · {span}",
                    f"{t['id']} · {money(t.get('rent_monthly'))}/month" if t.get("rent_monthly") else t["id"], kids)

    def prop(p):
        tens = [dict(r) for r in con.execute("SELECT * FROM stg_tenancies WHERE run_id = ? AND property_id = ? "
                                             "ORDER BY start_date DESC, id LIMIT ?", (run_id, p["id"], TREE_MAX))]
        addr = " ".join(x for x in (p.get("unit"), p.get("building_no"), p.get("street")) if x)
        sub = f"{p['id']} · {p.get('postcode') or ''}".strip(" ·")
        if path and p["id"] not in path:   # not on the way to the record: folded, with what it holds
            return node("properties", p, addr, f"{sub} · {len(tens)} tenanc{'y' if len(tens) == 1 else 'ies'}")
        return node("properties", p, addr, sub, [tenancy(t) for t in tens])

    roots, more = [], 0
    for lid in landlords:
        ll = get("landlords", lid)
        if ll is None:
            continue
        props = [dict(r) for r in con.execute("SELECT * FROM stg_properties WHERE run_id = ? AND landlord_id = ? "
                                              "ORDER BY id", (run_id, ll["id"]))]
        more += max(0, len(props) - TREE_MAX)
        props.sort(key=lambda p: p["id"] not in path)   # a landlord with many properties: keep the ones asked for in view
        roots.append(node("landlords", ll, ll["full_name"], f"{ll['id']} · {ll.get('kind') or ''}".strip(" ·"),
                          [prop(p) for p in props[:TREE_MAX]]))
    drawn = {n for r in roots for n in _refs(r)}
    for t, r in starts:   # a record with no landlord in the export: drawn alone
        if f"{t}:{r['id']}" not in drawn:
            roots.append(node(t, r, r.get("full_name") or r["id"], r["id"]))
    return {"ref": ",".join(sorted(marked)), "roots": roots, "not_drawn": more, "link": _link(roots, marked)}


def _refs(n: dict):
    yield n["ref"]
    for c in n["children"]:
        yield from _refs(c)


def _link(roots: list[dict], marked: set[str]) -> str | None:
    """For several records: what links them in the export, in words, or that nothing does."""
    if len(marked) < 2:
        return None

    def chains(n, up):   # the line of boxes from the root down to each marked record
        here = up + [n]
        if n["ref"] in marked:
            yield here
        for c in n["children"]:
            yield from chains(c, here)

    found = [c for r in roots for c in chains(r, [])]
    if len({id(c[0]) for c in found}) > 1 or len(found) < len(marked):
        return "Not linked in the export: no shared landlord, property or tenancy."
    common = None
    for boxes in zip(*found):
        if all(b is boxes[0] for b in boxes):
            common = boxes[0]
        else:
            break
    if common is None:
        return None
    what = {"landlords": "landlord", "properties": "property", "tenancies": "tenancy"}.get(common["table"], "record")
    head = f"{common['ref'].split(':')[1]} ({common['label']})"
    if common["ref"] in marked:
        others = sorted(m.split(":")[1] for m in marked if m != common["ref"])
        return f"Linked: {', '.join(others)} {'sits' if len(others) == 1 else 'sit'} under {head}."
    return f"Linked: {'both' if len(marked) == 2 else 'all'} sit under one {what}, {head}."


def records(con, run_id: str, table: str, status: str, q: str, limit: int = 300) -> dict:
    """Records of one table as staged: clean, for review (quarantine), merged into another, created."""
    if table not in schema.TABLES:
        return {"error": f"no table {table!r}"}
    fields = ["id"] + [f for f in schema.TABLES[table] if f != "id"]
    created = {r for (r,) in con.execute("SELECT target_id FROM journal WHERE run_id = ? AND op = 'create' "
                                         "AND target_table = ?", (run_id, table))}
    changed = {r for (r,) in con.execute("SELECT DISTINCT target_id FROM journal WHERE run_id = ? AND target_table = ? "
                                         "AND op IN ('set_field', 'repoint')", (run_id, table))}
    out = []
    if status in ("all", "clean", "review"):
        where = {"all": "", "clean": " AND review_status = 'clean'", "review": " AND review_status = 'flagged'"}[status]
        for r in rows(con, f"SELECT {', '.join(fields)}, source_file, source_row, review_status, review_reason "
                           f"FROM stg_{table} WHERE run_id = ?{where} ORDER BY id", (run_id,)):
            r["state"] = "created" if r["id"] in created else ("review" if r["review_status"] == "flagged" else "clean")
            r["changed"] = r["id"] in changed
            out.append(r)
    if status in ("all", "merged"):
        for j in rows(con, "SELECT target_id, new_value, case_id FROM journal WHERE run_id = ? AND op = 'merge' "
                           "AND target_table = ? ORDER BY target_id", (run_id, table)):
            n = one(con, f"SELECT {', '.join(fields)}, source_file, source_row FROM norm_{table} WHERE run_id = ? AND id = ?",
                    (run_id, j["target_id"])) or {"id": j["target_id"]}
            out.append(n | {"state": "merged", "merged_into": json.loads(j["new_value"]), "case_id": j["case_id"]})
    if q:
        ql = q.lower()
        out = [r for r in out if any(ql in str(v).lower() for v in r.values() if v is not None)]
    names = dict(con.execute("SELECT file_id, name FROM raw_files WHERE run_id = ?", (run_id,)).fetchall())
    ours = dict(con.execute("SELECT source_id, our_id FROM our_links WHERE run_id = ? AND source_table = ?",
                            (run_id, table)).fetchall())
    for r in out:
        r["our_id"] = ours.get(r["id"])
        r["source"] = f"{names.get(r.get('source_file'), r.get('source_file'))}, row {r.get('source_row')}" \
            if r.get("source_file") else None
    return {"table": table, "fields": fields, "types": schema.TABLES[table], "total": len(out), "records": out[:limit]}


def record_detail(con, run_id: str, table: str, rid: str) -> dict | None:
    if table not in schema.TABLES:
        return None
    view = record_view(con, run_id, table, rid)
    if view["before"] is None and view["after"] is None:
        return None
    view["cases"] = rows(con, "SELECT c.case_id, c.case_type, c.status FROM cases c JOIN case_records r "
                              "ON r.run_id = c.run_id AND r.case_id = c.case_id WHERE c.run_id = ? AND r.table_name = ? "
                              "AND r.record_id = ? ORDER BY c.case_id", (run_id, table, rid))
    view["ours"] = one(con, "SELECT our_id, version, matched_by FROM our_links WHERE run_id = ? AND source_table = ? "
                            "AND source_id = ?", (run_id, table, rid))
    view["changes"] = rows(con, "SELECT change_id, case_id, op, field, old_value, new_value, rule FROM journal "
                                "WHERE run_id = ? AND target_table = ? AND (target_id = ? OR new_value = ?) ORDER BY change_id",
                           (run_id, table, rid, json.dumps(rid)))
    return view


def money(con, run_id: str) -> dict:
    from .handover import opening_balances
    g = one(con, "SELECT * FROM money_gate WHERE run_id = ?", (run_id,))
    if g:
        g["details"] = json.loads(g["details"])
    try:
        ob = opening_balances(con, run_id) if con.execute("SELECT 1 FROM stg_ledger WHERE run_id = ? LIMIT 1",
                                                          (run_id,)).fetchone() else []
    except Exception:
        ob = []
    # for a person: who each balance is, what the old system's report said, and the case it raised
    from .review import label
    # a merged duplicate's report line points at the record it was merged into: add them up
    report = dict(con.execute("SELECT client_id, SUM(balance) FROM stg_client_balances WHERE run_id = ? GROUP BY 1",
                              (run_id,)).fetchall())
    cases = dict(con.execute(
        "SELECT r.table_name || ':' || r.record_id, MIN(c.case_id) FROM cases c JOIN case_records r ON r.run_id = c.run_id "
        "AND r.case_id = c.case_id WHERE c.run_id = ? AND c.case_type IN ('negative_client_balance', "
        "'client_balance_mismatch') GROUP BY 1", (run_id,)).fetchall())
    from .review import decisions
    decided = decisions(con, run_id)
    for o in ob:
        ref = f"landlords:{o['client_id']}" if o.get("client_id") else f"tenancies:{o.get('tenancy_id')}"
        o["name"] = label(con, run_id, ref) if o.get("client_id") else (o.get("tenancy_id") or "")
        if o.get("tenancy_id"):
            t = one(con, "SELECT property_id FROM stg_tenancies WHERE run_id = ? AND id = ?", (run_id, o["tenancy_id"]))
            o["name"] = label(con, run_id, f"properties:{t['property_id']}") if t and t["property_id"] else o["name"]
        o["report_pence"] = report.get(o.get("client_id"))
        o["case_id"] = cases.get(ref)
        o["decision"] = decided.get(o["case_id"]) if o["case_id"] else None
    return {"gate": g, "opening_balances": ob,
            "handover": one(con, "SELECT * FROM handovers WHERE run_id = ?", (run_id,))}


def journal_rows(con, run_id: str, limit: int = 500) -> list[dict]:
    return rows(con, "SELECT change_id, case_id, op, target_table, target_id, field, old_value, new_value, decided_by, "
                     "rule, at FROM journal WHERE run_id = ? ORDER BY change_id LIMIT ?", (run_id, limit))


# --- HTTP -------------------------------------------------------------------------------

def make_handler(db_path: Path, revert_now, import_now=None, import_reviewed_now=None):
    switch = KillSwitch(db_path.parent)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False, default=str).encode(), "application/json")

        def do_GET(self):
            try:
                self._get()
            except Exception as e:  # say what broke instead of an empty reply
                self._json(500, {"error": f"{type(e).__name__}: {e}"})

        def _get(self):
            path = unquote(self.path.split("?")[0])
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if not db_path.exists():
                return self._json(200, {"runs": [], "kill": switch.is_on(), "can_import": import_now is not None}) \
                    if path == "/api/runs" \
                    else self._json(404, {"error": "no run database yet"})
            con = read_only(db_path)
            try:
                parts = [p for p in path.split("/") if p]
                if parts == ["api", "runs"]:
                    return self._json(200, {"runs": runs(con), "kill": switch.is_on(),
                                            "can_import": import_now is not None})
                if len(parts) == 3 and parts[:2] == ["api", "run"]:
                    s = run_state(con, parts[2])
                    return self._json(200, s | {"kill": switch.is_on()}) if s else self._json(404, {"error": "no such run"})
                if len(parts) == 4 and parts[:2] == ["api", "run"] and parts[3] == "cases":
                    return self._json(200, {"cases": case_list(con, parts[2])})
                if len(parts) == 5 and parts[:2] == ["api", "run"] and parts[3] == "case":
                    d = case_detail(con, parts[2], parts[4])
                    return self._json(200, d) if d else self._json(404, {"error": "no such case"})
                if len(parts) == 4 and parts[:2] == ["api", "run"]:
                    run_id, view = parts[2], parts[3]
                    if view == "overview":
                        return self._json(200, overview(con, run_id))
                    if view == "files":
                        return self._json(200, {"files": files(con, run_id)})
                    if view == "money":
                        return self._json(200, money(con, run_id))
                    if view == "journal":
                        return self._json(200, {"changes": journal_rows(con, run_id)})
                if len(parts) == 5 and parts[:2] == ["api", "run"] and parts[3] == "records":
                    qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                    return self._json(200, records(con, parts[2], parts[4], qs.get("status", ["all"])[0],
                                                   qs.get("q", [""])[0]))
                if len(parts) == 4 and parts[:2] == ["api", "run"] and parts[3] == "review":
                    return self._json(200, {"items": review_questions(con, parts[2])})
                if len(parts) == 5 and parts[:2] == ["api", "run"] and parts[3] == "mapping":
                    d = mapping(con, parts[2], parts[4])
                    return self._json(200, d) if d else self._json(404, {"error": "no such table file"})
                if len(parts) == 5 and parts[:2] == ["api", "run"] and parts[3] == "file":
                    d = file_content(con, parts[2], parts[4])
                    return self._json(200, d) if d else self._json(404, {"error": "no such file"})
                if len(parts) == 6 and parts[:2] == ["api", "run"] and parts[3] == "tree":
                    d = (case_tree(con, parts[2], parts[5]) if parts[4] == "case"
                         else record_tree(con, parts[2], parts[4], parts[5]))
                    return self._json(200, d) if d else self._json(404, {"error": "no such record"})
                if len(parts) == 6 and parts[:2] == ["api", "run"] and parts[3] == "record":
                    d = record_detail(con, parts[2], parts[4], parts[5])
                    return self._json(200, d) if d else self._json(404, {"error": "no such record"})
                return self._json(404, {"error": f"no page {path}"})
            finally:
                con.close()

        def do_POST(self):
            if self.headers.get(ACTION_HEADER) != "1":
                return self._json(403, {"error": "actions need the run screen"})
            parts = [p for p in unquote(self.path.split("?")[0]).split("/") if p]
            if parts == ["api", "kill"]:
                switch.on("pressed on the run screen")
                return self._json(200, {"kill": True})
            if parts == ["api", "kill", "off"]:
                switch.off()
                return self._json(200, {"kill": False})
            if len(parts) == 4 and parts[:2] == ["api", "run"] and parts[3] == "revert":
                from . import db
                from .revert import RevertRefused, revert_run
                try:
                    r = revert_run(db.connect(db_path), parts[2], revert_now())
                except RevertRefused as e:
                    return self._json(409, {"error": str(e)})
                return self._json(200, {"reverted": r.run_id, "changes_removed": r.changes_removed,
                                        "cases_reverted": r.cases_reverted})
            if len(parts) in (5, 6) and parts[:2] == ["api", "run"] and parts[3] == "review":
                # SPEC §13 To review: a person's decision, or taking it back; the orchestrator writes
                from . import db
                from .orchestrator import review_decide, review_undo
                from .review import Refused
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                except (ValueError, json.JSONDecodeError):
                    return self._json(400, {"error": "body must be JSON"})
                con = db.connect(db_path)
                try:
                    if len(parts) == 6 and parts[5] == "undo":
                        review_undo(con, parts[2], parts[4])
                        return self._json(200, {"undone": parts[4]})
                    # SPEC §13 To review: no accounts; the decision carries the name of whoever runs this screen
                    person = str(body.get("person") or "").strip() or getpass.getuser()
                    return self._json(200, review_decide(con, parts[2], parts[4], str(body.get("choice", "")),
                                                         person, revert_now(),
                                                         bool(body.get("confirmed"))))
                except Refused as e:
                    return self._json(409, {"error": str(e)})
                finally:
                    con.close()
            if len(parts) in (4, 5) and parts[:2] == ["api", "run"] and parts[3] in ("reveal", "open"):
                con = read_only(db_path)
                try:
                    ok, said = reveal(con, parts[2], parts[4] if len(parts) == 5 else None, parts[3] == "open")
                finally:
                    con.close()
                return self._json(200 if ok else 404, {"shown": said} if ok else {"error": said})
            if len(parts) == 4 and parts[:2] == ["api", "run"] and parts[3] == "import-reviewed":
                if import_reviewed_now is None:
                    return self._json(409, {"error": "this run screen was started without an import target"})
                from .orchestrator import ImportRefused
                try:
                    return self._json(200, import_reviewed_now(parts[2]))
                except ImportRefused as e:
                    return self._json(409, {"error": str(e)})
            if len(parts) == 4 and parts[:2] == ["api", "run"] and parts[3] == "import":
                if import_now is None:
                    return self._json(409, {"error": "this run screen was started without an import target"})
                from .killswitch import Killed
                from .orchestrator import ImportRefused
                try:
                    return self._json(200, import_now(parts[2]))
                except (ImportRefused, Killed) as e:
                    return self._json(409, {"error": str(e)})
            return self._json(404, {"error": "no such action"})

        def log_message(self, fmt, *args):
            pass

    return Handler


def serve(port: int, db_path: Path, revert_now, import_now=None, import_reviewed_now=None) -> ThreadingHTTPServer:
    if Path(db_path).exists():  # an older database gets the new columns once; then reads are read-only
        from . import db
        db.connect(db_path).close()
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(Path(db_path), revert_now, import_now,
                                                                 import_reviewed_now))
