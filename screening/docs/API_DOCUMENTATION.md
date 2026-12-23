# API

Every route except `GET /health` needs the header `X-API-Key: <APP_API_KEY>`. In production the
service refuses to serve if no key is set. Errors share one shape:
`{"error": {"code", "message", "request_id"}}`. Interactive docs are at `/docs` outside production.

## Service

| Route | What it does |
|---|---|
| `GET /health` | Liveness. No auth, no dependency calls |
| `GET /ready` | Readiness: SQL and Blob. 503 when either fails |

## Validation

| Route | What it does |
|---|---|
| `POST /cases/{case_id}/validate` | Starts a run now and returns **202** `{case_id, accepted, mode, run_number}`. With writes on, the case is claimed (compare-and-set) before 202, so a second call gets 409. With writes off, `mode` is `dry_run` and nothing is written. **404** unknown case, **409** already VALIDATING or running, **422** Product not in `CASE_PRODUCTS` (default VISION, ALL, DENTAL) |
| `POST /case/{case_id}/validate` | The dashboard's call. Same checks and claim as above, but **waits for the run** and returns **200** with the results (body below). A rule FAIL is a normal 200: `status` is `COMPLETED` (rules ran) or `FAILED` (pre-checks stopped the run before the rules; fix the documents). A technical error is an HTTP error with the usual `{error:{code,message}}` body: **404** unknown case, **409** already running or not re-runnable, **422** product, **502** model/blob/processing error, **503** SQL, Blob or AI unavailable or AI off, **504** upstream timeout. After `VALIDATE_WAIT_SECONDS` (default 120) it answers **202** `{caseId, status: "VALIDATING"}` and the run finishes in the background |
| `GET /cases/{case_id}/runs/latest` | The newest BuildOutput: from `{CaseId}/outputs/{ValidationRunId}.json` (or `run-{N}.json` when the table has a run number) when writes are on. Includes `validation_summary` (rule counts) and `matching` (method and counts), else from process memory. 404 when there is none |
| `GET /validation/rules` | Rule texts, SIT state guidance and the Model CP table |
| `GET /validation/status` | Write, worker and model switches, the model deployment name, limits and status words. No secrets |

The background poller (`VALIDATION_WORKER_ENABLED=true`) picks up cases with Status = UPLOADED and
Product in `CASE_PRODUCTS`, at most `MAX_CONCURRENT_CASES` at a time, every `POLL_INTERVAL_SECONDS`.

## Retrieval and extraction (read-only)

| Route | What it does |
|---|---|
| `GET /cases/{case_id}` | The case row |
| `GET /cases/{case_id}/documents` | Documents of the case in inserted order, with type and blob path |
| `GET /cases/{case_id}/history?kind=validation_runs\|validation_results\|audit\|review` | Existing history rows |
| `POST /cases/{case_id}/extractions` | Download and extract every document. Kept in memory only |
| `GET /extractions/{id}`, `GET /cases/{case_id}/extractions/latest` | A stored extraction |
| `GET /extract/blob?name=`, `GET /extract/blob/properties?name=` | Extract or describe one blob |
| `GET /blobs`, `GET /blobs/search?q=`, `GET /blobs/{name}` | List, search and stream blobs |
| `GET /sql/tables`, `GET /sql/schema` | Tables and the discovered schema roles |

## Status codes

| Code | When |
|---|---|
| 401 | Missing or wrong API key |
| 404 | Unknown case, blob or run |
| 409 | The case is already being validated, or its status changed |
| 413 | Blob larger than `MAX_DOWNLOAD_BYTES` |
| 422 | Invalid request, or a product this service does not handle |
| 424 | The SQL schema could not be resolved (`schema_unresolved`) |
| 429 | Rate limit |
| 502, 503, 504 | SQL or Blob failed, unavailable or timed out |


## POST /case/{case_id}/validate: response (200)

camelCase, so the dashboard can use it as is. `status` is the state of the run, `outcome` and every
`result` are business results. Counts are computed in Python.

```json
{
  "caseId": "…", "validationRunId": "…|null", "runNumber": null,
  "status": "COMPLETED", "mode": "WRITTEN",
  "outcome": "ROUTE_TO_INITIAL_UW", "outcomeLabel": "Route to Initial UW",
  "outcomeReasons": [{"ruleId": "VIS-R04", "result": "INFO", "reason": "…"}],
  "summary": {"totalRules": 14, "passedRules": 10, "failedRules": 4, "reviewRequired": 0,
              "notEvaluated": 0, "prechecksFailed": 0},
  "ruleResults": [{"ruleId": "VIS-R01", "result": "PASS", "reason": "…"}],
  "prechecks": [{"ruleId": "PRE-01", "result": "PASS", "reason": "…"}],
  "fieldChanges": [{"system": "PHOENIX", "screen": "VSPP01", "cpNo": null, "field": "…",
                    "oldValue": "…", "newValue": "…", "ruleId": "VIS-R04", "reason": "…"}],
  "cpsToCreate": [{"cpNo": "…", "copyFromCp": "…", "state": "TX", "ruleId": "VIS-R10"}],
  "documents": [{"fileName": "PB-001 Case Profile.pdf", "documentType": "caseProfile"}],
  "openItems": [], "summaryText": "…", "model": "gpt-5.4-2026-03-05", "processedAt": "…Z"
}
```

`mode` is `WRITTEN` (rows saved, `validationRunId` set) or `DRY_RUN` (nothing saved, no run id).
`documents` shows the uploaded file names (the `FileName` column), never blob paths.
