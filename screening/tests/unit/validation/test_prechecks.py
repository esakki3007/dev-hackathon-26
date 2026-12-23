"""Pre-checks PRE-01 .. PRE-18, the census count and the fact helpers."""

from datetime import date

import pytest

from app.agent.documents import DocText
from app.agent.grounding import GroundingResult
from app.agent.schema import TextFact
from app.extraction.models import ExtractedDocument, ExtractionStatus, TechnicalError
from app.extraction.service import ExtractionService
from app.validation.census import texas_count
from app.validation.facts import (
    CP,
    Prefill,
    affirmed,
    assign_oe_years,
    facts_from_source,
    mmdd,
    normalise_network,
    normalise_state,
    parse_payer_text,
)
from app.validation.models import RuleStatus
from app.validation.prechecks import doc_type_key, stage_a, stage_b, stage_c
from tests.unit.extraction.pdfgen import text_pdf
from tests.unit.validation.test_agent import facts as source_facts

MB = 1024 * 1024
DOCS = [
    {"document_id": 1, "document_type": "CASE_PROFILE", "blob_name": "g/caseProfile/a.pdf"},
    {"document_id": 2, "document_type": "SOLD_QUOTE", "blob_name": "g/soldQuote/b.pdf"},
]
SIZES = {"g/caseProfile/a.pdf": 1000, "g/soldQuote/b.pdf": 2000}


def by_code(checks):
    return {c.code: c for c in checks}


def a(**kw):
    args = dict(
        case_row={"CaseId": "1"}, product="VISION", product_column_found=True,
        documents=DOCS, blob_sizes=SIZES, max_bytes=20 * MB,
    )  # fmt: skip
    args.update(kw)
    return by_code(stage_a(**args))


# ---------------------------------------------------------------------------- stage A


def test_stage_a_passes_a_good_case():
    assert all(c.result is RuleStatus.PASS for c in a().values())
    assert sorted(a()) == ["PRE-01", "PRE-02", "PRE-03", "PRE-04", "PRE-05"]


def test_unknown_case_stops_at_pre01():
    checks = stage_a(case_row=None, product=None, product_column_found=True, documents=[],
                     blob_sizes={}, max_bytes=MB)  # fmt: skip
    assert [c.code for c in checks] == ["PRE-01"] and checks[0].failed


def test_other_product_fails_pre02():
    assert a(product="DENTAL")["PRE-02"].failed


def test_missing_product_column_is_a_warning():
    assert a(product_column_found=False)["PRE-02"].result is RuleStatus.WARNING


def test_missing_sold_quote_fails_pre03():
    c = a(documents=DOCS[:1])["PRE-03"]
    assert c.failed and "SOLD_QUOTE" in c.message


def test_duplicate_required_document_fails_pre04():
    assert a(documents=[*DOCS, DOCS[1]])["PRE-04"].failed


@pytest.mark.parametrize(
    ("sizes", "text"),
    [({"g/caseProfile/a.pdf": None, "g/soldQuote/b.pdf": 1}, "does not exist"),
     ({"g/caseProfile/a.pdf": 0, "g/soldQuote/b.pdf": 1}, "is empty"),
     ({"g/caseProfile/a.pdf": 30 * MB, "g/soldQuote/b.pdf": 1}, "larger than 20 MB")],
)  # fmt: skip
def test_blob_problems_fail_pre05(sizes, text):
    c = a(blob_sizes=sizes)["PRE-05"]
    assert c.failed and text in c.message


def test_document_type_spellings_match():
    assert doc_type_key("caseProfile") == doc_type_key("CASE_PROFILE") == "CASEPROFILE"


# ---------------------------------------------------------------------------- stage B

PREFILL = Prefill(plan_numbers={"90000100"}, source="prefill.xlsx")


def pdf_doc(name="a.pdf", status=ExtractionStatus.COMPLETED, errors=()):
    return ExtractedDocument(
        document_type="CASE_PROFILE", file_name=name, extraction_status=status, errors=list(errors)
    )


def text(name="a.pdf", pages=("Plan number",), images=()):
    return DocText("DOC-001", "CASE_PROFILE", name, list(pages), list(images))


def b(files=None, texts=None, prefill=PREFILL):
    return by_code(
        stage_b(files=files or [(pdf_doc(), b"%PDF-1.7")], texts=texts or [text()], prefill=prefill)
    )


def test_stage_b_passes_good_files():
    assert all(c.result is RuleStatus.PASS for c in b().values())


def test_missing_prefill_fails_pre06():
    assert b(prefill=None)["PRE-06"].failed
    assert b(prefill=Prefill(source="x"))["PRE-06"].failed


def test_signature_mismatch_fails_pre07():
    assert b(files=[(pdf_doc(), b"PK\x03\x04zip")])["PRE-07"].failed


@pytest.mark.parametrize("code", ["PDF_ENCRYPTED", "PDF_CORRUPT"])
def test_encrypted_or_corrupt_fails_pre08(code):
    d = pdf_doc(status=ExtractionStatus.FAILED, errors=[TechnicalError(code=code, message="x")])
    c = b(files=[(d, b"%PDF")])["PRE-08"]
    assert c.failed and code in c.message


def test_scanned_pdf_is_a_pre09_warning_when_rendered():
    assert b(texts=[text(pages=("",), images=(b"png",))])["PRE-09"].result is RuleStatus.WARNING


def test_scanned_pdf_that_cannot_be_rendered_fails_pre09():
    assert b(texts=[text(pages=("",))])["PRE-09"].failed


# ---------------------------------------------------------------------------- stage C

PAGE = "DOC-001"
GOOD = dict(
    plan_number=("90000100", PAGE, 1, "q"),
    planholder_name=("Acme Corp", PAGE, 1, "q"),
    legal_address_state=("New Jersey", PAGE, 1, "q"),
    effective_date=("01/01/2026", PAGE, 1, "q"),
    anniversary_date=("01/01/2027", PAGE, 1, "q"),
    employer_pct_employee=(50, PAGE, 1, "q"),
    employer_pct_dependents=(0, PAGE, 1, "q"),
    oe_from=("12/01", PAGE, 1, "q"),
    oe_to=("12/31", PAGE, 1, "q"),
    oe_transfer=("01/01", PAGE, 1, "q"),
    vision_network_plan_text=("VSP Signature Plan B", PAGE, 1, "q"),
    first_of_month_waiting_period=(True, PAGE, 1, "q"),
    vision_coverage_end=("END_OF_MONTH", PAGE, 1, "q"),
)


def cp(no="01", state="NJ", model=""):
    return CP(no, "", state, model, "", "", "", "", "", "", "", "", "", "", "", "", "t")


def c(case_name="Acme Corp", prefill=None, rejected=(), unverified=(), **overrides):
    sf = source_facts(**{**GOOD, **overrides})
    pre = prefill or Prefill(plan_numbers={"90000100"}, cps=[cp()], source="p")
    f = facts_from_source("1", sf, pre, census_tx=None)
    g = GroundingResult(sf, list(rejected), list(unverified))
    return by_code(
        stage_c(
            grounding=g, facts=f, prefill=pre, sit_states={"NJ", "WA", "TX"}, case_name=case_name
        )
    )


def test_stage_c_passes_good_facts():
    assert {k: v.result for k, v in c().items() if v.result is not RuleStatus.PASS} == {}


def test_rejected_evidence_is_a_pre10_warning():
    assert (
        c(rejected=["buy_up_included: evidence not found"])["PRE-10"].result is RuleStatus.WARNING
    )


def test_missing_required_fact_fails_pre11():
    chk = c(plan_number=(None, None, None, None))["PRE-11"]
    assert chk.failed and "plan_number" in chk.message


def test_anniversary_before_effective_fails_pre11():
    assert c(anniversary_date=("01/01/2025", PAGE, 1, "q"))["PRE-11"].failed


def test_situs_outside_sit_rules_fails_pre12():
    checks = c(legal_address_state=("OH", PAGE, 1, "q"))
    assert checks["PRE-12"].failed


def test_unknown_network_fails_pre13():
    assert c(vision_network_plan_text=("EyeMed", PAGE, 1, "q"))["PRE-13"].failed


def test_plan_not_in_prefill_fails_pre14():
    assert c(plan_number=("12345", PAGE, 1, "q"))["PRE-14"].failed


def test_situs_differs_from_cp01_fails_pre15():
    assert c(prefill=Prefill(plan_numbers={"90000100"}, cps=[cp(state="NY")]))["PRE-15"].failed


def test_contributory_untied_without_oe_dates_fails_pre16():
    assert c(oe_from=(None, None, None, None))["PRE-16"].failed


def test_wa_without_low_vision_fails_pre17():
    pre = Prefill(plan_numbers={"90000100"}, cps=[cp(state="WA")])
    assert c(prefill=pre, legal_address_state=("WA", PAGE, 1, "q"))["PRE-17"].failed


def test_name_mismatch_is_only_a_pre18_warning():
    assert c(case_name="Totally Different LLC")["PRE-18"].result is RuleStatus.WARNING
    assert c(case_name="ACME CORP (masked)")["PRE-18"].result is RuleStatus.PASS


# ---------------------------------------------------------------------------- census


def census_doc(rows, header=("Employee_ID", "Work_State")):
    import io

    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Census"
    ws.append(list(header))
    for r in rows:
        ws.append(list(r))
    buf = io.BytesIO()
    wb.save(buf)
    return ExtractionService().extract(
        buf.getvalue(), "census.xlsx", document_type="EMPLOYEE_CENSUS"
    )


def test_census_counts_texas_employees():
    n = texas_count(census_doc([("1", "TX"), ("2", "Texas"), ("3", "NJ")]))
    assert n.texas == 2 and "Work_State" in n.detail


def test_census_without_a_state_column_gives_none(workbook_doc):
    assert texas_count(workbook_doc).texas is None  # the test workbook has no employee rows
    assert texas_count(None).texas is None


def test_census_count_beats_the_case_profile_answer():
    sf = source_facts(**GOOD, texas_employees_answer=(False, PAGE, 1, "q"))
    f = facts_from_source("1", sf, Prefill(), census_tx=3)
    assert f.texas_employees == 3 and f.texas_source == "census" and f.texas_notes


def test_case_profile_answer_is_the_fallback_with_a_note():
    sf = source_facts(**GOOD, texas_employees_answer=(True, PAGE, 1, "q"))
    f = facts_from_source("1", sf, Prefill(), census_tx=None, census_detail="no state column")
    assert f.texas_employees == 1 and f.texas_source == "case_profile"
    assert "no state column" in f.texas_notes[0]


# ---------------------------------------------------------------------------- fact helpers


def test_non_contributory_needs_both_percentages_at_100():
    both = {
        "employer_pct_employee": (100, PAGE, 1, "q"),
        "employer_pct_dependents": (100, PAGE, 1, "q"),
    }
    full = facts_from_source("1", source_facts(**{**GOOD, **both}), Prefill(), census_tx=None)
    assert full.non_contributory is True
    assert (
        facts_from_source("1", source_facts(**GOOD), Prefill(), census_tx=None).non_contributory
        is False
    )
    unknown = source_facts(**{**GOOD, "employer_pct_dependents": (None, None, None, None)})
    assert facts_from_source("1", unknown, Prefill(), census_tx=None).non_contributory is None


def test_parsed_who_pays_text_overrides_the_model_percentages():
    sf = source_facts(
        **GOOD, vision_who_pays_text=("Employer 100% (employee and dependents)", PAGE, 1, "q")
    )
    f = facts_from_source("1", sf, Prefill(), census_tx=None)
    assert (f.employer_pct_employee, f.employer_pct_dependents) == (100, 100)
    assert f.non_contributory is True


def _with_tied(evidence):
    sf = source_facts(**GOOD)
    sf.tied_statements = [TextFact(value=evidence, document_id=PAGE, page=1, evidence=evidence)]
    return facts_from_source("1", sf, Prefill(), census_tx=None)


def test_a_negated_tied_statement_is_not_tied():
    assert _with_tied("Vision is sold with Dental.").tied is True
    assert _with_tied("Vision is not sold with Dental.").tied is False


def test_oe_years_are_assigned_from_the_anniversary():
    assert assign_oe_years("12/01", "12/31", "01/01", date(2027, 1, 1)) == (
        date(2026, 12, 1),
        date(2026, 12, 31),
        date(2027, 1, 1),
    )
    assert assign_oe_years("11/15", "01/15", "02/01", date(2027, 2, 1))[1] == date(2027, 1, 15)
    assert assign_oe_years(None, "12/31", "01/01", date(2027, 1, 1)) == (None, None, None)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("VSP/Full Feature - Signature Plan B", "VSP"), ("Davis Vision", "Davis"),
     ("Avesis", "Avesis"), ("VSP or Davis", None), ("EyeMed", None), (None, None)],
)  # fmt: skip
def test_network_normalisation(text, expected):
    assert normalise_network(text) == expected


def test_state_and_date_helpers():
    assert normalise_state("New Jersey") == "NJ" and normalise_state("tx") == "TX"
    assert normalise_state("Atlantis") is None
    assert mmdd("12/1") == "1201" and mmdd("2026-11-01") == "1101" and mmdd(None) == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [("Employee 100%", (0, 0)), ("Company 100% (employee and dependents)", (100, 100)),
     ("Company 50% employee / 0% dependents", (50, 0)), ("unclear", None)],
)  # fmt: skip
def test_payer_text(text, expected):
    assert parse_payer_text(text) == expected


def test_negated_statements_are_not_affirmations():
    import re

    tied = re.compile(r"sold with dental", re.I)
    assert affirmed(tied, "Vision is sold with Dental.")
    assert not affirmed(tied, "Vision is not sold with Dental.")


def test_pdf_fixture_is_valid():  # guards the generator used across these tests
    assert text_pdf([(72, 72, "x", 11, False)]).startswith(b"%PDF")
