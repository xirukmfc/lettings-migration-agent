# Test formats

Every format carries the same portfolio (60 landlords, 120 properties, 110 tenancies, 150 tenants,
100 deposits, about 1,340 ledger rows) with the same planted errors. Only the layout of the files
differs. Descriptions live in `src/letmiga/generator/formats/<name>.toml`.

Each format has two packages:

- `handover_A`: the money reconciles, the run should finish.
- `handover_B`: one extra ledger row, the money does not reconcile, the run should stop.

## The formats

"Eval" is the last row of `eval/history.csv` for that format (found / planted errors that apply
to it), as of 2026-11-29. "not run" means the format has not been through an evaluation with live
models yet. These are layouts made by our generator; no real CRM export has been run.

| Format | Files | What it tests | Eval |
|---|---|---|---|
| `format1` | CSV | The base layout: plain headers, day/month/year dates, joint tenants in one cell | 27/27 |
| `format2` | CSV | Weekly rent, landlords and tenants in one file with a role column, money in two columns plus a TOTAL line | 25/25 |
| `format1_reshaped` | CSV | Format 1 re-cut: landlords split by columns, properties and ledger split by rows, deposits joined into tenancies, columns shuffled | 27/27 |
| `format2_reshaped` | CSV | Format 2 re-cut: contacts split by rows, tenancies split by columns, deposits beside the rent, ledger split by rows | 25/25 |
| `format1_xlsx` | XLSX | Format 1 as one Excel workbook, a sheet per table, real date and number cells | one manual run, finished |
| `format1_two_ids` | CSV | Two identifiers per record (system number and agency reference); files point by one or the other | not run |
| `format1_split_rows` | CSV | Landlords in three files and properties in two, cut by rows | not run |
| `format1_landlord_3_tables` | CSV | Each landlord over three files cut by columns: personal details, contacts, bank | not run |
| `format1_mixed` | CSV, TSV, XLSX, JSON; notes EML, PDF, DOCX | Every file type the agent reads, mixed in one folder: each landlord over three files of three types (Excel, JSON, CSV), notes as an email, a PDF and a Word file | 27/27 |
| `format1_double_entry` | CSV | The ledger as an accounts export in double entry (client account and bank per transaction); some refs written without leading zeros | 27/27 |
| `crm_reapit` | CSV | Reapit layout: names in parts, a link file for joint tenants, the deposit inside the tenancy, credit/debit plus an amount | 22/22 |
| `crm_reapit_reshaped` | CSV | Reapit re-cut: contact joined to its tenancy link, properties and landlords split by columns | 21/22 |
| `crm_reapit_json` | JSON | Reapit as the API returns it: pages of nested objects, typed values | not run |
| `crm_agentos` | CSV | agentOS layout: tenancy status as yes/no flags, company name in the surname, a ledger with no type | 22/22 |
| `crm_street` | CSV | Street layout: the flat inside the building name, scheme and type in one value, a ledger posted to a tenancy or a landlord | 22/22 |
| `crm_street_reshaped` | CSV | Street re-cut: landlords split by rows, tenancies by columns, the ledger into three files | 20/22 |
| `crm_street_xlsx` | XLSX | Street with each table as its own Excel file | not run |
| `crm_arthur_payprop` | CSV | Two systems in two folders: Arthur for properties and tenancies, PayProp for landlords and money | 22/22 |
| `crm_alto` | JSON | Laid out like Alto: only system numbers as ids, an owners file linking property to landlord, a person nested in its contact | not run |

Notes:

- The `crm_*` formats use field names from each vendor's published API. `crm_alto` is the
  exception: Alto's docs are behind a login, so it is built from a third-party mirror and is not
  verified. Sources are in `docs/crm-export-structures.md`.
- In the `crm_*` and re-cut formats the table files are named `export_1`, `export_2`, ... in a
  shuffled order, so a file name says nothing about what the file holds.
- Planted error #12 (a dissolved company) is left out of the `crm_*` formats: none of those
  systems exports a company registration number.

## Make a set

```bash
uv run python -m letmiga.generator --format <name> --out generated
```

This writes `generated/<name>/handover_A` and `handover_B`, plus three files shared by all
formats: `answers.json` (what the evaluation expects), `registry.json` (recorded register
answers) and `ours.json` (our existing clients).

## Run one by hand and look at it

```bash
# 1. our system, with our existing clients, and the run screen (both on clean databases)
uv run letmiga sandbox --port 8796 --db state/demo/sandbox.db --ours generated/ours.json
uv run letmiga ui --port 8795 --db state/demo/runs.db --target http://127.0.0.1:8796

# 2. drop a set into inbox/ and run it
cp -r generated/<name>/handover_A inbox/<name>
uv run letmiga run inbox/<name> --db state/demo/runs.db \
  --target http://127.0.0.1:8796 --registry-file generated/registry.json
```

Then open http://127.0.0.1:8795. The run stops at staging and waits for Import. One run costs
about $0.10.

To start again from nothing, stop both services and delete `state/demo/`.

## Score a format

```bash
uv run letmiga eval --format <name> -v
```

Three runs with live models (package A, package B, package A without the notes), about 6 minutes
and $0.35. It prints one line per planted error and appends a row to `eval/history.csv`.
