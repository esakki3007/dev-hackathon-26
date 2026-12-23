from typing import Annotated

from fastapi import APIRouter, Depends, Response

from app.api.dependencies import get_blobs, get_sql
from app.api.trace import traced
from app.db.connection import SqlDatabase
from app.schemas import Health
from app.storage.blob_client import BlobStorage

router = APIRouter(tags=["health"])


@router.get("/health")
@traced
def health() -> dict:
    """Liveness. No authentication and no dependency calls."""
    return {"status": "ok"}


@router.get("/ready", response_model=Health)
@traced
def ready(
    response: Response,
    sql: Annotated[SqlDatabase, Depends(get_sql)],
    blobs: Annotated[BlobStorage, Depends(get_blobs)],
) -> Health:
    """Readiness: checks SQL and Blob Storage. 503 if either fails (no internals leaked)."""
    out = {}
    for name, fn in (("sql", sql.ping), ("blob", blobs.check_access)):
        try:
            out[name] = "ok" if fn() else "fail"
        except Exception:  # noqa: BLE001
            out[name] = "unavailable"
    if out["sql"] != "ok" or out["blob"] != "ok":
        response.status_code = 503
    return Health(**out)
