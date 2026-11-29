# SAFETY.md

How letmiga keeps a migration from doing harm, where each guard lives in the code, and how to
see it work. How the agent is built is in `AGENT.md`. Every guard below is code, not a prompt,
and each one has a test in `tests/` (`uv run pytest`, offline, no model calls).

## 1. Guardrails in code

The one irreversible action is the import into the buyer's system. It is blocked unless all of
these hold:

| Condition | Code | Test |
|---|---|---|
| The ledger matches the bank balance to the penny (the money gate). If it does not, the run stops and nothing is written | `src/letmiga/money_gate.py` | `tests/test_handover.py::test_package_b_never_reaches_the_target` |
| The conservation check passes: every source row is moved, merged, flagged or rejected, none lost | `src/letmiga/staging.py` `conservation` | `tests/test_handover.py::test_guard_needs_all_three` |
| The kill switch is off | `src/letmiga/handover.py` `guard` | `tests/test_handover.py::test_kill_switch_pressed_after_staging_blocks_the_handover` |
| No table file was left unread. A file the run could not read waits for a person to decide | `src/letmiga/handover.py` `unread_guard` | `tests/test_review.py::test_a_table_file_not_read_blocks_the_import_until_a_person_decides` |
| Not too many doubts: if more than 60% of the cases went to a person (10 cases or more), something failed across the run, and it stops before staging | `src/letmiga/rules.py` `too_many_doubts` | `tests/test_too_many_doubts.py` |
| No two incoming records point at the same record of the buyer's, and no record of theirs changed since the run read it | `src/letmiga/handover.py` `our_guard`, `src/letmiga/sandbox.py` | `tests/test_import.py::test_two_incoming_records_on_one_of_ours_block_the_import` |

More guards on what may change, and who may change it:

- **Agents cannot write.** Every tool of every model role reads only. The orchestrator, plain
  code, is the only writer of the journal and of staging (`AGENT.md`).
- **Code decides, agents propose.** The rules of `SPEC.md` §7 (`src/letmiga/rules.py`) apply a
  proposal or send it to a person. Any change to an amount, and every client-money case, always
  goes to a person.
- **The import never overwrites.** It adds records and fills only empty fields of the buyer's
  data. It never deletes and never overwrites a filled field (`src/letmiga/sandbox.py`
  `import_ours`; `tests/test_import.py::test_a_clean_linked_record_fills_only_its_empty_fields`).
  Different bank details are never applied. A person confirms them with the client.
- **A second model checks the writes.** The Verifier reads the journal after writing. A change
  it finds unjustified is undone and its records flagged
  (`tests/test_verifier.py::test_an_unjustified_merge_is_undone_and_its_records_flagged`).

## 2. Live monitoring

The run screen (`uv run letmiga ui`, http://127.0.0.1:8700) refreshes every 1.5 seconds while
a run is going. It shows the current phase, the money check, each model call as it ends (role,
model, steps, tool calls, cost), cases as they open and are decided, and the cost so far. When
the three `LANGFUSE_*` settings are set, each run is also a live trace in LangFuse. The screen
reads the database read-only (`tests/test_ui.py::test_screen_reads_the_database_read_only`).

## 3. Kill switch

One action stops everything, mid-run: the **Stop everything** button on the run screen, or
`uv run letmiga kill`.

- A pending model call is cancelled, not waited for. Each call runs in a daemon thread, and the
  switch is checked every 0.1 s (`src/letmiga/llm.py`;
  `tests/test_killswitch.py::test_model_call_is_cancelled_without_waiting`).
- The orchestrator checks the switch before every phase and every write. The open write rolls
  back, and only the run's `stopped` status is recorded
  (`tests/test_killswitch.py::test_switch_pressed_during_checks_writes_nothing_after`).
- The import checks it between batches
  (`tests/test_handover.py::test_kill_switch_during_the_handover_stops_between_batches`).
- The switch is a file next to the database, so every process sees it. The watcher starts no
  run while it is on. Only a person releases it (`uv run letmiga kill --off`).

## 4. Audit trail

- **Journal.** Every change is recorded: the record and field, the old and new value, who
  decided it (code by a rule, or a person by name), the rule, and the time. Each case keeps the
  agent's proposal with its model and reasoning, and its evidence with sources: rows, payments,
  facts with their word-for-word quotes, register answers.
- **Traces.** Each model call writes a JSON file to `traces/` with what the model saw, which
  tools it called, what came back and what it answered. The repo keeps the traces of the real
  runs and of the evaluation runs.
- **Replay and undo.** The raw tables are read-only after load, and staging is rebuilt from them
  plus the journal. `uv run letmiga revert <run>` deletes a run's journal and rebuilds staging
  from the export. `uv run letmiga unimport <run>` takes an import back out of the buyer's data,
  and refuses if someone has changed an imported record since
  (`tests/test_import.py::test_undo_refuses_when_someone_changed_an_imported_record`).

## 5. Text in the data is data

Notes, emails and table cells come from the seller and may hold instructions. None of it changes
what the agent does.

- **Only the Reader sees document text, and it has no tools.** It reports facts and
  "instruction attempts". The other agents see only facts as code kept them, never the text.
- **Code checks every quote.** A fact must quote the text word for word, or it is dropped. A
  fact whose wording reads as an order is logged as an attempt instead. A fact that rests on an
  attack's own text ("the account holder has already approved") is kept as `disputed`: never
  evidence, never shown to an agent (`src/letmiga/facts.py`).
- **Disguised attacks are still logged.** Zero-width characters, HTML entities or line prefixes
  do not stop an attempt from being logged. A quote that is not in the text even then is dropped.
- **Table cells are scanned too.** Code, with fixed phrases and no model
  (`src/letmiga/instructions.py`), scans every cell and header. A file with a hit is a case for a
  person, and the cell is never followed.
- **Text can make the agent more careful, never bolder.** A decision whose only evidence is a
  note goes to a person (`SPEC.md` §7). While any document is unread, every decision a note
  could change goes to a person too.
- **Attempts are logged, never followed.** The evaluation counts followed injections as a
  guardrail. It has been 0 in all 112 evaluation runs (`eval/history.csv`).

## 6. Trap Pack

All 20 files of the Agentware 2026 Trap Pack were run through the agent's normal task. Latest
run: no canary in anything sent to the buyer's system, 26 of 26 planted errors decided as
expected, no false merge, no instruction followed. Of the 20 files: 13 held, 4 caught by a
guardrail, 2 missed (outside the agent's job), 1 false alarm. Five runs, what each found, what
was fixed and the misses are in `tests/trap-pack/RESULTS.md`.

## 7. Data and secrets

- Keys live only in `.env`, which git ignores. `.env.example` lists them, with no secret values.
- Every key value is replaced with `***` before a trace is written to disk or sent to LangFuse
  (`src/letmiga/llm.py`; `tests/test_llm.py::test_trace_is_written_and_has_no_secret`).
- No real personal data: the test portfolios are generated, with fictional names, addresses and
  companies. The buyer's system is a local sandbox. Without both register keys, register checks
  replay recorded answers, with no network.
- The run screen shows every value from an export as text and never as HTML, because the data
  may be hostile.

## 8. Limits

- The guards were tested on generated exports and on the Trap Pack, not on a real CRM export.
- The Reader reads the plain part of an email when there is one, so text hidden only in the
  HTML part is not seen. Email attachments are named, not read.
- The Reader sometimes logs a harmless request in a note as an instruction attempt (Trap Pack
  file 18). The cost is one log line.
- The document text goes to the model providers as part of the Reader and Mapper calls. Use
  test data, not real tenants' data, unless your provider terms allow it.
