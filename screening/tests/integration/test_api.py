import pytest

from tests.conftest import KEY, FakeBlobs, FakeSql


def test_health_needs_no_auth_and_no_dependencies(client):
    client.app.state.sql = FakeSql(fail=True)
    assert client.get("/health").json() == {"status": "ok"}


def test_ready_ok(client):
    r = client.get("/ready", headers=KEY)
    assert r.status_code == 200 and r.json() == {"sql": "ok", "blob": "ok"}


def test_ready_needs_auth(client):
    assert client.get("/ready").status_code == 401


def test_ready_degraded_leaks_nothing(client):
    client.app.state.sql = FakeSql(fail=True)
    r = client.get("/ready", headers=KEY)
    assert r.status_code == 503 and r.json()["sql"] == "unavailable"


def test_ready_blob_down(client):
    client.app.state.blobs = FakeBlobs(ok=False)
    assert client.get("/ready", headers=KEY).status_code == 503


@pytest.mark.parametrize(
    "path",
    ["/blobs", "/blobs/search?q=a", "/blobs/a/doc.pdf", "/sql/tables", "/validation/status",
     "/cases/1/runs/latest"],
)  # fmt: skip
def test_auth_required(client, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-API-Key": "bad"}).status_code == 401


def test_list_and_pagination(client):
    r = client.get("/blobs?limit=1", headers=KEY).json()
    assert len(r["items"]) == 1 and r["next_token"] == "next"
    r = client.get("/blobs?limit=1000", headers=KEY).json()
    assert len(r["items"]) == 3 and r["next_token"] is None


@pytest.mark.parametrize("qs", ["limit=0", "limit=1001", "limit=abc", "limit=-1"])
def test_list_bounds(client, qs):
    r = client.get(f"/blobs?{qs}", headers=KEY)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"


def test_invalid_token_maps_to_503(client):
    assert client.get("/blobs?token=bad", headers=KEY).status_code == 503


def test_search_validation(client):
    assert client.get("/blobs/search", headers=KEY).status_code == 422
    assert client.get("/blobs/search?q=", headers=KEY).status_code == 422
    assert client.get("/blobs/search?q=a", headers=KEY).status_code == 200


def test_download_streams(client):
    r = client.get("/blobs/a/doc.pdf", headers=KEY)
    assert r.status_code == 200 and r.content == b"%PDF-1234567890"
    assert r.headers["content-length"] == "15"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_download_empty_blob(client):
    r = client.get("/blobs/empty.bin", headers=KEY)
    assert r.status_code == 200 and r.content == b""


def test_download_missing(client):
    r = client.get("/blobs/nope.pdf", headers=KEY)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_download_too_large(client):
    assert client.get("/blobs/big.bin", headers=KEY).status_code == 413


def test_tables_pagination(client):
    r = client.get("/sql/tables?limit=2&offset=4", headers=KEY).json()
    assert r["total"] == 5 and len(r["items"]) == 1
    assert client.get("/sql/tables?offset=-1", headers=KEY).status_code == 422


def test_sql_down_returns_503(client):
    client.app.state.sql = FakeSql(fail=True)
    r = client.get("/sql/tables", headers=KEY)
    assert r.status_code == 503 and "Database unavailable" in r.json()["error"]["message"]


def test_headers_and_request_id(client):
    r = client.get("/health")
    assert r.headers["x-request-id"] and r.headers["x-frame-options"] == "DENY"
    assert client.get("/health").headers["x-request-id"] != r.headers["x-request-id"]


def test_unknown_route_consistent_error(client):
    r = client.get("/nope")
    assert r.status_code == 404 and "request_id" in r.json()["error"]


def test_unhandled_error_hidden(client):
    class Boom(FakeBlobs):
        def list_page(self, *a):
            raise RuntimeError("secret internals pw-secret-1")

    client.app.state.blobs = Boom()
    r = client.get("/blobs", headers=KEY)
    assert r.status_code == 500 and "pw-secret-1" not in r.text


def test_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "3")
    from fastapi.testclient import TestClient

    from app.core.config import get_settings
    from app.main import create_app

    get_settings.cache_clear()
    try:
        with TestClient(create_app()) as c:
            codes = [c.get("/nope").status_code for _ in range(5)]
        assert 429 in codes
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
