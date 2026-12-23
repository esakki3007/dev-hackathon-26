import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import mssql_python
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.core.config import Settings
from app.core.exceptions import Conflict, UpstreamError, UpstreamUnavailable
from app.db.readonly import assert_read_only
from app.db.write_guard import WriteAllowlist, assert_write_allowed

log = logging.getLogger(__name__)


class SqlDatabase:
    """Opens a short-lived connection per operation (driver-level pooling is enabled),
    bounded by a semaphore so a burst cannot exhaust the server's connection limit."""

    def __init__(self, s: Settings):
        if s.sql_password is None:
            raise ValueError("SQL_PASSWORD is not set")
        self._cs = (
            f"Server={s.sql_server};Database={s.sql_database};UID={s.sql_user};"
            f"PWD={s.sql_password.get_secret_value()};Encrypt=yes;TrustServerCertificate=no;"
        )
        self._sem = threading.BoundedSemaphore(s.sql_max_concurrency)
        self._timeout = s.request_timeout_seconds
        try:
            mssql_python.pooling(max_size=s.sql_max_concurrency, idle_timeout=300)
        except Exception:  # noqa: BLE001
            log.warning("driver pooling unavailable")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(min=0.5, max=4),
        retry=retry_if_exception_type(mssql_python.OperationalError),
        reraise=True,
    )
    def _connect(self):
        return mssql_python.connect(self._cs, timeout=self._timeout)

    @contextmanager
    def connection(self) -> Iterator:
        if not self._sem.acquire(timeout=self._timeout):
            raise UpstreamUnavailable("Database busy")
        try:
            try:
                conn = self._connect()
            except Exception as e:
                msg = str(e)
                reason = (
                    "firewall rejects this client IP"
                    if "not allowed to access" in msg
                    else type(e).__name__
                )
                log.error("SQL connect failed: %s", reason)
                raise UpstreamUnavailable(f"Database unavailable ({reason})") from None
            try:
                yield conn
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        finally:
            self._sem.release()

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        # Read-only by construction: anything that is not a single SELECT/WITH is refused
        # before a connection is opened. See db/readonly.py.
        assert_read_only(sql)
        with self.connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                cols = [d[0] for d in cur.description] if cur.description else []
                return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()] if cols else []
            except Exception as e:
                log.error("Query failed: %s", type(e).__name__)
                raise UpstreamError("Database query failed") from None

    def write_transaction(
        self,
        statements: list[tuple[str, tuple]],
        allow: WriteAllowlist,
        must_change_one: tuple[int, ...] = (),
    ) -> list[int]:
        """Run the statements in ONE transaction and return each row count.

        Every statement must pass the write allowlist (db/write_guard.py) before a connection
        is opened. Any failure rolls everything back, so a run is never half recorded. A statement
        whose index is in `must_change_one` has to change exactly one row (a compare-and-set on
        the case status); otherwise everything is rolled back and Conflict is raised."""
        for sql, _ in statements:
            assert_write_allowed(sql, allow)
        counts: list[int] = []
        with self.connection() as conn:
            cur = conn.cursor()
            try:
                for sql, params in statements:
                    cur.execute(sql, params)
                    counts.append(cur.rowcount)
                    if len(counts) - 1 in must_change_one and cur.rowcount != 1:
                        raise Conflict("Case status changed during validation; nothing was written")
                conn.commit()
            except Conflict:
                raise
            except Exception as e:
                log.error("Write failed: %s", type(e).__name__)
                raise UpstreamError("Database write failed") from None
        return counts

    def ping(self) -> bool:
        return self.query("SELECT 1 AS ok")[0]["ok"] == 1

    def list_tables(self) -> list[dict]:
        rows = self.query(
            "SELECT c.TABLE_SCHEMA AS s, c.TABLE_NAME AS t, c.COLUMN_NAME AS c, c.DATA_TYPE AS d "
            "FROM INFORMATION_SCHEMA.COLUMNS c JOIN INFORMATION_SCHEMA.TABLES x "
            "ON x.TABLE_SCHEMA=c.TABLE_SCHEMA AND x.TABLE_NAME=c.TABLE_NAME "
            "WHERE x.TABLE_TYPE='BASE TABLE' "
            "ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION"
        )
        tables: dict[tuple, dict] = {}
        for r in rows:
            t = tables.setdefault(
                (r["s"], r["t"]), {"schema_name": r["s"], "table": r["t"], "columns": []}
            )
            t["columns"].append({"name": r["c"], "type": r["d"]})
        return list(tables.values())
