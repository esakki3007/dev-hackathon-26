"""Unit tests for the PPTX extractor.

Synthetic decks are built in memory with python-pptx, so the suite needs no fixture files.
Reference decks are read from REFERENCE_DOCS_DIR (default: docs/reference) and their
tests are skipped when a file is missing.
"""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path

import pytest
from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.oxml import parse_xml
from pptx.util import Inches

from app.extraction.base import ExtractionLimits
from app.extraction.models import DocumentContent, ExtractionMethod
from app.extraction.pptx import extract_pptx

REFERENCE_DIR = Path(
    os.environ.get("REFERENCE_DOCS_DIR", Path(__file__).resolve().parents[3] / "docs" / "reference")
)
PLAN_DECK = REFERENCE_DIR / "Plan Build Process Map - AS-IS and TO-BE.pptx"
GUARDIAN_DECK = REFERENCE_DIR / "Guardian_Plan_Build_Context_and_Process.pptx"

_MC_XML_NS = (
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
)


def _png(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _text_box_xml(shape_id: int, name: str, text: str) -> str:
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{name}"/><p:cNvSpPr txBox="1"/>'
        "<p:nvPr/></p:nvSpPr>"
        '<p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="1000000" cy="300000"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
        '<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:rPr lang="en-US"/>'
        f"<a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"
    )


def _build_deck() -> bytes:
    """Four slides: table + notes, picture + group + connector + box, hidden chart, empty."""
    prs = Presentation()
    prs.core_properties.title = "Synthetic deck"
    prs.core_properties.author = "Test Author"
    title_only = next(layout for layout in prs.slide_layouts if layout.name == "Title Only")
    blank = next(layout for layout in prs.slide_layouts if layout.name == "Blank")

    slide1 = prs.slides.add_slide(title_only)
    slide1.shapes.title.text = "Synthetic title"
    box = slide1.shapes.add_textbox(Inches(0.5), Inches(2), Inches(4), Inches(1))
    box.name = "Body note"
    box.text_frame.text = "First paragraph"
    box.text_frame.add_paragraph().text = "Second paragraph"
    table = slide1.shapes.add_table(3, 3, Inches(0.5), Inches(4), Inches(6), Inches(1.5))
    table.name = "Codes table"
    grid = table.table
    values = [
        ["Code", "Step", "Owner"],
        ["013", "Check", "Ops"],
        ["0401", "Review", "Team"],
    ]
    for r, row in enumerate(values):
        for c, value in enumerate(row):
            grid.cell(r, c).text_frame.text = value
    grid.cell(1, 2).text_frame.add_paragraph().text = "Finance"
    slide1.notes_slide.notes_text_frame.text = "Notes for slide one"

    slide2 = prs.slides.add_slide(blank)
    picture = slide2.shapes.add_picture(
        io.BytesIO(_png(12, 8)), Inches(1), Inches(1), Inches(2), Inches(1.5)
    )
    picture.name = "Top picture"
    group = slide2.shapes.add_group_shape()
    group.name = "Group box"
    alpha = group.shapes.add_textbox(Inches(5), Inches(1), Inches(2), Inches(0.5))
    alpha.text_frame.text = "Group alpha"
    beta = group.shapes.add_textbox(Inches(5), Inches(2), Inches(2), Inches(0.5))
    beta.text_frame.text = "Group beta"
    group.shapes.add_picture(io.BytesIO(_png(4, 4)), Inches(7), Inches(1), Inches(1), Inches(1))
    slide2.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(1), Inches(4), Inches(3), Inches(4))
    rect = slide2.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(1), Inches(5), Inches(2), Inches(1))
    rect.text_frame.text = "Box text"

    slide3 = prs.slides.add_slide(blank)
    slide3.shapes.add_textbox(
        Inches(1), Inches(1), Inches(4), Inches(0.5)
    ).text_frame.text = "Hidden slide text"
    chart_data = CategoryChartData()
    chart_data.categories = ["A", "B"]
    chart_data.add_series("Volume", (1, 2))
    slide3.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED,
        Inches(1),
        Inches(2),
        Inches(4),
        Inches(3),
        chart_data,
    )
    slide3._element.set("show", "0")

    prs.slides.add_slide(blank)

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


@pytest.fixture(scope="module")
def deck() -> DocumentContent:
    return extract_pptx(_build_deck(), "synthetic.pptx")


def _texts(result: DocumentContent, slide: int | None = None, kind: str | None = None):
    return [
        block.text
        for block in result.blocks
        if (slide is None or block.source.slide == slide) and (kind is None or block.kind == kind)
    ]


def _unit(result: DocumentContent, index: int):
    return next(unit for unit in result.units if unit.index == index)


# Synthetic deck -------------------------------------------------------------------------------


def test_one_unit_per_slide_with_one_based_index(deck: DocumentContent) -> None:
    assert [(u.kind, u.index) for u in deck.units] == [
        ("slide", 1),
        ("slide", 2),
        ("slide", 3),
        ("slide", 4),
    ]


def test_title_placeholder_is_heading_and_text_box_paragraphs_are_text(
    deck: DocumentContent,
) -> None:
    headings = [b for b in deck.blocks if b.kind == "heading"]
    assert [(b.text, b.source.slide) for b in headings] == [("Synthetic title", 1)]
    body = [b for b in deck.blocks if b.source.shape == "Body note"]
    assert [(b.kind, b.text, b.method) for b in body] == [
        ("text", "First paragraph", ExtractionMethod.PPTX_TEXT),
        ("text", "Second paragraph", ExtractionMethod.PPTX_TEXT),
    ]
    assert all(b.source.slide == 1 for b in body)


def test_table_rows_keep_leading_zeros_and_join_paragraphs(deck: DocumentContent) -> None:
    assert len(deck.tables) == 1
    table = deck.tables[0]
    assert table.source.slide == 1
    assert table.source.table == 0
    assert table.source.shape == "Codes table"
    assert table.method == ExtractionMethod.PPTX_TABLE
    assert table.rows == [
        ["Code", "Step", "Owner"],
        ["013", "Check", "Ops / Finance"],
        ["0401", "Review", "Team"],
    ]
    assert table.headers == ["Code", "Step", "Owner"]


def test_top_level_and_grouped_pictures_are_reported_on_slide_2(deck: DocumentContent) -> None:
    assert len(deck.images) == 2
    assert {image.source.slide for image in deck.images} == {2}
    by_shape = {image.source.shape: image for image in deck.images}
    top = by_shape["Top picture"]
    assert (top.format, top.width, top.height) == ("png", 12, 8)
    assert top.status == "NEEDS_OCR"
    assert top.size_bytes == len(_png(12, 8))
    assert len(top.sha256) == 64
    nested = [image for image in deck.images if image.source.shape != "Top picture"]
    assert [(i.width, i.height, i.status) for i in nested] == [(4, 4, "NEEDS_OCR")]


def test_group_children_text_is_read_and_groups_counted(deck: DocumentContent) -> None:
    assert _texts(deck, slide=2, kind="text") == [
        "Group alpha",
        "Group beta",
        "Box text",
    ]
    assert _unit(deck, 2).detail == "shapes=6 connectors=1 groups=1"


def test_connector_counted_but_creates_no_flow_content(deck: DocumentContent) -> None:
    detail = _unit(deck, 2).detail or ""
    assert "connectors=1" in detail.split()
    # Connectors carry no text and produce no blocks, tables, images or exclusions of their own.
    assert {e.reason for e in deck.excluded} == {"chart"}
    assert len([b for b in deck.blocks if b.source.slide == 2]) == 3


def test_chart_is_excluded_with_type_and_series_names(deck: DocumentContent) -> None:
    chart_exclusions = [e for e in deck.excluded if e.reason == "chart"]
    assert len(chart_exclusions) == 1
    assert chart_exclusions[0].source.slide == 3
    chart = deck.metadata["charts"][0]
    assert chart["slide"] == 3
    assert "COLUMN_CLUSTERED" in chart["chart_type"]
    assert chart["series"] == ["Volume"]


def test_speaker_notes_are_notes_blocks_on_their_slide(deck: DocumentContent) -> None:
    notes = [b for b in deck.blocks if b.kind == "notes"]
    assert [(b.text, b.source.slide, b.method) for b in notes] == [
        ("Notes for slide one", 1, ExtractionMethod.PPTX_NOTES)
    ]


def test_hidden_slide_is_read_and_marked(deck: DocumentContent) -> None:
    assert _unit(deck, 3).detail == "hidden"
    assert _texts(deck, slide=3) == ["Hidden slide text"]
    assert deck.metadata["hidden_slides"] == [3]


def test_empty_slide_is_reported_as_empty(deck: DocumentContent) -> None:
    unit = _unit(deck, 4)
    assert unit.status == "EMPTY"
    assert (unit.text_items, unit.tables, unit.images) == (0, 0, 0)


def test_metadata_and_layouts(deck: DocumentContent) -> None:
    assert deck.metadata["slide_count"] == 4
    assert deck.metadata["title"] == "Synthetic deck"
    assert deck.metadata["author"] == "Test Author"
    assert deck.metadata["layouts_used"] == ["Title Only", "Blank"]
    assert deck.format == "pptx"
    assert deck.status.value == "COMPLETED"
    assert deck.errors == []


def test_text_inside_mc_alternate_content_choice_is_read() -> None:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    choice = (
        f'<mc:AlternateContent {_MC_XML_NS}><mc:Choice Requires="a14">'
        f"{_text_box_xml(900, 'Choice shape', 'Inside choice')}"
        "</mc:Choice><mc:Fallback>"
        f"{_text_box_xml(901, 'Fallback shape', 'Inside fallback')}"
        "</mc:Fallback></mc:AlternateContent>"
    )
    slide.shapes._spTree.append(parse_xml(choice))
    buf = io.BytesIO()
    prs.save(buf)

    result = extract_pptx(buf.getvalue(), "choice.pptx")

    assert _texts(result, slide=1) == ["Inside choice"]
    assert result.blocks[0].source.shape == "Choice shape"


def test_text_limit_truncates_and_reports() -> None:
    limits = ExtractionLimits(max_text_items=2)
    result = extract_pptx(_build_deck(), "synthetic.pptx", limits=limits)
    assert result.status.value == "PARTIAL"
    assert len(result.blocks) == 2
    assert [e.code for e in result.errors] == ["PPTX_TEXT_TRUNCATED"]
    assert result.errors[0].source is not None
    assert result.errors[0].source.slide is not None


def test_image_limit_truncates_and_reports() -> None:
    limits = ExtractionLimits(max_images_per_document=1)
    result = extract_pptx(_build_deck(), "synthetic.pptx", limits=limits)
    assert len(result.images) == 1
    assert "PPTX_IMAGES_TRUNCATED" in [e.code for e in result.errors]
    assert result.status.value == "PARTIAL"


# Corrupt input --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"this is not a presentation",
        _build_deck()[:2000],
    ],
    ids=["empty", "plain-text", "truncated-package"],
)
def test_corrupt_bytes_return_failed_with_pptx_corrupt(payload: bytes) -> None:
    result = extract_pptx(payload, "broken.pptx")
    assert result.status.value == "FAILED"
    assert [e.code for e in result.errors] == ["PPTX_CORRUPT"]
    assert result.blocks == [] and result.units == []


def test_zip_without_presentation_parts_is_corrupt() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("readme.txt", "hello")
    result = extract_pptx(buf.getvalue(), "zip-only.pptx")
    assert result.status.value == "FAILED"
    assert result.errors[0].code == "PPTX_CORRUPT"


# Reference decks ------------------------------------------------------------------------------


@pytest.mark.skipif(not PLAN_DECK.exists(), reason="reference deck not available")
def test_plan_build_process_map_reference() -> None:
    result = extract_pptx(PLAN_DECK.read_bytes(), PLAN_DECK.name)

    assert result.metadata["slide_count"] == 3
    assert any("AS-IS (today)" in text for text in _texts(result, slide=1))
    assert any("TO-BE with the Plan Build Agent" in text for text in _texts(result, slide=2))
    slide3_tables = [t for t in result.tables if t.source.slide == 3]
    assert len(slide3_tables) == 1
    assert len(slide3_tables[0].rows) == 10
    assert all(len(row) == 4 for row in slide3_tables[0].rows)
    assert any("Use Case 3" in text for text in _texts(result, slide=1, kind="notes"))


@pytest.mark.skipif(not GUARDIAN_DECK.exists(), reason="reference deck not available")
def test_guardian_plan_build_reference() -> None:
    result = extract_pptx(GUARDIAN_DECK.read_bytes(), GUARDIAN_DECK.name)

    assert result.metadata["slide_count"] == 6
    assert len(result.units) == 6
    assert any("About 5 days from sale to live plan" in t for t in _texts(result, slide=2))
    slide5 = _texts(result, slide=5)
    assert any("Human-in-the-loop" in text for text in slide5)
    assert any("Person decides" in text for text in slide5)
    assert any("[Sonal]" in text for text in _texts(result, slide=1, kind="notes"))
