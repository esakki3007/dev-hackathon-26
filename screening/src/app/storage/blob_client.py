import hashlib
import hmac
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime

from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ResourceNotFoundError,
    ServiceRequestError,
)
from azure.storage.blob import BlobServiceClient

from app.core.config import Settings
from app.core.exceptions import (
    NotFound,
    PayloadTooLarge,
    UpstreamError,
    UpstreamTimeout,
    UpstreamUnavailable,
)

log = logging.getLogger(__name__)


@dataclass
class BlobStream:
    chunks: Iterator[bytes]
    size: int
    content_type: str


def _map(e: Exception) -> Exception:
    if isinstance(e, ResourceNotFoundError):
        return NotFound("Blob or container not found")
    status = getattr(e, "status_code", None)
    if isinstance(e, ClientAuthenticationError) or status in (401, 403):
        return UpstreamError("Storage authorization failed")
    if status in (429, 503):
        return UpstreamUnavailable("Storage throttled or unavailable")
    if isinstance(e, ServiceRequestError):
        return UpstreamTimeout("Storage request timed out or network failed")
    return UpstreamError("Storage request failed")


class BlobStorage:
    def __init__(self, s: Settings):
        if not s.storage_container:
            raise ValueError("AZURE_STORAGE_CONTAINER is not set")
        opts = dict(retry_total=3, connection_timeout=10, read_timeout=s.request_timeout_seconds)
        if s.storage_connection_string:
            self._svc = BlobServiceClient.from_connection_string(
                s.storage_connection_string.get_secret_value(), **opts
            )
        else:  # account URL + Managed Identity / az login / environment credentials
            from azure.identity import DefaultAzureCredential  # noqa: PLC0415

            self._svc = BlobServiceClient(
                s.storage_account_url, credential=DefaultAzureCredential(), **opts
            )
        self._c = self._svc.get_container_client(s.storage_container)
        self._max = s.max_download_bytes

    def close(self) -> None:
        self._svc.close()

    def check_access(self) -> bool:
        try:
            self._c.get_container_properties()
            return True
        except (HttpResponseError, ServiceRequestError) as e:
            raise _map(e) from None

    def list_page(self, prefix: str | None, limit: int, token: str | None):
        try:
            pager = self._c.list_blobs(name_starts_with=prefix, results_per_page=limit).by_page(
                continuation_token=token or None
            )
            page = next(pager)
            items = [
                {
                    "name": b.name,
                    "size": b.size,
                    "content_type": b.content_settings.content_type,
                    "last_modified": b.last_modified,
                }
                for b in page
            ]
            return items, pager.continuation_token or None
        except StopIteration:
            return [], None
        except (HttpResponseError, ServiceRequestError) as e:
            raise _map(e) from None

    def search(self, q: str, limit: int):
        """Name-substring search (Blob Storage has no content search). Bounded scan."""
        q, out, token = q.lower(), [], None
        for _ in range(20):
            items, token = self.list_page(None, 5000, token)
            out += [i for i in items if q in i["name"].lower()]
            if len(out) >= limit or not token:
                break
        return out[:limit]

    def open_stream(self, name: str) -> BlobStream:
        try:
            d = self._c.get_blob_client(name).download_blob()
        except (HttpResponseError, ServiceRequestError) as e:
            raise _map(e) from None
        if d.size > self._max:
            raise PayloadTooLarge("Blob exceeds the configured download limit")
        ctype = d.properties.content_settings.content_type or "application/octet-stream"

        def gen():
            try:
                yield from d.chunks()
            except Exception:
                log.error("Blob stream aborted")
                raise

        return BlobStream(gen(), d.size, ctype)

    def get_properties(self, name: str) -> "BlobProperties":
        """Metadata only; the blob content is not downloaded."""
        try:
            p = self._c.get_blob_client(name).get_blob_properties()
        except (HttpResponseError, ServiceRequestError) as e:
            raise _map(e) from None
        return _to_properties(name, p)

    def download_bytes(self, name: str) -> tuple[bytes, "BlobProperties"]:
        """Download a whole blob and verify completeness.

        The byte count must equal the size Azure reports. When Azure stores a Content-MD5 for
        the blob, the MD5 of the downloaded bytes must match it. Any mismatch is an error, not
        a partial result. Size is capped by MAX_DOWNLOAD_BYTES before any bytes are read."""
        props = self.get_properties(name)
        if props.size is not None and props.size > self._max:
            raise PayloadTooLarge("Blob exceeds the configured download limit")
        try:
            d = self._c.get_blob_client(name).download_blob()
            data = d.readall()
        except (HttpResponseError, ServiceRequestError) as e:
            raise _map(e) from None
        if props.size is not None and len(data) != props.size:
            log.error("Blob download incomplete")
            raise UpstreamError("Storage download incomplete")
        if props.content_md5 is not None and not hmac.compare_digest(
            hashlib.md5(data, usedforsecurity=False).digest(), props.content_md5
        ):
            log.error("Blob checksum mismatch")
            raise UpstreamError("Storage download integrity check failed")
        return data, props

    def upload_json(self, name: str, data: bytes) -> None:
        """Write one output document (BuildOutput JSON). Overwrites a previous copy of the
        same run, so a retried run never leaves two versions."""
        from azure.storage.blob import ContentSettings  # noqa: PLC0415

        try:
            self._c.get_blob_client(name).upload_blob(
                data,
                overwrite=True,
                content_settings=ContentSettings(content_type="application/json"),
            )
        except (HttpResponseError, ServiceRequestError) as e:
            raise _map(e) from None

    def download_json(self, name: str) -> bytes:
        data, _ = self.download_bytes(name)
        return data


@dataclass(frozen=True)
class BlobProperties:
    name: str
    size: int | None
    content_type: str | None
    etag: str | None
    last_modified: datetime | None
    content_md5: bytes | None


def _to_properties(name: str, p) -> BlobProperties:
    cs = getattr(p, "content_settings", None)
    return BlobProperties(
        name=name,
        size=getattr(p, "size", None),
        content_type=getattr(cs, "content_type", None),
        etag=getattr(p, "etag", None),
        last_modified=getattr(p, "last_modified", None),
        content_md5=getattr(cs, "content_md5", None),
    )
