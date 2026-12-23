"""PowerPoint (.pptx) extractor.

Reads one presentation from bytes and reports what was read per slide: text paragraphs, tables,
pictures, speaker notes and structural counts. Shapes are visited in XML (z) order, including
group shapes and markup-compatibility branches. Connectors are counted only; they are never
turned into flow edges. Charts, embedded objects and media are reported as excluded content.
Nothing here interprets the text.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER
from pptx.oxml import parse_xml
from pptx.oxml.ns import qn
from pptx.shapes.autoshape import Shape
from pptx.shapes.connector import Connector
from pptx.shapes.graphfrm import GraphicFrame
from pptx.shapes.group import GroupShape
from pptx.shapes.picture import Movie, Picture

from app.extraction.base import DEFAULT_LIMITS, ExtractionLimits, image_metadata
from app.extraction.models import (
    ContentBlock,
    DocumentContent,
    ExcludedContent,
    ExtractedImage,
    ExtractedTable,
    ExtractionMethod,
    ExtractionStatus,
    SourceLocation,
    TechnicalError,
    UnitStatus,
)

_MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_MC_ALTERNATE = f"{{{_MC_NS}}}AlternateContent"
_MC_CHOICE = f"{{{_MC_NS}}}Choice"
_MC_FALLBACK = f"{{{_MC_NS}}}Fallback"
_DGM_NS = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
_DGM_RELIDS = f"{{{_DGM_NS}}}relIds"
_SMARTART_URI = _DGM_NS
_SHAPE_TAGS = frozenset(
    qn(tag) for tag in ("p:sp", "p:grpSp", "p:graphicFrame", "p:cxnSp", "p:pic", "p:contentPart")
)
_TITLE_TYPES = frozenset({PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE})
_OLE_TYPES = frozenset({MSO_SHAPE_TYPE.EMBEDDED_OLE_OBJECT, MSO_SHAPE_TYPE.LINKED_OLE_OBJECT})


@dataclass
class _Scan:
    """Running counts for one slide body, or for one notes page when `notes` is set."""

    slide: int
    notes: bool = False
    shapes: int = 0
    connectors: int = 0
    groups: int = 0
    text_items: int = 0
    tables: int = 0
    images: int = 0
    limited: bool = False  # a configured limit stopped part of this slide


def _child_shape_elements(tree: Any) -> Iterator[Any]:
    """Yield shape elements of one shape tree in document order.

    python-pptx skips mc:AlternateContent, which PowerPoint uses for embedded objects and for
    shapes with newer effects. The Choice branch holds the full content, so it is read. The
    Fallback repeats the same content for older readers and is used only when no Choice exists.
    """
    for element in tree:
        if element.tag == _MC_ALTERNATE:
            branch = element.find(_MC_CHOICE)
            if branch is None:
                branch = element.find(_MC_FALLBACK)
            if branch is not None:
                yield from _child_shape_elements(branch)
        elif element.tag in _SHAPE_TAGS:
            yield element


def _graphic_uri(frame: Any) -> str | None:
    uris = frame._element.xpath("./a:graphic/a:graphicData/@uri")
    return uris[0] if uris else None


def _cell_text(cell: Any) -> str:
    """Cell text with paragraph breaks (and line breaks) shown as ' / '."""
    parts = (p.text.replace("\v", " / ").strip() for p in cell.text_frame.paragraphs)
    return " / ".join(part for part in parts if part)


def _chart_type(chart: Any) -> str | None:
    try:
        kind = chart.chart_type
    except Exception:
        return None
    return getattr(kind, "name", None) or str(kind)


def _series_names(chart: Any) -> list[str | None]:
    try:
        return [series.name for plot in chart.plots for series in plot.series]
    except Exception:
        return []


def _ole_prog_id(frame: Any) -> str | None:
    try:
        return frame.ole_format.prog_id
    except Exception:
        return None


def _core_property(prs: Any, name: str) -> str | None:
    try:
        value = getattr(prs.core_properties, name)
    except Exception:
        return None
    return value or None


class _Reader:
    """Collects the content of one presentation. Bad shapes are reported, not raised."""

    def __init__(self, document: str, limits: ExtractionLimits) -> None:
        self.document = document
        self.limits = limits
        self.blocks: list[ContentBlock] = []
        self.tables: list[ExtractedTable] = []
        self.images: list[ExtractedImage] = []
        self.excluded: list[ExcludedContent] = []
        self.errors: list[TechnicalError] = []
        self.charts: list[dict[str, Any]] = []
        self.ole_objects: list[dict[str, Any]] = []
        self.units: list[UnitStatus] = []
        self.layouts: list[str] = []
        self.hidden_slides: list[int] = []
        self.shape_counts: list[dict[str, Any]] = []
        self._text_total = 0
        self._image_total = 0
        self._text_limit_reported = False
        self._image_limit_reported = False

    # Helpers ----------------------------------------------------------------------------------

    def loc(self, slide: int, shape: str | None = None, table: int | None = None) -> SourceLocation:
        return SourceLocation(document=self.document, slide=slide, shape=shape, table=table)

    def error(
        self, code: str, message: str, slide: int | None = None, shape: str | None = None
    ) -> None:
        source = SourceLocation(document=self.document, slide=slide, shape=shape)
        self.errors.append(TechnicalError(code=code, message=message, source=source))

    def exclude(self, reason: str, scan: _Scan, shape: str | None) -> None:
        self.excluded.append(ExcludedContent(source=self.loc(scan.slide, shape), reason=reason))

    def emit_text(
        self, kind: Literal["heading", "text"], text: str, shape: str, scan: _Scan
    ) -> None:
        if self._text_total >= self.limits.max_text_items:
            scan.limited = True
            if not self._text_limit_reported:
                self._text_limit_reported = True
                self.error(
                    "PPTX_TEXT_TRUNCATED",
                    f"Stopped after {self.limits.max_text_items} text blocks; "
                    "remaining text was not read.",
                    slide=scan.slide,
                )
            return
        self._text_total += 1
        if scan.notes:
            block_kind, method = "notes", ExtractionMethod.PPTX_NOTES
        else:
            block_kind, method = kind, ExtractionMethod.PPTX_TEXT
            scan.text_items += 1
        self.blocks.append(
            ContentBlock(
                kind=block_kind,
                text=text,
                source=self.loc(scan.slide, shape),
                method=method,
            )
        )

    def add_image(self, data: bytes, shape: str, scan: _Scan) -> None:
        if self._image_total >= self.limits.max_images_per_document:
            scan.limited = True
            if not self._image_limit_reported:
                self._image_limit_reported = True
                self.error(
                    "PPTX_IMAGES_TRUNCATED",
                    f"Stopped after {self.limits.max_images_per_document} images; "
                    "remaining images were not described.",
                    slide=scan.slide,
                )
            return
        self._image_total += 1
        scan.images += 1
        self.images.append(
            image_metadata(data, document=self.document, anchor=None, slide=scan.slide, shape=shape)
        )

    def add_part_image(self, part: Any, rid: str, shape: str, scan: _Scan) -> None:
        try:
            data = part.related_part(rid).blob
        except Exception as exc:
            self.error(
                "PPTX_IMAGE_UNREADABLE",
                f"Image part {rid} could not be read ({type(exc).__name__}).",
                slide=scan.slide,
                shape=shape,
            )
            return
        self.add_image(data, shape, scan)

    # Walking ----------------------------------------------------------------------------------

    def walk(self, shapes: Any, tree: Any, scan: _Scan, part: Any) -> None:
        """Visit every shape in one shape tree. Uses python-pptx's own shape factory."""
        for element in _child_shape_elements(tree):
            try:
                shape = shapes._shape_factory(element)
                self.visit(shape, scan, part)
            except Exception as exc:
                self.error(
                    "PPTX_SHAPE_UNREADABLE",
                    f"Shape could not be read ({type(exc).__name__}).",
                    slide=scan.slide,
                )

    def visit(self, shape: Any, scan: _Scan, part: Any) -> None:
        if isinstance(shape, GroupShape):
            scan.groups += 1
            self.walk(shape.shapes, shape._element, scan, part)
            return
        scan.shapes += 1
        if isinstance(shape, Connector):
            scan.connectors += 1
        elif isinstance(shape, Picture):
            self.read_picture(shape, scan)
        elif isinstance(shape, Movie):
            self.exclude("media", scan, shape.name)
        elif isinstance(shape, GraphicFrame):
            self.read_graphic_frame(shape, scan, part)
        elif isinstance(shape, Shape):
            if shape.has_text_frame:
                self.read_text_frame(shape, scan)
            for rid in shape._element.xpath("./p:spPr/a:blipFill/a:blip/@r:embed"):
                self.add_part_image(part, rid, shape.name, scan)
        else:
            self.exclude("unsupported_shape", scan, shape.name)

    def read_text_frame(self, shape: Any, scan: _Scan) -> None:
        kind: Literal["heading", "text"] = "text"
        if shape.is_placeholder and shape.placeholder_format.type in _TITLE_TYPES:
            kind = "heading"
        for paragraph in shape.text_frame.paragraphs:
            text = paragraph.text.replace("\v", "\n").strip()
            if text:
                self.emit_text(kind, text, shape.name, scan)

    def read_picture(self, shape: Any, scan: _Scan) -> None:
        try:
            data = shape.image.blob
        except Exception as exc:
            self.error(
                "PPTX_IMAGE_UNREADABLE",
                f"Picture data could not be read ({type(exc).__name__}).",
                slide=scan.slide,
                shape=shape.name,
            )
            return
        self.add_image(data, shape.name, scan)

    def read_graphic_frame(self, frame: Any, scan: _Scan, part: Any) -> None:
        if frame.has_table:
            self.read_table(frame, scan)
        elif frame.has_chart:
            self.read_chart(frame, scan)
        elif frame.shape_type in _OLE_TYPES:
            self.ole_objects.append(
                {"slide": scan.slide, "shape": frame.name, "prog_id": _ole_prog_id(frame)}
            )
            self.exclude("ole_object", scan, frame.name)
        elif _graphic_uri(frame) == _SMARTART_URI:
            self.read_smartart(frame, scan, part)
        else:
            self.exclude("graphic_frame", scan, frame.name)

    def read_table(self, frame: Any, scan: _Scan) -> None:
        table = frame.table
        index = scan.tables
        scan.tables += 1
        rows = [[_cell_text(cell) for cell in row.cells] for row in table.rows]
        headers = rows[0] if rows and table.first_row else None
        self.tables.append(
            ExtractedTable(
                source=self.loc(scan.slide, frame.name, table=index),
                headers=headers,
                rows=rows,
                method=ExtractionMethod.PPTX_TABLE,
            )
        )

    def read_chart(self, frame: Any, scan: _Scan) -> None:
        try:
            chart = frame.chart
        except Exception as exc:
            self.error(
                "PPTX_CHART_UNREADABLE",
                f"Chart part could not be read ({type(exc).__name__}).",
                slide=scan.slide,
                shape=frame.name,
            )
            chart = None
        self.charts.append(
            {
                "slide": scan.slide,
                "shape": frame.name,
                "chart_type": _chart_type(chart) if chart is not None else None,
                "series": _series_names(chart) if chart is not None else [],
            }
        )
        self.exclude("chart", scan, frame.name)

    def read_smartart(self, frame: Any, scan: _Scan, part: Any) -> None:
        """SmartArt text lives in the diagram data part; its paragraphs are read from there."""
        rel_ids = frame._element.find(_DGM_RELIDS)
        rid = rel_ids.get(qn("r:dm")) if rel_ids is not None else None
        if rid is None:
            self.error(
                "PPTX_SMARTART_UNREADABLE",
                "SmartArt frame has no data part reference.",
                slide=scan.slide,
                shape=frame.name,
            )
            return
        try:
            root = parse_xml(part.related_part(rid).blob)
        except Exception as exc:
            self.error(
                "PPTX_SMARTART_UNREADABLE",
                f"SmartArt data part could not be read ({type(exc).__name__}).",
                slide=scan.slide,
                shape=frame.name,
            )
            return
        for paragraph in root.iter(qn("a:p")):
            text = "".join(node.text or "" for node in paragraph.iter(qn("a:t"))).strip()
            if text:
                self.emit_text("text", text, frame.name, scan)

    # Slides and notes -------------------------------------------------------------------------

    def read_background(self, slide: Any, scan: _Scan, part: Any) -> None:
        for rid in slide._element.xpath("./p:cSld/p:bg//a:blip/@r:embed"):
            self.add_part_image(part, rid, "background", scan)

    def read_notes(self, number: int, notes_slide: Any) -> None:
        scan = _Scan(slide=number, notes=True)
        try:
            self.walk(
                notes_slide.shapes,
                notes_slide._element.cSld.spTree,
                scan,
                notes_slide.part,
            )
        except Exception as exc:
            self.error(
                "PPTX_NOTES_UNREADABLE",
                f"Speaker notes could not be read ({type(exc).__name__}).",
                slide=number,
            )

    def read_slide(self, number: int, slide: Any) -> None:
        scan = _Scan(slide=number)
        hidden = slide._element.get("show") == "0"
        if hidden:
            self.hidden_slides.append(number)
        try:
            layout = slide.slide_layout.name
            if layout not in self.layouts:
                self.layouts.append(layout)
            self.read_background(slide, scan, slide.part)
            self.walk(slide.shapes, slide._element.cSld.spTree, scan, slide.part)
            notes_slide = slide.notes_slide if slide.has_notes_slide else None
        except Exception as exc:
            self.error(
                "PPTX_SLIDE_UNREADABLE",
                f"Slide could not be read ({type(exc).__name__}).",
                slide=number,
            )
            self.units.append(
                UnitStatus(kind="slide", index=number, status="FAILED", detail="unreadable")
            )
            return

        if notes_slide is not None:
            self.read_notes(number, notes_slide)

        if scan.text_items == 0 and scan.tables == 0 and scan.images > 0:
            status = "NO_TEXT_NEEDS_OCR"
        elif scan.shapes == 0 and scan.groups == 0 and scan.images == 0:
            status = "EMPTY"
        else:
            status = "COMPLETED"

        counts = f"shapes={scan.shapes} connectors={scan.connectors} groups={scan.groups}"
        detail = "hidden" if hidden else counts
        if scan.limited:
            detail += " limit-reached"
        self.shape_counts.append(
            {
                "slide": number,
                "shapes": scan.shapes,
                "connectors": scan.connectors,
                "groups": scan.groups,
            }
        )
        self.units.append(
            UnitStatus(
                kind="slide",
                index=number,
                status=status,
                text_items=scan.text_items,
                tables=scan.tables,
                images=scan.images,
                detail=detail,
            )
        )


def _failed(document: str, message: str) -> DocumentContent:
    return DocumentContent(
        format="pptx",
        status=ExtractionStatus.FAILED,
        errors=[
            TechnicalError(
                code="PPTX_CORRUPT",
                message=message,
                source=SourceLocation(document=document),
            )
        ],
    )


def extract_pptx(
    data: bytes, document: str, limits: ExtractionLimits = DEFAULT_LIMITS
) -> DocumentContent:
    """Read a .pptx from bytes. Never touches the filesystem and never raises on bad input."""
    try:
        prs = Presentation(io.BytesIO(data))
        slides = list(prs.slides)
    except Exception as exc:
        return _failed(
            document,
            f"PPTX package could not be opened ({type(exc).__name__}).",
        )

    reader = _Reader(document, limits)
    for number, slide in enumerate(slides, start=1):
        reader.read_slide(number, slide)

    failed = any(unit.status == "FAILED" for unit in reader.units)
    status = ExtractionStatus.PARTIAL if failed or reader.errors else ExtractionStatus.COMPLETED
    metadata: dict[str, Any] = {
        "title": _core_property(prs, "title"),
        "author": _core_property(prs, "author"),
        "slide_count": len(slides),
        "layouts_used": reader.layouts,
        "hidden_slides": reader.hidden_slides,
        "slide_shape_counts": reader.shape_counts,
        "charts": reader.charts,
        "ole_objects": reader.ole_objects,
    }
    return DocumentContent(
        format="pptx",
        status=status,
        metadata=metadata,
        units=reader.units,
        blocks=reader.blocks,
        tables=reader.tables,
        images=reader.images,
        excluded=reader.excluded,
        errors=reader.errors,
    )
