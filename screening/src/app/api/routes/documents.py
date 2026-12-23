from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from app.api.dependencies import get_blobs
from app.api.trace import traced
from app.core.security import validate_blob_name
from app.schemas import BlobInfo, BlobPage
from app.storage.blob_client import BlobStorage

router = APIRouter(tags=["documents"])
Blobs = Annotated[BlobStorage, Depends(get_blobs)]


@router.get("/blobs", response_model=BlobPage)
@traced
def list_blobs(
    blobs: Blobs,
    prefix: Annotated[str | None, Query(max_length=1024)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    token: Annotated[str | None, Query(max_length=2048)] = None,
) -> BlobPage:
    items, nxt = blobs.list_page(prefix, limit, token)
    return BlobPage(items=items, next_token=nxt)


@router.get("/blobs/search", response_model=list[BlobInfo])
@traced
def search_blobs(
    blobs: Blobs,
    q: Annotated[str, Query(min_length=1, max_length=256)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    return blobs.search(q, limit)


@router.get("/blobs/{name:path}")
@traced
def download(name: str, blobs: Blobs):
    validate_blob_name(name)
    s = blobs.open_stream(name)
    fname = quote(name.rsplit("/", 1)[-1])
    return StreamingResponse(
        s.chunks,
        media_type=s.content_type,
        headers={
            "Content-Length": str(s.size),
            "Content-Disposition": f"attachment; filename*=UTF-8''{fname}",
            "X-Content-Type-Options": "nosniff",
        },
    )
