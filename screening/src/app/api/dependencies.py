from typing import Annotated

from fastapi import Depends, Header, Request

from app.core.config import Settings, get_settings
from app.core.security import check_api_key
from app.db.connection import SqlDatabase
from app.db.repository import CaseRepository
from app.extraction.runner import RunCache
from app.extraction.service import ExtractionService
from app.storage.blob_client import BlobStorage


def get_sql(request: Request) -> SqlDatabase:
    return request.app.state.sql


def get_blobs(request: Request) -> BlobStorage:
    return request.app.state.blobs


def require_auth(
    settings: Annotated[Settings, Depends(get_settings)],
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    check_api_key(settings, x_api_key)


Auth = Depends(require_auth)


def get_cases(request: Request) -> CaseRepository:
    """Repository bound to the SQL client. Created on first use; schema cached per process."""
    repo = getattr(request.app.state, "cases", None)
    if repo is None:
        repo = CaseRepository(request.app.state.sql)
        request.app.state.cases = repo
    return repo


def get_extraction_service(request: Request) -> ExtractionService:
    return request.app.state.extraction


def get_runs(request: Request) -> RunCache:
    return request.app.state.runs
