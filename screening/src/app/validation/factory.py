"""Build the database, blob store, case processor, runner and worker from settings (used by the
API, the worker script and tests)."""

from __future__ import annotations

from app.agent.client import LLM, AnthropicLLM, AzureOpenAILLM
from app.core.config import Settings
from app.db.connection import SqlDatabase
from app.db.repository import CaseRepository
from app.db.validation_writer import RunStatusMap, StatusMap, ValidationWriter
from app.extraction.service import ExtractionService
from app.storage.blob_client import BlobStorage
from app.validation.constants import parse_precedence
from app.validation.pipeline import CaseProcessor
from app.validation.rules_store import get_rules
from app.validation.worker import CaseRunner, ValidationWorker


def status_map(s: Settings) -> StatusMap:
    return StatusMap(
        uploaded=s.status_uploaded,
        validating=s.status_validating,
        review_pending=s.status_review_pending,
        validation_failed=s.status_validation_failed,
        error=s.status_error,
    )


def run_status_map(s: Settings) -> RunStatusMap:
    return RunStatusMap(
        running=s.run_status_running, completed=s.run_status_completed, failed=s.run_status_failed
    )


def build_database(s: Settings) -> SqlDatabase:
    return SqlDatabase(s)


def build_blob_storage(s: Settings) -> BlobStorage:
    return BlobStorage(s)


def default_llm(s: Settings) -> LLM | None:
    """The real model when AI_ENABLED=true; otherwise None (cases then end on the ERROR path
    with llm_not_configured after Stage A and B, before any data leaves Azure)."""
    if s.llm_mode == "azure_openai":
        return AzureOpenAILLM(s)
    return AnthropicLLM(s) if s.llm_mode == "anthropic" else None


def build_processor(
    s: Settings,
    *,
    repo: CaseRepository,
    sql: SqlDatabase,
    blobs: BlobStorage,
    extraction: ExtractionService,
    llm: LLM | None = None,
) -> CaseProcessor:
    llm = llm if llm is not None else default_llm(s)
    writer = ValidationWriter(
        repo,
        sql,
        status_map(s),
        run_statuses=run_status_map(s),
        audit=s.validation_audit_enabled,
        execution_mode=s.validation_execution_mode,
    )
    return CaseProcessor(
        repo=repo,
        blobs=blobs,
        extraction=extraction,
        store=get_rules(),
        writer=writer,
        llm=llm,
        write=s.validation_write_enabled,
        save_output_blob=s.output_blob_enabled,
        max_document_bytes=s.max_document_mb * 1024 * 1024,
        precedence=parse_precedence(s.outcome_precedence),
        products=s.products,
    )


def build_runner(s: Settings, processor: CaseProcessor) -> CaseRunner:
    return CaseRunner(processor, s.max_concurrent_cases)


def build_worker(s: Settings, *, repo: CaseRepository, runner: CaseRunner) -> ValidationWorker:
    return ValidationWorker(
        repo=repo, runner=runner, products=s.products, stale_minutes=s.stale_claim_minutes
    )
