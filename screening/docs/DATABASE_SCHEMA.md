# Database schema and SQL access

**Observed on 2026-12-22** (read-only, `scripts/check_schema.py`): `Cases(CaseId, CaseName, Product, Status,
CreatedAt, UpdatedAt)`, `CaseDocuments(DocumentId, CaseId, Category, FileName, ContentType, FileSize, BlobName,
UploadedAt)`, `ValidationRuns(ValidationRunId, CaseId, Status, ExecutionMode, CreatedAt)`,
`ValidationResults(ValidationResultId, ValidationRunId, RuleCode, Title, Result, Details, CreatedAt)`,
`AuditLogs(AuditLogId, CaseId, EventType, Details, CreatedAt)`, `ReviewActions(ReviewActionId, CaseId, Action,
Comment, Actor, CreatedAt)`, `Exceptions(...)`. Nothing in the code hardcodes these names: roles are
resolved by key, relationship and name pattern. The Case table may be called `Cases` or `Case`.

Consequences of this schema: there is no run number or count columns (skipped), results link to the run
and not to the case (read through the run), `ValidationResults.Title` (NOT NULL) gets the rule label,
the audit action is `EventType`, the run mode goes to `ExecutionMode` (`PYTHON_AGENT`), and one OPEN
`Exceptions` row is written per non-PASS result (the dashboard shows them). The output JSON is named by
`ValidationRunId`. Writes have been tested on a fake with this exact layout, not yet on the real database.

## How columns are found

`db/repository.py` reads `INFORMATION_SCHEMA`, keys, foreign keys and `sys.columns` (identity,
computed, defaults). Roles are resolved from keys, relationships and name patterns:

| Role | Resolved from |
|---|---|
| Case key | Case primary key |
| Case status | the single string column named like status |
| Product | the single string column whose name starts with `product` (optional: without it PRE-02 is a WARNING) |
| Case name | a column named `CaseName` or `Name` (optional, used by PRE-18) |
| Modified time | the single datetime column named like modified, updated or changed (optional, needed for stale-claim recovery) |
| Documents of a case | CaseDocuments with exactly one FK to Case. Blob path, document type and insert time by name pattern |
| Runs, results, audit | tables with exactly one FK to Case (results may link to the run instead). Columns by role: run number, status, counts, rule code, result, message, action, performed by, details |

A missing or ambiguous role fails with `schema_unresolved` (HTTP 424) and a code such as
`STATUS_COLUMN_NOT_RESOLVED`, `RELATIONSHIP_NOT_RESOLVED`, `REQUIRED_COLUMN_UNFILLED`,
`KEY_NOT_GENERATED` or `COLUMN_TOO_SHORT`. It never guesses a column and never invents a value.

## What the service writes

Only when `VALIDATION_WRITE_ENABLED=true` (`db/validation_writer.py`). Each step is one
transaction. Any failure rolls the step back.

| Step | Statements |
|---|---|
| start | `UPDATE Case SET Status = VALIDATING WHERE key = ? AND Status = UPLOADED` (must change exactly one row, else 409 or skip), `INSERT ValidationRuns` (RunNumber = MAX + 1, RUNNING), `INSERT AuditLogs` VALIDATION_STARTED |
| finish | `INSERT ValidationResults` (one row per result), `UPDATE ValidationRuns` (status, counts, completed time), `INSERT AuditLogs` rows, then `UPDATE Case SET Status = <final> WHERE key = ? AND Status = VALIDATING` last |
| error | as finish with no result rows: run FAILED, audit VALIDATION_ERROR, Case status `STATUS_ERROR` |
| stale reset | `UPDATE Case SET Status = UPLOADED WHERE key = ? AND Status = VALIDATING`, and the RUNNING run to FAILED |

AuditLogs `PerformedBy` is `PlanBuildAgent`. A generated primary key is a UUID-based value, never
MAX + 1. Codes and status words that do not fit a column are refused, never shortened. Messages
are shortened with `...`.

Exceptions (optional table): one row per non-PASS result, in the finish transaction.

**Never written**: CaseDocuments, ReviewActions (human decisions), Phoenix, Zeus, schema (no DDL).

Stale claims: a case left in VALIDATING longer than `STALE_CLAIM_MINUTES` is put back to UPLOADED
by the worker, but only when [Case] has a modified-time column. Only claims older than that age
are reset. Without the column, stale cases need a person, and the worker logs a warning at start.

## Status words

All are settings. Set to the dashboard's words (`.env.example`): `STATUS_UPLOADED=UPLOADED`,
`STATUS_VALIDATING=VALIDATING`, `STATUS_REVIEW_PENDING=REVIEW_REQUIRED`, `STATUS_VALIDATION_FAILED=BLOCKED`,
`STATUS_ERROR=VALIDATION_ERROR` (all fit `Cases.Status varchar(40)`), and run statuses RUNNING,
COMPLETED, FAILED. The code defaults (REVIEW_PENDING, VALIDATION_FAILED) apply only when unset.

## Open items for the database owner

Server name and DNS path, real column lists, status words, whether [Case] has Product and
modified-time columns, NOT NULL columns the writer cannot fill, and two accounts: a
`db_datareader` account for reads, and a write account with INSERT on ValidationRuns,
ValidationResults and AuditLogs and UPDATE on the Case status (and modified time) and
ValidationRuns columns only.
