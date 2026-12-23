"""Write allowlist for the validation record.

The service reads Azure SQL, with one narrow exception: it records validation runs. Writes are
limited to two statement shapes on tables AND columns the caller names in advance (the
discovered ValidationRuns, ValidationResults, AuditLogs and Case tables):

  INSERT INTO <table> (cols) VALUES (?, ...)
  UPDATE <table> SET <col> = ?[, <col> = ?] WHERE <col> = ?[ AND <col> = ?]

For UPDATE every SET column must be on the allowlist for that table (for example only the
status column of Case). Anything else (DDL, DELETE, MERGE, EXEC, other tables or columns,
stacked statements, literals) is refused before a connection is opened. Values are always
bound parameters. Identifiers come from the discovered catalog and are bracket-quoted."""

# ruff: noqa: S608
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.core.exceptions import AppError

_IDENT = r"\[(?:[^\]]|\]\])+\]"
_QUALIFIED = rf"{_IDENT}\.{_IDENT}"
_INSERT_RE = re.compile(
    rf"^INSERT INTO (?P<table>{_QUALIFIED}) \((?P<cols>{_IDENT}(?:, {_IDENT})*)\) "  # nosec B608
    r"VALUES \((?P<vals>\?(?:, \?)*)\)$"
)
_UPDATE_RE = re.compile(
    rf"^UPDATE (?P<table>{_QUALIFIED}) SET (?P<set>{_IDENT} = \?(?:, {_IDENT} = \?)*) "  # nosec B608
    rf"WHERE {_IDENT} = \?(?: AND {_IDENT} = \?)*$"
)


class WriteRefused(AppError):
    status_code, code = 500, "write_refused"


@dataclass(frozen=True)
class WriteAllowlist:
    insert_tables: frozenset[str]  # qualified, bracket-quoted
    update_tables: frozenset[str]
    # qualified table -> bracket-quoted columns an UPDATE may SET. A table missing here may not
    # be updated at all.
    update_columns: dict[str, frozenset[str]] = field(default_factory=dict)


def assert_write_allowed(sql: str, allow: WriteAllowlist) -> None:
    text = " ".join(sql.split())
    m = _INSERT_RE.match(text)
    if m:
        if m["table"] not in allow.insert_tables:
            raise WriteRefused("INSERT target is not on the allowlist")
        if len(re.findall(_IDENT, m["cols"])) != m["vals"].count("?"):
            raise WriteRefused("INSERT column and value counts differ")
        return
    m = _UPDATE_RE.match(text)
    if m and m["table"] in allow.update_tables:
        allowed = allow.update_columns.get(m["table"], frozenset())
        cols = re.findall(_IDENT, m["set"])
        if cols and all(c in allowed for c in cols):
            return
        raise WriteRefused("UPDATE sets a column that is not on the allowlist")
    raise WriteRefused("Statement is not one of the allowed validation write shapes")
