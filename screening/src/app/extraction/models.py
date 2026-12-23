"""Extraction output contract.

These models describe what was READ from a source document and where it was read from.
They deliberately contain no business-rule, outcome, decision or update fields: those belong
to the separately maintained validation components that consume this output.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class ExtractionStatus(StrEnum):
    COMPLETED = "COMPLETED"  # every unit (page, sheet, slide, ...) was read
    PARTIAL = "PARTIAL"  # some units read, others not readable or skipped by a limit
    NEEDS_OCR = "NEEDS_OCR"  # no text layer; content only available after OCR (not implemented)
    FAILED = "FAILED"  # the document could not be read at all
    UNSUPPORTED = "UNSUPPORTED"  # the file type is not supported


class FieldStatus(StrEnum):
    EXTRACTED = "EXTRACTED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"  # ambiguous or unverifiable; a person must confirm
    MISSING = "MISSING"  # expected evidence was not present in the source


class ExtractionMethod(StrEnum):
    PDF_TEXT = "PDF_TEXT"
    PDF_TABLE = "PDF_TABLE"
    DOCX_PARAGRAPH = "DOCX_PARAGRAPH"
    DOCX_TABLE = "DOCX_TABLE"
    DOCX_HEADER_FOOTER = "DOCX_HEADER_FOOTER"
    XLSX_CELL = "XLSX_CELL"
    PPTX_TEXT = "PPTX_TEXT"
    PPTX_TABLE = "PPTX_TABLE"
    PPTX_NOTES = "PPTX_NOTES"
    HTML_TEXT = "HTML_TEXT"
    HTML_TABLE = "HTML_TABLE"
    IMAGE_METADATA = "IMAGE_METADATA"
    MANUAL_TRANSCRIPTION = "MANUAL_TRANSCRIPTION"


class SourceLocation(BaseModel):
    """Where a value or block was read. Only the parts relevant to the format are set."""

    document: str
    page: int | None = None
    sheet: str | None = None
    cell: str | None = None  # Excel coordinate, e.g. "B12"
    slide: int | None = None
    section: str | None = None  # heading path for DOCX / HTML
    shape: str | None = None
    table: int | None = None  # zero-based index of the table within its unit
    row: int | None = None  # zero-based row index within the table or sheet
    col: int | None = None  # zero-based column index
    bbox: tuple[float, float, float, float] | None = None  # PDF points (x0, y0, x1, y1)


class ContentBlock(BaseModel):
    kind: Literal["heading", "paragraph", "list_item", "notes", "header", "footer", "text"]
    text: str
    level: int | None = None
    source: SourceLocation
    method: ExtractionMethod


class ExtractedTable(BaseModel):
    source: SourceLocation
    headers: list[str] | None = None
    rows: list[list[str]] = Field(default_factory=list)
    method: ExtractionMethod


class ExtractedField(BaseModel):
    """A label/value pair read from a source. `value` is always a string (identifiers keep
    leading zeros); `value_type` is a hint for downstream parsing, not a conversion."""

    field_name: str  # canonical name when `mapped`, otherwise a slug of the raw label
    raw_label: str
    value: str | None
    value_type: Literal["string", "text", "identifier", "date", "mmdd", "number", "boolean"] = (
        "string"
    )
    source: SourceLocation
    method: ExtractionMethod
    status: FieldStatus = FieldStatus.EXTRACTED
    mapped: bool = False  # True when the raw label matched the field catalog
    note: str | None = None


class ExtractedCell(BaseModel):
    sheet: str
    coordinate: str
    row: int
    column: int
    raw_value: str | None  # stored value as text; identifiers keep leading zeros
    data_type: str | None  # openpyxl cell data type code: s, n, b, d, f, e, ...
    formula: str | None = None
    cached_value: str | None = None  # value Excel last calculated, if any
    number_format: str | None = None


class SheetInfo(BaseModel):
    name: str
    state: Literal["visible", "hidden", "veryHidden"]
    dimensions: str
    max_row: int
    max_column: int
    merged_ranges: list[str] = Field(default_factory=list)
    image_count: int = 0
    cell_count: int = 0  # non-empty cells emitted
    truncated: bool = False  # True when a configured cell limit stopped the read


class ExtractedImage(BaseModel):
    source: SourceLocation
    format: str | None
    size_bytes: int
    sha256: str
    width: int | None = None
    height: int | None = None
    anchor: str | None = None  # Excel anchor range or PDF bbox description
    status: Literal["EXTRACTED", "NEEDS_OCR", "UNREADABLE"] = "EXTRACTED"
    # Relative path inside the artifact store; the bytes are never returned by the API.
    media_name: str | None = None


class UnitStatus(BaseModel):
    """Per-unit outcome: a PDF page, DOCX section, XLSX sheet, PPTX slide, or HTML document."""

    kind: Literal["page", "sheet", "slide", "section", "document"]
    index: int | str
    status: Literal["COMPLETED", "NO_TEXT_NEEDS_OCR", "EMPTY", "FAILED", "SKIPPED"]
    text_items: int = 0
    tables: int = 0
    images: int = 0
    detail: str | None = None


class ExcludedContent(BaseModel):
    """Content left out of semantic extraction, reported rather than silently dropped."""

    source: SourceLocation
    reason: str  # e.g. "script", "style", "data_uri_image", "hidden_markup"
    mime_type: str | None = None
    size_bytes: int | None = None


class TechnicalError(BaseModel):
    code: str  # e.g. UNSUPPORTED_FORMAT, PDF_ENCRYPTED, PDF_PAGE_NO_TEXT, XLSX_SHEET_TRUNCATED
    message: str
    source: SourceLocation | None = None


class DocumentContent(BaseModel):
    """Everything read from one source file. Produced by the format extractors."""

    format: str
    status: ExtractionStatus
    metadata: dict[str, Any] = Field(default_factory=dict)
    units: list[UnitStatus] = Field(default_factory=list)
    blocks: list[ContentBlock] = Field(default_factory=list)
    tables: list[ExtractedTable] = Field(default_factory=list)
    fields: list[ExtractedField] = Field(default_factory=list)
    images: list[ExtractedImage] = Field(default_factory=list)
    sheets: list[SheetInfo] = Field(default_factory=list)
    cells: list[ExtractedCell] = Field(default_factory=list)
    excluded: list[ExcludedContent] = Field(default_factory=list)
    errors: list[TechnicalError] = Field(default_factory=list)


class ExtractedDocument(BaseModel):
    document_type: str
    file_name: str
    blob_name: str | None = None
    document_id: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    extraction_status: ExtractionStatus
    content: DocumentContent | None = None
    errors: list[TechnicalError] = Field(default_factory=list)


class MissingEvidence(BaseModel):
    document_type: str | None
    field_name: str
    reason: str


class EvidenceConflict(BaseModel):
    """Two or more sources state different values for the same field. Not resolved here."""

    field_name: str
    values: list[ExtractedField]
    status: FieldStatus = FieldStatus.REVIEW_REQUIRED


class TechnicalCheck(BaseModel):
    name: str
    status: Literal["PASS", "FAIL", "WARN", "SKIPPED"]
    detail: str | None = None
    document: str | None = None


class NormalizedCase(BaseModel):
    """Normalized, traceable source data for one case, ready for downstream validation."""

    case_id: str
    documents: list[ExtractedDocument] = Field(default_factory=list)
    extraction_errors: list[TechnicalError] = Field(default_factory=list)
    missing_evidence: list[MissingEvidence] = Field(default_factory=list)
    conflicts: list[EvidenceConflict] = Field(default_factory=list)
    technical_checks: list[TechnicalCheck] = Field(default_factory=list)
    review_required: list[str] = Field(default_factory=list)


class ExtractionRun(BaseModel):
    """Result of one extraction run for a case. Cached in memory; never written to SQL."""

    extraction_id: str
    case_id: str
    created_at: str  # ISO 8601, UTC
    case: NormalizedCase
