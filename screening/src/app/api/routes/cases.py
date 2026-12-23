"""Read-only case retrieval and case extraction endpoints. All routes require X-API-Key."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query

from app.api.dependencies import Auth, get_blobs, get_cases, get_extraction_service, get_runs
from app.api.jsonable import jsonable
from app.core.exceptions import NotFound
from app.db.repository import CaseRepository
from app.extraction.models import ExtractionRun
from app.extraction.runner import RunCache, run_case
from app.extraction.service import ExtractionService
from app.storage.blob_client import BlobStorage

router = APIRouter(tags=["cases"], dependencies=[Auth])

CaseId = Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f]+$")]
Repo = Annotated[CaseRepository, Depends(get_cases)]


@router.get("/cases/{case_id}")
def get_case(case_id: CaseId, repo: Repo) -> dict[str, Any]:
    row = repo.get_case(case_id)
    if row is None:
        raise NotFound("Case not found")
    return {"case_id": case_id, "row": jsonable(row)}


@router.get("/cases/{case_id}/documents")
def list_documents(
    case_id: CaseId,
    repo: Repo,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    if repo.get_case(case_id) is None:
        raise NotFound("Case not found")
    items = repo.list_case_documents(case_id, limit=limit)
    return {"case_id": case_id, "items": jsonable(items)}


@router.get("/cases/{case_id}/history")
def case_history(
    case_id: CaseId,
    repo: Repo,
    kind: Annotated[Literal["validation_runs", "validation_results", "audit", "review"], Query()],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    if repo.get_case(case_id) is None:
        raise NotFound("Case not found")
    items = repo.history(case_id, kind, limit=limit)
    return {"case_id": case_id, "kind": kind, "items": jsonable(items)}


@router.post("/cases/{case_id}/extractions", response_model=ExtractionRun)
def create_extraction(
    case_id: CaseId,
    repo: Repo,
    blobs: Annotated[BlobStorage, Depends(get_blobs)],
    service: Annotated[ExtractionService, Depends(get_extraction_service)],
    runs: Annotated[RunCache, Depends(get_runs)],
) -> ExtractionRun:
    run = run_case(case_id, repo=repo, blobs=blobs, service=service)
    runs.put(run)
    return run


@router.get("/extractions/{extraction_id}", response_model=ExtractionRun)
def get_extraction(
    extraction_id: Annotated[str, Path(min_length=32, max_length=32, pattern=r"^[0-9a-f]+$")],
    runs: Annotated[RunCache, Depends(get_runs)],
) -> ExtractionRun:
    run = runs.get(extraction_id)
    if run is None:
        raise NotFound("Extraction not found")
    return run


@router.get("/cases/{case_id}/extractions/latest", response_model=ExtractionRun)
def latest_extraction(
    case_id: CaseId,
    runs: Annotated[RunCache, Depends(get_runs)],
) -> ExtractionRun:
    run = runs.latest_for(case_id)
    if run is None:
        raise NotFound("No extraction run for this case")
    return run
