"""Live connectivity validation. Prints results; never prints secrets. Exit 1 on any failure."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from app.core.config import get_settings  # noqa: E402
from app.core.exceptions import AppError  # noqa: E402
from app.db.connection import SqlDatabase  # noqa: E402
from app.storage.blob_client import BlobStorage  # noqa: E402


def main() -> int:
    s, ok = get_settings(), True
    try:
        sql = SqlDatabase(s)
        print("SQL ping:", sql.ping())
        for t in sql.list_tables():
            print("  ", f"{t['schema_name']}.{t['table']}", [c["name"] for c in t["columns"]])
    except AppError as e:
        ok = False
        print("SQL FAILED:", e.message)
    try:
        b = BlobStorage(s)
        print("Blob container access:", b.check_access())
        items, nxt = b.list_page(None, 20, None)
        print(f"Blobs (first page {len(items)}, more={bool(nxt)}):")
        for i in items:
            print("  ", i["name"], i["size"])
        if items:
            st = b.open_stream(items[0]["name"])
            n = sum(len(c) for c in st.chunks)
            print("Streamed", items[0]["name"], n, "of", st.size, "bytes")
        b.close()
    except AppError as e:
        ok = False
        print("BLOB FAILED:", e.message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
