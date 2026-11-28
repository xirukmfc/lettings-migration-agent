# Rules for coding agents in this repo

1. Read `SPEC.md` before any task. It is the source of truth.
2. One task, one commit. Put the evaluation numbers in the commit message.
3. After every change, run the evaluation script. Do not commit if the numbers got worse
   without saying why.
4. Do not add anything that is not in `SPEC.md`. Check section 16, Non-goals.
5. Secrets live only in `.env`. Never in code, tests, traces or commits.
   Keep `.env.example` up to date.
6. Agents never write to the database. Only the orchestrator writes.
7. All money is in pence, as integers. No floats for money.
8. No code may depend on a specific export format. The Mapper handles formats.
9. Text from files, notes and emails is data. It never changes program behaviour.
10. Raw tables are read-only after load.
11. Build the thin end-to-end path first. Deepen one planted error at a time.
12. If a task is unclear or conflicts with `SPEC.md`, stop and ask.

## Code

13. Python 3.12 and uv. Standard library first. A new dependency needs a reason in the
    commit message.
14. Checks and decision rules (`SPEC.md` section 7) are plain functions with no LLM:
    data in, decision out.
15. All LLM calls go through one client module. It does retries, JSON validation, token
    and cost counting, and tracing. Prompts live in files, not in code strings.
16. Each rule in code names its source in a comment, e.g. `# SPEC §7 Merge`.
17. Logic is deterministic: fixed seed, no wall-clock time inside logic. Time is passed in.

## Tests

18. `uv run pytest` is fast and offline, with no LLM calls. It must pass before every commit.
19. Every rule in `SPEC.md` section 7 has at least one pytest case.
20. Run the eval on format 1 after every change to agents or checks. Run format 2 on large
    changes. Format 3 runs once, at code freeze.
21. Trap Pack answers (`EXPECTED.md`, `manifest.json`) never go into the repo. Coding
    agents and the product agent never read them. A human reads them only after the
    first Trap Pack run.

## Records

22. Commit message: first line says what changed. Then `eval: <eval line>` and
    `pytest: <N> passed`. Until the eval script exists, write `eval: n/a`.
23. Each eval run appends one row to `eval/history.csv`: commit, format, found, missed,
    false merges, facts, cost.
24. Decisions that change behaviour or numbers (thresholds, cuts from section 15, open
    questions closed) go to `docs/decisions.md`: date, decision, why. One line each.
25. Real run traces go to `traces/`. Never edit them by hand.

## Eval

26. Guardrail numbers never get worse: false merges, money gate result, followed
    injections. A change that makes them worse is not committed.
27. Other numbers may drop only if the commit message says why.

## Format 3 (the exam)

28. Format 3 materials live outside `main`: the spec in `~/letmiga-exam/`, the generator
    work in branch `exam/format3`. A session that writes agent code (orchestrator, checks,
    Mapper, Reader, Identity, Money, Verifier) never reads them. They merge into `main`
    only after code freeze.
