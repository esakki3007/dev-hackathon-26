"""Facts the rules need: source facts (what was sold) plus the Phoenix / Zeus pre-fill (what the
automation entered).

Source facts come from one of two adapters:
  facts_from_source()    production: the LLM-extracted, grounded SourceFacts plus the census
  facts_from_plan_row()  tests: a Plan_Cases row of the business workbook ("already extracted")

Business decisions that depend only on source facts are made here in Python, never by the LLM:
non-contributory (employer pays 100% for employee and dependents), tied (at least one grounded
"sold with / tied to Dental" statement), network normalisation, and the year of each Open
Enrollment date. Nothing is invented: a missing value stays None."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from app.extraction.models import ExtractedDocument
from app.validation.constants import NETWORKS

if TYPE_CHECKING:
    from app.agent.schema import SourceFacts

_TIED_RE = re.compile(r"(sold with|tied to)\s+dental", re.IGNORECASE)
_APPROVED_RE = re.compile(r"\bapproved\b", re.IGNORECASE)
# A sentence that mentions approval or tying AND any of these is NOT an affirmation.
_NEGATION_RE = re.compile(
    r"\b(not|no|never|cannot|can't|unable|pending|awaiting|yet|denied|rejected|declined)\b"
    r"|\b(un|dis)-?approved\b|n't\b",
    re.IGNORECASE,
)
_PCT_RE = re.compile(r"(\d{1,3})\s*%")

US_STATES = {
    "ALABAMA": "AL", "ALASKA": "AK", "ARIZONA": "AZ", "ARKANSAS": "AR", "CALIFORNIA": "CA",
    "COLORADO": "CO", "CONNECTICUT": "CT", "DELAWARE": "DE", "DISTRICT OF COLUMBIA": "DC",
    "FLORIDA": "FL", "GEORGIA": "GA", "HAWAII": "HI", "IDAHO": "ID", "ILLINOIS": "IL",
    "INDIANA": "IN", "IOWA": "IA", "KANSAS": "KS", "KENTUCKY": "KY", "LOUISIANA": "LA",
    "MAINE": "ME", "MARYLAND": "MD", "MASSACHUSETTS": "MA", "MICHIGAN": "MI", "MINNESOTA": "MN",
    "MISSISSIPPI": "MS", "MISSOURI": "MO", "MONTANA": "MT", "NEBRASKA": "NE", "NEVADA": "NV",
    "NEW HAMPSHIRE": "NH", "NEW JERSEY": "NJ", "NEW MEXICO": "NM", "NEW YORK": "NY",
    "NORTH CAROLINA": "NC", "NORTH DAKOTA": "ND", "OHIO": "OH", "OKLAHOMA": "OK", "OREGON": "OR",
    "PENNSYLVANIA": "PA", "RHODE ISLAND": "RI", "SOUTH CAROLINA": "SC", "SOUTH DAKOTA": "SD",
    "TENNESSEE": "TN", "TEXAS": "TX", "UTAH": "UT", "VERMONT": "VT", "VIRGINIA": "VA",
    "WASHINGTON": "WA", "WEST VIRGINIA": "WV", "WISCONSIN": "WI", "WYOMING": "WY",
}  # fmt: skip


# ----------------------------------------------------------------------------- value helpers


def parse_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    text = str(value).strip()
    for fmt in (
        "%Y-%m-%d",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%B %d, %Y",
        "%b %d, %Y",
    ):
        try:
            return datetime.strptime(text, fmt).date()  # noqa: DTZ007
        except ValueError:
            continue
    return None


def mmdd(value: object) -> str:
    """Normalise an Open Enrollment date to MMDD. Blank stays blank ('')."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    d = parse_date(text)
    if d:
        return f"{d.month:02d}{d.day:02d}"
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})", text)
    if m:
        return f"{int(m[1]):02d}{int(m[2]):02d}"
    return text


def num(value: object) -> Decimal | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return Decimal(str(value).strip())
    except InvalidOperation:
        return None


def yes_no(value: object) -> bool | None:
    t = str(value or "").strip().lower()
    if t in ("y", "yes", "true") or t.startswith("yes"):
        return True
    if t in ("n", "no", "false", "not included", "not applicable") or t.startswith("no"):
        return False
    return None


def blank(value: object) -> bool:
    return value is None or str(value).strip() == ""


def affirmed(pattern: re.Pattern[str], text: str) -> bool:
    """True when some sentence matches `pattern` and no matching sentence is negated."""
    hits = [s for s in re.split(r"(?<=[.;!?\n])\s+", text) if pattern.search(s)]
    return bool(hits) and not any(_NEGATION_RE.search(s) for s in hits)


def normalise_network(text: str | None) -> str | None:
    """'VSP/Full Feature - Signature Plan B' -> 'VSP'. None when no known network is named,
    or when more than one is (ambiguous)."""
    if blank(text):
        return None
    found = [n for n in NETWORKS if re.search(rf"\b{n}\b", str(text), re.IGNORECASE)]
    return found[0] if len(found) == 1 else None


def normalise_state(text: str | None) -> str | None:
    if blank(text):
        return None
    t = str(text).strip().upper().rstrip(".")
    if len(t) == 2 and t.isalpha():
        return t
    return US_STATES.get(t)


def mmdd_parts(value: str | None) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d{1,2})\s*/\s*(\d{1,2})\s*", value or "")
    if not m:
        return None
    month, day = int(m[1]), int(m[2])
    return (month, day) if 1 <= month <= 12 and 1 <= day <= 31 else None


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def assign_oe_years(
    oe_from: str | None, oe_to: str | None, oe_transfer: str | None, anniversary: date | None
) -> tuple[date | None, date | None, date | None]:
    """Give MM/DD Open Enrollment dates a year (spec section 8):
    Transfer is in the anniversary year; From is the occurrence within the 12 months before
    the transfer; To is the first occurrence on or after From."""
    parts = [mmdd_parts(v) for v in (oe_from, oe_to, oe_transfer)]
    if anniversary is None or any(p is None for p in parts):
        return None, None, None
    (fm, fd), (tm, td), (xm, xd) = parts  # type: ignore[misc]
    transfer = _safe_date(anniversary.year, xm, xd)
    if transfer is None:
        return None, None, None
    start = _safe_date(transfer.year, fm, fd)
    if start is not None and start >= transfer:
        start = _safe_date(transfer.year - 1, fm, fd)
    if start is None:
        return None, None, transfer
    end = _safe_date(start.year, tm, td)
    if end is not None and end < start:
        end = _safe_date(start.year + 1, tm, td)
    return start, end, transfer


def parse_payer_text(text: str | None) -> tuple[int, int] | None:
    """Employer % for (employee, dependents) from text such as 'Employee 100%',
    'Company 100% (employee and dependents)', 'Company 50% employee / 0% dependents'."""
    if blank(text):
        return None
    t = str(text).strip().lower()
    pcts = [int(p) for p in _PCT_RE.findall(t)]
    if t.startswith(("employee", "member")) and pcts == [100]:
        return 0, 0
    if t.startswith(("company", "employer")):
        if len(pcts) == 1 and re.search(r"(employee|member)s? and dependents?", t):
            return pcts[0], pcts[0]
        if len(pcts) == 2:
            return pcts[0], pcts[1]
    return None


# ----------------------------------------------------------------------------- the facts


@dataclass
class CP:
    cp_no: str
    desc: str
    state: str
    model_cp_no: str
    rgo: str
    enroll_from: str
    enroll_to: str
    transfer: str
    lock_in: str
    years: str
    oon_schedule: str
    plan_type: str
    low_vision_ind: str
    low_vision_max: str
    buy_up: str
    contact_lens_max: str
    source: str  # sheet and row, for traceability
    visben: dict[str, str] = field(default_factory=dict)
    visben_source: str = ""

    @property
    def is_vision_access(self) -> bool:
        """Spec: a Vision Access CP has a Model_CP_No; a Vision CP has it blank."""
        return not blank(self.model_cp_no)


@dataclass
class Prefill:
    """The Phoenix and Zeus values the automation entered, for one plan."""

    plan_numbers: set[str] = field(default_factory=set)  # every plan number in the document
    cps: list[CP] = field(default_factory=list)
    zeus_gr_pos16: str | None = None
    zeus_cs_pos2: str | None = None
    zeus_coverages: str | None = None
    zeus_source: str | None = None
    source: str | None = None  # document the pre-fill came from


@dataclass
class Facts:
    case_id: str
    plan_number: str | None = None
    planholder: str | None = None
    situs: str | None = None
    effective: date | None = None
    anniversary: date | None = None
    employer_pct_employee: int | None = None
    employer_pct_dependents: int | None = None
    non_contributory: bool | None = None  # None when who pays is unknown
    tied: bool = False
    tied_evidence: list[str] = field(default_factory=list)
    uw_approved: bool = False
    dob_from: date | None = None
    dob_to: date | None = None
    dob_transfer: date | None = None
    vision_network: str | None = None  # VSP / Davis / Avesis
    include_access: bool | None = None
    access_vendor: str | None = None
    onboarder_response: str | None = None
    texas_employees: int | None = None
    texas_source: str | None = None  # census | case_profile | workbook
    texas_notes: list[str] = field(default_factory=list)  # reported as WARNING on VIS-R10
    fom_waiting: bool | None = None
    coverage_end: str | None = None  # END_OF_MONTH | LAST_DAY_WORKED
    dental_on_plan: bool | None = None
    low_vision_ind: str | None = None  # Y / N from the Sold Quote
    low_vision_max: str | None = None
    buy_up: bool | None = None
    cps: list[CP] = field(default_factory=list)
    zeus_gr_pos16: str | None = None
    zeus_cs_pos2: str | None = None
    zeus_coverages: str | None = None
    zeus_source: str | None = None


def _coverage_end(text: str | None) -> str | None:
    t = str(text or "").lower()
    if "last day worked" in t:
        return "LAST_DAY_WORKED"
    if "end of the month" in t or "end of month" in t:
        return "END_OF_MONTH"
    return None


def _apply_prefill(facts: Facts, prefill: Prefill) -> Facts:
    facts.cps = list(prefill.cps)
    facts.zeus_gr_pos16, facts.zeus_cs_pos2 = prefill.zeus_gr_pos16, prefill.zeus_cs_pos2
    facts.zeus_coverages, facts.zeus_source = prefill.zeus_coverages, prefill.zeus_source
    return facts


def facts_from_plan_row(case_id: str, row: dict[str, Any], prefill: Prefill) -> Facts:
    """Facts from a Plan_Cases row: the workbook's "already extracted source facts"."""
    g = row.get
    f = Facts(case_id=case_id)
    f.plan_number, f.planholder = (str(g("Plan_Number") or "") or None), g("Planholder")
    f.situs = normalise_state(g("Situs_State"))
    f.effective, f.anniversary = parse_date(g("Effective_Date")), parse_date(g("Anniversary_Date"))
    payer = parse_payer_text(g("Who_Pays_Vision"))
    if payer:
        f.employer_pct_employee, f.employer_pct_dependents = payer
        f.non_contributory = payer == (100, 100)
    elif not blank(g("Contribution_Type")):
        f.non_contributory = str(g("Contribution_Type")).strip().lower() == "non-contributory"
    notes = f"{g('Tied_Coverage_Note') or ''} {g('UW_RGO_Notes') or ''}"
    f.tied = affirmed(_TIED_RE, notes)
    f.tied_evidence = [str(g("Tied_Coverage_Note"))] if f.tied and g("Tied_Coverage_Note") else []
    f.uw_approved = affirmed(_APPROVED_RE, str(g("UW_RGO_Notes") or ""))
    f.dob_from, f.dob_to = parse_date(g("DOB_OE_From")), parse_date(g("DOB_OE_To"))
    f.dob_transfer = parse_date(g("DOB_OE_Transfer"))
    f.vision_network = normalise_network(g("Vision_Network") or g("Vision_Network_Plan"))
    f.include_access = yes_no(g("Include_Vision_Access"))
    vendor = g("Vision_Access_Vendor")
    f.access_vendor = normalise_network(vendor) or (str(vendor) if not blank(vendor) else None)
    f.onboarder_response = None if blank(g("Onboarder_Response")) else str(g("Onboarder_Response"))
    tx = num(g("Census_TX_Employees"))
    if tx is not None:
        f.texas_employees, f.texas_source = int(tx), "workbook"
    f.fom_waiting = yes_no(g("First_of_Month_Waiting_Period"))
    f.coverage_end = _coverage_end(g("Vision_Coverage_End"))
    f.dental_on_plan = yes_no(g("Dental_On_Plan"))
    ind = g("SoldQuote_Low_Vision_Ind")
    f.low_vision_ind = None if blank(ind) else str(ind).strip().upper()[:1]
    f.low_vision_max = (
        None if blank(g("SoldQuote_Low_Vision_Max")) else str(g("SoldQuote_Low_Vision_Max"))
    )
    f.buy_up = yes_no(g("SoldQuote_Buy_Up"))
    return _apply_prefill(f, prefill)


def facts_from_source(
    case_id: str,
    source: SourceFacts,
    prefill: Prefill,
    *,
    census_tx: int | None,
    census_detail: str | None = None,
) -> Facts:
    """Facts from grounded SourceFacts (ungrounded values were set to null before this)."""
    v = source.value
    f = Facts(case_id=case_id)
    f.plan_number = None if blank(v("plan_number")) else str(v("plan_number")).strip()
    f.planholder = v("planholder_name")
    f.situs = normalise_state(v("legal_address_state"))
    f.effective, f.anniversary = parse_date(v("effective_date")), parse_date(v("anniversary_date"))
    # Who pays: Python parses the grounded who-pays text when it can; the model's percentages
    # are used only when the text is not in a known form.
    emp, dep = v("employer_pct_employee"), v("employer_pct_dependents")
    parsed = parse_payer_text(v("vision_who_pays_text"))
    if parsed is not None:
        emp, dep = parsed
    f.employer_pct_employee, f.employer_pct_dependents = emp, dep
    if emp is not None and dep is not None:
        f.non_contributory = emp == 100 and dep == 100
    # Tied: a grounded statement that says "sold with / tied to Dental" in a sentence with no
    # negation. The model only collects candidates; this check decides.
    grounded = [
        t.evidence or str(t.value)
        for t in source.tied_statements
        if t.value and affirmed(_TIED_RE, t.evidence or "")
    ]
    f.tied, f.tied_evidence = bool(grounded), grounded
    f.uw_approved = v("uw_oe_approval") is True
    f.dob_from, f.dob_to, f.dob_transfer = assign_oe_years(
        v("oe_from"), v("oe_to"), v("oe_transfer"), f.anniversary
    )
    f.vision_network = normalise_network(v("vision_network_plan_text"))
    f.include_access = v("include_vision_access")
    vendor = v("vision_access_vendor")
    f.access_vendor = normalise_network(vendor) or (None if blank(vendor) else str(vendor))
    f.onboarder_response = None if blank(v("onboarder_response")) else str(v("onboarder_response"))
    answer = v("texas_employees_answer")
    if census_tx is not None:
        f.texas_employees, f.texas_source = census_tx, "census"
        if answer is not None and answer != (census_tx > 0):
            f.texas_notes.append(
                f"Census has {census_tx} Texas employee(s) but the Case Profile answer is "
                f"{'Yes' if answer else 'No'}; the census count is used."
            )
    elif answer is not None:
        f.texas_employees, f.texas_source = (1 if answer else 0), "case_profile"
        f.texas_notes.append(
            "No usable census ("
            + (census_detail or "no state column")
            + "); the Case Profile answer 'Eligible employees in Texas?' = "
            + ("Yes" if answer else "No")
            + " is used instead of a count."
        )
    f.fom_waiting = v("first_of_month_waiting_period")
    f.coverage_end = v("vision_coverage_end")
    f.dental_on_plan = v("dental_on_plan")
    lv = v("low_vision_included")
    f.low_vision_ind = None if lv is None else ("Y" if lv else "N")
    mx = v("low_vision_max")
    f.low_vision_max = None if mx is None else str(int(mx) if float(mx).is_integer() else mx)
    f.buy_up = v("buy_up_included")
    return _apply_prefill(f, prefill)


# ----------------------------------------------------------------------------- pre-fill


def sheet_rows(doc: ExtractedDocument, sheet: str) -> list[dict[str, str]]:
    """All data rows of a sheet as {header: value}, plus `_row` (the sheet row number).
    Blank cells are present as ''."""
    if doc.content is None:
        return []
    heads: dict[int, str] = {}
    rows: dict[int, dict[int, str]] = {}
    for c in doc.content.cells:
        if c.sheet != sheet or c.raw_value is None:
            continue
        if c.row == 1:
            heads[c.column] = c.raw_value
        else:
            rows.setdefault(c.row, {})[c.column] = c.raw_value
    out = []
    for r, vals in sorted(rows.items()):
        rec = {h: vals.get(col, "") for col, h in heads.items()}
        rec["_row"] = str(r)
        out.append(rec)
    return out


def has_prefill_sheets(doc: ExtractedDocument) -> bool:
    return doc.content is not None and any(s.name == "Phoenix_CPs" for s in doc.content.sheets)


def load_prefill(
    doc: ExtractedDocument, plan_number: str | None, key: str = "Plan_Number"
) -> Prefill:
    """Phoenix_CPs, Phoenix_VISBEN and Zeus_Current rows whose `key` column equals the value.
    `key` is Plan_Number in production; tests may select by Case_ID."""
    name = doc.file_name
    cps_rows = sheet_rows(doc, "Phoenix_CPs")
    pre = Prefill(plan_numbers={r.get("Plan_Number", "") for r in cps_rows} - {""}, source=name)
    if plan_number is None:
        return pre
    visben = {
        v.get("CP_No"): v for v in sheet_rows(doc, "Phoenix_VISBEN") if v.get(key) == plan_number
    }
    for r in cps_rows:
        if r.get(key) != plan_number:
            continue
        vb = visben.get(r.get("CP_No"), {})
        g = r.get
        pre.cps.append(
            CP(
                cp_no=g("CP_No", ""),
                desc=g("CP_Desc", ""),
                state=(g("State") or "").upper(),
                model_cp_no=g("Model_CP_No", ""),
                rgo=g("RGO", ""),
                enroll_from=g("Enroll_From_Date_1", ""),
                enroll_to=g("Enroll_To_Date_1", ""),
                transfer=g("Transfer_Date_1", ""),
                lock_in=g("Lock_in_Period", ""),
                years=g("Enrollment_No_of_Yrs", ""),
                oon_schedule=(g("Out_of_Net_Max_Schedule") or "").upper(),
                plan_type=g("Plan_Type", ""),
                low_vision_ind=g("Low_Vision_Ind", ""),
                low_vision_max=g("Low_Vision_Max_Amt", ""),
                buy_up=(g("Buy_Up") or "").upper(),
                contact_lens_max=g("VSPP03_Contact_Lens_Elective_Max", ""),
                source=f"{name} Phoenix_CPs row {g('_row')}",
                visben={
                    k: v
                    for k, v in vb.items()
                    if k not in ("Case_ID", "Plan_Number", "CP_No", "_row")
                },
                visben_source=f"{name} Phoenix_VISBEN row {vb['_row']}" if vb else "",
            )
        )
    zeus = next((z for z in sheet_rows(doc, "Zeus_Current") if z.get(key) == plan_number), None)
    if zeus:
        pre.zeus_gr_pos16 = zeus.get("GR_OPTS_Pos16") or None
        pre.zeus_cs_pos2 = zeus.get("CS_DATA_OPTIONS_Pos2") or None
        pre.zeus_coverages = zeus.get("Coverages_On_Plan") or None
        pre.zeus_source = f"{name} Zeus_Current row {zeus['_row']}"
    return pre
