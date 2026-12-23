"""The JSON that POST /case/{caseId}/validate returns to the dashboard.

It is a view over `BuildOutput` (the same facts, camelCase for the Angular app) plus the case's
document list. Two kinds of "failed" are kept apart on purpose:

- `status` is the technical state of the run: COMPLETED (rules ran), FAILED (pre-checks stopped
  the run before the rules; a business result, the documents need fixing) or ERROR (never
  returned here: a technical error is an HTTP error with the usual {error:{code,message}} body).
- `outcome` and every `result` are business results. A rule FAIL is a normal 200 response.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.validation.output import BuildOutput


class _Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class ResultItem(_Camel):
    rule_id: str
    result: str  # PASS | FAIL | WARNING | NOT_APPLICABLE | NOT_EVALUATED
    reason: str


class DocumentItem(_Camel):
    file_name: str
    document_type: str | None = None


class FieldChangeItem(_Camel):
    system: str
    screen: str
    cp_no: str | None = None
    field: str
    old_value: str | None = None
    new_value: str | None = None
    rule_id: str | None = None
    reason: str | None = None


class CpItem(_Camel):
    cp_no: str
    copy_from_cp: str
    state: str
    rule_id: str


class Summary(_Camel):
    total_rules: int
    passed_rules: int
    failed_rules: int
    review_required: int
    not_evaluated: int
    prechecks_failed: int


class ValidateResponse(_Camel):
    case_id: str
    validation_run_id: str | None = None
    run_number: int | None = None
    status: str  # COMPLETED | FAILED
    mode: str  # WRITTEN | DRY_RUN
    outcome: str | None = None  # business result, e.g. BUILD_COMPLETE_READY_FOR_QA
    outcome_label: str | None = None
    outcome_reasons: list[ResultItem] = Field(default_factory=list)
    summary: Summary
    rule_results: list[ResultItem] = Field(default_factory=list)
    prechecks: list[ResultItem] = Field(default_factory=list)
    field_changes: list[FieldChangeItem] = Field(default_factory=list)
    cps_to_create: list[CpItem] = Field(default_factory=list)
    documents: list[DocumentItem] = Field(default_factory=list)
    open_items: list[str] = Field(default_factory=list)
    summary_text: str
    model: str | None = None
    processed_at: str


_NAME_COLUMNS = ("filename", "file_name", "originalfilename", "documentname")


def _display_name(entry: dict[str, Any]) -> str:
    """The uploaded file's own name (the FileName column) when the row has one, else the last
    part of the blob path. The blob path itself is never returned."""
    for column, value in (entry.get("row") or {}).items():
        if str(column).lower() in _NAME_COLUMNS and value:
            return str(value)
    blob = entry.get("blob_name")
    return (PurePosixPath(str(blob)).name if blob else "") or "unnamed"


def documents_from(rows: list[dict[str, Any]]) -> list[DocumentItem]:
    return [
        DocumentItem(file_name=_display_name(r), document_type=r.get("document_type")) for r in rows
    ]


def build_response(
    output: BuildOutput,
    *,
    mode: str,
    run_key: Any,
    documents: list[DocumentItem],
) -> ValidateResponse:
    summary = Summary(**output.validation_summary)
    return ValidateResponse(
        case_id=output.case_id,
        validation_run_id=None if run_key is None else str(run_key),
        run_number=output.run_number,
        status=output.status,
        mode=mode,
        outcome=output.outcome,
        outcome_label=output.outcome_label,
        outcome_reasons=[
            ResultItem(rule_id=r.rule_id, result="INFO", reason=r.message)
            for r in output.outcome_reasons
        ],
        summary=summary,
        rule_results=[
            ResultItem(rule_id=r.rule_id, result=r.result, reason=r.message)
            for r in output.rule_results
        ],
        prechecks=[
            ResultItem(rule_id=r.rule_id, result=r.result, reason=r.message)
            for r in output.prechecks
        ],
        field_changes=[
            FieldChangeItem(**c.model_dump(include=set(FieldChangeItem.model_fields)))
            for c in output.field_changes
        ],
        cps_to_create=[CpItem(**c.model_dump()) for c in output.cps_to_create],
        documents=documents,
        open_items=output.open_items,
        summary_text=output.summary,
        model=output.extraction.model_deployment,
        processed_at=output.processed_at,
    )
