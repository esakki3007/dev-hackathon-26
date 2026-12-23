"""Extract the Vision business rules and reference tables from the test-data workbook into
src/app/validation/rules/vision_rules.json (the rules store the engine reads).

Run after the workbook changes:  uv run python scripts/extract_rules.py [workbook.xlsx]
The JSON records the workbook's SHA-256 so a reader can tell which file it came from."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKBOOK = (
    ROOT / "docs" / "reference" / "PlanBuild_Vision_Hackathon_Test_Data_Completed.xlsx"
)
OUT = ROOT / "src" / "app" / "validation" / "rules" / "vision_rules.json"

# Open questions from the Q&A deck that each rule depends on (kept with the rule so a result
# can say what is still undecided). The ids are the Q numbers in the terminology document.
OPEN_QUESTIONS = {
    "VIS-R01": ["Q15"],
    "VIS-R05": ["Q12"],
    "VIS-R08": ["Q7", "Q8", "Q9"],
    "VIS-R09": ["Q14", "Q16"],
    "VIS-R10": ["Q17", "Q22"],
    "VIS-R11": ["Q28", "Q29", "Q31"],
    "VIS-R12": ["Q25", "Q26"],
    "VIS-R13": ["Q25", "Q27"],
    "VIS-R14": ["Q29", "Q30"],
}


def _rows(ws) -> list[dict]:
    rows = list(ws.iter_rows(values_only=True))
    head = [str(h) for h in rows[0]]
    return [
        {h: ("" if v is None else str(v)) for h, v in zip(head, r, strict=False)} for r in rows[1:]
    ]


def build(path: Path) -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    rules = [
        {
            "rule_code": r["Rule_ID"],
            "topic": r["Topic"],
            "text": r["Rule (plain English)"],
            "requirement_ref": r["Requirement_Ref"],
            "open_questions": OPEN_QUESTIONS.get(r["Rule_ID"], []),
        }
        for r in _rows(wb["Business_Rules"])
    ]
    sit = {}
    for r in _rows(wb["SIT_State_Rules"]):
        raw = r["VISBEN_Fields_Not_Required (must be blank)"]
        fields = [] if raw.startswith("(none") else [x.strip() for x in raw.split(",") if x.strip()]
        sit[r["Situs_State"]] = {"rgo": r["RGO"], "blank_fields": fields}
    model = {
        r["Model_CP_No"]: {"vendor": r["Vendor"], "desc": r["CP_Desc"]}
        for r in _rows(wb["Model_CP"])
    }
    return {
        "source_file": path.name,
        "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "version": "1",
        "rules": rules,
        "sit_state_rules": sit,
        "model_cp": model,
    }


if __name__ == "__main__":
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_WORKBOOK
    data = build(src)
    OUT.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(data['rules'])} rules, {len(data['sit_state_rules'])} states)")
