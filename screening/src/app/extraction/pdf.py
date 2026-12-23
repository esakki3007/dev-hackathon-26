"""PDF extraction with pdfplumber (text) and pypdfium2 (images). PyMuPDF is not used (AGPL).

Every page is read from bytes. Words are grouped into visual lines by baseline, split into
cells at horizontal gaps, and joined with single spaces, so words are never glued together.
Grids (a header row, or three or more columns) become ExtractedTable entries. Two-column rows
without a header become label/value fields. Nothing is interpreted here: labels are not mapped,
no rules are applied, and every value stays as the text the document stores.
"""

from __future__ import annotations

import collections
import io
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import pdfplumber
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from app.extraction.base import DEFAULT_LIMITS, ExtractionLimits, image_metadata
from app.extraction.models import (
    ContentBlock,
    DocumentContent,
    ExtractedField,
    ExtractedImage,
    ExtractedTable,
    ExtractionMethod,
    ExtractionStatus,
    SourceLocation,
    TechnicalError,
    UnitStatus,
)

FORMAT = "PDF"
ROW_TOLERANCE = 3.0  # points between baselines that still belong to one visual line
COLUMN_GAP = 9.0  # horizontal gap that starts a new cell; word gaps stay far below this
WRAP_FACTOR = 1.5  # largest baseline step, in font sizes, for a wrapped line
ALIGN_TOLERANCE = 4.0  # points within which a wrapped line lines up with its cell
PAGE_EDGE = 72.0  # top and bottom bands, in points, where repeated lines are page furniture

DATE_RE = re.compile(r"\d{2}/\d{2}/\d{4}")
MMDD_RE = re.compile(r"\d{2}/\d{2}")
BOOL_RE = re.compile(r"yes|no", re.IGNORECASE)
DIGIT_RE = re.compile(r"\d")
NON_SLUG_RE = re.compile(r"[^a-z0-9]+")

BBox = tuple[float, float, float, float]

logging.getLogger("pdfminer").setLevel(logging.ERROR)  # pdfminer is noisy on odd fonts


@dataclass
class _Segment:
    """Words on one visual line that sit closer than COLUMN_GAP to each other."""

    text: str
    bbox: BBox
    size: float
    bold: bool


@dataclass
class _Line:
    segments: list[_Segment]
    baseline: float
    furniture: str | None = None  # "header" or "footer" for lines repeated in a page band

    @property
    def size(self) -> float:
        return max(seg.size for seg in self.segments)

    @property
    def bbox(self) -> BBox:
        return _union([seg.bbox for seg in self.segments])

    @property
    def text(self) -> str:
        return " ".join(seg.text for seg in self.segments)


@dataclass
class _TextGroup:
    """One or more consecutive single-cell lines that form one ContentBlock."""

    lines: list[_Line]
    kind: str  # "heading", "paragraph", "header" or "footer"


@dataclass
class _Rows:
    """Consecutive multi-cell lines. Each entry is one logical row (wrapped lines grouped)."""

    rows: list[list[_Line]]


@dataclass
class _Cell:
    parts: list[str] = field(default_factory=list)
    bbox: BBox | None = None
    lines: int = 0

    @property
    def text(self) -> str:
        return " ".join(self.parts)


@dataclass
class _PageRead:
    number: int
    lines: list[_Line] = field(default_factory=list)
    height: float = 0.0
    error: str | None = None


def extract_pdf(
    data: bytes, document: str, limits: ExtractionLimits = DEFAULT_LIMITS
) -> DocumentContent:
    """Read a PDF from bytes. Never raises: damaged or encrypted input returns FAILED."""
    if not data.startswith(b"%PDF"):
        return _failed(document, "PDF_CORRUPT", "PDF could not be opened: no %PDF header")
    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as exc:  # pdfminer raises several exception types for damaged input
        name = type(exc).__name__
        if any(w in f"{name} {exc}" for w in ("Password", "Encrypt")):
            return _encrypted(document)
        return _failed(document, "PDF_CORRUPT", f"PDF could not be opened: {name}")
    try:
        if getattr(pdf.doc, "encryption", None):
            return _encrypted(document)
        return _extract_open(pdf, data, document, limits)
    except Exception as exc:  # any unexpected failure must still come back as FAILED
        return _failed(document, "PDF_CORRUPT", f"PDF could not be read: {type(exc).__name__}")
    finally:
        pdf.close()


def _encrypted(document: str) -> DocumentContent:
    return _failed(
        document,
        "PDF_ENCRYPTED",
        "PDF is encrypted; no content was read",
        metadata={"encrypted": True},
    )


def _extract_open(
    pdf: pdfplumber.PDF, data: bytes, document: str, limits: ExtractionLimits
) -> DocumentContent:
    total = len(pdf.pages)
    if total == 0:
        return _failed(document, "PDF_CORRUPT", "PDF contains no pages")

    read_count = min(total, limits.max_pdf_pages)
    errors: list[TechnicalError] = []
    truncated = read_count < total
    if truncated:
        errors.append(
            TechnicalError(
                code="PDF_PAGES_TRUNCATED",
                message=(
                    f"read the first {read_count} of {total} pages "
                    f"(max_pdf_pages={limits.max_pdf_pages})"
                ),
                source=SourceLocation(document=document),
            )
        )

    reads = [_read_page(pdf, number) for number in range(1, read_count + 1)]
    for page_read in reads:
        if page_read.error is not None:
            errors.append(
                TechnicalError(
                    code="PDF_PAGE_FAILED",
                    message=f"page {page_read.number} could not be read: {page_read.error}",
                    source=SourceLocation(document=document, page=page_read.number),
                )
            )
    _mark_repeated_furniture(reads)
    body_size = _body_size(reads)

    units: list[UnitStatus] = []
    blocks: list[ContentBlock] = []
    tables: list[ExtractedTable] = []
    fields: list[ExtractedField] = []
    images: list[ExtractedImage] = []
    flags = {"images": False, "text": False}

    for page_read in reads:
        number = page_read.number
        if page_read.error is not None:
            units.append(
                UnitStatus(kind="page", index=number, status="FAILED", detail=page_read.error)
            )
            continue

        page_blocks, page_tables, page_fields = _page_content(
            page_read, body_size, document, len(tables)
        )
        room = limits.max_text_items - len(blocks)
        if len(page_blocks) > room:
            page_blocks = page_blocks[: max(room, 0)]
            flags["text"] = True
        blocks.extend(page_blocks)
        tables.extend(page_tables)
        fields.extend(page_fields)

        page_images = _page_images(data, number, document, limits, len(images), flags, errors)
        images.extend(page_images)

        units.append(_page_unit(page_read, page_blocks, page_tables, page_images, document, errors))

    for number in range(read_count + 1, total + 1):
        units.append(
            UnitStatus(
                kind="page",
                index=number,
                status="SKIPPED",
                detail=f"not read: max_pdf_pages={limits.max_pdf_pages}",
            )
        )

    if flags["text"]:
        errors.append(
            TechnicalError(
                code="PDF_TEXT_ITEMS_TRUNCATED",
                message=f"text blocks stopped at max_text_items={limits.max_text_items}",
                source=SourceLocation(document=document),
            )
        )

    partial = truncated or flags["text"] or flags["images"]
    return DocumentContent(
        format=FORMAT,
        status=_overall_status(units, partial),
        metadata=_document_metadata(pdf, total, read_count),
        units=units,
        blocks=blocks,
        tables=tables,
        fields=fields,
        images=images,
        errors=errors,
    )


def _read_page(pdf: pdfplumber.PDF, number: int) -> _PageRead:
    try:
        page = pdf.pages[number - 1]
        return _PageRead(number=number, lines=_page_lines(page), height=float(page.height))
    except Exception as exc:  # one damaged page must not stop the other pages
        return _PageRead(number=number, error=type(exc).__name__)


_Word = tuple[float, float, float, float, str, float, bool]


def _page_lines(page: Any) -> list[_Line]:
    words: list[_Word] = [
        (
            float(w["x0"]),
            float(w["top"]),
            float(w["x1"]),
            float(w["bottom"]),
            w["text"],
            float(w.get("size") or 0.0),
            "bold" in str(w.get("fontname", "")).lower(),
        )
        for w in page.extract_words(
            extra_attrs=["size", "fontname"], keep_blank_chars=False, use_text_flow=False
        )
        if w["text"].strip()
    ]
    words.sort(key=lambda w: (w[3], w[0]))
    groups: list[list[_Word]] = []
    for word in words:
        if groups and abs(word[3] - groups[-1][0][3]) <= ROW_TOLERANCE:
            groups[-1].append(word)
        else:
            groups.append([word])

    lines: list[_Line] = []
    for group in groups:
        group.sort(key=lambda w: w[0])
        word_runs: list[list[_Word]] = []
        for word in group:
            if word_runs and word[0] - word_runs[-1][-1][2] <= COLUMN_GAP:
                word_runs[-1].append(word)
            else:
                word_runs.append([word])
        segments = [
            _Segment(
                text=" ".join(w[4] for w in run),
                bbox=_union([(w[0], w[1], w[2], w[3]) for w in run]),
                size=max(w[5] for w in run),
                bold=all(w[6] for w in run),
            )
            for run in word_runs
        ]
        baseline = sum(w[3] for w in group) / len(group)
        lines.append(_Line(segments=segments, baseline=baseline))
    return lines


def _mark_repeated_furniture(reads: list[_PageRead]) -> None:
    """Lines in the top or bottom band that repeat on two or more pages are headers/footers."""
    pages_with: collections.Counter[tuple[str, int]] = collections.Counter()
    for page_read in reads:
        if page_read.error is not None:
            continue
        keys = {
            (_normalise(line.text), round(line.baseline))
            for line in page_read.lines
            if _band(line, page_read.height) is not None
        }
        pages_with.update(keys)
    for page_read in reads:
        if page_read.error is not None:
            continue
        for line in page_read.lines:
            band = _band(line, page_read.height)
            if band is not None and pages_with[(_normalise(line.text), round(line.baseline))] > 1:
                line.furniture = band


def _band(line: _Line, height: float) -> str | None:
    bbox = _union([seg.bbox for seg in line.segments])
    if bbox[3] <= PAGE_EDGE:
        return "header"
    if bbox[1] >= height - PAGE_EDGE:
        return "footer"
    return None


def _normalise(text: str) -> str:
    """Digits are masked so that 'Page 1' and 'Page 2' count as the same repeated line."""
    return DIGIT_RE.sub("#", text).strip()


def _body_size(reads: list[_PageRead]) -> float:
    weights: collections.Counter[float] = collections.Counter()
    for page_read in reads:
        for line in page_read.lines:
            for seg in line.segments:
                weights[round(seg.size, 1)] += len(seg.text)
    if not weights:
        return 0.0
    return weights.most_common(1)[0][0]


def _page_content(
    page_read: _PageRead, body_size: float, document: str, table_base: int
) -> tuple[list[ContentBlock], list[ExtractedTable], list[ExtractedField]]:
    blocks: list[ContentBlock] = []
    tables: list[ExtractedTable] = []
    fields: list[ExtractedField] = []
    number = page_read.number
    for item in _group_items(page_read.lines, body_size):
        if isinstance(item, _TextGroup):
            blocks.append(_text_block(item, body_size, document, number))
            continue
        table_index = table_base + len(tables)
        row_blocks, table, row_fields = _rows_content(item.rows, number, table_index, document)
        blocks.extend(row_blocks)
        if table is not None:
            tables.append(table)
        fields.extend(row_fields)
    return blocks, tables, fields


def _group_items(lines: list[_Line], body_size: float) -> list[_TextGroup | _Rows]:
    """Page furniture is emitted in place but does not end an open table, so a table that
    runs under a repeated footer stays one table."""
    items: list[_TextGroup | _Rows] = []
    last: _TextGroup | _Rows | None = None  # last content item, ignoring furniture
    for line in lines:
        if line.furniture is not None:
            items.append(_TextGroup(lines=[line], kind=line.furniture))
            continue
        if isinstance(last, _Rows) and _continues_row(last.rows[-1], line):
            last.rows[-1].append(line)
        elif len(line.segments) >= 2:
            if isinstance(last, _Rows) and _aligns_with_block(last.rows[0][0], line):
                last.rows.append([line])
            else:
                last = _Rows(rows=[[line]])
                items.append(last)
        elif isinstance(last, _TextGroup) and _continues_text(last, line, body_size):
            last.lines.append(line)
        else:
            last = _TextGroup(lines=[line], kind=_text_kind(line, body_size))
            items.append(last)
    return items


def _aligns_with_block(first: _Line, line: _Line) -> bool:
    """A row joins an open table only when each of its cells starts at a column edge of the
    table's first row. Rows of a different layout start a new block."""
    edges = [seg.bbox[0] for seg in first.segments]
    return all(
        any(abs(seg.bbox[0] - edge) <= ALIGN_TOLERANCE for edge in edges) for seg in line.segments
    )


def _continues_row(row: list[_Line], line: _Line) -> bool:
    """A wrapped line sits a fraction of a line below its row and lines up with its cells."""
    previous = row[-1]
    step = line.baseline - previous.baseline
    if step <= 0 or step > WRAP_FACTOR * max(previous.size, line.size):
        return False
    anchors = [seg.bbox[0] for seg in row[0].segments]
    return all(
        any(abs(seg.bbox[0] - anchor) <= ALIGN_TOLERANCE for anchor in anchors)
        for seg in line.segments
    )


def _continues_text(group: _TextGroup, line: _Line, body_size: float) -> bool:
    previous = group.lines[-1]
    step = line.baseline - previous.baseline
    return (
        0 < step <= WRAP_FACTOR * max(previous.size, line.size)
        and abs(line.bbox[0] - group.lines[0].bbox[0]) <= ALIGN_TOLERANCE
        and _text_kind(line, body_size) == group.kind
    )


def _text_kind(line: _Line, body_size: float) -> str:
    """Heading only when clearly larger than body text, or bold and a point larger."""
    bold = all(seg.bold for seg in line.segments)
    size = line.size
    if size >= body_size * 1.2 or (bold and size >= body_size + 1.0):
        return "heading"
    return "paragraph"


def _text_block(group: _TextGroup, body_size: float, document: str, page: int) -> ContentBlock:
    first = group.lines[0]
    level = None
    if group.kind == "heading":
        level = 1 if first.size >= body_size * 1.5 else 2
    return ContentBlock(
        kind=group.kind,  # type: ignore[arg-type]
        text=" ".join(line.text for line in group.lines),
        level=level,
        source=SourceLocation(
            document=document, page=page, bbox=_union([line.bbox for line in group.lines])
        ),
        method=ExtractionMethod.PDF_TEXT,
    )


def _build_grid(rows: list[list[_Line]]) -> tuple[bool, list[list[_Cell]], int]:
    """Assign each segment to the column whose left edge it is nearest to.

    The header row (bold, when the first row is bold and the rest are not) or else the widest
    line sets the column edges. Returns (has_header, cell grid, column count)."""
    first_row = rows[0][0]
    has_header = (
        len(rows) >= 2
        and len(first_row.segments) >= 2
        and all(seg.bold for seg in first_row.segments)
        and any(not all(seg.bold for seg in line.segments) for row in rows[1:] for line in row)
    )
    reference = (
        first_row if has_header else max((row[0] for row in rows), key=lambda ln: len(ln.segments))
    )
    edges = [seg.bbox[0] for seg in reference.segments]
    grid: list[list[_Cell]] = []
    for row in rows:
        cells = [_Cell() for _ in edges]
        for line in row:
            touched: set[int] = set()
            for seg in line.segments:
                col = _nearest_edge(edges, seg.bbox[0])
                cell = cells[col]
                cell.parts.append(seg.text)
                cell.bbox = _union([cell.bbox, seg.bbox] if cell.bbox else [seg.bbox])
                touched.add(col)
            for col in touched:
                cells[col].lines += 1
        grid.append(cells)
    return has_header, grid, len(edges)


def _nearest_edge(edges: list[float], x: float) -> int:
    return min(range(len(edges)), key=lambda index: abs(edges[index] - x))


def _rows_content(
    rows: list[list[_Line]], page: int, table_index: int, document: str
) -> tuple[list[ContentBlock], ExtractedTable | None, list[ExtractedField]]:
    has_header, grid, ncols = _build_grid(rows)
    is_grid = has_header or ncols >= 3
    method = ExtractionMethod.PDF_TABLE if is_grid else ExtractionMethod.PDF_TEXT
    headers = [cell.text for cell in grid[0]] if has_header else None
    body = grid[1:] if has_header else grid
    body_lines = rows[1:] if has_header else rows

    blocks: list[ContentBlock] = []
    for index, (cells, lines) in enumerate(zip(grid, rows, strict=True)):
        text = " | ".join(cell.text for cell in cells if cell.text)
        if not text:
            continue
        row_index = None if has_header and index == 0 else index - (1 if has_header else 0)
        blocks.append(
            ContentBlock(
                kind="text",
                text=text,
                source=SourceLocation(
                    document=document,
                    page=page,
                    table=table_index if is_grid else None,
                    row=row_index,
                    bbox=_union([ln.bbox for ln in lines]),
                ),
                method=method,
            )
        )

    table: ExtractedTable | None = None
    if is_grid:
        table = ExtractedTable(
            source=SourceLocation(
                document=document,
                page=page,
                table=table_index,
                bbox=_union([ln.bbox for row in body_lines for ln in row]),
            ),
            headers=headers,
            rows=[[cell.text for cell in cells] for cells in body],
            method=ExtractionMethod.PDF_TABLE,
        )

    fields: list[ExtractedField] = []
    if not is_grid:
        for cells in body:
            label, value = cells[0], cells[1]
            if not label.text or not value.text:
                continue
            fields.append(
                _field(
                    raw_label=_strip_colon(label.text),
                    value=value,
                    label_lines=label.lines,
                    source=SourceLocation(document=document, page=page, bbox=value.bbox),
                    method=ExtractionMethod.PDF_TEXT,
                )
            )
    else:
        for row_index, cells in enumerate(body):
            row_label = _strip_colon(cells[0].text)
            for col in range(1, ncols):
                cell = cells[col]
                if not cell.text:
                    continue
                column_label = headers[col] if headers and headers[col] else f"column {col + 1}"
                raw_label = " | ".join(
                    part for part in (row_label, _strip_colon(column_label)) if part
                )
                fields.append(
                    _field(
                        raw_label=raw_label,
                        value=cell,
                        label_lines=cells[0].lines,
                        source=SourceLocation(
                            document=document,
                            page=page,
                            table=table_index,
                            row=row_index,
                            col=col,
                            bbox=cell.bbox,
                        ),
                        method=ExtractionMethod.PDF_TABLE,
                    )
                )
    return blocks, table, fields


def _field(
    *,
    raw_label: str,
    value: _Cell,
    label_lines: int,
    source: SourceLocation,
    method: ExtractionMethod,
) -> ExtractedField:
    notes = []
    if label_lines > 1:
        notes.append(f"label spans {label_lines} lines")
    if value.lines > 1:
        notes.append(f"value spans {value.lines} lines")
    return ExtractedField(
        field_name=_slug(raw_label),
        raw_label=raw_label,
        value=value.text,
        value_type=_value_type(value.text),  # type: ignore[arg-type]
        source=source,
        method=method,
        mapped=False,
        note="; ".join(notes) or None,
    )


def _value_type(value: str) -> str:
    text = value.strip()
    if DATE_RE.fullmatch(text):
        return "date"
    if MMDD_RE.fullmatch(text):
        return "mmdd"
    if BOOL_RE.fullmatch(text):
        return "boolean"
    return "string"


def _slug(label: str) -> str:
    return NON_SLUG_RE.sub("_", label.lower()).strip("_") or "field"


def _strip_colon(text: str) -> str:
    stripped = text.strip()
    return stripped[:-1].rstrip() if stripped.endswith(":") else stripped


def _page_images(
    data: bytes,
    number: int,
    document: str,
    limits: ExtractionLimits,
    already: int,
    flags: dict[str, bool],
    errors: list[TechnicalError],
) -> list[ExtractedImage]:
    out: list[ExtractedImage] = []
    try:
        pdf = pdfium.PdfDocument(data)
    except Exception:  # pdfium could not open what pdfminer opened: report, do not fail
        return out
    try:
        page = pdf[number - 1]
        height = page.get_height()
        for obj in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=3):
            if already + len(out) >= limits.max_images_per_document:
                if not flags["images"]:
                    errors.append(
                        TechnicalError(
                            code="PDF_IMAGES_TRUNCATED",
                            message=(
                                f"images stopped at max_images_per_document="
                                f"{limits.max_images_per_document}"
                            ),
                            source=SourceLocation(document=document, page=number),
                        )
                    )
                flags["images"] = True
                break
            bbox = _image_bbox(obj, height)
            raw = _image_bytes(obj)
            anchor = (
                f"bbox {bbox[0]:.1f},{bbox[1]:.1f},{bbox[2]:.1f},{bbox[3]:.1f}" if bbox else None
            )
            image = image_metadata(raw, document=document, anchor=anchor, page=number, bbox=bbox)
            if image.status == "UNREADABLE":
                errors.append(
                    TechnicalError(
                        code="PDF_IMAGE_UNREADABLE",
                        message=f"image {len(out) + 1} on page {number} could not be decoded",
                        source=SourceLocation(document=document, page=number, bbox=bbox),
                    )
                )
            out.append(image)
    finally:
        pdf.close()
    return out


def _image_bytes(obj: Any) -> bytes:
    try:
        buf = io.BytesIO()
        obj.get_bitmap(render=False).to_pil().save(buf, format="PNG")
        return buf.getvalue()
    except Exception:  # an undecodable image is reported as UNREADABLE by image_metadata
        return b""


def _image_bbox(obj: Any, page_height: float) -> BBox | None:
    try:
        left, bottom, right, top = obj.get_bounds()
    except Exception:
        return None
    if right <= left or top <= bottom:
        return None
    return (left, page_height - top, right, page_height - bottom)


def render_pages(data: bytes, max_pages: int, scale: float = 1.5) -> list[bytes]:
    """PNG images of the first pages, for the vision fallback when a PDF has no text layer."""
    pdf = pdfium.PdfDocument(data)
    try:
        out = []
        for i in range(min(len(pdf), max_pages)):
            buf = io.BytesIO()
            pdf[i].render(scale=scale).to_pil().save(buf, format="PNG")
            out.append(buf.getvalue())
        return out
    finally:
        pdf.close()


def _page_unit(
    page_read: _PageRead,
    blocks: list[ContentBlock],
    tables: list[ExtractedTable],
    images: list[ExtractedImage],
    document: str,
    errors: list[TechnicalError],
) -> UnitStatus:
    number = page_read.number
    if blocks:
        status = "COMPLETED"
        detail = None
    elif images:
        status = "NO_TEXT_NEEDS_OCR"
        detail = f"no text layer; {len(images)} image(s) need OCR"
        errors.append(
            TechnicalError(
                code="PDF_PAGE_NO_TEXT",
                message=f"page {number} has no text layer; {len(images)} image(s) need OCR",
                source=SourceLocation(document=document, page=number),
            )
        )
    else:
        status = "EMPTY"
        detail = "no text layer and no images"
    return UnitStatus(
        kind="page",
        index=number,
        status=status,  # type: ignore[arg-type]
        text_items=len(blocks),
        tables=len(tables),
        images=len(images),
        detail=detail,
    )


def _overall_status(units: list[UnitStatus], partial: bool) -> ExtractionStatus:
    statuses = [unit.status for unit in units]
    if statuses and all(status == "FAILED" for status in statuses):
        return ExtractionStatus.FAILED
    if partial or any(status in ("FAILED", "SKIPPED") for status in statuses):
        return ExtractionStatus.PARTIAL
    has_no_text = "NO_TEXT_NEEDS_OCR" in statuses
    if has_no_text and "COMPLETED" not in statuses:
        return ExtractionStatus.NEEDS_OCR
    if has_no_text:
        return ExtractionStatus.PARTIAL
    return ExtractionStatus.COMPLETED


def _document_metadata(pdf: pdfplumber.PDF, total: int, read_count: int) -> dict[str, Any]:
    raw = pdf.metadata or {}

    def text(key: str) -> str | None:
        value = raw.get(key) or raw.get(key.lower())
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        value = str(value or "").strip()
        return value or None

    return {
        "page_count": total,
        "pages_read": read_count,
        "title": text("Title"),
        "author": text("Author"),
        "producer": text("Producer"),
        "creator": text("Creator"),
        "encrypted": False,
    }


def _failed(
    document: str, code: str, message: str, metadata: dict[str, Any] | None = None
) -> DocumentContent:
    return DocumentContent(
        format=FORMAT,
        status=ExtractionStatus.FAILED,
        metadata=metadata or {},
        errors=[
            TechnicalError(
                code=code,
                message=message,
                source=SourceLocation(document=document),
            )
        ],
    )


def _union(boxes: list[BBox | None]) -> BBox:
    present = [box for box in boxes if box is not None]
    return (
        min(b[0] for b in present),
        min(b[1] for b in present),
        max(b[2] for b in present),
        max(b[3] for b in present),
    )


def pdf_page_texts(data: bytes, max_pages: int) -> list[str]:
    """Plain text of each page, in reading order, for the extraction prompt and grounding.
    Never raises: an unreadable page gives ''."""
    out: list[str] = []
    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception:  # damaged or encrypted: the file checks report it
        return out
    try:
        for page in pdf.pages[:max_pages]:
            try:
                out.append(page.extract_text() or "")
            except Exception:
                out.append("")
    finally:
        pdf.close()
    return out
