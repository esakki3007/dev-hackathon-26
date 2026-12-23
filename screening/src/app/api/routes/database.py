from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.dependencies import get_cases, get_sql
from app.api.trace import traced
from app.db.connection import SqlDatabase
from app.db.repository import CaseRepository
from app.schemas import TablePage

router = APIRouter(tags=["database"])


@router.get("/sql/tables", response_model=TablePage)
@traced
def tables(
    sql: Annotated[SqlDatabase, Depends(get_sql)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TablePage:
    allt = sql.list_tables()
    return TablePage(
        items=allt[offset : offset + limit], total=len(allt), limit=limit, offset=offset
    )


@router.get("/sql/schema")
@traced
def schema_report(repo: Annotated[CaseRepository, Depends(get_cases)]) -> dict:
    """Discovered structure of the case, document, validation and audit tables (read-only)."""
    return repo.discover_report()
