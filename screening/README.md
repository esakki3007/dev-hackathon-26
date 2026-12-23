# Vision Plan Build Agent

A FastAPI service that checks Vision plan builds. Automation pre-fills Phoenix and Zeus for a new
Vision case. This service reads the case documents, extracts the facts with one model call,
checks every fact against its source page, runs the 14 business rules in code, and proposes
corrections with a routing outcome. It never changes Phoenix or Zeus. A reviewer approves every
change. Python 3.12, managed with **uv**.

Docs: [INTEGRATION](docs/INTEGRATION.md) (contract with the dashboard) ·
[ARCHITECTURE](docs/ARCHITECTURE.md) (flow, code map, deviations) ·
[API](docs/API_DOCUMENTATION.md) · [VALIDATION_RULES](docs/VALIDATION_RULES.md) (pre-checks,
outcome, output) · [vision_rules.md](src/app/validation/rules/vision_rules.md) (each rule) ·
[LLM_EXTRACTION](docs/LLM_EXTRACTION.md) (model call, guardrails, security) ·
[DATABASE_SCHEMA](docs/DATABASE_SCHEMA.md) (what is read and written) ·
[reference-analysis](docs/reference-analysis.md) (the reference documents in `docs/reference/`).

## Where it fits

The dashboard (colleague's Angular + Fastify app, `esakki3007/dev-hackathon-26`) uploads the case
documents to Azure Blob and writes `Cases` and `CaseDocuments` in Azure SQL with Status `UPLOADED`.
This service picks the case up (poller, or the dashboard's "Run validation" button after the patch in
[docs/integration](docs/integration/colleague-validate-route.patch)), validates it and writes the
results back to the same tables. The dashboard's existing Validation page reads them from SQL.

## How a case runs

```
UPLOADED -> claim (VALIDATING) -> PRE-01..05 -> download from Blob + Python extraction -> PRE-06..09
         -> one AI call (Azure AI Foundry GPT-5.4: SourceFacts + page evidence) -> grounding -> PRE-10..18
         -> VIS-R01..R14 in Python -> BuildOutput JSON to Blob -> SQL in one transaction
         -> REVIEW_REQUIRED | BLOCKED | VALIDATION_ERROR        (status words are settings)
```

- **Extraction is hybrid.** Python reads PDF, DOCX, XLSX, PPTX and HTML (text, tables, every sheet). The
  model is used once per case, only to read the free text of the Case Profile and Sold Quote into a
  fixed schema with a page quote for every value. Every quote is checked against the page; an
  unsupported value is dropped. The census and the Phoenix/Zeus pre-fill workbook are read by Python
  only and never sent to the model.
- **Rules are code.** The 14 Vision rules (VIS-R01..R14, from the workbook `Business_Rules` sheet and the
  SOP), all counts and the final status are computed in Python. The model never decides a result.
- **Products.** VISION: Vision rules. ALL: Vision rules plus Dental. DENTAL: Dental only. The reference
  documents contain no Dental rules, so Dental is recorded as `DEN-00 NOT_EVALUATED` (a DENTAL-only case
  ends `BLOCKED` with that reason). Nothing is invented.
- **Matching** is exact after normalisation (dates, states, network names, payer percentages), as the
  references define. There is no embedding or similar-record search because no reference rule asks for
  one and no embedding deployment exists. `BuildOutput.matching` reports the method and counts.
- **Pre-fill.** The rules compare the documents with the current Phoenix/Zeus values. Upload the
  pre-fill workbook (a workbook with `Phoenix_CPs`, `Phoenix_VISBEN`, `Zeus_Current` sheets, such as the
  test-data workbook) as **Supporting Guidance**; rows are selected by the plan number. Without it the
  case ends `BLOCKED` with PRE-06.

At most `MAX_CONCURRENT_CASES` run at once. A compare-and-set claim makes sure each case is validated
once; a second trigger gets 409.

## Routes and what they connect to

The browser only talks to the Node API. The Node API talks to Azure SQL, Blob and (for validation) this
FastAPI service. FastAPI talks to SQL, Blob and the AI model. Angular never calls FastAPI.

```
Angular (4200)  --/api-->  Node API (3000)  --+--> Azure SQL    (Cases, CaseDocuments, runs, results, audit)
                                              +--> Azure Blob   (upload the documents)
                                              +--> FastAPI (8000)  POST /case/{id}/validate  [X-API-Key]
                                                     +--> Azure SQL   (read the case and documents; write results)
                                                     +--> Azure Blob  (download documents, save output JSON)
                                                     +--> Azure AI Foundry GPT-5.4 (one extraction call)
```

In the single-image build nginx sits in front on port 8080: `/` is Angular and `/api` goes to Node.
FastAPI is not published.

### Dashboard pages (Angular, one `AppComponent`, no Angular Router)

| Page | What the user does | Node route it calls |
|---|---|---|
| New case | Enter a name and product, add the files, upload | `POST /api/cases` |
| Case dashboard | See all cases and their status | `GET /api/cases` |
| Case details | See the documents, click **Run validation** | `GET /api/cases/{id}/documents`, `POST /api/cases/{id}/validate` |
| Validation & Exceptions | See the outcome, rule results and exceptions | `GET /api/cases/{id}/validation` |
| Review & Build | Approve or reject the case | `GET /api/cases/{id}/review`, `POST /api/cases/{id}/approve` or `/reject` |

The case id comes from the case list (`GET /api/cases`) or from the upload reply (`data.caseId`). It is
kept in the component as `activeCaseId` and put in every URL above.

### Node API (port 3000)

| Route | Use | Connects to |
|---|---|---|
| `GET /health` | Liveness | None |
| `POST /api/cases` | Upload documents and create the case (status `UPLOADED`). Returns `data.caseId` | Blob (files), SQL `Cases`, `CaseDocuments`, `AuditLogs` |
| `GET /api/cases` | List cases with document counts. **Use this to find a case id** | SQL |
| `GET /api/cases/{id}` | One case | SQL |
| `GET /api/cases/{id}/documents` | File names, categories, sizes | SQL `CaseDocuments` |
| `POST /api/cases/{id}/validate` | Run the validation and return the result (200), or 202 if still running | **FastAPI** `POST /case/{id}/validate`, with `PYTHON_API_URL`, `PYTHON_API_KEY`, `PYTHON_TIMEOUT_MS` |
| `GET /api/cases/{id}/validation` | Latest run, its rule results and the exceptions | SQL `ValidationRuns`, `ValidationResults`, `Exceptions` |
| `GET /api/cases/{id}/review` | Case summary for the review page | SQL |
| `POST /api/cases/{id}/approve`, `/reject` | Record the human decision and set the case status | SQL `ReviewActions`, `Cases`, `AuditLogs` |

The validate route needs the patch in [docs/integration](docs/integration/colleague-validate-route.patch).
Without it the dashboard writes a fake `DEMO_STUB` run. Errors are passed on with a clear message: 404 case
not found, 400 bad id, 409 already running, 422 product not handled, 502 service error, 503 service
unreachable.

### FastAPI service (port 8000)

Every route except `/health` needs the header `X-API-Key: <APP_API_KEY>`. Case ids are checked against the
`Cases` table: a badly formed id gives 400 and an unknown id gives 404. FastAPI has no route that lists
cases, so get the id from the Node API or from SQL.

| Route | Use | Connects to |
|---|---|---|
| `GET /health` | Liveness (no key) | None |
| `GET /ready` | Readiness: checks SQL and Blob, 503 if either fails | SQL, Blob |
| `POST /case/{id}/validate` | **The dashboard's call.** Validates the case and returns the results (200), or 202 after `VALIDATE_WAIT_SECONDS`. 409 if already running | SQL, Blob, GPT-5.4; writes SQL and Blob only when writes are on |
| `POST /cases/{id}/validate` | Starts a run and returns 202 at once (used by the poller) | Same |
| `GET /cases/{id}/runs/latest` | The latest result JSON of the case | Blob (output JSON) or memory |
| `GET /validation/rules` | The 14 rule texts and state guidance | None |
| `GET /validation/status` | How the service is configured (no secrets) | None |
| `GET /cases/{id}` | The case row | SQL `Cases` |
| `GET /cases/{id}/documents` | The case's `CaseDocuments` rows | SQL |
| `GET /cases/{id}/history?kind=` | Runs, results, audit or review rows (`validation_runs`, `validation_results`, `audit`, `review`) | SQL |
| `POST /cases/{id}/extractions`, `GET /extractions/{id}`, `GET /cases/{id}/extractions/latest` | Read the case documents without running the rules (for inspection) | SQL, Blob |
| `GET /extract/blob`, `GET /extract/blob/properties` | Read one blob by name | Blob |
| `GET /blobs`, `GET /blobs/search`, `GET /blobs/{name}` | List, search and download blobs | Blob |
| `GET /sql/tables`, `GET /sql/schema` | Browse the tables and the discovered schema (read-only) | SQL |

Full request and response details, including the validate response body, are in
[docs/API_DOCUMENTATION.md](docs/API_DOCUMENTATION.md). Interactive docs are at `/docs` outside production.

## What is written (only when `VALIDATION_WRITE_ENABLED=true`)

| Table / place | What |
|---|---|
| `Cases` | `Status` (UPLOADED -> VALIDATING -> final), `UpdatedAt` |
| `ValidationRuns` | one row per run: `Status` RUNNING -> COMPLETED/FAILED, `ExecutionMode = PYTHON_AGENT` |
| `ValidationResults` | one row per rule and pre-check that matters: `RuleCode`, `Title`, `Result` (PASS, FAIL, WARNING, NOT_EVALUATED), `Details` (reason and proposed field changes) |
| `Exceptions` | one OPEN row per result that is not PASS (`Severity` BLOCKER for FAIL, WARNING otherwise) |
| `AuditLogs` | VALIDATION_STARTED, DOCUMENTS_EXTRACTED, VALIDATION_COMPLETED / FAILED / ERROR |
| Blob | `{CaseId}/outputs/{ValidationRunId}.json`: the full BuildOutput |

Never written: `CaseDocuments`, `ReviewActions` (the reviewer's decision), Phoenix, Zeus, the schema.

## Setup

```
uv sync --locked
cp .env.example .env          # fill in the values (see the comments in the file)
uv run python scripts/check_sql_connection.py   # DNS, port 1433, login (SELECT 1)
uv run python scripts/check_schema.py           # tables, columns and the roles the service needs
uv run python scripts/check_ai_connection.py    # one tiny model call, needs AI_ENABLED=true
uv run uvicorn app.main:app --app-dir src
```

All three checks are read-only and print no secrets. Required settings: `SQL_*`,
`AZURE_STORAGE_CONTAINER` and a connection string or account URL; with `AI_ENABLED=true` also
`AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY` and `AZURE_OPENAI_EXTRACTION_DEPLOYMENT` (the deployment
**name** from the Foundry portal). Missing values stop startup. `APP_API_KEY` is required with
`APP_ENV=production`.

To run the full flow locally, set `AI_ENABLED=true`, `VALIDATION_WORKER_ENABLED=true` and
`VALIDATION_WRITE_ENABLED=true`, start the service, and upload a case on the dashboard.

Worker outside the API: `uv run python scripts/validation_worker.py --once` (dry run), add `--write`.

Test runs with the real model that write nothing to Azure:

```
uv run python scripts/run_mock_cases.py --all      # 25 mock cases built from docs/reference; SQL and Blob faked
uv run python scripts/run_live_blob_cases.py       # the dashboard's real uploads from Azure Blob; SQL faked
```

Both save `output.json` per case under `local/` (gitignored).

`dental_on_plan` is evidence-based. It is true only when the case's sold coverages name Dental, and
false only when a document explicitly excludes Dental. Otherwise it is null. Python re-checks the
quoted line in grounding and clears values that the quote does not support (`extraction.cleared`).
No rule uses this fact (VIS-R12 reads the Zeus coverage list), so it does not change any outcome.

## Run in a container locally

`Dockerfile.fullstack` is the only Docker file. It builds and runs the whole app in one image: nginx
serves the Angular dashboard on port 8080 and passes `/api` to the Node API, which calls the FastAPI
service inside the same container. Only 8080 is published, so the Python service and its key are not
reachable from outside. The image is multi-stage, runs as a non-root user and has a health check that
covers all three programs.

```
docker compose up --build                                               # http://localhost:8080
# or, without compose:
docker build -f Dockerfile.fullstack -t plan-build-fullstack .
docker run --rm -p 8080:8080 --env-file .env plan-build-fullstack
```

- Secrets are never copied into the image: `.dockerignore` excludes `.env` and the values are passed at
  run time. One `.env` serves both parts. Node reuses `APP_API_KEY` as `PYTHON_API_KEY` and talks to
  `http://127.0.0.1:8000`. The image runs in production mode, so set `APP_API_KEY`; without it every
  protected request is refused with 401.
- The dashboard is a separate GitHub repository. The build clones it at the commit in `APP_REF`,
  applies `docs/integration/colleague-validate-route.patch` (the build fails if the patch no longer
  applies) and points Angular at the relative path `/api`. Use `--build-arg APP_REF=<sha>` or
  `--build-arg APP_REPO=<url>` to build another version. The build needs access to github.com and the
  npm and PyPI registries.
- If any of the three programs stops, the container stops, so the platform restarts it.
- The dashboard's upload route writes to Azure SQL and Blob, as it does in its own deployment.
  Validation writes stay off unless `.env` sets `VALIDATION_WRITE_ENABLED=true`.
- Podman works the same way (`podman build`, `podman run`). The container needs outbound access to Azure
  SQL (1433), Blob Storage and the AI endpoint.

## Deploy to Azure Container Apps

Needs the Azure CLI and rights on the resource group. Builds in Azure, so no local Docker is needed.
Replace the `<...>` values; keep secrets in `--secrets`, never in the image.

```
az login
az acr build -r <registry> -f Dockerfile.fullstack -t vision-plan-build-agent:1 .
az containerapp create -g <resource-group> -n vision-plan-build-agent \
  --environment <containerapps-environment> \
  --image <registry>.azurecr.io/vision-plan-build-agent:1 --registry-server <registry>.azurecr.io \
  --target-port 8080 --ingress internal --min-replicas 1 --max-replicas 1 \
  --secrets sql-password=<...> storage-conn=<...> aoai-key=<...> app-key=<...> \
  --env-vars APP_ENV=production APP_API_KEY=secretref:app-key \
    SQL_SERVER=<...> SQL_DATABASE=<...> SQL_USER=<...> SQL_PASSWORD=secretref:sql-password \
    AZURE_STORAGE_CONNECTION_STRING=secretref:storage-conn AZURE_STORAGE_CONTAINER=<...> \
    AI_ENABLED=true AI_PROVIDER=azure_openai AZURE_OPENAI_ENDPOINT=<...> \
    AZURE_OPENAI_API_KEY=secretref:aoai-key AZURE_OPENAI_EXTRACTION_DEPLOYMENT=<...> \
    VALIDATION_WORKER_ENABLED=true VALIDATION_WRITE_ENABLED=true \
    STATUS_REVIEW_PENDING=REVIEW_REQUIRED STATUS_VALIDATION_FAILED=BLOCKED
```

- This one app serves the dashboard and the validation service, so there is nothing else to wire up:
  Node reaches FastAPI on `127.0.0.1` and reuses `APP_API_KEY`. The dashboard has no login of its own,
  so keep `--ingress internal` (or restrict access) unless public access is intended. Use `--ingress
  external` only to open it to the internet on purpose.
- One replica keeps the poller single; the compare-and-set claim still prevents double processing.
- Azure SQL firewall: allow Azure services (or the environment's outbound IPs).
- Verify: `GET /health` (200) on port 8080, open the dashboard, upload a case and watch the status change.
  The FastAPI checks (`/ready`, `/validation/status`) are not published; run them with `docker exec` inside
  the container or from the Container Apps console, using `X-API-Key` against `http://127.0.0.1:8000`.

## Quality checks

```
uv run pytest                          # offline: fakes for SQL, Blob and the model
uv run pytest -m live                  # real Azure (needs network access to SQL and Blob)
uv run ruff check . && uv run ruff format --check .
uv run bandit -r src
uv export --format requirements-txt --no-dev --no-emit-project -o r.txt && uv run pip-audit -r r.txt
```

## Status (this machine, 2026-12-22)

| Item | Status |
|---|---|
| Pre-checks, extraction, grounding, rule engine, BuildOutput, writer, worker, API | **Implemented** |
| Azure AI Foundry provider (chat completions, JSON schema, no fallback) | **Tested live** (`check_ai_connection.py`, GPT-5.4) |
| 25 mock cases, real model, SQL and Blob faked | **Tested**: 25/25 completed, 11/11 key facts, outcomes, changes and TX CPs match golden |
| Live Blob + real model on the dashboard's 2 uploads, SQL faked | **Ran**. Both uploads contain unrelated PDFs (not plan documents), so the model returned nulls and PRE-11 stopped them, as it should |
| Writer on the real schema (Title, Exceptions, ExecutionMode, results linked to the run) | **Tested with a fake shaped like the real tables** |
| Products VISION / ALL / DENTAL, summary and matching counts | **Tested with fakes** |
| Offline test suite | **Tested locally**: 623 passed |
| Ruff, Bandit, requirements sync | **Tested locally**: clean |
| Azure SQL | Login and schema roles passed earlier today (read-only). Now the corporate DNS servers time out on the host, although public DNS resolves it and TCP 1433 is open. **Writes not tested live** |
| Azure Blob reads | **Tested against Azure** earlier (list, download, extract) |
| Full live run (upload -> validate -> dashboard) | **Not tested yet**: needs SQL reachable and a real test upload |
| Docker image (`Dockerfile.fullstack`), Azure Container Apps | **Not built**: no Docker here, and the Podman VM could not pull the base image (the corporate proxy re-signs TLS). The steps were rehearsed natively: patch apply, Angular production build, Node `tsc` build, and the start script with stub programs. The nginx config and a real container run are untested. No Azure CLI |

## Layout

`src/app/{api,core,db,storage,extraction,agent,validation}` · `tests/{unit,integration,security,fixtures}` ·
`scripts/{check_sql_connection,check_schema,check_ai_connection,run_mock_cases,run_live_blob_cases,validate_setup,validation_worker,extract_rules,reference_report}.py` · `docs/` ·
`Dockerfile.fullstack`, `docker-compose.yml`, `.github/workflows/ci.yml`.

Credentials were pasted into a chat earlier. **Rotate the SQL password and the storage key.**
