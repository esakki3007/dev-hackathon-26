"""The writer against a FAKE database shaped like the deployed Azure SQL tables (observed with
scripts/check_schema.py on 2026-12-22): Cases, CaseDocuments(Category, BlobName),
ValidationRuns without RunNumber/counts, ValidationResults linked to the run with a NOT NULL
Title, AuditLogs(EventType), Exceptions."""

from app.db.repository import CaseRepository
from app.db.validation_writer import ResultRow, ValidationWriter
from app.validation.pipeline import output_blob_name
from tests.unit.test_repository import col
from tests.unit.validation.test_writer import WriteDb

CASE = "a9172dda-ba25-46aa-8c68-ec82af28eb49"
U, NV, VC, DT = "uniqueidentifier", "nvarchar", "varchar", "datetime2"


def azure_schema():
    t = ["Cases", "CaseDocuments", "ValidationRuns", "ValidationResults", "AuditLogs", "Exceptions"]
    c = [
        col("Cases", "CaseId", U, 1), col("Cases", "CaseName", NV, 2, length=200),
        col("Cases", "Product", VC, 3, length=20), col("Cases", "Status", VC, 4, length=40),
        col("Cases", "CreatedAt", DT, 5), col("Cases", "UpdatedAt", DT, 6, "YES"),
        col("CaseDocuments", "DocumentId", U, 1), col("CaseDocuments", "CaseId", U, 2),
        col("CaseDocuments", "Category", VC, 3, length=40),
        col("CaseDocuments", "FileName", NV, 4, length=255),
        col("CaseDocuments", "BlobName", NV, 5, length=700),
        col("CaseDocuments", "UploadedAt", DT, 6),
        col("ValidationRuns", "ValidationRunId", U, 1), col("ValidationRuns", "CaseId", U, 2),
        col("ValidationRuns", "Status", VC, 3, length=30),
        col("ValidationRuns", "ExecutionMode", VC, 4, length=30),
        col("ValidationRuns", "CreatedAt", DT, 5),
        col("ValidationResults", "ValidationResultId", "bigint", 1),
        col("ValidationResults", "ValidationRunId", U, 2),
        col("ValidationResults", "RuleCode", VC, 3, length=50),
        col("ValidationResults", "Title", NV, 4, length=200),
        col("ValidationResults", "Result", VC, 5, length=20),
        col("ValidationResults", "Details", NV, 6, "YES", -1),
        col("ValidationResults", "CreatedAt", DT, 7),
        col("AuditLogs", "AuditLogId", "bigint", 1), col("AuditLogs", "CaseId", U, 2),
        col("AuditLogs", "EventType", NV, 3, length=100),
        col("AuditLogs", "Details", NV, 4, "YES", -1), col("AuditLogs", "CreatedAt", DT, 5),
        col("Exceptions", "ExceptionId", U, 1), col("Exceptions", "CaseId", U, 2),
        col("Exceptions", "ValidationRunId", U, 3, "YES"),
        col("Exceptions", "Title", NV, 4, length=200),
        col("Exceptions", "Severity", VC, 5, length=20),
        col("Exceptions", "Description", NV, 6, length=-1),
        col("Exceptions", "Status", VC, 7, length=20), col("Exceptions", "CreatedAt", DT, 8),
    ]  # fmt: skip
    pks = [("Cases", "CaseId"), ("CaseDocuments", "DocumentId"),
           ("ValidationRuns", "ValidationRunId"), ("ValidationResults", "ValidationResultId"),
           ("AuditLogs", "AuditLogId"), ("Exceptions", "ExceptionId")]  # fmt: skip
    fks = [
        ("F1", "CaseDocuments", "CaseId", "Cases", "CaseId"),
        ("F2", "ValidationRuns", "CaseId", "Cases", "CaseId"),
        ("F3", "ValidationResults", "ValidationRunId", "ValidationRuns", "ValidationRunId"),
        ("F4", "AuditLogs", "CaseId", "Cases", "CaseId"),
        ("F5", "Exceptions", "CaseId", "Cases", "CaseId"),
        ("F6", "Exceptions", "ValidationRunId", "ValidationRuns", "ValidationRunId"),
    ]
    return t, c, pks, fks


class AzureDb(WriteDb):
    def __init__(self):
        super().__init__(
            identity={"ValidationResults.ValidationResultId", "AuditLogs.AuditLogId"},
            cases={CASE: "UPLOADED"},
        )
        self.schema = azure_schema()


def inserts(db, table):
    out = []
    for sql, params in db.writes:
        if sql.startswith(f"INSERT INTO [dbo].[{table}]"):
            cols = [c.strip(" []") for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
            out.append(dict(zip(cols, params, strict=True)))
    return out


ROWS = [
    ResultRow("VIS-R01", "PASS", "ok", "VIS-R01 Effective date"),
    ResultRow("VIS-R04", "FAIL", "network differs", "VIS-R04 Vision network"),
    ResultRow("VIS-R12", "WARNING", "confirm scope", "VIS-R12 Zeus GR ID cards"),
    ResultRow("DEN-00", "NOT_EVALUATED", "no Dental rules", "DEN-00 Dental rules"),
]


def run_case():
    db = AzureDb()
    w = ValidationWriter(CaseRepository(db), db)
    h = w.start(CASE)
    w.finish(h, rows=ROWS, run_status="COMPLETED", case_status="REVIEW_REQUIRED",
             audits=[("VALIDATION_COMPLETED", "done")])  # fmt: skip
    return db, h


def test_start_records_the_run_with_python_agent_mode_and_no_run_number():
    db, h = run_case()
    run = inserts(db, "ValidationRuns")[0]
    assert run["ExecutionMode"] == "PYTHON_AGENT" and run["Status"] == "RUNNING"
    assert h.run_number is None and h.run_key == run["ValidationRunId"]


def test_results_carry_title_and_link_to_the_run():
    db, h = run_case()
    res = inserts(db, "ValidationResults")
    assert [(r["RuleCode"], r["Result"], r["Title"]) for r in res] == [
        (r.code, r.result, r.title) for r in ROWS
    ]
    assert {r["ValidationRunId"] for r in res} == {h.run_key}
    assert "CaseId" not in res[0]  # the table has no CaseId


def test_one_open_exception_per_result_that_is_not_pass():
    db, h = run_case()
    exc = inserts(db, "Exceptions")
    assert [(e["Title"], e["Severity"], e["Status"]) for e in exc] == [
        ("VIS-R04 Vision network", "BLOCKER", "OPEN"),
        ("VIS-R12 Zeus GR ID cards", "WARNING", "OPEN"),
        ("DEN-00 Dental rules", "WARNING", "OPEN"),
    ]
    assert all(e["CaseId"] == CASE and e["ValidationRunId"] == h.run_key for e in exc)


def test_audit_uses_event_type_and_case_status_is_set_last():
    db, _ = run_case()
    assert [a["EventType"] for a in inserts(db, "AuditLogs")] == [
        "VALIDATION_STARTED",
        "VALIDATION_COMPLETED",
    ]
    last_sql, last_params = db.writes[-1]
    assert last_sql.startswith("UPDATE [dbo].[Cases]") and last_params[0] == "REVIEW_REQUIRED"


def test_output_is_named_by_run_key_without_a_run_number():
    assert output_blob_name(CASE, "RUN-KEY") == f"{CASE}/outputs/RUN-KEY.json"
    assert output_blob_name(CASE, 3) == f"{CASE}/outputs/run-3.json"
