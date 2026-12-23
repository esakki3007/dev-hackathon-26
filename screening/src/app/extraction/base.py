"""Shared extraction limits and helpers used by every format extractor."""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

from app.extraction.models import ExtractedImage, SourceLocation


@dataclass(frozen=True)
class ExtractionLimits:
    """Upper bounds that keep one document from exhausting memory or time.

    Hitting a limit never silently truncates: the extractor marks the unit or sheet as
    truncated and reports a TechnicalError with a code ending in _TRUNCATED."""

    max_pdf_pages: int = 500
    max_sheet_cells: int = 50_000
    max_sheets: int = 100
    max_images_per_document: int = 200
    max_text_items: int = 20_000


DEFAULT_LIMITS = ExtractionLimits()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def image_metadata(
    data: bytes,
    *,
    document: str,
    anchor: str | None,
    page: int | None = None,
    sheet: str | None = None,
    slide: int | None = None,
    shape: str | None = None,
    bbox: tuple[float, float, float, float] | None = None,
    media_name: str | None = None,
) -> ExtractedImage:
    """Describe an embedded image without returning its bytes.

    The image is not interpreted here. Its status is NEEDS_OCR so that nothing downstream
    mistakes an unread image for an empty one. Width and height come from the file header."""
    fmt: str | None = None
    width: int | None = None
    height: int | None = None
    status = "NEEDS_OCR"
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").lower() or None
            width, height = im.size
    except (UnidentifiedImageError, OSError, ValueError):
        status = "UNREADABLE"
    source = SourceLocation(
        document=document,
        page=page,
        sheet=sheet,
        slide=slide,
        shape=shape,
        bbox=bbox,
        cell=anchor if sheet and anchor and ":" not in anchor else None,
    )
    return ExtractedImage(
        source=source,
        format=fmt,
        size_bytes=len(data),
        sha256=sha256_hex(data),
        width=width,
        height=height,
        anchor=anchor,
        status=status,  # type: ignore[arg-type]
        media_name=media_name,
    )
