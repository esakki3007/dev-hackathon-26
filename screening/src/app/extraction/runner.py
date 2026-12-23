"""Case extraction run: documents from SQL, bytes from Blob, extraction, normalization.

Failures are isolated per document. A blob that is missing, too large or unreadable is
recorded as a technical error on that document, and the run continues with the others."""

from __future__ import annotations

import threading
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import PurePosixPath

from app.core.exceptions import AppError, InvalidRequest, NotFound
from app.core.security import validate_blob_name
from app.db.repository import CaseRepository
from app.extraction.models import (
    ExtractedDocument,
    ExtractionRun,
    ExtractionStatus,
    TechnicalError,
)
from app.extraction.service import ExtractionService
from app.storage.blob_client import BlobStorage

MAX_DOCUMENTS_PER_RUN = 50


class RunCache:
    """Bounded in-process store of extraction runs. Not persisted; not written to SQL."""

    def __init__(self, max_size: int):
        self._max = max_size
        self._runs: OrderedDict[str, ExtractionRun] = OrderedDict()
        self._lock = threading.Lock()

    def put(self, run: ExtractionRun) -> None:
        with self._lock:
            self._runs[run.extraction_id] = run
            self._runs.move_to_end(run.extraction_id)
            while len(self._runs) > self._max:
                self._runs.popitem(last=False)

    def get(self, extraction_id: str) -> ExtractionRun | None:
        with self._lock:
            return self._runs.get(extraction_id)

    def latest_for(self, case_id: str) -> ExtractionRun | None:
        with self._lock:
            for run in reversed(self._runs.values()):
                if run.case_id == case_id:
                    return run
        return None


def _failed(
    document_type: str, file_name: str, blob_name: str | None, code: str, message: str
) -> ExtractedDocument:
    return ExtractedDocument(
        document_type=document_type,
        file_name=file_name,
        blob_name=blob_name,
        extraction_status=ExtractionStatus.FAILED,
        errors=[TechnicalError(code=code, message=message)],
    )


def run_case(
    case_id: str,
    *,
    repo: CaseRepository,
    blobs: BlobStorage,
    service: ExtractionService,
) -> ExtractionRun:
    if repo.get_case(case_id) is None:
        raise NotFound("Case not found")
    rows = repo.list_case_documents(case_id, limit=MAX_DOCUMENTS_PER_RUN + 1)
    if len(rows) > MAX_DOCUMENTS_PER_RUN:
        raise InvalidRequest(f"Case has more than {MAX_DOCUMENTS_PER_RUN} documents")

    docs: list[ExtractedDocument] = []
    for row in rows:
        doc_type = row["document_type"] or "UNKNOWN"
        blob = row["blob_name"]
        doc_id = None if row["document_id"] is None else str(row["document_id"])
        if not blob:
            docs.append(
                _failed(
                    doc_type,
                    f"document-{doc_id or 'unknown'}",
                    None,
                    "DOCUMENT_BLOB_MISSING",
                    "Document row has no blob path",
                )
            )
            continue
        file_name = PurePosixPath(blob).name or "unnamed"
        try:
            validate_blob_name(blob)
        except InvalidRequest:
            docs.append(
                _failed(
                    doc_type, file_name, blob, "BLOB_NAME_INVALID", "Blob path failed validation"
                )
            )
            continue
        try:
            data, props = blobs.download_bytes(blob)
        except AppError as e:
            code = {
                "not_found": "BLOB_NOT_FOUND",
                "payload_too_large": "BLOB_TOO_LARGE",
                "upstream_error": "BLOB_DOWNLOAD_FAILED",
                "upstream_unavailable": "BLOB_UNAVAILABLE",
                "upstream_timeout": "BLOB_TIMEOUT",
            }.get(e.code, "BLOB_DOWNLOAD_FAILED")
            docs.append(_failed(doc_type, file_name, blob, code, e.message))
            continue
        doc = service.extract(
            data,
            file_name,
            document_type=doc_type,
            blob_name=blob,
            content_type=props.content_type,
            document_id=doc_id,
        )
        docs.append(doc)

    case = service.build_case(case_id, docs)
    return ExtractionRun(
        extraction_id=uuid.uuid4().hex,
        case_id=case_id,
        created_at=datetime.now(UTC).isoformat(),
        case=case,
    )
