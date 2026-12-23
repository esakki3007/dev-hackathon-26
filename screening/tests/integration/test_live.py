"""Live Azure checks. Run with: uv run pytest -m live"""

import pytest

from app.core.config import get_settings
from app.core.exceptions import NotFound, UpstreamUnavailable
from app.db.connection import SqlDatabase
from app.storage.blob_client import BlobStorage

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def real_env():
    import os

    from dotenv import dotenv_values  # noqa: F401  (pydantic-settings dependency)

    vals = dotenv_values(".env")
    for k in (
        "SQL_SERVER",
        "SQL_DATABASE",
        "SQL_USER",
        "SQL_PASSWORD",
        "AZURE_STORAGE_CONNECTION_STRING",
        "AZURE_STORAGE_CONTAINER",
    ):
        if k in vals:
            os.environ[k] = vals[k]
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


def test_blob_live(real_env):
    b = BlobStorage(real_env)
    assert b.check_access()
    items, _ = b.list_page(None, 2, None)
    assert items
    s = b.open_stream(items[0]["name"])
    assert len(b"".join(s.chunks)) == s.size
    with pytest.raises(NotFound):
        b.open_stream("__missing__.bin")


def test_sql_live(real_env):
    try:
        assert SqlDatabase(real_env).ping()
    except UpstreamUnavailable as e:
        pytest.skip(str(e))


def test_blob_retrieval_and_extraction_live(real_env):
    """Read-only: lists, reads properties, downloads and extracts every blob in the container."""
    from app.extraction.service import ExtractionService

    b = BlobStorage(real_env)
    items, _ = b.list_page(None, 100, None)
    assert items
    svc = ExtractionService()
    statuses = []
    for it in items:
        p = b.get_properties(it["name"])
        assert p.size == it["size"]
        data, props = b.download_bytes(it["name"])
        assert len(data) == p.size == props.size
        doc = svc.extract(
            data, it["name"].rsplit("/", 1)[-1], document_type="UNKNOWN", blob_name=it["name"]
        )
        statuses.append((it["name"], doc.extraction_status.value))
    print("\nLIVE blob extraction:", statuses)  # shown with -s
    assert all(s != "FAILED" for _, s in statuses)


def test_sql_schema_discovery_live(real_env):
    """Read-only catalog discovery. Skips (BLOCKED) while the firewall rejects the IP."""
    from app.db.repository import CaseRepository

    try:
        report = CaseRepository(SqlDatabase(real_env)).discover_report()
    except UpstreamUnavailable as e:
        pytest.skip(f"BLOCKED: {e.message}")
    assert "tables" in report and "unresolved" in report
