# API

No route requires an API key; keep the service on a private network. Errors share one shape:

```json
{"error": {"code": "not_found", "message": "Case not found", "request_id": "..."}}
```

Interactive OpenAPI docs are at `/docs` outside production. A standalone test page is in
[api_documentation.html](api_documentation.html).

## Routes

| Route | Purpose |
|---|---|
| `GET /health` | Liveness; no dependency calls |
| `GET /ready` | Readiness: checks SQL and Blob; 503 when either fails |
| `POST /cases/{case_id}/validate` | **Validate a case** (the dashboard's call); see below |
| `GET /cases/{case_id}/runs/latest` | The latest BuildOutput JSON (output blob, else process memory); 404 when none |
| `GET /validation/rules` | Rule texts, SIT state guidance and the Model CP table |
| `GET /validation/status` | Switches, model deployment name, limits and status words (no secrets) |
| `GET /cases/{case_id}` | The case row |
| `GET /cases/{case_id}/documents` | The case's documents in inserted order |
| `GET /cases/{case_id}/history?kind=` | `validation_runs`, `validation_results`, `audit` or `review` rows |
| `GET /extract/blob?name=`, `GET /extract/blob/properties?name=` | Extract or describe one blob (no model call) |
| `GET /blobs`, `GET /blobs/search?q=`, `GET /blobs/{name}` | List, search and download blobs |
| `GET /sql/tables`, `GET /sql/schema` | Tables and discovered schema roles (read-only) |

## POST /cases/{case_id}/validate

**Input:** the case id (GUID) in the path. No body, no headers.

The service checks the case in SQL, claims it, downloads and extracts the documents, calls the
model once, runs the pre-checks and rules, and records the results. It waits up to
`VALIDATE_WAIT_SECONDS` (default 120) for the run to finish.

**Response:**

```json
{"validationRunId": "6F1C2B9E-3D4A-4E8B-9A71-2C5D8E0F1A23", "status": "REVIEW_REQUIRED", "executionMode": "DEMO_STUB"}
```

| Field | Meaning |
|---|---|
| `validationRunId` | The `ValidationRuns` row id; `null` in dry-run mode (`VALIDATION_WRITE_ENABLED=false`) |
| `status` | The case status the run leaves: `REVIEW_REQUIRED` (rules ran), `BLOCKED` (a pre-check failed), `VALIDATING` (still running) |
| `executionMode` | `VALIDATION_EXECUTION_MODE` (default `DEMO_STUB`); also written to `ValidationRuns.ExecutionMode` |

| HTTP | When |
|---|---|
| 200 | The run finished. A rule FAIL or a pre-check failure is still 200 |
| 202 | Still running after `VALIDATE_WAIT_SECONDS`; it finishes in the background (`status: VALIDATING`) |
| 400 | The id is not a GUID |
| 404 | Unknown case |
| 409 | Already being validated, or waiting for review (write mode) |
| 422 | Product not handled |
| 424 | The SQL schema could not be resolved |
| 429 | Rate limit |
| 502, 503, 504 | SQL, Blob or model failed, unavailable or timed out |

Rule results, field rows and exceptions are read from SQL (`ValidationResults`, `Exceptions`) or
from `GET /cases/{case_id}/runs/latest`.

## Dashboard call flow

The browser talks only to the Node API. Only the validate route reaches this service.

| Screen action | Node route | Reaches this service |
|---|---|---|
| Upload a case | `POST /api/cases` | No |
| Open the case list | `GET /api/cases` | No |
| Open a case | `GET /api/cases/{caseId}/documents` | No |
| Run validation | `POST /api/cases/{caseId}/validate` | **Yes**: `POST /cases/{caseId}/validate` |
| Open the validation page | `GET /api/cases/{caseId}/validation` | No (reads SQL) |
| Open the review page | `GET /api/cases/{caseId}/review` | No |
| Approve or reject | `POST /api/cases/{caseId}/approve` or `/reject` | No |

Node wraps the reply as `{"success": true, "data": {validationRunId, status, executionMode}}`, or
`{"success": false, "message": "..."}` on an error. When this service is unreachable or times out,
Node answers 503.

## Tested results (2026-12-23)

Run against the live Azure SQL and Blob Storage with writes off.

| Test | HTTP | Response |
|---|---|---|
| Real case whose files are missing from Blob | 200 (4.7 s) | `{"validationRunId":null,"status":"BLOCKED","executionMode":"DEMO_STUB"}` |
| Unknown case (all-zero GUID) | 404 | `{"error":{"code":"not_found",...}}` |
| Malformed id | 400 | `{"error":{"code":"invalid_request",...}}` |
| Readiness | 200 | `{"sql":"ok","blob":"ok"}` |

Not yet tested live: a full run to `REVIEW_REQUIRED` with writes on (no live case currently has its
files in Blob). 409, 422, 202 and 5xx responses are covered by the offline tests.
