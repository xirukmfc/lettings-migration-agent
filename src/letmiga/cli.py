"""letmiga run <folder>  — process one handover folder. Exit code 1 when the run stopped.
letmiga watch          — wait for new folders in inbox/ and process each one (SPEC §3 trigger).
letmiga eval           — score the pipeline against the generator's answer file (SPEC §12)."""

import argparse
import signal
import sys
from pathlib import Path

from . import db, normalize, orchestrator, watch

DEFAULT_DB = Path("state/letmiga.db")
DEFAULT_INBOX = Path("inbox")
DEFAULT_PORT = 8765


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="letmiga", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="process one handover folder")
    run.add_argument("folder", type=Path)
    w = sub.add_parser("watch", help="wait for new folders in the inbox and process each one")
    w.add_argument("--inbox", type=Path, default=DEFAULT_INBOX)
    w.add_argument("--interval", type=float, default=2.0, help="seconds between looks")
    w.add_argument("--settle", type=float, default=3.0, help="seconds a folder must stay unchanged")
    e = sub.add_parser("eval", help="run the pipeline on generated packages and score it (SPEC §12)")
    e.add_argument("--format", default="format1")
    e.add_argument("--no-history", action="store_true", help="do not append to eval/history.csv")
    e.add_argument("-v", "--verbose", action="store_true", help="one line per planted error")
    e.add_argument("--repeat", type=int, default=1, help="run the eval N times and report how steady it is")
    sb = sub.add_parser("sandbox", help="start the target sandbox: the buyer's system (SPEC §9)")
    sb.add_argument("--port", type=int, default=DEFAULT_PORT)
    sb.add_argument("--db", type=Path, default=Path("state/sandbox.db"))
    sb.add_argument("--ours", type=Path, default=None,
                    help="load our existing data from this JSON (e.g. generated/ours.json); replaces what is there")
    u = sub.add_parser("ui", help="the run screen in the browser (SPEC §13)")
    u.add_argument("--port", type=int, default=8700)
    u.add_argument("--db", type=Path, default=DEFAULT_DB)
    u.add_argument("--target", default=None,
                   help=f"where Import sends (default $LETMIGA_TARGET or http://127.0.0.1:{DEFAULT_PORT})")
    for name, about in (("import", "import one finished run into our data (SPEC §3 Import mode, manual)"),
                        ("unimport", "take one run's import back out of our data (SPEC §9)")):
        im = sub.add_parser(name, help=about)
        im.add_argument("run_id")
        im.add_argument("--db", type=Path, default=DEFAULT_DB)
        im.add_argument("--target", default=None,
                        help=f"target sandbox URL (default $LETMIGA_TARGET or http://127.0.0.1:{DEFAULT_PORT})")
    rv = sub.add_parser("revert", help="roll back one run: delete its journal rows and rebuild staging (SPEC §4)")
    rv.add_argument("run_id")
    rv.add_argument("--db", type=Path, default=DEFAULT_DB)
    k = sub.add_parser("kill", help="kill switch: stop every run now and forbid writes (SPEC §8)")
    k.add_argument("--off", action="store_true", help="release the switch")
    k.add_argument("--status", action="store_true", help="only show whether it is on")
    k.add_argument("--db", type=Path, default=DEFAULT_DB)
    for p in (run, w):
        p.add_argument("--registry", choices=["auto", "replay", "live"], default="auto",
                       help="external registers: auto (default) = live when COMPANIES_HOUSE_API_KEY and "
                            "EPC_API_TOKEN are set, else replay; replay = recorded answers; live = the services")
        p.add_argument("--registry-file", type=Path, default=Path("generated/registry.json"),
                       help="recorded register answers for replay mode")
        p.add_argument("--target", default=None,
                       help=f"target sandbox URL (default $LETMIGA_TARGET or http://127.0.0.1:{DEFAULT_PORT})")
        p.add_argument("--db", type=Path, default=DEFAULT_DB)
        p.add_argument("--import", dest="import_mode", choices=["manual", "auto"], default="auto",
                       help="auto (default): import at the end of the run; manual: the run waits at staging for Import")
        p.add_argument("--field-map", type=Path,
                       help="saved Mapper responses (JSON); stand-in until the Mapper exists")
    e.add_argument("--field-map", type=Path,
                   help="saved Mapper responses (JSON); stand-in until the Mapper exists")
    args = ap.parse_args(argv)

    if args.cmd == "sandbox":
        from . import sandbox
        import json
        ours = json.loads(args.ours.read_text(encoding="utf-8")) if args.ours else None
        server = sandbox.serve(args.port, args.db, ours)
        print(f"target sandbox on http://127.0.0.1:{args.port}  (storage {args.db}"
              + (f", our data from {args.ours}" if args.ours else "") + "); Ctrl+C to stop")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("sandbox stopped")
        return 0

    if args.cmd in ("ui", "import", "unimport"):
        import os
        from . import handover
        from .killswitch import KillSwitch
        target = handover.http_target(args.target or os.environ.get("LETMIGA_TARGET")
                                      or f"http://127.0.0.1:{DEFAULT_PORT}")

        def import_now(run_id: str) -> dict:  # SPEC §3 Import mode, manual
            return orchestrator.import_run(db.connect(args.db), run_id, target, watch.utc_now(),
                                           KillSwitch(args.db.parent))

        def import_reviewed_now(run_id: str) -> dict:  # SPEC §13 To review: what people decided since
            return orchestrator.import_reviewed(db.connect(args.db), run_id, target, watch.utc_now(),
                                                KillSwitch(args.db.parent))

    if args.cmd == "unimport":
        try:
            u = orchestrator.unimport_run(db.connect(args.db), args.run_id, target)
        except orchestrator.ImportRefused as e:
            print(f"REFUSED: {e}")
            return 1
        print(f"took {args.run_id} back out of our data: {u['removed']} records removed, {u['restored']} fields restored")
        return 0

    if args.cmd == "import":
        try:
            h = import_now(args.run_id)
        except orchestrator.ImportRefused as e:
            print(f"REFUSED: {e}")
            return 1
        print(f"import of {args.run_id}: {h['status']}, {h['detail']}")
        return 0 if h["status"] == "sent" else 1

    if args.cmd == "ui":
        from . import ui
        server = ui.serve(args.port, args.db, watch.utc_now, import_now, import_reviewed_now)
        print(f"run screen on http://127.0.0.1:{args.port}  (database {args.db}); Ctrl+C to stop")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("run screen stopped")
        return 0

    if args.cmd == "revert":
        from .revert import RevertRefused, revert_run
        try:
            r = revert_run(db.connect(args.db), args.run_id, watch.utc_now())
        except RevertRefused as e:
            print(f"REFUSED: {e}")
            return 1
        print(f"REVERTED {r.run_id}: {r.changes_removed} journal changes removed, {r.cases_reverted} cases reverted, "
              f"staging rebuilt from the export")
        return 0

    if args.cmd == "kill":
        from .killswitch import KillSwitch
        ks = KillSwitch(args.db.parent)
        if args.off:
            try:
                ks.off()
            except OSError as e:
                print(f"could not release the kill switch ({ks.path}): {e.strerror}; it stays ON")
                return 1
        elif not args.status:
            ks.on("pressed from the command line")
        print(f"kill switch is {'ON: no run continues, nothing is written' if ks.is_on() else 'off'}")
        return 0

    if args.cmd == "eval":
        from . import evaluate  # reads the answer file; agent code never imports it
        return evaluate.main(args.format, args.field_map, not args.no_history, args.verbose, args.repeat)

    con = db.connect(args.db)
    from . import llm as llm_mod, registry as registry_mod
    env = llm_mod.load_env()
    mode, why = registry_mod.pick_mode(args.registry, env)
    reg = registry_mod.live(env) if mode == "live" else registry_mod.replay(args.registry_file)
    say(f"registers: {mode} ({why})")
    if mode == "replay" and not Path(args.registry_file).exists():
        # SPEC §7 Registry silent: every register check would be silent and go to a person; say why now
        say(f"warning: no recorded register answers at {args.registry_file}: every Companies House and EPC "
            "check will be silent and go to a person. Run the generator first, pass --registry-file, or set "
            "both register keys for the live registers")
    from .killswitch import KillSwitch
    killed = KillSwitch(args.db.parent)
    import os
    from . import handover
    target = handover.http_target(args.target or os.environ.get("LETMIGA_TARGET")
                                  or f"http://127.0.0.1:{DEFAULT_PORT}")
    try:
        mapper, client = make_mapper(args.field_map, session=watch.utc_now().replace(":", "").replace("+0000", "Z"))
    except Exception as e:  # e.g. no LLM key: say so plainly, write nothing
        print(f"STOPPED before start: {e}")
        return 1
    if args.cmd == "watch":
        # Lines reach a log file at once, and a plain `kill` stops the watcher like Ctrl+C.
        sys.stdout.reconfigure(line_buffering=True)
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            watch.watch(con, args.inbox, mapper, report, interval=args.interval, settle=args.settle, llm=client,
                        reader=make_reader(client), target=target, killed=killed, registry=reg,
                        identity=make_identity(client), progress=say, money=make_money(client),
                        verifier=make_verifier(client), auto_import=args.import_mode == "auto")
        except KeyboardInterrupt:
            print("stopped watching")
        return 0

    # Wall-clock time is read here, at the edge, and passed in (CLAUDE.md rule 17).
    if killed():
        print(f"STOPPED before start: kill switch is on ({killed.path}); release it with: uv run letmiga kill --off")
        return 1
    res = orchestrator.run_folder(con, args.folder, watch.utc_now(), mapper, llm=client, reader=make_reader(client),
                                  target=target, killed=killed, registry=reg, identity=make_identity(client),
                                  progress=say, money=make_money(client), verifier=make_verifier(client),
                                  auto_import=args.import_mode == "auto")
    print(f"db {args.db}")
    return report(res)


def make_mapper(field_map: Path | None, session: str | None = None):
    """Saved Mapper answers (offline, tests) or the Mapper agent through the LLM client."""
    if field_map:
        return normalize.fixture_mapper(field_map), None
    from . import llm
    from .agents.mapper import LLMMapper
    client = llm.LLMClient()
    client.session = session
    return LLMMapper(client), client


def say(line: str) -> None:
    """Progress as the run goes, so a long run is never silent."""
    print(line, flush=True)


def make_identity(client):
    """The Identity agent, made per run: none when the run is offline (--field-map)."""
    if client is None:
        return None
    from .agents.identity import LLMIdentity
    return lambda con, run_id, registry: LLMIdentity(client, con, run_id, registry)


def make_money(client):
    """The Money agent, made per run when reconciliation fails: none when offline."""
    if client is None:
        return None
    from .agents.money import LLMMoney
    return lambda con, run_id: LLMMoney(client, con, run_id)


def make_verifier(client):
    """The Verifier, made per run: none when offline."""
    if client is None:
        return None
    from .agents.verifier import LLMVerifier
    return lambda con, run_id: LLMVerifier(client, con, run_id)


def make_reader(client):
    """The Reader needs a model: none when the run is offline (--field-map)."""
    if client is None:
        return None
    from .agents.reader import LLMReader
    return LLMReader(client)


def report(res: orchestrator.RunResult) -> int:
    print(f"{res.run_id}, {len(res.files)} files")
    for f in res.files:
        rows = f"{f.row_count} rows" if f.kind == "table" else f.kind
        print(f"  {f.file_id}  {f.name:<32} {rows}")
    if res.llm_calls:
        cost = sum(c[3] for c in res.llm_calls) / 1e9
        print(f"llm: {len(res.llm_calls)} calls, ${cost:.4f}")
        for role, model, ok, _, err in res.llm_calls:
            print(f"  {role:<9} {model:<28} {'ok' if ok else 'FAILED ' + str(err)}")
    if res.read:
        r = res.read
        print(f"documents: {r.kept} facts ({r.linked} linked to records), "
              f"{r.attempts} instruction attempts logged, not followed")
    if res.parse:
        print("normalised:")
        for table, n in res.parse.counts.items():
            print(f"  norm_{table:<16} {n}")
        print(f"problems: {len(res.parse.problems)}")
        for p in res.parse.problems[:20]:
            print(f"  {p.file_id} row {p.row_no} {p.source_field!r}: {p.error}")
    if res.gate:
        g = res.gate
        print(f"money gate: {g.verdict}, coverage {g.coverage}, ledger period {g.ledger_period}")
        for p in g.points:
            print(f"  as of {p.as_of}: ledger {p.ledger_pence}p, bank {p.bank_pence}p, "
                  f"difference {p.difference_pence}p")
        if g.unconfirmed:
            print(f"  {len(g.unconfirmed)} entries after the statement date, {g.unconfirmed_pence}p, "
                  f"not confirmed by the bank")
        for b in g.blocked_by:
            print(f"  blocked: {b}")
    if res.cases is not None:
        print(f"cases: {len(res.cases)}")
        for case_id, case_type, status in res.cases:
            print(f"  {case_id}  {case_type:<20} {status}")
    if res.staged:
        print("staging (clean / flagged / merged):")
        for t in res.staged.clean:
            print(f"  stg_{t:<16} {res.staged.clean[t]:>5} / {res.staged.flagged[t]} / {res.staged.merged[t]}")
    if res.conservation:
        c = res.conservation
        print(f"conservation: {c.line()} -> {'ok' if c.ok else 'FAILED'}")
    if res.handover:
        h = res.handover
        print(f"handover to {h['target']}: {h['status']}, {h['records_sent']} records, "
              f"{h['tasks_sent']} review tasks")
        if h["status"] != "sent":  # the run is done; Import on the run screen tries again
            print(f"  {h['detail']}")
    # The result goes last, where it is seen. Exit code 1 when the run did not finish.
    print()
    if res.status in ("stopped", "reverted"):
        print(f"{res.status.upper()} {res.run_id}: {res.stop_reason}")
        return 1
    print(f"DONE {res.run_id}")
    return 0
