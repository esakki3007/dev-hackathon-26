"""HTML extraction: headings, paragraphs, list items, tables and data URI images.

Script, style, noscript and template elements, and hidden markup (inline display:none or
the hidden attribute), are not read. Each one is reported as ExcludedContent. Reads bytes
only and never touches the filesystem."""

from __future__ import annotations

import base64
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field

import lxml.html
from lxml import etree

from app.extraction.base import DEFAULT_LIMITS, ExtractionLimits, image_metadata
from app.extraction.docx import collapse_whitespace, slugify, value_type_for
from app.extraction.models import (
    ContentBlock,
    DocumentContent,
    ExcludedContent,
    ExtractedField,
    ExtractedImage,
    ExtractedTable,
    ExtractionMethod,
    ExtractionStatus,
    FieldStatus,
    SourceLocation,
    TechnicalError,
    UnitStatus,
)

HIDDEN_RECORD_CAP = 50
_SCRIPT_LIKE_TAGS = frozenset({"script", "style", "noscript", "template"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_LIST_TAGS = frozenset({"ul", "ol"})
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "caption",
        "dd",
        "details",
        "dialog",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
        "ol",
    }
    | _HEADING_TAGS
)
_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE)
_WHITESPACE_RUN_RE = re.compile(r"\s+")
_CSS_DATA_URI_RE = re.compile(r"""url\(\s*(['"]?)(data:[^)'"\s]+)\1\s*\)""", re.IGNORECASE)


def _skip_reason(element: etree._Element) -> str | None:
    """Why an element is not read: a script-like tag, hidden markup, or None to read it."""
    tag = element.tag
    if tag in _SCRIPT_LIKE_TAGS:
        return tag
    if element.get("hidden") is not None or _DISPLAY_NONE_RE.search(element.get("style") or ""):
        return "hidden_markup"
    return None


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("windows-1252", errors="replace")


def extract_html(
    data: bytes, document: str, limits: ExtractionLimits = DEFAULT_LIMITS
) -> DocumentContent:
    """Read an HTML page from bytes. A page that cannot be parsed returns FAILED."""
    try:
        root = lxml.html.document_fromstring(_decode(data))
    except (etree.LxmlError, ValueError) as exc:
        return DocumentContent(
            format="html",
            status=ExtractionStatus.FAILED,
            errors=[
                TechnicalError(
                    code="HTML_PARSE_FAILED",
                    message=f"The HTML could not be parsed ({type(exc).__name__}).",
                    source=SourceLocation(document=document),
                )
            ],
        )
    reader = _HtmlReader(document, limits)
    return reader.read(root)


@dataclass
class _HtmlReader:
    document: str
    limits: ExtractionLimits
    blocks: list[ContentBlock] = field(default_factory=list)
    tables: list[ExtractedTable] = field(default_factory=list)
    fields: list[ExtractedField] = field(default_factory=list)
    images: list[ExtractedImage] = field(default_factory=list)
    excluded: list[ExcludedContent] = field(default_factory=list)
    excluded_counts: Counter[str] = field(default_factory=Counter)
    errors: list[TechnicalError] = field(default_factory=list)
    section: str | None = None
    headings: int = 0
    remote_images: int = 0
    hidden_records: int = 0
    text_truncated: bool = False
    image_truncated: bool = False
    invalid_data_uris: int = 0

    def read(self, root: etree._Element) -> DocumentContent:
        title_el = root.find(".//title")
        title = collapse_whitespace(title_el.text_content()) if title_el is not None else None
        # Pass 1 finds and records excluded markup and images in document order.
        self._scan(root)
        # Pass 2 reads the remaining content, with the same exclusions applied.
        self.section = None
        body = root.find("body")
        self._walk_container(body if body is not None else root)
        return self._result(title)

    # ----- pass 1: exclusions and images -------------------------------------------------

    def _scan(self, parent: etree._Element) -> None:
        for child in parent:
            if not isinstance(child.tag, str):
                continue
            reason = _skip_reason(child)
            if reason == "hidden_markup":
                self._record_hidden(child)
                continue
            if reason is not None:
                self._record_excluded(child, reason)
                if child.tag == "style":
                    self._css_data_uris(child.text or "")
                continue
            style_attr = child.get("style") or ""
            if "data:" in style_attr.lower():
                self._css_data_uris(style_attr)
            if child.tag in _HEADING_TAGS:
                text = collapse_whitespace(self._inline(child))
                if text:
                    self.section = text
            elif child.tag == "img":
                self._image(child)
            self._scan(child)

    def _record_excluded(self, element: etree._Element, reason: str) -> None:
        self.excluded_counts[reason] += 1
        self.excluded.append(
            ExcludedContent(
                source=SourceLocation(document=self.document, section=self.section),
                reason=reason,
            )
        )

    def _record_hidden(self, element: etree._Element) -> None:
        self.excluded_counts["hidden_markup"] += 1
        self.hidden_records += 1
        if self.excluded_counts["hidden_markup"] <= HIDDEN_RECORD_CAP:
            self.excluded.append(
                ExcludedContent(
                    source=SourceLocation(document=self.document, section=self.section),
                    reason="hidden_markup",
                )
            )

    def _image(self, element: etree._Element) -> None:
        src = (element.get("src") or "").strip()
        if src.lower().startswith("data:"):
            self._data_uri(src)
        elif src:
            self.remote_images += 1

    def _css_data_uris(self, css: str) -> None:
        """Data URIs used as CSS url(...) values, for example a background image in a style."""
        for match in _CSS_DATA_URI_RE.finditer(css):
            self._data_uri(match.group(2))

    def _data_uri(self, src: str) -> None:
        header, comma, payload = src[5:].partition(",")
        mime = header.split(";")[0].strip().lower() or "text/plain"
        decoded: bytes | None
        if not comma:
            decoded = None
        elif ";base64" in header.lower():
            try:
                decoded = base64.b64decode(_WHITESPACE_RUN_RE.sub("", payload), validate=True)
            except ValueError:  # binascii.Error is a ValueError subclass
                decoded = None
        else:
            decoded = urllib.parse.unquote_to_bytes(payload)

        size = len(decoded) if decoded is not None else None
        self.excluded.append(
            ExcludedContent(
                source=SourceLocation(document=self.document, section=self.section),
                reason="data_uri_image",
                mime_type=mime,
                size_bytes=size,
            )
        )
        self.excluded_counts["data_uri_image"] += 1
        if decoded is None:
            self.invalid_data_uris += 1
            self.errors.append(
                TechnicalError(
                    code="DATA_URI_INVALID",
                    message=f"Image data URI ({mime}) is not valid base64; it was not decoded.",
                    source=SourceLocation(document=self.document, section=self.section),
                )
            )
        self._add_image(decoded or b"")

    def _add_image(self, data: bytes) -> None:
        if len(self.images) >= self.limits.max_images_per_document:
            if not self.image_truncated:
                self.image_truncated = True
                self.errors.append(
                    TechnicalError(
                        code="HTML_IMAGES_TRUNCATED",
                        message=f"Stopped after {self.limits.max_images_per_document} images.",
                        source=SourceLocation(document=self.document),
                    )
                )
            return
        image = image_metadata(data, document=self.document, anchor=None)
        image.source.section = self.section
        self.images.append(image)

    # ----- pass 2: blocks, tables and fields ---------------------------------------------

    def _walk_container(self, container: etree._Element) -> None:
        """Read a container. Loose inline text between blocks becomes paragraphs."""
        buffer: list[str] = []
        if container.text:
            buffer.append(container.text)
        for child in container:
            if isinstance(child.tag, str) and _skip_reason(child) is None:
                if child.tag in _BLOCK_TAGS:
                    self._flush(buffer)
                    self._block(child)
                else:
                    buffer.append(self._inline(child))
            buffer.append(child.tail or "")
        self._flush(buffer)

    def _flush(self, buffer: list[str]) -> None:
        text = collapse_whitespace("".join(buffer))
        buffer.clear()
        if text:
            self._emit("paragraph", text)

    def _block(self, element: etree._Element) -> None:
        tag = element.tag
        if tag in _HEADING_TAGS:
            text = collapse_whitespace(self._inline(element))
            if text:
                self.section = text
                self.headings += 1
                self._emit("heading", text, level=int(tag[1]))
        elif tag == "p":
            text = collapse_whitespace(self._inline(element))
            if text:
                self._emit("paragraph", text)
        elif tag == "li":
            self._list_item(element)
        elif tag == "table":
            self._table(element)
        else:
            self._walk_container(element)

    def _list_item(self, element: etree._Element) -> None:
        text = collapse_whitespace(self._own_text(element))
        if text:
            self._emit("list_item", text)
        for child in element:
            if (
                isinstance(child.tag, str)
                and child.tag in _BLOCK_TAGS
                and _skip_reason(child) is None
            ):
                self._block(child)

    def _own_text(self, element: etree._Element) -> str:
        """Text of a list item without the text of nested blocks, which are read separately."""
        parts = [element.text or ""]
        for child in element:
            if isinstance(child.tag, str) and child.tag in _BLOCK_TAGS:
                parts.append(" ")
            elif isinstance(child.tag, str) and _skip_reason(child) is None:
                parts.append(self._inline(child))
            parts.append(child.tail or "")
        return "".join(parts)

    def _inline(self, element: etree._Element) -> str:
        """Text of an element and its inline descendants. Block boundaries become spaces."""
        parts = [element.text or ""]
        for child in element:
            if isinstance(child.tag, str) and _skip_reason(child) is None:
                if child.tag == "br":
                    parts.append(" ")
                elif child.tag in _BLOCK_TAGS:
                    parts.append(f" {self._inline(child)} ")
                else:
                    parts.append(self._inline(child))
            parts.append(child.tail or "")
        return "".join(parts)

    def _emit(self, kind: str, text: str, level: int | None = None) -> None:
        if len(self.blocks) >= self.limits.max_text_items:
            if not self.text_truncated:
                self.text_truncated = True
                self.errors.append(
                    TechnicalError(
                        code="HTML_TEXT_TRUNCATED",
                        message=f"Stopped after {self.limits.max_text_items} text blocks.",
                        source=SourceLocation(document=self.document),
                    )
                )
            return
        self.blocks.append(
            ContentBlock(
                kind=kind,
                text=text,
                level=level,
                source=SourceLocation(document=self.document, section=self.section),
                method=ExtractionMethod.HTML_TEXT,
            )
        )

    def _table(self, element: etree._Element) -> None:
        index = len(self.tables)
        caption = element.find("caption")
        if caption is not None and _skip_reason(caption) is None:
            caption_text = collapse_whitespace(self._inline(caption))
            if caption_text:
                self._emit("paragraph", caption_text)
        groups = self._row_groups(element)
        rows: list[list[str]] = []
        cell_tags: list[list[str]] = []
        header_row: int | None = None
        for position, (group, tr) in enumerate(groups):
            cells = [c for c in tr if isinstance(c.tag, str) and c.tag in ("td", "th")]
            cells = [c for c in cells if _skip_reason(c) is None]
            rows.append([collapse_whitespace(self._inline(c)) for c in cells])
            cell_tags.append([c.tag for c in cells])
            if header_row is None and group == "thead":
                header_row = position
        if header_row is None and rows and cell_tags[0] and all(t == "th" for t in cell_tags[0]):
            header_row = 0
        headers = rows[header_row] if header_row is not None else None
        section = self.section
        self.tables.append(
            ExtractedTable(
                source=SourceLocation(document=self.document, section=section, table=index),
                headers=headers,
                rows=rows,
                method=ExtractionMethod.HTML_TABLE,
            )
        )
        if max((len(r) for r in rows), default=0) != 2:
            return
        for row_index, row in enumerate(rows):
            if (
                row_index == header_row
                or not cell_tags[row_index]
                or cell_tags[row_index][0] != "th"
            ):
                continue
            label = row[0]
            value = row[1] if len(row) > 1 else ""
            value_text = value or None
            self.fields.append(
                ExtractedField(
                    field_name=slugify(label) or f"row_{row_index}",
                    raw_label=label,
                    value=value_text,
                    value_type=value_type_for(value_text),
                    source=SourceLocation(
                        document=self.document,
                        section=section,
                        table=index,
                        row=row_index,
                        col=0,
                    ),
                    method=ExtractionMethod.HTML_TABLE,
                    status=FieldStatus.EXTRACTED if value_text else FieldStatus.MISSING,
                    note=None if value_text else "value cell is empty",
                )
            )

    def _row_groups(self, table: etree._Element) -> list[tuple[str, etree._Element]]:
        """Rows of one table in source order, tagged with their section (thead, tbody, ...)."""
        groups: list[tuple[str, etree._Element]] = []
        for child in table:
            if not isinstance(child.tag, str) or _skip_reason(child) is not None:
                continue
            if child.tag == "tr":
                groups.append(("", child))
            elif child.tag in ("thead", "tbody", "tfoot"):
                for tr in child:
                    if isinstance(tr.tag, str) and tr.tag == "tr" and _skip_reason(tr) is None:
                        groups.append((child.tag, tr))
        return groups

    # ----- result -----------------------------------------------------------------------

    def _result(self, title: str | None) -> DocumentContent:
        truncated = self.text_truncated or self.image_truncated
        partial = truncated or self.invalid_data_uris > 0
        status = ExtractionStatus.PARTIAL if partial else ExtractionStatus.COMPLETED
        excluded_summary = dict(sorted(self.excluded_counts.items()))
        detail_parts = [
            f"tables={len(self.tables)}",
            f"headings={self.headings}",
            f"excluded={excluded_summary}",
            f"remote images (not decoded)={self.remote_images}",
        ]
        if self.hidden_records > HIDDEN_RECORD_CAP:
            detail_parts.append(
                f"hidden_markup records capped at {HIDDEN_RECORD_CAP} of {self.hidden_records}"
            )
        unit = UnitStatus(
            kind="document",
            index=0,
            status="COMPLETED" if (self.blocks or self.tables or self.images) else "EMPTY",
            text_items=len(self.blocks),
            tables=len(self.tables),
            images=len(self.images),
            detail="; ".join(detail_parts),
        )
        metadata = {
            "title": title or None,
            "tables": len(self.tables),
            "headings": self.headings,
            "excluded_counts": excluded_summary,
            "hidden_markup_total": self.hidden_records,
            "remote_images": self.remote_images,
        }
        return DocumentContent(
            format="html",
            status=status,
            metadata=metadata,
            units=[unit],
            blocks=self.blocks,
            tables=self.tables,
            fields=self.fields,
            images=self.images,
            excluded=self.excluded,
            errors=self.errors,
        )
