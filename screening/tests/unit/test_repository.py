"""Case repository against a FAKE database.

The schema below is a test double that mirrors the shape of the expected tables. It is NOT the
real Azure SQL schema, which could not be read from this machine (firewall). Live discovery is
covered by tests/integration/test_live.py and is reported as BLOCKED until it runs."""

import uuid

import pytest

from app.core.exceptions import InvalidRequest
from app.db.readonly import assert_read_only
from app.db.repository import CaseRepository, SchemaUnresolved, coerce_key

CASE_GUID = "09ea7e87-04c1-4d7a-b493-2a212d540424"


def col(t, c, d, ordinal, n="NO", length=None):
    return {"s": "dbo", "t": t, "c": c, "d": d, "len": length, "n": n, "o": ordinal}


def base_schema(
    blob_columns=("BlobPath",),
    extra_fk_audit=True,
    validation_results_linked=False,
):
    tables = [
        "Case",
        "CaseDocuments",
        "Auditlogs",
        "ReviewActions",
        "ValidationRuns",
        "ValidationResults",
    ]
    columns = [
        col("Case", "CaseId", "uniqueidentifier", 1),
        col("Case", "CaseNumber", "nvarchar", 2, "YES", 50),
        col("CaseDocuments", "DocumentId", "int", 1),
        col("CaseDocuments", "CaseId", "uniqueidentifier", 2),
        col("CaseDocuments", "FileName", "nvarchar", 3, "YES", 255),
        *[
            col("CaseDocuments", b, "nvarchar", 4 + i, "YES", 1024)
            for i, b in enumerate(blob_columns)
        ],
        col("Auditlogs", "AuditId", "int", 1),
        col("Auditlogs", "CaseId", "uniqueidentifier", 2),
        col("Auditlogs", "Action", "nvarchar", 3, "YES", 100),
        col("ReviewActions", "ReviewId", "int", 1),
        col("ReviewActions", "DocumentId", "int", 2),
        col("ReviewActions", "Decision", "nvarchar", 3, "YES", 100),
        col("ValidationRuns", "RunId", "int", 1),
        col("ValidationRuns", "CaseId", "uniqueidentifier", 2),
        col("ValidationResults", "ResultId", "int", 1),
        col("ValidationResults", "RunId", "int", 2),
    ]
    pks = [
        ("Case", "CaseId"),
        ("CaseDocuments", "DocumentId"),
        ("Auditlogs", "AuditId"),
        ("ReviewActions", "ReviewId"),
        ("ValidationRuns", "RunId"),
        ("ValidationResults", "ResultId"),
    ]
    fks = [
        ("FK_Docs_Case", "CaseDocuments", "CaseId", "Case", "CaseId"),
        ("FK_Review_Doc", "ReviewActions", "DocumentId", "CaseDocuments", "DocumentId"),
        ("FK_Runs_Case", "ValidationRuns", "CaseId", "Case", "CaseId"),
        ("FK_Results_Run", "ValidationResults", "RunId", "ValidationRuns", "RunId"),
    ]
    if extra_fk_audit:
        fks.append(("FK_Audit_Case", "Auditlogs", "CaseId", "Case", "CaseId"))
    if validation_results_linked:
        fks.append(("FK_Results_Case", "ValidationResults", "RunId", "Case", "CaseId"))
    return tables, columns, pks, fks


class FakeDb:
    def __init__(
        self, schema=None, case_rows=None, doc_rows=None, audit_rows=None, review_rows=None
    ):
        self.schema = schema or base_schema()
        self.case_rows = case_rows or {}
        self.doc_rows = doc_rows or []
        self.audit_rows = audit_rows or []
        self.review_rows = review_rows or []
        self.statements: list[tuple[str, tuple]] = []

    def query(self, sql, params=()):
        assert_read_only(sql)  # every statement the repository issues must be read-only
        self.statements.append((sql, params))
        tables, columns, pks, fks = self.schema
        if "FROM INFORMATION_SCHEMA.TABLES" in sql:
            return [{"s": "dbo", "t": t} for t in tables]
        if "FROM INFORMATION_SCHEMA.COLUMNS" in sql:
            return [
                {
                    "s": c["s"],
                    "t": c["t"],
                    "c": c["c"],
                    "d": c["d"],
                    "len": c["len"],
                    "n": c["n"],
                    "o": c["o"],
                }
                for c in columns
            ]
        if "TABLE_CONSTRAINTS" in sql:
            return [{"s": "dbo", "t": t, "c": c, "o": 1} for t, c in pks]
        if "sys.foreign_keys" in sql:
            return [
                {"name": n, "cs": "dbo", "ct": ct, "cc": cc, "ps": "dbo", "pt": pt, "pc": pc}
                for n, ct, cc, pt, pc in fks
            ]
        if "sys.indexes" in sql:
            return []
        if "FROM [dbo].[Case] " in sql or sql.rstrip().endswith("FROM [dbo].[Case]"):
            key = params[0]
            row = self.case_rows.get(key)
            return [row] if row else []
        if "FROM [dbo].[CaseDocuments]" in sql:
            return [dict(r) for r in self.doc_rows if r["CaseId"] == params[1]]
        if "FROM [dbo].[Auditlogs] t" in sql:
            return [dict(r) for r in self.audit_rows if r["CaseId"] == params[1]]
        if "FROM [dbo].[ReviewActions] t" in sql:
            return [dict(r) for r in self.review_rows]
        raise AssertionError("unexpected statement in test double: " + sql[:80])


def case_key_guid():
    return str(uuid.UUID(CASE_GUID))


@pytest.fixture
def db():
    key = case_key_guid()
    return FakeDb(
        case_rows={key: {"CaseId": key, "CaseNumber": "CASE-1"}},
        doc_rows=[
            {
                "DocumentId": 1,
                "CaseId": key,
                "FileName": "a.pdf",
                "BlobPath": f"{CASE_GUID}/caseProfile/a.pdf",
            },
            {
                "DocumentId": 2,
                "CaseId": key,
                "FileName": "b.pdf",
                "BlobPath": f"{CASE_GUID}/soldQuote/b.pdf",
            },
            {"DocumentId": 3, "CaseId": key, "FileName": "c.bin", "BlobPath": "odd.bin"},
        ],
        audit_rows=[{"AuditId": 7, "CaseId": key, "Action": "VIEW"}],
        review_rows=[{"ReviewId": 9, "DocumentId": 1, "Decision": "PENDING"}],
    )


def test_roles_resolve_from_discovered_keys(db):
    repo = CaseRepository(db)
    core = repo.core()
    assert core.case_key.name == "CaseId"
    assert core.document_case_column == "CaseId"
    assert core.document_blob_column == "BlobPath"
    assert core.document_key == "DocumentId"
    assert repo.history_role("audit").case_column == "CaseId"
    assert repo.history_role("review").documents_column == "DocumentId"


def test_get_case_uses_parameters_and_guid_key(db):
    repo = CaseRepository(db)
    row = repo.get_case(case_key_guid().upper())
    assert row["CaseNumber"] == "CASE-1"
    sql, params = db.statements[-1]
    assert "?" in sql and CASE_GUID not in sql  # value is a parameter, never in the text
    assert params == (case_key_guid(),)


def test_get_case_rejects_non_guid_key_for_guid_column(db):
    repo = CaseRepository(db)
    with pytest.raises(InvalidRequest):
        repo.get_case("PB-001")  # no equivalence is ever assumed between PB-001 and a GUID key


def test_get_case_unknown_returns_none(db):
    assert CaseRepository(db).get_case(str(uuid.uuid4())) is None


def test_documents_type_from_path_and_source_marked(db):
    docs = CaseRepository(db).list_case_documents(case_key_guid())
    by_blob = {d["blob_name"]: d for d in docs}
    assert by_blob[f"{CASE_GUID}/caseProfile/a.pdf"]["document_type"] == "CASE_PROFILE"
    assert by_blob[f"{CASE_GUID}/caseProfile/a.pdf"]["document_type_source"] == "BLOB_PATH"
    assert by_blob[f"{CASE_GUID}/soldQuote/b.pdf"]["document_type"] == "SOLD_QUOTE"
    assert by_blob["odd.bin"]["document_type"] is None
    assert by_blob["odd.bin"]["document_type_source"] == "UNKNOWN"


def test_history_through_documents_is_joined_and_parameterised(db):
    rows = CaseRepository(db).history(case_key_guid(), "review")
    assert rows == [{"ReviewId": 9, "DocumentId": 1, "Decision": "PENDING"}]
    sql, _ = db.statements[-1]
    assert "JOIN" in sql and "[dbo].[CaseDocuments]" in sql


def test_history_direct_audit(db):
    rows = CaseRepository(db).history(case_key_guid(), "audit")
    assert rows[0]["Action"] == "VIEW"


def test_unknown_history_kind_is_refused(db):
    with pytest.raises(InvalidRequest):
        CaseRepository(db).history(case_key_guid(), "drop")


def test_blob_column_ambiguity_is_refused_not_guessed():
    db = FakeDb(schema=base_schema(blob_columns=("BlobPath", "BlobUri")))
    repo = CaseRepository(db)
    with pytest.raises(SchemaUnresolved) as exc:
        repo.core()
    assert exc.value.detail_code == "BLOB_COLUMN_NOT_RESOLVED"
    assert exc.value.status_code == 424


def test_missing_document_link_is_refused():
    tables, columns, pks, fks = base_schema()
    fks = [f for f in fks if f[0] != "FK_Docs_Case"]
    with pytest.raises(SchemaUnresolved) as exc:
        CaseRepository(FakeDb(schema=(tables, columns, pks, fks))).core()
    assert exc.value.detail_code == "RELATIONSHIP_NOT_RESOLVED"


def test_results_linked_only_to_the_run_are_read_through_the_run():
    repo = CaseRepository(FakeDb(schema=base_schema()))
    role = repo.history_role("validation_results")
    assert (role.case_column, role.runs_column) == (None, "RunId")
    assert repo.history_role("audit").case_column == "CaseId"


def test_case_table_may_be_called_cases():
    tables, columns, pks, fks = base_schema()

    def rename(name):
        return "Cases" if name == "Case" else name

    renamed = (
        [rename(t) for t in tables],
        [{**c, "t": rename(c["t"])} for c in columns],
        [(rename(t), c) for t, c in pks],
        [(n, rename(ct), cc, rename(pt), pc) for n, ct, cc, pt, pc in fks],
    )
    assert CaseRepository(FakeDb(schema=renamed)).core().case.name == "Cases"


def test_discover_report_lists_unresolved_without_failing():
    db = FakeDb(schema=base_schema(blob_columns=("BlobPath", "BlobUri")))
    report = CaseRepository(db).discover_report()
    assert report["unresolved"][0]["code"] == "BLOB_COLUMN_NOT_RESOLVED"
    assert "Case" in report["tables"]
    assert all(
        "value" not in c for t in report["tables"].values() for c in t["columns"]
    )  # structure only, never data


def test_ambiguous_table_name_across_schemas_is_refused():
    tables, columns, pks, fks = base_schema()
    tables = tables + ["Case"]
    schema = (tables, columns, pks, fks)

    class Dup(FakeDb):
        def query(self, sql, params=()):
            if "FROM INFORMATION_SCHEMA.TABLES" in sql:
                assert_read_only(sql)
                return [{"s": "dbo", "t": t} for t in tables] + [{"s": "audit", "t": "Case"}]
            return super().query(sql, params)

    with pytest.raises(SchemaUnresolved) as exc:
        CaseRepository(Dup(schema=schema)).core()
    assert exc.value.detail_code == "TABLE_AMBIGUOUS"


def test_coerce_key_types():
    class C:
        def __init__(self, t, n=None):
            self.data_type = t
            self.max_length = n

    assert coerce_key("12", C("int")) == 12
    with pytest.raises(InvalidRequest):
        coerce_key("12a", C("int"))
    with pytest.raises(InvalidRequest):
        coerce_key("not-a-guid", C("uniqueidentifier"))
    assert coerce_key("PB-001", C("nvarchar", 20)) == "PB-001"
    with pytest.raises(InvalidRequest):
        coerce_key("x" * 30, C("nvarchar", 20))
    with pytest.raises(SchemaUnresolved):
        coerce_key("x", C("geography"))
