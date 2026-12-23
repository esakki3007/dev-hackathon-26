# Dashboard integration

The Plan Build dashboard and this service share one Azure SQL database and one Blob container.
Each service owns its own tables.

| | Dashboard (Angular + Fastify, `esakki3007/dev-hackathon-26`) | This service (Python, FastAPI) |
|---|---|---|
| Owns | upload, `Cases` + `CaseDocuments` insert, review decision (`ReviewActions`, Status APPROVED/REJECTED) | validation: `ValidationRuns`, `ValidationResults`, `Exceptions`, validation `AuditLogs`, Status during validation, output JSON |
| Reads | `ValidationRuns` (latest), `ValidationResults` (by run), `Exceptions` (by case) | `Cases`, `CaseDocuments`, the uploaded blobs |

## Data contract

- **Case**: `Cases.CaseId` (GUID), `Product` VISION / DENTAL / ALL, `Status` = `UPLOADED` after upload.
- **Documents**: `CaseDocuments.Category` = caseProfile, soldQuote, employeeCensus, supportingGuidance;
  `BlobName` = `{CaseId}/{category}/{DocumentId}.{ext}` in the shared container.
- **Pre-fill**: the Phoenix/Zeus pre-fill workbook (sheets `Phoenix_CPs`, `Phoenix_VISBEN`,
  `Zeus_Current`) is uploaded as a `supportingGuidance` xlsx; rows are selected by plan number.
  Without it the run stops at PRE-06 (`BLOCKED`).
- **Status flow** (words are settings on this side, `STATUS_*`):
  `UPLOADED -> VALIDATING -> REVIEW_REQUIRED | BLOCKED | VALIDATION_ERROR`, then the dashboard sets
  `APPROVED` / `REJECTED`. Only `UPLOADED`, `BLOCKED` and `VALIDATION_ERROR` cases are (re)validated.
- **Results**: `ValidationRuns.Status` RUNNING -> COMPLETED / FAILED, `ExecutionMode = DEMO_STUB` (setting `VALIDATION_EXECUTION_MODE`).
  `ValidationResults(RuleCode, Title, Result, Details)` with Result PASS, FAIL, WARNING or NOT_EVALUATED;
  `Details` holds JSON `{message, description, cp}` (see [DATABASE.md](DATABASE.md)). `Exceptions` gets one OPEN row per
  non-PASS rule (Severity BLOCKER or WARNING). Full JSON: `{CaseId}/outputs/{ValidationRunId}.json`,
  or `GET /cases/{CaseId}/runs/latest` on this service.

## Trigger

1. **Poller** (`VALIDATION_WORKER_ENABLED=true`): every `POLL_INTERVAL_SECONDS`, cases with
   `Status = UPLOADED` and a product in `CASE_PRODUCTS` are claimed and validated. Works with no
   dashboard change.
2. **Button**: with [the patch](integration/colleague-validate-route.patch) applied, the dashboard's
   `POST /api/cases/:id/validate` calls this service's `POST /cases/{id}/validate` (no key), waits for the run and returns `{validationRunId, status, executionMode}` to the Angular app, instead of writing
   its demo stub. Angular never calls this service; only Node does. Settings on the dashboard backend:
   `PYTHON_API_URL`, `PYTHON_TIMEOUT_MS`.
   `PYTHON_TIMEOUT_MS` must be longer than `VALIDATE_WAIT_SECONDS` (default 150000 vs 120 s; a run takes about 20 to 60 s).
   Responses: 200 `{validationRunId, status, executionMode}`; 202 still running; 409 already
   validating or waiting for review; 422 product not handled; 502/503/504 technical error;
   503 also when this service is unreachable or the call timed out. See [API.md](API.md).

Without the patch, pressing "Run validation" writes a `DEMO_STUB` run and overwrites the status, so
do not press it.

## Apply the patch

```
git apply path/to/colleague-validate-route.patch
cd backend && npx tsc --noEmit      # type-checks
```
Then set `PYTHON_API_URL` (this service, port 8080 in the container) and `PYTHON_TIMEOUT_MS`, and
redeploy. The patch changes the POST validate route, `env.ts`, `.env.example` and the Angular
validate call and banner; the GET routes are untouched.
