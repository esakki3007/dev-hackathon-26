from types import SimpleNamespace as NS

import pytest
from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ResourceNotFoundError,
    ServiceRequestError,
)

from app.core.config import Settings
from app.core.exceptions import (
    NotFound,
    PayloadTooLarge,
    UpstreamError,
    UpstreamTimeout,
    UpstreamUnavailable,
)
from app.storage.blob_client import BlobStorage, _map


def http_err(status):
    e = HttpResponseError("x")
    e.status_code = status
    return e


class Pager:
    def __init__(self, pages):
        self.pages, self.continuation_token = list(pages), "tok"

    def __iter__(self):
        return self

    def __next__(self):
        if not self.pages:
            raise StopIteration
        p = self.pages.pop(0)
        if not self.pages:
            self.continuation_token = None
        return p


def blob(name):
    return NS(name=name, size=3, content_settings=NS(content_type="text/plain"), last_modified=None)


@pytest.fixture
def store():
    return BlobStorage(Settings(_env_file=None, max_download_bytes=100))


def test_map_errors():
    assert isinstance(_map(ResourceNotFoundError("x")), NotFound)
    assert isinstance(_map(ClientAuthenticationError("x")), UpstreamError)
    assert isinstance(_map(http_err(403)), UpstreamError)
    assert isinstance(_map(http_err(429)), UpstreamUnavailable)
    assert isinstance(_map(http_err(503)), UpstreamUnavailable)
    assert isinstance(_map(ServiceRequestError("x")), UpstreamTimeout)
    assert isinstance(_map(http_err(500)), UpstreamError)


def test_check_access(store, monkeypatch):
    monkeypatch.setattr(store._c, "get_container_properties", lambda: {})
    assert store.check_access()
    monkeypatch.setattr(
        store._c,
        "get_container_properties",
        lambda: (_ for _ in ()).throw(ResourceNotFoundError("x")),
    )
    with pytest.raises(NotFound):
        store.check_access()


def test_list_page(store, monkeypatch):
    class L:
        def by_page(self, continuation_token=None):
            return Pager([[blob("a"), blob("b")]])

    monkeypatch.setattr(store._c, "list_blobs", lambda **k: L())
    items, nxt = store.list_page("p", 2, None)
    assert [i["name"] for i in items] == ["a", "b"] and nxt is None


def test_list_page_empty_and_error(store, monkeypatch):
    class Empty:
        def by_page(self, continuation_token=None):
            return Pager([])

    monkeypatch.setattr(store._c, "list_blobs", lambda **k: Empty())
    assert store.list_page(None, 1, None) == ([], None)

    def boom(**k):
        raise http_err(403)

    monkeypatch.setattr(store._c, "list_blobs", boom)
    with pytest.raises(UpstreamError):
        store.list_page(None, 1, None)


def test_search(store, monkeypatch):
    monkeypatch.setattr(
        store,
        "list_page",
        lambda p, n, t: ([{"name": "Case.PDF"}, {"name": "other"}], None),
    )
    assert store.search("case", 10) == [{"name": "Case.PDF"}]


def test_open_stream(store, monkeypatch):
    dl = NS(
        size=5,
        properties=NS(content_settings=NS(content_type=None)),
        chunks=lambda: iter([b"ab", b"cde"]),
    )
    monkeypatch.setattr(store._c, "get_blob_client", lambda n: NS(download_blob=lambda: dl))
    s = store.open_stream("x")
    assert b"".join(s.chunks) == b"abcde" and s.content_type == "application/octet-stream"


def test_open_stream_too_large(store, monkeypatch):
    dl = NS(
        size=101, properties=NS(content_settings=NS(content_type="a/b")), chunks=lambda: iter([])
    )
    monkeypatch.setattr(store._c, "get_blob_client", lambda n: NS(download_blob=lambda: dl))
    with pytest.raises(PayloadTooLarge):
        store.open_stream("x")


def test_open_stream_missing_and_partial_failure(store, monkeypatch):
    def missing():
        raise ResourceNotFoundError("x")

    monkeypatch.setattr(store._c, "get_blob_client", lambda n: NS(download_blob=missing))
    with pytest.raises(NotFound):
        store.open_stream("x")

    def chunks():
        yield b"a"
        raise ServiceRequestError("net down")

    dl = NS(size=5, properties=NS(content_settings=NS(content_type="a/b")), chunks=chunks)
    monkeypatch.setattr(store._c, "get_blob_client", lambda n: NS(download_blob=lambda: dl))
    s = store.open_stream("x")
    with pytest.raises(ServiceRequestError):
        list(s.chunks)


def test_close(store):
    store.close()


def test_upload_json_overwrites_with_a_json_content_type(store):
    calls = []
    store._c = NS(
        get_blob_client=lambda n: NS(upload_blob=lambda data, **kw: calls.append((n, data, kw)))
    )
    store.upload_json("c/outputs/run-1.json", b"{}")
    name, data, kw = calls[0]
    assert name == "c/outputs/run-1.json" and data == b"{}" and kw["overwrite"] is True
    assert kw["content_settings"].content_type == "application/json"


def test_upload_json_maps_storage_errors(store):
    def boom(data, **kw):
        raise ServiceRequestError("x")

    store._c = NS(get_blob_client=lambda n: NS(upload_blob=boom))
    with pytest.raises(UpstreamTimeout):
        store.upload_json("x.json", b"{}")


def test_account_url_uses_default_azure_credential(monkeypatch):
    import azure.identity

    import app.storage.blob_client as mod

    seen = {}

    class FakeService:
        def __init__(self, url, credential, **kw):
            seen.update(url=url, credential=credential)

        def get_container_client(self, name):
            return NS(name=name)

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", lambda: "cred")
    monkeypatch.setattr(mod, "BlobServiceClient", FakeService)
    monkeypatch.delenv("AZURE_STORAGE_CONNECTION_STRING")
    BlobStorage(Settings(_env_file=None, storage_account_url="https://acct.blob.core.windows.net"))
    assert seen == {"url": "https://acct.blob.core.windows.net", "credential": "cred"}
