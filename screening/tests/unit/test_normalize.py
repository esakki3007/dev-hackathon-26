"""AI evidence rule and normalization behaviour. Pure logic, no I/O."""

from app.extraction import normalize
from app.extraction.models import (
    DocumentContent,
    ExtractedDocument,
    ExtractedField,
    ExtractionMethod,
    ExtractionStatus,
    FieldStatus,
    SourceLocation,
)


def fld(label, value, doc="cp.pdf", page=1):
    return ExtractedField(
        field_name=label,
        raw_label=label,
        value=value,
        source=SourceLocation(document=doc, page=page),
        method=ExtractionMethod.PDF_TEXT,
    )


def doc_with(fields, doc_type="CASE_PROFILE", blocks=None):
    content = DocumentContent(
        format="pdf", status=ExtractionStatus.COMPLETED, fields=fields, blocks=blocks or []
    )
    return ExtractedDocument(
        document_type=doc_type,
        file_name="cp.pdf",
        extraction_status=ExtractionStatus.COMPLETED,
        content=content,
    )


# ---- normalization -------------------------------------------------------------------------


def test_known_label_maps_to_canonical_name_and_keeps_raw_value():
    out = normalize.normalize_document(
        doc_with([fld("Policy number", "90000100"), fld("Effective date", "12/01/2026")]),
        "CASE_PROFILE",
        "case-1",
    )
    by = {f.field_name: f for f in out.content.fields}
    assert by["Policy_Number"].value == "90000100" and by["Policy_Number"].mapped
    assert by["Effective_Date"].value == "12/01/2026"
    assert by["Effective_Date"].raw_label == "Effective date"


def test_leading_zeros_are_preserved():
    out = normalize.normalize_document(
        doc_with([fld("Policy number", "00900100")]), "CASE_PROFILE", "c"
    )
    assert out.content.fields[0].value == "00900100"


def test_unknown_label_is_kept_unmapped_not_dropped():
    out = normalize.normalize_document(doc_with([fld("Shoe size", "42")]), "CASE_PROFILE", "c")
    f = out.content.fields[0]
    assert f.field_name == "shoe_size" and f.mapped is False and f.value == "42"


def test_label_for_other_document_type_is_not_mapped():
    # "Tracking code" style labels only apply to the sold quote.
    out = normalize.normalize_document(
        doc_with([fld("Buy Up", "N")], doc_type="CASE_PROFILE"), "CASE_PROFILE", "c"
    )
    assert out.content.fields[0].mapped is False


def test_missing_evidence_only_names_required_fields_not_present():
    fields = [fld("Policy number", "90000100")]
    missing = normalize.missing_evidence(
        "CASE_PROFILE",
        normalize.normalize_document(doc_with(fields), "CASE_PROFILE", "c").content.fields,
    )
    names = {m.field_name for m in missing}
    assert "Policy_Number" not in names and "Situs_State" in names
    situs = next(m for m in missing if m.field_name == "Situs_State")
    assert "Q17" in situs.reason


def test_empty_value_counts_as_missing():
    f = [fld("Policy number", "")]
    out = normalize.normalize_document(doc_with(f), "CASE_PROFILE", "c")
    assert any(
        m.field_name == "Policy_Number"
        for m in normalize.missing_evidence("CASE_PROFILE", out.content.fields)
    )


def test_text_pattern_derives_tracking_code_with_evidence():
    from app.extraction.models import ContentBlock

    block = ContentBlock(
        kind="heading",
        text="MOCK Sold Quote - Valid until 10/01/2026 - Tracking Code MOCK-00001-05",
        source=SourceLocation(document="sq.pdf", page=1),
        method=ExtractionMethod.PDF_TEXT,
    )
    out = normalize.normalize_document(
        doc_with([], "SOLD_QUOTE", blocks=[block]), "SOLD_QUOTE", "c"
    )
    by = {f.field_name: f for f in out.content.fields}
    assert by["Tracking_Code"].value == "MOCK-00001-05"
    assert by["Quote_Valid_Until"].value == "10/01/2026"
    assert "pattern on text" in by["Tracking_Code"].note


def test_conflict_between_documents_is_reported_not_resolved():
    a = doc_with([fld("Effective date", "12/01/2026", doc="a.pdf")])
    b = doc_with([fld("Effective date", "01/01/2027", doc="b.pdf")])
    na = normalize.normalize_document(a, "CASE_PROFILE", "c")
    nb = normalize.normalize_document(b, "CASE_PROFILE", "c")
    cs = normalize.conflicts({"0": na.content.fields, "1": nb.content.fields})
    assert len(cs) == 1 and cs[0].field_name == "Effective_Date"
    assert cs[0].status == FieldStatus.REVIEW_REQUIRED


def test_rate_guarantee_term_vs_approved_months_is_flagged():
    from app.extraction.models import ContentBlock

    rg = fld("Rate Guarantee", "2 Years", doc="sq.pdf")
    rg = rg.model_copy(update={"field_name": "Rate_Guarantee", "mapped": True})
    block = ContentBlock(
        kind="paragraph",
        text="Rate guarantee approved 27 months for all quoted",
        source=SourceLocation(document="sq.pdf", page=2),
        method=ExtractionMethod.PDF_TEXT,
    )
    d = normalize.normalize_document(
        doc_with([rg], "SOLD_QUOTE", blocks=[block]), "SOLD_QUOTE", "c"
    )
    cs = normalize.conflicts({"0": d.content.fields})
    assert [c.field_name for c in cs] == ["Rate_Guarantee_Term"]


def test_workbook_rows_are_filtered_by_case_and_keep_cell_coordinates():
    from app.extraction.models import ExtractedCell

    cells = [
        ExtractedCell(
            sheet="Plan_Cases", coordinate="A1", row=1, column=1, raw_value="Case_ID", data_type="s"
        ),
        ExtractedCell(
            sheet="Plan_Cases",
            coordinate="B1",
            row=1,
            column=2,
            raw_value="Plan_Number",
            data_type="s",
        ),
        ExtractedCell(
            sheet="Plan_Cases", coordinate="A2", row=2, column=1, raw_value="PB-001", data_type="s"
        ),
        ExtractedCell(
            sheet="Plan_Cases",
            coordinate="B2",
            row=2,
            column=2,
            raw_value="90000100",
            data_type="s",
        ),
        ExtractedCell(
            sheet="Plan_Cases", coordinate="A3", row=3, column=1, raw_value="PB-002", data_type="s"
        ),
        ExtractedCell(
            sheet="Plan_Cases",
            coordinate="B3",
            row=3,
            column=2,
            raw_value="90000101",
            data_type="s",
        ),
    ]
    doc = ExtractedDocument(
        document_type="EMPLOYEE_CENSUS",
        file_name="census.xlsx",
        extraction_status=ExtractionStatus.COMPLETED,
        content=DocumentContent(format="xlsx", status=ExtractionStatus.COMPLETED, cells=cells),
    )
    fields = normalize.workbook_fields(doc, "PB-001")
    assert {f.field_name for f in fields} == {"Plan_Cases.Case_ID", "Plan_Cases.Plan_Number"}
    plan = next(f for f in fields if f.field_name == "Plan_Cases.Plan_Number")
    assert (
        plan.value == "90000100" and plan.source.cell == "B2" and plan.source.sheet == "Plan_Cases"
    )
