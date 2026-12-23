# Integration with the dashboard (colleague's component)

Two services share one Azure SQL database and one Blob container. Neither calls the other's
database tables in a way the other does not expect.

| | Dashboard (Angular + Fastify, `esakki3007/dev-hackathon-26`) | This service (Python, FastAPI) |
|---|---|---|
| Owns | upload, `Cases` + `CaseDocuments` insert, review decision (`ReviewActions`, Status APPROVED/REJECTED) | validation: `ValidationRuns`, `ValidationResults`, `Exceptions`, validation `AuditLogs`, Status during validation, output JSON |
| Reads | `ValidationRuns` (latest), `ValidationResults` (by run), `Exceptions` (by case) | `Cases`, `CaseDocuments`, the uploaded blobs |

## Data contract

- **Case**: `Cases.CaseId` (GUID), `Product` VISION / DENTAL / ALL, `Status` = `UPLOADED` after upload.
- **Documents**: `CaseDocuments.Category` = caseProfile, soldQuote, employeeCensus, supportingGuidance;
  `BlobName` = `{CaseId}/{category}/{DocumentId}.{ext}` in the shared container.
- **Pre-fill**: the Phoenix/Zeus pre-fill workbook (sheets `Phoenix_CPs`, `Phoenix_VISBEN`,
  `Zeus_Current`) is uploaded as a `supportingGuidance` xlsx. No dashboard change needed.
- **Status flow** (words are settings on this side, `STATUS_*`):
  `UPLOADED -> VALIDATING -> REVIEW_REQUIRED | BLOCKED | VALIDATION_ERROR`, then the dashboard sets
  `APPROVED` / `REJECTED`. Only `UPLOADED`, `BLOCKED` and `VALIDATION_ERROR` cases are (re)validated.
- **Results**: `ValidationRuns.Status` RUNNING -> COMPLETED / FAILED, `ExecutionMode = PYTHON_AGENT`.
  `ValidationResults(RuleCode, Title, Result, Details)` with Result PASS, FAIL, WARNING or NOT_EVALUATED;
  `Details` holds the reason and the proposed Phoenix/Zeus changes. `Exceptions` gets one OPEN row per
  non-PASS result (Severity BLOCKER or WARNING). Full JSON: `{CaseId}/outputs/{ValidationRunId}.json`,
  or `GET /cases/{CaseId}/runs/latest` on this service.

## Trigger

1. **Poller** (`VALIDATION_WORKER_ENABLED=true`): every `POLL_INTERVAL_SECONDS`, cases with
   `Status = UPLOADED` and a product in `CASE_PRODUCTS` are claimed and validated. Works with no
   dashboard change.
2. **Button**: with [the patch](integration/colleague-validate-route.patch) applied, the dashboard's
   `POST /api/cases/:id/validate` calls this service's `POST /case/{id}/validate` (header
   `X-API-Key`), waits for the run and returns the results to the Angular app, instead of writing
   its demo stub. Angular never calls this service, so the key stays on the server. Settings on the dashboard backend:
   `PYTHON_API_URL`, `PYTHON_API_KEY` (= this service's `APP_API_KEY`), `PYTHON_TIMEOUT_MS`.
   `PYTHON_TIMEOUT_MS` must be longer than a run (default 120000; a run takes about 20 to 60 s).
   Responses: 200 with the results; 202 still running after `VALIDATE_WAIT_SECONDS`; 409 already
   validating or waiting for review; 422 product not handled; 502/503/504 technical error;
   503 also when this service is unreachable or the call timed out.

Without the patch, pressing "Run validation" writes a `DEMO_STUB` run and overwrites the status, so
do not press it.

## Apply the patch (colleague)

```
git apply path/to/colleague-validate-route.patch
cd backend && npx tsc --noEmit      # type-checks
```
Then set the three `PYTHON_*` values and redeploy. Only the POST validate route, `env.ts` and
`.env.example` change; the GET routes and the UI are untouched.
