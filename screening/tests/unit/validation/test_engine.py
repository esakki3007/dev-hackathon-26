"""Rule engine: the 25 golden cases of spec section 11, then rule edge cases.

tests/fixtures/golden_expected.json holds, per case, the outcome, every field change
[screen, CP, field, old, new] and every TX CP to create. Each entry was checked by hand against
the spec's golden table. These are workbook test cases, not facts about the real Azure data."""

import json
from datetime import date

import pytest

from app.validation.constants import EVALUATION_ORDER, Outcome, parse_precedence
from app.validation.engine import add_months, run_rules, standard_oe
from app.validation.models import RuleStatus

CASES = [f"PB-{i:03d}" for i in range(1, 26)]


def _key(item):
    return json.dumps(item)


def changes(report):
    return sorted(
        ([c.screen, c.cp_no, c.field, c.old_value, c.new_value] for c in report.field_changes),
        key=_key,
    )


def rule(report, code):
    return next(r for r in report.rules if r.rule_id == code)


# ---------------------------------------------------------------------------- golden


@pytest.mark.parametrize("case_id", CASES)
def test_golden_case(facts_for, rules, golden, case_id):
    report = run_rules(facts_for(case_id), rules)
    expected = golden[case_id]
    assert report.outcome.value == expected["outcome"]
    assert changes(report) == sorted(expected["changes"], key=_key)
    got_cps = [[c.cp_no, c.copy_from_cp, c.state] for c in report.cps_to_create]
    assert got_cps == expected["cps_to_create"]


def test_golden_table_covers_all_25_cases(golden):
    assert sorted(golden) == CASES


@pytest.mark.parametrize("case_id", CASES)
def test_fourteen_rules_and_consistent_counts(facts_for, rules, case_id):
    report = run_rules(facts_for(case_id), rules)
    assert [r.rule_id for r in report.rules] == [f"VIS-R{i:02d}" for i in range(1, 15)]
    assert report.passed + report.failed + report.warnings == report.total_rules == 14
    for r in report.rules:  # a rule that proposes a change is never a PASS
        if r.changes or r.cps_to_create:
            assert r.result is not RuleStatus.PASS


def test_pb001_key_changes(facts_for, rules):
    report = run_rules(facts_for("PB-001"), rules)
    assert report.outcome is Outcome.BUILD_COMPLETE_READY_FOR_QA
    got = {(c.screen, c.field, c.old_value, c.new_value) for c in report.field_changes}
    assert ("VSPP01", "Lock_in_Period", "12", "0") in got
    assert ("ZEUS_GR", "GR_OPTS_Pos16", "H", "I") in got


def test_evaluation_order_is_the_spec_order():
    assert EVALUATION_ORDER[0] == "VIS-R07" and EVALUATION_ORDER[-1] == "VIS-R01"
    assert EVALUATION_ORDER.index("VIS-R11") < EVALUATION_ORDER.index("VIS-R08")


# ---------------------------------------------------------------------------- edge cases


def test_buy_up_on_the_sold_quote_kicks_out(facts_for, rules):
    f = facts_for("PB-002")
    f.buy_up = True
    report = run_rules(f, rules)
    assert report.outcome is Outcome.KICK_OUT_MANUAL
    assert rule(report, "VIS-R07").result is RuleStatus.WARNING


def test_buy_up_on_a_cp_kicks_out(facts_for, rules):
    f = facts_for("PB-002")
    f.cps[0].buy_up = "Yes"
    assert run_rules(f, rules).outcome is Outcome.KICK_OUT_MANUAL


def test_unrecognised_cp_buy_up_is_a_warning(facts_for, rules):
    f = facts_for("PB-002")
    f.buy_up, f.cps[0].buy_up = False, "maybe"
    r = rule(run_rules(f, rules), "VIS-R07")
    assert r.result is RuleStatus.WARNING and "not Y or N" in r.message


def test_missing_sold_quote_buy_up_is_a_warning(facts_for, rules):
    f = facts_for("PB-002")
    f.buy_up = None
    assert rule(run_rules(f, rules), "VIS-R07").result is RuleStatus.WARNING


@pytest.mark.parametrize("reply", ["Match with Vision", " match with vision. "])
def test_onboarder_match_reply_corrects_the_access_cp(facts_for, rules, reply):
    f = facts_for("PB-018")
    f.onboarder_response = reply
    report = run_rules(f, rules)
    r11 = rule(report, "VIS-R11")
    assert report.outcome is Outcome.BUILD_COMPLETE_READY_FOR_QA
    assert r11.result is RuleStatus.FAIL
    assert ("Model_CP_No", "01", "03") in {(c.field, c.old_value, c.new_value) for c in r11.changes}


def test_onboarder_other_reply_kicks_out(facts_for, rules):
    f = facts_for("PB-018")
    f.onboarder_response = "Keep the access vendor"
    assert run_rules(f, rules).outcome is Outcome.KICK_OUT_MANUAL


def test_onboarder_no_reply_collaborates(facts_for, rules):
    report = run_rules(facts_for("PB-018"), rules)
    assert report.outcome is Outcome.COLLABORATE_WITH_ONBOARDER
    assert report.onboarder_question


def test_kick_out_beats_underwriting(facts_for, rules):
    f = facts_for("PB-006")  # routes to UW
    f.buy_up = True
    assert run_rules(f, rules).outcome is Outcome.KICK_OUT_MANUAL


def test_configured_precedence_is_used(facts_for, rules):
    f = facts_for("PB-006")
    f.buy_up = True
    order = parse_precedence(
        "ROUTE_TO_INITIAL_UW,KICK_OUT_MANUAL,COLLABORATE_WITH_ONBOARDER,BUILD_COMPLETE_READY_FOR_QA"
    )
    assert run_rules(f, rules, order).outcome is Outcome.ROUTE_TO_INITIAL_UW


@pytest.mark.parametrize(
    "text",
    [
        "KICK_OUT_MANUAL",
        "BUILD_COMPLETE_READY_FOR_QA,KICK_OUT_MANUAL,ROUTE_TO_INITIAL_UW,COLLABORATE_WITH_ONBOARDER",
        "KICK_OUT_MANUAL,KICK_OUT_MANUAL,ROUTE_TO_INITIAL_UW,BUILD_COMPLETE_READY_FOR_QA",
    ],
)
def test_bad_precedence_is_refused(text):
    with pytest.raises(ValueError):
        parse_precedence(text)


def test_route_to_uw_carries_the_note(facts_for, rules):
    report = run_rules(facts_for("PB-006"), rules)
    assert report.outcome is Outcome.ROUTE_TO_INITIAL_UW
    assert report.routing_note


def test_unknown_payer_warns_and_never_passes(facts_for, rules):
    f = facts_for("PB-001")
    f.non_contributory, f.tied = None, False
    report = run_rules(f, rules)
    for code in ("VIS-R02", "VIS-R03", "VIS-R04", "VIS-R05"):
        assert rule(report, code).result is RuleStatus.WARNING


def test_tied_plan_clears_open_enrollment(facts_for, rules):
    f = facts_for("PB-003")
    f.tied, f.tied_evidence = True, ["Vision is sold with Dental"]
    r02 = rule(run_rules(f, rules), "VIS-R02")
    assert r02.applicable and "Tied" in r02.message


def test_non_numeric_plan_type_is_not_applicable_with_an_open_item(facts_for, rules):
    f = facts_for("PB-013")
    for cp in f.cps:
        cp.plan_type = "ABC"
    report = run_rules(f, rules)
    r08 = rule(report, "VIS-R08")
    assert not r08.changes and r08.open_items


def test_blank_zeus_coverages_still_applies_r12(facts_for, rules):
    f = facts_for("PB-001")
    f.zeus_coverages = None
    assert rule(run_rules(f, rules), "VIS-R12").changes


def test_census_conflict_is_a_r10_warning(facts_for, rules):
    f = facts_for("PB-010")
    f.texas_notes = ["Census has 3 Texas employee(s) but the Case Profile answer is No."]
    r10 = rule(run_rules(f, rules), "VIS-R10")
    assert r10.result is RuleStatus.WARNING and r10.cps_to_create


def test_texas_situs_needs_no_tx_cp(facts_for, rules):
    f = facts_for("PB-010")
    f.situs = "TX"
    assert not rule(run_rules(f, rules), "VIS-R10").cps_to_create


def test_wa_without_low_vision_values_warns(facts_for, rules):
    f = facts_for("PB-005")
    f.situs, f.low_vision_ind = "WA", None
    assert rule(run_rules(f, rules), "VIS-R06").result is RuleStatus.WARNING


def test_no_prefill_cps_warns_r01(facts_for, rules):
    f = facts_for("PB-002")
    f.cps = []
    assert rule(run_rules(f, rules), "VIS-R01").result is RuleStatus.WARNING


def test_date_helpers():
    assert add_months(date(2026, 3, 31), -1) == date(2026, 2, 28)
    assert standard_oe(date(2027, 1, 1)) == ("1201", "1231", "0101")
