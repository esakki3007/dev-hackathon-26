"""POST /case/{id}/validate: waits for the run and returns the results (fake processor, no SQL)."""

import json
from concurrent.futures import Future
from types import SimpleNamespace as NS

import pytest

from app.core.exceptions import AppError
from app.validation.models import CPCreate, FieldChange
from app.validation.output import BuildOutput, ExtractionInfo, RuleRow, failed_output
from app.validation.pipeline import RunResult
from tests.conftest import KEY
from tests.integration.test_validation_api import ROW, FakeProc, FakeRunner

DOCS = [
    {
        "blob_name": "C1/caseProfile/abc.pdf",
        "document_type": "CASE_PROFILE",
        "row": {"FileName": "PB-001 Case Profile.pdf", "BlobName": "C1/caseProfile/abc.pdf"},
    },
    {"blob_name": "C1/soldQuote/def.docx", "document_type": "SOLD_QUOTE", "row": {}},
]


def completed(**kw) -> BuildOutput:
    base = {
        "case_id": "C1",
        "run_number": 5,
        "status": "COMPLETED",
        "processed_at": "2026-12-22T00:00:00Z",
        "summary": "s",
        "outcome": "ROUTE_TO_INITIAL_UW",
        "outcome_label": "Route to Initial UW",
        "rule_results": [
            RuleRow(rule_id="VIS-R01", result="PASS", message="ok"),
            RuleRow(rule_id="VIS-R04", result="FAIL", message="non-standard dates"),
            RuleRow(rule_id="VIS-R09", result="WARNING", message="check"),
        ],
        "prechecks": [RuleRow(rule_id="PRE-10", result="PASS", message="ok")],
        "field_changes": [
            FieldChange(
                system="PHOENIX", screen="VSPP01", field="Waiting", old_value="A", new_value="B",
                rule_id="VIS-R04", reason="why",
            )
        ],
        "cps_to_create": [CPCreate(cp_no="1234", copy_from_cp="1000", state="TX")],
        "extraction": ExtractionInfo(model_deployment="gpt-5.4-2026-03-05"),
    }  # fmt: skip
    return BuildOutput(**{**base, **kw})


class DocRepo:
    def __init__(self, inner, fail_docs=False):
        self._inner, self.fail_docs = inner, fail_docs

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def list_case_documents(self, case_id):
        if self.fail_docs:
            raise AppError("down")
        return DOCS


class DoneRunner(FakeRunner):
    """submit() returns a finished Future, like a run that ended before the caller waited."""

    def __init__(self, result=None, busy=False):
        super().__init__(busy)
        self.result = result

    def submit(self, case_id, handle):
        super().submit(case_id, handle)
        f: Future = Future()
        f.set_result(self.result)
        return f


class SlowRunner(FakeRunner):
    def __init__(self):
        super().__init__()
        self.future: Future = Future()

    def submit(self, case_id, handle):
        super().submit(case_id, handle)
        return self.future


@pytest.fixture
def api(client):
    proc = FakeProc(write=False)
    proc.repo = DocRepo(proc.repo)
    client.app.state.processor = proc
    client.app.state.runner = DoneRunner(RunResult(completed(), "DRY_RUN"))
    return client


def test_returns_results_in_camel_case(api):
    r = api.post("/case/C1/validate", headers=KEY)
    body = r.json()
    assert r.status_code == 200
    assert body["caseId"] == "C1" and body["status"] == "COMPLETED" and body["mode"] == "DRY_RUN"
    assert body["outcome"] == "ROUTE_TO_INITIAL_UW"
    assert body["summary"] == {
        "totalRules": 3, "passedRules": 1, "failedRules": 1,
        "reviewRequired": 1, "notEvaluated": 0, "prechecksFailed": 0,
    }  # fmt: skip
    assert [x["ruleId"] for x in body["ruleResults"]] == ["VIS-R01", "VIS-R04", "VIS-R09"]
    assert body["ruleResults"][1] == {
        "ruleId": "VIS-R04", "result": "FAIL", "reason": "non-standard dates",
    }  # fmt: skip
    assert body["fieldChanges"][0]["newValue"] == "B"
    assert body["cpsToCreate"][0]["cpNo"] == "1234"
    assert body["model"] == "gpt-5.4-2026-03-05"


def test_business_fail_is_still_http_200(api):
    r = api.post("/case/C1/validate", headers=KEY)
    assert r.status_code == 200
    assert "FAIL" in {x["result"] for x in r.json()["ruleResults"]}


def test_documents_list_uses_file_names_not_blob_paths(api):
    docs = api.post("/case/C1/validate", headers=KEY).json()["documents"]
    assert docs == [
        {"fileName": "PB-001 Case Profile.pdf", "documentType": "CASE_PROFILE"},
        {"fileName": "def.docx", "documentType": "SOLD_QUOTE"},
    ]


def test_document_list_failure_does_not_hide_results(api):
    api.app.state.processor.repo = DocRepo(FakeProc().repo, fail_docs=True)
    r = api.post("/case/C1/validate", headers=KEY)
    assert r.status_code == 200 and r.json()["documents"] == []


def test_precheck_stop_is_200_failed_with_prechecks(api):
    out = failed_output(case_id="C1", run_number=5, prechecks=[], detail="PRE-08")
    api.app.state.runner = DoneRunner(RunResult(out, "DRY_RUN"))
    r = api.post("/case/C1/validate", headers=KEY)
    assert r.status_code == 200 and r.json()["status"] == "FAILED"
    assert r.json()["outcome"] is None


def test_write_mode_returns_run_id(api):
    proc = FakeProc(write=True)
    proc.repo = DocRepo(proc.repo)
    proc.claim = lambda cid, expected=None: NS(run_number=5, run_key="RUN-GUID")
    api.app.state.processor = proc
    api.app.state.runner = DoneRunner(RunResult(completed(), "WRITTEN"))
    body = api.post("/case/C1/validate", headers=KEY).json()
    assert body["validationRunId"] == "RUN-GUID" and body["mode"] == "WRITTEN"


@pytest.mark.parametrize(
    ("detail", "status", "code"),
    [
        ("llm_error: the model call failed", 502, "upstream_error"),
        ("llm_not_configured: AI is off", 503, "upstream_unavailable"),
        ("upstream_unavailable: blob store down", 503, "upstream_unavailable"),
        ("upstream_timeout: slow", 504, "upstream_timeout"),
        ("PdfiumError", 502, "upstream_error"),
    ],
)
def test_technical_error_is_an_http_error(api, detail, status, code):
    out = failed_output(case_id="C1", run_number=5, prechecks=[], status="ERROR", detail=detail)
    api.app.state.runner = DoneRunner(RunResult(out, "ERROR_RECORDED", detail=detail))
    r = api.post("/case/C1/validate", headers=KEY)
    assert r.status_code == status and r.json()["error"]["code"] == code
    assert "COMPLETED" not in r.text


def test_crashed_run_is_502(api):
    api.app.state.runner = DoneRunner(None)
    assert api.post("/case/C1/validate", headers=KEY).status_code == 502


def test_unknown_case_is_404(api):
    assert api.post("/case/NOPE/validate", headers=KEY).status_code == 404


def test_other_product_is_422(api):
    proc = FakeProc(row={**ROW, "Product": "DENTAL"}, write=False)
    proc.repo = DocRepo(proc.repo)
    api.app.state.processor = proc
    assert api.post("/case/C1/validate", headers=KEY).status_code == 422


def test_duplicate_request_is_409_and_nothing_is_queued(api):
    api.app.state.runner = DoneRunner(RunResult(completed(), "DRY_RUN"), busy=True)
    r = api.post("/case/C1/validate", headers=KEY)
    assert r.status_code == 409 and api.app.state.runner.submitted == []


def test_case_waiting_for_review_is_409_in_write_mode(api):
    proc = FakeProc(row={**ROW, "Status": "REVIEW_PENDING"}, write=True)
    proc.repo = DocRepo(proc.repo)
    api.app.state.processor = proc
    assert api.post("/case/C1/validate", headers=KEY).status_code == 409


def test_needs_api_key(api):
    assert api.post("/case/C1/validate").status_code == 401


def test_still_running_after_the_wait_cap_is_202_and_not_cancelled(api):
    from app.core.config import Settings, get_settings

    runner = SlowRunner()
    api.app.state.runner = runner
    quick = get_settings().model_copy(update={"validate_wait_seconds": 0.05})
    api.app.dependency_overrides[get_settings] = lambda: quick
    try:
        r = api.post("/case/C1/validate", headers=KEY)
    finally:
        api.app.dependency_overrides.pop(get_settings, None)
    assert isinstance(quick, Settings)
    assert r.status_code == 202 and r.json()["status"] == "VALIDATING"
    assert not runner.future.cancelled()


def test_response_has_no_secrets(api):
    text = json.dumps(api.post("/case/C1/validate", headers=KEY).json())
    assert "pw-secret-1" not in text and "test-key" not in text


def test_the_poller_route_still_answers_202(api):
    r = api.post("/cases/C1/validate", headers=KEY)
    assert r.status_code == 202 and r.json()["accepted"] is True
