import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import cases, database, documents, extraction, health, validation
from app.core.config import get_settings
from app.core.logging import setup_logging
from app.core.security import RateLimiter
from app.db.repository import CaseRepository
from app.extraction.base import ExtractionLimits
from app.extraction.runner import RunCache
from app.extraction.service import ExtractionService
from app.middleware import RequestContext, _err, install_handlers
from app.validation.factory import (
    build_blob_storage,
    build_database,
    build_processor,
    build_runner,
    build_worker,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    setup_logging(s.log_level, s.secret_values())
    app.state.sql = build_database(s)
    app.state.blobs = build_blob_storage(s)
    app.state.extraction = ExtractionService(
        ExtractionLimits(
            max_pdf_pages=s.extraction_max_pdf_pages, max_sheet_cells=s.extraction_max_sheet_cells
        )
    )
    app.state.runs = RunCache(s.extraction_result_cache_size)
    app.state.cases = CaseRepository(app.state.sql)
    app.state.processor = build_processor(
        s,
        repo=app.state.cases,
        sql=app.state.sql,
        blobs=app.state.blobs,
        extraction=app.state.extraction,
    )
    runner = app.state.runner = build_runner(s, app.state.processor)
    stop, thread = threading.Event(), None
    if s.validation_worker_enabled:
        worker = build_worker(s, repo=app.state.cases, runner=runner)
        thread = threading.Thread(
            target=worker.run_forever,
            args=(stop, s.poll_interval_seconds),
            name="validation-worker",
            daemon=True,
        )
        thread.start()
    log = logging.getLogger(__name__)
    log.info(
        "started env=%s llm=%s worker=%s write=%s",
        s.app_env,
        s.llm_mode,
        s.validation_worker_enabled,
        s.validation_write_enabled,
    )
    if s.validation_write_enabled and s.llm_mode == "off":
        log.warning(
            "writes are on but AI_ENABLED is false: every case will end in the error status"
        )
    yield
    stop.set()
    if thread:
        thread.join(timeout=10)
    runner.shutdown(wait=False)
    app.state.blobs.close()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(
        title="Vision Plan Build Agent",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None if s.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if s.is_production else "/openapi.json",
    )
    app.add_middleware(RequestContext, limiter=RateLimiter(s.rate_limit_per_minute))
    if s.cors_list:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=s.cors_list,
            allow_methods=["GET", "POST"],
            allow_headers=["X-API-Key"],
        )
    install_handlers(app)
    app.add_exception_handler(
        RequestValidationError,
        lambda _r, _e: _err(422, "validation_error", "Request validation failed"),
    )
    for r in (
        health.router,
        database.router,
        documents.router,
        cases.router,
        extraction.router,
        validation.router,
    ):
        app.include_router(r)
    return app


app = create_app()
