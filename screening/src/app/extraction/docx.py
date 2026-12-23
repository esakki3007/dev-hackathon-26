"""DOCX extraction: body blocks in document order, tables, headers, footers and images.

Reads bytes only and never touches the filesystem. Deleted text (w:del, w:moveFrom and
w:delText) is never emitted. Tracked changes and comments are reported, not resolved."""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from collections.abc import Iterator
from datetime import datetime
from typing import Literal

from docx import Document
from docx.document import Document as DocumentType
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from lxml import etree

from app.extraction.base import DEFAULT_LIMITS, ExtractionLimits, image_metadata
from app.extraction.models import (
    ContentBlock,
    DocumentContent,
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

ValueType = Literal["string", "text", "identifier", "date", "mmdd", "number", "boolean"]

_W_P = qn("w:p")
_W_T = qn("w:t")
_W_TAB = qn("w:tab")
_W_BR = qn("w:br")
_W_CR = qn("w:cr")
_W_TBL = qn("w:tbl")
_W_PPR = qn("w:pPr")
_W_RPR = qn("w:rPr")
_W_NUMPR = qn("w:numPr")
_W_TCPR = qn("w:tcPr")
_W_SHD = qn("w:shd")
_W_FILL = qn("w:fill")
_W_DEL = qn("w:del")
_W_DELTEXT = qn("w:delText")
_W_INS = qn("w:ins")
_W_MOVEFROM = qn("w:moveFrom")
_W_MOVETO = qn("w:moveTo")
_W_INSTR = qn("w:instrText")
_W_SDT = qn("w:sdt")
_W_SDTCONTENT = qn("w:sdtContent")
_W_CUSTOMXML = qn("w:customXml")
_A_BLIP = qn("a:blip")
_MC_NS = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_MC_ALTERNATE = _MC_NS + "AlternateContent"
_MC_CHOICE = _MC_NS + "Choice"
_MC_FALLBACK = _MC_NS + "Fallback"
_R_EMBED = qn("r:embed")

_SKIP_TEXT_TAGS = frozenset(
    {_W_PPR, _W_RPR, _W_DEL, _W_MOVEFROM, _W_DELTEXT, _W_INSTR, _MC_FALLBACK}
)
_BREAK_TAGS = frozenset({_W_BR, _W_CR})
_CONTAINER_TAGS = frozenset(
    {_W_SDT, _W_SDTCONTENT, _W_CUSTOMXML, _W_INS, _MC_ALTERNATE, _MC_CHOICE}
)
_NO_FILL = frozenset({"", "AUTO", "FFFFFF"})

_BOOLEAN_VALUES = frozenset({"true", "false", "yes", "no"})
_DATE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{1,2} [A-Za-z]{3,9} \d{4})$"
)
_MMDD_RE = re.compile(r"^(0[1-9]|1[0-2])[/-]([0-2]\d|3[01])$")
_NUMBER_RE = re.compile(r"^[-+]?(0|[1-9]\d*)(\.\d+)?$")
_CODE_RE = re.compile(r"^(?=.*\d)[A-Za-z0-9][A-Za-z0-9._/-]*$")
_HEADING_RE = re.compile(r"heading (\d)")
_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)


def collapse_whitespace(text: str) -> str:
    """Collapse every run of whitespace to one space and strip the ends."""
    return re.sub(r"\s+", " ", text).strip()


def slugify(label: str) -> str:
    """Lower-case snake-case slug of a raw label; empty when the label has no ASCII letters."""
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")


def value_type_for(value: str | None) -> ValueType:
    """Pattern hint for a stored value. Only a hint for downstream parsing: nothing is converted."""
    if not value:
        return "string"
    text = value.strip()
    if text.lower() in _BOOLEAN_VALUES:
        return "boolean"
    if _DATE_RE.match(text):
        return "date"
    if _MMDD_RE.match(text):
        return "mmdd"
    if _NUMBER_RE.match(text):
        return "number"
    if _CODE_RE.match(text):
        return "identifier"
    if len(text) > 80:
        return "text"
    return "string"


def extract_docx(
    data: bytes, document: str, limits: ExtractionLimits = DEFAULT_LIMITS
) -> DocumentContent:
    """Read a DOCX package from bytes. Corrupt input returns FAILED with DOCX_CORRUPT."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return _failed(document, "DOCX_CORRUPT", "The file is not a zip package, so not a DOCX.")
    with zf:
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            return _failed(
                document, "DOCX_CORRUPT", "The zip package has no word/document.xml part."
            )
        try:
            doc = Document(io.BytesIO(data))
        except Exception as exc:  # python-docx raises many unrelated types for damaged packages
            return _failed(
                document,
                "DOCX_CORRUPT",
                f"python-docx could not open the package ({type(exc).__name__}).",
            )
        try:
            reader = _DocxReader(doc, zf, names, document, limits)
            reader.run()
            return reader.result()
        except (
            etree.LxmlError,
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
            OSError,
            zipfile.BadZipFile,
        ) as exc:
            return _failed(
                document,
                "DOCX_CORRUPT",
                f"The DOCX structure could not be read ({type(exc).__name__}).",
            )


def _failed(document: str, code: str, message: str) -> DocumentContent:
    return DocumentContent(
        format="docx",
        status=ExtractionStatus.FAILED,
        errors=[
            TechnicalError(code=code, message=message, source=SourceLocation(document=document))
        ],
    )


def _element_text(element: etree._Element) -> str:
    """Visible text of a WordprocessingML element. Deleted runs and properties are skipped."""
    parts: list[str] = []
    _collect_text(element, parts)
    return "".join(parts)


def _collect_text(element: etree._Element, parts: list[str]) -> None:
    for child in element:
        tag = child.tag
        if tag in _SKIP_TEXT_TAGS:
            continue
        if tag == _W_T:
            parts.append(child.text or "")
        elif tag == _W_TAB:
            parts.append("\t")
        elif tag in _BREAK_TAGS:
            parts.append(" ")
        else:
            if tag == _W_P and parts and not parts[-1].endswith("\n"):
                parts.append("\n")
            _collect_text(child, parts)


def _iter_blocks(container: etree._Element) -> Iterator[etree._Element]:
    """Paragraphs and tables in document order, looking through content controls."""
    for child in container:
        if child.tag in (_W_P, _W_TBL):
            yield child
        elif child.tag in _CONTAINER_TAGS:
            yield from _iter_blocks(child)


def _heading_level(style_name: str) -> int | None:
    lowered = style_name.strip().lower()
    if lowered == "title":
        return 0
    match = _HEADING_RE.fullmatch(lowered)
    return int(match.group(1)) if match else None


def _cell_is_bold(cell: _Cell) -> bool:
    flags: list[bool] = []
    for para in cell.paragraphs:
        style_bold = bool(para.style is not None and para.style.font.bold)
        for run in para.runs:
            if run.text.strip():
                flags.append(run.bold if run.bold is not None else style_bold)
    return bool(flags) and all(flags)


def _cell_is_shaded(tc: etree._Element) -> bool:
    tc_pr = tc.find(_W_TCPR)
    shd = tc_pr.find(_W_SHD) if tc_pr is not None else None
    if shd is None:
        return False
    return (shd.get(_W_FILL) or "").upper() not in _NO_FILL


def _is_header_row(cells: list[_Cell]) -> bool:
    """A row is a clear header when every cell with text is bold or shaded."""
    filled = [cell for cell in cells if _element_text(cell._tc).strip()]
    return bool(filled) and all(_cell_is_bold(cell) or _cell_is_shaded(cell._tc) for cell in filled)


def _inside_skipped(element: etree._Element) -> bool:
    """True inside deleted text or an mc:Fallback copy, which repeat content already read."""
    return any(a.tag in (_W_DEL, _W_MOVEFROM, _MC_FALLBACK) for a in element.iterancestors())


class _Package:
    """Relationship lookup over the zip package, so image bytes come from the file itself."""

    def __init__(self, zf: zipfile.ZipFile, names: set[str]) -> None:
        self._zf = zf
        self._names = names

    def targets(self, part_name: str) -> dict[str, str]:
        """Map relationship id to the package part name it points at, for one XML part."""
        base = posixpath.dirname(part_name)
        rels_name = posixpath.join(base, "_rels", posixpath.basename(part_name) + ".rels")
        if rels_name not in self._names:
            return {}
        root = etree.fromstring(self._zf.read(rels_name), _XML_PARSER)
        mapping: dict[str, str] = {}
        for rel in root:
            rel_id = rel.get("Id")
            target = rel.get("Target")
            if rel_id and target and rel.get("TargetMode") != "External":
                mapping[rel_id] = posixpath.normpath(posixpath.join(base, target))
        return mapping

    def read(self, part_name: str) -> bytes | None:
        if part_name not in self._names:
            return None
        return self._zf.read(part_name)


class _DocxReader:
    def __init__(
        self,
        doc: DocumentType,
        zf: zipfile.ZipFile,
        names: set[str],
        document: str,
        limits: ExtractionLimits,
    ) -> None:
        self.doc = doc
        self.document = document
        self.limits = limits
        self.package = _Package(zf, names)
        self.names = names
        self.blocks: list[ContentBlock] = []
        self.tables: list[ExtractedTable] = []
        self.fields: list[ExtractedField] = []
        self.images: list[ExtractedImage] = []
        self.errors: list[TechnicalError] = []
        self.headings: list[tuple[int, str]] = []
        self.paragraph_count = 0
        self.body_rels: dict[str, str] = {}
        self.hf_image_parts: set[str] = set()
        self.hf_blocks = 0
        self.tracked_marks = 0
        self.truncated = False
        self.text_truncated = False
        self.image_truncated = False

    def run(self) -> None:
        body = self.doc.element.body
        self.body_rels = self.package.targets("word/document.xml")
        for element in _iter_blocks(body):
            self._body_images(element)
            if element.tag == _W_P:
                self._paragraph(element)
            else:
                self._table(element)
        self._headers_and_footers()
        self.tracked_marks = len(list(body.iter(_W_INS, _W_DEL, _W_MOVEFROM, _W_MOVETO)))
        has_comments = "word/comments.xml" in self.names
        if self.tracked_marks or has_comments:
            self.errors.append(
                TechnicalError(
                    code="DOCX_TRACKED_CHANGES_PRESENT",
                    message=(
                        f"{self.tracked_marks} tracked-change marks (insert, delete, move); "
                        f"comments part present: {has_comments}. Deleted text is not emitted; "
                        "inserted text is read as ordinary content."
                    ),
                    source=SourceLocation(document=self.document),
                )
            )

    def section_path(self) -> str | None:
        return " > ".join(text for _, text in self.headings) or None

    def _paragraph(self, element: etree._Element) -> None:
        self.paragraph_count += 1
        text = _element_text(element).strip()
        if not text:
            return
        para = Paragraph(element, self.doc)
        style_name = para.style.name if para.style is not None else ""
        level = _heading_level(style_name)
        if level is not None:
            while self.headings and self.headings[-1][0] >= level:
                self.headings.pop()
            self.headings.append((level, text))
            self._add_block("heading", text, level)
            return
        ppr = element.find(_W_PPR)
        is_list = style_name.lower().startswith("list") or (
            ppr is not None and ppr.find(_W_NUMPR) is not None
        )
        self._add_block("list_item" if is_list else "paragraph", text)

    def _add_block(self, kind: str, text: str, level: int | None = None) -> None:
        if len(self.blocks) >= self.limits.max_text_items:
            self._truncate_text()
            return
        self.blocks.append(
            ContentBlock(
                kind=kind,
                text=text,
                level=level,
                source=SourceLocation(document=self.document, section=self.section_path()),
                method=ExtractionMethod.DOCX_PARAGRAPH,
            )
        )

    def _truncate_text(self) -> None:
        if self.text_truncated:
            return
        self.text_truncated = True
        self.truncated = True
        self.errors.append(
            TechnicalError(
                code="DOCX_TEXT_TRUNCATED",
                message=f"Stopped after {self.limits.max_text_items} text blocks.",
                source=SourceLocation(document=self.document),
            )
        )

    def _table(self, element: etree._Element) -> None:
        table = Table(element, self.doc)
        index = len(self.tables)
        section = self.section_path()
        grid = [list(row.cells) for row in table.rows]
        rows = [[_element_text(cell._tc).strip() for cell in cells] for cells in grid]
        has_header = bool(grid) and _is_header_row(grid[0])
        headers = rows[0] if has_header else None
        self.tables.append(
            ExtractedTable(
                source=SourceLocation(document=self.document, section=section, table=index),
                headers=headers,
                rows=rows,
                method=ExtractionMethod.DOCX_TABLE,
            )
        )
        width = max((len(row) for row in rows), default=0)
        if width != 2:
            return
        for row_index, row in enumerate(rows):
            if has_header and row_index == 0:
                continue
            label, value = row[0], row[1]
            if not label and not value:
                continue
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
                    method=ExtractionMethod.DOCX_TABLE,
                    status=FieldStatus.EXTRACTED if value_text else FieldStatus.MISSING,
                    note=None if value_text else "value cell is empty",
                )
            )

    def _body_images(self, element: etree._Element) -> None:
        for blip in element.iter(_A_BLIP):
            if _inside_skipped(blip):
                continue
            rel_id = blip.get(_R_EMBED)
            if rel_id:
                self._add_image(self.body_rels.get(rel_id), self.section_path())

    def _add_image(self, part_name: str | None, section: str | None) -> None:
        if len(self.images) >= self.limits.max_images_per_document:
            if not self.image_truncated:
                self.image_truncated = True
                self.truncated = True
                self.errors.append(
                    TechnicalError(
                        code="DOCX_IMAGES_TRUNCATED",
                        message=(f"Stopped after {self.limits.max_images_per_document} images."),
                        source=SourceLocation(document=self.document),
                    )
                )
            return
        data = self.package.read(part_name) if part_name else None
        if data is None:
            self.errors.append(
                TechnicalError(
                    code="DOCX_IMAGE_MISSING",
                    message=f"Image relationship points to a missing part: {part_name}.",
                    source=SourceLocation(document=self.document, section=section),
                )
            )
            data = b""  # image_metadata reports UNREADABLE for empty bytes
        image = image_metadata(
            data,
            document=self.document,
            anchor=None,
            media_name=part_name,
        )
        image.source.section = section
        self.images.append(image)

    def _headers_and_footers(self) -> None:
        seen: set[tuple[str, str]] = set()
        for index, section in enumerate(self.doc.sections, start=1):
            variants = [
                ("header", "default header", section.header),
                ("header", "first page header", section.first_page_header),
                ("header", "even page header", section.even_page_header),
                ("footer", "default footer", section.footer),
                ("footer", "first page footer", section.first_page_footer),
                ("footer", "even page footer", section.even_page_footer),
            ]
            for kind, label, hf in variants:
                if hf.is_linked_to_previous:
                    continue
                self._read_header_footer(kind, label, index, hf._element, seen)
        self.hf_image_parts = self._header_footer_image_parts()

    def _read_header_footer(
        self,
        kind: str,
        label: str,
        section_index: int,
        root: etree._Element,
        seen: set[tuple[str, str]],
    ) -> None:
        for para in root.iter(_W_P):
            if _inside_skipped(para):
                continue
            text = _element_text(para).strip()
            if not text or (kind, text) in seen:
                continue
            seen.add((kind, text))
            self.hf_blocks += 1
            self.blocks.append(
                ContentBlock(
                    kind="header" if kind == "header" else "footer",
                    text=text,
                    source=SourceLocation(
                        document=self.document, shape=f"section {section_index} {label}"
                    ),
                    method=ExtractionMethod.DOCX_HEADER_FOOTER,
                )
            )

    def _header_footer_image_parts(self) -> set[str]:
        """Image parts referenced by any header or footer part in the package."""
        found: set[str] = set()
        for part_name in self.names:
            if not re.fullmatch(r"word/(header|footer)\d*\.xml", part_name):
                continue
            raw = self.package.read(part_name)
            if raw is None:
                continue
            rels = self.package.targets(part_name)
            xml_root = etree.fromstring(raw, _XML_PARSER)
            for blip in xml_root.iter(_A_BLIP):
                target = rels.get(blip.get(_R_EMBED) or "")
                if target:
                    found.add(target)
        return found

    def result(self) -> DocumentContent:
        metadata = self._metadata()
        status = ExtractionStatus.PARTIAL if self.truncated else ExtractionStatus.COMPLETED
        text_items = len(self.blocks) - self.hf_blocks
        unit_status = "EMPTY" if not (self.blocks or self.tables or self.images) else "COMPLETED"
        detail = (
            f"sections={metadata['sections']}; body images={len(self.images)}; "
            f"header/footer image parts={len(self.hf_image_parts)} (reported here only); "
            f"header/footer text blocks={self.hf_blocks}"
        )
        unit = UnitStatus(
            kind="document",
            index=0,
            status=unit_status,
            text_items=text_items,
            tables=len(self.tables),
            images=len(self.images),
            detail=detail,
        )
        return DocumentContent(
            format="docx",
            status=status,
            metadata=metadata,
            units=[unit],
            blocks=self.blocks,
            tables=self.tables,
            fields=self.fields,
            images=self.images,
            errors=self.errors,
        )

    def _metadata(self) -> dict[str, object]:
        props = self.doc.core_properties
        return {
            "title": _text_or_none(props.title),
            "author": _text_or_none(props.author),
            "last_modified_by": _text_or_none(props.last_modified_by),
            "created": _text_or_none(props.created),
            "modified": _text_or_none(props.modified),
            "sections": len(self.doc.sections),
            "paragraphs": self.paragraph_count,
            "tables": len(self.tables),
            "images": len(self.images),
            "header_footer_image_parts": len(self.hf_image_parts),
            "tracked_change_marks": self.tracked_marks,
        }


def _text_or_none(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None or value == "":
        return None
    return str(value)
