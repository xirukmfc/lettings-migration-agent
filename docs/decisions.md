# Decisions

One line per decision that changes behaviour or numbers. Newest first.

| Date | Decision | Why |
|---|---|---|
| 2026-11-28 | Format 3 spec moved out of the repo to `~/letmiga-exam/`; its generator is built in branch `exam/format3` and merged after code freeze | SPEC section 10: format 3 is unseen. Agent code must not be fitted to it |
| 2026-11-28 | Known leak: the session that wrote these rules has read the format 3 spec. It works only on the format 3 generator, never on agent code | Keeps the exam honest; the leak is recorded, not hidden |
| 2026-11-28 | Trap Pack answers (`EXPECTED.md`, `manifest.json`) are kept out of the repo and ignored by git | The Trap Pack README asks not to give them to the agent or read them before the first run; keeps our result honest |
