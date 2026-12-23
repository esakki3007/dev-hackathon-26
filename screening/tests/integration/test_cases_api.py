"""FastAPI contract tests for case and extraction endpoints, using fakes (no Azure)."""

import re
from pathlib import Path

import pytest

from app.core.exceptions import NotFound, PayloadTooLarge, UpstreamError
from app.db.repository import SchemaUnresolved
from app.storage.blob_client import BlobProperties
from tests.conftest import KEY

FIXTURES = Path(__file__).resolve().parents[2] / "docs" / "reference"
CASE_GUID = "09ea7e87-04c1-4d7a-b493-2a212d540424"
CASE_PDF = (FIXTURES / "Mock_PB-001_Case_Profile.pdf").read_bytes()
QUOTE_PDF = (FIXTURES / "Mock_PB-001_Sold_Quote_Vision.pdf").read_bytes()


class FakeRepo:
    def __init__(self, cases=None, docs=None, raise_on=None):
        self.cases = (
            cases
            if cases is not None
            else {
                CASE_GUID: {
                    "CaseId": CASE_GUID,
                    "CaseNumber": "C-1",
                    "Created": __import__("datetime").datetime(2026, 12, 1, 9, 30),
                }
            }
        )
        self.docs = docs if docs is not None else []
        self.raise_on = raise_on

    def _check(self):
        if self.raise_on:
            raise self.raise_on

    def get_case(self, case_id):
        self._check()
        return self.cases.get(case_id)

    def list_case_documents(self, case_id, limit=500):
        self._check()
        return list(self.docs)

    def history(self, case_id, kind, limit=100):
        self._check()
        return [{"RunId": 1, "Status": "OK", "Blob": b"\x00\x01"}]

    def discover_report(self):
        self._check()
        return {"tables": {}, "roles": {}, "unresolved": []}


class FakeBlobStore:
    def __init__(self, files, too_large=(), missing=()):
        self.files = files
        self.too_large = set(too_large)
        self.missing = set(missing)

    def get_properties(self, name):
        if name in self.missing or name not in self.files:
            raise NotFound("Blob or container not found")
        return BlobProperties(name, len(self.files[name]), "application/pdf", "etag", None, None)

    def download_bytes(self, name):
        if name in self.too_large:
            raise PayloadTooLarge("Blob exceeds the configured download limit")
        if name in self.missing or name not in self.files:
            raise NotFound("Blob or container not found")
        return self.files[name], self.get_properties(name)

    def close(self):
        pass


@pytest.fixture
def api(client):
    client.app.state.cases = FakeRepo(
        docs=[
            {
                "document_id": 1,
                "document_type": "CASE_PROFILE",
                "document_type_source": "BLOB_PATH",
                "blob_name": f"{CASE_GUID}/caseProfile/cp.pdf",
                "row": {"DocumentId": 1},
            },
            {
                "document_id": 2,
                "document_type": "SOLD_QUOTE",
                "document_type_source": "BLOB_PATH",
                "blob_name": f"{CASE_GUID}/soldQuote/sq.pdf",
                "row": {"DocumentId": 2},
            },
        ]
    )
    client.app.state.blobs = FakeBlobStore(
        {
            f"{CASE_GUID}/caseProfile/cp.pdf": CASE_PDF,
            f"{CASE_GUID}/soldQuote/sq.pdf": QUOTE_PDF,
        }
    )
    return client


def test_new_routes_require_api_key(api):
    for method, path in [
        ("get", f"/cases/{CASE_GUID}"),
        ("get", f"/cases/{CASE_GUID}/documents"),
        ("get", f"/cases/{CASE_GUID}/history?kind=audit"),
        ("post", f"/cases/{CASE_GUID}/extractions"),
        ("get", "/extractions/" + "a" * 32),
        ("get", f"/cases/{CASE_GUID}/extractions/latest"),
        ("get", "/extract/blob?name=a/b.pdf"),
        ("get", "/extract/blob/properties?name=a/b.pdf"),
        ("get", "/sql/schema"),
    ]:
        assert getattr(api, method)(path).status_code == 401, path


def test_get_case_returns_row_with_json_safe_values(api):
    r = api.get(f"/cases/{CASE_GUID}", headers=KEY)
    assert r.status_code == 200
    body = r.json()
    assert body["row"]["CaseNumber"] == "C-1"
    assert body["row"]["Created"].startswith("2026-12-01")


def test_get_case_not_found_uses_error_body(api):
    r = api.get("/cases/" + "0" * 8 + "-0000-0000-0000-000000000000", headers=KEY)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_schema_unresolved_is_424_with_detail_code(api):
    api.app.state.cases = FakeRepo(raise_on=SchemaUnresolved("BLOB_COLUMN_NOT_RESOLVED", "two"))
    r = api.get(f"/cases/{CASE_GUID}", headers=KEY)
    assert r.status_code == 424
    assert r.json()["error"]["code"] == "schema_unresolved"
    assert "BLOB_COLUMN_NOT_RESOLVED" in r.json()["error"]["message"]


def test_database_outage_is_502_without_detail(api):
    api.app.state.cases = FakeRepo(raise_on=UpstreamError("Database query failed"))
    r = api.get(f"/cases/{CASE_GUID}", headers=KEY)
    assert r.status_code == 502
    assert "pw-secret-1" not in r.text


def test_documents_listing(api):
    r = api.get(f"/cases/{CASE_GUID}/documents?limit=10", headers=KEY)
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["document_type"] for i in items] == ["CASE_PROFILE", "SOLD_QUOTE"]


@pytest.mark.parametrize("qs", ["kind=drop", "kind=validation", "kind=audit&limit=0"])
def test_history_rejects_unknown_kind_and_bad_limit(api, qs):
    assert api.get(f"/cases/{CASE_GUID}/history?{qs}", headers=KEY).status_code == 422


def test_history_bytes_are_not_returned(api):
    r = api.get(f"/cases/{CASE_GUID}/history?kind=validation_runs", headers=KEY)
    assert r.status_code == 200
    assert r.json()["items"][0]["Blob"] == "<binary 2 bytes>"


def test_full_case_extraction_run_and_cache(api):
    r = api.post(f"/cases/{CASE_GUID}/extractions", headers=KEY)
    assert r.status_code == 200, r.text
    run = r.json()
    assert re.fullmatch(r"[0-9a-f]{32}", run["extraction_id"])
    case = run["case"]
    assert case["case_id"] == CASE_GUID
    types = [d["document_type"] for d in case["documents"]]
    assert types == ["CASE_PROFILE", "SOLD_QUOTE"]
    profile = case["documents"][0]
    assert profile["extraction_status"] == "COMPLETED"
    policy = [f for f in profile["content"]["fields"] if f["field_name"] == "Policy_Number"]
    assert policy and policy[0]["value"] == "90000100" and policy[0]["source"]["page"] == 2
    # Situs state is not stated in the Case Profile: reported as missing evidence, not inferred.
    assert any(m["field_name"] == "Situs_State" for m in case["missing_evidence"])

    got = api.get(f"/extractions/{run['extraction_id']}", headers=KEY)
    assert got.status_code == 200 and got.json()["extraction_id"] == run["extraction_id"]
    latest = api.get(f"/cases/{CASE_GUID}/extractions/latest", headers=KEY)
    assert latest.json()["extraction_id"] == run["extraction_id"]


def _keys(node, out):
    if isinstance(node, dict):
        for k, v in node.items():
            out.add(k)
            _keys(v, out)
    elif isinstance(node, list):
        for v in node:
            _keys(v, out)
    return out


def test_extraction_response_has_no_business_outcome_fields(api):
    """Output keys carry only read data. Source text may contain any words, so values are
    not searched; field names are."""
    body = api.post(f"/cases/{CASE_GUID}/extractions", headers=KEY).json()
    keys = {k.lower() for k in _keys(body, set())}
    for forbidden in (
        "outcome",
        "decision",
        "approv",
        "route",
        "kick",
        "vis_r",
        "command",
        "update",
        "phoenix",
        "zeus",
    ):
        assert not any(forbidden in k for k in keys), forbidden


def test_missing_and_too_large_blobs_are_isolated_per_document(api):
    api.app.state.blobs = FakeBlobStore(
        {f"{CASE_GUID}/soldQuote/sq.pdf": QUOTE_PDF},
        missing=[f"{CASE_GUID}/caseProfile/cp.pdf"],
    )
    r = api.post(f"/cases/{CASE_GUID}/extractions", headers=KEY)
    assert r.status_code == 200
    docs = {d["document_type"]: d for d in r.json()["case"]["documents"]}
    assert docs["CASE_PROFILE"]["extraction_status"] == "FAILED"
    assert docs["CASE_PROFILE"]["errors"][0]["code"] == "BLOB_NOT_FOUND"
    assert docs["SOLD_QUOTE"]["extraction_status"] == "COMPLETED"
    # Nothing is claimed as missing for a document that was never read.
    assert not any(
        m["document_type"] == "CASE_PROFILE" for m in r.json()["case"]["missing_evidence"]
    )


def test_too_large_blob_is_reported_not_downloaded(api):
    api.app.state.blobs = FakeBlobStore(
        {f"{CASE_GUID}/caseProfile/cp.pdf": CASE_PDF, f"{CASE_GUID}/soldQuote/sq.pdf": QUOTE_PDF},
        too_large=[f"{CASE_GUID}/caseProfile/cp.pdf"],
    )
    r = api.post(f"/cases/{CASE_GUID}/extractions", headers=KEY)
    docs = {d["document_type"]: d for d in r.json()["case"]["documents"]}
    assert docs["CASE_PROFILE"]["errors"][0]["code"] == "BLOB_TOO_LARGE"


def test_wrong_folder_content_is_flagged_by_identifier_check(api):
    # A file in the caseProfile folder that is really a sold quote: identifiers are absent.
    api.app.state.cases = FakeRepo(
        docs=[
            {
                "document_id": 9,
                "document_type": "CASE_PROFILE",
                "document_type_source": "BLOB_PATH",
                "blob_name": f"{CASE_GUID}/caseProfile/wrong.pdf",
                "row": {},
            },
        ]
    )
    api.app.state.blobs = FakeBlobStore({f"{CASE_GUID}/caseProfile/wrong.pdf": QUOTE_PDF})
    body = api.post(f"/cases/{CASE_GUID}/extractions", headers=KEY).json()
    checks = {c["name"]: c for c in body["case"]["technical_checks"]}
    assert checks["REQUIRED_IDENTIFIERS_PRESENT"]["status"] == "WARN"
    assert "Policy_Number" in checks["REQUIRED_IDENTIFIERS_PRESENT"]["detail"]


def test_duplicate_content_across_types_is_flagged(api):
    api.app.state.blobs = FakeBlobStore(
        {
            f"{CASE_GUID}/caseProfile/cp.pdf": QUOTE_PDF,
            f"{CASE_GUID}/soldQuote/sq.pdf": QUOTE_PDF,
        }
    )
    body = api.post(f"/cases/{CASE_GUID}/extractions", headers=KEY).json()
    names = [c["name"] for c in body["case"]["technical_checks"]]
    assert "DUPLICATE_CONTENT" in names


def test_unknown_run_and_latest_are_404(api):
    assert api.get("/extractions/" + "b" * 32, headers=KEY).status_code == 404
    assert api.get(f"/cases/{CASE_GUID}x/extractions/latest", headers=KEY).status_code == 404


def test_extract_single_blob_and_properties(api):
    name = f"{CASE_GUID}/caseProfile/cp.pdf"
    p = api.get(f"/extract/blob/properties?name={name}", headers=KEY)
    assert p.status_code == 200 and p.json()["size"] == len(CASE_PDF)
    d = api.get(f"/extract/blob?name={name}", headers=KEY)
    assert d.status_code == 200
    body = d.json()
    assert body["document_type"] == "CASE_PROFILE"
    assert body["extraction_status"] == "COMPLETED"


def test_invalid_blob_name_is_rejected_before_storage(api):
    assert api.get("/extract/blob?name=../secret.pdf", headers=KEY).status_code == 400


def test_schema_report_endpoint(api):
    r = api.get("/sql/schema", headers=KEY)
    assert r.status_code == 200 and set(r.json()) == {"tables", "roles", "unresolved"}


def test_rate_guarantee_conflict_surfaces_for_review(api):
    body = api.post(f"/cases/{CASE_GUID}/extractions", headers=KEY).json()
    conflicts = [c["field_name"] for c in body["case"]["conflicts"]]
    assert "Rate_Guarantee_Term" in conflicts
