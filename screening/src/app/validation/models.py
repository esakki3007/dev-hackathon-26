"""Result models for the Vision rule validation.

The validation only RECOMMENDS: it lists the changes a rule calls for. It never changes Phoenix
or Zeus; a person reviews every case.

Result meaning (the three values of the ValidationResults table):
  PASS     the rule applied and the value is correct, or the rule does not apply (message says
           which: a not-applicable message starts with "N/A:").
  FAIL     a pre-filled value is wrong; the correction is proposed in `changes`.
  WARNING  a person is needed: Underwriting routing, an Onboarder question, a kick-out, a
           missing fact or an open scope item."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from app.validation.constants import Outcome


class RuleStatus(StrEnum):
    PASS = "PASS"  # nosec B105
    FAIL = "FAIL"
    WARNING = "WARNING"


class Signal(StrEnum):
    """Routing signals a rule can raise. VIS-R14 turns them into one outcome."""

    KICK_OUT = "KICK_OUT"
    ROUTE_INITIAL_UW = "ROUTE_INITIAL_UW"
    COLLABORATE_ONBOARDER = "COLLABORATE_ONBOARDER"


SIGNAL_OUTCOME = {
    Signal.KICK_OUT: Outcome.KICK_OUT_MANUAL,
    Signal.ROUTE_INITIAL_UW: Outcome.ROUTE_TO_INITIAL_UW,
    Signal.COLLABORATE_ONBOARDER: Outcome.COLLABORATE_WITH_ONBOARDER,
}


class FieldChange(BaseModel):
    """One value a rule says must change. Reported only, never applied. Blank = None."""

    system: str  # PHOENIX | ZEUS
    screen: str  # VSPP01, VSPP03, VISBEN, CPSPKG, ZEUS_GR, ZEUS_CS
    cp_no: str | None = None
    field: str
    old_value: str | None
    new_value: str | None
    rule_id: str
    reason: str
    source: str | None = None  # document, sheet and row of the old value


class CPCreate(BaseModel):
    cp_no: str
    copy_from_cp: str
    state: str
    rule_id: str = "VIS-R10"


class RuleResult(BaseModel):
    rule_id: str
    topic: str
    result: RuleStatus
    message: str
    applicable: bool = True
    changes: list[FieldChange] = Field(default_factory=list)
    cps_to_create: list[CPCreate] = Field(default_factory=list)
    signals: list[Signal] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    open_items: list[str] = Field(default_factory=list)


class OutcomeReason(BaseModel):
    rule_id: str
    message: str


class Decisions(BaseModel):
    non_contributory: bool | None
    tied: bool
    situs_state: str | None
    texas_employees: int | None


class ValidationReport(BaseModel):
    """What the rule engine decided for one case. Pure output of facts + rules."""

    case_id: str
    plan_number: str | None
    planholder: str | None
    rules_version: str
    reference_origin: str | None
    rules: list[RuleResult]  # VIS-R01 .. VIS-R14, in rule-number order
    total_rules: int
    passed: int
    failed: int
    warnings: int
    outcome: Outcome
    outcome_label: str
    outcome_reasons: list[OutcomeReason]
    routing_note: str | None = None
    onboarder_question: str | None = None
    decisions: Decisions
    field_changes: list[FieldChange] = Field(default_factory=list)
    cps_to_create: list[CPCreate] = Field(default_factory=list)
    open_items: list[str] = Field(default_factory=list)
