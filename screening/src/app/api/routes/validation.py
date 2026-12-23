"""Validation endpoints. Behind X-API-Key.

POST /cases/{case_id}/validate   start a run now (202). With writes on, the case is claimed
                                 (compare-and-set) before 202 is returned, so a second request
                                 gets 409. 404 unknown case, 422 not a Vision case.
POST /case/{case_id}/validate    the dashboard's call: same start, but waits for the run and
                                 returns the results (200). A rule FAIL is a normal 200; a
                                 technical error is an HTTP error. Past VALIDATE_WAIT_SECONDS it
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

from app.api.dependencies import Auth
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
from app.validation.response import ValidateResponse, build_response, documents_from
from app.validation.rules_store import get_rules
from app.validation.worker import CaseRunner

log = logging.getLogger(__name__)
router = APIRouter(tags=["validation"], dependencies=[Auth])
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
    st = proc.writer.statuses
    status = str(row.get(proc.repo.case_status_column().name) or "")
    if status == st.validating or runner.busy(case_id):
        raise Conflict("Case is already being validated")
    if proc.write and status not in (st.uploaded, st.validation_failed, st.error):
        # A case waiting for review (or in any other state) is not re-run automatically.
        raise Conflict(
            f"Case status is '{status}'; only new, failed or errored cases are validated"
        )
    handle = proc.claim(case_id, expected=status) if proc.write else None
    try:
        return handle, runner.submit(case_id, handle)
    except RuntimeError:  # the pool is shutting down: do not leave the claim behind
        if handle is not None:
            proc.writer.error(handle, "service stopping; the run did not start")
        raise UpstreamUnavailable("Service is stopping; try again") from None


@router.post("/cases/{case_id}/validate", status_code=202)
def validate_case(case_id: CaseId, proc: Processor, runner: Runner) -> dict[str, Any]:
    handle, _future = _start(case_id, proc, runner)
    return {
        "case_id": case_id,
        "accepted": True,
        "mode": "write" if proc.write else "dry_run",
        "run_number": handle.run_number if handle else None,
    }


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
    "/case/{case_id}/validate",
    response_model=ValidateResponse,
    response_model_by_alias=True,
    responses={202: {"description": "Still running after VALIDATE_WAIT_SECONDS"}},
)
async def validate_case_and_wait(
    case_id: CaseId,
    proc: Processor,
    runner: Runner,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    started = time.monotonic()
    handle, future = await run_in_threadpool(_start, case_id, proc, runner)
    log.info("case_validate_request: accepted write=%s", proc.write)
    try:
        # shield: a timeout here must not cancel the run, which keeps going in its pool.
        result = await asyncio.wait_for(
            asyncio.shield(asyncio.wrap_future(future)), settings.validate_wait_seconds
        )
    except TimeoutError:
        log.info("case_validate_request: still running after %ss", settings.validate_wait_seconds)
        return JSONResponse(
            status_code=202,
            content={
                "caseId": case_id,
                "status": "VALIDATING",
                "message": "Validation is still running; read the results when it ends.",
            },
        )
    if result is None:  # the runner swallowed a crash (already logged)
        raise UpstreamError("Validation could not finish (processing_error)")
    out = result.output
    if out.status == "ERROR":
        raise _technical_error(result.detail)
    try:
        rows = await run_in_threadpool(proc.repo.list_case_documents, case_id)
    except AppError:  # the run succeeded; a missing document list must not hide the results
        log.warning("case_validate_request: document list unavailable")
        rows = []
    body = build_response(
        out,
        mode=result.mode,
        run_key=handle.run_key if handle else None,
        documents=documents_from(rows),
    )
    log.info(
        "case_validate_request: done status=%s outcome=%s mode=%s seconds=%.1f",
        out.status,
        out.outcome,
        result.mode,
        time.monotonic() - started,
    )
    return body


@router.get("/cases/{case_id}/runs/latest", response_model=BuildOutput)
def latest_run(case_id: CaseId, proc: Processor) -> BuildOutput:
    if proc.repo.get_case(case_id) is None:
        raise NotFound("Case not found")
    out = proc.latest_output(case_id)
    if out is None:
        raise NotFound("No run found for this case")
    return out


@router.get("/validation/rules")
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
