"""FastAPI contract tests for case and extraction endpoints, using fakes (no Azure)."""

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


def _keys(node, out):
    if isinstance(node, dict):
        for k, v in node.items():
            out.add(k)
            _keys(v, out)
    elif isinstance(node, list):
        for v in node:
            _keys(v, out)
    return out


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
