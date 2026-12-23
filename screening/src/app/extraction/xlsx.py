"""XLSX extractor: reads every worksheet of an .xlsx workbook from bytes.

The workbook is loaded twice with openpyxl (formulas, then cached values). Drawings, charts
and media are read straight from the zip package because openpyxl does not expose them.
This layer only reads. It never interprets content and never touches the filesystem.
"""

from __future__ import annotations

import datetime
import io
import posixpath
import re
import warnings
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from lxml import etree
from openpyxl import load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from app.extraction.base import DEFAULT_LIMITS, ExtractionLimits, image_metadata
from app.extraction.models import (
    ContentBlock,
    DocumentContent,
    ExcludedContent,
    ExtractedCell,
    ExtractedImage,
    ExtractedTable,
    ExtractionMethod,
    ExtractionStatus,
    SheetInfo,
    SourceLocation,
    TechnicalError,
    UnitStatus,
)

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
_ANCHOR_KINDS = frozenset({"twoCellAnchor", "oneCellAnchor", "absoluteAnchor"})
_CHART_MIME = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
_CHART_PART = re.compile(r"^xl/charts/chart\d+\.xml$")
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# Parser that never fetches external entities or network resources.
_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)


class _FatalError(Exception):
    """A document-level failure: the workbook cannot be read at all."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class _SheetRead:
    cells: list[ExtractedCell]
    blocks: list[ContentBlock]
    table: ExtractedTable
    truncated: bool


@dataclass
class _DrawingSink:
    document: str
    parts: set[str]
    wanted: set[str]
    max_images: int
    images: dict[str, list[ExtractedImage]] = field(default_factory=dict)
    excluded: list[ExcludedContent] = field(default_factory=list)
    errors: list[TechnicalError] = field(default_factory=list)
    charted: set[str] = field(default_factory=set)
    image_total: int = 0
    images_over_limit: int = 0


def extract_xlsx(
    data: bytes, document: str, limits: ExtractionLimits = DEFAULT_LIMITS
) -> DocumentContent:
    """Read every sheet of an .xlsx workbook. Never raises; failures come back as FAILED."""
    try:
        return _extract(data, document, limits)
    except _FatalError as exc:
        return _failed(exc.code, exc.message)
    except Exception as exc:  # the extractor must not raise on bad input
        return _failed(
            "XLSX_READ_ERROR", f"unexpected error reading workbook: {type(exc).__name__}"
        )


def _failed(code: str, message: str) -> DocumentContent:
    return DocumentContent(
        format="xlsx",
        status=ExtractionStatus.FAILED,
        errors=[TechnicalError(code=code, message=message)],
    )


def _extract(data: bytes, document: str, limits: ExtractionLimits) -> DocumentContent:
    with _open_archive(data) as archive:
        wb_f, wb_v, openpyxl_warnings = _load_workbooks(data)
        names = list(wb_f.sheetnames)
        sheet_parts = _sheet_parts(archive)
        read_names = names[: limits.max_sheets]
        skipped_names = names[limits.max_sheets :]

        drawings = _read_drawings(
            archive, sheet_parts, set(read_names), document, limits.max_images_per_document
        )

        errors: list[TechnicalError] = list(drawings.errors)
        units: list[UnitStatus] = []
        sheets: list[SheetInfo] = []
        cells: list[ExtractedCell] = []
        blocks: list[ContentBlock] = []
        tables: list[ExtractedTable] = []
        excluded: list[ExcludedContent] = list(drawings.excluded)
        images: list[ExtractedImage] = []

        for name in read_names:
            ws_f = wb_f[name]
            if not isinstance(ws_f, Worksheet):
                excluded.append(
                    ExcludedContent(
                        source=SourceLocation(document=document, sheet=name),
                        reason="chartsheet",
                    )
                )
                units.append(
                    UnitStatus(
                        kind="sheet",
                        index=name,
                        status="SKIPPED",
                        detail="chartsheet; its charts are reported as excluded",
                    )
                )
                continue
            try:
                read = _read_sheet(document, name, ws_f, wb_v[name], limits.max_sheet_cells)
            except Exception as exc:  # one broken sheet must not hide the others
                errors.append(
                    TechnicalError(
                        code="XLSX_SHEET_READ_ERROR",
                        message=f"sheet {name!r} could not be read: {type(exc).__name__}",
                        source=SourceLocation(document=document, sheet=name),
                    )
                )
                units.append(UnitStatus(kind="sheet", index=name, status="FAILED", detail=str(exc)))
                continue

            sheet_images = drawings.images.get(name, [])
            cell_count = len(read.cells)
            sheets.append(
                SheetInfo(
                    name=name,
                    state=ws_f.sheet_state,
                    dimensions=ws_f.dimensions,
                    max_row=ws_f.max_row,
                    max_column=ws_f.max_column,
                    merged_ranges=sorted(str(r) for r in ws_f.merged_cells.ranges),
                    image_count=len(sheet_images),
                    cell_count=cell_count,
                    truncated=read.truncated,
                )
            )
            cells.extend(read.cells)
            blocks.extend(read.blocks)
            tables.append(read.table)
            images.extend(sheet_images)

            detail = None
            if read.truncated:
                status = "SKIPPED"
                detail = f"partially read: stopped at max_sheet_cells={limits.max_sheet_cells}"
                errors.append(
                    TechnicalError(
                        code="XLSX_SHEET_TRUNCATED",
                        message=(
                            f"sheet {name!r} has more than {limits.max_sheet_cells} non-empty "
                            "cells; only the first ones were read"
                        ),
                        source=SourceLocation(document=document, sheet=name),
                    )
                )
            elif cell_count == 0:
                status = "EMPTY"
            else:
                status = "COMPLETED"
            units.append(
                UnitStatus(
                    kind="sheet",
                    index=name,
                    status=status,
                    text_items=cell_count,
                    tables=1,
                    images=len(sheet_images),
                    detail=detail,
                )
            )

        for name in skipped_names:
            units.append(
                UnitStatus(
                    kind="sheet",
                    index=name,
                    status="SKIPPED",
                    detail=f"not read: beyond limits.max_sheets={limits.max_sheets}",
                )
            )
        if skipped_names:
            errors.append(
                TechnicalError(
                    code="XLSX_SHEETS_TRUNCATED",
                    message=(
                        f"workbook has {len(names)} sheets; only the first "
                        f"{limits.max_sheets} were read"
                    ),
                    source=SourceLocation(document=document),
                )
            )
        for image in images:
            if image.status == "UNREADABLE":
                errors.append(
                    TechnicalError(
                        code="XLSX_IMAGE_UNREADABLE",
                        message="embedded image could not be decoded from its header",
                        source=image.source,
                    )
                )

        metadata = _workbook_metadata(wb_f, wb_v, names, openpyxl_warnings)
        return DocumentContent(
            format="xlsx",
            status=ExtractionStatus.PARTIAL if errors else ExtractionStatus.COMPLETED,
            metadata=metadata,
            units=units,
            blocks=blocks,
            tables=tables,
            images=images,
            sheets=sheets,
            cells=cells,
            excluded=excluded,
            errors=errors,
        )


def _open_archive(data: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        if data[:8] == _OLE_MAGIC:
            if _is_encrypted_container(data):
                raise _FatalError(
                    "XLSX_ENCRYPTED", "workbook is encrypted or password-protected; not read"
                ) from exc
            raise _FatalError(
                "XLSX_CORRUPT", "file is an OLE document, not an .xlsx package (legacy or damaged)"
            ) from exc
        raise _FatalError("XLSX_CORRUPT", "file is not a zip-based .xlsx package") from exc


def _is_encrypted_container(data: bytes) -> bool:
    # An encrypted OOXML file is an OLE container whose directory holds these stream names.
    return any(name.encode("utf-16-le") in data for name in ("EncryptedPackage", "EncryptionInfo"))


def _load_workbooks(data: bytes) -> tuple[Any, Any, list[str]]:
    """Load formulas and cached values. Returns the openpyxl warnings for metadata."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            wb_f = load_workbook(io.BytesIO(data), data_only=False)
            wb_v = load_workbook(io.BytesIO(data), data_only=True)
        except Exception as exc:
            message = str(exc)
            if "encrypt" in message.lower() or "password" in message.lower():
                raise _FatalError(
                    "XLSX_ENCRYPTED", "workbook is encrypted or password-protected"
                ) from exc
            raise _FatalError(
                "XLSX_CORRUPT", f"openpyxl could not load the workbook: {type(exc).__name__}"
            ) from exc
    messages = sorted({str(item.message) for item in caught})
    return wb_f, wb_v, messages


def _read_sheet(
    document: str, name: str, ws_f: Worksheet, ws_v: Worksheet, limit: int
) -> _SheetRead:
    cells: list[ExtractedCell] = []
    blocks: list[ContentBlock] = []
    grid: dict[tuple[int, int], str] = {}
    first_row: dict[int, Any] = {}
    last_row = 0
    truncated = False

    for cell in _iter_cells(ws_f):
        value_cell = ws_v.cell(row=cell.row, column=cell.column)
        last_row = cell.row
        raw = cell.value
        empty = raw is None or raw == ""
        if not empty and len(cells) >= limit:
            truncated = True
            break

        cached_text = _value_text(value_cell.value)
        if cached_text is not None:
            grid[(cell.row, cell.column)] = cached_text
        if cell.row == 1:
            first_row[cell.column] = value_cell.value

        comment = cell.comment
        if comment is not None and comment.text:
            blocks.append(
                ContentBlock(
                    kind="text",
                    text=comment.text,
                    method=ExtractionMethod.XLSX_CELL,
                    source=SourceLocation(document=document, sheet=name, cell=cell.coordinate),
                )
            )

        if empty:
            continue
        is_formula = cell.data_type == "f"
        formula = _formula_text(raw) if is_formula else None
        cells.append(
            ExtractedCell(
                sheet=name,
                coordinate=cell.coordinate,
                row=cell.row,
                column=cell.column,
                raw_value=formula if is_formula else _value_text(raw),
                data_type=cell.data_type,
                formula=formula,
                cached_value=cached_text,
                number_format=cell.number_format,
            )
        )

    width = ws_f.max_column
    headers = _header_row(first_row, width)
    rows: list[list[str]] = []
    if cells:
        start = 2 if headers is not None else 1
        for row_index in range(start, last_row + 1):
            rows.append([grid.get((row_index, col), "") for col in range(1, width + 1)])
        # Trailing rows with no content (styled but empty) carry no data.
        while rows and all(value == "" for value in rows[-1]):
            rows.pop()

    table = ExtractedTable(
        source=SourceLocation(document=document, sheet=name, table=0),
        headers=headers,
        rows=rows,
        method=ExtractionMethod.XLSX_CELL,
    )
    return _SheetRead(cells=cells, blocks=blocks, table=table, truncated=truncated)


def _iter_cells(ws: Worksheet) -> Iterator[Cell]:
    for row in ws.iter_rows():
        yield from row


def _header_row(first_row: dict[int, Any], width: int) -> list[str] | None:
    """The first row is a header only when every column holds a non-empty string."""
    if width < 1:
        return None
    headers: list[str] = []
    for column in range(1, width + 1):
        value = first_row.get(column)
        if not isinstance(value, str) or value.strip() == "":
            return None
        headers.append(value)
    return headers


def _formula_text(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    text = getattr(value, "text", None)  # openpyxl ArrayFormula keeps its text here
    return text if isinstance(text, str) else None


def _value_text(value: Any) -> str | None:
    """Stored value as text. Identifiers stay as stored; no business conversion."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime.datetime):
        date_part = _date_text(value.year, value.month, value.day)
        if value.hour == 0 and value.minute == 0 and value.second == 0:
            return date_part
        return f"{date_part}T{_time_text(value.hour, value.minute, value.second)}"
    if isinstance(value, datetime.date):
        return _date_text(value.year, value.month, value.day)
    if isinstance(value, datetime.time):
        return _time_text(value.hour, value.minute, value.second)
    if isinstance(value, datetime.timedelta):
        total = int(value.total_seconds())
        sign = "-" if total < 0 else ""
        total = abs(total)
        return f"{sign}{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    text = _formula_text(value)
    return text if text is not None else str(value)


def _date_text(year: int, month: int, day: int) -> str:
    return f"{year:04d}-{month:02d}-{day:02d}"


def _time_text(hour: int, minute: int, second: int) -> str:
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def _workbook_metadata(
    wb_f: Any, wb_v: Any, names: list[str], openpyxl_warnings: list[str]
) -> dict[str, Any]:
    defined = list(wb_f.defined_names.keys())
    validations: dict[str, int] = {}
    for name in names:
        ws = wb_f[name]
        if isinstance(ws, Worksheet):
            validations[name] = len(ws.data_validations.dataValidation)
            defined.extend(f"{name}!{local}" for local in ws.defined_names)
    active = None
    try:
        active_sheet = wb_v.active
        active = getattr(active_sheet, "title", None)
    except IndexError:
        active = None
    hidden = sum(1 for name in names if getattr(wb_f[name], "sheet_state", "visible") != "visible")
    return {
        "sheet_count": len(names),
        "hidden_sheet_count": hidden,
        "active_sheet": active,
        "creator": wb_v.properties.creator,
        "title": wb_v.properties.title,
        "defined_names": defined,
        "data_validations": validations,
        "openpyxl_warnings": openpyxl_warnings,
    }


# --- package parts: sheets, relationships, drawings, charts -------------------------------


def _parse(archive: zipfile.ZipFile, part: str) -> etree._Element:
    return etree.fromstring(archive.read(part), _XML_PARSER)


def _resolve(base_dir: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    return posixpath.normpath(posixpath.join(base_dir, target))


def _rels_of(archive: zipfile.ZipFile, part: str) -> list[tuple[str, str, str]]:
    """(Id, Type, resolved target) for every internal relationship of a package part."""
    rels_part = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
    if rels_part not in archive.namelist():
        return []
    out: list[tuple[str, str, str]] = []
    for rel in _parse(archive, rels_part).iter(f"{{{_NS_PKG_REL}}}Relationship"):
        if rel.get("TargetMode") == "External":
            continue
        target = _resolve(posixpath.dirname(part), rel.get("Target", ""))
        out.append((rel.get("Id", ""), rel.get("Type", ""), target))
    return out


def _sheet_parts(archive: zipfile.ZipFile) -> list[tuple[str, str | None]]:
    """Sheet name and package part for each sheet, in workbook order."""
    root = _parse(archive, "xl/workbook.xml")
    rels = {rid: target for rid, _type, target in _rels_of(archive, "xl/workbook.xml")}
    return [
        (node.get("name", ""), rels.get(node.get(f"{{{_NS_REL}}}id", "")))
        for node in root.iter(f"{{{_NS_MAIN}}}sheet")
    ]


def _read_drawings(
    archive: zipfile.ZipFile,
    sheet_parts: list[tuple[str, str | None]],
    wanted: set[str],
    document: str,
    max_images: int,
) -> _DrawingSink:
    sink = _DrawingSink(
        document=document, parts=set(archive.namelist()), wanted=wanted, max_images=max_images
    )
    for sheet, sheet_part in sheet_parts:
        if sheet_part is None:
            continue
        for _rid, rel_type, target in _rels_of(archive, sheet_part):
            if rel_type.endswith("/drawing"):
                _read_drawing_part(archive, target, sheet, sink)
    for part in sorted(sink.parts):
        if _CHART_PART.match(part) and part not in sink.charted:
            _add_chart(archive, part, None, sink, shape=None)
    if sink.images_over_limit:
        sink.errors.append(
            TechnicalError(
                code="XLSX_IMAGES_TRUNCATED",
                message=f"{sink.images_over_limit} images not read: max_images={max_images}",
                source=SourceLocation(document=document),
            )
        )
    return sink


def _read_drawing_part(archive: zipfile.ZipFile, part: str, sheet: str, sink: _DrawingSink) -> None:
    try:
        root = _parse(archive, part)
        rels = {rid: target for rid, _type, target in _rels_of(archive, part)}
        for anchor in root:
            if not isinstance(anchor.tag, str):
                continue
            kind = etree.QName(anchor).localname
            if kind not in _ANCHOR_KINDS:
                continue
            anchor_range = _anchor_range(anchor, kind)
            for pic in anchor.iter(f"{{{_NS_XDR}}}pic"):
                _add_picture(archive, pic, rels, anchor_range, sheet, sink)
            for frame in anchor.iter(f"{{{_NS_XDR}}}graphicFrame"):
                chart = frame.find(f".//{{{_NS_C}}}chart")
                if chart is not None:
                    target = rels.get(chart.get(f"{{{_NS_REL}}}id", ""))
                    _add_chart(archive, target, sheet, sink, shape=_shape_name(frame))
    except (KeyError, ValueError, etree.LxmlError) as exc:
        sink.errors.append(
            TechnicalError(
                code="XLSX_DRAWING_UNREADABLE",
                message=f"{part} could not be parsed: {type(exc).__name__}",
                source=SourceLocation(document=sink.document, sheet=sheet),
            )
        )


def _anchor_range(anchor: etree._Element, kind: str) -> str | None:
    """Excel range covered by a drawing anchor, e.g. 'B1:E26'. Absolute anchors have none."""
    if kind == "absoluteAnchor":
        return None
    start_pos = _cell_position(anchor.find(f"{{{_NS_XDR}}}from"))
    if start_pos is None:
        return None
    start = _coordinate(*start_pos)
    if kind == "oneCellAnchor":
        return start
    end_pos = _cell_position(anchor.find(f"{{{_NS_XDR}}}to"))
    if end_pos is None:
        return start
    return f"{start}:{_coordinate(*end_pos)}"


def _cell_position(node: etree._Element | None) -> tuple[int, int] | None:
    if node is None:
        return None
    col = node.findtext(f"{{{_NS_XDR}}}col")
    row = node.findtext(f"{{{_NS_XDR}}}row")
    if col is None or row is None:
        return None
    return int(col), int(row)  # zero-based column, row


def _coordinate(col: int, row: int) -> str:
    return f"{get_column_letter(col + 1)}{row + 1}"


def _shape_name(node: etree._Element) -> str:
    props = node.find(f".//{{{_NS_XDR}}}cNvPr")
    return (props.get("name") if props is not None else None) or ""


def _add_picture(
    archive: zipfile.ZipFile,
    pic: etree._Element,
    rels: dict[str, str],
    anchor_range: str | None,
    sheet: str,
    sink: _DrawingSink,
) -> None:
    name = _shape_name(pic)
    blip = pic.find(f".//{{{_NS_A}}}blip")
    target = rels.get(blip.get(f"{{{_NS_REL}}}embed", "")) if blip is not None else None
    if target is None or target not in sink.parts:
        sink.errors.append(
            TechnicalError(
                code="XLSX_IMAGE_MISSING",
                message=f"picture {name!r} has no embedded media part",
                source=SourceLocation(document=sink.document, sheet=sheet),
            )
        )
        return
    if sheet not in sink.wanted:
        return
    if sink.image_total >= sink.max_images:
        sink.images_over_limit += 1
        return
    sink.images.setdefault(sheet, []).append(
        image_metadata(
            archive.read(target),
            document=sink.document,
            anchor=anchor_range,
            sheet=sheet,
            shape=name or None,
        )
    )
    sink.image_total += 1


def _add_chart(
    archive: zipfile.ZipFile,
    part: str | None,
    sheet: str | None,
    sink: _DrawingSink,
    shape: str | None,
) -> None:
    if part is None or part not in sink.parts:
        sink.errors.append(
            TechnicalError(
                code="XLSX_CHART_MISSING",
                message="chart reference has no chart part",
                source=SourceLocation(document=sink.document, sheet=sheet),
            )
        )
        return
    sink.charted.add(part)
    payload = archive.read(part)
    title = _chart_title(payload)
    label = shape or part
    if title:
        label = f'{label} "{title}"'
    sink.excluded.append(
        ExcludedContent(
            source=SourceLocation(document=sink.document, sheet=sheet, shape=label),
            reason="chart",
            mime_type=_CHART_MIME,
            size_bytes=len(payload),
        )
    )


def _chart_title(payload: bytes) -> str | None:
    try:
        root = etree.fromstring(payload, _XML_PARSER)
    except etree.LxmlError:
        return None
    title = root.find(f"{{{_NS_C}}}chart/{{{_NS_C}}}title")
    if title is None:
        return None
    text = "".join(node.text or "" for node in title.iter(f"{{{_NS_A}}}t")).strip()
    return text or None
