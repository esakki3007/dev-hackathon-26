"""Single-blob extraction and blob properties. Read-only. No API key."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.api.dependencies import get_blobs, get_extraction_service
from app.api.jsonable import jsonable
from app.api.trace import traced
from app.core.security import validate_blob_name
from app.db.repository import BLOB_PATH_DOCUMENT_TYPES
from app.extraction.models import ExtractedDocument, ExtractionStatus, TechnicalError
from app.extraction.service import ExtractionService
from app.storage.blob_client import BlobStorage

router = APIRouter(tags=["extraction"])
BlobName = Annotated[str, Query(min_length=1, max_length=1024)]


def _doc_type_from_blob(name: str) -> str:
    parts = name.split("/")
    if len(parts) >= 3:
        return BLOB_PATH_DOCUMENT_TYPES.get(parts[1].lower(), "UNKNOWN")
    return "UNKNOWN"


@router.get("/extract/blob/properties")
@traced
def blob_properties(
    name: BlobName, blobs: Annotated[BlobStorage, Depends(get_blobs)]
) -> dict[str, Any]:
    validate_blob_name(name)
    p = blobs.get_properties(name)
    return jsonable(
        {
            "name": p.name,
            "size": p.size,
            "content_type": p.content_type,
            "etag": p.etag,
            "last_modified": p.last_modified,
            "content_md5_present": p.content_md5 is not None,
        }
    )


@router.get("/extract/blob", response_model=ExtractedDocument)
@traced
def extract_blob(
    name: BlobName,
    blobs: Annotated[BlobStorage, Depends(get_blobs)],
    service: Annotated[ExtractionService, Depends(get_extraction_service)],
) -> ExtractedDocument:
    validate_blob_name(name)
    data, props = blobs.download_bytes(name)
    doc = service.extract(
        data,
        PurePosixPath(name).name,
        document_type=_doc_type_from_blob(name),
        blob_name=name,
        content_type=props.content_type,
    )
    if doc.extraction_status == ExtractionStatus.FAILED and not doc.errors:
        doc = doc.model_copy(
            update={
                "errors": [TechnicalError(code="EXTRACTION_FAILED", message="Extraction failed")]
            }
        )
    return doc
