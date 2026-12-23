"""Format detection, failure isolation and case assembly in the extraction service."""

import io
import zipfile
from pathlib import Path

import pytest

from app.extraction import service as svc
from app.extraction.base import ExtractionLimits
from app.extraction.models import ExtractionStatus
from app.extraction.service import ExtractionService, sniff_format

FIXTURES = Path(__file__).resolve().parents[2] / "docs" / "reference"
CASE_PDF = (FIXTURES / "Mock_PB-001_Case_Profile.pdf").read_bytes()


def zip_bytes(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in names:
            z.writestr(n, "x")
    return buf.getvalue()


@pytest.mark.parametrize(
    "data, fmt",
    [
        (CASE_PDF, "pdf"),
        (zip_bytes(["word/document.xml"]), "docx"),
        (zip_bytes(["xl/workbook.xml"]), "xlsx"),
        (zip_bytes(["ppt/presentation.xml"]), "pptx"),
        (b"<!DOCTYPE html><html></html>", "html"),
        (b"   <html><body>x</body></html>", "html"),
        (zip_bytes(["other/file.txt"]), None),
        (b"PK\x03\x04 not really a zip", None),
        (b"plain text", None),
    ],
)
def test_sniff_by_signature(data, fmt):
    assert sniff_format(data) == fmt


def test_unsupported_type_is_reported_not_raised():
    d = ExtractionService().extract(b"plain text", "notes.txt", document_type="UNKNOWN")
    assert d.extraction_status == ExtractionStatus.UNSUPPORTED
    assert d.errors[0].code == "UNSUPPORTED_FORMAT"


def test_legacy_binary_office_is_unsupported():
    d = ExtractionService().extract(
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 50, "old.doc", document_type="UNKNOWN"
    )
    assert d.errors[0].code == "LEGACY_OFFICE_FORMAT_UNSUPPORTED"


def test_extension_that_contradicts_content_fails_the_document():
    d = ExtractionService().extract(CASE_PDF, "profile.xlsx", document_type="CASE_PROFILE")
    assert d.extraction_status == ExtractionStatus.FAILED
    assert d.errors[0].code == "FORMAT_MISMATCH"


def test_extractor_exception_is_isolated_and_message_not_returned(monkeypatch):
    def boom(data, name, limits):
        raise RuntimeError("internal detail /secret/path")

    monkeypatch.setitem(svc.EXTRACTORS, "pdf", boom)
    d = ExtractionService().extract(CASE_PDF, "profile.pdf", document_type="CASE_PROFILE")
    assert d.extraction_status == ExtractionStatus.FAILED
    assert d.errors[0].code == "EXTRACTION_ERROR"
    assert "secret" not in d.errors[0].message


def test_limits_are_passed_to_extractors(monkeypatch):
    seen = {}

    def spy(data, name, limits):
        seen["limits"] = limits
        from app.extraction.pdf import extract_pdf

        return extract_pdf(data, name, limits)

    monkeypatch.setitem(svc.EXTRACTORS, "pdf", spy)
    lim = ExtractionLimits(max_pdf_pages=1)
    ExtractionService(lim).extract(CASE_PDF, "p.pdf", document_type="CASE_PROFILE")
    assert seen["limits"] is lim


def test_build_case_reports_missing_blob_errors_and_no_missing_for_unread_docs():
    s = ExtractionService()
    failed = s.extract(b"plain", "x.pdf", document_type="CASE_PROFILE")
    good = s.extract(
        CASE_PDF,
        "cp.pdf",
        document_type="CASE_PROFILE",
        blob_name="09ea7e87-04c1-4d7a-b493-2a212d540424/caseProfile/cp.pdf",
    )
    case = s.build_case("09ea7e87-04c1-4d7a-b493-2a212d540424", [failed, good])
    unread_missing = [m for m in case.missing_evidence if m.document_type == "CASE_PROFILE"]
    # Missing entries come only from the readable document (the failed one contributes none).
    assert unread_missing and not any(m.field_name == "Policy_Number" for m in unread_missing)
    checks = {(c.name, c.document): c.status for c in case.technical_checks}
    assert checks[("READABLE", "x.pdf")] == "FAIL"
    assert checks[("READABLE", "cp.pdf")] == "PASS"


def test_guid_case_key_is_checked_against_blob_folder():
    s = ExtractionService()
    good = s.extract(
        CASE_PDF,
        "cp.pdf",
        document_type="CASE_PROFILE",
        blob_name="09ea7e87-04c1-4d7a-b493-2a212d540424/caseProfile/cp.pdf",
    )
    case = s.build_case("09ea7e87-04c1-4d7a-b493-2a212d540424", [good])
    link = [c for c in case.technical_checks if c.name == "CASE_DOCUMENT_LINK"][0]
    assert link.status == "PASS"
    other = s.build_case("aaaaaaaa-0000-0000-0000-000000000000", [good])
    link = [c for c in other.technical_checks if c.name == "CASE_DOCUMENT_LINK"][0]
    assert link.status == "FAIL"


def test_non_guid_case_key_gives_warning_not_claim():
    s = ExtractionService()
    good = s.extract(
        CASE_PDF,
        "cp.pdf",
        document_type="CASE_PROFILE",
        blob_name="09ea7e87-04c1-4d7a-b493-2a212d540424/caseProfile/cp.pdf",
    )
    case = s.build_case("PB-001", [good])
    link = [c for c in case.technical_checks if c.name == "CASE_DOCUMENT_LINK"][0]
    assert link.status == "WARN"


def test_document_status_partial_is_listed_for_review():
    s = ExtractionService(ExtractionLimits(max_pdf_pages=1))
    d = s.extract(CASE_PDF, "cp.pdf", document_type="CASE_PROFILE")
    assert d.extraction_status == ExtractionStatus.PARTIAL
    case = s.build_case("PB-001", [d])
    assert any("PARTIAL" in r for r in case.review_required)
