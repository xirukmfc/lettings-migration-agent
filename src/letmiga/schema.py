"""Target schema of the normalised layer. SPEC §4.

This is what the Mapper maps onto. Field types say what a value must look like
after its transform:

  ref        an identifier from the export, kept as text
  text       free text
  date       ISO date YYYY-MM-DD
  pence      integer pence (CLAUDE.md rule 7)
  bool       1 or 0
  kind       'person' or 'company'
  status     tenancy status, lower case
  frequency  'monthly', 'weekly' or 'annual'
"""

TABLES: dict[str, dict[str, str]] = {
    "landlords": {
        "id": "ref", "kind": "kind", "full_name": "text", "company_number": "text",
        "email": "text", "phone": "text", "postcode": "text", "bank_key": "text",
    },
    "properties": {
        "id": "ref", "landlord_id": "ref", "unit": "text", "building_no": "text",
        "street": "text", "town": "text", "postcode": "text", "uprn": "text",
        "epc_valid_until": "date",
    },
    "tenants": {"id": "ref", "full_name": "text", "email": "text", "phone": "text"},
    "tenancies": {
        "id": "ref", "property_id": "ref", "status": "status", "start_date": "date",
        "end_date": "date", "rent_amount": "pence", "rent_frequency": "frequency",
        "rent_monthly": "pence",
        # deposit_amount: the deposit agreed in the tenancy. Added 2026-11-28 for SPEC §11 #7
        "deposit_amount": "pence",
    },
    "tenancy_tenants": {"id": "ref", "tenancy_id": "ref", "tenant_id": "ref", "is_lead": "bool"},
    "deposits": {
        "id": "ref", "tenancy_id": "ref", "amount": "pence", "scheme": "text",
        "registration_no": "text", "held_by": "text",
    },
    "ledger": {
        "id": "ref", "entry_date": "date", "tenancy_id": "ref", "landlord_id": "ref",
        "entry_type": "text", "amount": "pence", "description": "text",
    },
    # statement_date: added 2026-11-28 so the money gate compares a comparable period
    "balances": {"id": "ref", "account": "text", "statement_date": "date", "closing_balance": "pence"},
    # the old system's client ledger report (SPEC §4, added 2026-11-28): what it holds per landlord
    "client_balances": {"id": "ref", "client_id": "ref", "statement_date": "date", "balance": "pence"},
}

# SPEC §6 Mapper code check "required fields are covered": a file that fills a table must
# fill at least these fields of it.
REQUIRED: dict[str, tuple[str, ...]] = {
    "landlords": ("id", "full_name"),
    "properties": ("id",),
    "tenants": ("full_name",),
    "tenancies": ("id",),
    "tenancy_tenants": ("tenancy_id", "tenant_id"),
    "deposits": ("tenancy_id", "amount"),
    "ledger": ("entry_date", "amount"),
    "balances": ("closing_balance",),
    "client_balances": ("client_id", "balance"),
}

# Which ref field points at which table. SPEC §4. Used to re-point links when records
# are merged, and to find broken links.
REFERENCES: dict[tuple[str, str], str] = {
    ("properties", "landlord_id"): "landlords",
    ("ledger", "landlord_id"): "landlords",
    ("tenancies", "property_id"): "properties",
    ("tenancy_tenants", "tenancy_id"): "tenancies",
    ("tenancy_tenants", "tenant_id"): "tenants",
    ("deposits", "tenancy_id"): "tenancies",
    ("ledger", "tenancy_id"): "tenancies",
    ("client_balances", "client_id"): "landlords",
}

SQL_TYPE = {"pence": "INTEGER", "bool": "INTEGER"}  # everything else is TEXT

# Every norm record also carries where it came from. SPEC §4 Normalised layer.
LINEAGE = ("run_id", "source_file", "source_row")


def norm_table_sql() -> str:
    out = []
    for table, fields in TABLES.items():
        cols = [
            "run_id TEXT NOT NULL", "id TEXT NOT NULL",
            "source_file TEXT NOT NULL", "source_row INTEGER NOT NULL",
        ]
        cols += [f"{f} {SQL_TYPE.get(t, 'TEXT')}" for f, t in fields.items() if f != "id"]
        cols.append("PRIMARY KEY (run_id, id)")
        out.append(f"CREATE TABLE IF NOT EXISTS norm_{table} (\n    " + ",\n    ".join(cols) + "\n);")
    return "\n".join(out)


def stg_table_sql() -> str:
    """SPEC §4 stg_*: same tables as norm_*, plus review_status and review_reason."""
    out = []
    for table, fields in TABLES.items():
        cols = [
            "run_id TEXT NOT NULL", "id TEXT NOT NULL",
            "source_file TEXT NOT NULL", "source_row INTEGER NOT NULL",
        ]
        cols += [f"{f} {SQL_TYPE.get(t, 'TEXT')}" for f, t in fields.items() if f != "id"]
        cols += ["review_status TEXT NOT NULL CHECK (review_status IN ('clean', 'flagged'))",
                 "review_reason TEXT", "PRIMARY KEY (run_id, id)"]
        out.append(f"CREATE TABLE IF NOT EXISTS stg_{table} (\n    " + ",\n    ".join(cols) + "\n);")
    return "\n".join(out)


# SPEC §6 (added 2026-11-29): a record may have a second identifier in the export (a system
# number beside the agency's reference). It is not a field of the record: a mapping to
# `<table>.alt_id` makes it another name of the record, kept in `id_aliases`, so a reference by
# either name finds it.
ALIAS_TABLES = ("landlords", "properties", "tenants", "tenancies")
ALT_ID = "alt_id"


def field_type(target: str) -> str | None:
    """'tenancies.rent_amount' -> 'pence'; None when the target is not in the schema."""
    table, _, field = target.partition(".")
    if field == ALT_ID and table in ALIAS_TABLES:
        return "ref"
    return TABLES.get(table, {}).get(field)
