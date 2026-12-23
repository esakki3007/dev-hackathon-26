"""Tests for the XLSX extractor. Synthetic workbooks are built in memory; the reference
workbook is used only when it exists under REFERENCE_DOCS_DIR."""

from __future__ import annotations

import datetime
import hashlib
import io
import os
import zipfile
from pathlib import Path

import pytest
from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.comments import Comment
from openpyxl.drawing.image import Image as XLImage
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet
from PIL import Image as PILImage

from app.extraction.base import DEFAULT_LIMITS, ExtractionLimits
from app.extraction.models import DocumentContent, ExtractionMethod, ExtractionStatus
from app.extraction.xlsx import extract_xlsx

REFERENCE_DIR = Path(
    os.environ.get("REFERENCE_DOCS_DIR", Path(__file__).resolve().parents[3] / "docs" / "reference")
)
REFERENCE_FILE = REFERENCE_DIR / "PlanBuild_Vision_Hackathon_Test_Data_Completed.xlsx"
requires_reference = pytest.mark.skipif(
    not REFERENCE_FILE.exists(), reason=f"reference workbook not found: {REFERENCE_FILE}"
)

EXPECTED_SHEETS = [
    "README",
    "Plan_Cases",
    "Phoenix_CPs",
    "Phoenix_VISBEN",
    "Zeus_Current",
    "SIT_State_Rules",
    "Model_CP",
    "Business_Rules",
    "Phoenix_Screens1",
    "Pheonic_Screen Mapping",
]


# --- helpers -----------------------------------------------------------------------------


def _save(wb: Workbook) -> bytes:
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _png(width: int = 10, height: int = 20) -> bytes:
    buffer = io.BytesIO()
    PILImage.new("RGB", (width, height), "red").save(buffer, "PNG")
    return buffer.getvalue()


def _cell(doc: DocumentContent, sheet: str, coordinate: str):
    matches = [c for c in doc.cells if c.sheet == sheet and c.coordinate == coordinate]
    assert len(matches) == 1, f"expected one cell {sheet}!{coordinate}, found {len(matches)}"
    return matches[0]


def _sheet(doc: DocumentContent, name: str):
    return next(s for s in doc.sheets if s.name == name)


def _error_codes(doc: DocumentContent) -> list[str]:
    return [e.code for e in doc.errors]


def _non_empty_count(ws: Worksheet) -> int:
    return sum(1 for row in ws.iter_rows() for c in row if c.value is not None and c.value != "")


def _with_cached_value(data: bytes, sheet_part: str, coordinate: str, value: str) -> bytes:
    """Insert a cached <v> for a formula cell, as Excel would store after calculating."""
    root = etree.fromstring(zipfile.ZipFile(io.BytesIO(data)).read(sheet_part))
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    for cell in root.iter(f"{ns}c"):
        if cell.get("r") == coordinate:
            value_node = cell.find(f"{ns}v")
            if value_node is None:
                value_node = etree.SubElement(cell, f"{ns}v")
            value_node.text = value
    patched = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(out, "w") as target:
        for item in source.infolist():
            payload = patched if item.filename == sheet_part else source.read(item.filename)
            target.writestr(item.filename, payload)
    return out.getvalue()


@pytest.fixture(scope="module")
def reference() -> tuple[bytes, DocumentContent]:
    data = REFERENCE_FILE.read_bytes()
    return data, extract_xlsx(data, REFERENCE_FILE.name)


# --- reference workbook ------------------------------------------------------------------


@requires_reference
def test_reference_sheet_names_and_visibility(reference) -> None:
    data, doc = reference
    independent = load_workbook(io.BytesIO(data)).worksheets
    assert [s.name for s in doc.sheets] == EXPECTED_SHEETS
    assert [s.title for s in independent] == EXPECTED_SHEETS
    assert all(s.state == "visible" for s in doc.sheets)
    assert doc.status == ExtractionStatus.COMPLETED
    assert doc.errors == []


@requires_reference
def test_reference_plan_cases_header_and_values(reference) -> None:
    _, doc = reference
    table = next(t for t in doc.tables if t.source.sheet == "Plan_Cases")
    assert table.method == ExtractionMethod.XLSX_CELL
    assert table.headers is not None
    assert table.headers[:3] == ["Case_ID", "Plan_Number", "Planholder"]
    assert len(table.headers) == 26
    assert len(table.rows) == 25
    assert all(len(row) == 26 for row in table.rows)

    assert _cell(doc, "Plan_Cases", "A2").raw_value == "PB-001"
    b2 = _cell(doc, "Plan_Cases", "B2")
    assert b2.raw_value == "90000100"
    assert b2.data_type == "s"

    anniversary_col = table.headers.index("Anniversary_Date") + 1
    anniversary = _cell(doc, "Plan_Cases", f"{get_column_letter(anniversary_col)}2")
    assert anniversary.column == anniversary_col
    assert anniversary.raw_value == "2027-12-01"


@requires_reference
def test_reference_phoenix_cps_leading_zeros(reference) -> None:
    _, doc = reference
    table = next(t for t in doc.tables if t.source.sheet == "Phoenix_CPs")
    assert table.headers is not None
    cp_col = table.headers.index("CP_No") + 1
    rgo_col = table.headers.index("RGO") + 1
    assert _cell(doc, "Phoenix_CPs", f"{get_column_letter(cp_col)}2").raw_value == "01"
    assert _cell(doc, "Phoenix_CPs", f"{get_column_letter(rgo_col)}2").raw_value == "013"


@requires_reference
def test_reference_business_rules_fourteen_rows(reference) -> None:
    data, doc = reference
    table = next(t for t in doc.tables if t.source.sheet == "Business_Rules")
    rule_ids = [row[0] for row in table.rows if row[0].startswith("VIS-R")]
    expected = [f"VIS-R{i:02d}" for i in range(1, 15)]
    assert rule_ids == expected
    ws = load_workbook(io.BytesIO(data))["Business_Rules"]
    independent = [
        ws.cell(row=r, column=1).value
        for r in range(1, ws.max_row + 1)
        if str(ws.cell(row=r, column=1).value or "").startswith("VIS-R")
    ]
    assert rule_ids == independent


@requires_reference
def test_reference_has_no_formulas(reference) -> None:
    data, doc = reference
    assert sum(1 for c in doc.cells if c.formula is not None) == 0
    independent = load_workbook(io.BytesIO(data))
    formula_count = sum(
        1
        for ws in independent.worksheets
        for row in ws.iter_rows()
        for c in row
        if c.data_type == "f"
    )
    assert formula_count == 0


@requires_reference
def test_reference_screen_mapping_image(reference) -> None:
    data, doc = reference
    sheet = _sheet(doc, "Pheonic_Screen Mapping")
    assert sheet.image_count == 1
    assert len(doc.images) == 1
    image = doc.images[0]
    assert image.source.sheet == "Pheonic_Screen Mapping"
    assert image.anchor == "B1:E26"
    assert image.format == "png"
    assert (image.width, image.height) == (394, 762)
    assert image.status == "NEEDS_OCR"
    assert image.size_bytes > 0
    assert image.sha256 == hashlib.sha256(_media_bytes(data)).hexdigest()


def _media_bytes(data: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        media = [n for n in archive.namelist() if n.startswith("xl/media/")]
        assert len(media) == 1
        return archive.read(media[0])


@requires_reference
def test_reference_counts_match_independent_read(reference) -> None:
    data, doc = reference
    independent = load_workbook(io.BytesIO(data))
    for ws in independent.worksheets:
        info = _sheet(doc, ws.title)
        assert info.cell_count == _non_empty_count(ws), ws.title
        assert info.max_row == ws.max_row
        assert info.max_column == ws.max_column
        assert info.dimensions == ws.dimensions
        assert info.truncated is False
    assert len(doc.cells) == sum(s.cell_count for s in doc.sheets)
    assert doc.fields == []


@requires_reference
def test_reference_units_and_metadata(reference) -> None:
    _, doc = reference
    by_index = {u.index: u for u in doc.units}
    assert by_index["Pheonic_Screen Mapping"].status == "EMPTY"
    assert by_index["Pheonic_Screen Mapping"].images == 1
    assert by_index["Plan_Cases"].status == "COMPLETED"
    assert by_index["Plan_Cases"].text_items == _sheet(doc, "Plan_Cases").cell_count
    assert doc.metadata["sheet_count"] == 10
    assert doc.metadata["hidden_sheet_count"] == 0
    assert doc.metadata["active_sheet"] == "Pheonic_Screen Mapping"


# --- synthetic workbooks -----------------------------------------------------------------


def test_hidden_and_very_hidden_sheets_recorded_in_order() -> None:
    wb = Workbook()
    wb.active.title = "Visible"
    wb["Visible"]["A1"] = "a"
    hidden = wb.create_sheet("Hidden")
    hidden.sheet_state = "hidden"
    hidden["A1"] = "b"
    very = wb.create_sheet("VeryHidden")
    very.sheet_state = "veryHidden"
    very["A1"] = "c"

    doc = extract_xlsx(_save(wb), "synthetic.xlsx")

    assert [s.name for s in doc.sheets] == ["Visible", "Hidden", "VeryHidden"]
    assert [s.state for s in doc.sheets] == ["visible", "hidden", "veryHidden"]
    assert doc.metadata["hidden_sheet_count"] == 2
    assert {c.sheet for c in doc.cells} == {"Visible", "Hidden", "VeryHidden"}
    assert doc.status == ExtractionStatus.COMPLETED


def test_formula_cell_keeps_formula_without_cached_value() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Calc"
    ws["A1"] = 2
    ws["A2"] = "=A1*2"
    doc = extract_xlsx(_save(wb), "formula.xlsx")

    formula = _cell(doc, "Calc", "A2")
    assert formula.formula == "=A1*2"
    assert formula.data_type == "f"
    assert formula.cached_value is None
    assert formula.raw_value == "=A1*2"
    plain = _cell(doc, "Calc", "A1")
    assert plain.formula is None
    assert plain.raw_value == "2"


def test_cached_value_read_from_data_only_load() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Calc"
    ws["A1"] = 2
    ws["A2"] = "=A1*2"
    data = _with_cached_value(_save(wb), "xl/worksheets/sheet1.xml", "A2", "4")

    doc = extract_xlsx(data, "cached.xlsx")

    formula = _cell(doc, "Calc", "A2")
    assert formula.formula == "=A1*2"
    assert formula.cached_value == "4"


def test_leading_zeros_kept_and_numbers_stringified() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Codes"
    ws["A1"] = "01"
    ws["B1"] = "013"
    ws["C1"] = "90000100"
    ws["D1"] = 15.0
    ws["E1"] = 1.5
    ws["F1"] = 42
    doc = extract_xlsx(_save(wb), "codes.xlsx")

    assert _cell(doc, "Codes", "A1").raw_value == "01"
    assert _cell(doc, "Codes", "B1").raw_value == "013"
    assert _cell(doc, "Codes", "C1").raw_value == "90000100"
    assert _cell(doc, "Codes", "C1").data_type == "s"
    assert _cell(doc, "Codes", "D1").raw_value == "15"
    assert _cell(doc, "Codes", "E1").raw_value == "1.5"
    assert _cell(doc, "Codes", "F1").raw_value == "42"


def test_dates_booleans_and_empty_strings() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Types"
    ws["A1"] = datetime.datetime(2027, 12, 1)
    ws["A2"] = datetime.datetime(2027, 12, 1, 13, 45, 10)
    ws["A3"] = True
    ws["A4"] = False
    ws["A5"] = ""
    ws["B5"] = "kept"
    doc = extract_xlsx(_save(wb), "types.xlsx")

    assert _cell(doc, "Types", "A1").raw_value == "2027-12-01"
    assert _cell(doc, "Types", "A2").raw_value == "2027-12-01T13:45:10"
    assert _cell(doc, "Types", "A3").raw_value == "TRUE"
    assert _cell(doc, "Types", "A4").raw_value == "FALSE"
    assert _cell(doc, "Types", "A1").number_format.lower().startswith(("yy", "d", "m"))
    coordinates = {c.coordinate for c in doc.cells}
    assert "A5" not in coordinates
    assert "B5" in coordinates


def test_merged_ranges_listed() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Merged"
    ws["A1"] = "title"
    ws.merge_cells("A1:B1")
    doc = extract_xlsx(_save(wb), "merged.xlsx")

    assert _sheet(doc, "Merged").merged_ranges == ["A1:B1"]


def test_comment_emitted_as_text_block() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Notes"
    ws["A1"] = "value"
    ws["A1"].comment = Comment("Check this value", "tester")
    doc = extract_xlsx(_save(wb), "comment.xlsx")

    assert len(doc.blocks) == 1
    block = doc.blocks[0]
    assert block.kind == "text"
    assert block.text == "Check this value"
    assert block.method == ExtractionMethod.XLSX_CELL
    assert block.source.sheet == "Notes"
    assert block.source.cell == "A1"


def test_embedded_png_reported_as_needs_ocr() -> None:
    png = _png(10, 20)
    wb = Workbook()
    ws = wb.active
    ws.title = "Picture"
    ws.add_image(XLImage(io.BytesIO(png)), "B2")
    doc = extract_xlsx(_save(wb), "picture.xlsx")

    assert len(doc.images) == 1
    image = doc.images[0]
    assert image.source.sheet == "Picture"
    assert image.anchor == "B2"
    assert image.format == "png"
    assert (image.width, image.height) == (10, 20)
    assert image.status == "NEEDS_OCR"
    assert image.sha256 == hashlib.sha256(png).hexdigest()
    assert _sheet(doc, "Picture").image_count == 1
    unit = next(u for u in doc.units if u.index == "Picture")
    assert unit.images == 1


def test_chart_reported_as_excluded_with_title() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    for row in range(1, 4):
        ws.cell(row=row, column=1, value=row)
    chart = BarChart()
    chart.title = "Quarterly Volumes"
    chart.add_data(Reference(ws, min_col=1, min_row=1, max_row=3))
    ws.add_chart(chart, "C2")
    doc = extract_xlsx(_save(wb), "chart.xlsx")

    charts = [e for e in doc.excluded if e.reason == "chart"]
    assert len(charts) == 1
    assert charts[0].source.sheet == "Data"
    assert "Quarterly Volumes" in (charts[0].source.shape or "")


def test_data_validation_count_and_defined_names_in_metadata() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Form"
    ws["A1"] = "pick"
    validation = DataValidation(type="list", formula1='"Yes,No"')
    ws.add_data_validation(validation)
    validation.add("B1")
    wb.defined_names["TaxRate"] = DefinedName("TaxRate", attr_text="Form!$A$1")
    doc = extract_xlsx(_save(wb), "validation.xlsx")

    assert doc.metadata["data_validations"] == {"Form": 1}
    assert "TaxRate" in doc.metadata["defined_names"]


def test_workbook_metadata_fields() -> None:
    wb = Workbook()
    wb.active.title = "First"
    wb["First"]["A1"] = "x"
    second = wb.create_sheet("Second")
    second["A1"] = "y"
    second.sheet_state = "hidden"
    wb.active = 0
    wb.properties.creator = "Test Author"
    wb.properties.title = "Test Title"
    doc = extract_xlsx(_save(wb), "meta.xlsx")

    assert doc.metadata["sheet_count"] == 2
    assert doc.metadata["hidden_sheet_count"] == 1
    assert doc.metadata["active_sheet"] == "First"
    assert doc.metadata["creator"] == "Test Author"
    assert doc.metadata["title"] == "Test Title"


def test_header_row_and_blank_rows_stay_aligned() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Table"
    ws["A1"] = "Name"
    ws["B1"] = "Code"
    ws["A2"] = "x"
    ws["B2"] = "01"
    ws["A4"] = "y"
    ws["B4"] = "013"
    doc = extract_xlsx(_save(wb), "table.xlsx")

    table = next(t for t in doc.tables if t.source.sheet == "Table")
    assert table.headers == ["Name", "Code"]
    assert table.rows == [["x", "01"], ["", ""], ["y", "013"]]
    assert table.method == ExtractionMethod.XLSX_CELL


def test_no_header_when_first_row_is_not_all_text() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Numeric"
    ws["A1"] = 5
    ws["B1"] = "label"
    doc = extract_xlsx(_save(wb), "numeric.xlsx")

    table = next(t for t in doc.tables if t.source.sheet == "Numeric")
    assert table.headers is None
    assert table.rows == [["5", "label"]]


def test_unit_status_completed_and_empty() -> None:
    wb = Workbook()
    filled = wb.active
    filled.title = "Filled"
    filled["A1"] = "a"
    filled["A2"] = "b"
    wb.create_sheet("Blank")
    doc = extract_xlsx(_save(wb), "units.xlsx")

    by_index = {u.index: u for u in doc.units}
    assert by_index["Filled"].status == "COMPLETED"
    assert by_index["Filled"].text_items == 2
    assert by_index["Blank"].status == "EMPTY"
    assert by_index["Blank"].text_items == 0
    assert _sheet(doc, "Blank").cell_count == 0
    assert all(t.rows == [] for t in doc.tables if t.source.sheet == "Blank")


def test_cell_limit_truncates_with_partial_status() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Big"
    for row in range(1, 6):
        ws.cell(row=row, column=1, value=f"v{row}")
    doc = extract_xlsx(_save(wb), "big.xlsx", ExtractionLimits(max_sheet_cells=3))

    info = _sheet(doc, "Big")
    assert info.truncated is True
    assert info.cell_count == 3
    assert [c.raw_value for c in doc.cells] == ["v1", "v2", "v3"]
    assert doc.status == ExtractionStatus.PARTIAL
    truncated = [e for e in doc.errors if e.code == "XLSX_SHEET_TRUNCATED"]
    assert len(truncated) == 1
    assert truncated[0].source is not None
    assert truncated[0].source.sheet == "Big"


def test_cell_limit_not_triggered_at_exact_limit() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Exact"
    for row in range(1, 4):
        ws.cell(row=row, column=1, value=f"v{row}")
    doc = extract_xlsx(_save(wb), "exact.xlsx", ExtractionLimits(max_sheet_cells=3))

    assert _sheet(doc, "Exact").truncated is False
    assert doc.status == ExtractionStatus.COMPLETED


def test_sheet_limit_skips_extra_sheets_with_partial_status() -> None:
    wb = Workbook()
    wb.active.title = "One"
    wb["One"]["A1"] = "1"
    wb.create_sheet("Two")["A1"] = "2"
    doc = extract_xlsx(_save(wb), "sheets.xlsx", ExtractionLimits(max_sheets=1))

    assert [s.name for s in doc.sheets] == ["One"]
    assert "XLSX_SHEETS_TRUNCATED" in _error_codes(doc)
    assert doc.status == ExtractionStatus.PARTIAL
    skipped = next(u for u in doc.units if u.index == "Two")
    assert skipped.status == "SKIPPED"


def test_default_limits_do_not_truncate_small_workbook() -> None:
    wb = Workbook()
    wb.active["A1"] = "x"
    doc = extract_xlsx(_save(wb), "small.xlsx", DEFAULT_LIMITS)

    assert doc.status == ExtractionStatus.COMPLETED
    assert doc.errors == []


def test_bytes_that_are_not_a_zip_fail_with_corrupt_code() -> None:
    doc = extract_xlsx(b"this is not a workbook", "broken.xlsx")

    assert doc.status == ExtractionStatus.FAILED
    assert _error_codes(doc) == ["XLSX_CORRUPT"]
    assert doc.cells == []


def test_empty_bytes_fail_without_raising() -> None:
    doc = extract_xlsx(b"", "empty.xlsx")

    assert doc.status == ExtractionStatus.FAILED
    assert _error_codes(doc) == ["XLSX_CORRUPT"]


def test_zip_without_workbook_part_fails_with_corrupt_code() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("readme.txt", "not a spreadsheet")
    doc = extract_xlsx(buffer.getvalue(), "docx-like.xlsx")

    assert doc.status == ExtractionStatus.FAILED
    assert _error_codes(doc) == ["XLSX_CORRUPT"]


def test_encrypted_ole_container_fails_with_encrypted_code() -> None:
    ole_header = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 504
    streams = "EncryptionInfo".encode("utf-16-le") + "EncryptedPackage".encode("utf-16-le")
    doc = extract_xlsx(ole_header + streams, "locked.xlsx")

    assert doc.status == ExtractionStatus.FAILED
    assert _error_codes(doc) == ["XLSX_ENCRYPTED"]


def test_legacy_ole_file_is_corrupt_not_encrypted() -> None:
    ole_header = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 504
    doc = extract_xlsx(ole_header, "old.xls")

    assert doc.status == ExtractionStatus.FAILED
    assert _error_codes(doc) == ["XLSX_CORRUPT"]


def test_extractor_never_emits_fields() -> None:
    wb = Workbook()
    wb.active["A1"] = "Label"
    wb.active["B1"] = "Value"
    doc = extract_xlsx(_save(wb), "fields.xlsx")

    assert doc.fields == []
    assert doc.format == "xlsx"
