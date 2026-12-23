"""One case, start to finish (spec sections 5 to 10).

  claim     Case UPLOADED -> VALIDATING, ValidationRuns RUNNING, audit VALIDATION_STARTED
  stage A   PRE-01 .. PRE-05 from SQL and blob metadata (no download, no LLM)
  extract   download every document, extract it, read the census and the Phoenix pre-fill
  stage B   PRE-06 .. PRE-09 on the downloaded files (no LLM)
  LLM       one structured-output call: SourceFacts with evidence (one retry on bad output)
  ground    every value must quote its cited page, else it is set to null
  stage C   PRE-10 .. PRE-18 on the grounded facts
  rules     the deterministic engine (VIS-R01 .. VIS-R14) and the outcome
  record    BuildOutput JSON to blob, then results, run, audit and Case status in ONE transaction

A pre-check FAIL ends the run on the FAILED path (no LLM call after a Stage A or B failure).
An infrastructure failure after retries ends it on the ERROR path: the case gets the error
status so it can be re-run, and it is never marked validated.

With writes disabled the same steps run as a dry run: no claim, no SQL write, no blob write."""

from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.agent.client import LLM
from app.agent.documents import DocText, build_doc_text
from app.agent.extractor import ExtractionResult, extract_facts
from app.agent.grounding import ground
from app.core.exceptions import (
    AppError,
    Conflict,
    NotFound,
    UpstreamError,
    UpstreamTimeout,
    UpstreamUnavailable,
)
from app.core.security import validate_blob_name
from app.db.repository import CaseRepository, coerce_key
from app.db.validation_writer import ResultRow, RunHandle, ValidationWriter
from app.extraction.models import ExtractedDocument, ExtractionStatus, TechnicalError
from app.extraction.service import ExtractionService
from app.storage.blob_client import BlobStorage
from app.validation.census import texas_count
from app.validation.constants import DEFAULT_PRECEDENCE, Outcome
from app.validation.engine import run_rules
from app.validation.facts import Prefill, facts_from_source, has_prefill_sheets, load_prefill
from app.validation.field_results import build_field_rows
from app.validation.models import RuleStatus
from app.validation.output import (
    BuildOutput,
    ExtractionInfo,
    FieldResultRow,
    RuleRow,
    completed_output,
    failed_output,
)
from app.validation.prechecks import (
    AVAILABLE_RULE_SETS,
    DENTAL_NOT_EVALUATED,
    PREFILL_TYPE,
    PreCheck,
    doc_type_key,
    rule_sets,
    stage_a,
    stage_b,
    stage_c,
)
from app.validation.rules_store import RulesStore

log = logging.getLogger(__name__)

TRANSIENT = (UpstreamError, UpstreamUnavailable, UpstreamTimeout)
MAX_DOCUMENTS = 50
_CENSUS = doc_type_key("EMPLOYEE_CENSUS")
_PREFILL = doc_type_key(PREFILL_TYPE)


def with_retry[T](fn: Callable[[], T], attempts: int = 3) -> T:
    """Retry a step on a transient Azure failure (tenacity, exponential back-off)."""
    return retry(
        stop=stop_after_attempt(attempts),
        wait=wait_exponential(min=0.5, max=8),
        retry=retry_if_exception_type(TRANSIENT),
        reraise=True,
    )(fn)()


def output_blob_name(case_id: str, run: int | str) -> str:
    """`run-N.json` with a run number; `{ValidationRunId}.json` when the table has none."""
    return f"{case_id}/outputs/" + (f"run-{run}.json" if isinstance(run, int) else f"{run}.json")


def _run_ref(handle: RunHandle) -> int | str | None:
    if handle.run_number is not None:
        return handle.run_number
    return None if handle.run_key is None else str(handle.run_key)


@dataclass
class RunResult:
    output: BuildOutput
    mode: str  # WRITTEN | DRY_RUN | ERROR_RECORDED | NOT_RECORDED
    output_blob: str | None = None
    detail: str | None = None


@dataclass
class _Downloaded:
    doc: ExtractedDocument
    data: bytes
    row: dict[str, Any] = field(default_factory=dict)


class OutputCache:
    """The latest BuildOutput per case, in process memory (dry runs and quick reads)."""

    def __init__(self, size: int = 200):
        self._size, self._items, self._lock = size, OrderedDict(), threading.Lock()

    def put(self, out: BuildOutput) -> None:
        with self._lock:
            self._items[out.case_id] = out
            self._items.move_to_end(out.case_id)
            while len(self._items) > self._size:
                self._items.popitem(last=False)

    def get(self, case_id: str) -> BuildOutput | None:
        with self._lock:
            return self._items.get(case_id)


class LlmNotConfigured(AppError):
    """No model: a configuration problem, so the ERROR path (re-runnable), not FAILED."""

    status_code, code = 503, "llm_not_configured"


class _Stop(Exception):
    """A pre-check FAIL or an extraction FAIL: end the run on the FAILED path."""

    def __init__(self, extraction: ExtractionInfo | None = None, detail: str | None = None):
        super().__init__(detail or "failed")
        self.extraction, self.detail = extraction, detail


class CaseProcessor:
    def __init__(
        self,
        *,
        repo: CaseRepository,
        blobs: BlobStorage,
        extraction: ExtractionService,
        store: RulesStore,
        writer: ValidationWriter,
        llm: LLM | None,
        write: bool,
        save_output_blob: bool = True,
        max_document_bytes: int = 20 * 1024 * 1024,
        precedence: tuple[Outcome, ...] = DEFAULT_PRECEDENCE,
        products: tuple[str, ...] = ("VISION",),
        cache: OutputCache | None = None,
    ):
        self.repo, self.blobs, self.extraction, self.store = repo, blobs, extraction, store
        self.writer, self.llm, self.write = writer, llm, write
        self.save_output_blob, self.max_bytes = save_output_blob, max_document_bytes
        self.precedence, self.products = precedence, products
        self.cache = cache or OutputCache()

    # ---- entry points ------------------------------------------------------------------

    def claim(self, case_id: str, expected: str | None = None) -> RunHandle:
        """Claim the case and open its run (write mode). Conflict if someone else was first.
        Write transactions are not retried here: a lost commit acknowledgement followed by a
        retry would look like a Conflict and strand the case (the driver already retries the
        connection itself)."""
        key = coerce_key(case_id, self.repo.core().case_key)
        return self.writer.start(key, expected)

    def process(self, case_id: str, handle: RunHandle | None = None) -> RunResult:
        """Validate one case. In write mode `handle` comes from claim(); it is claimed here when
        missing. In dry-run mode nothing is claimed or written."""
        if self.write and handle is None:
            handle = self.claim(case_id)
        run_number = handle.run_number if handle else None
        checks: list[PreCheck] = []
        try:
            output, rows, audits = self._run(case_id, run_number, checks)
            case_status = self.writer.statuses.review_pending
            run_status = self.writer.run_statuses.completed
        except _Stop as stop:
            output = failed_output(
                case_id=case_id, run_number=run_number, prechecks=checks,
                extraction=stop.extraction, detail=stop.detail,
            )  # fmt: skip
            rows = [
                ResultRow(c.code, c.result.value, c.message, f"{c.code} Pre-check", store=False)
                for c in checks
                if c.failed
            ]
            detail = ", ".join(r.code for r in rows) or stop.detail or "failed"
            audits = [("VALIDATION_FAILED", f"run {run_number}: {detail}")]
            case_status = self.writer.statuses.validation_failed
            run_status = self.writer.run_statuses.failed
        except Exception as exc:  # noqa: BLE001 - infrastructure or unexpected: ERROR path
            return self._error(case_id, handle, checks, exc)
        self.cache.put(output)
        if not self.write or handle is None:
            return RunResult(output, "DRY_RUN")
        return self._record(handle, output, rows, run_status, case_status, audits)

    # ---- the stages --------------------------------------------------------------------

    def _run(
        self, case_id: str, run_number: int | None, checks: list[PreCheck]
    ) -> tuple[BuildOutput, list[ResultRow], list[tuple[str, str]]]:
        case_row = with_retry(lambda: self.repo.get_case(case_id))
        documents = (
            with_retry(lambda: self.repo.list_case_documents(case_id, MAX_DOCUMENTS))
            if case_row
            else []
        )
        product_col = self.repo.case_product_column() if case_row else None
        checks += stage_a(
            case_row=case_row,
            product=None if product_col is None else (case_row or {}).get(product_col.name),
            product_column_found=product_col is not None,
            documents=documents,
            blob_sizes=self._blob_sizes(documents),
            max_bytes=self.max_bytes,
            products=self.products,
        )
        if any(c.failed for c in checks):
            raise _Stop()

        files = [self._download(d) for d in documents]
        prefill_file = self._prefill_file(files)
        prefill = load_prefill(prefill_file.doc, None) if prefill_file else None
        census = texas_count(
            next((f.doc for f in files if doc_type_key(f.doc.document_type) == _CENSUS), None)
        )
        texts = self._doc_texts(files, prefill_file)
        checks += stage_b(files=[(f.doc, f.data) for f in files], texts=texts, prefill=prefill)
        if any(c.failed for c in checks):
            raise _Stop()

        if self.llm is None:
            raise LlmNotConfigured("AI_ENABLED is false: no model is configured")
        result = extract_facts(self.llm, texts)
        info = _info(result)
        if result.error and result.error.startswith("LLM_CALL_FAILED"):
            raise UpstreamUnavailable(result.error)  # timeout / API error: ERROR path, re-runnable
        if result.facts is None:
            raise _Stop(info, result.error or "LLM_SCHEMA_INVALID")

        grounding = ground(result.facts, texts)
        info.cleared = grounding.cleared
        plan = grounding.facts.value("plan_number")
        plan = None if plan is None else str(plan).strip()
        prefill = (
            load_prefill(prefill_file.doc, plan) if prefill_file and plan else prefill or Prefill()
        )
        facts = facts_from_source(
            case_id, grounding.facts, prefill, census_tx=census.texas, census_detail=census.detail
        )
        name_col = self.repo.case_name_column()
        case_name = None if name_col is None else (case_row or {}).get(name_col.name)
        checks += stage_c(
            grounding=grounding,
            facts=facts,
            prefill=prefill,
            sit_states=set(self.store.sit),
            case_name=case_name,
        )
        if any(c.failed for c in checks):
            raise _Stop(info)

        report = run_rules(facts, self.store, self.precedence)
        output = completed_output(
            report=report,
            run_number=run_number,
            prechecks=checks,
            source_facts=grounding.facts.model_dump(mode="json"),
            extraction=info,
        )
        field_rows = build_field_rows(report.rules, facts, case_name)
        for gap in field_rows.gaps:
            log.info("result field gap: %s", gap)
        rows = field_rows.rows
        output.field_results = [
            FieldResultRow(
                rule_id=r.code, result=r.result, message=r.message, title=r.title,
                description=r.description, cp=r.cp,
            )
            for r in rows
        ]  # fmt: skip
        rows += [
            ResultRow(c.code, c.result.value, c.message, f"{c.code} Pre-check", store=False)
            for c in checks
            if c.result is RuleStatus.WARNING
        ]
        product = None if product_col is None else (case_row or {}).get(product_col.name)
        if "DENTAL" in rule_sets(product) and "DENTAL" not in AVAILABLE_RULE_SETS:
            rows.append(
                ResultRow(
                    "DEN-00",
                    "NOT_EVALUATED",
                    DENTAL_NOT_EVALUATED,
                    "DEN-00 Dental rules",
                    store=False,
                )
            )
            output.open_items.append(DENTAL_NOT_EVALUATED)
            output.rule_results.append(
                RuleRow(rule_id="DEN-00", result="NOT_EVALUATED", message=DENTAL_NOT_EVALUATED)
            )
        audits = [
            (
                "DOCUMENTS_EXTRACTED",
                f"run {run_number}: {len(files)} document(s), path {info.path}, "
                f"tokens in {info.input_tokens} out {info.output_tokens}",
            ),
            ("VALIDATION_COMPLETED", f"run {run_number}: {report.outcome.value}"),
        ]
        return output, rows, audits

    def _blob_sizes(self, documents: list[dict[str, Any]]) -> dict[str, int | None]:
        sizes: dict[str, int | None] = {}
        for d in documents:
            name = d.get("blob_name")
            if not name:
                continue
            try:
                validate_blob_name(name)
                sizes[name] = with_retry(lambda n=name: self.blobs.get_properties(n)).size
            except NotFound:
                sizes[name] = None
            except AppError as e:
                if isinstance(e, TRANSIENT):
                    raise
                sizes[name] = None  # an invalid path counts as missing
        return sizes

    def _download(self, row: dict[str, Any]) -> _Downloaded:
        name = row["blob_name"]
        doc_type = row.get("document_type") or "UNKNOWN"
        doc_id = None if row.get("document_id") is None else str(row["document_id"])
        file_name = PurePosixPath(name).name or "unnamed"
        data, props = with_retry(lambda: self.blobs.download_bytes(name))
        try:
            doc = self.extraction.extract(
                data, file_name, document_type=doc_type, blob_name=name,
                content_type=props.content_type, document_id=doc_id,
            )  # fmt: skip
        except Exception as exc:  # noqa: BLE001 - a broken file is PRE-08, not a crash
            doc = ExtractedDocument(
                document_type=doc_type, file_name=file_name, blob_name=name, document_id=doc_id,
                extraction_status=ExtractionStatus.FAILED,
                errors=[TechnicalError(code="EXTRACTION_FAILED", message=type(exc).__name__)],
            )  # fmt: skip
        return _Downloaded(doc, data, row)

    @staticmethod
    def _prefill_file(files: list[_Downloaded]) -> _Downloaded | None:
        """The PHOENIX_PREFILL document; else any workbook with a Phoenix_CPs sheet (assumption,
        reported as an open question)."""
        typed = [f for f in files if doc_type_key(f.doc.document_type) == _PREFILL]
        if typed:
            return typed[0]
        return next((f for f in files if has_prefill_sheets(f.doc)), None)

    @staticmethod
    def _doc_texts(files: list[_Downloaded], prefill: _Downloaded | None) -> list[DocText]:
        """Documents the model reads: not the census (personal data no rule needs from the
        model) and not the pre-fill workbook (the rules read it directly)."""
        out: list[DocText] = []
        for f in files:
            if f is prefill or doc_type_key(f.doc.document_type) == _CENSUS:
                continue
            if f.doc.content is None or f.doc.content.format.upper() == "XLSX":
                continue
            out.append(build_doc_text(len(out) + 1, f.doc, f.data))
        return out

    # ---- recording ---------------------------------------------------------------------

    def _record(
        self,
        handle: RunHandle,
        output: BuildOutput,
        rows: list[ResultRow],
        run_status: str,
        case_status: str,
        audits: list[tuple[str, str]],
    ) -> RunResult:
        blob_name = None
        try:
            ref = _run_ref(handle)
            if self.save_output_blob and ref is not None:
                blob_name = output_blob_name(output.case_id, ref)
                data = output.model_dump_json(indent=2).encode("utf-8")
                with_retry(lambda: self.blobs.upload_json(blob_name, data))
            self.writer.finish(
                handle, rows=rows, run_status=run_status, case_status=case_status, audits=audits
            )
        except Exception as exc:  # noqa: BLE001
            return self._error(output.case_id, handle, [], exc, previous=output)
        log.info("case recorded: status=%s run=%s", output.status, handle.run_number)
        return RunResult(output, "WRITTEN", blob_name)

    def _error(
        self,
        case_id: str,
        handle: RunHandle | None,
        checks: list[PreCheck],
        exc: Exception,
        previous: BuildOutput | None = None,
    ) -> RunResult:
        code = exc.code if isinstance(exc, AppError) else type(exc).__name__
        detail = f"{code}: {exc.message}" if isinstance(exc, AppError) else code
        log.error("case failed with a technical error: %s", code)
        output = failed_output(
            case_id=case_id,
            run_number=handle.run_number if handle else None,
            prechecks=checks,
            extraction=previous.extraction if previous else None,
            status="ERROR",
            detail=detail,
        )
        self.cache.put(output)
        if not self.write or handle is None:
            return RunResult(output, "DRY_RUN", detail=detail)
        self._save_error_output(output, handle)
        if isinstance(exc, Conflict):  # someone moved the case: leave it alone
            return RunResult(output, "NOT_RECORDED", detail=detail)
        try:
            self.writer.error(handle, detail[:400])
        except Exception as e2:  # noqa: BLE001 - stays VALIDATING; stale recovery or a person
            code2 = e2.code if isinstance(e2, AppError) else type(e2).__name__
            log.error("could not record the technical error: %s", code2)
            return RunResult(
                output, "NOT_RECORDED", detail=f"{detail}; error not recorded ({code2})"
            )
        return RunResult(output, "ERROR_RECORDED", detail=detail)

    def _save_error_output(self, output: BuildOutput, handle: RunHandle) -> None:
        """Replace run-N.json with the ERROR output, so the blob never says COMPLETED for a run
        that SQL records as failed. Best effort: the SQL record is what counts."""
        ref = _run_ref(handle)
        if not self.save_output_blob or ref is None:
            return
        name = output_blob_name(output.case_id, ref)
        try:
            self.blobs.upload_json(name, output.model_dump_json(indent=2).encode("utf-8"))
        except Exception as e:  # noqa: BLE001
            log.error(
                "could not save the error output: %s",
                e.code if isinstance(e, AppError) else type(e).__name__,
            )

    # ---- reads -------------------------------------------------------------------------

    def latest_output(self, case_id: str) -> BuildOutput | None:
        """From the output blob of the newest run when writes are on, else the process cache."""
        if self.write:
            key = coerce_key(case_id, self.repo.core().case_key)
            ref = self.writer.latest_run_ref(key)
            if ref is not None:
                try:
                    raw = self.blobs.download_json(output_blob_name(case_id, ref))
                    return BuildOutput.model_validate(json.loads(raw))
                except NotFound:
                    pass
        return self.cache.get(case_id)


def _info(r: ExtractionResult) -> ExtractionInfo:
    return ExtractionInfo(
        path=r.path,
        model_deployment=r.model,
        prompt_version=r.prompt_version,
        input_tokens=r.input_tokens,
        output_tokens=r.output_tokens,
        error=r.error,
    )
