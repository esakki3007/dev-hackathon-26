"""Check the Azure SQL tables and columns this service needs (read-only catalog queries).

    uv run python scripts/check_schema.py

Prints, per table, the columns found and whether each role the service uses resolves
(MUST = the service cannot run without it, optional = used when present). No data is read
or written and no secret is printed. Exit code 0 only when every MUST role resolves."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.core.config import get_settings  # noqa: E402
from app.core.exceptions import AppError  # noqa: E402
from app.db.connection import SqlDatabase  # noqa: E402
from app.db.repository import CaseRepository  # noqa: E402
from app.db.validation_writer import ValidationWriter  # noqa: E402


def main() -> int:
    repo = CaseRepository(SqlDatabase(get_settings()))
    writer = ValidationWriter(repo, repo._db)
    failed = 0

    def check(label: str, fn, must: bool = True) -> None:
        nonlocal failed
        try:
            print(f"PASS  {label}: {fn()}")
        except (AppError, AttributeError) as e:
            code = getattr(e, "detail_code", type(e).__name__)
            print(f"{'FAIL' if must else 'skip'}  {label}: {code} {e}")
            failed += must

    cat = repo.catalog()
    for t in sorted(cat.tables.values(), key=lambda t: t.name):
        if t.schema == "dbo":
            print(f"      {t.name}: {', '.join(c.name for c in t.columns)}")
    core = repo.core
    check("Case table and key", lambda: (core().case.name, core().case_key.name))
    check("Case status", lambda: repo.case_status_column().name)
    check("Case product", lambda: repo.case_product_column().name, must=False)
    check("Case name", lambda: repo.case_name_column().name, must=False)
    check("Case modified time", lambda: repo.case_modified_column().name, must=False)
    check(
        "Documents: blob / type", lambda: (core().document_blob_column, core().document_type_column)
    )
    for kind in ("validation_runs", "validation_results", "audit", "review"):
        check(f"History {kind}", lambda k=kind: repo.history_role(k).table.name)
    runs = cat.find("validation_runs")
    check(
        "Run columns",
        lambda: {k: (v.name if v else None) for k, v in writer._run_columns(runs).items()},
    )
    print(
        "\nRESULT:",
        "all required roles resolve" if not failed else f"{failed} required role(s) missing",
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
