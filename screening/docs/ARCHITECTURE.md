# Architecture

The Vision Plan Build Agent checks the Phoenix and Zeus values that automation pre-filled for a
Vision plan, against the case documents and the business rules, and proposes corrections. It
never changes Phoenix or Zeus. A reviewer approves every change.

## Flow of one case

```
Azure SQL [Case] Status=UPLOADED, Product=VISION
   |  poller (every POLL_INTERVAL_SECONDS) or POST /cases/{id}/validate
   v
claim            Case -> VALIDATING (compare-and-set), ValidationRuns RUNNING, audit STARTED
stage A          PRE-01..05  SQL rows + blob metadata            (no download, no model)
download+extract Blob -> PDF / XLSX / DOCX / PPTX / HTML text, census count, Phoenix pre-fill
stage B          PRE-06..09  file signatures, encryption, text layer (no model)
model            ONE structured-output call -> SourceFacts with evidence (1 retry on bad output)
grounding        every value must quote its cited page, else null
stage C          PRE-10..18  required facts, situs, network, plan, CP 01, OE, WA, name
rules            VIS-R01..R14 in spec order -> field changes, TX CPs, outcome
record           BuildOutput -> Blob {CaseId}/outputs/run-{N}.json
                 results + run + audit + Case status in ONE transaction
   v
[Case] Status = REVIEW_REQUIRED | BLOCKED | VALIDATION_ERROR   (settings STATUS_*)
```

A pre-check FAIL ends the run on the FAILED path. An Azure or model failure that survives the
retries ends it on the ERROR path, and the case can be re-run. So does a run with no model
configured. With writes off, the same steps run
as a dry run and nothing is written.

## Code map (`src/app`)

| Package | Contents |
|---|---|
| `api/` | FastAPI routes, API key dependency |
| `core/` | settings (pydantic-settings, fail fast), redacting JSON logs, security helpers, errors |
| `db/` | `connection.py` (mssql-python, pooled, retried), `readonly.py` (read guard), `repository.py` (schema discovery, case and document reads), `write_guard.py` and `validation_writer.py` (the only write path) |
| `storage/` | `blob_client.py`: connection string or account URL + DefaultAzureCredential, verified download, JSON upload |
| `extraction/` | per-format extractors (pdfplumber and pypdfium2 for PDF, openpyxl, python-docx, python-pptx, lxml) and `service.py` |
| `agent/` | the model step: `documents.py` (page text, masking), `prompts.py`, `schema.py` (SourceFacts), `extractor.py` (one call, one retry), `grounding.py`, `client.py` (Anthropic SDK) |
| `validation/` | `prechecks.py`, `census.py`, `facts.py` (decisions from facts), `engine.py` (rules), `output.py` (BuildOutput), `pipeline.py` (one case), `worker.py` (poller and bounded pool), `factory.py`, `rules/` (rule data and definitions) |

## Concurrency

`CaseRunner` is one thread pool of `MAX_CONCURRENT_CASES`, shared by the poller and the API. The
claim is a compare-and-set on the Case status, so two pollers or two service instances never
validate the same case. A case left in VALIDATING longer than `STALE_CLAIM_MINUTES` is put back to
UPLOADED, only when [Case] has a modified-time column. Set `STALE_CLAIM_MINUTES` above the
longest run time: with several instances, a run slower than that could be reclaimed by another
instance while it is still working (its final write then fails the compare-and-set and changes
nothing, but the case runs twice).

The poller needs a Product column on [Case] to confirm a case is Vision. Without one it does not
poll (logged once); `POST /cases/{id}/validate` still works and PRE-02 records the gap.

`submit` never blocks: extra cases wait in the pool queue. On shutdown, claimed cases that never
started are recorded on the ERROR path, so they are not left in VALIDATING.

## Decisions and deviations from the build prompt

| Spec | Here | Why |
|---|---|---|
| SQLAlchemy Core + pyodbc | mssql-python with a read guard and a write allowlist | Already in the repo and tested. It bundles its own driver, so `SQL_DRIVER` is documented but not read |
| Azure OpenAI | Anthropic SDK (`claude-opus-5-5`) | The repo already had an LLM client. The spec allows reusing it |
| structlog | stdlib logging with a redacting JSON formatter | Already in the repo, redacts secrets |
| Package layout | `src/app` | Kept the existing layout |
| PRE-06 in Stage A | Stage B | Finding the pre-fill sheets needs the file content |
| Rule result | A rule with a routing signal is WARNING even when it proposes changes | A person must act on it |
| Outcomes | Four outcomes, no "undetermined" | Warnings without a signal are listed in `outcome_reasons` |
| BuildOutput | adds `status` and `prechecks` | A FAILED run has the same shape |
| Pre-fill source | a `PHOENIX_PREFILL` document, else any workbook with a `Phoenix_CPs` sheet | Not stated in the spec (open question) |
| Model switch | `AI_ENABLED`, default off | No case data leaves Azure until someone turns it on |
| No model configured | ERROR path (`llm_not_configured`), not FAILED | Nothing is wrong with the case; it can be re-run once the model is on |
| Manual re-run | Only from uploaded, failed or error status | A case waiting for review is not overwritten by accident |
| Write retries | Reads and blob calls are retried; write transactions are not | A retried claim or record could apply twice after a lost reply |
