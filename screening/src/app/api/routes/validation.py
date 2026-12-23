"""Validation endpoints. No API key: the Node dashboard calls them server-to-server.

POST /cases/{case_id}/validate   the one validate route (the dashboard calls it through Node). It
                                 checks the case in SQL, claims it (write mode, compare-and-set),
                                 runs the pipeline and WAITS, then returns {validationRunId, status,
                                 executionMode} (200). A rule
                                 FAIL is a normal 200; a technical error is an HTTP error (404
                                 unknown case, 400 bad id, 422 not a Vision case, 409 already
                                 running, 502/503/504 upstream). Past VALIDATE_WAIT_SECONDS it
                                 answers 202 and the run finishes in the background.
GET  /cases/{case_id}/runs/latest  the newest BuildOutput (output blob, else process memory)
GET  /validation/rules           the rule texts, SIT state guidance and Model CP table
GET  /validation/status          how the service is configured (no secrets)

With writes on, only cases in the new, failed or error status are re-run by hand; a case waiting
for review gets 409."""

from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import Future
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.api.trace import traced
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    AppError,
    Conflict,
    NotFound,
    Unprocessable,
    UpstreamError,
    UpstreamTimeout,
    UpstreamUnavailable,
)
from app.db.validation_writer import RunHandle
from app.validation.output import BuildOutput
from app.validation.pipeline import CaseProcessor, RunResult
from app.validation.response import ValidateResponse, build_response
from app.validation.rules_store import get_rules
from app.validation.worker import CaseRunner

log = logging.getLogger(__name__)
router = APIRouter(tags=["validation"])
CaseId = Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f]+$")]


def get_processor(request: Request) -> CaseProcessor:
    return request.app.state.processor


def get_runner(request: Request) -> CaseRunner:
    return request.app.state.runner


Processor = Annotated[CaseProcessor, Depends(get_processor)]
Runner = Annotated[CaseRunner, Depends(get_runner)]


def _start(
    case_id: str, proc: CaseProcessor, runner: CaseRunner
) -> tuple[RunHandle | None, Future[RunResult | None]]:
    """Check the case, claim it (write mode) and queue it. Blocking: call from a worker thread."""
    row = proc.repo.get_case(case_id)
    if row is None:
        raise NotFound("Case not found")
    product_col = proc.repo.case_product_column()
    if product_col is not None:
        product = str(row.get(product_col.name) or "").strip().upper()
        if product not in proc.products:
            allowed = ", ".join(proc.products)
            raise Unprocessable(
                f"Product is '{product or 'blank'}'; this service validates {allowed}"
            )
    running = runner.current(case_id)
    if running is not None:  # already running here: wait for that run instead of a second one
        future, handle = running
        return handle, future
    status = str(row.get(proc.repo.case_status_column().name) or "")
    try:
        # Compare-and-set from the status just read, any status (a VALIDATING case here is one
        # a stopped run left behind, because a live run would be in the runner).
        handle = proc.claim(case_id, expected=status) if proc.write else None
    except Conflict:
        running = runner.current(case_id)  # a simultaneous call claimed it first: join that run
        if running is None:
            raise
        future, handle = running
        return handle, future
    try:
        return handle, runner.submit(case_id, handle)
    except RuntimeError:  # the pool is shutting down: do not leave the claim behind
        if handle is not None:
            proc.writer.error(handle, "service stopping; the run did not start")
        raise UpstreamUnavailable("Service is stopping; try again") from None
 
 
# A technical error recorded by the run, mapped back to the HTTP status its cause deserves.
_ERROR_STATUS: dict[str, type[AppError]] = {
    "conflict": Conflict,
    "not_found": NotFound,
    "unprocessable": Unprocessable,
    "upstream_unavailable": UpstreamUnavailable,
    "llm_not_configured": UpstreamUnavailable,
    "upstream_timeout": UpstreamTimeout,
}


def _technical_error(detail: str | None) -> AppError:
    detail = detail or "the run did not finish"
    code = detail.split(":", 1)[0].strip()
    message = detail.split(":", 1)[1].strip() if ":" in detail else detail
    error_class = _ERROR_STATUS.get(code, UpstreamError)
    return error_class(f"Validation could not finish ({code}): {message}")


@router.post(
    "/cases/{case_id}/validate",
    response_model=ValidateResponse,
    response_model_by_alias=True,
    responses={202: {"description": "Still running after VALIDATE_WAIT_SECONDS"}},
)
@traced
async def validate_case_and_wait(
    case_id: CaseId,
    proc: Processor,
    runner: Runner,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    started = time.monotonic()
    handle, future = await run_in_threadpool(_start, case_id, proc, runner)
    run_key = handle.run_key if handle else None
    mode = proc.writer.execution_mode
    st = proc.writer.statuses
    log.info("case_validate_request: accepted write=%s", proc.write)
    try:
        # shield: a timeout here must not cancel the run, which keeps going in its pool.
        result = await asyncio.wait_for(
            asyncio.shield(asyncio.wrap_future(future)), settings.validate_wait_seconds
        )
    except TimeoutError:
        log.info("case_validate_request: still running after %ss", settings.validate_wait_seconds)
        body = build_response(run_key, st.validating, mode)
        return JSONResponse(status_code=202, content=body.model_dump(by_alias=True))
    if result is None:  # the runner swallowed a crash (already logged)
        raise UpstreamError("Validation could not finish (processing_error)")
    out = result.output
    if out.status == "ERROR":
        raise _technical_error(result.detail)
    status = st.review_pending if out.status == "COMPLETED" else st.validation_failed
    log.info(
        "case_validate_request: done status=%s outcome=%s write=%s seconds=%.1f",
        status,
        out.outcome,
        proc.write,
        time.monotonic() - started,
    )
    return build_response(run_key, status, mode)


@router.get("/cases/{case_id}/runs/latest", response_model=BuildOutput)
@traced
def latest_run(case_id: CaseId, proc: Processor) -> BuildOutput:
    if proc.repo.get_case(case_id) is None:
        raise NotFound("Case not found")
    out = proc.latest_output(case_id)
    if out is None:
        raise NotFound("No run found for this case")
    return out


@router.get("/validation/rules")
@traced
def list_rules() -> dict[str, Any]:
    store = get_rules()
    return {
        "version": store.version,
        "origin": store.origin,
        "rules": [
            {
                "rule_code": r.rule_code,
                "topic": r.topic,
                "text": r.text,
                "requirement_ref": r.requirement_ref,
                "open_questions": list(r.open_questions),
            }
            for r in store.rules
        ],
        "sit_state_rules": {
            k: {"rgo": v.rgo, "blank_fields": list(v.blank_fields)} for k, v in store.sit.items()
        },
        "model_cp": store.model_cp,
    }


@router.get("/validation/status")
@traced
def validation_status(settings: Annotated[Settings, Depends(get_settings)]) -> dict[str, Any]:
    return {
        "write_enabled": settings.validation_write_enabled,
        "worker_enabled": settings.validation_worker_enabled,
        "poll_interval_seconds": settings.poll_interval_seconds,
        "max_concurrent_cases": settings.max_concurrent_cases,
        "stale_claim_minutes": settings.stale_claim_minutes,
        "llm_enabled": settings.ai_enabled,
        "llm_mode": settings.llm_mode,
        "llm_model": settings.model_name,
        "statuses": {
            "uploaded": settings.status_uploaded,
            "validating": settings.status_validating,
            "review_pending": settings.status_review_pending,
            "validation_failed": settings.status_validation_failed,
            "error": settings.status_error,
        },
    }
