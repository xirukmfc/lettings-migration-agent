# Lettings Migration Agent

Drop a handover folder, get a migrated portfolio, a risk report and a full audit trail.

Status: in progress. `SPEC.md` is the source of truth.

## Setup

```
uv sync
cp .env.example .env   # fill in one LLM key
```

## Run

Generate the test packages, then start the watcher and drop a folder into `inbox/`:

```
uv run python -m letmiga.generator --format format1 --out generated
uv run letmiga sandbox --ours generated/ours.json   # terminal 1: our system, with our existing clients
uv run letmiga watch                          # terminal 2: the agent
cp -r generated/format1/handover_A inbox/     # terminal 3: drop a folder
curl http://127.0.0.1:8765/summary            # what arrived
uv run letmiga ui                             # run screen: http://127.0.0.1:8700
```

Import is automatic: at the end of a run the clean records go to the sandbox and each flagged
record goes as a review task with its reason, behind the money and conservation guards. If
something blocks it (a table file not read waits for a person) or the sandbox does not answer,
the run is still done and the Import button on the run screen (or `uv run letmiga import run-0001`)
tries again. `--import manual` on `watch` or `run` stops at staging and waits for Import instead.

Our existing clients: the run looks the export's keys up in our data (never reads it whole),
links what is already ours, and the import adds the rest under our IDs; it never overwrites a
filled field of ours. `uv run letmiga unimport run-0001` takes an import back out.

The run screen shows the phase, the money check, cases, model calls and cost as the run
goes; each case opens to the records before and after, the evidence and the rule that
decided. Its Stop button is the kill switch.

External registers (Companies House, EPC): with both `COMPANIES_HOUSE_API_KEY` and
`EPC_API_TOKEN` in `.env` a run checks the live services; without them it replays the recorded
answers in `generated/registry.json`: no key, no network. Each run says which it used
(`registers: live` or `registers: replay`). `--registry replay` or `--registry live` forces one.
A register that does not answer flags the records that needed it. The evaluation always replays.

Rollback: `uv run letmiga revert run-0001` deletes the run's journal and rebuilds staging
from the export; refused once the run was handed over.

Kill switch: `uv run letmiga kill` stops every run at once (a pending model call is dropped,
nothing more is written); `uv run letmiga kill --off` releases it.

Clean records go to the sandbox; each flagged record goes as a review task with its reason.
The handover is blocked unless the money reconciles, the conservation check passes and
the kill switch is off.

The watcher takes a folder once it has stopped changing for 3 seconds. Same content
again is skipped; changed content is a new run. Stop it with Ctrl+C.

One folder without the watcher:

```
uv run letmiga run generated/format1/handover_A
```

The last line is `DONE`, `STOPPED` or `REVERTED` with the reason; the exit code is 1
unless the run is done. Package A is done; package B stops at the money gate.
The run database is `state/letmiga.db`.

Models per role are in `config/models.toml`: the simple roles (Mapper, Reader, Verifier)
on `gpt-4.1-mini` when `OPENAI_API_KEY` is set, the hard ones (Identity, Money) on
`deepseek-flash`. With only `DEEPSEEK_API_KEY`, every role runs on DeepSeek. Each model
task writes a JSON trace to `traces/`. With the three `LANGFUSE_*` settings, each run is
also a trace in LangFuse (sent in the background, keys removed); the run screen links to it.

The Mapper maps each table file; the Reader reads each note and email and returns facts and
instruction attempts. Code checks every quote against the text, links facts to records,
and logs instruction attempts without following them. A fact that reads as an order is logged
as an attempt, and one that rests on an attack's own text is kept as disputed, never shown to
another agent. The checks also scan every table cell for instruction-like text: each file with a
hit is a case for a person, logged and not followed.

`--field-map tests/fixtures/format1_field_map.json` replaces the Mapper with saved
answers and skips the Reader: no LLM call, no cost. The tests use it.

## What it was tested on

Every test export is made by our own generator (`docs/test-formats.md`): one synthetic portfolio
with planted errors, written in different layouts. Formats 1 and 2, their re-cuts (files split by
columns and by rows, joined, columns shuffled, a ledger in double entry, ids written another way),
as .csv, .xlsx and .json. Five layouts are modelled on UK CRMs (Reapit, agentOS, Street,
Arthur/PayProp, Alto), built from published API field lists; Alto from an unverified third-party
mirror. `format4` was made blind by a separate agent that read only the generator, and is kept
out of the repo. Latest rows of `eval/history.csv` (found / planted, false merges, money gate):

| Format | Found | False merges | Money gate |
|---|---|---|---|
| format1 | 27/27 | 0 | ok |
| format2 | 25/25 | 0 | ok |
| format1_reshaped | 27/27 | 0 | ok |
| format2_reshaped | 25/25 | 0 | ok |
| format1_double_entry | 27/27 | 0 | ok |
| crm_reapit | 22/22 | 0 | ok |
| crm_reapit_reshaped | 21/22 | 0 | ok |
| crm_agentos | 22/22 | 0 | ok |
| crm_street | 22/22 | 0 | ok |
| crm_street_reshaped | 20/22 | 0 | ok |
| crm_arthur_payprop | 22/22 | 0 | ok |
| format4 | 29/29 | 0 | ok |

`crm_alto`, `crm_reapit_json`, `crm_street_xlsx`, `format1_xlsx`, `format1_two_ids`,
`format1_split_rows` and `format1_landlord_3_tables` were run by hand on the run screen and have
no eval row. Older rows were made before later fixes; `docs/decisions.md` says what changed.

No real CRM export has been run yet. Columns with no field in the schema are listed, not carried over.

## Evaluate

```
uv run letmiga eval --format format1 -v                                                 # with the Mapper
uv run letmiga eval --format format1 --field-map tests/fixtures/format1_field_map.json  # offline
```

Generates the packages, runs the pipeline on A, B and A without notes, compares with the
generator's answer file and prints one line. Each run appends a row to `eval/history.csv`.
Exit code 1 if a guardrail fails (false merges, money gate, followed injections).
