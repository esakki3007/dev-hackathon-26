"""Unit tests for the DOCX and HTML extractors.

Synthetic inputs are built in memory. Reference documents are read from REFERENCE_DOCS_DIR
(default docs/reference) and the reference tests skip when a file is missing."""

from __future__ import annotations

import base64
import io
import os
import re
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from docx.shared import Inches
from PIL import Image

from app.extraction.base import ExtractionLimits
from app.extraction.docx import extract_docx, value_type_for
from app.extraction.html import extract_html
from app.extraction.models import ExtractionMethod, ExtractionStatus, FieldStatus

REFERENCE_DIR = Path(
    os.environ.get("REFERENCE_DOCS_DIR", Path(__file__).resolve().parents[3] / "docs" / "reference")
)
SOP_DOCX = REFERENCE_DIR / "SOP_PlanBuild_Vision_Completed.docx"
TERMS_HTML = REFERENCE_DIR / "Plan Build Agent - Vision terms and terminology.html"


def _png_bytes(width: int = 20, height: int = 10) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buf, format="PNG")
    return buf.getvalue()


def _build_docx(*, with_tracked: bool = False) -> bytes:
    doc = Document()
    doc.core_properties.title = "Synthetic SOP"
    doc.core_properties.author = "Test Author"
    section = doc.sections[0]
    section.header.paragraphs[0].text = "Classification: Internal"
    section.footer.paragraphs[0].text = "Hackathon SOP - Synthetic footer"

    doc.add_heading("1. Scope", level=1)
    doc.add_paragraph("Plain body text with an en dash \u2013 kept.")
    doc.add_paragraph("First list item", style="List Paragraph")
    buf = io.BytesIO(_png_bytes())
    doc.add_picture(buf, width=Inches(1))

    two_col = doc.add_table(rows=2, cols=2)
    two_col.cell(0, 0).text = "Stage code"
    two_col.cell(0, 1).text = "013"
    two_col.cell(1, 0).text = "Plan code"
    two_col.cell(1, 1).text = "0401"

    doc.add_heading("2. Details", level=2)
    wide = doc.add_table(rows=2, cols=3)
    for col, title in enumerate(["Document", "Owner", "Status"]):
        cell = wide.cell(0, col)
        cell.text = title
        cell.paragraphs[0].runs[0].bold = True
    for col, value in enumerate(["SOP", "Ops", "Final"]):
        wide.cell(1, col).text = value

    if with_tracked:
        para = doc.add_paragraph()
        para._p.append(
            parse_xml(
                f'<w:del {nsdecls("w")} w:id="1" w:author="a" w:date="2026-01-01T00:00:00Z">'
                "<w:r><w:delText>removed words</w:delText></w:r></w:del>"
            )
        )
        para._p.append(
            parse_xml(
                f'<w:ins {nsdecls("w")} w:id="2" w:author="a" w:date="2026-01-01T00:00:00Z">'
                "<w:r><w:t>inserted words</w:t></w:r></w:ins>"
            )
        )

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _block_kinds(result) -> list[str]:  # type: ignore[no-untyped-def]
    return [b.kind for b in result.blocks if b.kind in ("heading", "paragraph", "list_item")]


# ----- DOCX: synthetic ----------------------------------------------------------------------


def test_docx_body_order_headings_and_list_items() -> None:
    result = extract_docx(_build_docx(), "synthetic.docx")

    assert result.status == ExtractionStatus.COMPLETED
    body = [b for b in result.blocks if b.kind in ("heading", "paragraph", "list_item")]
    assert [b.kind for b in body] == ["heading", "paragraph", "list_item", "heading"]
    assert body[0].text == "1. Scope"
    assert body[0].level == 1
    assert body[1].text == "Plain body text with an en dash \u2013 kept."
    assert body[2].text == "First list item"
    assert body[3].text == "2. Details"
    assert body[3].source.section == "1. Scope > 2. Details"
    assert body[1].source.section == "1. Scope"
    assert body[1].method == ExtractionMethod.DOCX_PARAGRAPH


def test_docx_tables_headers_and_two_column_fields() -> None:
    result = extract_docx(_build_docx(), "synthetic.docx")

    assert len(result.tables) == 2
    two_col, wide = result.tables
    assert two_col.headers is None
    assert two_col.rows == [["Stage code", "013"], ["Plan code", "0401"]]
    assert wide.headers == ["Document", "Owner", "Status"]
    assert wide.rows[0] == ["Document", "Owner", "Status"]
    assert wide.rows[1] == ["SOP", "Ops", "Final"]

    fields = {f.raw_label: f for f in result.fields}
    assert set(fields) == {"Stage code", "Plan code"}  # the 3-column table gives no fields
    assert fields["Stage code"].value == "013"
    assert fields["Plan code"].value == "0401"  # leading zero kept
    assert fields["Plan code"].value_type == "identifier"
    assert fields["Stage code"].field_name == "stage_code"
    assert fields["Stage code"].method == ExtractionMethod.DOCX_TABLE
    assert fields["Stage code"].status == FieldStatus.EXTRACTED


def test_docx_headers_footers_and_metadata() -> None:
    result = extract_docx(_build_docx(), "synthetic.docx")

    headers = [b.text for b in result.blocks if b.kind == "header"]
    footers = [b.text for b in result.blocks if b.kind == "footer"]
    assert headers == ["Classification: Internal"]  # deduplicated across variants
    assert footers == ["Hackathon SOP - Synthetic footer"]
    assert all(
        b.method == ExtractionMethod.DOCX_HEADER_FOOTER
        for b in result.blocks
        if b.kind in ("header", "footer")
    )

    meta = result.metadata
    assert meta["title"] == "Synthetic SOP"
    assert meta["author"] == "Test Author"
    assert meta["sections"] == 1
    assert meta["tables"] == 2
    assert meta["images"] == 1
    assert meta["paragraphs"] > 0
    assert meta["created"] is None or isinstance(meta["created"], str)
    assert result.units[0].detail is not None
    assert "header/footer" in result.units[0].detail


def test_docx_picture_is_reported_as_image_with_metadata() -> None:
    result = extract_docx(_build_docx(), "synthetic.docx")

    assert len(result.images) == 1
    image = result.images[0]
    assert image.format == "png"
    assert (image.width, image.height) == (20, 10)
    assert image.status == "NEEDS_OCR"
    assert image.anchor is None
    assert image.source.section == "1. Scope"
    assert image.size_bytes == len(_png_bytes())
    assert result.units[0].images == 1


def test_docx_tracked_changes_reported_and_deleted_text_not_emitted() -> None:
    result = extract_docx(_build_docx(with_tracked=True), "tracked.docx")

    assert result.status == ExtractionStatus.COMPLETED
    codes = [e.code for e in result.errors]
    assert codes == ["DOCX_TRACKED_CHANGES_PRESENT"]
    all_text = " ".join(b.text for b in result.blocks)
    assert "inserted words" in all_text
    assert "removed words" not in all_text


def test_docx_corrupt_bytes_fail_with_docx_corrupt() -> None:
    result = extract_docx(b"this is not a docx file", "bad.docx")

    assert result.status == ExtractionStatus.FAILED
    assert [e.code for e in result.errors] == ["DOCX_CORRUPT"]
    assert result.blocks == []


def test_docx_truncated_zip_fails_with_docx_corrupt() -> None:
    truncated = _build_docx()[:300]

    result = extract_docx(truncated, "truncated.docx")

    assert result.status == ExtractionStatus.FAILED
    assert result.errors[0].code == "DOCX_CORRUPT"


def test_docx_zip_without_document_part_fails() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("readme.txt", "not a word document")

    result = extract_docx(buf.getvalue(), "notdocx.zip")

    assert result.status == ExtractionStatus.FAILED
    assert result.errors[0].code == "DOCX_CORRUPT"


def test_docx_text_limit_marks_partial() -> None:
    limits = ExtractionLimits(max_text_items=2)

    result = extract_docx(_build_docx(), "synthetic.docx", limits)

    assert result.status == ExtractionStatus.PARTIAL
    assert len([b for b in result.blocks if b.kind in ("heading", "paragraph", "list_item")]) == 2
    assert "DOCX_TEXT_TRUNCATED" in [e.code for e in result.errors]


def test_value_type_for_patterns() -> None:
    assert value_type_for("013") == "identifier"
    assert value_type_for("0401") == "identifier"
    assert value_type_for("Q17") == "identifier"
    assert value_type_for("1234") == "number"
    assert value_type_for("2026-12-21") == "date"
    assert value_type_for("Yes") == "boolean"
    assert value_type_for("12/31") == "mmdd"
    assert value_type_for("plain words") == "string"
    assert value_type_for(None) == "string"


# ----- HTML: synthetic ----------------------------------------------------------------------

_PNG_B64 = base64.b64encode(_png_bytes()).decode("ascii")

_SAMPLE_HTML = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Sample   page</title>
<style>.a{{color:red}}</style><script>function f(){{ return 1 }}</script></head>
<body>
<h1>Terms</h1>
<p>Plain   text
 with  spaces \u2013 and an arrow \u2192 kept.</p>
<div style="display: none">Hidden secret words</div>
<div hidden>Also hidden</div>
<h2>Systems</h2>
<ul><li>Item one<ul><li>Nested item</li></ul></li><li>Item two</li></ul>
<table>
  <thead><tr><th>Name</th><th>Code</th></tr></thead>
  <tbody><tr><td>IMS</td><td>0401</td></tr></tbody>
</table>
<table>
  <tr><th>Field</th><td>013</td></tr>
  <tr><th>Stage</th><td></td></tr>
</table>
<img alt="ok" src="data:image/png;base64,{_PNG_B64}">
<img alt="bad" src="data:image/png;base64,!!!not-base64">
</body></html>
"""


def _sample_result():  # type: ignore[no-untyped-def]
    return extract_html(_SAMPLE_HTML.encode("utf-8"), "sample.html")


def test_html_title_headings_paragraphs_and_whitespace() -> None:
    result = _sample_result()

    assert result.metadata["title"] == "Sample page"
    assert result.metadata["headings"] == 2
    headings = [b for b in result.blocks if b.kind == "heading"]
    assert [(h.text, h.level) for h in headings] == [("Terms", 1), ("Systems", 2)]
    paragraph = next(b for b in result.blocks if b.kind == "paragraph")
    assert paragraph.text == "Plain text with spaces \u2013 and an arrow \u2192 kept."
    assert paragraph.source.section == "Terms"
    assert paragraph.method == ExtractionMethod.HTML_TEXT


def test_html_list_items_do_not_duplicate_nested_text() -> None:
    result = _sample_result()

    items = [b for b in result.blocks if b.kind == "list_item"]
    assert [i.text for i in items] == ["Item one", "Nested item", "Item two"]
    assert items[0].source.section == "Systems"


def test_html_script_style_and_hidden_are_not_read() -> None:
    result = _sample_result()

    text = " ".join(b.text for b in result.blocks)
    assert "function(" not in text
    assert "color:red" not in text
    assert "Hidden secret words" not in text
    assert "Also hidden" not in text
    reasons = [e.reason for e in result.excluded]
    assert reasons.count("script") == 1
    assert reasons.count("style") == 1
    assert reasons.count("hidden_markup") == 2
    assert result.metadata["hidden_markup_total"] == 2


def test_html_tables_headers_and_fields() -> None:
    result = _sample_result()

    assert len(result.tables) == 2
    first, second = result.tables
    assert first.headers == ["Name", "Code"]
    assert first.rows == [["Name", "Code"], ["IMS", "0401"]]
    assert first.method == ExtractionMethod.HTML_TABLE
    assert second.headers is None
    assert second.rows == [["Field", "013"], ["Stage", ""]]

    fields = {f.raw_label: f for f in result.fields}
    assert set(fields) == {"Field", "Stage"}
    assert fields["Field"].value == "013"
    assert fields["Field"].value_type == "identifier"
    assert fields["Field"].method == ExtractionMethod.HTML_TABLE
    assert fields["Stage"].value is None
    assert fields["Stage"].status == FieldStatus.MISSING


def test_html_data_uri_images_and_invalid_base64() -> None:
    result = _sample_result()

    data_uri = [e for e in result.excluded if e.reason == "data_uri_image"]
    assert len(data_uri) == 2
    good, bad = data_uri
    assert good.mime_type == "image/png"
    assert good.size_bytes == len(_png_bytes())
    assert bad.size_bytes is None
    assert len(result.images) == 2
    assert result.images[0].status == "NEEDS_OCR"
    assert (result.images[0].width, result.images[0].height) == (20, 10)
    assert result.images[1].status == "UNREADABLE"
    codes = [e.code for e in result.errors]
    assert codes == ["DATA_URI_INVALID"]
    assert result.status == ExtractionStatus.PARTIAL


def test_html_css_data_uri_is_reported_as_excluded_image() -> None:
    png = base64.b64encode(_png_bytes(8, 8)).decode("ascii")
    html = (
        "<html><head><style>.hero{background:url('data:image/png;base64,"
        + png
        + "')}</style></head><body><p>Body text</p></body></html>"
    )

    result = extract_html(html.encode("utf-8"), "css.html")

    assert [e.reason for e in result.excluded] == ["style", "data_uri_image"]
    assert result.excluded[1].mime_type == "image/png"
    assert len(result.images) == 1
    assert result.images[0].status == "NEEDS_OCR"
    assert result.status == ExtractionStatus.COMPLETED


def test_html_hidden_records_are_capped_and_stated() -> None:
    hidden = "".join(f'<div style="display:none">secret {i}</div>' for i in range(60))
    result = extract_html(f"<html><body>{hidden}<p>Visible</p></body></html>".encode(), "h.html")

    assert result.metadata["hidden_markup_total"] == 60
    assert len([e for e in result.excluded if e.reason == "hidden_markup"]) == 50
    assert "capped at 50 of 60" in (result.units[0].detail or "")
    assert [b.text for b in result.blocks] == ["Visible"]


def test_html_cp1252_fallback_decoding() -> None:
    data = "<html><body><p>caf\u00e9 \u2013 x</p></body></html>".encode("cp1252")

    result = extract_html(data, "cp.html")

    assert [b.text for b in result.blocks] == ["caf\u00e9 \u2013 x"]


def test_html_empty_input_fails_without_raising() -> None:
    result = extract_html(b"   ", "empty.html")

    assert result.status == ExtractionStatus.FAILED
    assert result.errors[0].code == "HTML_PARSE_FAILED"


# ----- reference documents (skipped when the file is missing) ----------------------------


@pytest.mark.skipif(not SOP_DOCX.exists(), reason="reference SOP docx not available")
def test_reference_sop_docx() -> None:
    result = extract_docx(SOP_DOCX.read_bytes(), SOP_DOCX.name)

    assert result.status == ExtractionStatus.COMPLETED
    body_images = [i for i in result.images if i.source.section is not None]
    assert len(body_images) == 1
    # The expectation in the task was 4 tables. The file holds 3 body tables and no tables in
    # its headers or footers, so the extractor reports 3.
    assert len(result.tables) == 3
    headings = [b.text for b in result.blocks if b.kind == "heading"]
    assert "1. Source documents and what to take from each" in headings
    assert "3.2 Open enrollment dates (contributory, not tied)" in headings
    footers = " ".join(b.text for b in result.blocks if b.kind == "footer")
    assert "Hackathon SOP - Plan Build" in footers
    headers = " ".join(b.text for b in result.blocks if b.kind == "header")
    assert "Classification: Internal" in headers
    first = result.tables[0]
    assert first.rows[0][0].startswith("Document")
    assert first.rows[0][1].startswith("Fields used for Vision")


@pytest.mark.skipif(not TERMS_HTML.exists(), reason="reference terms html not available")
def test_reference_terms_html() -> None:
    result = extract_html(TERMS_HTML.read_bytes(), TERMS_HTML.name)

    assert result.status in (ExtractionStatus.COMPLETED, ExtractionStatus.PARTIAL)
    assert "Plan Build Agent" in result.metadata["title"]
    assert "Terms and terminology" in result.metadata["title"]
    assert len(result.tables) == 21
    data_uri = [e for e in result.excluded if e.reason == "data_uri_image"]
    assert len(data_uri) == 1
    assert data_uri[0].mime_type == "image/jpeg"
    # Decoded JPEG is about 41.6 KB; the base64 payload in the source is about 55 KB.
    assert 35_000 <= (data_uri[0].size_bytes or 0) <= 60_000
    texts = [b.text for b in result.blocks]
    assert not any("function(" in t for t in texts)
    assert not any(re.search(r"\{[^}]*:[^}]*\}", t) for t in texts)
    assert any("Q17" in t for t in texts)
    assert any("IMS" in " ".join(row) for t in result.tables for row in t.rows)
