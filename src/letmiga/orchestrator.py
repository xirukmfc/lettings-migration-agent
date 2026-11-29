"""The orchestrator. SPEC §3: plain code that owns the order of the phases.

Order (SPEC §3): 1 Intake, 2 Parse (tables; the Reader comes later), 3 Checks,
4 Investigation (a code stand-in until the Identity agent exists), money gate,
5 Write: decision rules, journal, staging and the conservation check.

Agents and checks only return data. Every write is here (CLAUDE.md rule 6).
"""

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import checks, facts, handover, intake, investigate, journal, money_gate, normalize, our_data, review, rules, staging
from .killswitch import Killed
from .llm import in_order


@dataclass
class RunResult:
    run_id: str
    status: str
    files: list[intake.Loaded]
    parse: normalize.ParseResult | None = None
    gate: money_gate.GateResult | None = None
    stop_reason: str | None = None
    staged: staging.StageResult | None = None
    conservation: staging.Conservation | None = None
    cases: list[tuple[str, str, str]] | None = None  # (case_id, case_type, status)
    llm_calls: list[tuple] | None = None              # (role, provider:model, ok, cost_nanos, error)
    read: facts.ReadResult | None = None
    handover: dict | None = None                       # the handovers row, if the run reached phase 6


def new_run_id(con: sqlite3.Connection) -> str:
    (n,) = con.execute("SELECT COUNT(*) FROM runs").fetchone()
    return f"run-{n + 1:04d}"


def stop(con: sqlite3.Connection, run_id: str, reason: str) -> None:
    with con:
        con.execute("UPDATE runs SET status = 'stopped', stop_reason = ? WHERE run_id = ?", (reason, run_id))


def save_llm_calls(con: sqlite3.Connection, run_id: str, llm) -> None:
    """The client keeps usage in memory; only the orchestrator writes it (rule 6)."""
    if llm is not None:
        save_calls(con, run_id, llm.drain())


def save_calls(con: sqlite3.Connection, run_id: str, calls) -> None:
    with con:
        for c in calls:
            con.execute(
                """INSERT OR REPLACE INTO llm_calls (run_id, call_id, role, provider, model, steps, prompt_tokens,
                   completion_tokens, cost_nanos, ok, error, trace, tool_calls)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, c.call_id, c.role, c.provider, c.model, c.steps, c.prompt_tokens, c.completion_tokens,
                 c.cost_nanos, int(c.ok), c.error, c.trace, json.dumps(c.tool_calls)))


def run_folder(con: sqlite3.Connection, folder: Path, now: str,
               mapper: normalize.MapperFn | None = None, llm=None, reader=None,
               target: handover.Target | None = None, killed=lambda: False, registry=None,
               identity=None, progress=None, money=None, verifier=None, auto_import: bool = True) -> RunResult:
    """Process one handover folder; see `_run_folder`. With `auto_import` off the run ends at
    staging and waits for a person to press Import (`import_run`). `progress(line)`, if given, hears each
    phase as it starts and each model call as it ends, so a person sees the run move. `identity(con, run_id, registry)` makes the
    Identity agent for the run; without it the code stand-in proposes. SPEC §8 kill switch: looked at before
    every phase and every write, and inside every model call; when it is on, the run stops
    where it is, the open write is rolled back, and nothing more is written."""
    if llm is not None:
        llm.killed = killed
    try:
        res = _run_folder(con, folder, now, mapper, llm, reader, target, killed, registry, identity, progress, money,
                          verifier, auto_import)
    except Killed as e:
        row = con.execute("SELECT run_id FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
        if row is None:
            raise
        run_id = row[0]
        save_llm_calls(con, run_id, llm)
        reason = f"kill switch: {e}"
        stop(con, run_id, reason)
        res = RunResult(run_id, "stopped", [], stop_reason=reason, cases=case_list(con, run_id))
    row = con.execute("SELECT * FROM handovers WHERE run_id = ?", (res.run_id,)).fetchone()
    res.handover = dict(row) if row else None
    res.llm_calls = llm_list(con, res.run_id)
    if llm is not None and llm.sink.enabled:  # SPEC §13: the run's LangFuse trace, sent in the background
        llm.sink.end_run({"status": res.status, "stop_reason": res.stop_reason})
        llm.sink.flush()
        with db_lock(), con:
            con.execute("UPDATE runs SET langfuse_url = ? WHERE run_id = ?", (llm.sink.trace_url(), res.run_id))
    res.read = facts_count(con, res.run_id)
    return res


def read_docs(con: sqlite3.Connection, run_id: str, reader) -> facts.ReadResult:
    """SPEC §3 phase 2, documents: the Reader reads each text document; code checks its
    quotes, links facts to records and writes them. The Reader writes nothing."""
    total = facts.ReadResult()
    records = facts.load_records(con, run_id)
    docs = con.execute("SELECT f.file_id, f.name, d.text FROM raw_docs d JOIN raw_files f USING (run_id, file_id) "
                       "WHERE d.run_id = ? AND f.kind = 'doc' ORDER BY f.file_id", (run_id,)).fetchall()
    # no write open; documents are independent, so a few are read at a time (config [parallel] reader)
    workers = reader.client.parallel("reader") if hasattr(reader, "client") else 1
    answers = in_order(lambda d: (*d, reader(d[1], d[2])), docs, workers)
    for file_id, name, text, answer in answers:
        if answer is None:
            con.execute("INSERT INTO parse_problems (run_id, file_id, row_no, source_field, value, error) "
                        "VALUES (?, ?, NULL, NULL, ?, 'document not read')", (run_id, file_id, name))
            continue
        res, dropped = facts.store(con, run_id, file_id, text, answer, records)
        for reason in dropped:  # SPEC §6: a fact whose quote is not in the text is dropped, and said so
            con.execute("INSERT INTO parse_problems (run_id, file_id, row_no, source_field, value, error) "
                        "VALUES (?, ?, NULL, NULL, ?, 'fact dropped')", (run_id, file_id, reason))
        for k in ("kept", "dropped", "linked", "attempts"):
            setattr(total, k, getattr(total, k) + getattr(res, k))
    return total


def _run_folder(con: sqlite3.Connection, folder: Path, now: str,
                mapper: normalize.MapperFn | None = None, llm=None, reader=None,
                target: handover.Target | None = None, killed=lambda: False, registry=None,
                identity=None, progress=None, money=None, verifier=None, auto_import: bool = True) -> RunResult:
    """Process one handover folder. `now` is passed in (CLAUDE.md rule 17).

    Without a mapper the run stops after intake: it is never 'done' without the money gate."""
    folder = Path(folder)
    if not folder.is_dir():
        raise NotADirectoryError(folder)

    run_ref: dict = {}

    def check(where: str) -> None:
        """SPEC §8: the switch is looked at before each phase; the run screen shows the phase."""
        if killed():
            raise Killed(f"stopped before {where}")
        if run_ref:
            with con:
                con.execute("UPDATE runs SET phase = ? WHERE run_id = ?", (where, run_ref["id"]))
            if progress:
                progress(f"{run_ref['id']}: {where}")

    check("the run started")

    run_id = new_run_id(con)
    with con:
        con.execute(
            "INSERT INTO runs (run_id, source_folder, started_at, status, phase) VALUES (?, ?, ?, 'running', 'start')",
            (run_id, str(folder), now),
        )
    run_ref["id"] = run_id
    if llm is not None:  # each model task is recorded the moment it ends: live tool calls and cost
        def on_call(c):
            with db_lock():
                save_calls(con, run_id, [c])
            if progress:
                progress(f"  {c.role:<8} {c.model:<16} {'ok' if c.ok else 'FAILED: ' + str(c.error)[:80]}"
                         f"  ({c.steps} steps, {len(c.tool_calls)} tool calls, ${c.cost_nanos / 1e9:.4f})")
        llm.on_call = on_call

    check("intake")
    try:
        with con:  # all of intake lands, or none of it
            files = intake.load_folder(con, run_id, folder)
    except Killed:
        raise
    except Exception as e:
        stop(con, run_id, f"intake failed: {type(e).__name__}: {e}")
        raise

    if mapper is None:
        # A run is never 'done' without the money gate (SPEC §7 Reconciliation).
        reason = "no mapper: tables not parsed, money gate not run"
        stop(con, run_id, reason)
        return RunResult(run_id, "stopped", files, stop_reason=reason)

    if llm is not None:
        llm.begin_run(run_id)
    check("parse")
    try:
        answers = normalize.ask_mapper(con, run_id, mapper)   # model calls: no write is open
        with con:  # SPEC §3 phase 2 writes field_map and norm_* together
            parsed = normalize.write(con, run_id, answers)
            # A file in a format we do not read is a document not read: a person opens it, and the
            # decisions a note could change go to a person too (checks.careful_without)
            con.execute("INSERT INTO parse_problems (run_id, file_id, row_no, source_field, value, error) "
                        "SELECT run_id, file_id, NULL, 'format not read', name, 'document not read' FROM raw_files "
                        "WHERE run_id = ? AND kind = 'unknown'", (run_id,))
            # A table file with no rows read (an unclosed quote, a JSON file cut off): a table file
            # not read, for a person, holding the import (SPEC §8; decided 2026-11-29)
            for file_id, name, text in con.execute(
                    "SELECT f.file_id, f.name, d.text FROM raw_files f LEFT JOIN raw_docs d USING (run_id, file_id) "
                    "WHERE f.run_id = ? AND f.kind = 'table' AND f.row_count = 0 ORDER BY f.file_id", (run_id,)).fetchall():
                con.execute("INSERT INTO parse_problems (run_id, file_id, row_no, source_field, value, error) "
                            "VALUES (?, ?, NULL, NULL, ?, ?)",
                            (run_id, file_id, name, f"file not mapped: {intake.not_a_table(name, text)}"))
    except Killed:
        raise
    except Exception as e:
        save_llm_calls(con, run_id, llm)
        stop(con, run_id, f"parse failed: {type(e).__name__}: {e}")
        raise
    save_llm_calls(con, run_id, llm)
    read = None
    check("reading documents")
    if reader is not None:
        try:
            with con:
                read = read_docs(con, run_id, reader)
        except Killed:
            raise
        except Exception as e:
            save_llm_calls(con, run_id, llm)
            stop(con, run_id, f"reading documents failed: {type(e).__name__}: {e}")
            raise
        save_llm_calls(con, run_id, llm)

    # SPEC §3 phases 3 and 4: checks open cases, the investigator proposes.
    check("checks")
    # SPEC §9 Our existing data: read ours once (GET only) and keep it with the run. Without it
    # the export cannot be matched, so the run stops rather than risk duplicates of our clients.
    try:
        snapshot = our_data.read_snapshot(target, our_data.wanted_keys(con, run_id)) if target is not None else {}
    except (handover.HandoverFailed, RuntimeError) as e:
        reason = f"could not read our data: {e}"
        stop(con, run_id, reason)
        return RunResult(run_id, "stopped", files, parsed, stop_reason=reason)
    try:
        with con:
            our_data.save_snapshot(con, run_id, snapshot)
            cases = open_cases(con, run_id, checks.run(con, run_id, registry))
        agent = identity(con, run_id, registry) if identity else None
        if agent is not None and target is not None:  # SPEC §9 Access: lookups only, never a write
            agent.ours = our_data.lookup(target)
        asked = ask_proposals(con, run_id, cases, agent)
        with con:
            proposals = propose(con, run_id, asked)
    except Killed:
        raise
    except Exception as e:
        stop(con, run_id, f"checks failed: {type(e).__name__}: {e}")
        raise

    # SPEC §7 Reconciliation: any difference stops the run and nothing is written after it.
    gate = money_gate.decide(*money_gate.load(con, run_id))
    check("the money gate")
    explained = None
    if not gate.passed and money is not None and gate.verdict != "blocked":
        # SPEC §5 Money: only when reconciliation fails; it explains, it changes nothing
        check("explaining the difference")
        explained = money(con, run_id).explain(gate)
    point = next((p for p in gate.points if p.difference_pence != 0), gate.latest) if gate.points else None
    three = money_gate.three_way(
        [dict(r) for r in con.execute("SELECT * FROM norm_ledger WHERE run_id = ?", (run_id,))],
        [dict(r) for r in con.execute("SELECT * FROM norm_client_balances WHERE run_id = ?", (run_id,))],
        point.bank_pence if point else None, point.as_of if point else None)
    with con:
        save_gate(con, run_id, gate, explained, three)
    if not gate.passed:
        reason = gate.reason()
        if explained and explained.get("answer"):
            a, c = explained["answer"], explained["check"]
            reason += (f"; Money agent: {a['cause_type']}: {a['explanation']} "
                       f"[{', '.join(c.get('entries_found', []))}; code check: "
                       + ("the entries account for the whole difference" if c["explains_all"]
                          else "; ".join(c["problems"]) or f"{c['remaining_pence']}p still unexplained") + "]")
        stop(con, run_id, reason)
        return RunResult(run_id, "stopped", files, parsed, gate, reason, cases=case_list(con, run_id))

    # SPEC §3 phase 5: decision rules, then the journal.
    check("decisions")
    try:
        with con:
            decide(con, run_id, proposals, now)
    except Killed:
        raise
    except Exception as e:
        stop(con, run_id, f"decisions failed: {type(e).__name__}: {e}")
        raise
    # SPEC §7 Too many doubts: the decisions are kept (a person reads them on the run screen),
    # but nothing is staged or imported; `letmiga revert` clears the run. Cases sent to a person
    # only because a document was not read (checks.careful_without) are left out of the count:
    # their one cause is known and is a case of its own (decided 2026-11-29).
    careful = {p.case.case_id for p in proposals
               if any(str(w).startswith("not read: ") for w in p.case.finding.details.get("needs_person", []))}
    status = {cid: st for cid, st in con.execute("SELECT case_id, status FROM cases WHERE run_id = ?", (run_id,))
              if cid not in careful}
    doubts = rules.too_many_doubts(sum(st == "flagged" for st in status.values()), len(status))
    if doubts:
        stop(con, run_id, doubts)
        return RunResult(run_id, "stopped", files, parsed, gate, doubts, cases=case_list(con, run_id))

    # SPEC §3 phase 5: staging, then the conservation check. If it fails, the run is reverted.
    check("staging")
    try:
        with con:
            staged = staging.build(con, run_id, gate.unconfirmed)
            cons = staging.conservation(con, run_id)
    except Killed:
        raise
    except Exception as e:
        stop(con, run_id, f"staging failed: {type(e).__name__}: {e}")
        raise

    # SPEC §5 Verifier: once after writing, before the handover. It can only undo a change
    # (the case goes to a person); it can never add one.
    if cons.ok and verifier is not None:
        check("verification")
        answer, todo, err = verifier(con, run_id).review(cons.line())   # model call: no write open
        try:
            with con:
                if apply_verdict(con, run_id, answer, todo, err):
                    staged = staging.build(con, run_id, gate.unconfirmed)
                    cons = staging.conservation(con, run_id)
        except Killed:
            raise
        except Exception as e:
            stop(con, run_id, f"verification failed: {type(e).__name__}: {e}")
            raise

    if not cons.ok:
        reason = f"conservation check failed: {cons.line()}, lost {len(cons.lost)} rows, " \
                 f"table mismatch {cons.table_mismatch}"
        with con:
            staging.clear(con, run_id)
            con.execute("UPDATE runs SET status = 'reverted', stop_reason = ? WHERE run_id = ?", (reason, run_id))
        return RunResult(run_id, "reverted", files, parsed, gate, reason, staged, cons, case_list(con, run_id))

    with con:
        con.execute("UPDATE runs SET status = 'done' WHERE run_id = ?", (run_id,))
    # SPEC §3 phase 6, Import mode auto (the default): the import a person starts with Import, run
    # here at the end, through the same SPEC §8 guard. A blocked or failed import is recorded on the
    # handover and the run stays done, so it can be tried again (a person decides an unread file,
    # the target comes back). The kill switch forbids any further write: the run stops.
    if target is not None and auto_import:
        out = import_run(con, run_id, target, now, killed)
        if killed():
            stop(con, run_id, out["detail"])
            return RunResult(run_id, "stopped", files, parsed, gate, out["detail"], staged, cons, case_list(con, run_id))
    return RunResult(run_id, "done", files, parsed, gate, None, staged, cons, case_list(con, run_id))


def sent_line(sent: handover.Sent) -> str:
    return (f"{sum(sent.records.values())} records, {sent.tasks} review tasks; our data: {sent.created} new, "
            f"{sent.linked} already ours, {sent.filled} empty fields filled")


def unimport_run(con: sqlite3.Connection, run_id: str, target: handover.Target) -> dict:
    """SPEC §9: take one run's import back out of our data (the target undoes it from its log, newest
    first, and refuses if someone changed a record since). The run is then waiting to import again."""
    row = con.execute("SELECT status FROM handovers WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise ImportRefused(f"{run_id} was not imported")
    status, body = target.send("POST", "/ours/undo", {"run_id": run_id})
    if status != 200:
        raise ImportRefused(f"our data refused the undo: {body.get('error', status)} {body.get('records', '')}".strip())
    with con:
        con.execute("DELETE FROM handovers WHERE run_id = ?", (run_id,))
        con.execute("DELETE FROM import_ids WHERE run_id = ?", (run_id,))       # those records of ours are gone
        con.execute("UPDATE review_decisions SET imported_at = NULL WHERE run_id = ?", (run_id,))
    return body


def _restage(con: sqlite3.Connection, run_id: str) -> None:
    """Rebuild staging after a person's decision; the conservation check must still hold."""
    g = con.execute("SELECT details FROM money_gate WHERE run_id = ?", (run_id,)).fetchone()
    staging.build(con, run_id, json.loads(g[0]).get("unconfirmed", []) if g else [])
    cons = staging.conservation(con, run_id)
    if not cons.ok:
        raise review.Refused(f"the decision breaks the conservation check: {cons.line()}")


def review_decide(con: sqlite3.Connection, run_id: str, key: str, choice: str, person: str, now: str,
                  confirmed: bool = False) -> dict:
    """SPEC §13 To review: a person's decision, written by the orchestrator (CLAUDE.md rule 6) in one
    transaction with the staging rebuild: all of it, or nothing."""
    row = con.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None or row[0] != "done":
        raise review.Refused(f"{run_id} is not a finished run")
    with con:
        out = review.decide(con, run_id, key, choice, person, now, confirmed)
        _restage(con, run_id)
    return out


def review_undo(con: sqlite3.Connection, run_id: str, key: str) -> None:
    done = con.execute("SELECT imported_at FROM review_decisions WHERE run_id = ? AND item = ?", (run_id, key)).fetchone()
    if done and done[0]:
        raise review.Refused(f"{key} was imported at {done[0]}: it cannot be undone here")
    with con:
        review.undo(con, run_id, key)
        _restage(con, run_id)


def _after_import(con: sqlite3.Connection, run_id: str, sent: handover.Sent, now: str) -> None:
    """Keep the IDs our data gave, and mark the decisions this import carried."""
    with con:
        con.executemany("INSERT OR REPLACE INTO import_ids (run_id, source_table, source_id, our_id) VALUES (?, ?, ?, ?)",
                        [(run_id, t, s, o) for (t, s), o in sent.ids.items()])
        con.execute("UPDATE review_decisions SET imported_at = ? WHERE run_id = ? AND imported_at IS NULL "
                    "AND choice != 'hold'", (now, run_id))


def reviewed_pending(con: sqlite3.Connection, run_id: str) -> list[str]:
    return [k for (k,) in con.execute("SELECT item FROM review_decisions WHERE run_id = ? AND imported_at IS NULL "
                                      "AND choice != 'hold' ORDER BY item", (run_id,))]


def import_reviewed(con: sqlite3.Connection, run_id: str, target: handover.Target, now: str,
                    killed=lambda: False) -> dict:
    """SPEC §13 To review: after an import, send what people decided since: only the records those
    decisions touched, through the same §8 and §9 guards; close their review tasks."""
    prev = con.execute("SELECT status FROM handovers WHERE run_id = ?", (run_id,)).fetchone()
    if not prev or prev[0] != "sent":
        raise ImportRefused(f"{run_id} was not imported yet: Import sends everything decided so far")
    pending = reviewed_pending(con, run_id)
    if not pending:
        raise ImportRefused("no decision waits to be imported")
    gate = con.execute("SELECT passed FROM money_gate WHERE run_id = ?", (run_id,)).fetchone()
    why = handover.guard(bool(gate and gate[0]), staging.conservation(con, run_id).ok, killed()) \
        + handover.our_guard(con, run_id) + handover.unread_guard(con, run_id)
    if why:
        raise ImportRefused("import blocked: " + "; ".join(why))
    touched: set[tuple[str, str]] = set()
    close: list[tuple[str, str]] = []
    replace: set[tuple[str, str]] = set()
    for key in pending:
        it = review.item(con, run_id, key)
        recs = {tuple(r.split(":", 1)) for r in it.records}
        recs |= {(t, i) for t, i in con.execute("SELECT target_table, target_id FROM journal WHERE run_id = ? AND case_id = ?",
                                               (run_id, key))}
        touched |= recs
        close += sorted(recs)
        choice = con.execute("SELECT choice FROM review_decisions WHERE run_id = ? AND item = ?", (run_id, key)).fetchone()[0]
        if choice == "take_export":
            replace |= {tuple(r.split(":", 1)) for r in it.records}
    try:
        sent = handover.send(con, run_id, target, killed, now, only=touched, replace=frozenset(replace), close=close)
    except handover.HandoverFailed as e:
        raise ImportRefused(f"import of decisions failed: {e}") from e
    _after_import(con, run_id, sent, now)
    waiting, held = review.counts(con, run_id)
    with con:
        con.execute("UPDATE handovers SET records_sent = records_sent + ?, tasks_sent = ?, ours_created = "
                    "COALESCE(ours_created, 0) + ?, ours_linked = COALESCE(ours_linked, 0) + ?, ours_filled = "
                    "COALESCE(ours_filled, 0) + ?, detail = detail || ? WHERE run_id = ?",
                    (sum(sent.records.values()), waiting + held, sent.created, sent.linked, sent.filled,
                     f"; then {len(pending)} decisions: " + sent_line(sent), run_id))
    return {"decisions": len(pending), "records_sent": sum(sent.records.values()), "created": sent.created,
            "waiting": waiting, "held": held}


class ImportRefused(Exception):
    """The run cannot be imported at all (not finished, or already imported)."""


def import_run(con: sqlite3.Connection, run_id: str, target: handover.Target, now: str,
               killed=lambda: False) -> dict:
    """SPEC §3 Import mode, manual: phase 6 started by a person on a finished run. The same SPEC §8
    guard as the automatic handover: money gate passed, conservation holds, kill switch off.
    A blocked or failed import is recorded and may be tried again; the sandbox keeps one copy."""
    row = con.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise ImportRefused(f"no run {run_id}")
    if row[0] != "done":
        raise ImportRefused(f"{run_id} is {row[0]}: only a finished run can be imported")
    prev = con.execute("SELECT status FROM handovers WHERE run_id = ?", (run_id,)).fetchone()
    if prev and prev[0] == "sent":
        raise ImportRefused(f"{run_id} is already imported")
    gate = con.execute("SELECT passed FROM money_gate WHERE run_id = ?", (run_id,)).fetchone()
    why = handover.guard(bool(gate and gate[0]), staging.conservation(con, run_id).ok, killed()) \
        + handover.our_guard(con, run_id) + handover.unread_guard(con, run_id)
    if why:
        save_handover(con, run_id, target, "blocked", handover.Sent(), "import blocked: " + "; ".join(why))
    else:
        try:
            sent = handover.send(con, run_id, target, killed, now)
        except handover.HandoverFailed as e:
            save_handover(con, run_id, target, "failed", handover.Sent(), f"import failed: {e}")
        else:
            save_handover(con, run_id, target, "sent", sent,
                          sent_line(sent))
            _after_import(con, run_id, sent, now)
    status, records_sent, tasks_sent, detail = con.execute(
        "SELECT status, records_sent, tasks_sent, detail FROM handovers WHERE run_id = ?", (run_id,)).fetchone()
    return {"status": status, "records_sent": records_sent, "tasks_sent": tasks_sent, "detail": detail}


def apply_verdict(con: sqlite3.Connection, run_id: str, answer: dict | None, todo: list[dict],
                  error: str | None) -> list[str]:
    """SPEC §6 Verifier: an `unjustified` change is reverted and its records flagged. Here a
    change is its case's decision, so the case's journal rows go and the case is flagged.
    Returns the case ids reverted. Caller owns the transaction."""
    by_change = {t["change_id"]: t["case_id"] for t in todo}
    issues = list((answer or {}).get("issues", []))
    reverted: list[str] = []
    checked = (answer or {}).get("checked", [])
    seen = set()
    for c in checked:
        cid = by_change.get(c["change_id"])
        if cid is None:
            issues.append(f"{c['change_id']} is not one of the changes to check")
            continue
        seen.add(c["change_id"])
        if c["finding"] != "unjustified" or cid in reverted:
            continue
        con.execute("DELETE FROM journal WHERE run_id = ? AND case_id = ?", (run_id, cid))
        con.execute("UPDATE cases SET status = 'flagged' WHERE run_id = ? AND case_id = ?", (run_id, cid))
        con.execute("UPDATE proposals SET outcome = 'reverted' WHERE run_id = ? AND case_id = ? AND outcome = 'applied'",
                    (run_id, cid))
        (n,) = con.execute("SELECT COUNT(*) FROM proposals WHERE run_id = ?", (run_id,)).fetchone()
        con.execute("""INSERT INTO proposals (run_id, proposal_id, case_id, agent, model, action, payload, rationale,
                                              rule_applied, outcome)
                       VALUES (?, ?, ?, 'verifier', NULL, 'flag', ?, ?, ?, 'flagged')""",
                    (run_id, f"P-{n + 1:04d}", cid, json.dumps(c), c.get("note") or "",
                     f"SPEC §6 Verifier: unjustified: {c.get('note') or 'no note'}"))
        reverted.append(cid)
    missed = [t["change_id"] for t in todo if t["change_id"] not in seen]
    if missed and answer is not None:
        issues.append("not checked: " + ", ".join(missed))
    verdict = "error" if answer is None else ("revert" if reverted else "ok")
    con.execute("INSERT OR REPLACE INTO verifications (run_id, verdict, checked, issues, reverted, error) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, verdict, json.dumps(checked), json.dumps(issues), json.dumps(reverted), error))
    return reverted


def save_handover(con: sqlite3.Connection, run_id: str, target: handover.Target, status: str,
                  sent: handover.Sent, detail: str) -> None:
    with con:
        con.execute("INSERT OR REPLACE INTO handovers (run_id, target, status, records_sent, tasks_sent, detail, "
                    "ours_created, ours_linked, ours_filled) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, target.name, status, sum(sent.records.values()), sent.tasks, detail,
                     sent.created, sent.linked, sent.filled))


# --- phases 3 to 5 ----------------------------------------------------------------------

@dataclass
class OpenCase:
    case_id: str
    finding: checks.Finding


@dataclass
class Proposal:
    proposal_id: str
    case: OpenCase
    body: dict            # SPEC §6 Identity response
    problems: list[str]   # SPEC §6 code checks that failed


def open_cases(con: sqlite3.Connection, run_id: str, findings: list[checks.Finding]) -> list[OpenCase]:
    """Phase 3 writes: one case per finding, its records and its evidence."""
    out = []
    n_ev = 0
    for i, f in enumerate(findings, start=1):
        case_id = f"C-{i:04d}"
        con.execute("INSERT INTO cases (run_id, case_id, case_type, status, opened_by) VALUES (?, ?, ?, 'open', 'checks')",
                    (run_id, case_id, f.case_type))
        for rec in f.records:
            table, rid = rec.split(":", 1)
            con.execute("INSERT INTO case_records (run_id, case_id, table_name, record_id) VALUES (?, ?, ?, ?)",
                        (run_id, case_id, table, rid))
        for e in f.evidence:
            n_ev += 1
            con.execute("INSERT INTO evidence (run_id, evidence_id, case_id, kind, ref, summary) VALUES (?, ?, ?, ?, ?, ?)",
                        (run_id, f"EV-{n_ev:04d}", case_id, e.kind, e.ref, e.summary))
        out.append(OpenCase(case_id, f))
    return out


# Register cases state a register's answer; there is nothing for the investigator to weigh.
NOT_FOR_IDENTITY = {"company_not_active", "company_not_found", "company_number_mismatch", "epc_expired",
                    "registry_silent",
                    # client money: facts of the ledger, never for an agent to weigh or change
                    "negative_client_balance", "client_balance_mismatch", "unprotected_deposit",
                    "deposit_mismatch",
                    "document_not_read", "table_not_read", "columns_not_carried",
                    "instruction_in_cell",   # SPEC §8: logged by code; the text never reaches an agent as a case
                    # SPEC §9 Our existing data: code links by strong key; doubts go to a person.
                    # maybe_in_ours goes to the agent: it may look ours up and recommend.
                    "in_ours", "differs_from_ours", "ours_duplicate"}


@dataclass
class Asked:
    case: OpenCase
    body: dict
    problems: list[str]
    agent: str
    model: str | None


def db_lock():
    from .db import LOCK
    return LOCK


def ask_identity(identity, c: OpenCase) -> Asked:
    """One case to the Identity agent. Runs in a worker thread; reads only."""
    from .llm import LLMError
    f = c.finding
    model = ":".join(identity.client.model_for("identity"))
    try:
        body, seen = identity.propose(f)
    except LLMError as e:  # SPEC §5: no usable answer after the one retry -> the case is flagged
        body = {"action": "flag", "records": f.records, "survivor": None, "changes": [],
                "rationale": f"the Identity agent gave no usable answer: {e}", "evidence": [],
                "confidence": "low", "missing": None}
        return Asked(c, body, [], "identity", model)
    return Asked(c, body, rules.identity_problems(body, f, known=seen), "identity", model)


def ask_proposals(con: sqlite3.Connection, run_id: str, cases: list[OpenCase], identity=None) -> list[Asked]:
    """Phase 4, first half: one proposal per case, from the Identity agent when there is one,
    else from the code stand-in. Reads only: no write is open while the model works. Cases are
    independent, so the agent's cases run a few at a time (config [parallel] identity); the
    answers keep the case order, so ids and the journal do not depend on timing."""
    from concurrent.futures import ThreadPoolExecutor
    out: dict[str, Asked] = {}
    links: dict[str, dict[str, int]] = {}
    for_agent = [c for c in cases if identity is not None and c.finding.case_type not in NOT_FOR_IDENTITY]
    for c in cases:
        if c in for_agent:
            continue
        f = c.finding
        table = f.records[0].split(":", 1)[0]
        if table not in links:
            links[table] = journal.link_counts(con, run_id, table)
        body = investigate.rules_identity(f, links[table])
        out[c.case_id] = Asked(c, body, rules.identity_problems(body, f), "rules", None)
    if for_agent:
        with ThreadPoolExecutor(max_workers=identity.client.parallel("identity")) as pool:
            futures = [pool.submit(ask_identity, identity, c) for c in for_agent]
            try:
                for c, fut in zip(for_agent, futures):
                    out[c.case_id] = fut.result()   # a Killed in any worker stops the phase here
            except BaseException:
                for fut in futures:
                    fut.cancel()
                raise
    return [out[c.case_id] for c in cases]


def propose(con: sqlite3.Connection, run_id: str, asked: list[Asked]) -> list[Proposal]:
    """Phase 4, second half: write the proposals. Caller owns the transaction."""
    out = []
    for i, a in enumerate(asked, start=1):
        c, body, problems = a.case, a.body, a.problems
        pid = f"P-{i:04d}"
        con.execute(
            """INSERT INTO proposals (run_id, proposal_id, case_id, agent, model, action, payload, rationale)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, pid, c.case_id, a.agent, a.model, body["action"], json.dumps(body), body["rationale"]),
        )
        con.execute("UPDATE cases SET status = 'proposed' WHERE run_id = ? AND case_id = ?", (run_id, c.case_id))
        out.append(Proposal(pid, c, body, problems))
    return out


def decide(con: sqlite3.Connection, run_id: str, proposals: list[Proposal], now: str) -> None:
    """Phase 5: SPEC §7 rules decide each proposal; applied ones go to the journal."""
    for p in proposals:
        f, body = p.case.finding, p.body
        if body["action"] == "merge" and f.details.get("merge_basis"):
            d = rules.note_and_data(body["records"], body.get("survivor"), f.details)
        elif body["action"] == "merge":
            d = rules.merge(body["records"], f.strong_keys, f.conflicts)
        elif body["action"] == "keep_separate":
            d = rules.keep_separate(f.strong_keys)
        elif body["action"] == "split":
            into = next((c["into"] for c in body.get("changes", []) if c.get("field") == "full_name"), [])
            d = rules.split(f.details.get("cell", ""), into)
        elif body["action"] == "set_field":
            d = rules.set_field(body.get("changes", []), [e.kind for e in f.evidence], f.case_type)
            if d.apply:  # the value it starts from must be the one in the record (SPEC §6 code check)
                wrong = rules.set_field_mismatch(con, run_id, body["records"][0], body.get("changes", []))
                if wrong:
                    d = rules.Decision(False, "SPEC §6 code checks", wrong)
        elif body["action"] == "link":
            d = rules.link(body["records"], f.strong_keys, f.details.get("our_id"), body.get("survivor"))
        elif body["action"] == "flag":
            d = rules.Decision(False, "SPEC §6 Identity flag", body["rationale"])
        else:
            d = rules.Decision(False, "SPEC §7", f"action {body['action']!r} has no rule yet")
        doubts = f.details.get("needs_person") or []
        if doubts and body["action"] != "flag":
            # SPEC §7: text that conflicts with the data, or a choice the export cannot make, goes to
            # a person whatever the investigator proposed
            d = rules.Decision(False, "SPEC §7 Text only / §11 #4", "a person must decide: " + "; ".join(doubts))
        overruled = f.details.get("note_overruled") or []
        if d.apply and overruled:  # SPEC §7 Text only, decisions 2026-11-29: say which note the data overruled
            d = rules.Decision(True, d.rule, d.reason + "; " + "; ".join(overruled))
        if d.rule == "SPEC §7 Money":  # always flagged, with the recommendation and its basis
            d = rules.Decision(False, d.rule, f"{d.reason}; recommendation: {body['rationale']}")
        if p.problems:  # a failed code check always flags; the reason keeps what the check found
            rule_words = [d.reason] if not d.apply else []
            found = [c for c in f.conflicts if not any(c in w for w in rule_words)]
            d = rules.Decision(False, "SPEC §6 code checks", "; ".join(p.problems + found + rule_words))
        if not d.apply:
            outcome, status = "flagged", "flagged"
        elif body["action"] == "merge":
            journal.merge(con, run_id, p.case.case_id, body["records"], body["survivor"], "code", d.rule, now)
            outcome, status = "applied", "applied"
        elif body["action"] == "link":
            table, rid = body["records"][0].split(":", 1)
            journal.write(con, run_id, p.case.case_id, "link", table, rid, "our_id", None,
                          {"our_id": f.details["our_id"], "version": f.details["version"],
                           "matched_by": f.details["matched_by"]}, "code", d.rule, now)
            outcome, status = "applied", "applied"
        elif body["action"] == "split":
            into = next(c["into"] for c in body["changes"] if c.get("field") == "full_name")
            journal.split_person(con, run_id, p.case.case_id, body["records"][0], into, "code", d.rule, now)
            outcome, status = "applied", "applied"
        elif body["action"] == "set_field" and body["changes"]:
            table, rid = body["records"][0].split(":", 1)
            for c in body["changes"]:
                journal.write(con, run_id, p.case.case_id, "set_field", table, rid, c["field"], c["from"], c["to"],
                              "code", d.rule, now)
            outcome, status = "applied", "applied"
        else:  # keep_separate, or set_field with nothing to set: a decision with no change
            outcome, status = "accepted", "no_action"
        con.execute("UPDATE proposals SET outcome = ?, rule_applied = ? WHERE run_id = ? AND proposal_id = ?",
                    (outcome, f"{d.rule}: {d.reason}", run_id, p.proposal_id))
        con.execute("UPDATE cases SET status = ? WHERE run_id = ? AND case_id = ?", (status, run_id, p.case.case_id))


def llm_list(con: sqlite3.Connection, run_id: str) -> list[tuple]:
    return [(r, f"{p}:{m}", bool(ok), c, e) for r, p, m, ok, c, e in con.execute(
        "SELECT role, provider, model, ok, cost_nanos, error FROM llm_calls WHERE run_id = ? ORDER BY call_id",
        (run_id,))]


def facts_count(con: sqlite3.Connection, run_id: str) -> facts.ReadResult | None:
    rows = con.execute("SELECT is_instruction, status, COUNT(DISTINCT substr(fact_id, 1, 7)) FROM facts "
                       "WHERE run_id = ? GROUP BY 1, 2", (run_id,)).fetchall()
    if not rows:
        return None
    r = facts.ReadResult()
    for instr, status, n in rows:
        if instr:
            r.attempts += n
        else:
            r.kept += n
            r.linked += n if status == "current" else 0
    return r


def case_list(con: sqlite3.Connection, run_id: str) -> list[tuple[str, str, str]]:
    return [tuple(r) for r in con.execute(
        "SELECT case_id, case_type, status FROM cases WHERE run_id = ? ORDER BY case_id", (run_id,))]


def save_gate(con: sqlite3.Connection, run_id: str, g: money_gate.GateResult, explained: dict | None = None,
              three: dict | None = None) -> None:
    bad = [p for p in g.points if p.difference_pence != 0]
    shown = bad[0] if bad else g.latest
    details = {
        "points": [{"as_of": p.as_of, "ledger_pence": p.ledger_pence, "bank_pence": p.bank_pence,
                    "difference_pence": p.difference_pence} for p in g.points],
        "blocked_by": g.blocked_by,
        "unconfirmed": g.unconfirmed,
        "ledger_period": g.ledger_period,
        "money_agent": explained,
        "three_way": three,
    }
    con.execute(
        """INSERT INTO money_gate (run_id, passed, verdict, coverage, as_of, ledger_pence, bank_pence,
                                   difference_pence, unconfirmed_count, unconfirmed_pence, details)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (run_id, int(g.passed), g.verdict, g.coverage,
         shown.as_of if shown else None, shown.ledger_pence if shown else None,
         shown.bank_pence if shown else None, shown.difference_pence if shown else None,
         len(g.unconfirmed), g.unconfirmed_pence, json.dumps(details)),
    )
