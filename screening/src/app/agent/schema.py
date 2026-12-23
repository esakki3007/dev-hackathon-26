"""SourceFacts: the strict schema the model fills (spec section 8).

Every field is {value, document_id, page, evidence}. Python, not the model, makes every business
decision from these facts (see validation/facts.py)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Fact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str | None
    page: int | None
    evidence: str | None

    @classmethod
    def blank(cls):  # type: ignore[no-untyped-def]
        """value, document_id, page and evidence all null."""
        return cls.model_validate(
            {"value": None, "document_id": None, "page": None, "evidence": None}
        )


class TextFact(_Fact):
    value: str | None


class BoolFact(_Fact):
    value: bool | None


class PctFact(_Fact):
    value: int | None = Field(ge=0, le=100)


class NumberFact(_Fact):
    value: float | None = Field(ge=0)


class CoverageEndFact(_Fact):
    value: Literal["END_OF_MONTH", "LAST_DAY_WORKED"] | None


class SourceFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_number: TextFact
    planholder_name: TextFact
    legal_address_state: TextFact
    effective_date: TextFact
    anniversary_date: TextFact
    vision_who_pays_text: TextFact
    employer_pct_employee: PctFact
    employer_pct_dependents: PctFact
    tied_statements: list[TextFact]
    oe_from: TextFact = Field(description="MM/DD")
    oe_to: TextFact = Field(description="MM/DD")
    oe_transfer: TextFact = Field(description="MM/DD")
    uw_oe_approval: BoolFact
    vision_network_plan_text: TextFact
    include_vision_access: BoolFact
    vision_access_vendor: TextFact
    onboarder_response: TextFact
    waiting_period_text: TextFact
    first_of_month_waiting_period: BoolFact
    vision_coverage_end: CoverageEndFact
    dental_on_plan: BoolFact
    low_vision_included: BoolFact
    low_vision_max: NumberFact
    buy_up_included: BoolFact
    texas_employees_answer: BoolFact

    def value(self, name: str) -> Any:
        fact = getattr(self, name)
        return fact.value

    def scalar_fields(self) -> list[str]:
        return [n for n in type(self).model_fields if n != "tied_statements"]


REQUIRED_FACTS = (
    "plan_number",
    "legal_address_state",
    "effective_date",
    "anniversary_date",
    "employer_pct_employee",
    "employer_pct_dependents",
    "vision_network_plan_text",
    "first_of_month_waiting_period",
    "vision_coverage_end",
)


def empty_facts() -> SourceFacts:
    """All values null: what the model must return for documents that state nothing."""
    null = {"value": None, "document_id": None, "page": None, "evidence": None}
    data: dict[str, Any] = {n: dict(null) for n in SourceFacts.model_fields}
    data["tied_statements"] = []
    return SourceFacts.model_validate(data)
