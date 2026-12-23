"""Rule IDs, outcome codes and labels, and the outcome precedence, in one place.

The precedence is an ASSUMPTION (open question Q30); it can be overridden with the
OUTCOME_PRECEDENCE setting without changing code."""

from __future__ import annotations

from enum import StrEnum

RULE_IDS = tuple(f"VIS-R{n:02d}" for n in range(1, 15))

# Order the rules are evaluated in (spec section 9). VIS-R08 runs after VIS-R11 because a Vision
# Access CP whose schedule VIS-R11 changes to H can then need the contact lens maximum.
EVALUATION_ORDER = (
    "VIS-R07",
    "VIS-R02",
    "VIS-R03",
    "VIS-R04",
    "VIS-R05",
    "VIS-R06",
    "VIS-R11",
    "VIS-R08",
    "VIS-R09",
    "VIS-R10",
    "VIS-R12",
    "VIS-R13",
    "VIS-R01",
)


class Outcome(StrEnum):
    KICK_OUT_MANUAL = "KICK_OUT_MANUAL"
    ROUTE_TO_INITIAL_UW = "ROUTE_TO_INITIAL_UW"
    COLLABORATE_WITH_ONBOARDER = "COLLABORATE_WITH_ONBOARDER"
    BUILD_COMPLETE_READY_FOR_QA = "BUILD_COMPLETE_READY_FOR_QA"


OUTCOME_LABELS = {
    Outcome.KICK_OUT_MANUAL: "Kick out - manual handling",
    Outcome.ROUTE_TO_INITIAL_UW: "Route to Initial UW",
    Outcome.COLLABORATE_WITH_ONBOARDER: "Collaborate with Onboarder",
    Outcome.BUILD_COMPLETE_READY_FOR_QA: "Build complete - ready for QA",
}

DEFAULT_PRECEDENCE = (
    Outcome.KICK_OUT_MANUAL,
    Outcome.ROUTE_TO_INITIAL_UW,
    Outcome.COLLABORATE_WITH_ONBOARDER,
    Outcome.BUILD_COMPLETE_READY_FOR_QA,
)

UW_NOTE = "Non-standard open enrollment dates, please review."

NETWORKS = ("VSP", "Davis", "Avesis")

PHOENIX, ZEUS = "PHOENIX", "ZEUS"
VSPP01, VSPP03, VISBEN, CPSPKG = "VSPP01", "VSPP03", "VISBEN", "CPSPKG"
ZEUS_GR, ZEUS_CS = "ZEUS_GR", "ZEUS_CS"

# Sheets of the business test workbook. A census sheet is never one of these.
WORKBOOK_SHEETS = frozenset(
    {
        "README",
        "Plan_Cases",
        "Phoenix_CPs",
        "Phoenix_VISBEN",
        "Zeus_Current",
        "SIT_State_Rules",
        "Model_CP",
        "Business_Rules",
        "Phoenix_Screens1",
        "Pheonic_Screen Mapping",
    }
)

# Open items attached to the BuildOutput when the rule they belong to applied.
OPEN_ITEMS = {
    "VIS-R05": "VIS-R05 lock-in for contributory, not tied plans is left as is (Q12)",
    "VIS-R08": "VIS-R08 plan type is not numeric; 43-88 test not applied (Q8)",
    "VIS-R10": "VIS-R10 RGO and VISBEN of the new TX CP(s) to be confirmed; not invented",
    "VIS-R12": "VIS-R12 Zeus GR scope to be confirmed (Q25)",
    "VIS-R13": "VIS-R13 Zeus CS scope to be confirmed (Q26-Q27)",
}


def parse_precedence(text: str | None) -> tuple[Outcome, ...]:
    """'KICK_OUT_MANUAL,ROUTE_TO_INITIAL_UW,...' -> tuple. Blank keeps the default.
    Every outcome must appear exactly once, with BUILD_COMPLETE last."""
    if not text or not text.strip():
        return DEFAULT_PRECEDENCE
    items = tuple(Outcome(p.strip()) for p in text.split(",") if p.strip())
    if sorted(items) != sorted(DEFAULT_PRECEDENCE) or items[-1] is not (
        Outcome.BUILD_COMPLETE_READY_FOR_QA
    ):
        raise ValueError(
            "OUTCOME_PRECEDENCE must list all four outcomes once, BUILD_COMPLETE_READY_FOR_QA last"
        )
    return items
