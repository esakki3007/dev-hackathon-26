"""Read-only SQL guard.

Every statement the service runs passes through `assert_read_only` before it reaches the
server. The check is deliberately strict: a statement must start with SELECT or WITH, contain
no statement separator other than a trailing one, contain no write, DDL, execution or
bulk keyword, and contain no INTO clause (which would create a table). String literals and
comments are removed before the keyword check so that text such as 'DELETE' inside a literal
does not trigger a false positive, and comment-hidden keywords cannot slip through.

This guard is a second line of defence. The primary control is a database user with only
read permissions (db_datareader on the required tables), see docs/LLM_EXTRACTION.md."""

from __future__ import annotations

import re

_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_BRACKET_IDENT_RE = re.compile(r"\[(?:[^\]]|\]\])*\]")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Keywords that can change data, schema, permissions, server state or execute code.
BANNED_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "MERGE",
        "ALTER",
        "DROP",
        "TRUNCATE",
        "CREATE",
        "EXEC",
        "EXECUTE",
        "GRANT",
        "REVOKE",
        "DENY",
        "BACKUP",
        "RESTORE",
        "BULK",
        "OPENROWSET",
        "OPENQUERY",
        "OPENDATASOURCE",
        "OPENXML",
        "SHUTDOWN",
        "KILL",
        "DBCC",
        "USE",
        "SET",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVE",
        "WAITFOR",
        "RECONFIGURE",
        "INTO",
        "ENABLE",
        "DISABLE",
        "LOAD",
        "CHECKPOINT",
    }
)
ALLOWED_START = frozenset({"SELECT", "WITH"})


class ReadOnlyViolation(RuntimeError):
    """Raised when a statement is not provably read-only. Never includes the statement text."""


def _strip(sql: str) -> str:
    # Remove comments first, then literals and bracketed identifiers, so that the keyword check
    # only sees executable SQL text.
    s = _BLOCK_COMMENT_RE.sub(" ", sql)
    s = _LINE_COMMENT_RE.sub(" ", s)
    s = _LITERAL_RE.sub("''", s)
    s = _BRACKET_IDENT_RE.sub("[x]", s)
    return s


def assert_read_only(sql: str) -> None:
    """Raise ReadOnlyViolation unless `sql` is a single read-only SELECT or WITH statement."""
    if not sql or not sql.strip():
        raise ReadOnlyViolation("empty statement")
    code = _strip(sql).strip()
    if code.endswith(";"):
        code = code[:-1].rstrip()
    if ";" in code:
        raise ReadOnlyViolation("multiple statements are not allowed")
    words = [w.upper() for w in _WORD_RE.findall(code)]
    if not words or words[0] not in ALLOWED_START:
        raise ReadOnlyViolation("only SELECT or WITH statements are allowed")
    banned = sorted(set(words) & BANNED_KEYWORDS)
    if banned:
        raise ReadOnlyViolation("statement contains a non-read keyword")
