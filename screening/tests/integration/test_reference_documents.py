"""Extraction of the hackathon reference documents.

Workbook expectations are computed independently with openpyxl inside the tests, so the
extractor is checked against the file, not against itself. PDF expectations are the known
values printed in the two mock PB-001 PDFs.
Tests skip with a message when the reference folder is not present (REFERENCE_DOCS_DIR, default
docs/reference). The two mock PB-001 PDFs are in docs/reference."""

import os
from collections import Counter
from pathlib import Path

import openpyxl
import pytest

from app.extraction import normalize
from app.extraction.models import ExtractionStatus
from app.extraction.service import ExtractionService

FIXTURES = Path(__file__).resolve().parents[2] / "docs" / "reference"
REF = Path(os.environ.get("REFERENCE_DOCS_DIR", FIXTURES))
TEST_WORKBOOK = REF / "PlanBuild_Vision_Hackathon_Test_Data_Completed.xlsx"
SOP = REF / "SOP_PlanBuild_Vision_Completed.docx"
HTML = REF / "Plan Build Agent - Vision terms and terminology.html"
QA = REF / "Plan Build Agent Q & A.xlsx"
DECK_ASIS = REF / "Plan Build Process Map - AS-IS and TO-BE.pptx"
DECK_CONTEXT = REF / "Guardian_Plan_Build_Context_and_Process.pptx"
CASE_PROFILE_PDF = FIXTURES / "Mock_PB-001_Case_Profile.pdf"
SOLD_QUOTE_PDF = FIXTURES / "Mock_PB-001_Sold_Quote_Vision.pdf"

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
CASE_SHEETS = ["Plan_Cases", "Phoenix_CPs", "Phoenix_VISBEN", "Zeus_Current"]


def _need(path: Path):
    return pytest.mark.skipif(not path.exists(), reason=f"reference file not found: {path.name}")


def _independent_workbook():
    """Ground truth read directly with openpyxl, no extractor involved."""
    wb = openpyxl.load_workbook(TEST_WORKBOOK, data_only=True)
    truth = {"sheets": {}, "cases": {}}
    for ws in wb.worksheets:
        non_empty = sum(1 for row in ws.iter_rows() for c in row if c.value not in (None, ""))
        truth["sheets"][ws.title] = {"state": ws.sheet_state, "non_empty": non_empty}
    headers = [c.value for c in next(wb["Plan_Cases"].iter_rows(min_row=1, max_row=1))]
    truth["plan_cases_headers"] = headers
    for name in CASE_SHEETS:
        ws = wb[name]
        if "Case_ID" not in [c.value for c in ws[1]]:
            continue
        case_col = [c.value for c in ws[1]].index("Case_ID")
        for row in ws.iter_rows(min_row=2):
            cid = row[case_col].value
            if cid is None:
                continue
            filled = sum(1 for c in row if c.value not in (None, ""))
            truth["cases"].setdefault(cid, Counter())[name] += 1
            truth["cases"][cid][f"{name}#cells"] += filled
    return truth


@_need(TEST_WORKBOOK)
def test_workbook_sheet_inventory_matches_file():
    doc = ExtractionService().extract(
        TEST_WORKBOOK.read_bytes(), TEST_WORKBOOK.name, document_type="REFERENCE_WORKBOOK"
    )
    assert doc.extraction_status == ExtractionStatus.COMPLETED
    names = [s.name for s in doc.content.sheets]
    assert names == EXPECTED_SHEETS
    truth = _independent_workbook()
    for s in doc.content.sheets:
        assert s.state == truth["sheets"][s.name]["state"] == "visible"
        assert s.cell_count == truth["sheets"][s.name]["non_empty"], s.name
        assert s.truncated is False


@_need(TEST_WORKBOOK)
def test_every_non_empty_cell_is_captured_with_coordinate():
    doc = ExtractionService().extract(
        TEST_WORKBOOK.read_bytes(), TEST_WORKBOOK.name, document_type="REFERENCE_WORKBOOK"
    )
    coords = {(c.sheet, c.coordinate) for c in doc.content.cells}
    wb = openpyxl.load_workbook(TEST_WORKBOOK)
    missing = [
        (ws.title, c.coordinate)
        for ws in wb.worksheets
        for row in ws.iter_rows()
        for c in row
        if c.value not in (None, "") and (ws.title, c.coordinate) not in coords
    ]
    assert missing == []


@_need(TEST_WORKBOOK)
def test_leading_zero_identifiers_are_text_and_exact():
    doc = ExtractionService().extract(
        TEST_WORKBOOK.read_bytes(), TEST_WORKBOOK.name, document_type="REFERENCE_WORKBOOK"
    )
    cell = {(c.sheet, c.coordinate): c for c in doc.content.cells}
    assert cell[("Plan_Cases", "B2")].raw_value == "90000100"
    assert cell[("Phoenix_CPs", "D2")].raw_value == "01"  # CP_No
    assert cell[("Phoenix_CPs", "H2")].raw_value == "013"  # RGO
    assert cell[("Phoenix_CPs", "I2")].raw_value == "1101"  # Enroll_From_Date_1 (MMDD)


@_need(TEST_WORKBOOK)
def test_all_25_cases_extracted_with_completeness_per_case():
    truth = _independent_workbook()
    doc = ExtractionService().extract(
        TEST_WORKBOOK.read_bytes(), TEST_WORKBOOK.name, document_type="REFERENCE_WORKBOOK"
    )
    case_ids = sorted(truth["cases"])
    assert len(case_ids) == 25
    rows_by_case = {}
    for cid in case_ids:
        view = normalize.workbook_case_rows(doc, cid)
        rows_by_case[cid] = view
        expected = truth["cases"][cid]
        for sheet in CASE_SHEETS:
            if sheet not in view:
                assert expected[sheet] == 0, (cid, sheet)
                continue
            assert len(view[sheet]) == expected[sheet], (cid, sheet)
            n_values = sum(
                1
                for rec in view[sheet]
                for k, v in rec.items()
                if k != "_row" and v not in (None, "")
            )
            assert n_values == expected[f"{sheet}#cells"], (cid, sheet)
    # Every value in the per-case view comes with its source coordinate.
    for view in rows_by_case.values():
        for recs in view.values():
            assert all(rec["_row"].isdigit() for rec in recs)


@_need(TEST_WORKBOOK)
def test_case_pb001_source_and_target_values_match_workbook():
    doc = ExtractionService().extract(
        TEST_WORKBOOK.read_bytes(), TEST_WORKBOOK.name, document_type="REFERENCE_WORKBOOK"
    )
    fields = {f.field_name: f for f in normalize.workbook_fields(doc, "PB-001")}
    assert fields["Plan_Cases.Plan_Number"].value == "90000100"
    assert fields["Plan_Cases.Situs_State"].value == "NJ"
    assert fields["Plan_Cases.DOB_OE_From"].value == "2027-11-01"
    assert fields["Phoenix_CPs.CP_No"].value == "01"
    assert fields["Phoenix_CPs.RGO"].value == "013"
    assert fields["Zeus_Current.GR_OPTS_Pos16"].value == "H"
    assert fields["Plan_Cases.Plan_Number"].source.cell == "B2"


@_need(TEST_WORKBOOK)
def test_mapping_image_is_extracted_with_anchor_and_size():
    doc = ExtractionService().extract(
        TEST_WORKBOOK.read_bytes(), TEST_WORKBOOK.name, document_type="REFERENCE_WORKBOOK"
    )
    images = [i for i in doc.content.images if i.source.sheet == "Pheonic_Screen Mapping"]
    assert len(images) == 1
    img = images[0]
    assert img.format == "png" and (img.width, img.height) == (394, 762)
    assert img.anchor == "B1:E26"
    assert img.status == "NEEDS_OCR"  # content is not interpreted automatically


@_need(SOP)
def test_sop_structure():
    d = ExtractionService().extract(SOP.read_bytes(), SOP.name, document_type="REFERENCE_SOP")
    assert d.extraction_status == ExtractionStatus.COMPLETED
    assert len(d.content.tables) == 3
    headings = [b.text for b in d.content.blocks if b.kind == "heading"]
    assert any(h.startswith("1. Source documents") for h in headings)
    assert any(h.startswith("3.2 Open enrollment") for h in headings)
    assert len(d.content.images) == 1
    assert any("Classification: Internal" in b.text for b in d.content.blocks)


@_need(HTML)
def test_glossary_html_structure():
    d = ExtractionService().extract(
        HTML.read_bytes(), HTML.name, document_type="REFERENCE_GLOSSARY"
    )
    assert d.extraction_status in (ExtractionStatus.COMPLETED, ExtractionStatus.PARTIAL)
    assert len(d.content.tables) == 21
    assert not any("function(" in b.text for b in d.content.blocks)
    assert any("Q17" in b.text for b in d.content.blocks)
    assert any(e.reason == "data_uri_image" for e in d.content.excluded)


@_need(DECK_ASIS)
def test_asis_deck_structure():
    d = ExtractionService().extract(
        DECK_ASIS.read_bytes(), DECK_ASIS.name, document_type="REFERENCE_DECK"
    )
    assert len(d.content.units) == 3
    tables = [t for t in d.content.tables if t.source.slide == 3]
    assert len(tables) == 1 and len(tables[0].rows) == 10 and len(tables[0].rows[0]) == 4


@_need(DECK_CONTEXT)
def test_context_deck_structure():
    d = ExtractionService().extract(
        DECK_CONTEXT.read_bytes(), DECK_CONTEXT.name, document_type="REFERENCE_DECK"
    )
    assert len(d.content.units) == 6
    assert any("Person decides" in b.text for b in d.content.blocks if b.source.slide == 5)


@_need(QA)
def test_qa_workbook_all_sheets_and_questions_read():
    d = ExtractionService().extract(QA.read_bytes(), QA.name, document_type="REFERENCE_QA")
    assert [s.name for s in d.content.sheets] == [
        "Read me",
        "Discovery questions",
        "Transaction Questions",
    ]
    wb = openpyxl.load_workbook(QA, data_only=True)
    qs = sum(
        1
        for n in ("Discovery questions", "Transaction Questions")
        for r in wb[n].iter_rows(min_row=2)
        if r[0].value is not None
    )
    assert qs == 27


def test_pb001_extraction_from_both_mock_pdfs():
    s = ExtractionService()
    cp = s.extract(
        CASE_PROFILE_PDF.read_bytes(), CASE_PROFILE_PDF.name, document_type="CASE_PROFILE"
    )
    sq = s.extract(SOLD_QUOTE_PDF.read_bytes(), SOLD_QUOTE_PDF.name, document_type="SOLD_QUOTE")
    assert cp.extraction_status == sq.extraction_status == ExtractionStatus.COMPLETED
    assert len(cp.content.units) == 2 and len(sq.content.units) == 2
    case = s.build_case("PB-001", [cp, sq])
    names = {f.field_name for d in case.documents for f in d.content.fields}
    for expected in (
        "Policy_Number",
        "Anniversary_Date",
        "Tracking_Code",
        "Monthly_Rate_Employee",
        "Census_Employee",
        "Include_Vision_Access",
        "Deductible",
    ):
        assert expected in names, expected
    # Situs state is not stated in these documents: reported, not inferred.
    assert any(m.field_name == "Situs_State" for m in case.missing_evidence)
    # Mixed sources: the quote states "2 Years" and the approval sentence says 27 months.
    assert any(c.field_name == "Rate_Guarantee_Term" for c in case.conflicts)
