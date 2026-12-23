"""Record validation runs in Azure SQL. This is the ONLY code path that writes to the database.

Flow (spec section 5), each step one transaction:

  start   claim the case (Case.Status UPLOADED -> VALIDATING, compare-and-set), INSERT one
          ValidationRuns row (RUNNING, RunNumber = max + 1), INSERT AuditLogs VALIDATION_STARTED
  finish  INSERT one ValidationResults row per rule or pre-check, UPDATE the run (status and
          counts), INSERT AuditLogs rows, UPDATE Case.Status (VALIDATING -> review / failed)
  error   UPDATE the run to FAILED, INSERT AuditLogs VALIDATION_ERROR, Case.Status -> error

Never written: ReviewActions (human decisions), Phoenix, Zeus, schema. Columns are discovered at
runtime and matched by role; if a role is ambiguous, or a NOT NULL column cannot be filled
without inventing a value, the write is refused with SchemaUnresolved instead of guessing.
Codes and status words are never shortened to fit a column (refused instead). Every write is
checked against an allowlist of tables and, for UPDATE, columns (db/write_guard.py)."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.exceptions import Conflict
from app.db.connection import SqlDatabase
from app.db.repository import (
    _STRING_TYPES,
    CaseRepository,
    ColumnMeta,
    SchemaUnresolved,
    TableMeta,
    _q,
)
from app.db.write_guard import WriteAllowlist

_DATE_TYPES = {"datetime", "datetime2", "smalldatetime", "datetimeoffset"}
_INT_TYPES = {"int", "bigint", "smallint", "tinyint"}
_COLUMN_INFO_SQL = (
    "SELECT c.name AS c, c.is_identity AS ident, c.is_computed AS comp, "
    "CASE WHEN c.default_object_id <> 0 THEN 1 ELSE 0 END AS has_default "
    "FROM sys.columns c WHERE c.object_id = OBJECT_ID(?)"
)
_COMPLETED_RE = re.compile(r"complet|finish|end(ed)?(_?at|_?date|_?time|_?on)?$", re.IGNORECASE)


@dataclass(frozen=True)
class StatusMap:
    """Case status words. Configuration, not facts about the database: confirm them."""

    uploaded: str = "UPLOADED"
    validating: str = "VALIDATING"
    review_pending: str = "REVIEW_PENDING"
    validation_failed: str = "VALIDATION_FAILED"
    error: str = "VALIDATION_ERROR"


@dataclass(frozen=True)
class RunStatusMap:
    running: str = "RUNNING"
    completed: str = "COMPLETED"
    failed: str = "FAILED"


@dataclass
class ResultRow:
    code: str  # VIS-R01 .. VIS-R14 or PRE-01 .. PRE-18
    result: str  # PASS | FAIL | WARNING | NOT_EVALUATED
    message: str
    title: str = ""  # Title column: an approved field name, or a short label when not stored
    description: str = ""  # the field value; "" when the case does not carry it
    cp: str | None = None  # CP the value belongs to, when the field is CP-level
    rule_label: str = ""  # "VIS-R04 topic": the Exceptions title
    store: bool = (
        True  # False: not an approved field, so no ValidationResults row (Exceptions only)
    )


@dataclass
class WritePlan:
    statements: list[tuple[str, tuple]]
    allow: WriteAllowlist
    must_change_one: tuple[int, ...] = ()
    tables: list[str] = field(default_factory=list)
    new_status: str | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class RunHandle:
    case_key: Any
    run_number: int | None
    run_key: Any = None  # ValidationRuns primary key value, when known
    run_key_column: str | None = None


def result_details(row: ResultRow, limit: int | None = None) -> str:
    """Message and field value kept apart in one JSON object, for a table with one text column.

    Only the message is shortened when the column is limited, so the JSON stays valid and the
    field value is never cut."""
    message = row.message
    while True:
        text = json.dumps(
            {"message": message, "description": row.description, "cp": row.cp}, ensure_ascii=False
        )
        if not limit or limit < 0 or len(text) <= limit or not message:
            return text
        message = message[: max(len(message) - (len(text) - limit) - 3, 0)].rstrip() + (
            "..." if len(message) > len(text) - limit + 3 else ""
        )


@dataclass
class _Col:
    meta: ColumnMeta
    fillable: bool  # False for identity and computed columns: the database supplies them
    has_default: bool

    @property
    def must_fill(self) -> bool:
        return self.fillable and not self.has_default


def _pick(
    table: TableMeta,
    label: str,
    patterns: list[str],
    types: set[str] | None = None,
    required: bool = True,
) -> ColumnMeta | None:
    """Choose exactly one column of `table` for a role. Earlier patterns win."""
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        hits = [
            c
            for c in table.columns
            if rx.search(c.name) and (types is None or c.data_type in types)
        ]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise SchemaUnresolved(
                "COLUMN_AMBIGUOUS",
                f"{table.name}: several columns could be the {label}: {[h.name for h in hits]}",
            )
    if required:
        raise SchemaUnresolved("COLUMN_NOT_FOUND", f"{table.name}: no column found for the {label}")
    return None


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class ValidationWriter:
    def __init__(
        self,
        repo: CaseRepository,
        db: SqlDatabase,
        statuses: StatusMap | None = None,
        *,
        run_statuses: RunStatusMap | None = None,
        audit: bool = True,
        actor: str = "PlanBuildAgent",
        execution_mode: str = "DEMO_STUB",
    ):
        self._repo, self._db = repo, db
        self.statuses = statuses or StatusMap()
        self.run_statuses = run_statuses or RunStatusMap()
        self._audit, self._actor = audit, actor
        self.execution_mode = execution_mode

    # ---- column facts ------------------------------------------------------------------

    def _column_flags(self, table: TableMeta) -> dict[str, _Col]:
        rows = self._db.query(_COLUMN_INFO_SQL, (table.qualified,))
        flags = {r["c"]: r for r in rows}
        return {
            c.name: _Col(
                c,
                fillable=not (
                    bool(flags.get(c.name, {}).get("ident"))
                    or bool(flags.get(c.name, {}).get("comp"))
                ),
                has_default=bool(flags.get(c.name, {}).get("has_default")),
            )
            for c in table.columns
        }

    @staticmethod
    def _generated_key(
        table: TableMeta, flags: dict[str, _Col], prefix: str
    ) -> tuple[str, Any] | None:
        """A value for the primary key when the database does not generate it. Race-safe: a
        UUID-based value never collides, so no sequence or MAX()+1 is needed."""
        if len(table.primary_key) != 1:
            return None
        name = table.primary_key[0]
        fl = flags[name]
        if not fl.must_fill:
            return None
        t = fl.meta.data_type
        if t == "uniqueidentifier":
            return name, str(uuid.uuid4())
        if t in _STRING_TYPES:
            value = f"{prefix}-{uuid.uuid4().hex[:12].upper()}"
            if fl.meta.max_length and 0 < fl.meta.max_length < len(value):
                raise SchemaUnresolved(
                    "KEY_TOO_SHORT", f"{table.name}.{name} is too short for a generated key"
                )
            return name, value
        raise SchemaUnresolved(
            "KEY_NOT_GENERATED",
            f"{table.name}.{name} is {t} but not an identity column; a value cannot be invented safely",
        )

    @staticmethod
    def _exact(col: ColumnMeta, text: str) -> str:
        """For codes and enum words: never shortened, refused when they do not fit."""
        if col.max_length and 0 < col.max_length < len(text):
            raise SchemaUnresolved(
                "COLUMN_TOO_SHORT", f"{col.name}({col.max_length}) cannot hold '{text}'"
            )
        return text

    @staticmethod
    def _fit(col: ColumnMeta, text: str) -> str:
        if col.max_length and col.max_length > 0 and len(text) > col.max_length:
            return text[: max(col.max_length - 3, 0)] + "..."
        return text

    def _fill_required(
        self, table: TableMeta, flags: dict[str, _Col], values: dict[str, Any], date_re: str
    ) -> None:
        for c in table.columns:
            fl = flags[c.name]
            if c.name in values or not fl.must_fill:
                continue
            if c.data_type in _DATE_TYPES and re.search(date_re, c.name, re.I):
                values[c.name] = _now()
            elif not c.nullable:
                raise SchemaUnresolved(
                    "REQUIRED_COLUMN_UNFILLED",
                    f"{table.name}.{c.name} is NOT NULL and cannot be filled without inventing a value",
                )

    def _insert(self, table: TableMeta, values: dict[str, Any]) -> tuple[str, tuple]:
        cols = list(values)
        sql = (
            f"INSERT INTO {table.qualified} ({', '.join(_q(c) for c in cols)}) "  # noqa: S608  # nosec B608
            f"VALUES ({', '.join('?' for _ in cols)})"
        )
        return sql, tuple(values[c] for c in cols)

    @staticmethod
    def _update(table: TableMeta, sets: dict[str, Any], where: dict[str, Any]) -> tuple[str, tuple]:
        sql = (
            f"UPDATE {table.qualified} SET {', '.join(f'{_q(c)} = ?' for c in sets)} "  # noqa: S608  # nosec B608
            f"WHERE {' AND '.join(f'{_q(c)} = ?' for c in where)}"
        )
        return sql, (*sets.values(), *where.values())

    # ---- tables and roles -------------------------------------------------------------

    def _runs(self) -> tuple[TableMeta, str]:
        cat, case_t = self._repo.catalog(), self._repo.core().case
        runs = cat.find("validation_runs")
        fk = cat.fks_between(runs, case_t)
        if len(fk) != 1:
            raise SchemaUnresolved(
                "RELATIONSHIP_NOT_RESOLVED", "ValidationRuns needs exactly one foreign key to Case"
            )
        return runs, fk[0].child_column

    def _run_columns(self, runs: TableMeta) -> dict[str, ColumnMeta | None]:
        return {
            "number": _pick(
                runs, "run number", [r"run.*(no|num)", r"^run.*number"], _INT_TYPES, required=False
            ),
            "status": _pick(
                runs, "status", [r"^status$", r"status"], _STRING_TYPES, required=False
            ),
            "mode": _pick(
                runs, "execution mode", [r"execution.*mode"], _STRING_TYPES, required=False
            ),
            "total": _pick(runs, "total rules", [r"total"], _INT_TYPES, required=False),
            "passed": _pick(runs, "passed", [r"pass"], _INT_TYPES, required=False),
            "failed": _pick(runs, "failed", [r"fail"], _INT_TYPES, required=False),
            "warnings": _pick(runs, "warnings", [r"warn"], _INT_TYPES, required=False),
        }

    def _status_sets(self, new_status: str) -> dict[str, Any]:
        col = self._repo.case_status_column()
        self._check_fits(col, new_status)
        sets: dict[str, Any] = {col.name: new_status}
        modified = self._repo.case_modified_column()
        if modified:
            sets[modified.name] = _now()
        return sets

    def _case_update_allow(self) -> tuple[str, frozenset[str]]:
        case_t = self._repo.core().case
        cols = {_q(self._repo.case_status_column().name)}
        modified = self._repo.case_modified_column()
        if modified:
            cols.add(_q(modified.name))
        return case_t.qualified, frozenset(cols)

    @staticmethod
    def _check_fits(col: ColumnMeta, value: str) -> None:
        if col.max_length and 0 < col.max_length < len(value):
            raise SchemaUnresolved(
                "STATUS_TOO_LONG",
                f"Status text '{value}' does not fit {col.name}({col.max_length})",
            )

    def _audit_insert(
        self, case_key: Any, action: str, detail: str
    ) -> tuple[TableMeta, tuple[str, tuple]]:
        table = self._repo.catalog().find("audit")
        flags = self._column_flags(table)
        fks = self._repo.catalog().fks_between(table, self._repo.core().case)
        if len(fks) != 1:
            raise SchemaUnresolved(
                "RELATIONSHIP_NOT_RESOLVED", "AuditLogs needs exactly one foreign key to Case"
            )
        action_col = _pick(table, "action", [r"^action$", r"action", r"event"], _STRING_TYPES)
        actor = _pick(
            table,
            "actor",
            [r"performed.*by", r"actor", r"user", r"created.*by"],
            _STRING_TYPES,
            required=False,
        )
        detail_col = _pick(
            table,
            "detail",
            [r"detail", r"message", r"comment", r"note"],
            _STRING_TYPES,
            required=False,
        )
        values: dict[str, Any] = {fks[0].child_column: case_key}
        key = self._generated_key(table, flags, "AUD")
        if key:
            values[key[0]] = key[1]
        values[action_col.name] = self._exact(action_col, action)  # type: ignore[union-attr]
        if actor:
            values[actor.name] = self._fit(actor, self._actor)
        if detail_col:
            values[detail_col.name] = self._fit(detail_col, detail)
        self._fill_required(table, flags, values, r"creat|at$|date|time|performed")
        return table, self._insert(table, values)

    # ---- start -------------------------------------------------------------------------

    def plan_start(self, case_key: Any, expected: str | None = None) -> tuple[WritePlan, RunHandle]:
        """`expected`: the status the case must still have (default: the pickup status). A manual
        re-run passes the status it read, so the claim stays a compare-and-set."""
        runs, run_case_col = self._runs()
        flags = self._column_flags(runs)
        cols = self._run_columns(runs)
        values: dict[str, Any] = {run_case_col: case_key}
        key = self._generated_key(runs, flags, "RUN")
        if key:
            values[key[0]] = key[1]
        run_number = None
        if cols["number"] is not None:
            cur = self._db.query(
                f"SELECT MAX({_q(cols['number'].name)}) AS m FROM {runs.qualified} WHERE {_q(run_case_col)} = ?",  # noqa: S608  # nosec B608
                (case_key,),
            )
            run_number = int(cur[0]["m"] or 0) + 1
            values[cols["number"].name] = run_number
        if cols["status"] is not None:
            values[cols["status"].name] = self._exact(cols["status"], self.run_statuses.running)
        if cols["mode"] is not None:  # VALIDATION_EXECUTION_MODE, DEMO_STUB by default
            values[cols["mode"].name] = self._exact(cols["mode"], self.execution_mode)
        for role in ("total", "passed", "failed", "warnings"):
            col = cols[role]
            if col is not None and flags[col.name].must_fill:
                values[col.name] = 0  # filled in by finish()
        self._fill_required(runs, flags, values, r"start|creat|run|complet|end")

        core = self._repo.core()
        claim = self._update(
            core.case,
            self._status_sets(self.statuses.validating),
            {
                core.case_key.name: case_key,
                self._repo.case_status_column().name: expected or self.statuses.uploaded,
            },
        )
        statements = [claim, self._insert(runs, values)]
        inserts, tables = {runs.qualified}, [core.case.name, runs.name]
        if self._audit:
            audit_t, stmt = self._audit_insert(case_key, "VALIDATION_STARTED", f"run {run_number}")
            statements.append(stmt)
            inserts.add(audit_t.qualified)
            tables.append(audit_t.name)
        case_q, case_cols = self._case_update_allow()
        allow = WriteAllowlist(frozenset(inserts), frozenset({case_q}), {case_q: case_cols})
        handle = RunHandle(
            case_key,
            run_number,
            run_key=key[1] if key else None,
            run_key_column=runs.primary_key[0] if len(runs.primary_key) == 1 else None,
        )
        plan = WritePlan(
            statements,
            allow,
            must_change_one=(0,),
            tables=tables,
            new_status=self.statuses.validating,
        )
        return plan, handle

    def start(self, case_key: Any, expected: str | None = None) -> RunHandle:
        """Claim the case and open the run. Conflict when another worker or a person moved the
        case out of the expected status first."""
        plan, handle = self.plan_start(case_key, expected)
        self._db.write_transaction(plan.statements, plan.allow, plan.must_change_one)
        if handle.run_key is None and handle.run_key_column:
            handle.run_key = self._read_run_key(handle)
        return handle

    def _read_run_key(self, h: RunHandle) -> Any:
        runs, run_case_col = self._runs()
        number = self._run_columns(runs)["number"]
        sql = f"SELECT TOP (1) {_q(h.run_key_column or '')} AS k FROM {runs.qualified} WHERE {_q(run_case_col)} = ?"  # noqa: S608  # nosec B608
        params: tuple = (h.case_key,)
        if number is not None and h.run_number is not None:
            sql += f" AND {_q(number.name)} = ?"
            params += (h.run_number,)
        sql += f" ORDER BY {_q(h.run_key_column or '')} DESC"
        rows = self._db.query(sql, params)
        return rows[0]["k"] if rows else None

    # ---- finish ------------------------------------------------------------------------

    def _run_where(self, h: RunHandle, runs: TableMeta, run_case_col: str) -> dict[str, Any]:
        if h.run_key is not None and h.run_key_column:
            return {h.run_key_column: h.run_key}
        number = self._run_columns(runs)["number"]
        if number is not None and h.run_number is not None:
            return {run_case_col: h.case_key, number.name: h.run_number}
        raise SchemaUnresolved(
            "RUN_KEY_NOT_KNOWN", "The run row cannot be identified for the update"
        )

    def plan_finish(
        self,
        h: RunHandle,
        *,
        rows: list[ResultRow],
        run_status: str,
        case_status: str,
        audits: list[tuple[str, str]],
    ) -> WritePlan:
        cat, core = self._repo.catalog(), self._repo.core()
        runs, run_case_col = self._runs()
        results = cat.find("validation_results")
        res_flags = self._column_flags(results)
        fk_case = cat.fks_between(results, core.case)
        fk_run = cat.fks_between(results, runs)
        if len(fk_case) > 1 or len(fk_run) > 1 or not (fk_case or fk_run):
            raise SchemaUnresolved(
                "RELATIONSHIP_NOT_RESOLVED",
                "ValidationResults needs exactly one foreign key to Case and/or ValidationRuns",
            )
        notes: list[str] = []
        if fk_run and h.run_key is None:
            run_fk_col = results.column(fk_run[0].child_column)
            if run_fk_col is not None and not run_fk_col.nullable:
                raise SchemaUnresolved(
                    "RUN_KEY_NOT_KNOWN", "ValidationResults needs the run key, which is not known"
                )
            notes.append("Results are linked to the case only (run key not known)")
        rule_col = _pick(
            results, "rule code", [r"rule.*code", r"rule.*(id|name)", r"^rule"], _STRING_TYPES
        )
        result_col = _pick(
            results, "result", [r"^result$", r"result", r"outcome", r"status"], _STRING_TYPES
        )
        msg_col = _pick(
            results,
            "message",
            [r"message", r"detail", r"comment", r"description"],
            _STRING_TYPES,
            required=False,
        )
        title_col = _pick(results, "title", [r"^title$", r"title"], _STRING_TYPES, required=False)
        desc_col = _pick(results, "description", [r"^description$"], _STRING_TYPES, required=False)
        if desc_col is not None and msg_col is not None and desc_col.name == msg_col.name:
            desc_col = None
        statements: list[tuple[str, tuple]] = []
        for row in (r for r in rows if r.store):
            values: dict[str, Any] = {}
            if fk_case:
                values[fk_case[0].child_column] = h.case_key
            if fk_run and h.run_key is not None:
                values[fk_run[0].child_column] = h.run_key
            key = self._generated_key(results, res_flags, "RES")
            if key:
                values[key[0]] = key[1]
            values[rule_col.name] = self._exact(rule_col, row.code)  # type: ignore[union-attr]
            values[result_col.name] = self._exact(result_col, row.result)  # type: ignore[union-attr]
            if msg_col:
                if desc_col is not None:
                    values[msg_col.name] = self._fit(msg_col, row.message)
                    values[desc_col.name] = self._fit(desc_col, row.description)
                else:  # one text column: keep both values apart in a JSON object
                    values[msg_col.name] = result_details(row, msg_col.max_length)
            if title_col:
                values[title_col.name] = self._fit(title_col, row.title or row.code)
            self._fill_required(results, res_flags, values, r"creat|run|at$|date|time")
            statements.append(self._insert(results, values))

        cols = self._run_columns(runs)
        sets: dict[str, Any] = {}
        rules = list({r.code: r for r in rows}.values())  # one result per rule, not per field
        counts = {
            "total": len(rules),
            "passed": sum(r.result == "PASS" for r in rules),
            "failed": sum(r.result == "FAIL" for r in rules),
            "warnings": sum(r.result == "WARNING" for r in rules),
        }
        if cols["status"] is not None:
            sets[cols["status"].name] = self._exact(cols["status"], run_status)
        for role, value in counts.items():
            if cols[role] is not None:
                sets[cols[role].name] = value  # type: ignore[union-attr]
        done = [
            c for c in runs.columns if c.data_type in _DATE_TYPES and _COMPLETED_RE.search(c.name)
        ]
        if len(done) == 1:
            sets[done[0].name] = _now()
        run_where = self._run_where(h, runs, run_case_col)
        if sets:
            statements.append(self._update(runs, sets, run_where))

        inserts, tables = {results.qualified}, [results.name, runs.name]
        exc = self._exception_inserts(h, rows, runs)
        if exc is not None:
            exc_t, exc_statements = exc
            statements += exc_statements
            inserts.add(exc_t.qualified)
            tables.append(exc_t.name)
        for action, detail in audits if self._audit else []:
            audit_t, stmt = self._audit_insert(h.case_key, action, detail)
            statements.append(stmt)
            inserts.add(audit_t.qualified)
            if audit_t.name not in tables:
                tables.append(audit_t.name)

        statements.append(
            self._update(
                core.case,
                self._status_sets(case_status),
                {
                    core.case_key.name: h.case_key,
                    self._repo.case_status_column().name: self.statuses.validating,
                },
            )
        )
        case_q, case_cols = self._case_update_allow()
        run_cols = frozenset(_q(c) for c in sets)
        allow = WriteAllowlist(
            frozenset(inserts),
            frozenset({case_q, runs.qualified}),
            {case_q: case_cols, runs.qualified: run_cols},
        )
        return WritePlan(
            statements,
            allow,
            must_change_one=(len(statements) - 1,),
            tables=[*tables, core.case.name],
            new_status=case_status,
            notes=notes,
        )

    def _exception_inserts(
        self, h: RunHandle, rows: list[ResultRow], runs: TableMeta
    ) -> tuple[TableMeta, list[tuple[str, tuple]]] | None:
        """One open Exceptions row per result that is not PASS, when the table exists."""
        cat = self._repo.catalog()
        try:
            table = cat.find("exceptions")
        except SchemaUnresolved:
            return None
        fk_case = cat.fks_between(table, self._repo.core().case)
        if len(fk_case) != 1:
            return None
        fk_run = cat.fks_between(table, runs)
        flags = self._column_flags(table)
        title = _pick(table, "title", [r"^title$", r"title"], _STRING_TYPES, required=False)
        sev = _pick(table, "severity", [r"severity", r"level"], _STRING_TYPES, required=False)
        desc = _pick(
            table, "description", [r"descr", r"message", r"detail"], _STRING_TYPES, required=False
        )
        status = _pick(table, "status", [r"^status$"], _STRING_TYPES, required=False)
        out = []
        for row in {r.code: r for r in rows}.values():  # one per rule, not per field row
            if row.result == "PASS":
                continue
            values: dict[str, Any] = {fk_case[0].child_column: h.case_key}
            if len(fk_run) == 1 and h.run_key is not None:
                values[fk_run[0].child_column] = h.run_key
            key = self._generated_key(table, flags, "EXC")
            if key:
                values[key[0]] = key[1]
            if title:
                values[title.name] = self._fit(title, row.rule_label or row.title or row.code)
            if sev:
                values[sev.name] = self._exact(
                    sev, "BLOCKER" if row.result == "FAIL" else "WARNING"
                )
            if desc:
                values[desc.name] = self._fit(desc, f"{row.code}: {row.message}")
            if status:
                values[status.name] = self._exact(status, "OPEN")
            self._fill_required(table, flags, values, r"creat|at$|date|time")
            out.append(self._insert(table, values))
        return table, out

    def finish(self, h: RunHandle, **kwargs: Any) -> WritePlan:
        plan = self.plan_finish(h, **kwargs)
        self._db.write_transaction(plan.statements, plan.allow, plan.must_change_one)
        return plan

    def error(self, h: RunHandle, detail: str) -> None:
        """Infrastructure failure after retries: run FAILED, audit VALIDATION_ERROR, case to the
        error status so it can be re-run. Never marks the case validated."""
        self.finish(
            h,
            rows=[],
            run_status=self.run_statuses.failed,
            case_status=self.statuses.error,
            audits=[("VALIDATION_ERROR", f"run {h.run_number}: {detail}")],
        )

    def latest_run_number(self, case_key: Any) -> int | None:
        runs, run_case_col = self._runs()
        number = self._run_columns(runs)["number"]
        if number is None:
            return None
        rows = self._db.query(
            f"SELECT MAX({_q(number.name)}) AS m FROM {runs.qualified} WHERE {_q(run_case_col)} = ?",  # noqa: S608  # nosec B608
            (case_key,),
        )
        return None if not rows or rows[0]["m"] is None else int(rows[0]["m"])

    def latest_run_ref(self, case_key: Any) -> int | str | None:
        """The newest run: its number, else its primary key ordered by its insert time."""
        number = self.latest_run_number(case_key)
        if number is not None:
            return number
        runs, run_case_col = self._runs()
        created = [
            c
            for c in runs.columns
            if c.data_type in _DATE_TYPES and re.search(r"creat|start", c.name, re.I)
        ]
        if len(runs.primary_key) != 1 or len(created) != 1:
            return None
        rows = self._db.query(
            f"SELECT TOP (1) {_q(runs.primary_key[0])} AS k FROM {runs.qualified} "  # noqa: S608  # nosec B608
            f"WHERE {_q(run_case_col)} = ? ORDER BY {_q(created[0].name)} DESC",
            (case_key,),
        )
        return str(rows[0]["k"]) if rows else None

    # ---- stale claims ------------------------------------------------------------------

    def stale_case_keys(self, older_than: datetime, limit: int) -> list[Any]:
        """Cases stuck in VALIDATING since before `older_than`. Empty when Case has no
        modified-time column (stale recovery then needs a person)."""
        modified = self._repo.case_modified_column()
        if modified is None:
            return []
        core = self._repo.core()
        status = self._repo.case_status_column()
        sql = (
            f"SELECT TOP (?) {_q(core.case_key.name)} AS k FROM {core.case.qualified} "  # noqa: S608  # nosec B608
            f"WHERE {_q(status.name)} = ? AND {_q(modified.name)} < ?"
        )
        return [r["k"] for r in self._db.query(sql, (limit, self.statuses.validating, older_than))]

    def reset_stale(self, case_key: Any) -> bool:
        """Put a stale VALIDATING case back to UPLOADED (compare-and-set). Its RUNNING run, if
        any, is marked FAILED in the same transaction."""
        core = self._repo.core()
        runs, run_case_col = self._runs()
        status_col = self._run_columns(runs)["status"]
        statements = [
            self._update(
                core.case,
                self._status_sets(self.statuses.uploaded),
                {
                    core.case_key.name: case_key,
                    self._repo.case_status_column().name: self.statuses.validating,
                },
            )
        ]
        case_q, case_cols = self._case_update_allow()
        allow_cols = {case_q: case_cols}
        update_tables = {case_q}
        if status_col is not None:
            statements.append(
                self._update(
                    runs,
                    {status_col.name: self.run_statuses.failed},
                    {run_case_col: case_key, status_col.name: self.run_statuses.running},
                )
            )
            allow_cols[runs.qualified] = frozenset({_q(status_col.name)})
            update_tables.add(runs.qualified)
        allow = WriteAllowlist(frozenset(), frozenset(update_tables), allow_cols)
        try:
            self._db.write_transaction(statements, allow, must_change_one=(0,))
        except Conflict:
            return False
        return True


def rule_message(message: str, changes: list[Any]) -> str:
    """A ValidationResults message: the rule message plus CP numbers and old -> new values."""
    if not changes:
        return message
    shown = "; ".join(
        f"{c.screen}"
        + (f" CP {c.cp_no}" if c.cp_no else "")
        + f" {c.field}: {c.old_value if c.old_value is not None else '(blank)'} -> "
        + f"{c.new_value if c.new_value is not None else '(blank)'}"
        for c in changes[:10]
    )
    more = f" (+{len(changes) - 10} more)" if len(changes) > 10 else ""
    return f"{message} Changes: {shown}{more}"


__all__ = [
    "ResultRow",
    "RunHandle",
    "RunStatusMap",
    "StatusMap",
    "ValidationWriter",
    "WritePlan",
    "rule_message",
]
