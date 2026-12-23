import pytest

from app.db.readonly import ReadOnlyViolation, assert_read_only

ALLOWED = [
    "SELECT 1 AS ok",
    "SELECT c.TABLE_SCHEMA AS s FROM INFORMATION_SCHEMA.COLUMNS c",
    "WITH x AS (SELECT 1 AS a) SELECT * FROM x",
    "WITH x AS (SELECT 1 AS a) SELECT * FROM x;",
    "SELECT TOP (?) * FROM [dbo].[Case] WHERE [CaseId] = ?",
    "SELECT 'DELETE FROM t' AS s",
    "SELECT 'it''s an UPDATE' AS s",
    "SELECT [Insert], [Drop Table] FROM [dbo].[x]",
    "SELECT 1 -- DROP TABLE t",
    "/* DELETE FROM t */ SELECT 1",
    "SELECT name FROM sys.foreign_keys",
]

BLOCKED = [
    "",
    "   ",
    "INSERT INTO t VALUES (1)",
    "UPDATE t SET a = 1",
    "DELETE FROM t",
    "SELECT 1; DROP TABLE t",
    "select 1;;delete from t",
    "SELECT * INTO backup FROM t",
    "EXEC sp_who",
    "EXECUTE ('x')",
    "MERGE t USING s ON 1 = 1 WHEN MATCHED THEN DELETE;",
    "ALTER TABLE t ADD c INT",
    "TRUNCATE TABLE t",
    "DROP TABLE t",
    "CREATE TABLE t (a INT)",
    "GRANT SELECT ON t TO u",
    "WITH c AS (SELECT 1 AS a) DELETE FROM t",
    "SELECT 1 /* x */ ; DELETE FROM x",
    "SELECT 1 -- note\n; DROP TABLE t",
    "BULK INSERT t FROM 'f'",
    "SELECT * FROM OPENQUERY(srv, 'SELECT 1')",
    "SELECT * FROM OPENROWSET('x', 'y', 'z')",
    "BEGIN TRANSACTION",
    "USE master",
    "SHUTDOWN",
    "DBCC CHECKDB",
    "ROLLBACK",
    "SET NOCOUNT ON",
    "exec master..xp_cmdshell 'dir'",
    "delete from t",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_read_only_statements_are_allowed(sql):
    assert_read_only(sql)


@pytest.mark.parametrize("sql", BLOCKED)
def test_write_and_execution_statements_are_refused(sql):
    with pytest.raises(ReadOnlyViolation) as exc:
        assert_read_only(sql)
    # The refusal never echoes the statement back to the caller.
    assert "DROP" not in str(exc.value) and "DELETE" not in str(exc.value)


def test_error_message_does_not_contain_statement_text():
    with pytest.raises(ReadOnlyViolation) as exc:
        assert_read_only("SELECT 'secret-value' ; DROP TABLE t")
    assert "secret-value" not in str(exc.value)


def test_query_refuses_before_connecting(monkeypatch):
    from app.db import connection as conn_mod

    calls = []

    monkeypatch.setattr(conn_mod.mssql_python, "connect", lambda *a, **k: calls.append("connect"))
    db = conn_mod.SqlDatabase.__new__(conn_mod.SqlDatabase)
    db._sem = __import__("threading").BoundedSemaphore(1)
    db._timeout = 1
    db._cs = "x"
    with pytest.raises(ReadOnlyViolation):
        db.query("DELETE FROM t")
    assert calls == []
