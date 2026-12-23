"""Blob metadata and download completeness checks, using a fake container client (no Azure)."""

import hashlib
from types import SimpleNamespace

import pytest
from azure.core.exceptions import ClientAuthenticationError, ResourceNotFoundError

from app.core.config import get_settings
from app.core.exceptions import NotFound, PayloadTooLarge, UpstreamError
from app.storage.blob_client import BlobStorage


class FakeBlob:
    def __init__(self, data, *, size=None, md5=None, props_error=None, read_error=None):
        self.data = data
        self.size = len(data) if size is None else size
        self.md5 = md5
        self.props_error = props_error
        self.read_error = read_error
        self.downloads = 0

    def get_blob_properties(self):
        if self.props_error:
            raise self.props_error
        cs = SimpleNamespace(content_type="application/pdf", content_md5=self.md5)
        return SimpleNamespace(size=self.size, etag='"x"', last_modified=None, content_settings=cs)

    def download_blob(self):
        self.downloads += 1
        if self.read_error:
            raise self.read_error
        return SimpleNamespace(readall=lambda: self.data)


class FakeContainer:
    def __init__(self, blobs):
        self.blobs = blobs

    def get_blob_client(self, name):
        if name not in self.blobs:
            return FakeMissing()
        return self.blobs[name]


class FakeMissing:
    def get_blob_properties(self):
        raise ResourceNotFoundError("missing")

    def download_blob(self):
        raise ResourceNotFoundError("missing")


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    get_settings.cache_clear()
    s = BlobStorage(get_settings())
    get_settings.cache_clear()
    yield s
    s.close()


def use(store, blobs):
    store._c = FakeContainer(blobs)


def test_properties_without_download(store):
    b = FakeBlob(b"%PDF-abc")
    use(store, {"a/b.pdf": b})
    p = store.get_properties("a/b.pdf")
    assert (p.size, p.content_type, p.etag) == (8, "application/pdf", '"x"')
    assert b.downloads == 0


def test_properties_missing_is_not_found(store):
    use(store, {})
    with pytest.raises(NotFound):
        store.get_properties("nope.pdf")


def test_download_returns_bytes_and_verified_size(store):
    use(store, {"a.bin": FakeBlob(b"hello")})
    data, props = store.download_bytes("a.bin")
    assert data == b"hello" and props.size == 5


def test_download_checks_md5_when_present(store):
    use(store, {"a.bin": FakeBlob(b"hello", md5=hashlib.md5(b"hello").digest())})  # noqa: S324
    assert store.download_bytes("a.bin")[0] == b"hello"
    use(store, {"a.bin": FakeBlob(b"hellp", size=5, md5=hashlib.md5(b"hello").digest())})  # noqa: S324
    with pytest.raises(UpstreamError) as exc:
        store.download_bytes("a.bin")
    assert "integrity" in exc.value.message


def test_download_incomplete_is_an_error(store):
    use(store, {"a.bin": FakeBlob(b"hel", size=5)})
    with pytest.raises(UpstreamError) as exc:
        store.download_bytes("a.bin")
    assert "incomplete" in exc.value.message


def test_size_cap_checked_before_download(store):
    b = FakeBlob(b"x" * 10, size=10)
    use(store, {"big.bin": b})
    store._max = 5
    with pytest.raises(PayloadTooLarge):
        store.download_bytes("big.bin")
    assert b.downloads == 0


def test_authorisation_failure_is_generic(store):
    use(store, {"a.bin": FakeBlob(b"x", props_error=ClientAuthenticationError("secret detail"))})
    with pytest.raises(Exception) as exc:  # _map converts non-HTTP SDK errors on the read path
        store.download_bytes("a.bin")
    assert "secret detail" not in str(exc.value)
