# Validation: pre-checks, rules, outcome and output

One run validates one Vision case. The per-rule definitions are in
[vision_rules.md](../src/app/validation/rules/vision_rules.md). This page covers everything
around the rules.

## Result words

| Result | Meaning |
|---|---|
| PASS | Correct, or not applicable |
| FAIL | A correction is proposed (or, for a pre-check, the run cannot continue) |
| WARNING | A person must look |

## Pre-checks (`validation/prechecks.py`)

A pre-check FAIL stops the run on the FAILED path before the next stage. No model call is made
after a Stage A or Stage B failure. A WARNING is recorded and the run continues.

| Code | Stage | Check |
|---|---|---|
| PRE-01 | A | The case exists |
| PRE-02 | A | Product is VISION. WARNING when [Case] has no product column |
| PRE-03 | A | A Case Profile and a Sold Quote are in CaseDocuments |
| PRE-04 | A | No duplicate Case Profile, Sold Quote or Phoenix pre-fill |
| PRE-05 | A | Every blob exists, is not empty and is at most `MAX_DOCUMENT_MB` |
| PRE-06 | B | A Phoenix pre-fill with CP rows was found (see open questions) |
| PRE-07 | B | Each file's signature matches its extension |
| PRE-08 | B | No file is encrypted, corrupt or unsupported |
| PRE-09 | B | Each PDF has a text layer. Without one, pages are rendered and sent as images (WARNING). FAIL when they cannot be rendered |
| PRE-10 | C | Every extracted value has evidence found on its cited page. Rejected values are set to null (WARNING) |
| PRE-11 | C | Required facts are present and the anniversary is after the effective date |
| PRE-12 | C | The situs state is in SIT_State_Rules |
| PRE-13 | C | The Vision network normalises to VSP, Davis or Avesis |
| PRE-14 | C | The plan number is in the Phoenix pre-fill |
| PRE-15 | C | The situs equals the state of Phoenix Vision CP 01 |
| PRE-16 | C | A contributory, untied plan has open enrollment dates (MM/DD) |
| PRE-17 | C | A WA plan has the Sold Quote Low Vision values |
| PRE-18 | C | The case name and the planholder are similar (difflib, 0.8). WARNING only |

Stage A uses SQL rows and blob metadata only. Stage B runs after download. PRE-06 is in Stage B,
not Stage A, because finding the pre-fill sheets needs the file content.

## Documents

Documents are read from CaseDocuments in inserted order. The document type comes from a type
column when there is one, otherwise from the blob folder (`caseProfile`, `soldQuote`,
`employeeCensus`, `supportingGuidance`). The model reads the Case Profile, Sold Quote and other
PDF, DOCX, PPTX and HTML documents. It does not read the census or the pre-fill workbook: Python
reads those directly.

## Outcome

The rules raise routing signals. The first signal in `OUTCOME_PRECEDENCE` wins. The default is
KICK_OUT_MANUAL, ROUTE_TO_INITIAL_UW, COLLABORATE_WITH_ONBOARDER, then
BUILD_COMPLETE_READY_FOR_QA. With no signal the case is BUILD_COMPLETE_READY_FOR_QA and every
WARNING is listed in `outcome_reasons`.

## Run endings

| Ending | When | ValidationResults | Case status | Run status | Audit |
|---|---|---|---|---|---|
| COMPLETED | Rules ran | 14 rule rows + one row per pre-check WARNING | `STATUS_REVIEW_PENDING` | COMPLETED | DOCUMENTS_EXTRACTED, VALIDATION_COMPLETED |
| FAILED | A pre-check failed, the model output failed validation twice, or the model refused | One row per failed pre-check | `STATUS_VALIDATION_FAILED` | FAILED | VALIDATION_FAILED |
| ERROR | SQL, Blob or model call still failing after retries, or no model configured (`AI_ENABLED=false`) | none | `STATUS_ERROR` (can be re-run) | FAILED | VALIDATION_ERROR |

Every run starts with VALIDATION_STARTED. Reads (SQL queries, blob downloads, the output blob
upload) are retried 3 times with exponential back-off (tenacity). Write transactions (the claim,
the final record, the error record) are not retried, because a retry after a lost reply could
apply them twice; the SQL connection itself is still retried. A case is never marked validated
after an error. When the final record fails after the output blob was saved, the blob is
overwritten with the ERROR output, so it never says COMPLETED for a run SQL records as failed.

Manual runs (`POST /cases/{id}/validate`) with writes on are accepted only for cases in the
uploaded, failed or error status. A case in VALIDATING, or one waiting for review, gets 409.

## BuildOutput (`validation/output.py`)

Schema version 1.0, saved to `{CaseId}/outputs/run-{RunNumber}.json` before the SQL
transaction. Fields: `schema_version, case_id, run_number, status, plan_number, planholder,
processed_at, outcome, outcome_label, outcome_reasons, routing_note, onboarder_question,
decisions, field_changes, cps_to_create, rule_results, prechecks, source_facts, open_items,
extraction, summary`.

`status` (COMPLETED, FAILED, ERROR) and `prechecks` are additions to the spec example, so a
failed run has the same shape and says what to fix. The `summary` is built from a template, not
by the model. Every output says it is a recommendation that a reviewer approves.

## Tests

`tests/unit/validation/`: `test_engine.py` (25 golden cases and edge cases), `test_prechecks.py`,
`test_agent.py` (document text, mocked model, grounding, client), `test_pipeline.py` (the whole
run with fakes, including FAILED and ERROR paths), `test_writer.py`, `test_worker.py`
(concurrency and two racing pollers).
