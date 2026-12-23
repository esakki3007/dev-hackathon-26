import mssql_python
import pytest

from app.core.config import Settings
from app.core.exceptions import UpstreamError, UpstreamUnavailable
from app.db import connection as c


class Cur:
    def __init__(self, rows, cols, fail=False):
        self.rows, self.description, self.fail = rows, [(x,) for x in cols], fail
        self.params = None

    def execute(self, sql, params):
        if self.fail:
            raise RuntimeError("secret detail")
        self.params = params

    def fetchall(self):
        return self.rows


class Conn:
    def __init__(self, cur):
        self.cur, self.closed, self.rolled = cur, False, False

    def cursor(self):
        return self.cur

    def close(self):
        self.closed = True

    def rollback(self):
        self.rolled = True


@pytest.fixture
def db():
    return c.SqlDatabase(Settings(_env_file=None, sql_max_concurrency=2))


def patch(db, monkeypatch, conn):
    monkeypatch.setattr(db, "_connect", lambda: conn)


def test_query_and_params(db, monkeypatch):
    cur = Cur([(1,)], ["ok"])
    conn = Conn(cur)
    patch(db, monkeypatch, conn)
    assert db.query("SELECT ?", ("x' OR 1=1",)) == [{"ok": 1}]
    assert cur.params == ("x' OR 1=1",) and conn.closed


def test_ping(db, monkeypatch):
    patch(db, monkeypatch, Conn(Cur([(1,)], ["ok"])))
    assert db.ping()


def test_query_failure_hides_detail_and_rolls_back(db, monkeypatch):
    conn = Conn(Cur([], ["a"], fail=True))
    patch(db, monkeypatch, conn)
    with pytest.raises(UpstreamError) as e:
        db.query("SELECT 1 AS a")
    assert "secret" not in str(e.value) and conn.rolled and conn.closed


def test_list_tables_groups(db, monkeypatch):
    rows = [("dbo", "t", "a", "int"), ("dbo", "t", "b", "text"), ("dbo", "u", "z", "int")]
    patch(db, monkeypatch, Conn(Cur(rows, ["s", "t", "c", "d"])))
    t = db.list_tables()
    assert len(t) == 2 and t[0]["columns"][1] == {"name": "b", "type": "text"}


def test_connect_failure_firewall(db, monkeypatch):
    def boom():
        raise RuntimeError("Client with IP address 1.2.3.4 is not allowed to access the server")

    monkeypatch.setattr(db, "_connect", boom)
    with pytest.raises(UpstreamUnavailable) as e:
        db.ping()
    assert "firewall" in str(e.value) and "1.2.3.4" not in str(e.value)
    assert db._sem._value == 2  # semaphore released


def test_pool_exhaustion(monkeypatch):
    d = c.SqlDatabase(Settings(_env_file=None, sql_max_concurrency=1, request_timeout_seconds=1))
    d._timeout = 0.05
    patch(d, monkeypatch, Conn(Cur([(1,)], ["ok"])))
    with d.connection(), pytest.raises(UpstreamUnavailable), d.connection():
        pass


def test_retry_on_transient(db, monkeypatch):
    calls = []

    def flaky(cs, timeout=0):
        calls.append(1)
        if len(calls) < 3:
            raise mssql_python.OperationalError("t", "t")
        return "conn"

    monkeypatch.setattr(c.mssql_python, "connect", flaky)
    monkeypatch.setattr(db._connect.retry, "sleep", lambda s: None)
    assert db._connect() == "conn" and len(calls) == 3
