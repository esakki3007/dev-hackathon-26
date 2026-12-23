"""Check the Azure SQL connection from the values in .env (read-only: one SELECT 1).

    uv run python scripts/check_sql_connection.py

Prints PASS/FAIL for: the SQL_* values, DNS, TCP 1433 and a login with SELECT 1. Secrets are
never printed. Exit code 0 only when every check passes."""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from app.core.config import Settings  # noqa: E402
from app.db.connection import SqlDatabase  # noqa: E402


def line(ok: bool, text: str) -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {text}")
    return ok


def main() -> int:
    env = ROOT / ".env"
    if not env.is_file():
        return 0 if line(False, ".env not found (copy .env.example and fill it in)") else 1
    try:
        s = Settings(_env_file=env)
    except Exception as e:  # noqa: BLE001
        line(False, f"SQL_* values: {str(e).splitlines()[-1]}")
        return 1
    line(True, "SQL_SERVER, SQL_DATABASE, SQL_USER, SQL_PASSWORD are set")

    host = (s.sql_server or "").removeprefix("tcp:").split(",")[0]
    try:
        ips = sorted({a[4][0] for a in socket.getaddrinfo(host, 1433, type=socket.SOCK_STREAM)})
    except OSError as e:
        line(False, f"DNS: {host} does not resolve ({type(e).__name__})")
        return 1
    line(True, f"DNS: {host} -> {', '.join(ips)}")

    try:
        socket.create_connection((ips[0], 1433), timeout=8).close()
    except OSError as e:
        line(False, f"TCP 1433 not reachable ({type(e).__name__}): network or firewall")
        return 1
    line(True, "TCP 1433 is open")

    t = time.time()
    try:
        ok = SqlDatabase(s).ping()
    except Exception as e:  # noqa: BLE001
        line(False, f"Login / SELECT 1: {getattr(e, 'message', type(e).__name__)}")
        return 1
    return 0 if line(ok, f"Login / SELECT 1 ({time.time() - t:.1f}s)") else 1


if __name__ == "__main__":
    sys.exit(main())
