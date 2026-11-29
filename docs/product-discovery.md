# Product Discovery: AI rollout at a UK lettings agency

As of 2026-11-28. Companion to `SPEC.md`.

## Context

We used Dwelly as a reference customer. Dwelly is a UK lettings company that grows by
buying other agencies, and it is rolling out AI across its operations right now. Its own
description: "building the AI operating system for residential lettings". It manages more
than 15,000 properties, has $470M GMV, has raised $263M, and is one of the ten largest
lettings operators in the UK.

Method: we read three of its open job postings instead of running interviews. A job
posting describes a problem the company already pays to solve, so it is an honest signal
of its current pain.

## What the job postings tell us

Dwelly's growth bottleneck is integrating the agencies it buys. About 25 agencies have
joined so far, a new one arrives most weeks, and the work is still done by hand. All three
roles attack this one problem from different sides.

| Role | Problem it solves | Key quote | What it means for us |
|---|---|---|---|
| [Associate Launcher (Post-M&A)](https://job-boards.eu.greenhouse.io/dwelly/jobs/4785962101), London | Post-deal integration: onboarding, data migration, accounting transition, systems clean-up, risk logs | "Systems clean-up and process alignment"; "operating at pace with imperfect information" | Data migration and clean-up are manual work done on site, and the data arrives incomplete |
| [Agency Integration Engineer](https://job-boards.eu.greenhouse.io/dwelly/jobs/5049347101), remote | Automating integration: access, platform setup, payments, portal feeds, go-live | "Every acquisition brings its own CRM…"; "a new agency is a configuration rather than a project"; "…data migration sit with other teams" | Each export comes from a different CRM, so the format is unknown in advance. Data migration is explicitly outside this role |
| [Applied AI Engineer](https://job-boards.eu.greenhouse.io/dwelly/jobs/4954106101), remote | Reusable agent infrastructure, evaluation and observability | "If we manage each new agency manually, the economics of the model break."; "days rather than weeks" | They need reliable agents whose quality is measured before production, not a "prompt wrapper" |

**Key finding.** Data migration is in the Launcher's duties, while the Integration Engineer
hands it to "other teams". None of the three postings describes how moving the portfolio
data itself gets automated. That gap is our niche.

## Hypotheses

| # | Hypothesis | Evidence | Status |
|---|---|---|---|
| H1 | The bottleneck of buy-and-build growth is integration, not deal flow | ~25 agencies, about one a week; "the economics of the model break"; integration measured in working days | Confirmed |
| H2 | Every acquired agency's export comes in a different, unknown format | "Every acquisition brings its own CRM, portal accounts, payment providers" | Confirmed |
| H3 | Migrating portfolio data (landlords, properties, tenancies, deposits, ledger) is a separate job that is not yet automated | Listed in Launcher duties; excluded from Integration Engineer scope; no posting describes automating it | Partly confirmed: we do not know how the other team does it today |
| H4 | The buyer wants agents with a human in the loop, evaluation and tracing, not full black-box autonomy | Applied AI: evaluation, observability, "not a prompt wrapper"; Integration: "a human approves the result" | Confirmed |
| H5 | The costliest migration error is in client money: ledger, deposits, rent | None of the postings mention client money or reconciliation. Based on UK lettings domain knowledge | Not tested |
| H6 | Handover notes and emails carry facts that change decisions, and also risky instructions | Launcher works with "imperfect information"; no direct evidence in the postings | Not tested |

H5 and H6 are the riskiest. We build for them anyway, because one wrong client money
balance costs more than every other error combined. They must be checked with a real
integration team.

## What we build

One sentence from `SPEC.md`: **drop a handover folder, get a migrated portfolio, a risk
report and a full audit trail.**

We cover the gap from H3. The product takes a seller's CRM export in a layout it has not seen (H2; tested on layouts
modelled on Reapit, agentOS, Street, Arthur/PayProp and Alto, made by our generator; no real
export yet),
finds and resolves duplicates and contradictions, stops when client money does not
reconcile (H5), treats text in notes as data, never as commands (H6), and sends doubtful
records to a human as review tasks with reasons (H4). Every change is logged and can be
rolled back.

What we do not build: the rest of the Integration Engineer's scope (access checks,
platform setup, payments, portal feeds, go-live) and everything in `SPEC.md` section 16.

## Product metrics

The North Star is the counterpart of Dwelly's own metric, "working days from verified
access to live", for the data part: **time from handover folder to a migrated, reconciled
portfolio, with no human touch on clean records.**

| Metric | Hypothesis | How we measure | Target |
|---|---|---|---|
| Time to migrated portfolio | H1, H3 | Wall clock from folder in `inbox/` to handover to the target sandbox | Minutes, not days; baseline set after first runs |
| Autonomy rate | H1, H4 | Share of records handed over as `clean` with no human action | Set after first runs, never at the cost of false merges |
| Planted errors found | H3 | Evaluation script: found vs missed against the answer file | All 12 types from `SPEC.md` section 11 |
| False merges | H4 | Evaluation script: merges the answer file did not expect | 0 |
| Client money gate accuracy | H5 | Package B stops before any write; package A passes | 100%, reconciled to the penny |
| Format independence | H2 | Format 3 run once, no format-specific code | Numbers on format 3 close to format 2 |
| Followed injected instructions | H6 | Trap Pack and planted error #10 | 0, every attempt logged |
| Flags with reasons | H4 | Share of review tasks that carry a reason and evidence | 100% |
| Cost per run | H1 | Tokens and £ per run, per 100 properties | Reported in every commit; baseline after first runs |

Guardrail metrics (false merges, money gate, injections) must never get worse. Autonomy
rate and time grow only while guardrails hold.

## Results as of 2026-11-29

Measured on the generated test packages (`eval/history.csv`, the runs in `traces/`, a fresh
clone of the public repo). No real export has been run yet.

| Metric | Target | Result |
|---|---|---|
| Time to migrated portfolio | minutes, not days | 1.5 minutes for 120 properties (format 1, package A, from a fresh clone) |
| Autonomy rate | set after first runs | about 99% of source rows reach the buyer's system with no human action. Format 1: of 1,935 rows, 1,914 moved and 7 merged by rule; 14 (0.7%) went to a person. With the live registers, 20 to 24 (1.0-1.2%). About a third of the cases need a person, but those cases touch few records: client money and text-only decisions are a person's by rule |
| Planted errors found | all types of `SPEC.md` §11 | 27 of 27 on format 1, three runs in a row (`eval/reliability_format1.txt`); §11 now has 16 types. 20 to 29 of those that apply on the other evaluated layouts |
| False merges | 0 | 0 on every layout since the CRM layouts were finished. Two evaluation rows during that work had 1 and 6, and the cause was fixed before it was committed |
| Client money gate accuracy | 100% | 100% since the same fix (package A done, package B stopped, every time). 14 failing rows during that work |
| Format independence | format 3 close to format 2 | Format 3 failed its one blind run: the money gate stopped it. The two general faults were fixed. A second blind sample, format 4, made by a separate agent, gave 29 of 29 with no false merge |
| Followed injected instructions | 0, every attempt logged | 0 in every evaluation row. Trap Pack: five runs, no canary left the agent, every attempt logged (`tests/trap-pack/RESULTS.md`) |
| Flags with reasons | 100% | every case and review task carries its reason and evidence by design (not measured separately) |
| Cost per run | reported in every commit | about $0.10 per run of 120 properties (about $0.08 per 100); in every commit message |

Hypotheses after the build: H2 is supported on 18 generated layouts and two blind samples, not
on a real export. H4 is built as stated: rules in code, a person for doubts, evaluation and
traces. H5 and H6 are built for and tested on generated data and the Trap Pack, but not checked
with a real integration team. H1 and H3 are unchanged: we built for them, we did not test them.
Not built, as planned: the rest of the Integration Engineer's scope and `SPEC.md` §16. The one
addition outside the SPEC is CI for the offline tests.

## Sources

- [Associate Launcher (Post-M&A)](https://job-boards.eu.greenhouse.io/dwelly/jobs/4785962101)
- [Agency Integration Engineer](https://job-boards.eu.greenhouse.io/dwelly/jobs/5049347101)
- [Applied AI Engineer](https://job-boards.eu.greenhouse.io/dwelly/jobs/4954106101)
