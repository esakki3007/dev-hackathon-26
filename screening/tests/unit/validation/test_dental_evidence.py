"""dental_on_plan is evidence-based: True only when the sold coverages name Dental, False only
when a document explicitly excludes it, otherwise null.

The ten regression cases are the model answers recorded in the mock run on the real GPT-5.4
deployment (PB-002, 004, 010, 012, 014, 016, 018, 020, 022, 024: Dental "No" in the test workbook).
In none of them does a document say Dental is excluded, so the correct answer is null.
"""

from __future__ import annotations

import pytest

from app.agent.documents import DocText
from app.agent.grounding import dental_reason, ground
from app.agent.prompts import SYSTEM_PROMPT
from app.agent.schema import SourceFacts, empty_facts

PROFILE_P2 = (
    "Waiting period and coverage end\nVision coverage end End of the month\n"
    "Dental coverage end End of the month\nOther benefits end Last day worked\n"
    "Applicable coverages Critical Illness, Vision\n"
)
PROFILE_P2_DENTAL = (
    "Applicable coverages Critical Illness, Vision, Hospital Indemnity, Dental PPO\n"
)
QUOTE_P2 = (
    "Plan Highlights extract\nImportant Notes About Your Quote\n"
    "Lock-in does not apply when Vision is non-contributory or tied to Dental or medical.\n"
    "Dental PPO Not included\n"
)


def docs() -> list[DocText]:
    return [
        DocText("DOC-001", "CASE_PROFILE", "profile.pdf", ["page one", PROFILE_P2]),
        DocText("DOC-002", "SOLD_QUOTE", "quote.pdf", ["page one", QUOTE_P2]),
        DocText("DOC-003", "CASE_PROFILE", "real.pdf", ["page one", PROFILE_P2_DENTAL]),
    ]


def with_dental(value, document_id=None, page=None, evidence=None) -> SourceFacts:
    data = empty_facts().model_dump()
    data["dental_on_plan"] = {
        "value": value,
        "document_id": document_id,
        "page": page,
        "evidence": evidence,
    }
    return SourceFacts.model_validate(data)


NULL = (None, None, None, None)
REGRESSION = {
    # True from a benefit-end line: Dental coverage end is not evidence that Dental was sold.
    "PB-002": (True, "DOC-001", 2, "Dental coverage end End of the month"),
    # False from a coverage list that simply does not mention Dental: not an explicit exclusion.
    "PB-004": (False, "DOC-001", 2, "Applicable coverages Critical Illness, Vision"),
    "PB-010": NULL,
    "PB-012": NULL,
    "PB-014": NULL,
    "PB-016": NULL,
    "PB-018": NULL,
    "PB-020": NULL,
    "PB-022": NULL,
    "PB-024": NULL,
}


@pytest.mark.parametrize("case", sorted(REGRESSION))
def test_regression_cases_with_no_dental_evidence_end_null(case):
    out = ground(with_dental(*REGRESSION[case]), docs())
    assert out.facts.dental_on_plan.value is None
    assert (
        out.rejected == []
    )  # the quotes exist; only their meaning is wrong, so PRE-10 is unchanged
    assert len(out.cleared) == (0 if REGRESSION[case] == NULL else 1)


def test_policy_note_tied_to_dental_is_not_inclusion():
    lock_in = "Lock-in does not apply when Vision is non-contributory or tied to Dental or medical."
    out = ground(with_dental(True, "DOC-002", 2, lock_in), docs())
    assert out.facts.dental_on_plan.value is None
    assert "does not say it is sold" in out.cleared[0]


def test_coverage_list_naming_dental_is_true():
    ev = "Applicable coverages Critical Illness, Vision, Hospital Indemnity, Dental PPO"
    out = ground(with_dental(True, "DOC-003", 2, ev), docs())
    assert out.facts.dental_on_plan.value is True
    assert out.cleared == []


def test_explicit_exclusion_is_false():
    out = ground(with_dental(False, "DOC-002", 2, "Dental PPO Not included"), docs())
    assert out.facts.dental_on_plan.value is False
    assert out.cleared == []


def test_explicit_exclusion_quoted_as_true_is_cleared():
    out = ground(with_dental(True, "DOC-002", 2, "Dental PPO Not included"), docs())
    assert out.facts.dental_on_plan.value is None


def test_ungrounded_quote_is_still_rejected_by_pre10_not_by_the_dental_check():
    out = ground(with_dental(True, "DOC-001", 2, "Dental PPO included"), docs())
    assert out.facts.dental_on_plan.value is None
    assert out.rejected and out.cleared == []


@pytest.mark.parametrize(
    ("value", "evidence", "keeps"),
    [
        (True, "Class 1 coverages: Accident, Basic Life, CI, Dental, Vision", True),
        (True, "Dependent Age Limit Dental To Age 26", False),
        (True, "Dental - PPO (Plan Highlights extract)", False),
        (False, "Dental: No", True),
        (False, "Dental was declined by the employer", True),
        (False, "Vision only", False),
    ],
)
def test_dental_reason(value, evidence, keeps):
    assert (dental_reason(value, evidence) is None) is keeps


def test_prompt_states_the_rule():
    assert "dental_on_plan: true only when THIS case's sold coverages name Dental" in SYSTEM_PROMPT
    assert "is null,\n    not false" in SYSTEM_PROMPT
