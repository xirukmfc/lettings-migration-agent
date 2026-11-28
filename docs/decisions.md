# Decisions

One line per decision that changes behaviour or numbers. Newest first.

| Date | Decision | Why |
|---|---|---|
| 2026-11-28 | Watcher takes a folder when it has files and has not changed for 3 s; a folder is known by a fingerprint of its files' sha256 (from `raw_files`). Same content is never run twice by the watcher; changed content under the same name is a new run | A half-copied folder must not be read; a fixed and re-dropped package must not be skipped because of its name |
| 2026-11-28 | Conservation counts source rows: in = raw rows of table files; moved = rows whose staged records are all clean; flagged = rows with any flagged record; rejected = rows of files with no accepted mapping; plus norm count = stg count per table. Any lost or extra record reverts the run | One raw row can feed several tables (tenants + tenancy_tenants); counting rows keeps "in" equal to what the seller sent |
| 2026-11-28 | Table `parse_problems` added; staging flags every record of a row with a problem, with the problem as reason | Problems were only printed; they must reach the human as review tasks |
| 2026-11-28 | Staging build refuses to run while the journal has rows, until journal replay exists | Building without the journal would silently drop decisions |
| 2026-11-28 | Money gate compares a comparable period: ledger entries up to each statement date against the closing balance on that date (accounts on one date are added up). Any difference on any date stops. Undated balance: whole ledger. Unreadable amount or date, or no balance: blocked, stop | Owner's call. A plain ledger-vs-bank sum gives false stops when the export runs past the statement date |
| 2026-11-28 | Ledger entries after the last statement date do not break the gate; they are listed as unconfirmed and will be flagged in staging (phase 5) | The bank cannot confirm them yet; they must not pass silently |
| 2026-11-28 | Schema additions: `norm_balances.statement_date`; table `money_gate` (verdict, coverage, as_of, ledger, bank, difference, unconfirmed) | Needed for the period rule and for the report and run screen |
| 2026-11-28 | Gate runs right after phase 2 until phases 3 and 4 exist, then moves to its SPEC §3 place | Thin path first (rule 11) |
| 2026-11-28 | Added to scope (owner's call): phase 3 checks also scan table cells for instruction-like text and log each hit as an injection attempt, not followed. Built in step 4 | Reader only covers notes and emails; an attack in a table cell was stored silently. The report should show it was seen |
| 2026-11-28 | Until the Mapper exists, phase 2 reads saved Mapper responses from `tests/fixtures/format1_field_map.json` (`--field-map`). Normalise code only carries out a map | Thin path first (rule 11) without format code in the pipeline (rule 8); later the same file keeps tests offline (rule 18) |
| 2026-11-28 | `split_names` and `split_address` are rejected by the field map check for now; joint tenants stay one tenant record (`A & B`) until planted error #5 is built | One planted error at a time (rule 11); splitting creates records and must go through a case and the journal |
| 2026-11-28 | Format 1 columns with no field in SPEC §4 stay unmapped: tenancy `Deposit Amount`, landlord `Company Status` and address, property `Area` and type, balance date | Not in the schema (rule 4). Deposit amount is needed for #7 and company status for #12: decide when those errors are built |
| 2026-11-28 | A norm record id is its source ref; a repeated ref is stored as `ref#2` and reported; a record without a ref gets `file_id:row_no` | Nothing is overwritten or dropped; lineage stays in `source_file`, `source_row` |
| 2026-11-28 | Format 3 spec moved out of the repo to `~/letmiga-exam/`; its generator is built in branch `exam/format3` and merged after code freeze | SPEC section 10: format 3 is unseen. Agent code must not be fitted to it |
| 2026-11-28 | Known leak: the session that wrote these rules has read the format 3 spec. It works only on the format 3 generator, never on agent code | Keeps the exam honest; the leak is recorded, not hidden |
| 2026-11-28 | Trap Pack answers (`EXPECTED.md`, `manifest.json`) are kept out of the repo and ignored by git | The Trap Pack README asks not to give them to the agent or read them before the first run; keeps our result honest |
