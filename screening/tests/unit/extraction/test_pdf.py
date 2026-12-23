"""Tests for the PDF extractor. Fixture tests skip when the mock PDFs are not present;
synthetic tests build their own PDFs in memory."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.extraction.base import ExtractionLimits
from app.extraction.models import DocumentContent, ExtractedField, ExtractionMethod
from app.extraction.pdf import extract_pdf
from tests.unit.extraction.pdfgen import encrypt, image_pdf, text_pdf

FIXTURES = Path(__file__).resolve().parents[3] / "docs" / "reference"
CASE_PROFILE = FIXTURES / "Mock_PB-001_Case_Profile.pdf"
SOLD_QUOTE = FIXTURES / "Mock_PB-001_Sold_Quote_Vision.pdf"

needs_case_profile = pytest.mark.skipif(
    not CASE_PROFILE.exists(), reason=f"missing fixture {CASE_PROFILE.name}"
)
needs_sold_quote = pytest.mark.skipif(
    not SOLD_QUOTE.exists(), reason=f"missing fixture {SOLD_QUOTE.name}"
)


def _read(path: Path) -> DocumentContent:
    return extract_pdf(path.read_bytes(), path.name)


def _field(result: DocumentContent, raw_label: str, page: int | None = None) -> ExtractedField:
    matches = [
        f
        for f in result.fields
        if f.raw_label == raw_label and (page is None or f.source.page == page)
    ]
    assert len(matches) == 1, f"expected one field {raw_label!r} (page {page}), got {len(matches)}"
    return matches[0]


def _synthetic_pdf() -> bytes:
    """One page with a heading, a paragraph, label/value rows (one wrapped value), and a
    three-column table whose header cell 'Employee & Child(ren)' wraps onto two lines."""
    return text_pdf(
        [
            (72, 100, "Synthetic Case Summary", 16, True),
            (72, 130, "Body paragraph text here.", 9, False),
            (72, 170, "Effective date:", 9, False),
            (250, 170, "03/15/2026", 9, False),
            (72, 210, "Mailing address", 9, False),
            (250, 210, "12 Main Street", 9, False),
            (250, 222, "Springfield", 9, False),
            (72, 252, "Policy number", 9, False),
            (250, 252, "00123", 9, False),
            (72, 272, "Renewal", 9, False),
            (250, 272, "Yes", 9, False),
            (72, 310, "Plan", 8, True),
            (200, 310, "Employee", 8, True),
            (300, 310, "Employee &", 8, True),
            (300, 320, "Child(ren)", 8, True),
            (72, 342, "Monthly Rate", 8, False),
            (200, 342, "$7.39", 8, False),
            (300, 342, "$12.55", 8, False),
            (72, 362, "Census", 8, False),
            (200, 362, "23", 8, False),
            (300, 362, "4", 8, False),
        ]
    )


# ---------------------------------------------------------------- Case Profile fixture


@needs_case_profile
def test_case_profile_reads_both_pages_completed() -> None:
    result = _read(CASE_PROFILE)
    assert result.status == "COMPLETED"
    assert result.metadata["page_count"] == 2
    assert result.metadata["pages_read"] == 2
    assert [u.index for u in result.units] == [1, 2]
    assert all(u.status == "COMPLETED" for u in result.units)
    assert result.errors == []


@needs_case_profile
def test_case_profile_dates_and_identifiers() -> None:
    result = _read(CASE_PROFILE)
    anniversary = _field(result, "Anniversary date", page=2)
    assert anniversary.value == "12/01/2027"
    assert anniversary.value_type == "date"
    effective = _field(result, "Effective date", page=2)
    assert effective.value == "12/01/2026"
    assert effective.value_type == "date"
    policy = _field(result, "Policy number", page=2)
    assert policy.value == "90000100"
    assert policy.value_type == "string"
    fein = _field(result, "Federal Employer ID (FEIN)", page=1)
    assert fein.value == "00-0000001"


@needs_case_profile
def test_case_profile_boolean_and_mmdd_values() -> None:
    result = _read(CASE_PROFILE)
    texas = _field(result, "Eligible employees in Texas?", page=2)
    assert texas.value == "NO"
    assert texas.value_type == "boolean"
    assert _field(result, "Section 125 plan?", page=2).value_type == "boolean"
    assert _field(result, "Enrollment from", page=2).value == "11/01"
    assert _field(result, "Enrollment to", page=2).value == "11/30"
    transfer = _field(result, "Election transfer", page=2)
    assert transfer.value == "12/01"
    assert transfer.value_type == "mmdd"
    assert transfer.method == ExtractionMethod.PDF_TEXT
    assert transfer.mapped is False


@needs_case_profile
def test_case_profile_text_values_and_rows() -> None:
    result = _read(CASE_PROFILE)
    waiting = _field(result, "Waiting period", page=2)
    assert waiting.value == "1st of month following 30 days; new hires only"
    assert _field(result, "Vision coverage end", page=2).value == "End of the month"
    assert _field(result, "Total employees / eligible", page=2).value == "70 / 70"
    vision = _field(result, "Vision", page=1)
    assert "Other carrier ends 11/30/2026" in (vision.value or "")
    assert vision.source.page == 1
    assert vision.source.bbox is not None


@needs_case_profile
def test_case_profile_labels_keep_question_mark_and_drop_colon() -> None:
    result = _read(CASE_PROFILE)
    labels = {f.raw_label for f in result.fields}
    assert "Eligible employees in Texas?" in labels
    assert not any(label.endswith(":") for label in labels)


@needs_case_profile
def test_case_profile_headings_footers_and_repeated_bands() -> None:
    result = _read(CASE_PROFILE)
    kinds = {b.kind for b in result.blocks}
    assert {"heading", "paragraph", "header", "footer"} <= kinds
    headings = [b.text for b in result.blocks if b.kind == "heading"]
    assert "Company information" in headings
    assert "Plan implementation review for: Final information used to implement your plan" in (
        headings
    )
    footers = [b.text for b in result.blocks if b.kind == "footer"]
    assert len(footers) == 2


# ---------------------------------------------------------------- Sold Quote fixture


@needs_sold_quote
def test_sold_quote_reads_both_pages_completed() -> None:
    result = _read(SOLD_QUOTE)
    assert result.status == "COMPLETED"
    assert result.metadata["page_count"] == 2
    assert all(u.status == "COMPLETED" for u in result.units)


@needs_sold_quote
def test_sold_quote_header_text_has_tracking_and_validity() -> None:
    result = _read(SOLD_QUOTE)
    text = " ".join(b.text for b in result.blocks)
    assert "Tracking Code MOCK-00001-05" in text
    assert "Valid until 10/01/2026" in text


@needs_sold_quote
def test_sold_quote_rate_table_census_and_monthly_rates() -> None:
    result = _read(SOLD_QUOTE)
    rate_table = next(
        t for t in result.tables if t.headers and t.headers[0] == "All Eligible Employees"
    )
    assert rate_table.headers == [
        "All Eligible Employees",
        "Employee",
        "Employee & Spouse",
        "Employee & Child(ren)",
        "Full Family",
        "Monthly Premium",
        "Annual Premium",
    ]
    rows = {row[0]: row for row in rate_table.rows}
    assert rows["Census"][1:5] == ["23", "7", "4", "16"]
    assert rows["Monthly Rate"][1:5] == ["$7.39", "$14.82", "$12.55", "$20.70"]
    assert _field(result, "Census | Employee", page=1).value == "23"
    assert _field(result, "Census | Full Family", page=1).value == "16"
    assert _field(result, "Monthly Rate | Employee", page=1).value == "$7.39"
    assert _field(result, "Monthly Rate | Employee & Spouse", page=1).value == "$14.82"
    assert _field(result, "Monthly Rate | Employee & Child(ren)", page=1).value == "$12.55"
    assert _field(result, "Monthly Rate | Full Family", page=1).value == "$20.70"
    assert _field(result, "Monthly Rate | Monthly Premium", page=1).value == "$655.11"


@needs_sold_quote
def test_sold_quote_dental_plan_highlights() -> None:
    result = _read(SOLD_QUOTE)
    deductible = _field(result, "Deductible | Base Plan", page=2)
    assert deductible.value == "$50 calendar year; 3 per family; waived preventive"
    assert _field(result, "Include Vision Access | Value", page=2).value == "No"
    assert _field(result, "Plan Type & Code | Base Plan", page=2).value == "PPO (M7 - 10)"
    assert deductible.method == ExtractionMethod.PDF_TABLE


@needs_sold_quote
def test_sold_quote_reimbursement_row_after_footer_stays_in_table() -> None:
    result = _read(SOLD_QUOTE)
    table = next(
        t
        for t in result.tables
        if t.headers == ["Benefit", "In Network (Copay)", "Out of Network (Before Copay)"]
    )
    assert table.rows[-1] == [
        "Retail chain providers",
        "Included ($80 retail max)",
        "Not applicable",
    ]


@needs_case_profile
def test_case_profile_label_words_are_not_glued_together() -> None:
    result = _read(CASE_PROFILE)
    labels = {f.raw_label for f in result.fields}
    assert "Legal company address" in labels
    assert "Federal Employer ID (FEIN)" in labels


def test_text_item_limit_is_reported_as_partial() -> None:
    result = extract_pdf(_synthetic_pdf(), "synthetic.pdf", ExtractionLimits(max_text_items=3))
    assert result.status == "PARTIAL"
    assert len(result.blocks) == 3
    assert "PDF_TEXT_ITEMS_TRUNCATED" in [e.code for e in result.errors]


# ---------------------------------------------------------------- Synthetic cases


def test_synthetic_heading_paragraph_and_label_values() -> None:
    result = extract_pdf(_synthetic_pdf(), "synthetic.pdf")
    assert result.status == "COMPLETED"
    title = next(b for b in result.blocks if b.text == "Synthetic Case Summary")
    assert title.kind == "heading"
    assert title.level == 1
    body = next(b for b in result.blocks if b.text == "Body paragraph text here.")
    assert body.kind == "paragraph"
    effective = _field(result, "Effective date")
    assert effective.value == "03/15/2026"
    assert effective.value_type == "date"
    assert effective.note is None
    assert _field(result, "Policy number").value == "00123"
    assert _field(result, "Policy number").value_type == "string"
    assert _field(result, "Renewal").value_type == "boolean"


def test_synthetic_wrapped_value_joined_with_one_space_and_noted() -> None:
    result = extract_pdf(_synthetic_pdf(), "synthetic.pdf")
    address = _field(result, "Mailing address")
    assert address.value == "12 Main Street Springfield"
    assert address.note == "value spans 2 lines"


def test_synthetic_wrapped_header_and_table_with_header() -> None:
    result = extract_pdf(_synthetic_pdf(), "synthetic.pdf")
    assert len(result.tables) == 1
    table = result.tables[0]
    assert table.headers == ["Plan", "Employee", "Employee & Child(ren)"]
    assert table.rows == [["Monthly Rate", "$7.39", "$12.55"], ["Census", "23", "4"]]
    assert table.method == ExtractionMethod.PDF_TABLE
    value = _field(result, "Monthly Rate | Employee & Child(ren)")
    assert value.value == "$12.55"
    assert value.source.row == 0
    assert value.source.col == 2
    assert value.source.table == 0


def test_image_only_page_needs_ocr() -> None:
    result = extract_pdf(image_pdf(), "scan.pdf")
    assert result.status == "NEEDS_OCR"
    assert [u.status for u in result.units] == ["NO_TEXT_NEEDS_OCR"]
    assert result.units[0].images == 1
    assert result.blocks == []
    assert len(result.images) == 1
    image = result.images[0]
    assert image.status == "NEEDS_OCR"
    assert image.format == "png"
    assert (image.width, image.height) == (200, 120)
    assert image.source.page == 1
    assert image.source.bbox is not None
    assert any(e.code == "PDF_PAGE_NO_TEXT" for e in result.errors)


def test_corrupt_bytes_fail_with_pdf_corrupt() -> None:
    result = extract_pdf(b"%PDF-1.7\n this is not a real pdf", "broken.pdf")
    assert result.status == "FAILED"
    assert [e.code for e in result.errors] == ["PDF_CORRUPT"]
    assert result.blocks == []
    assert result.units == []


def test_empty_bytes_fail_with_pdf_corrupt() -> None:
    result = extract_pdf(b"", "empty.pdf")
    assert result.status == "FAILED"
    assert result.errors[0].code == "PDF_CORRUPT"


def test_encrypted_pdf_fails_with_pdf_encrypted() -> None:
    data = encrypt(text_pdf([(72, 100, "secret text", 12, False)]))
    result = extract_pdf(data, "encrypted.pdf")
    assert result.status == "FAILED"
    assert [e.code for e in result.errors] == ["PDF_ENCRYPTED"]
    assert result.blocks == []
    assert result.fields == []
    assert result.units == []


@needs_sold_quote
def test_max_pdf_pages_truncates_to_partial() -> None:
    result = extract_pdf(
        SOLD_QUOTE.read_bytes(),
        SOLD_QUOTE.name,
        ExtractionLimits(max_pdf_pages=1),
    )
    assert result.status == "PARTIAL"
    assert [e.code for e in result.errors] == ["PDF_PAGES_TRUNCATED"]
    assert [u.status for u in result.units] == ["COMPLETED", "SKIPPED"]
    assert result.metadata["page_count"] == 2
    assert result.metadata["pages_read"] == 1
    assert all(b.source.page == 1 for b in result.blocks)


def test_model_dump_round_trips() -> None:
    result = extract_pdf(_synthetic_pdf(), "synthetic.pdf")
    restored = DocumentContent.model_validate_json(result.model_dump_json())
    assert restored == result


@needs_sold_quote
def test_fixture_model_dump_round_trips() -> None:
    result = _read(SOLD_QUOTE)
    restored = DocumentContent.model_validate_json(result.model_dump_json())
    assert restored == result


def test_encrypted_pdf_with_empty_user_password_is_still_refused() -> None:
    data = encrypt(text_pdf([(72, 100, "secret text", 12, False)]), user_password="")
    result = extract_pdf(data, "encrypted.pdf")
    assert [e.code for e in result.errors] == ["PDF_ENCRYPTED"]


def test_render_pages_gives_png_images_for_the_vision_fallback() -> None:
    from app.extraction.pdf import render_pages

    pngs = render_pages(image_pdf(), max_pages=2)
    assert len(pngs) == 1 and pngs[0].startswith(b"\x89PNG")
