"""Read-only case endpoints: the case row, its documents and its history."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query

from app.api.dependencies import get_cases
from app.api.jsonable import jsonable
from app.api.trace import traced
from app.core.exceptions import NotFound
from app.db.repository import CaseRepository

router = APIRouter(tags=["cases"])

CaseId = Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f]+$")]
Repo = Annotated[CaseRepository, Depends(get_cases)]


@router.get("/cases/{case_id}")
@traced
def get_case(case_id: CaseId, repo: Repo) -> dict[str, Any]:
    row = repo.get_case(case_id)
    if row is None:
        raise NotFound("Case not found")
    return {"case_id": case_id, "row": jsonable(row)}


@router.get("/cases/{case_id}/documents")
@traced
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
@traced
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
