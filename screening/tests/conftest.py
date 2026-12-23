import os

os.environ.update(
    SQL_SERVER="x.invalid",
    SQL_DATABASE="db",
    SQL_USER="u",
    SQL_PASSWORD="pw-secret-1",
    AZURE_STORAGE_CONNECTION_STRING="DefaultEndpointsProtocol=https;AccountName=acct;AccountKey="
    + "QUFBQQ==;EndpointSuffix=core.windows.net",
    AZURE_STORAGE_CONTAINER="c",
    APP_ENV="development",
    RATE_LIMIT_PER_MINUTE="1000",
    # Pinned so a developer .env (dashboard status words, AI on, worker on) cannot change tests.
    AI_ENABLED="false",
    AI_PROVIDER="anthropic",
    VALIDATION_WORKER_ENABLED="false",
    VALIDATION_WRITE_ENABLED="false",
    CASE_PRODUCTS="VISION",
    STATUS_UPLOADED="UPLOADED",
    STATUS_VALIDATING="VALIDATING",
    STATUS_REVIEW_PENDING="REVIEW_PENDING",
    STATUS_VALIDATION_FAILED="VALIDATION_FAILED",
    STATUS_ERROR="VALIDATION_ERROR",
)

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import NotFound, PayloadTooLarge, UpstreamUnavailable
from app.main import create_app
from app.storage.blob_client import BlobStream

KEY: dict[str, str] = {}  # no API key: the routes are open


class FakeSql:
    def __init__(self, fail=False):
        self.fail = fail

    def ping(self):
        if self.fail:
            raise UpstreamUnavailable("down")
        return True

    def list_tables(self):
        if self.fail:
            raise UpstreamUnavailable("Database unavailable")
        return [
            {"schema_name": "dbo", "table": f"t{i}", "columns": [{"name": "id", "type": "int"}]}
            for i in range(5)
        ]


class FakeBlobs:
    def __init__(self, ok=True):
        self.ok = ok
        self.data = {"a/doc.pdf": b"%PDF-1234567890", "empty.bin": b"", "big.bin": b"x" * 10}

    def check_access(self):
        if not self.ok:
            raise UpstreamUnavailable("down")
        return True

    def list_page(self, prefix, limit, token):
        if token == "bad":
            raise UpstreamUnavailable("bad token")
        names = [n for n in sorted(self.data) if not prefix or n.startswith(prefix)]
        items = [
            {
                "name": n,
                "size": len(self.data[n]),
                "content_type": "application/pdf",
                "last_modified": datetime(2026, 1, 1, tzinfo=UTC),
            }
            for n in names[:limit]
        ]
        return items, ("next" if len(names) > limit else None)

    def search(self, q, limit):
        return self.list_page(None, limit, None)[0]

    def open_stream(self, name):
        if name == "big.bin":
            raise PayloadTooLarge("Blob exceeds the configured download limit")
        if name not in self.data:
            raise NotFound("Blob or container not found")
        d = self.data[name]
        return BlobStream(iter([d[:5], d[5:]]) if d else iter([]), len(d), "application/pdf")

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _fresh_extraction_reuse():
    """Each test starts with no remembered model answers (the reuse cache is per process)."""
    from app.agent import extractor

    extractor._reuse.clear()
    yield
    extractor._reuse.clear()


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        c.app.state.sql = FakeSql()
        c.app.state.blobs = FakeBlobs()
        yield c
