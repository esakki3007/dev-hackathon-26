import json

from app.db.validation_writer import ResultRow, result_details
from app.validation.facts import CP, Facts
from app.validation.field_results import (
    APPROVED_FIELDS,
    FIELD_RULES,
    build_field_rows,
)
from app.validation.models import RuleResult, RuleStatus


def cp(no, **kw):
    base = dict(
        cp_no=no, desc="d", state="NJ", model_cp_no="", rgo="013", enroll_from="", enroll_to="",
        transfer="", lock_in="", years="", oon_schedule="H", plan_type="50", low_vision_ind="N",
        low_vision_max="", buy_up="", contact_lens_max="", source="s",
    )  # fmt: skip
    base.update(kw)
    return CP(**base)


def rules(result="PASS"):
    codes = {c for v in FIELD_RULES.values() for c in v}
    return [RuleResult(rule_id=c, topic="t", result=RuleStatus(result), message=f"msg {c}")
            for c in sorted(codes)]  # fmt: skip


def facts(*cps):
    f = Facts(case_id="C", plan_number="90000100", planholder="Brightwater", situs="NJ")
    f.cps = list(cps)
    return f


def test_there_are_21_approved_fields_each_with_a_rule():
    assert len(APPROVED_FIELDS) == 21 and set(FIELD_RULES) == set(APPROVED_FIELDS)


def test_titles_are_only_approved_and_all_are_evaluated():
    out = build_field_rows(rules(), facts(cp("01")), "Case X")
    assert {r.title for r in out.rows} == set(APPROVED_FIELDS)


def test_values_message_and_result_come_from_the_rule_and_case():
    out = build_field_rows(rules("FAIL"), facts(cp("01")), "Case X")
    by = {r.title: r for r in out.rows if r.cp in (None, "01")}
    assert by["Plan"].description == "90000100" and by["Plan"].code == "VIS-R01"
    assert by["Case name"].description == "Case X"
    assert by["RGO"].description == "013" and by["RGO"].result == "FAIL"
    assert by["RGO"].message == "msg VIS-R11" and by["RGO"].message != by["RGO"].description


def test_missing_value_is_empty_and_leading_zero_is_kept():
    out = build_field_rows(rules(), facts(cp("01", rgo="", model_cp_no="007")), None)
    by = {r.title: r for r in out.rows}
    assert by["RGO"].description == "" and by["ModelCP"].description == "007"
    assert by["Case name"].description == "Brightwater"
    assert any(g.startswith("CSPKG") for g in out.gaps)


def test_two_cps_are_not_mixed():
    out = build_field_rows(rules(), facts(cp("01", rgo="013"), cp("02", rgo="099")), None)
    rgo = {r.cp: r.description for r in out.rows if r.title == "RGO"}
    assert rgo == {"01": "013", "02": "099"}


def test_inapplicable_rules_are_skipped_unless_none_applies():
    rs = rules()
    for r in rs:
        r.applicable = r.rule_id == "VIS-R04"
    out = build_field_rows(rs, facts(cp("01")), None)
    assert {r.code for r in out.rows if r.title == "Enroll from date"} == {"VIS-R04"}
    assert {r.code for r in out.rows if r.title == "Buy UP"} == {"VIS-R07"}  # first rule fallback


def test_details_json_keeps_message_and_description_apart():
    d = json.loads(
        result_details(ResultRow("VIS-R02", "FAIL", "Benefit mismatch", "Coverage", "VIS", "01"))
    )
    assert d == {"message": "Benefit mismatch", "description": "VIS", "cp": "01"}


def test_details_json_stays_valid_when_the_column_is_short():
    row = ResultRow("VIS-R02", "FAIL", "x" * 300, "Coverage", "VIS", None)
    d = json.loads(result_details(row, 120))
    assert d["description"] == "VIS" and len(result_details(row, 120)) <= 120


def test_pipeline_output_carries_the_field_rows():
    from tests.unit.validation.test_pipeline import CASE, make

    proc, _ = make()
    out = proc.process(CASE).output
    assert out.field_results and {r.title for r in out.field_results} <= set(APPROVED_FIELDS)
