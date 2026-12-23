"""A damaged upload is a document problem (FAILED, a PRE-0x reason, no model call), never a
technical ERROR. Regression: a corrupt %PDF- file used to end in ERROR (PdfiumError)."""

from types import SimpleNamespace as NS

import pytest

from app.agent.documents import build_doc_text
from tests.unit.validation.test_pipeline import BLOBS, CASE, FakeBlobs, fast_retries, make  # noqa: F401

CORRUPT_PDF = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog garbage that is not a real pdf \x00\x01\x02"


def replace_quote(data: bytes):
    files = {**BLOBS, "g/soldQuote/quote.pdf": data}
    return make(blobs=FakeBlobs(files=files))


def test_corrupt_pdf_fails_pre08_without_a_model_call():
    proc, _ = replace_quote(CORRUPT_PDF)
    out = proc.process(CASE).output
    assert out.status == "FAILED", out.summary
    assert "PRE-08" in out.summary
    assert proc.llm.calls == []


def test_pdf_with_only_a_header_fails_pre08():
    proc, _ = replace_quote(b"%PDF-1.4\n")
    out = proc.process(CASE).output
    assert out.status == "FAILED" and "PRE-08" in out.summary and proc.llm.calls == []


def test_file_that_is_not_a_pdf_fails_pre07():
    proc, _ = replace_quote(b"this is plain text, not a pdf")
    out = proc.process(CASE).output
    assert out.status == "FAILED" and "PRE-07" in out.summary and proc.llm.calls == []


def test_corrupt_workbook_is_a_document_failure_not_an_error():
    files = {**BLOBS, "g/employeeCensus/workbook.xlsx": b"PK\x03\x04 not really a workbook"}
    proc, _ = make(blobs=FakeBlobs(files=files))
    out = proc.process(CASE).output
    assert out.status == "FAILED", out.summary
    assert proc.llm.calls == []


@pytest.mark.parametrize("data", [CORRUPT_PDF, b"%PDF-1.4\n", b""])
def test_build_doc_text_never_raises_on_damaged_pdf(data):
    doc = NS(
        document_id="1", file_name="x.pdf", document_type="SOLD_QUOTE", content=NS(format="PDF")
    )
    text = build_doc_text(1, doc, data)
    assert text.images == [] and not text.has_text
