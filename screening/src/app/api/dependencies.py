from fastapi import Request

from app.db.connection import SqlDatabase
from app.db.repository import CaseRepository
from app.extraction.service import ExtractionService
from app.storage.blob_client import BlobStorage


def get_sql(request: Request) -> SqlDatabase:
    return request.app.state.sql


def get_blobs(request: Request) -> BlobStorage:
    return request.app.state.blobs


def get_cases(request: Request) -> CaseRepository:
    """Repository bound to the SQL client. Created on first use; schema cached per process."""
    repo = getattr(request.app.state, "cases", None)
    if repo is None:
        repo = CaseRepository(request.app.state.sql)
        request.app.state.cases = repo
    return repo


def get_extraction_service(request: Request) -> ExtractionService:
    return request.app.state.extraction
