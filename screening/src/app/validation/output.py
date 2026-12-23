"""BuildOutput, schema_version 1.0 (spec section 10), and its template summary (no LLM).

Two additive fields go beyond the spec example: `status` (COMPLETED, FAILED, ERROR) and
`prechecks` (PRE-xx results), so a FAILED run has the same shape and says what to fix."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field, computed_field

from app.validation.models import (
    CPCreate,
    Decisions,
    FieldChange,
    OutcomeReason,
    RuleStatus,
    ValidationReport,
)
from app.validation.prechecks import PreCheck

SCHEMA_VERSION = "1.0"


class RuleRow(BaseModel):
    rule_id: str
    result: str
    message: str


class FieldResultRow(BaseModel):
    """One approved field with the rule that checks it (what the ValidationResults row holds)."""

    rule_id: str
    result: str
    message: str
    title: str
    description: str = ""
    cp: str | None = None


class ExtractionInfo(BaseModel):
    path: str | None = None  # text | vision | text+vision
    model_deployment: str | None = None
    prompt_version: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None
    cleared: list[str] = []  # values the evidence check set to null (no PRE-10 effect)


class BuildOutput(BaseModel):
    schema_version: str = SCHEMA_VERSION
    case_id: str
    run_number: int | None
    status: str  # COMPLETED | FAILED | ERROR
    plan_number: str | None = None
    planholder: str | None = None
    processed_at: str
    outcome: str | None = None
    outcome_label: str | None = None
    outcome_reasons: list[OutcomeReason] = Field(default_factory=list)
    routing_note: str | None = None
    onboarder_question: str | None = None
    decisions: Decisions | None = None
    field_changes: list[FieldChange] = Field(default_factory=list)
    cps_to_create: list[CPCreate] = Field(default_factory=list)
    rule_results: list[RuleRow] = Field(default_factory=list)
    field_results: list[FieldResultRow] = Field(default_factory=list)
    prechecks: list[RuleRow] = Field(default_factory=list)
    source_facts: dict[str, Any] = Field(default_factory=dict)
    open_items: list[str] = Field(default_factory=list)
    extraction: ExtractionInfo = Field(default_factory=ExtractionInfo)
    summary: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def validation_summary(self) -> dict[str, int]:
        """Counts over the business rules (VIS-Rxx, DEN-xx), computed here, never by the model."""
        res = [r.result for r in self.rule_results]
        return {
            "total_rules": len(res),
            "passed_rules": res.count("PASS"),
            "failed_rules": res.count("FAIL"),
            "review_required": res.count("WARNING"),
            "not_evaluated": res.count("NOT_EVALUATED"),
            "prechecks_failed": sum(p.result == "FAIL" for p in self.prechecks),
        }

    @computed_field  # type: ignore[prop-decorator]
    @property
    def matching(self) -> dict[str, Any]:
        """How documents were compared with the Phoenix/Zeus pre-fill. The reference documents
        define exact comparisons after normalisation only, so there is no similarity count."""
        pre18 = next((p for p in self.prechecks if p.rule_id == "PRE-18"), None)
        return {
            "method": "exact comparison after normalisation (dates, states, network names, "
            "payer percentages); free text read by the model with page evidence, then grounded",
            "fields_changed": len(self.field_changes),
            "cps_to_create": len(self.cps_to_create),
            "case_name_check": None
            if pre18 is None
            else {"result": pre18.result, "message": pre18.message},
        }


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _rows(checks: list[PreCheck]) -> list[RuleRow]:
    return [RuleRow(rule_id=c.code, result=c.result.value, message=c.message) for c in checks]


def summarise(report: ValidationReport) -> str:
    parts = [f"Case {report.case_id}"]
    if report.plan_number:
        parts[0] += f" (plan {report.plan_number})"
    parts[0] += f": {report.outcome_label}."
    n, c = len(report.field_changes), len(report.cps_to_create)
    parts.append(
        f"{n} field change(s) proposed" + (f" and {c} TX CP(s) to create" if c else "") + "."
    )
    d = report.decisions
    basis = (
        "tied to Dental"
        if d.tied
        else "non-contributory"
        if d.non_contributory
        else "contributory, not tied"
    )
    parts.append(f"Situs {d.situs_state or 'unknown'}; {basis}.")
    if report.routing_note:
        parts.append(f"Underwriting note: {report.routing_note}")
    if report.onboarder_question:
        parts.append(f"Question for the Onboarder: {report.onboarder_question}")
    warn = [r.rule_id for r in report.rules if r.result is RuleStatus.WARNING]
    if warn:
        parts.append(f"Needs a person: {', '.join(warn)}.")
    if report.open_items:
        parts.append(f"{len(report.open_items)} open item(s).")
    parts.append("Recommendation only: a reviewer approves every change.")
    return " ".join(parts)


def completed_output(
    *,
    report: ValidationReport,
    run_number: int | None,
    prechecks: list[PreCheck],
    source_facts: dict[str, Any],
    extraction: ExtractionInfo,
) -> BuildOutput:
    return BuildOutput(
        case_id=report.case_id,
        run_number=run_number,
        status="COMPLETED",
        plan_number=report.plan_number,
        planholder=report.planholder,
        processed_at=_now(),
        outcome=report.outcome.value,
        outcome_label=report.outcome_label,
        outcome_reasons=report.outcome_reasons,
        routing_note=report.routing_note,
        onboarder_question=report.onboarder_question,
        decisions=report.decisions,
        field_changes=report.field_changes,
        cps_to_create=report.cps_to_create,
        rule_results=[
            RuleRow(rule_id=r.rule_id, result=r.result.value, message=r.message)
            for r in report.rules
        ],
        prechecks=_rows(prechecks),
        source_facts=source_facts,
        open_items=report.open_items,
        extraction=extraction,
        summary=summarise(report),
    )


def failed_output(
    *,
    case_id: str,
    run_number: int | None,
    prechecks: list[PreCheck],
    extraction: ExtractionInfo | None = None,
    status: str = "FAILED",
    detail: str | None = None,
) -> BuildOutput:
    fails = [c for c in prechecks if c.failed]
    if status == "ERROR":
        summary = f"Case {case_id}: technical error ({detail or 'unknown'}). The case can be re-run; nothing was validated."
    else:
        summary = (
            f"Case {case_id}: pre-checks failed ({', '.join(c.code for c in fails) or detail}). "
            + " ".join(c.message for c in fails)
        )
    return BuildOutput(
        case_id=case_id,
        run_number=run_number,
        status=status,
        processed_at=_now(),
        prechecks=_rows(prechecks),
        extraction=extraction or ExtractionInfo(),
        summary=summary,
    )
