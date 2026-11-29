# What real UK lettings CRM exports look like

Research done on 2026-11-29 to build test formats that look like real exports, not like ours.
It used only public sources. "Documented" means a vendor's own spec or help page says it.
"Inferred" means it is our reading of the structure. The test formats built from this research
are in `src/letmiga/generator/formats/crm_*.toml`.

No product code may depend on anything here (CLAUDE.md rule 8). These files are for testing.

## Where the field lists come from

| System | What is public | Source |
|---|---|---|
| Reapit Foundations | Full Swagger 2.0 with example responses (514 schemas) | https://platform.reapit.cloud/docs |
| Alto (Zoopla) | Official docs moved behind the Partner Hub (login). Only a third-party mirror of the OpenAPI files | artifacts.apis.io/alto-vebra/openapi/ (mirror, not primary) |
| Street | OpenAPI 3.1 (JSON:API), plus help articles on its CSV exports | https://developers.street.co.uk/open-api/api-reference |
| Arthur Online | API v2 Postman collection | https://developer.arthuronline.co.uk |
| agentOS (LetMC) | Swagger v4 (contacts, deposits, reporting) and legacy v2 | https://live-api.letmc.com/swagger/ui/index |
| PayProp | Agency API v1.1 OpenAPI | https://uk.payprop.com/api/docs/agency?version=v1.1 |
| Jupix | Only the property listing XML feed. **No migration field dictionary is public** | Jupix Website Listing XML Data Specification (PDF) |
| Vebra, Acquaint, AgentPro, SME Professional | Nothing at field level | — |

Exact CSV column lists are almost never published. The one exception is Street's "Detailed
Account Activity" report: Date, Type, Reference, Description, Posted to, Created by, Ledger
type, Amount.

## How they differ from our format 1 and format 2

**People.**

- Names come in parts everywhere: title, forename, surname (`first_name`/`last_name`).
- Reapit and Alto treat a landlord as a role. The person sits in a contact record, or in
  `related[]` where the first item is the main one.
- Phones are 3 fixed fields in Reapit, agentOS and Arthur. Alto and Street use open lists.
- agentOS contacts have no company field. Neither do most others: a company name ends up in
  the surname or in `business_name`.

**Addresses.**

- Reapit: `buildingName`, `buildingNumber`, `line1..line4`.
- agentOS: `AddressNumber`, `FlatRoomNumber`, `Address1..4`.
- Street: `building_name`, `building_number`, `line_1..4`, with no flat field.
- Arthur keeps a block (property) and the flats in it (units) as separate records.

**Tenancies.**

- Status words vary:
  - Reapit: current / finished.
  - Street: active / ended / expiring / ….
  - Arthur: Current / Periodic / Past.
  - agentOS has no status field. It uses yes/no flags instead (`IsSigned`, `IsTenancyEnded`, ...).
- Joint tenants are always separate people, linked by an array or a relationships record
  with a main / lead flag.
- Rent frequency words:
  - Street: "Per Calendar Month", "Per 4 Weeks".
  - PayProp: `M`, `W`, `4W`, `Q`, `A`.
  - Jupix feed: 1 = pcm, 2 = pw, 3 = pa.

**Deposits.**

- Reapit has no deposits endpoint. The deposit sits inside the tenancy, and its scheme is an
  ID, not a name.
- Street puts the scheme and the protection type in one value ("DPS - Custodial", "Held by
  Agent").
- agentOS has a scheme enum that includes `Unprotected`, and no registration number field.
- In most systems a deposit has no ID of its own: it is known by its tenancy.

**Money.**

- Amounts are always in pounds, never pence. They come as a JSON number (650, 550.5) or a
  string ("500.00").
- Reapit transactions:
  - `transactionType` credit/debit plus a positive amount.
  - `TransactionModel` has no transaction date, only `created`.
- PayProp:
  - statements have `debit_amount` / `credit_amount`;
  - balances are signed;
  - `deposit_id` is a payment reference, not a deposit.
- agentOS finance entries have one signed amount and no type. They name the person and the
  property as text.
- Street's ledger Type is only Receipt / Charge / Payment / Journal. Its "Posted to" field is
  a tenancy or a landlord.
- No public API has a landlord client-balance report except PayProp (beneficiary balances).

**Missing everywhere.**

- No system exports a Companies House number. A dissolved company (planted error #12)
  cannot be looked up by number from any of these exports.
- Landlord bank details are absent from Reapit, Street and agentOS public APIs. PayProp has them
  on the beneficiary entity, as `branch_code` (sort code digits) and `account_number`.
- EPC is a URL in Arthur and Jupix, and only a creation date in Reapit.

## The four test formats

All four carry the same portfolio and the same answer file as format 1 (SPEC §10). Each one is
API field names flattened to CSV ("_" for nesting, arrays reduced to the main item). Every file
of every format is read back by hand in `tests/test_crm_formats.py`, so we know no data was lost.

| Format | Imitates | Hard parts |
|---|---|---|
| `crm_reapit` | Reapit Foundations | names in parts under `related_*`; joint tenants in `tenancy_relationships.csv`; deposit inside `tenancies.csv` with a scheme ID; credit/debit plus net amount; `created` datetime; EPC creation date only |
| `crm_agentos` | agentOS / LetMC | PascalCase, including the API's typo `TenancyPorpertyOID`; status as flags; company name in `Surname`; `DepositScheme = Unprotected`; ledger with no type; .NET datetimes |
| `crm_street` | Street | snake_case API files next to Title Case CSV reports; flat inside `building_name`; "DPS - Custodial" / "Held by Agent"; deposits known by tenancy; ledger "Posted to" a tenancy or a landlord |
| `crm_arthur_payprop` | Arthur Online + PayProp | two systems in two folders; landlords from the money system; units inside blocks; bank as sort code plus account; debit/credit with "0.00" |

The planted errors each format cannot carry are listed in its `[not_representable]` table, and
the evaluation skips them. Today that is #12 in all four.

More test formats built on these (2026-11-29):

| Format | What it adds |
|---|---|
| `format1_reshaped`, `format2_reshaped`, `crm_street_reshaped`, `crm_reapit_reshaped` | the same records re-cut into other files: split by columns or rows, joined by key, columns shuffled |
| `format1_xlsx` | format 1 as one Excel workbook, a sheet per table, typed date and number cells |
| `crm_street_xlsx` | each table its own Excel file |
| `crm_reapit_json` | Reapit as the API returns it: JSON pages, nested objects, typed values |
| `crm_alto` | laid out like an Alto API export (JSON, `items` pages): every id a system number, owners as a link file, a person nested in its contact. **From a third-party mirror of Alto's OpenAPI files, not a primary source** |
| `format1_two_ids` | two identifiers per record (system number and agency reference), files pointing by one or the other |

Still not covered: Jupix, Vebra, Acquaint, AgentPro (no public field lists); old binary .xls;
4-weekly rent; shared ownership; a real Alto export to check `crm_alto` against.
