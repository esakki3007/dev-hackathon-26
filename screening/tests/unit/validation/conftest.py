import json
from pathlib import Path

import pytest

from app.extraction.service import ExtractionService
from app.validation.facts import facts_from_plan_row, load_prefill, sheet_rows
from app.validation.rules_store import get_rules

ROOT = Path(__file__).parents[3]
WORKBOOK = ROOT / "docs" / "reference" / "PlanBuild_Vision_Hackathon_Test_Data_Completed.xlsx"
GOLDEN = ROOT / "tests" / "fixtures" / "golden_expected.json"


@pytest.fixture(scope="session")
def workbook_doc():
    return ExtractionService().extract(
        WORKBOOK.read_bytes(), WORKBOOK.name, document_type="PHOENIX_PREFILL"
    )


@pytest.fixture(scope="session")
def plan_rows(workbook_doc):
    return {r["Case_ID"]: r for r in sheet_rows(workbook_doc, "Plan_Cases")}


@pytest.fixture(scope="session")
def rules():
    return get_rules()


@pytest.fixture(scope="session")
def golden():
    return json.loads(GOLDEN.read_text(encoding="utf-8"))["cases"]


@pytest.fixture
def facts_for(workbook_doc, plan_rows):
    """Facts for a workbook case: its Plan_Cases row plus its pre-fill rows (by Case_ID)."""

    def make(case_id: str):
        prefill = load_prefill(workbook_doc, case_id, key="Case_ID")
        return facts_from_plan_row(case_id, plan_rows[case_id], prefill)

    return make
