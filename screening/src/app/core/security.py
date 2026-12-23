import hmac
import re
import time
from collections import defaultdict, deque

from fastapi import Request

from app.core.config import Settings
from app.core.exceptions import InvalidRequest, RateLimited, Unauthorized

_BLOB_RE = re.compile(r"^[\w\-. /()@+=,]+$")


def check_api_key(settings: Settings, provided: str | None) -> None:
    expected = settings.app_api_key.get_secret_value() if settings.app_api_key else None
    if not expected:
        if settings.is_production:
            raise Unauthorized("API key not configured")
        return
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise Unauthorized("Invalid or missing API key")


def validate_blob_name(name: str) -> str:
    if not name or len(name) > 1024 or not _BLOB_RE.fullmatch(name):
        raise InvalidRequest("Invalid blob name")
    parts = name.split("/")
    if name.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise InvalidRequest("Invalid blob name")
    return name


class RateLimiter:
    """Per-client sliding window, in-process. Use a shared store if scaled to many replicas."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, request: Request) -> None:
        key = request.client.host if request.client else "unknown"
        now = time.monotonic()
        q = self._hits[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_minute:
            raise RateLimited("Rate limit exceeded")
        q.append(now)
