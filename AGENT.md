# AGENT.md

What the agent is made of, who decides what, and what you need to run it. Setup steps are in
`README.md`. Guardrails, the kill switch and the Trap Pack results are in `SAFETY.md`. The full
design is in `SPEC.md`.

## What it does

A letting agency that buys another agency's portfolio receives a handover folder: table
exports from the seller's CRM (landlords, properties, tenancies, tenants, deposits, the client
money ledger, bank balances) and notes or emails. Drop that folder into `inbox/` and the agent
runs unattended:

1. reads every file, whatever the layout;
2. finds duplicates, contradictions and client-money risks;
3. decides what it may decide and sends the rest to a person, with the evidence;
4. stops the whole run if the money does not reconcile to the penny;
5. imports the clean records into the buyer's system (a local sandbox), linking those the buyer
   already holds.

The output is a migrated portfolio, a list of cases for a person, and a journal of every change
with its reason.

## How it is built

The orchestrator is plain Python code. It owns the order of the steps and is the only thing
that writes to the database. Five model roles each do one narrow job. They never call each other,
and every tool they have is read-only. Each answer is strict JSON, checked by code: one retry on
an invalid answer, then the case goes to a person.

| Role | Runs | Decides | Tools (all read-only) | Step limit | Default model |
|---|---|---|---|---|---|
| Mapper | once per table file | which column is which field, how to convert it | `sample_rows`, `try_mapping` | 6 | DeepSeek `deepseek-flash` |
| Reader | once per document | facts in a note or email, and instruction attempts | none | 1 | OpenAI `gpt-4.1-mini` |
| Identity | once per duplicate or contradiction case | proposes merge, keep apart or flag | `get_record`, `find_related`, `search_records`, `get_facts`, `get_payments`, `registry_check`, `find_in_ours` | 10 | DeepSeek `deepseek-flash` |
| Money | only when the money does not reconcile | explains the difference; proposes nothing | `ledger_query`, `ledger_sum`, `get_balances` | 8 | DeepSeek `deepseek-flash` |
| Verifier | once after writing | checks the written changes against the evidence | `count_by_layer`, `diff_record`, `sample_journal` | 8 | OpenAI `gpt-4.1-mini` |

Models per role are in `config/models.toml`. With only `DEEPSEEK_API_KEY` set, every role runs on
DeepSeek.

Stack: Python 3.12 and `uv`, standard library plus `pypdf` (to read PDF text). No agent
framework and no vector database. The run screen is one HTML page served by the standard library.
Models are called over HTTP by one client module (`src/letmiga/llm.py`). It handles retries, JSON
checks, token and cost counts and traces. Prompts are files in `prompts/`.

## Who decides what

Agents propose. Code decides by fixed rules (`SPEC.md` §7, `src/letmiga/rules.py`):

| Decided by code, applied without a person | Always sent to a person |
|---|---|
| A merge backed by a strong key: bank details, email, phone, company number | Any change to an amount, and every client-money case (deposit mismatch, negative client balance, unprotected deposit) |
| A fix proven inside the export (two tenants in one name field, a tenancy that has ended) | A decision whose only evidence is a note or email: text can make the agent more careful, never bolder |
| A note and the data agree (a flat entered twice, the copy never let) | A register (Companies House, EPC) that disagrees with the export or does not answer |
| A record already in the buyer's system, by a strong key | A near-match with the buyer's data, or different bank details |
| | A file the run could not read; columns that are not carried over |

On the test packages about 99% of the source rows go through with no human action. Of 1,935
rows in format 1, 14 go to a person. About a third of the cases need a person, but they touch few
records (`docs/product-discovery.md`, "Results").

The money gate is code. The ledger must match the bank balance to the penny, or nothing is
written and the run stops. The Money role then explains the difference for a person.

On format 1 the agent decides all 27 planted errors as expected, with no false merge. Across the
12 evaluated layouts the worst is 20 of 22, and no layout has a false merge (`README.md`,
`eval/history.csv`; run it with `uv run letmiga eval --format format1`).

## What you need to run it

| | Needed | Notes |
|---|---|---|
| `DEEPSEEK_API_KEY` | **yes** | Mapper, Identity, Money; pay-as-you-go |
| `OPENAI_API_KEY` | recommended | Reader and Verifier use `gpt-4.1-mini`; every number in this repo was measured with it. Without it they run on DeepSeek; pay-as-you-go |
| `LANGFUSE_*` (3 keys) | no | each run also appears as a trace in LangFuse; the local JSON trace is always written |
| `COMPANIES_HOUSE_API_KEY`, `EPC_API_TOKEN` | recommended for a real export | free; with both set, runs check the live registers. Leave them empty for the generated test packages: their companies are fictional, and without the keys the run replays the recorded answers (no network) |

- **Cost:** a run of test package A costs about $0.10 in model calls. Package B costs about $0.17,
  because the Money agent explains why the money does not reconcile. The full evaluation
  (three runs: with notes, without notes, and the package whose money does not reconcile) costs
  about $0.33. The run screen shows the cost as the run goes.
- **Time:** 1 to 1.5 minutes per run (from a fresh clone, both keys set). The evaluation takes 8 to
  10 minutes.
- **Data:** no real personal data. The test portfolios are generated (`python -m
  letmiga.generator`), and every address, name and company is fictional. The buyer's system is
  a local sandbox (`letmiga sandbox`).

## Where to see what it did

- **Run screen** (`uv run letmiga ui`, http://127.0.0.1:8700): the phase, the money check, every
  model call with its cost, every case with the records before and after, the evidence and the
  rule that decided.
- **`traces/`**: one JSON file per model call, holding what the model saw, which tools it called,
  what came back and what it answered. The repo keeps the traces of the real runs and of the
  evaluation runs.
- **Journal**: every change, with who made it (code, agent or person), the rule and the evidence.
  A run can be reverted (`letmiga revert`), and an import taken back (`letmiga unimport`).

## Limits

- Tested only on generated exports: one synthetic portfolio written in 19 layouts, five of them
  modelled on UK CRMs from their published API fields. No real CRM export has been run.
- One job: migrating a lettings portfolio. It does not handle calendars, payments, contracts or
  compliance certificates beyond the EPC (`SPEC.md` §16).
- The Postcodes.io check of `SPEC.md` §5 is not built.
- Model answers vary from run to run. Code rules and guards keep the decisions steady
  (`eval/reliability_format1.txt`), but the Reader's lists of facts and attempts differ a little
  between runs.
