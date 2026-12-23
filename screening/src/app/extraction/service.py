"""Extraction service: format detection, dispatch, isolation of failures, and case assembly.

One unreadable document never fails the whole case: it becomes an ExtractedDocument with
status FAILED or UNSUPPORTED and a technical error. Exception text is logged server-side but
is not returned to the caller."""

from __future__ import annotations

import io
import logging
import re
import zipfile
from collections.abc import Callable
from pathlib import PurePosixPath

from app.extraction import normalize
from app.extraction.base import DEFAULT_LIMITS, ExtractionLimits, sha256_hex
from app.extraction.docx import extract_docx
from app.extraction.html import extract_html
from app.extraction.models import (
    DocumentContent,
    ExtractedDocument,
    ExtractionStatus,
    NormalizedCase,
    TechnicalCheck,
    TechnicalError,
)
from app.extraction.pdf import extract_pdf
from app.extraction.pptx import extract_pptx
from app.extraction.xlsx import extract_xlsx

log = logging.getLogger(__name__)

EXTRACTORS: dict[str, Callable[..., DocumentContent]] = {
    "pdf": extract_pdf,
    "docx": extract_docx,
    "xlsx": extract_xlsx,
    "pptx": extract_pptx,
    "html": extract_html,
}
EXTENSIONS = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
    ".html": "html",
    ".htm": "html",
}
_GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def sniff_format(data: bytes) -> str | None:
    """Detect the format from the file signature, not from the file name."""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except zipfile.BadZipFile:
            return None
        if any(n.startswith("word/") for n in names):
            return "docx"
        if any(n.startswith("xl/") for n in names):
            return "xlsx"
        if any(n.startswith("ppt/") for n in names):
            return "pptx"
        return None
    head = data[:512].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return "html"
    return None


class ExtractionService:
    def __init__(self, limits: ExtractionLimits = DEFAULT_LIMITS):
        self.limits = limits

    def extract(
        self,
        data: bytes,
        file_name: str,
        *,
        document_type: str,
        blob_name: str | None = None,
        content_type: str | None = None,
        document_id: str | None = None,
    ) -> ExtractedDocument:
        base = dict(
            document_type=document_type,
            file_name=file_name,
            blob_name=blob_name,
            document_id=document_id,
            content_type=content_type,
            size_bytes=len(data),
            sha256=sha256_hex(data),
        )
        if data[:8] == _OLE_MAGIC:
            return ExtractedDocument(
                **base,
                extraction_status=ExtractionStatus.UNSUPPORTED,
                errors=[
                    TechnicalError(
                        code="LEGACY_OFFICE_FORMAT_UNSUPPORTED",
                        message="Legacy binary Office files are not supported; save as OOXML",
                    )
                ],
            )
        fmt = sniff_format(data)
        if fmt is None:
            return ExtractedDocument(
                **base,
                extraction_status=ExtractionStatus.UNSUPPORTED,
                errors=[
                    TechnicalError(code="UNSUPPORTED_FORMAT", message="Unrecognised file type")
                ],
            )
        ext_fmt = EXTENSIONS.get(PurePosixPath(file_name).suffix.lower())
        if ext_fmt is not None and ext_fmt != fmt:
            return ExtractedDocument(
                **base,
                extraction_status=ExtractionStatus.FAILED,
                errors=[
                    TechnicalError(
                        code="FORMAT_MISMATCH",
                        message=f"File name suggests {ext_fmt} but the content is {fmt}",
                    )
                ],
            )
        try:
            content = EXTRACTORS[fmt](data, file_name, self.limits)
        except Exception:  # isolation boundary: one document must not fail the case
            log.exception("Extractor failed for format %s", fmt)
            return ExtractedDocument(
                **base,
                extraction_status=ExtractionStatus.FAILED,
                errors=[TechnicalError(code="EXTRACTION_ERROR", message="Extraction failed")],
            )
        doc = ExtractedDocument(
            **base,
            extraction_status=content.status,
            content=content,
            errors=[],
        )
        return normalize.normalize_document(doc, document_type, case_id="")

    def build_case(
        self,
        case_id: str,
        documents: list[ExtractedDocument],
        *,
        blob_errors: list[TechnicalError] | None = None,
    ) -> NormalizedCase:
        docs = [normalize.normalize_document(d, d.document_type, case_id) for d in documents]
        checks: list[TechnicalCheck] = []
        missing = []
        review: list[str] = []
        extraction_errors: list[TechnicalError] = list(blob_errors or [])
        fields_by_doc: dict[str, list] = {}

        for i, d in enumerate(docs):
            fields = d.content.fields if d.content else []
            fields_by_doc[f"{i}:{d.document_type}"] = fields
            extraction_errors.extend(d.errors)
            if d.content:
                extraction_errors.extend(d.content.errors)
            checks.extend(_document_checks(d, case_id))
            if d.extraction_status in (ExtractionStatus.COMPLETED, ExtractionStatus.PARTIAL):
                # Missing evidence is only claimed for a document that was actually read.
                missing.extend(normalize.missing_evidence(d.document_type, fields))
            for f in fields:
                if f.status.value != "EXTRACTED":
                    review.append(f"{d.document_type}: {f.field_name} is {f.status.value}")
            if d.extraction_status != ExtractionStatus.COMPLETED:
                review.append(f"{d.document_type}: document status {d.extraction_status.value}")

        checks.extend(_case_checks(case_id, docs))
        conflicts = normalize.conflicts(fields_by_doc)
        review.extend(f"conflict on {c.field_name}" for c in conflicts)
        return NormalizedCase(
            case_id=case_id,
            documents=docs,
            extraction_errors=extraction_errors,
            missing_evidence=missing,
            conflicts=conflicts,
            technical_checks=checks,
            review_required=review,
        )


def _document_checks(d: ExtractedDocument, case_id: str) -> list[TechnicalCheck]:
    name = d.file_name
    out = [
        TechnicalCheck(
            name="FORMAT_SUPPORTED",
            status="PASS" if d.extraction_status != ExtractionStatus.UNSUPPORTED else "FAIL",
            document=name,
        ),
        TechnicalCheck(
            name="READABLE",
            status=(
                "FAIL"
                if d.extraction_status in (ExtractionStatus.FAILED, ExtractionStatus.UNSUPPORTED)
                else "PASS"
            ),
            document=name,
        ),
        TechnicalCheck(
            name="EXTRACTION_COMPLETED",
            status={
                ExtractionStatus.COMPLETED: "PASS",
                ExtractionStatus.PARTIAL: "WARN",
                ExtractionStatus.NEEDS_OCR: "WARN",
            }.get(d.extraction_status, "FAIL"),
            detail=d.extraction_status.value,
            document=name,
        ),
    ]
    if d.size_bytes is not None and d.sha256:
        out.append(
            TechnicalCheck(
                name="BYTES_RECEIVED", status="PASS", detail=str(d.size_bytes), document=name
            )
        )
    required = normalize.IDENTIFIERS_BY_TYPE.get(d.document_type or "")
    if required and d.content is not None:
        found = {f.field_name for f in d.content.fields if f.value}
        absent = [r for r in required if r not in found]
        out.append(
            TechnicalCheck(
                name="REQUIRED_IDENTIFIERS_PRESENT",
                status="PASS" if not absent else "WARN",
                detail=("absent: " + ", ".join(absent)) if absent else None,
                document=name,
            )
        )
    if d.content is not None:
        untraceable = [
            f.field_name
            for f in d.content.fields
            if not f.source.document
            or (
                f.source.page is None
                and f.source.sheet is None
                and f.source.slide is None
                and f.source.section is None
                and f.source.cell is None
            )
        ]
        out.append(
            TechnicalCheck(
                name="FIELDS_TRACEABLE",
                status="PASS" if not untraceable else "FAIL",
                detail=None if not untraceable else ", ".join(untraceable[:20]),
                document=name,
            )
        )
    return out


def _case_checks(case_id: str, docs: list[ExtractedDocument]) -> list[TechnicalCheck]:
    out: list[TechnicalCheck] = []
    by_hash: dict[str, list[ExtractedDocument]] = {}
    for d in docs:
        if d.sha256:
            by_hash.setdefault(d.sha256, []).append(d)
    for group in by_hash.values():
        if len(group) > 1:
            names = ", ".join(sorted(f"{g.document_type}:{g.file_name}" for g in group))
            out.append(
                TechnicalCheck(
                    name="DUPLICATE_CONTENT",
                    status="WARN",
                    detail=f"identical bytes under different document types ({names})",
                )
            )
            break
    for d in docs:
        if not d.blob_name:
            continue
        prefix = d.blob_name.split("/")[0]
        if _GUID_RE.match(case_id):
            ok = prefix.lower() == case_id.lower()
            out.append(
                TechnicalCheck(
                    name="CASE_DOCUMENT_LINK",
                    status="PASS" if ok else "FAIL",
                    detail=None if ok else "blob folder does not match case key",
                    document=d.file_name,
                )
            )
        else:
            out.append(
                TechnicalCheck(
                    name="CASE_DOCUMENT_LINK",
                    status="WARN",
                    detail="blob folder cannot be verified against a non-GUID case key",
                    document=d.file_name,
                )
            )
    return out
