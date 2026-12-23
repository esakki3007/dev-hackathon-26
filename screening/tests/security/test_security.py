import pytest

from tests.conftest import KEY

PAYLOADS = [
    "' OR 1=1 --",
    "'; DROP TABLE x;--",
    "../../etc/passwd",
    "%2e%2e%2f",
    "<script>",
    "\x00",
]


@pytest.mark.parametrize("p", PAYLOADS)
def test_search_and_prefix_never_500(client, p):
    assert client.get("/blobs/search", params={"q": p}, headers=KEY).status_code in (200, 422)
    assert client.get("/blobs", params={"prefix": p}, headers=KEY).status_code in (200, 422)


@pytest.mark.parametrize("p", ["../x", "a/../../b", "%2e%2e/x", "a\\b", "..", "a/./b"])
def test_traversal_blocked_on_download(client, p):
    r = client.get(f"/blobs/{p}", headers=KEY)
    assert r.status_code in (400, 404)


def test_oversized_inputs_rejected(client):
    assert client.get("/blobs", params={"prefix": "a" * 2000}, headers=KEY).status_code == 422
    assert client.get("/blobs/search", params={"q": "a" * 300}, headers=KEY).status_code == 422
    assert client.get("/blobs/" + "a" * 1100, headers=KEY).status_code == 400


def test_api_key_timing_safe_compare_used():
    import inspect

    from app.core import security

    assert "compare_digest" in inspect.getsource(security.check_api_key)


def test_docs_disabled_in_production(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    from app.core.config import get_settings
    from app.main import create_app

    get_settings.cache_clear()
    try:
        assert create_app().docs_url is None
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
