"""Validation endpoints with a fake processor and runner (no SQL, no model)."""

from concurrent.futures import Future
from types import SimpleNamespace as NS

import pytest

from app.core.exceptions import Conflict
from app.db.validation_writer import StatusMap
from app.validation.output import BuildOutput
from app.validation.pipeline import RunResult
from tests.conftest import KEY

ROW = {"CaseId": "C1", "Status": "UPLOADED", "Product": "VISION"}


class FakeRepo:
    def __init__(self, row, product_col=True):
        self.row, self.product_col = row, product_col

    def get_case(self, case_id):
        return self.row if self.row and case_id == self.row["CaseId"] else None

    def case_product_column(self):
        return NS(name="Product") if self.product_col else None

    def case_status_column(self):
        return NS(name="Status")

    def list_case_documents(self, case_id):
        return []


class FakeProc:
    products = ("VISION",)

    def __init__(self, row=ROW, write=True, conflict=False, product_col=True):
        self.repo = FakeRepo(row, product_col)
        self.writer = NS(statuses=StatusMap(), execution_mode="DEMO_STUB")
        self.write, self.conflict = write, conflict
        self.claimed, self.out = [], None

    def claim(self, case_id, expected=None):
        if self.conflict:
            raise Conflict("Case status changed during validation; nothing was written")
        self.claimed.append((case_id, expected))
        return NS(run_number=5, run_key="RUN-GUID")

    def latest_output(self, case_id):
        return self.out


def _output(handle):
    return BuildOutput(
        case_id="C1",
        run_number=handle.run_number if handle else None,
        status="COMPLETED",
        processed_at="2026-12-23T00:00:00Z",
        summary="s",
    )


class FakeRunner:
    def __init__(self, busy=False):
        self._busy, self.submitted = busy, []

    def busy(self, case_id):
        return self._busy

    def submit(self, case_id, handle):
        self.submitted.append((case_id, handle))
        done: Future = Future()  # the run ended at once; the route returns its results
        done.set_result(RunResult(_output(handle), "WRITTEN" if handle else "DRY_RUN"))
        return done


@pytest.fixture
def api(client):
    client.app.state.processor = FakeProc()
    client.app.state.runner = FakeRunner()
    return client


def test_validate_claims_runs_and_returns_the_result(api):
    r = api.post("/cases/C1/validate", headers=KEY)
    assert r.status_code == 200
    assert r.json() == {
        "validationRunId": "RUN-GUID", "status": "REVIEW_PENDING", "executionMode": "DEMO_STUB",
    }  # fmt: skip
    assert api.app.state.processor.claimed == [("C1", "UPLOADED")]
    assert api.app.state.runner.submitted[0][0] == "C1"


def test_validate_dry_run_claims_nothing(api):
    api.app.state.processor = FakeProc(write=False)
    r = api.post("/cases/C1/validate", headers=KEY)
    assert r.status_code == 200 and r.json()["validationRunId"] is None
    assert api.app.state.processor.claimed == []


def test_validate_unknown_case_is_404(api):
    assert api.post("/cases/NOPE/validate", headers=KEY).status_code == 404


def test_validate_other_product_is_422(api):
    api.app.state.processor = FakeProc(row={**ROW, "Product": "DENTAL"})
    r = api.post("/cases/C1/validate", headers=KEY)
    assert r.status_code == 422 and r.json()["error"]["code"] == "unprocessable"


def test_validate_without_product_column_is_accepted(api):
    api.app.state.processor = FakeProc(product_col=False)
    assert api.post("/cases/C1/validate", headers=KEY).status_code == 200


@pytest.mark.parametrize(
    "setup",
    [lambda a: setattr(a.app.state, "processor", FakeProc(row={**ROW, "Status": "VALIDATING"})),
     lambda a: setattr(a.app.state, "processor", FakeProc(conflict=True)),
     lambda a: setattr(a.app.state, "runner", FakeRunner(busy=True))],
)  # fmt: skip
def test_validate_already_running_is_409(api, setup):
    setup(api)
    r = api.post("/cases/C1/validate", headers=KEY)
    assert r.status_code == 409 and api.app.state.runner.submitted == []


def test_latest_run(api):
    assert api.get("/cases/C1/runs/latest", headers=KEY).status_code == 404
    api.app.state.processor.out = BuildOutput(
        case_id="C1",
        run_number=5,
        status="FAILED",
        processed_at="2026-12-21T00:00:00Z",
        summary="s",
    )
    r = api.get("/cases/C1/runs/latest", headers=KEY)
    assert (
        r.status_code == 200 and r.json()["run_number"] == 5 and r.json()["schema_version"] == "1.0"
    )
    assert api.get("/cases/NOPE/runs/latest", headers=KEY).status_code == 404


def test_status_shows_configuration_without_secrets(api):
    r = api.get("/validation/status", headers=KEY)
    body = r.text
    assert r.status_code == 200 and r.json()["write_enabled"] is False
    assert r.json()["statuses"]["review_pending"] == "REVIEW_PENDING"
    assert "pw-secret-1" not in body and "test-key" not in body


def test_rules_listing(api):
    r = api.get("/validation/rules", headers=KEY).json()
    assert [x["rule_code"] for x in r["rules"]] == [f"VIS-R{i:02d}" for i in range(1, 15)]


def test_a_case_waiting_for_review_is_not_rerun(api):
    api.app.state.processor = FakeProc(row={**ROW, "Status": "REVIEW_PENDING"})
    r = api.post("/cases/C1/validate", headers=KEY)
    assert r.status_code == 409 and api.app.state.processor.claimed == []


def test_a_failed_case_can_be_rerun_by_hand(api):
    api.app.state.processor = FakeProc(row={**ROW, "Status": "VALIDATION_FAILED"})
    assert api.post("/cases/C1/validate", headers=KEY).status_code == 200
    assert api.app.state.processor.claimed == [("C1", "VALIDATION_FAILED")]


def test_a_stopping_pool_releases_the_claim_and_returns_503(api):
    errors = []
    proc = FakeProc()
    proc.writer = NS(
        statuses=StatusMap(), execution_mode="DEMO_STUB", error=lambda h, msg: errors.append(msg)
    )
    runner = FakeRunner()
    runner.submit = lambda *_: (_ for _ in ()).throw(RuntimeError("shutdown"))
    api.app.state.processor, api.app.state.runner = proc, runner
    r = api.post("/cases/C1/validate", headers=KEY)
    assert r.status_code == 503 and errors
