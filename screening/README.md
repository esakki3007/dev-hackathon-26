# Vision Plan Build Agent

A FastAPI service that validates Vision plan builds. For each case uploaded through the Plan Build
dashboard, it reads the case documents from Azure Blob Storage, extracts the plan facts with one
Azure AI Foundry (GPT-5.4) call, checks every fact against its source page, runs the 14 Vision
business rules in Python and records the results in Azure SQL.

The model only reads documents. Every rule result, count and case status is decided by deterministic
Python code. The service never changes Phoenix or Zeus; a reviewer approves every proposed change.

## Documentation

| Document | Contents |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Processing flow, code map, AI extraction, guardrails, security |
| [docs/API.md](docs/API.md) | Routes, the validate contract, dashboard call flow, tested results |
| [docs/DATABASE.md](docs/DATABASE.md) | Tables read and written, schema discovery, status words |
| [docs/VALIDATION_RULES.md](docs/VALIDATION_RULES.md) | Pre-checks, run endings, output JSON |
| [vision_rules.md](src/app/validation/rules/vision_rules.md) | What each rule VIS-R01 to VIS-R14 does |
| [docs/INTEGRATION.md](docs/INTEGRATION.md) | Contract with the dashboard and the patch for its validate route |
| [docs/api_documentation.html](docs/api_documentation.html) | Interactive API test page (open in a browser) |

## How it works

```
Angular dashboard -> Node API -> POST /cases/{case_id}/validate  (this service)
                                   |
                                   +-> Azure SQL    read the case and its documents
                                   +-> Azure Blob   download the documents
                                   +-> GPT-5.4      one structured extraction call
                                   +-> Python       grounding, pre-checks, rules VIS-R01..R14
                                   +-> Azure SQL    write the run, results, exceptions, audit, case status
```

One call does everything. The route waits up to `VALIDATE_WAIT_SECONDS` (120 s) and returns:

```json
{"validationRunId": "<ValidationRuns id>", "status": "REVIEW_REQUIRED", "executionMode": "DEMO_STUB"}
```

`status` is `REVIEW_REQUIRED` when the rules ran, `BLOCKED` when a pre-check stopped the run, and
`VALIDATING` (HTTP 202) when the run is still going; it then finishes in the background.

## Quick start

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --locked
cp .env.example .env                              # fill in the values
uv run python scripts/check_sql_connection.py     # read-only connection checks; print no secrets
uv run python scripts/check_schema.py
uv run python scripts/check_ai_connection.py
uv run uvicorn app.main:app --app-dir src --port 8000
```

Interactive OpenAPI docs are at `http://localhost:8000/docs` (disabled when `APP_ENV=production`).

## Configuration

All settings come from environment variables (`.env` locally). See [.env.example](.env.example).

| Setting | Purpose |
|---|---|
| `SQL_SERVER`, `SQL_DATABASE`, `SQL_USER`, `SQL_PASSWORD` | Azure SQL |
| `AZURE_STORAGE_CONNECTION_STRING` or `AZURE_STORAGE_ACCOUNT_URL`, `AZURE_STORAGE_CONTAINER` | Azure Blob Storage |
| `AI_ENABLED`, `AI_PROVIDER=azure_openai`, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_EXTRACTION_DEPLOYMENT` | Model |
| `VALIDATION_WRITE_ENABLED` | `false` (default) = dry run, nothing is saved |
| `VALIDATION_WORKER_ENABLED` | Poll for `UPLOADED` cases in the background |
| `VALIDATION_EXECUTION_MODE` | Value returned as `executionMode` and stored in `ValidationRuns` (default `DEMO_STUB`) |
| `STATUS_*` | Case status words used by the dashboard |

The service refuses to start when a required setting is missing. Secrets are never logged or returned.

## Scripts

| Script | Purpose |
|---|---|
| `scripts/check_sql_connection.py` | DNS, port 1433 and login check |
| `scripts/check_schema.py` | Tables, columns and the roles the service needs |
| `scripts/check_ai_connection.py` | One small model call (no case data) |
| `scripts/validation_worker.py` | Run the poller outside the API (`--once`, `--write`) |
| `scripts/extract_rules.py` | Rebuild `vision_rules.json` from the business rules workbook |

## Deployment

The [Dockerfile](Dockerfile) builds the service on `python:3.12-slim` and listens on port **8080**.

```bash
docker build -t vision-plan-build-agent .
docker run --rm -p 8080:8080 --env-file .env vision-plan-build-agent
```

- `.env` is excluded from the image; pass settings at run time or as platform secrets.
- The SQL driver (`mssql-python`) needs the Debian packages `libltdl7`, `libkrb5-3` and
  `libgssapi-krb5-2`. If `/ready` reports a SQL failure with "Failed to load the driver", add them to the image.
- Point the dashboard's `PYTHON_API_URL` at this container on port 8080.
- The container needs outbound access to Azure SQL (1433), Blob Storage and the AI endpoint.

Verify a deployment:

```bash
curl https://<host>/health        # {"status":"ok"}
curl https://<host>/ready         # {"sql":"ok","blob":"ok"}
```

## Quality checks

```bash
uv run pytest                     # offline; SQL, Blob and the model are faked
uv run ruff check . && uv run ruff format --check .
uv run bandit -r src
```

## Status

| Area | Status |
|---|---|
| Extraction, grounding, pre-checks, rules, writer, API | Implemented; 615 offline tests pass |
| GPT-5.4 extraction | Tested live on the reference documents |
| Validate route against live SQL and Blob (writes off) | Tested live |
| Live SQL writes | Tested against a fake with the real schema; not yet run on the live database |
| Container image | Build and run not verified in this environment |

## Before production

- No route requires authentication. Keep the service on a private network or behind a gateway.
- Use a SQL login limited to the tables the service reads and writes, and restrict the SQL firewall.
- Rotate the SQL password, storage key and model key used during development.

## Project layout

```
src/app/      api, core, db, storage, extraction, agent, validation
tests/        unit, integration, security, fixtures
scripts/      connection checks, worker, rule extraction
docs/         documentation, reference documents, dashboard patch
```
