"""Run mock cases through the real extraction and the real AI model, and check the output JSON.

    uv run python scripts/run_mock_cases.py                       # PB-001 (the real mock PDFs)
    uv run python scripts/run_mock_cases.py --cases PB-001,PB-002,PB-011
    uv run python scripts/run_mock_cases.py --all                 # all 25 (25 model calls)

Mock documents come from docs/reference: PB-001 uses the two real mock PDFs; every other case gets
a Case Profile PDF and a Sold Quote PDF generated from its row in the test-data workbook (same
layout and wording as the real mocks), a census workbook, and an RGO/UW notes DOCX when the case
has notes. The workbook itself is added as the Phoenix/Zeus pre-fill, as the dashboard would
receive it.

REAL: Python extraction, the AI model call (Azure AI Foundry, from .env), grounding, pre-checks,
the 14 rules, the BuildOutput JSON. FAKE (in memory, nothing leaves the machine except the model
call): Azure SQL and Azure Blob. Nothing is written to Azure. There is no fallback: when the
model call fails, the case is reported as an error.

Per case it prints what each document extracted to, what the model returned for the key facts
against the workbook's own values, the rule results, and the outcome, field changes and TX CPs
against tests/fixtures/golden_expected.json. Files go to local/mock_run/<case>/."""

from __future__ import annotations

import argparse
import io
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import openpyxl  # noqa: E402
from docx import Document  # noqa: E402
from reportlab.lib.pagesizes import letter  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402
from tests.unit.test_repository import col  # noqa: E402
from tests.unit.validation.test_pipeline import FakeBlobs  # noqa: E402
from tests.unit.validation.test_writer import CASE, WriteDb  # noqa: E402

from app.agent.documents import build_doc_text, wrap  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.db.repository import CaseRepository  # noqa: E402
from app.db.validation_writer import ValidationWriter  # noqa: E402
from app.extraction.service import ExtractionService  # noqa: E402
from app.validation.factory import default_llm  # noqa: E402
from app.validation.output import BuildOutput  # noqa: E402
from app.validation.pipeline import CaseProcessor, OutputCache  # noqa: E402
from app.validation.rules_store import get_rules  # noqa: E402

REF = ROOT / "docs" / "reference"
WORKBOOK = REF / "PlanBuild_Vision_Hackathon_Test_Data_Completed.xlsx"
GOLDEN = ROOT / "tests" / "fixtures" / "golden_expected.json"
OUT = ROOT / "local" / "mock_run"


# ---------------------------------------------------------------------------- mock documents


def _date(v) -> str:
    return v.strftime("%m/%d/%Y") if isinstance(v, datetime) else str(v or "")


def _mmdd(v) -> str:
    return v.strftime("%m/%d") if isinstance(v, datetime) else str(v or "")


def _pdf(pages: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    for lines in pages:
        y = 750
        for line in lines:
            c.setFont("Helvetica", 9)
            c.drawString(40, y, line[:130])
            y -= 14
        c.showPage()
    c.save()
    return buf.getvalue()


def _yn(v) -> str:
    return "Yes" if str(v or "").strip().upper() in ("Y", "YES") else "No"


def case_profile(r: dict) -> bytes:
    tx = int(r.get("Census_TX_Employees") or 0)
    name, st = r["Planholder"], r["Situs_State"]
    waiting = "1st of month following 30 days; new hires only" if _yn(
        r.get("First_of_Month_Waiting_Period")) == "Yes" else "Date of hire (not first of month); new hires only"  # fmt: skip
    has_dental = _yn(r.get("Dental_On_Plan")) == "Yes"
    dental = ", Dental PPO" if has_dental else ""
    dental_end = ["Dental coverage end End of the month"] if has_dental else []
    return _pdf([
        [
            "MOCK DOCUMENT FOR HACKATHON USE ONLY - ALL NAMES, NUMBERS AND CONTACTS ARE FICTITIOUS",
            "[INSURER]", "Plan implementation review for:",
            "Final information used to implement your plan", "October 23, 2026", name,
            "Company information",
            f"Legal company address 100 Sample Plaza Ste 200, Red Bank, {st} 07701",
            "Nature of business Real estate agents and managers", "Type of organization LLC",
            "Benefits and commissions",
            f"Vision Other carrier ends 11/30/2026; {r['Who_Pays_Vision']}; commission 5%; not split",
            f"MOCK Case Profile - Plan implementation review - Case {r['Case_ID']} Page 1",
        ],
        [
            "MOCK DOCUMENT FOR HACKATHON USE ONLY - ALL NAMES, NUMBERS AND CONTACTS ARE FICTITIOUS",
            "[INSURER]", "Policy details", f"Name on materials {name}",
            f"Mailing address 100 Sample Plaza Ste 200, Red Bank, {st} 07701",
            f"Policy number {r['Plan_Number']}", f"Effective date {_date(r['Effective_Date'])}",
            f"Anniversary date {_date(r['Anniversary_Date'])}",
            "Who's eligible for benefits", "Total employees / eligible 70 / 70",
            f"Eligible employees in Texas? {'YES' if tx > 0 else 'NO'}",
            "Waiting period and coverage end", f"Waiting period {waiting}",
            f"Vision coverage end {r['Vision_Coverage_End']}", *dental_end,
            "Other benefits end Last day worked", "Annual open enrollment",
            f"Enrollment from {_mmdd(r['DOB_OE_From'])}", f"Enrollment to {_mmdd(r['DOB_OE_To'])}",
            f"Election transfer {_mmdd(r['DOB_OE_Transfer'])}",
            f"Applicable coverages Critical Illness, Vision{dental}",
            f"MOCK Case Profile - Plan implementation review - Case {r['Case_ID']} Page 2",
        ],
    ])  # fmt: skip


def sold_quote(r: dict) -> bytes:
    note = str(r.get("Tied_Coverage_Note") or "")
    tied = ""
    if "Sold Quote" in note and '"' in note:
        tied = " " + note.split('"')[1]
    low = r.get("SoldQuote_Low_Vision_Ind")
    low_txt = (f"Included, maximum ${r.get('SoldQuote_Low_Vision_Max')}"
               if _yn(low) == "Yes" else "Not included")  # fmt: skip
    buy = "Included" if _yn(r.get("SoldQuote_Buy_Up")) == "Yes" else "Not included"
    vendor = r.get("Vision_Access_Vendor") or "Not applicable"
    return _pdf([
        [
            "MOCK DOCUMENT FOR HACKATHON USE ONLY - ALL NAMES, NUMBERS AND CONTACTS ARE FICTITIOUS",
            "[INSURER]", f"PROPOSAL FOR {r['Planholder']}", "Vision - VSP | RATES", "BENEFITS",
            f"Contribution/Participation {r['Contribution_Type']}, Assumes 71% of eligible employees.{tied}",
            "Dependent Age Limits To Age 26", f"Network/Plan {r['Vision_Network_Plan']}",
            "Copay Split (Exams/Materials) $20/$20", f"Low Vision {low_txt}", f"Buy Up {buy}",
            "MOCK Sold Quote (extract) - Valid until 10/01/2026 Page 1",
        ],
        [
            "MOCK DOCUMENT FOR HACKATHON USE ONLY - ALL NAMES, NUMBERS AND CONTACTS ARE FICTITIOUS",
            "[INSURER]", "Plan Highlights extract", "PLAN HIGHLIGHTS",
            f"Include Vision Access {r['Include_Vision_Access']}", f"Vision Access Vendor {vendor}",
            "Important Notes About Your Quote",
            "Lock-in does not apply when Vision is non-contributory or tied to Dental or medical.",
            "- Rates are based on a package sale.",
            "MOCK Sold Quote (extract) - Valid until 10/01/2026 Page 2",
        ],
    ])  # fmt: skip


def census(r: dict) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Census"
    ws.append(["Employee_ID", "Employee_Name", "Work_State"])
    tx = int(r.get("Census_TX_Employees") or 0)
    for i in range(tx + 5):
        ws.append([f"E{i + 1:04d}", f"Employee {i + 1}", "TX" if i < tx else r["Situs_State"]])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def guidance(r: dict) -> bytes | None:
    tied = str(r.get("Tied_Coverage_Note") or "")
    parts = [
        r.get("UW_RGO_Notes"),
        r.get("Onboarder_Response"),
        tied if "Sold Quote" not in tied else None,
    ]
    parts = [str(p) for p in parts if p]
    if not parts:
        return None
    doc = Document()
    doc.add_paragraph("RGO / UW notes for " + r["Planholder"])
    for p in parts:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def build_case(r: dict) -> dict[str, tuple[str, bytes]]:
    """blob name -> (file name, bytes)."""
    cid = r["Case_ID"]
    if cid == "PB-001":  # the real mock PDFs from docs/reference
        profile = (REF / "Mock_PB-001_Case_Profile.pdf").read_bytes()
        quote = (REF / "Mock_PB-001_Sold_Quote_Vision.pdf").read_bytes()
    else:
        profile, quote = case_profile(r), sold_quote(r)
    files = {
        f"{cid}/caseProfile/profile.pdf": ("profile.pdf", profile),
        f"{cid}/soldQuote/quote.pdf": ("quote.pdf", quote),
        f"{cid}/supportingGuidance/prefill_workbook.xlsx": ("prefill_workbook.xlsx", WORKBOOK.read_bytes()),
    }  # fmt: skip
    # The dashboard requires an Employee Census on every upload, so every case gets one.
    files[f"{cid}/employeeCensus/census.xlsx"] = ("census.xlsx", census(r))
    g = guidance(r)
    if g:
        files[f"{cid}/supportingGuidance/rgo_notes.docx"] = ("rgo_notes.docx", g)
    return files


# ---------------------------------------------------------------------------- run one case


def fake_db(blob_names: list[str], case_name: str) -> WriteDb:
    db = WriteDb(case_extra=[col("Case", "Product", "nvarchar", 4, "YES", 20)])
    db.case_rows = {
        CASE: {"CaseId": CASE, "CaseName": case_name, "Status": "UPLOADED", "Product": "VISION"}
    }
    db.doc_rows = [
        {"DocumentId": i, "CaseId": CASE, "BlobPath": n} for i, n in enumerate(blob_names, 1)
    ]
    return db  # fmt: skip


def expected_facts(r: dict) -> dict[str, str | None]:
    return {
        "plan_number": str(r["Plan_Number"]),
        "legal_address_state": r["Situs_State"],
        "effective_date": _date(r["Effective_Date"]),
        "anniversary_date": _date(r["Anniversary_Date"]),
        "vision_network_plan_text": r["Vision_Network_Plan"],
        "include_vision_access": str(_yn(r["Include_Vision_Access"]) == "Yes"),
        "oe_from": _mmdd(r["DOB_OE_From"]),
        "oe_to": _mmdd(r["DOB_OE_To"]),
        "oe_transfer": _mmdd(r["DOB_OE_Transfer"]),
        # The workbook's "No" is a test-data label. The generated documents list the coverages
        # sold and never say Dental is excluded, so the evidence-based answer is null, not False.
        "dental_on_plan": "True" if _yn(r["Dental_On_Plan"]) == "Yes" else None,
        "texas_employees_answer": str(int(r.get("Census_TX_Employees") or 0) > 0),
    }


def norm(v) -> str:
    return " ".join(str(v).replace("\u2013", "-").split()).lower()


def run_case(r: dict, llm, golden: dict, out_dir: Path) -> dict:
    cid = r["Case_ID"]
    files = build_case(r)
    case_dir = out_dir / cid
    (case_dir / "inputs").mkdir(parents=True, exist_ok=True)
    for fname, data in files.values():
        (case_dir / "inputs" / fname).write_bytes(data)

    print(f"\n{'=' * 78}\n{cid}  {r['Planholder']}\n{'=' * 78}")
    print("1. EXTRACTION (Python, real)")
    svc = ExtractionService()
    texts = []
    for name, (fname, data) in files.items():
        doc = svc.extract(data, fname, document_type=name.split("/")[1], blob_name=name)
        c = doc.content
        shape = (
            f"{len(c.sheets)} sheet(s)" if c and c.sheets
            else f"{len(c.blocks)} block(s), {len(c.tables)} table(s)" if c else "none"
        )  # fmt: skip
        print(f"   {fname:<24} {doc.document_type:<19} {c.format if c else '?':<5} {shape}")
        if c and c.format.upper() != "XLSX" and doc.document_type != "employeeCensus":
            texts.append(build_doc_text(len(texts) + 1, doc, data))
    sent = wrap(texts)
    (case_dir / "agent_input.txt").write_text(sent, encoding="utf-8")
    print(f"   -> sent to the agent: {len(texts)} document(s), {len(sent)} characters "
          f"(census and pre-fill workbook stay in Python)")  # fmt: skip

    db = fake_db(list(files), r["Planholder"].replace(" (MASKED)", ""))
    repo = CaseRepository(db)
    proc = CaseProcessor(
        repo=repo, blobs=FakeBlobs(files={k: v[1] for k, v in files.items()}),
        extraction=svc, store=get_rules(), writer=ValidationWriter(repo, db), llm=llm,
        write=False, cache=OutputCache(), products=("VISION",),
    )  # fmt: skip
    res = proc.process(CASE)
    out: BuildOutput = res.output
    (case_dir / "output.json").write_text(out.model_dump_json(indent=2), encoding="utf-8")

    print(f"2. AGENT (model {out.extraction.model_deployment}, path {out.extraction.path}, "
          f"tokens in {out.extraction.input_tokens} / out {out.extraction.output_tokens})")  # fmt: skip
    if out.extraction.error:
        print(f"   ERROR from the model call: {out.extraction.error}")
    for note in out.extraction.cleared:
        print(f"   evidence check: {note}")
    hits = total = 0
    for field, want in expected_facts(r).items():
        item = out.source_facts.get(field) or {}
        got = item.get("value")
        ok = got is None if want is None else got is not None and norm(got) == norm(want)
        hits += ok
        total += 1
        print(f"   {'OK  ' if ok else 'DIFF'} {field:<26} expected {want!r:<40} got {got!r}")
    print(f"   -> {hits}/{total} key facts match the workbook")

    print(f"3. OUTPUT JSON: status {out.status}; written to {case_dir / 'output.json'}")
    for p in out.prechecks:
        if p.result != "PASS":
            print(f"   pre-check {p.rule_id} {p.result}: {p.message[:110]}")
    s = out.validation_summary
    print(f"   rules: {s['total_rules']} total, {s['passed_rules']} pass, {s['failed_rules']} fail, "
          f"{s['review_required']} need review | field changes {len(out.field_changes)}, "
          f"TX CPs {len(out.cps_to_create)}")  # fmt: skip
    roundtrip = (
        BuildOutput.model_validate(json.loads(out.model_dump_json())).validation_summary == s
    )
    print(f"   JSON valid and round-trips: {roundtrip}")

    exp = golden[cid]
    got_changes = sorted(
        ([c.screen, c.cp_no, c.field, c.old_value, c.new_value] for c in out.field_changes), key=json.dumps
    )  # fmt: skip
    exp_changes = sorted(exp["changes"], key=json.dumps)
    got_cps = [[c.cp_no, c.copy_from_cp, c.state] for c in out.cps_to_create]
    outcome_ok = out.outcome == exp["outcome"]
    changes_ok, cps_ok = got_changes == exp_changes, got_cps == exp["cps_to_create"]
    print(f"4. VERDICT vs golden: outcome {out.outcome} {'==' if outcome_ok else '!= expected ' + exp['outcome']}"
          f" | changes {'match' if changes_ok else 'DIFFER'} | TX CPs {'match' if cps_ok else 'DIFFER'}")  # fmt: skip
    if not changes_ok and out.status == "COMPLETED":
        for c in exp_changes:
            if c not in got_changes:
                print(f"   missing: {c}")
        for c in got_changes:
            if c not in exp_changes:
                print(f"   extra:   {c}")
    return {
        "case": cid, "status": out.status, "facts": f"{hits}/{total}",
        "outcome": outcome_ok, "changes": changes_ok, "cps": cps_ok, "json": roundtrip,
    }  # fmt: skip


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cases", default="PB-001", help="comma-separated Case_IDs")
    ap.add_argument("--all", action="store_true", help="all 25 cases")
    a = ap.parse_args()

    s = Settings(_env_file=ROOT / ".env", ai_enabled=True)
    llm = default_llm(s)
    print(f"Model: provider={s.ai_provider} deployment={s.model_name} (real call, no fallback)")
    wb = openpyxl.load_workbook(WORKBOOK, read_only=True, data_only=True)
    rows = list(wb["Plan_Cases"].iter_rows(values_only=True))
    plans = {r[0]: dict(zip(rows[0], r, strict=True)) for r in rows[1:]}
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["cases"]
    ids = sorted(plans) if a.all else [c.strip() for c in a.cases.split(",") if c.strip()]
    unknown = [c for c in ids if c not in plans]
    if unknown:
        print(f"Unknown case id(s): {', '.join(unknown)}")
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    results = [run_case(plans[c], llm, golden, OUT) for c in ids]

    print(f"\n{'=' * 78}\nSUMMARY ({len(results)} case(s), real model, mock documents)\n{'=' * 78}")
    print(
        f"{'case':<8}{'status':<11}{'key facts':<11}{'outcome':<9}{'changes':<9}{'TX CPs':<8}JSON"
    )
    for x in results:
        print(f"{x['case']:<8}{x['status']:<11}{x['facts']:<11}{'ok' if x['outcome'] else 'DIFF':<9}"
              f"{'ok' if x['changes'] else 'DIFF':<9}{'ok' if x['cps'] else 'DIFF':<8}{'ok' if x['json'] else 'BAD'}")  # fmt: skip
    good = all(
        x["status"] == "COMPLETED" and x["outcome"] and x["changes"] and x["cps"] and x["json"]
        for x in results
    )
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main())
