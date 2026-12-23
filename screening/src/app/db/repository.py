"""Read-only case repository for Azure SQL.

The schema is discovered at runtime from INFORMATION_SCHEMA and sys catalog views. Column
roles (case key, document-to-blob link, history-to-case link) are taken from the discovered
primary and foreign keys and from unambiguous name patterns. When a role cannot be resolved
without guessing, the repository raises SchemaUnresolved with a technical code and the API
reports it; it never falls back to a guessed column.

Identifiers used in SQL text always come from the discovered catalog and are bracket-quoted.
Values are always passed as parameters. Nothing here writes to the database."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.core.exceptions import AppError, InvalidRequest
from app.db.connection import SqlDatabase

# Logical name -> physical table name as it is expected in the database (case-insensitive).
LOGICAL_TABLES: dict[str, str] = {
    "case": "Cases",  # the deployed table; "Case" is also accepted (see _TABLE_ALIASES)
    "case_documents": "CaseDocuments",
    "audit": "AuditLogs",
    "review": "ReviewActions",
    "validation_results": "ValidationResults",
    "validation_runs": "ValidationRuns",
    "exceptions": "Exceptions",  # optional: written when present (the dashboard reads it)
}

_OPTIONAL_TABLES = frozenset({"exceptions"})
_TABLE_ALIASES = {"case": ("Cases", "Case")}

# Blob folder segment -> document type. Used only when the database has no document-type column.
BLOB_PATH_DOCUMENT_TYPES = {
    "caseprofile": "CASE_PROFILE",
    "soldquote": "SOLD_QUOTE",
    "employeecensus": "EMPLOYEE_CENSUS",
    "supportingguidance": "SUPPORTING_GUIDANCE",
}

_BLOB_COLUMN_RE = re.compile(r"blob|path|uri|url|storage", re.IGNORECASE)
_DOCTYPE_COLUMN_RE = re.compile(r"doc.*type|documenttype|category|kind", re.IGNORECASE)
_CREATED_COLUMN_RE = re.compile(r"creat|insert|upload|added|receiv", re.IGNORECASE)
_STATUS_COLUMN_RE = re.compile(r"status", re.IGNORECASE)
_DATE_TYPES = {"datetime", "datetime2", "smalldatetime", "datetimeoffset", "date"}
_STRING_TYPES = {"char", "varchar", "nchar", "nvarchar", "text", "ntext"}
_KEY_TYPES_INT = {"int", "bigint", "smallint", "tinyint"}


class SchemaUnresolved(AppError):
    """A role needed for a retrieval cannot be resolved from the discovered schema.

    The HTTP status is 424 (failed dependency): the service is up, but the database does not
    have the structure the retrieval needs. The message names the technical detail code."""

    status_code, code = 424, "schema_unresolved"

    def __init__(self, detail_code: str, message: str):
        super().__init__(f"{detail_code}: {message}")
        self.detail_code = detail_code


@dataclass
class ColumnMeta:
    name: str
    data_type: str
    max_length: int | None
    nullable: bool
    ordinal: int


@dataclass
class TableMeta:
    schema: str
    name: str
    columns: list[ColumnMeta] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)
    indexes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def qualified(self) -> str:
        return f"{_q(self.schema)}.{_q(self.name)}"

    def column(self, name: str) -> ColumnMeta | None:
        return next((c for c in self.columns if c.name == name), None)


@dataclass
class ForeignKey:
    name: str
    child_schema: str
    child_table: str
    child_column: str
    parent_schema: str
    parent_table: str
    parent_column: str


@dataclass
class SchemaCatalog:
    tables: dict[tuple[str, str], TableMeta]
    foreign_keys: list[ForeignKey]

    def find(self, logical: str) -> TableMeta:
        targets = {n.lower() for n in _TABLE_ALIASES.get(logical, (LOGICAL_TABLES[logical],))}
        matches = [t for t in self.tables.values() if t.name.lower() in targets]
        if not matches:
            raise SchemaUnresolved("TABLE_NOT_FOUND", f"Table {LOGICAL_TABLES[logical]} not found")
        if len(matches) > 1:
            raise SchemaUnresolved(
                "TABLE_AMBIGUOUS",
                f"Table {LOGICAL_TABLES[logical]} exists in several schemas: "
                + ", ".join(sorted(m.schema for m in matches)),
            )
        return matches[0]

    def fks_between(self, child: TableMeta, parent: TableMeta) -> list[ForeignKey]:
        return [
            fk
            for fk in self.foreign_keys
            if (fk.child_schema, fk.child_table) == (child.schema, child.name)
            and (fk.parent_schema, fk.parent_table) == (parent.schema, parent.name)
        ]


# History queries. Identifiers come from the discovered catalog and are bracket-quoted by _q;
# the case key is always a bound parameter.
_CASE_BY_KEY = "SELECT TOP (1) * FROM {table} WHERE {key_col} = ?"  # noqa: S608
_DOCS_BY_CASE = "SELECT TOP (?) * FROM {table} WHERE {case_col} = ?"  # noqa: S608
_ORDER_BY = " ORDER BY {col}"  # noqa: S608
_ORDER_BY_ALIAS = " ORDER BY t.{col}"  # noqa: S608
_HISTORY_DIRECT = "SELECT TOP (?) t.* FROM {table} t WHERE t.{case_col} = ?"  # noqa: S608
_HISTORY_VIA_DOCS = (
    "SELECT TOP (?) t.* FROM {table} t JOIN {docs} d ON d.{docs_key} = t.{docs_col} "
    "WHERE d.{case_col} = ?"  # noqa: S608
)
_HISTORY_VIA_RUNS = (
    "SELECT TOP (?) t.* FROM {table} t JOIN {runs} r ON r.{runs_key} = t.{runs_col} "
    "WHERE r.{case_col} = ?"  # noqa: S608
)


# Every SQL string in this module is built from catalog identifiers (bracket-quoted by _q)
# and parameterised values only. Ruff S608 cannot tell that apart from user input.
def _q(ident: str) -> str:
    """Bracket-quote an identifier taken from the discovered catalog."""
    return "[" + ident.replace("]", "]]") + "]"


def discover(db: SqlDatabase) -> SchemaCatalog:
    """Read table, column, key and index metadata. Read-only catalog queries only."""
    tables: dict[tuple[str, str], TableMeta] = {}
    rows = db.query(
        "SELECT TABLE_SCHEMA AS s, TABLE_NAME AS t FROM INFORMATION_SCHEMA.TABLES "
        "WHERE TABLE_TYPE = 'BASE TABLE'"
    )
    for r in rows:
        tables[(r["s"], r["t"])] = TableMeta(schema=r["s"], name=r["t"])
    for r in db.query(
        "SELECT TABLE_SCHEMA AS s, TABLE_NAME AS t, COLUMN_NAME AS c, DATA_TYPE AS d, "
        "CHARACTER_MAXIMUM_LENGTH AS len, IS_NULLABLE AS n, ORDINAL_POSITION AS o "
        "FROM INFORMATION_SCHEMA.COLUMNS ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION"
    ):
        t = tables.get((r["s"], r["t"]))
        if t is not None:
            t.columns.append(
                ColumnMeta(
                    name=r["c"],
                    data_type=str(r["d"]).lower(),
                    max_length=r["len"],
                    nullable=str(r["n"]).upper() == "YES",
                    ordinal=int(r["o"]),
                )
            )
    for r in db.query(
        "SELECT kcu.TABLE_SCHEMA AS s, kcu.TABLE_NAME AS t, kcu.COLUMN_NAME AS c, "
        "kcu.ORDINAL_POSITION AS o "
        "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
        "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu "
        "ON tc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME "
        "AND tc.TABLE_SCHEMA = kcu.TABLE_SCHEMA AND tc.TABLE_NAME = kcu.TABLE_NAME "
        "WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY' ORDER BY kcu.ORDINAL_POSITION"
    ):
        t = tables.get((r["s"], r["t"]))
        if t is not None:
            t.primary_key.append(r["c"])
    fks: list[ForeignKey] = []
    for r in db.query(
        "SELECT fk.name AS name, OBJECT_SCHEMA_NAME(fk.parent_object_id) AS cs, "
        "OBJECT_NAME(fk.parent_object_id) AS ct, "
        "COL_NAME(fkc.parent_object_id, fkc.parent_column_id) AS cc, "
        "OBJECT_SCHEMA_NAME(fk.referenced_object_id) AS ps, "
        "OBJECT_NAME(fk.referenced_object_id) AS pt, "
        "COL_NAME(fkc.referenced_object_id, fkc.referenced_column_id) AS pc "
        "FROM sys.foreign_keys fk "
        "JOIN sys.foreign_key_columns fkc ON fk.object_id = fkc.constraint_object_id"
    ):
        fks.append(
            ForeignKey(
                name=r["name"],
                child_schema=r["cs"],
                child_table=r["ct"],
                child_column=r["cc"],
                parent_schema=r["ps"],
                parent_table=r["pt"],
                parent_column=r["pc"],
            )
        )
    for r in db.query(
        "SELECT OBJECT_SCHEMA_NAME(i.object_id) AS s, OBJECT_NAME(i.object_id) AS t, "
        "i.name AS idx, i.is_unique AS u, i.is_primary_key AS pk, c.name AS c, "
        "ic.key_ordinal AS o FROM sys.indexes i "
        "JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id "
        "JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id "
        "WHERE i.name IS NOT NULL AND ic.is_included_column = 0 "
        "ORDER BY i.name, ic.key_ordinal"
    ):
        t = tables.get((r["s"], r["t"]))
        if t is not None:
            t.indexes.append(
                {
                    "name": r["idx"],
                    "unique": bool(r["u"]),
                    "primary_key": bool(r["pk"]),
                    "column": r["c"],
                    "ordinal": int(r["o"]),
                }
            )
    return SchemaCatalog(tables=tables, foreign_keys=fks)


def _single_created_column(table: TableMeta) -> str | None:
    cols = [
        c.name
        for c in table.columns
        if c.data_type in _DATE_TYPES and _CREATED_COLUMN_RE.search(c.name)
    ]
    return cols[0] if len(cols) == 1 else None


def coerce_key(value: str, key: ColumnMeta | None) -> Any:
    """Validate a caller-supplied key against the discovered key type. No silent conversion."""
    if key is None:
        raise SchemaUnresolved("KEY_NOT_RESOLVED", "Case table has no single-column key")
    if key.data_type == "uniqueidentifier":
        try:
            return str(uuid.UUID(value))
        except ValueError:
            raise InvalidRequest("case_id must be a GUID for this database") from None
    if key.data_type in _KEY_TYPES_INT:
        if not value.isdigit():
            raise InvalidRequest("case_id must be numeric for this database")
        return int(value)
    if key.data_type in _STRING_TYPES:
        if not value or len(value) > (key.max_length or 4000):
            raise InvalidRequest("case_id has an invalid length")
        return value
    raise SchemaUnresolved("KEY_TYPE_UNSUPPORTED", f"Unsupported case key type {key.data_type}")


@dataclass
class CoreRoles:
    """Column roles needed for case and document retrieval. Resolved once from the catalog."""

    case: TableMeta
    case_key: ColumnMeta
    documents: TableMeta
    document_case_column: str
    document_key: str | None
    document_blob_column: str
    document_type_column: str | None
    document_created_column: str | None = None  # insert-time column, when there is exactly one


HISTORY_KINDS: dict[str, str] = {
    "validation_runs": "validation_runs",
    "validation_results": "validation_results",
    "audit": "audit",
    "review": "review",
}


@dataclass(frozen=True)
class HistoryRole:
    table: TableMeta
    case_column: str | None  # direct foreign key to Case
    documents_column: str | None  # foreign key to CaseDocuments (joined through it)
    runs_column: str | None = None  # foreign key to ValidationRuns (joined through it)


class CaseRepository:
    """Read-only access. Schema is discovered on first use and cached for the process."""

    def __init__(self, db: SqlDatabase):
        self._db = db
        self._catalog: SchemaCatalog | None = None
        self._core: CoreRoles | None = None
        self._history: dict[str, HistoryRole] = {}

    # ---- schema -------------------------------------------------------------------------

    def catalog(self) -> SchemaCatalog:
        if self._catalog is None:
            self._catalog = discover(self._db)
        return self._catalog

    def core(self) -> CoreRoles:
        """Resolve case and document roles. Raises SchemaUnresolved if any cannot be resolved
        without guessing. Not cached on failure, so a later retry sees a fixed schema."""
        if self._core is None:
            self._core = self._resolve_core()
        return self._core

    def _resolve_core(self) -> CoreRoles:
        cat = self.catalog()
        case = cat.find("case")
        if len(case.primary_key) != 1:
            raise SchemaUnresolved(
                "KEY_NOT_RESOLVED", "Case must have exactly one primary-key column"
            )
        case_key = case.column(case.primary_key[0])
        if case_key is None:
            raise SchemaUnresolved("KEY_NOT_RESOLVED", "Case primary key column not found")

        docs = cat.find("case_documents")
        doc_fks = cat.fks_between(docs, case)
        if len(doc_fks) != 1:
            raise SchemaUnresolved(
                "RELATIONSHIP_NOT_RESOLVED",
                f"CaseDocuments must have exactly one foreign key to Case (found {len(doc_fks)})",
            )
        blob_cols = [
            c.name
            for c in docs.columns
            if c.data_type in _STRING_TYPES and _BLOB_COLUMN_RE.search(c.name)
        ]
        if len(blob_cols) != 1:
            raise SchemaUnresolved(
                "BLOB_COLUMN_NOT_RESOLVED",
                "CaseDocuments needs exactly one text column that names a blob path; "
                f"candidates: {blob_cols or 'none'}",
            )
        type_cols = [c.name for c in docs.columns if _DOCTYPE_COLUMN_RE.search(c.name)]
        return CoreRoles(
            case=case,
            case_key=case_key,
            documents=docs,
            document_case_column=doc_fks[0].child_column,
            document_key=docs.primary_key[0] if len(docs.primary_key) == 1 else None,
            document_blob_column=blob_cols[0],
            document_type_column=type_cols[0] if len(type_cols) == 1 else None,
            document_created_column=_single_created_column(docs),
        )

    def history_role(self, kind: str) -> HistoryRole:
        """Resolve one history table's link to the case. Resolved lazily per table."""
        logical = HISTORY_KINDS[kind]
        if logical not in self._history:
            core = self.core()
            cat = self.catalog()
            t = cat.find(logical)
            direct = cat.fks_between(t, core.case)
            via_docs = cat.fks_between(t, core.documents)
            if len(direct) == 1:
                role = HistoryRole(t, direct[0].child_column, None)
            elif len(via_docs) == 1 and core.document_key is not None:
                role = HistoryRole(t, None, via_docs[0].child_column)
            elif logical == "validation_results" and self._run_link(t) is not None:
                role = HistoryRole(t, None, None, self._run_link(t))
            else:
                raise SchemaUnresolved(
                    "RELATIONSHIP_NOT_RESOLVED",
                    f"{t.name} has no unambiguous foreign key to Case or CaseDocuments",
                )
            self._history[logical] = role
        return self._history[logical]

    def _run_link(self, results: TableMeta) -> str | None:
        """The ValidationResults column that points at ValidationRuns, when it is the only link."""
        cat = self.catalog()
        runs = cat.find("validation_runs")
        fks = cat.fks_between(results, runs)
        return fks[0].child_column if len(fks) == 1 and runs.primary_key else None

    def discover_report(self) -> dict[str, Any]:
        """Schema report for the tables of interest, with any unresolved role listed."""
        cat = self.catalog()
        report: dict[str, Any] = {"tables": {}, "roles": {}, "unresolved": []}
        for logical, physical in LOGICAL_TABLES.items():
            try:
                t = cat.find(logical)
            except SchemaUnresolved as e:
                if logical in _OPTIONAL_TABLES:
                    continue
                report["unresolved"].append(
                    {"table": physical, "code": e.detail_code, "message": e.message}
                )
                continue
            report["tables"][t.name] = {
                "schema": t.schema,
                "columns": [
                    {
                        "name": c.name,
                        "type": c.data_type,
                        "max_length": c.max_length,
                        "nullable": c.nullable,
                    }
                    for c in t.columns
                ],
                "primary_key": t.primary_key,
                "indexes": t.indexes,
                "foreign_keys": [
                    {
                        "name": fk.name,
                        "column": fk.child_column,
                        "references": f"{fk.parent_schema}.{fk.parent_table}({fk.parent_column})",
                    }
                    for fk in cat.foreign_keys
                    if (fk.child_schema, fk.child_table) == (t.schema, t.name)
                ],
            }
        try:
            core = self.core()
            report["roles"]["core"] = {
                "case_key": core.case_key.name,
                "document_case_column": core.document_case_column,
                "document_key": core.document_key,
                "document_blob_column": core.document_blob_column,
                "document_type_column": core.document_type_column,
            }
        except SchemaUnresolved as e:
            report["unresolved"].append(
                {"table": None, "code": e.detail_code, "message": e.message}
            )
            return report
        for kind in HISTORY_KINDS:
            try:
                h = self.history_role(kind)
                report["roles"][kind] = {
                    "table": h.table.name,
                    "case_column": h.case_column,
                    "via_documents_column": h.documents_column,
                }
            except SchemaUnresolved as e:
                report["unresolved"].append(
                    {"table": LOGICAL_TABLES[kind], "code": e.detail_code, "message": e.message}
                )
        return report

    # ---- retrieval ----------------------------------------------------------------------

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        core = self.core()
        key = coerce_key(case_id, core.case_key)
        rows = self._db.query(
            _CASE_BY_KEY.format(table=core.case.qualified, key_col=_q(core.case_key.name)),
            (key,),
        )
        return rows[0] if rows else None

    def list_cases(self, limit: int = 200) -> list[dict[str, Any]]:
        """Newest cases first (insert time, else key): key, status, name and product."""
        core = self.core()
        created = _single_created_column(core.case)
        order = _q(created) if created else _q(core.case_key.name)
        cols = {"case_id": core.case_key, "status": self.case_status_column()}
        cols |= {
            k: c
            for k, c in (("name", self.case_name_column()), ("product", self.case_product_column()))
            if c
        }
        select = ", ".join(f"{_q(c.name)} AS {k}" for k, c in cols.items())
        sql = f"SELECT TOP (?) {select} FROM {core.case.qualified} ORDER BY {order} DESC"  # noqa: S608  # nosec B608
        return self._db.query(sql, (limit,))

    def list_case_documents(self, case_id: str, limit: int = 500) -> list[dict[str, Any]]:
        core = self.core()
        key = coerce_key(case_id, core.case_key)
        sql = _DOCS_BY_CASE.format(
            table=core.documents.qualified, case_col=_q(core.document_case_column)
        )
        # "Inserted order": the insert-time column when the table has one, then the key.
        order = [c for c in (core.document_created_column, core.document_key) if c]
        if order:
            sql += " ORDER BY " + ", ".join(_q(c) for c in order)
        rows = self._db.query(sql, (limit, key))
        out: list[dict[str, Any]] = []
        for r in rows:
            blob = r.get(core.document_blob_column)
            blob_text = None if blob is None else str(blob)
            doc_type = None
            source = "UNKNOWN"
            if core.document_type_column and r.get(core.document_type_column):
                doc_type = str(r[core.document_type_column])
                source = "DB_COLUMN"
            elif blob_text and blob_text.count("/") >= 2:
                # Layout {caseGuid}/{folder}/{file}: the folder names the document type.
                doc_type = BLOB_PATH_DOCUMENT_TYPES.get(blob_text.split("/")[1].lower())
                source = "BLOB_PATH" if doc_type else "UNKNOWN"
            out.append(
                {
                    "document_id": None if core.document_key is None else r.get(core.document_key),
                    "document_type": doc_type,
                    "document_type_source": source,
                    "blob_name": blob_text,
                    "row": r,
                }
            )
        return out

    def history(self, case_id: str, kind: str, limit: int = 200) -> list[dict[str, Any]]:
        """Existing rows for one history kind, newest key order, bounded by `limit`."""
        if kind not in HISTORY_KINDS:
            raise InvalidRequest("unknown history kind")
        core = self.core()
        key = coerce_key(case_id, core.case_key)
        role = self.history_role(kind)
        if role.runs_column is not None:
            runs = self.catalog().find("validation_runs")
            run_case = self.catalog().fks_between(runs, core.case)
            if len(run_case) != 1:
                raise SchemaUnresolved(
                    "RELATIONSHIP_NOT_RESOLVED", "ValidationRuns needs one foreign key to Case"
                )
            sql = _HISTORY_VIA_RUNS.format(
                table=role.table.qualified,
                runs=runs.qualified,
                runs_key=_q(runs.primary_key[0]),
                runs_col=_q(role.runs_column),
                case_col=_q(run_case[0].child_column),
            )
            params: tuple[Any, ...] = (limit, key)
        elif role.case_column is not None:
            sql = _HISTORY_DIRECT.format(table=role.table.qualified, case_col=_q(role.case_column))
            params = (limit, key)
        else:
            sql = _HISTORY_VIA_DOCS.format(
                table=role.table.qualified,
                docs=core.documents.qualified,
                docs_key=_q(core.document_key or ""),
                docs_col=_q(role.documents_column or ""),
                case_col=_q(core.document_case_column),
            )
            params = (limit, key)
        if role.table.primary_key:
            sql += _ORDER_BY_ALIAS.format(col=_q(role.table.primary_key[0]))
        return self._db.query(sql, params)

    # ---- case status (used by the validation worker) ------------------------------------

    def case_status_column(self) -> ColumnMeta:
        """The single status column of the Case table. Refuses to guess between several."""
        case = self.core().case
        cols = [c for c in case.columns if _STATUS_COLUMN_RE.search(c.name)]
        exact = [c for c in cols if c.name.lower() == "status"]
        pick = exact or cols
        if len(pick) != 1:
            raise SchemaUnresolved(
                "STATUS_COLUMN_NOT_RESOLVED",
                f"Case needs exactly one status column; candidates: {[c.name for c in cols] or 'none'}",
            )
        return pick[0]

    def _single_column(self, pattern: str, types: set[str]) -> ColumnMeta | None:
        rx = re.compile(pattern, re.IGNORECASE)
        cols = [c for c in self.core().case.columns if c.data_type in types and rx.search(c.name)]
        return cols[0] if len(cols) == 1 else None

    def case_product_column(self) -> ColumnMeta | None:
        """The Case column naming the product (VISION), when there is exactly one."""
        return self._single_column(r"^product", _STRING_TYPES)

    def case_name_column(self) -> ColumnMeta | None:
        return self._single_column(r"^case_?name$|^name$", _STRING_TYPES)

    def case_modified_column(self) -> ColumnMeta | None:
        """A single last-modified time column on Case (used for stale-claim recovery)."""
        return self._single_column(r"(modif|updat|changed)", _DATE_TYPES - {"date"})

    def list_case_ids_with_status(
        self, status: str, limit: int, products: tuple[str, ...] | None = None
    ) -> list[str]:
        """Keys of cases whose status equals `status`, oldest first (insert time, else key).
        With `products`, only cases of those products (when Case has a product column)."""
        core = self.core()
        status_col = self.case_status_column()
        created = _single_created_column(core.case)
        order = _q(created) if created else _q(core.case_key.name)
        sql = (
            f"SELECT TOP (?) {_q(core.case_key.name)} AS k FROM {core.case.qualified} "  # noqa: S608  # nosec B608
            f"WHERE {_q(status_col.name)} = ?"
        )
        params: tuple[Any, ...] = (limit, status)
        prod = self.case_product_column() if products else None
        if prod is not None and products:
            sql += f" AND UPPER({_q(prod.name)}) IN ({', '.join('?' * len(products))})"
            params += tuple(p.upper() for p in products)
        sql += f" ORDER BY {order}"
        return [str(r["k"]) for r in self._db.query(sql, params)]
