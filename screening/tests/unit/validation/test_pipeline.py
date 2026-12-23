"""The case processor end to end, with fakes for SQL, Blob Storage and the model.

PB-001 is rebuilt as two small PDFs (Case Profile, Sold Quote) plus the business workbook as the
Phoenix pre-fill. The scripted model returns SourceFacts quoting those PDFs, so the run goes
through extraction, grounding, all pre-checks, the rules and the recording, and must produce
the golden PB-001 changes. The SQL schema is the FAKE sample schema, not the real one."""

import json
from types import SimpleNamespace as NS

import pytest
from tenacity import wait_none

from app.core.exceptions import Conflict, NotFound, UpstreamUnavailable
from app.db.repository import CaseRepository
from app.db.validation_writer import ValidationWriter
from app.extraction.service import ExtractionService
from app.validation import pipeline as pipeline_mod
from app.validation.constants import Outcome
from app.validation.pipeline import CaseProcessor, OutputCache, output_blob_name
from tests.unit.extraction.pdfgen import text_pdf
from tests.unit.test_repository import col
from tests.unit.validation.conftest import WORKBOOK
from tests.unit.validation.test_agent import ScriptedLLM, facts, reply
from tests.unit.validation.test_writer import CASE, WriteDb

PROFILE = [
    "Planholder: Brightwater Realty Group LLC (MASKED)",
    "Plan number: 90000100",
    "Legal address state: NJ",
    "Effective date: 12/01/2026",
    "Anniversary date: 12/01/2027",
    "Vision network: VSP/Full Feature - Signature Plan B",
    "Include Vision Access: No",
    "Eligible employees in Texas? No",
]
QUOTE = [
    "Who pays: Employee 100%",
    "Vision is sold with Dental.",
    "Enrollment from: 11/01",
    "Enrollment to: 11/30",
    "Election transfer: 12/01",
    "First of month waiting period: Yes",
    "Vision coverage end: End of the month",
    "Dental on plan: Yes",
    "Buy Up: N",
]
BLOBS = {
    "g/caseProfile/profile.pdf": text_pdf(
        [(72, 72 + 16 * i, t, 10, False) for i, t in enumerate(PROFILE)]
    ),
    "g/soldQuote/quote.pdf": text_pdf(
        [(72, 72 + 16 * i, t, 10, False) for i, t in enumerate(QUOTE)]
    ),
    "g/employeeCensus/workbook.xlsx": WORKBOOK.read_bytes(),
}


def q(doc, text, value):
    return (value, doc, 1, text)


GOOD = dict(
    planholder_name=q("DOC-001", PROFILE[0], "Brightwater Realty Group LLC (MASKED)"),
    plan_number=q("DOC-001", PROFILE[1], "90000100"),
    legal_address_state=q("DOC-001", PROFILE[2], "NJ"),
    effective_date=q("DOC-001", PROFILE[3], "12/01/2026"),
    anniversary_date=q("DOC-001", PROFILE[4], "12/01/2027"),
    vision_network_plan_text=q("DOC-001", PROFILE[5], "VSP/Full Feature - Signature Plan B"),
    include_vision_access=q("DOC-001", PROFILE[6], False),
    texas_employees_answer=q("DOC-001", PROFILE[7], False),
    vision_who_pays_text=q("DOC-002", QUOTE[0], "Employee 100%"),
    employer_pct_employee=q("DOC-002", QUOTE[0], 0),
    employer_pct_dependents=q("DOC-002", QUOTE[0], 0),
    oe_from=q("DOC-002", QUOTE[2], "11/01"),
    oe_to=q("DOC-002", QUOTE[3], "11/30"),
    oe_transfer=q("DOC-002", QUOTE[4], "12/01"),
    first_of_month_waiting_period=q("DOC-002", QUOTE[5], True),
    vision_coverage_end=q("DOC-002", QUOTE[6], "END_OF_MONTH"),
    dental_on_plan=q("DOC-002", QUOTE[7], True),
    buy_up_included=q("DOC-002", QUOTE[8], False),
)


def good_payload(**overrides):
    data = facts(**{**GOOD, **overrides}).model_dump()
    data["tied_statements"] = [
        {"value": "Vision is sold with Dental.", "document_id": "DOC-002", "page": 1,
         "evidence": "Vision is sold with Dental."}
    ]  # fmt: skip
    return data


class FakeBlobs:
    def __init__(self, files=None, fail_download=False, fail_upload=False):
        self.files = dict(BLOBS if files is None else files)
        self.uploaded: dict[str, bytes] = {}
        self.fail_download, self.fail_upload = fail_download, fail_upload
        self.downloads = 0

    def get_properties(self, name):
        if name not in self.files:
            raise NotFound("Blob or container not found")
        return NS(size=len(self.files[name]), content_type=None)

    def download_bytes(self, name):
        self.downloads += 1
        if self.fail_download:
            raise UpstreamUnavailable("Storage unavailable")
        return self.files[name], self.get_properties(name)

    def upload_json(self, name, data):
        if self.fail_upload:
            raise UpstreamUnavailable("Storage unavailable")
        self.uploaded[name] = data

    def download_json(self, name):
        if name not in self.uploaded:
            raise NotFound("Blob or container not found")
        return self.uploaded[name]


def make_db(blob_names=None, product="VISION"):
    db = WriteDb(case_extra=[col("Case", "Product", "nvarchar", 4, "YES", 20)])
    db.case_rows = {
        CASE: {"CaseId": CASE, "CaseName": "Brightwater Realty Group LLC", "Status": "UPLOADED",
               "Product": product}
    }  # fmt: skip
    names = list(BLOBS) if blob_names is None else blob_names
    db.doc_rows = [{"DocumentId": i, "CaseId": CASE, "BlobPath": n} for i, n in enumerate(names, 1)]
    return db


def make(db=None, blobs=None, llm="good", write=False, **kw):
    db = db or make_db()
    repo = CaseRepository(db)
    if llm == "good":
        llm = ScriptedLLM(reply(good_payload()))
    proc = CaseProcessor(
        repo=repo, blobs=blobs or FakeBlobs(), extraction=ExtractionService(),
        store=__import__("app.validation.rules_store", fromlist=["get_rules"]).get_rules(),
        writer=ValidationWriter(repo, db), llm=llm, write=write, cache=OutputCache(), **kw,
    )  # fmt: skip
    return proc, db


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(pipeline_mod, "wait_exponential", lambda **_: wait_none())


def changes(out):
    return sorted(
        ([c.screen, c.cp_no, c.field, c.old_value, c.new_value] for c in out.field_changes),
        key=json.dumps,
    )


def audit_actions(db):
    return [p[2] for s, p in db.writes if s.startswith("INSERT INTO [dbo].[Auditlogs]")]


# ---------------------------------------------------------------------------- happy path


def test_dry_run_produces_the_golden_pb001_build(golden):
    proc, db = make()
    res = proc.process(CASE)
    out = res.output
    assert res.mode == "DRY_RUN" and out.status == "COMPLETED" and not db.writes
    assert out.outcome == Outcome.BUILD_COMPLETE_READY_FOR_QA.value
    assert changes(out) == sorted(golden["PB-001"]["changes"], key=json.dumps)
    assert [r.rule_id for r in out.rule_results] == [f"VIS-R{i:02d}" for i in range(1, 15)]
    assert {p.rule_id for p in out.prechecks} == {f"PRE-{i:02d}" for i in range(1, 19)}
    assert out.extraction.input_tokens == 1000 and out.extraction.path == "text"
    assert out.source_facts["plan_number"]["evidence"] == "Plan number: 90000100"
    assert "Recommendation only" in out.summary
    assert proc.latest_output(CASE) == out


def test_the_model_reads_only_case_documents():
    proc, _ = make()
    proc.process(CASE)
    sent = proc.llm.calls[0]["messages"][0]["content"][0]["text"]
    assert 'id="DOC-001" type="CASE_PROFILE"' in sent and 'id="DOC-002" type="SOLD_QUOTE"' in sent
    assert "DOC-003" not in sent and "Phoenix_CPs" not in sent  # census / pre-fill not sent


def test_write_mode_records_everything_in_order():
    blobs = FakeBlobs()
    proc, db = make(blobs=blobs, write=True)
    res = proc.process(CASE)
    assert res.mode == "WRITTEN" and res.output_blob == "CASE-001/outputs/run-3.json"
    saved = json.loads(blobs.uploaded["CASE-001/outputs/run-3.json"])
    assert saved["schema_version"] == "1.0" and saved["run_number"] == 3
    assert db.writes[0][1] == ("VALIDATING", CASE, "UPLOADED")  # the claim comes first
    assert db.writes[-1][1] == ("REVIEW_PENDING", CASE, "VALIDATING")  # status change last
    results = [p for s, p in db.writes if "ValidationResults" in s]
    assert {p[2] for p in results} <= {f"VIS-R{i:02d}" for i in range(1, 15)}  # rules with a field
    assert all(set(json.loads(p[4])) == {"message", "description", "cp"} for p in results)
    assert audit_actions(db) == [
        "VALIDATION_STARTED",
        "DOCUMENTS_EXTRACTED",
        "VALIDATION_COMPLETED",
    ]
    assert proc.latest_output(CASE).run_number == 3


def test_claim_conflict_is_raised_before_any_work():
    db = make_db()
    db.allow_rows = 0
    proc, _ = make(db=db, write=True)
    with pytest.raises(Conflict):
        proc.process(CASE)
    assert proc.llm.calls == []


# ---------------------------------------------------------------------------- FAILED path


def test_stage_a_failure_makes_no_llm_call_and_records_the_reason():
    proc, db = make(db=make_db(blob_names=["g/caseProfile/profile.pdf"]), write=True)
    res = proc.process(CASE)
    assert res.output.status == "FAILED" and proc.llm.calls == []
    rows = [p for s, p in db.writes if "ValidationResults" in s]
    assert rows == []  # a pre-check is not an approved field: no ValidationResults row
    assert any("PRE-03" in str(p) for s, p in db.writes if "Auditlogs" in s)
    assert db.writes[-1][1] == ("VALIDATION_FAILED", CASE, "VALIDATING")
    assert audit_actions(db) == ["VALIDATION_STARTED", "VALIDATION_FAILED"]
    run = next(p for s, p in db.writes if s.startswith("UPDATE [dbo].[ValidationRuns]"))
    assert run[0] == "FAILED"


def test_other_product_fails_pre02():
    proc, _ = make(db=make_db(product="DENTAL"))
    out = proc.process(CASE).output
    assert out.status == "FAILED" and any(
        p.rule_id == "PRE-02" and p.result == "FAIL" for p in out.prechecks
    )


def test_missing_blob_fails_pre05():
    files = {k: v for k, v in BLOBS.items() if "quote" not in k}
    proc, _ = make(blobs=FakeBlobs(files=files))
    out = proc.process(CASE).output
    assert out.status == "FAILED" and "PRE-05" in out.summary


def test_stage_b_failure_without_prefill_makes_no_llm_call():
    proc, _ = make(db=make_db(blob_names=["g/caseProfile/profile.pdf", "g/soldQuote/quote.pdf"]))
    out = proc.process(CASE).output
    assert out.status == "FAILED" and "PRE-06" in out.summary and proc.llm.calls == []


def test_invalid_model_output_twice_fails():
    bad = good_payload()
    bad["employer_pct_employee"]["value"] = 400
    proc, _ = make(llm=ScriptedLLM(reply(bad), reply(bad)))
    out = proc.process(CASE).output
    assert out.status == "FAILED" and out.extraction.error == "LLM_SCHEMA_INVALID"


def test_fabricated_required_fact_is_nulled_then_fails_pre11():
    payload = good_payload(plan_number=q("DOC-001", "Plan number: 99999999", "99999999"))
    proc, _ = make(llm=ScriptedLLM(reply(payload)))
    out = proc.process(CASE).output
    pre = {p.rule_id: p for p in out.prechecks}
    assert out.status == "FAILED" and pre["PRE-11"].result == "FAIL"
    assert pre["PRE-10"].result == "WARNING" and "plan_number" in pre["PRE-10"].message


# ---------------------------------------------------------------------------- ERROR path


def test_model_timeout_goes_to_the_error_status():
    proc, db = make(llm=ScriptedLLM(TimeoutError()), write=True)
    res = proc.process(CASE)
    assert res.mode == "ERROR_RECORDED" and res.output.status == "ERROR"
    assert db.writes[-1][1] == ("VALIDATION_ERROR", CASE, "VALIDATING")
    assert audit_actions(db)[-1] == "VALIDATION_ERROR"


def test_blob_outage_is_retried_then_recorded_as_error():
    blobs = FakeBlobs(fail_download=True)
    proc, db = make(blobs=blobs, write=True)
    res = proc.process(CASE)
    assert res.mode == "ERROR_RECORDED" and blobs.downloads == 3  # tenacity: 3 attempts
    assert proc.llm.calls == []
    assert db.writes[-1][1] == ("VALIDATION_ERROR", CASE, "VALIDATING")


def test_output_blob_failure_never_marks_the_case_validated():
    proc, db = make(blobs=FakeBlobs(fail_upload=True), write=True)
    res = proc.process(CASE)
    assert res.mode == "ERROR_RECORDED"
    statuses = [p[0] for s, p in db.writes if s.startswith("UPDATE [dbo].[Case]")]
    assert "REVIEW_PENDING" not in statuses and statuses[-1] == "VALIDATION_ERROR"


def test_error_that_cannot_be_recorded_is_reported():
    db = make_db()
    proc, _ = make(db=db, llm=ScriptedLLM(TimeoutError()), write=True)
    h = proc.claim(CASE)
    db.allow_rows = 0  # the status moved: the error update cannot apply
    res = proc.process(CASE, h)
    assert res.mode == "NOT_RECORDED"


def test_output_blob_name():
    assert output_blob_name("abc", 4) == "abc/outputs/run-4.json"


def test_without_an_llm_the_case_is_an_error_and_no_data_leaves():
    proc, db = make(llm=None, write=True)
    res = proc.process(CASE)
    assert res.mode == "ERROR_RECORDED" and res.output.status == "ERROR"
    assert db.writes[-1][1] == ("VALIDATION_ERROR", CASE, "VALIDATING")
    dry, _ = make(llm=None)
    assert dry.process(CASE).mode == "DRY_RUN"


def test_a_failed_finish_overwrites_the_completed_output_blob():
    blobs = FakeBlobs()
    db = make_db()
    proc, _ = make(db=db, blobs=blobs, write=True)
    h = proc.claim(CASE)
    real = proc.writer.finish

    def finish_fails(*a, **kw):
        if kw.get("case_status") == "REVIEW_PENDING":
            raise UpstreamUnavailable("SQL unavailable")
        return real(*a, **kw)

    proc.writer.finish = finish_fails
    res = proc.process(CASE, h)
    assert res.mode == "ERROR_RECORDED"
    saved = json.loads(blobs.uploaded[output_blob_name(CASE, 3)])
    assert saved["status"] == "ERROR"  # no COMPLETED file is left behind


def test_the_claim_is_never_retried():
    db = make_db()
    proc, _ = make(db=db, write=True)
    calls = []

    def start(*a, **kw):
        calls.append(1)
        raise UpstreamUnavailable("SQL unavailable")

    proc.writer.start = start
    with pytest.raises(UpstreamUnavailable):
        proc.claim(CASE)
    assert calls == [1]


# ---------------------------------------------------------------------------- products


ALL3 = ("VISION", "ALL", "DENTAL")


def test_all_runs_vision_rules_and_records_dental_as_not_evaluated():
    proc, _ = make(db=make_db(product="ALL"), products=ALL3)
    out = proc.process(CASE).output
    assert out.status == "COMPLETED"
    den = [r for r in out.rule_results if r.rule_id == "DEN-00"]
    assert len(den) == 1 and den[0].result == "NOT_EVALUATED"
    summary = out.validation_summary
    assert summary["total_rules"] == 15 and summary["not_evaluated"] == 1
    assert summary["passed_rules"] + summary["failed_rules"] + summary["review_required"] == 14


def test_dental_only_fails_pre02_with_the_reason():
    proc, _ = make(db=make_db(product="DENTAL"), products=ALL3)
    out = proc.process(CASE).output
    pre02 = next(p for p in out.prechecks if p.rule_id == "PRE-02")
    assert out.status == "FAILED" and pre02.result == "FAIL" and "Dental" in pre02.message


def test_vision_has_no_dental_row_and_counts_match_the_rules():
    proc, _ = make(products=ALL3)
    out = proc.process(CASE).output
    assert all(r.rule_id != "DEN-00" for r in out.rule_results)
    s = out.validation_summary
    assert s["total_rules"] == len(out.rule_results) == 14
    assert out.matching["fields_changed"] == len(out.field_changes)


def test_summary_and_matching_survive_a_json_round_trip():
    proc, _ = make(products=ALL3)
    out = proc.process(CASE).output
    data = json.loads(out.model_dump_json())
    assert "validation_summary" in data and "matching" in data
    assert type(out).model_validate(data).validation_summary == out.validation_summary
