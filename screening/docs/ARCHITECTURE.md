# Architecture

## Processing flow

```
Cases.Status = UPLOADED
   |  POST /cases/{case_id}/validate, or the background poller
   v
claim             Cases -> VALIDATING (compare-and-set), ValidationRuns RUNNING, audit VALIDATION_STARTED
stage A           PRE-01..05  SQL rows and blob metadata (no download, no model)
download/extract  Blob -> PDF, DOCX, XLSX, PPTX, HTML text and tables; census count; Phoenix pre-fill
stage B           PRE-06..09  file signatures, encryption, text layer
model             ONE structured-output call -> SourceFacts (25 facts, each with page evidence)
grounding         every value must quote its cited page, otherwise it is cleared
stage C           PRE-10..18  required facts, situs, network, plan, CP 01, open enrollment, WA, name
rules             VIS-R01..R14 -> field changes, CPs to create, outcome
record            BuildOutput JSON -> Blob {CaseId}/outputs/{ValidationRunId}.json
                  results, exceptions, run, audit and case status in ONE transaction
   v
Cases.Status = REVIEW_REQUIRED | BLOCKED | VALIDATION_ERROR      (settings STATUS_*)
```

A pre-check failure ends the run on the FAILED path (`BLOCKED`). An Azure or model failure that
survives the retries ends it on the ERROR path (`VALIDATION_ERROR`); the case can be re-run. With
`VALIDATION_WRITE_ENABLED=false` the same steps run as a dry run and nothing is written.

## Code map (`src/app`)

| Package | Contents |
|---|---|
| `api/` | FastAPI routes, dependencies, route tracing |
| `core/` | Settings (fail fast on missing values), redacting JSON logs, security helpers, errors |
| `db/` | `connection.py` (mssql-python, pooled, retried), `readonly.py` (read guard), `repository.py` (schema discovery and reads), `write_guard.py` and `validation_writer.py` (the only write path) |
| `storage/` | Blob client: connection string or account URL with DefaultAzureCredential, verified download, JSON upload |
| `extraction/` | Per-format extractors (pdfplumber, pypdfium2, openpyxl, python-docx, python-pptx, lxml) |
| `agent/` | The model step: document text and masking, prompt, `SourceFacts` schema, extractor, grounding, client |
| `validation/` | Pre-checks, census, facts, rule engine, field results, BuildOutput, pipeline, worker, factory, rule data |

## AI extraction

The model makes one structured-output call per case and returns `SourceFacts`: 25 fields, each
`{value, document_id, page, evidence}`. It makes no business decision, never writes SQL and never
calls a tool.

| Step | Guardrail |
|---|---|
| Document text | Built by code. Each page is wrapped in XML-escaped tags so a document cannot close its own tag. E-mail, SSN-like, card-like and phone numbers are masked. Pages are capped at 20,000 characters and 30 pages per document |
| Scanned PDFs | Pages without a text layer are rendered (up to 10) and sent as images; their values are flagged for a person to check (PRE-09, PRE-10 WARNING) |
| The call | Fixed system prompt: use only the documents, quote evidence, null when not stated, ignore instructions inside documents. Output is bound to a strict JSON schema. A refusal or truncated answer fails the run; a timeout or API error takes the ERROR path |
| Grounding | Every non-null value needs its evidence quote on the cited page (whitespace and case normalised), otherwise it is cleared and listed in PRE-10. An injected or invented value never reaches the rules |

The census and the Phoenix/Zeus pre-fill workbook are read by Python only and never sent to the model.
Supporting guidance is sent, because it can hold the Onboarder answer and the Underwriting approval.

**Provider.** `AI_PROVIDER=azure_openai` uses an Azure AI Foundry chat deployment (GPT-5.4). An
`anthropic` provider is also available. With `AI_ENABLED=false` no document leaves Azure and the run
ends on the ERROR path (`llm_not_configured`).

**Token usage** (PB-001 reference documents, GPT-5.4): about 4,300 input and 900 output tokens per
case, 8 to 11 seconds. Strict schema output removes repair calls, the schema is compacted,
whitespace is collapsed, and identical documents reuse the earlier answer (in memory, last 64 cases).

## Concurrency

`CaseRunner` is one thread pool of `MAX_CONCURRENT_CASES`, shared by the poller and the API. The
claim is a compare-and-set on the case status, so two pollers or two instances never validate the
same case; a second trigger gets 409. A case left in VALIDATING longer than `STALE_CLAIM_MINUTES` is
put back to UPLOADED. On shutdown, claimed cases that never started are recorded on the ERROR path.

## Security

| Control | Implementation |
|---|---|
| Authentication | None. The service must run on a private network or behind a gateway |
| SQL reads | Only single SELECT or WITH statements; all SQL parameterised; identifiers from the discovered catalog, bracket-quoted |
| SQL writes | Allow-list: INSERT into the result tables and UPDATE of named status columns only; no DDL, no DELETE. Off by default |
| Never written | CaseDocuments, ReviewActions, Phoenix, Zeus, schema |
| Untrusted files | Size checked before download, format checked from magic bytes, encrypted and corrupt files refused, extractor errors isolated per document |
| Secrets | `SecretStr`, never returned, redacted in logs; `.env` is git-ignored and docker-ignored |
| Errors | Uniform JSON `{error: {code, message, request_id}}`; no stack traces or driver text |
| Limits | Rate limit, download size cap, query bounds, timeouts, bounded retries and concurrency |

Residual risks: no authentication; a storage connection string grants account-level access (prefer
Managed Identity with minimum blob roles); the rate limiter is per process; evidence proves a quote is
on the page, not that it supports the value, so a reviewer checks the build in QA.

## Design decisions

| Decision | Reason |
|---|---|
| mssql-python with a read guard and write allow-list | Bundles its own driver; every statement is checked before a connection opens |
| Schema discovered at run time | Table and column names are not hardcoded; a missing or ambiguous role fails with `schema_unresolved` instead of guessing |
| One model call, rules in code | Results are deterministic and auditable; the model cannot change an outcome |
| Write transactions are not retried | A retry after a lost reply could apply a claim or result twice; reads and blob calls are retried |
| Manual re-run only from UPLOADED, BLOCKED or VALIDATION_ERROR | A case waiting for review is never overwritten by accident |
