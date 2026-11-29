# Lettings Migration Agent

Drop a handover folder, get a migrated portfolio, a risk report and a full audit trail.

When a letting agency buys another agency's portfolio, it receives exports from the seller's
CRM: landlords, properties, tenancies, tenants, deposits, the client money ledger, plus notes
and emails. letmiga reads them whatever the layout and finds duplicates, contradictions and
client-money risks. It decides what fixed rules allow, sends the rest to a person with the
evidence, and imports the clean records into the buyer's system. If the money does not
reconcile to the penny, it stops and writes nothing.

| Read next | |
|---|---|
| [`AGENT.md`](AGENT.md) | the five model roles, models, who decides what, keys, cost |
| [`SAFETY.md`](SAFETY.md) | guardrails, live monitoring, kill switch, audit trail, injection defences |
| [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md) | Agentware Trap Pack: five runs, what was found and fixed |
| [`SPEC.md`](SPEC.md) | the full design; [`docs/decisions.md`](docs/decisions.md) logs every decision that changed it |

## Quick start (about 10 minutes)

You need Python 3.12+, [`uv`](https://docs.astral.sh/uv/) and **one key: `DEEPSEEK_API_KEY`**
(pay-as-you-go). Every other key is optional (see `.env.example` and `AGENT.md`).

```bash
git clone https://github.com/xirukmfc/lettings-migration-agent.git && cd lettings-migration-agent
uv sync
cp .env.example .env            # put your DeepSeek key in DEEPSEEK_API_KEY
uv run python -m letmiga.generator --format format1 --out generated   # test packages, no model calls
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

**What a test run costs:** about $0.10–0.13 in model calls and about 3 minutes. The run screen
shows the cost as it goes. Without the register keys, Companies House and EPC checks replay
recorded answers (no key, no network). The data is generated, and every name, address and
company in it is fictional.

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
written another way), as .csv, .xlsx and .json. Five layouts are modelled on UK CRMs (Reapit,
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
