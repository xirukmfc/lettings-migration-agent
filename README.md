# Lettings Migration Agent

[![tests](https://github.com/xirukmfc/lettings-migration-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/xirukmfc/lettings-migration-agent/actions/workflows/tests.yml)

Drop a handover folder, get a migrated portfolio, a risk report and a full audit trail.

When a letting agency buys another agency's portfolio, it receives exports from the seller's
CRM: landlords, properties, tenancies, tenants, deposits, the client money ledger, plus notes
and emails. letmiga reads them whatever the layout and finds duplicates, contradictions and
client-money risks. It decides what fixed rules allow, sends the rest to a person with the
evidence, and imports the clean records into the buyer's system. If the money does not
reconcile to the penny, it stops and writes nothing. On the test packages about 99% of the
source rows reach the buyer's system with no human action, and the rest go to a person with
the reason (`docs/product-discovery.md`).

Why it matters: agencies that grow by buying other agencies still move each acquired portfolio
by hand. Every seller brings its own CRM, so the layout of the export is unknown until it
arrives, and a wrong client-money balance is the costliest mistake in the move. Public job
postings of one such UK lettings group ask for integration in "days rather than weeks"
(`docs/product-discovery.md`).

| Read next | |
|---|---|
| [`AGENT.md`](AGENT.md) | the five model roles, models, who decides what, keys, cost |
| [`SAFETY.md`](SAFETY.md) | guardrails, live monitoring, kill switch, audit trail, injection defences |
| [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md) | Agentware Trap Pack: five runs, what was found and fixed |
| [`SPEC.md`](SPEC.md) | the full design; [`docs/decisions.md`](docs/decisions.md) logs every decision that changed it |

## Quick start (about 10 minutes)

You need Python 3.12+, [`uv`](https://docs.astral.sh/uv/) and model keys, both pay-as-you-go:

- **Recommended: `DEEPSEEK_API_KEY` and `OPENAI_API_KEY`.** The Reader and the Verifier use OpenAI
  `gpt-4.1-mini`, and the other roles use DeepSeek. Every number in this repo was measured this way.
- **Minimum: `DEEPSEEK_API_KEY` alone.** Every role then runs on DeepSeek.

**For the best quality on a real export, set four keys:** `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`,
`COMPANIES_HOUSE_API_KEY` and `EPC_API_TOKEN`. The two register keys are free. With both set, every
run checks the live registers: Companies House says whether a landlord company is active and
whether its number is really its own, and the EPC register says whether each home's certificate
is valid.

**For the generated test packages, leave the two register keys empty.** Their landlord companies
are fictional, so the live Companies House does not know them, and each one would go to a person
as a false alarm. Without the keys, a run replays the recorded register answers that match the
test data. To try the live registers on test data, give the generator real companies with
`--companies` (see `python -m letmiga.generator --help`). The test portfolio's addresses are
real, so the live EPC check already works on them.

LangFuse keys are optional, for tracing (see `.env.example` and `AGENT.md`).

```bash
git clone https://github.com/xirukmfc/lettings-migration-agent.git && cd lettings-migration-agent
uv sync
cp .env.example .env            # put your keys in DEEPSEEK_API_KEY and OPENAI_API_KEY
uv run python -m letmiga.generator --format format1 --out generated   # the seller's export and the buyer's clients (see The test data)
```

Then use three terminals:

```bash
uv run letmiga sandbox --ours generated/ours.json   # 1: the buyer's system, with its existing clients
uv run letmiga watch                                # 2: the agent, waiting for a folder in inbox/
uv run letmiga ui                                   # 3: the run screen, http://127.0.0.1:8700
```

Start a run by dropping a folder. No button is needed:

```bash
cp -r generated/format1/handover_A inbox/     # the money reconciles: the run imports
cp -r generated/format1/handover_B inbox/     # one extra ledger row: the run stops at the money gate
```

**What a test run costs:** package A about $0.10 and 1.5 minutes. Package B about $0.17 and 1 minute,
because the Money agent explains the difference. Checked from a fresh clone on 2026-11-29. The run
screen shows the cost as it goes. Without the register keys, Companies House and EPC checks replay
recorded answers (no key, no network). The data is generated, and every name, address and
company in it is fictional.

## The test data

You need two things to run it: a seller's export to migrate, and a buyer's system with its own
clients to migrate into. The generator makes both, from one seed. No real data is involved.
`python -m letmiga.generator --format format1 --out generated` writes:

| Path | What it is |
|---|---|
| `generated/format1/handover_A/` | the seller's export: 8 tables (landlords, properties, tenancies, tenants, deposits, ledger, bank and client balances) and 3 notes in `notes/`, with planted errors |
| `generated/format1/handover_B/` | the same export with one extra ledger row: the money does not reconcile |
| `generated/ours.json` | **the buyer's existing clients**: 36 landlords, 37 properties, 31 tenants. 12 of them overlap with the export on purpose (the same person with another phone number, other bank details, an older company name…) |
| `generated/registry.json` | recorded Companies House and EPC answers, so no register key is needed |
| `generated/answers.json` | what the evaluation expects; the agent never reads it |

`letmiga sandbox --ours generated/ours.json` loads the buyer's clients into the sandbox
(`state/sandbox.db`). It resets them each time it starts, so restarting it gives a clean buyer.

To try your own:

- **Another layout:** `--format crm_reapit`, `--format format2`, … (all 19 in
  `docs/test-formats.md`). Each writes `generated/<format>/handover_A` and `handover_B`.
- **Every file type in one folder:** `--format format1_mixed`. Tables come as CSV, TSV, Excel
  (.xlsx) and JSON, each landlord is spread over three files of three types, and the notes are an
  email (.eml), a PDF and a Word file (.docx). The records and notes are the same as format 1.
- **Another portfolio:** add `--seed 123`.
- **Your own change:** copy `generated/format1/handover_A`, edit a file, then drop the copy into
  `inbox/`. Change a ledger amount and the run stops at the money gate. Give two landlords the
  same email and it opens a duplicate case.
- **Other clients of the buyer:** edit `generated/ours.json` and restart the sandbox. Every record
  needs an `id` and an `updated_at`.

The watcher skips a folder whose content it has already run. To run the same package again,
change a file, or use `uv run letmiga run <folder>`.

## What you will see

- **The run screen** shows the phase, the money check, each model call with its cost, and each
  case as it opens. A case opens to the records before and after, the evidence and the rule that
  decided. "To review" lists what waits for a person.
- **The import** runs at the end. Clean records go to the sandbox. Each flagged record goes as a
  review task with its reason. Records the buyer already holds are linked, never overwritten.
  `curl http://127.0.0.1:8765/summary` shows what arrived. If something holds the import (a
  table file the run could not read waits for a person), the run is still done, and **Import** on
  the run screen tries again.
- **The kill switch:** **Stop everything** on the run screen, or `uv run letmiga kill`. It stops
  every run at once: a pending model call is dropped and nothing more is written.
  `uv run letmiga kill --off` releases it.
- **Undo:** `uv run letmiga revert run-0001` rolls a run back before import.
  `uv run letmiga unimport run-0001` takes an import back out of the buyer's data.
- **Traces:** one JSON file per model call in `traces/`, with what the model saw, which tools it
  called and what it answered. The repo keeps the traces of the real runs.

One folder without the watcher: `uv run letmiga run generated/format1/handover_A`. The last line
is `DONE` or `STOPPED` with the reason. Options: `--import manual` stops at staging and waits for
Import. `--registry live` uses the live registers (needs both register keys).

## What it was tested on

Every test export is made by our own generator (`docs/test-formats.md`): one synthetic portfolio
with planted errors, written in different layouts. These are formats 1 and 2, their re-cuts
(files split by columns and by rows, joined, columns shuffled, a ledger in double entry, ids
written another way), as .csv, .xlsx and .json, and all file types mixed in one folder
(`format1_mixed`: .csv, .tsv, .xlsx, .json tables; .eml, PDF and Word notes). Five layouts are modelled on UK CRMs (Reapit,
agentOS, Street, Arthur/PayProp, Alto) from published API field lists. Alto is built from an
unverified third-party mirror. `format4` was made blind by a separate agent that read only the
generator, and is kept out of the repo. Latest rows of `eval/history.csv`:

| Format | Planted errors decided as expected | False merges | Money gate |
|---|---|---|---|
| format1 | 27/27 | 0 | ok |
| format2 | 25/25 | 0 | ok |
| format1_reshaped | 27/27 | 0 | ok |
| format2_reshaped | 25/25 | 0 | ok |
| format1_double_entry | 27/27 | 0 | ok |
| format1_mixed | 27/27 | 0 | ok |
| crm_reapit | 22/22 | 0 | ok |
| crm_reapit_reshaped | 21/22 | 0 | ok |
| crm_agentos | 22/22 | 0 | ok |
| crm_street | 22/22 | 0 | ok |
| crm_street_reshaped | 20/22 | 0 | ok |
| crm_arthur_payprop | 22/22 | 0 | ok |
| format4 | 29/29 | 0 | ok |

`crm_alto`, `crm_reapit_json`, `crm_street_xlsx`, `format1_xlsx`, `format1_two_ids`,
`format1_split_rows` and `format1_landlord_3_tables` were run by hand on the run screen and have
no eval row. Older rows were made before later fixes. `docs/decisions.md` says what changed.

**No real CRM export has been run yet.** Columns with no field in the schema are listed, not
carried over.

## Evaluate and test

```bash
uv run letmiga eval --format format1 -v     # 3 runs with live models, 8-10 minutes, about $0.33
uv run letmiga eval --format format1 --field-map tests/fixtures/format1_field_map.json  # offline, free
uv run pytest                               # offline, no model calls, under a minute
```

The evaluation generates the packages and runs the pipeline on package A, on package B and on
A without notes. It compares the result with the generator's answer file, prints one line and
appends it to `eval/history.csv`. The exit code is 1 if a guardrail fails (a false merge, the
money gate, a followed injection). `--field-map` replaces the Mapper with saved answers and skips
the Reader: no model call, no cost.

## Licence

MIT, see `LICENSE`. The Trap Pack inputs in `tests/traps/` are the Agentware 2026 Trap Pack by
Hackathon Raptors, CC BY 4.0.
