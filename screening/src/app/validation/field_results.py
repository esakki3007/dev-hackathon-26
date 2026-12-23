"""ValidationResults rows keyed by the approved field names.

Each row ties one approved field (Title) to the rule that checks it. RuleCode, Result and the
message are copied from the engine's RuleResult, never made up. The field value (Description)
is the value the case really carries, taken from facts the engine already holds. A value that is
not known stays "" and the field is reported as a gap. Nothing is read from a new source and
no model call is made.

A CP-level field gets one row per CP, so values from two CPs are never mixed."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from app.db.validation_writer import ResultRow, rule_message
from app.validation.facts import CP, Facts
from app.validation.models import RuleResult

APPROVED_FIELDS: tuple[str, ...] = (
    "CSPKG",
    "Plan",
    "Case name",
    "Coverage",
    "cp",
    "Description",
    "State",
    "RGO",
    "ModelCP",
    "Vision Benefits",
    "Out of net max schedule",
    "plan type",
    "Enroll from date",
    "enroll to date",
    "lockin period",
    "transfer date",
    "enrollment # of yrs",
    "low vision",
    "Max amount",
    "Buy UP",
    "Contact Lenses Elective Max",
)

# field -> rules that check it, in order. The first one is used when none of them applies.
FIELD_RULES: dict[str, tuple[str, ...]] = {
    "CSPKG": ("VIS-R11",),
    "Plan": ("VIS-R01",),
    "Case name": ("VIS-R01",),
    "Coverage": ("VIS-R01",),
    "cp": ("VIS-R01",),
    "Description": ("VIS-R01",),
    "State": ("VIS-R09", "VIS-R10", "VIS-R11"),
    "RGO": ("VIS-R11",),
    "ModelCP": ("VIS-R11",),
    "Vision Benefits": ("VIS-R09",),
    "Out of net max schedule": ("VIS-R08", "VIS-R11"),
    "plan type": ("VIS-R08",),
    "Enroll from date": ("VIS-R02", "VIS-R03", "VIS-R04"),
    "enroll to date": ("VIS-R02", "VIS-R03", "VIS-R04"),
    "lockin period": ("VIS-R05",),
    "transfer date": ("VIS-R02", "VIS-R03", "VIS-R04"),
    "enrollment # of yrs": ("VIS-R05",),
    "low vision": ("VIS-R06",),
    "Max amount": ("VIS-R06",),
    "Buy UP": ("VIS-R07",),
    "Contact Lenses Elective Max": ("VIS-R08",),
}

# CP-level fields: the value is read from each CP, so each CP gets its own row.
_CP_VALUE: dict[str, Callable[[CP], object]] = {
    "cp": lambda c: c.cp_no,
    "Description": lambda c: c.desc,
    "State": lambda c: c.state,
    "RGO": lambda c: c.rgo,
    "ModelCP": lambda c: c.model_cp_no,
    "Vision Benefits": lambda c: "; ".join(f"{k}={v}" for k, v in c.visben.items() if str(v)),
    "Out of net max schedule": lambda c: c.oon_schedule,
    "plan type": lambda c: c.plan_type,
    "Enroll from date": lambda c: c.enroll_from,
    "enroll to date": lambda c: c.enroll_to,
    "lockin period": lambda c: c.lock_in,
    "transfer date": lambda c: c.transfer,
    "enrollment # of yrs": lambda c: c.years,
    "low vision": lambda c: c.low_vision_ind,
    "Max amount": lambda c: c.low_vision_max,
    "Buy UP": lambda c: c.buy_up,
    "Contact Lenses Elective Max": lambda c: c.contact_lens_max,
}

# Fields with no value source in the pipeline today. They are reported as gaps, with an empty value.
NO_VALUE_SOURCE: tuple[str, ...] = ("CSPKG",)


@dataclass
class FieldRows:
    rows: list[ResultRow] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)


def _text(value: object) -> str:
    """Keeps the text as read (leading zeros stay). A missing value is an empty string."""
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _plan_level(name: str, facts: Facts, case_name: str | None) -> str:
    if name == "Plan":
        return _text(facts.plan_number)
    if name == "Case name":
        return _text(case_name if case_name else facts.planholder)
    if name == "Coverage":
        return _text(facts.zeus_coverages)
    return ""


def build_field_rows(
    rules: list[RuleResult], facts: Facts, case_name: str | None = None
) -> FieldRows:
    by_id = {r.rule_id: r for r in rules}
    out = FieldRows()
    for name in APPROVED_FIELDS:
        wanted = [by_id[c] for c in FIELD_RULES[name] if c in by_id]
        if not wanted:
            out.gaps.append(f"{name}: no rule result for {', '.join(FIELD_RULES[name])}")
            continue
        applicable = [r for r in wanted if r.applicable] or wanted[:1]
        if name in NO_VALUE_SOURCE:
            out.gaps.append(f"{name}: no value source; Description is empty")
        pairs: list[tuple[str | None, str]]
        if name in _CP_VALUE:
            pairs = [(c.cp_no, _text(_CP_VALUE[name](c))) for c in facts.cps]
            if not pairs:
                out.gaps.append(f"{name}: the case has no CP rows; Description is empty")
                pairs = [(None, "")]
        else:
            pairs = [(None, _plan_level(name, facts, case_name))]
        for rule in applicable:
            for cp_no, value in pairs:
                out.rows.append(
                    ResultRow(
                        rule.rule_id,
                        rule.result.value,
                        rule_message(rule.message, rule.changes),
                        name,
                        description=value,
                        cp=cp_no,
                        rule_label=f"{rule.rule_id} {rule.topic}",
                    )
                )
    used = {r.code for r in out.rows}
    out.gaps += [
        f"{r.rule_id}: no approved field; no ValidationResults row"
        for r in rules
        if r.rule_id not in used
    ]
    return out
