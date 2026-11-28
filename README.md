# Lettings Migration Agent

Drop a handover folder, get a migrated portfolio, a risk report and a full audit trail.

Status: in progress. `SPEC.md` is the source of truth.

## Setup

```
uv sync
cp .env.example .env   # fill in one LLM key
```

## Run

```
uv run python -m letmiga.generator --format format1 --out generated
uv run letmiga run generated/format1/handover_A --field-map tests/fixtures/format1_field_map.json
```

The run database is `state/letmiga.db`.
