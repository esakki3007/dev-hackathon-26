"""Normalization: map raw source labels to canonical field names, without interpreting them.

Mapping is by an explicit catalog of labels that appear in the source documents. A label that
is not in the catalog is kept with its raw label and mapped=False, so nothing is dropped. No
value is changed here: values stay exactly as read, with their raw text, and only the
canonical name and a value_type hint are added. Business meaning (for example whether a
coverage is non-contributory) is never derived in this layer."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.extraction.models import (
    ContentBlock,
    EvidenceConflict,
    ExtractedDocument,
    ExtractedField,
    ExtractionMethod,
    FieldStatus,
    MissingEvidence,
    SourceLocation,
)

Vt = str  # value_type literal, kept loose here and checked by the model at construction


@dataclass(frozen=True)
class CatalogEntry:
    name: str
    value_type: Vt = "string"
    doc_types: frozenset[str] | None = None  # None = any document type


def _norm_part(text: str) -> str:
    s = text.replace("\u2019", "'").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def label_key(label: str) -> str:
    """Comparison key for a label. Table-derived labels "row | column" keep their two parts,
    joined with "|", so that a row can be matched alone when the column adds no meaning."""
    return "|".join(_norm_part(part) for part in label.split("|"))


def slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "unlabelled"


CP, EC, SQ = "CASE_PROFILE", "EMPLOYEE_CENSUS", "SOLD_QUOTE"

_RAW_CATALOG: list[tuple[str, CatalogEntry]] = [
    # Case Profile (Digital Onboarding): company
    ("Legal company address", CatalogEntry("Legal_Company_Address", doc_types=frozenset({CP}))),
    ("Nature of business", CatalogEntry("Nature_of_Business", doc_types=frozenset({CP}))),
    ("SIC code", CatalogEntry("SIC_Code", doc_types=frozenset({CP}))),
    ("Date established", CatalogEntry("Date_Established", "date", frozenset({CP}))),
    ("Type of organization", CatalogEntry("Type_of_Organization", doc_types=frozenset({CP}))),
    ("Federal Employer ID (FEIN)", CatalogEntry("FEIN", doc_types=frozenset({CP}))),
    ("Ever filed for bankruptcy?", CatalogEntry("Ever_Filed_Bankruptcy", "boolean")),
    ("Previously covered?", CatalogEntry("Previously_Covered", "boolean")),
    ("Name on materials", CatalogEntry("Name_on_Materials", doc_types=frozenset({CP}))),
    ("Mailing address", CatalogEntry("Mailing_Address", doc_types=frozenset({CP}))),
    # Case Profile: policy and dates
    ("Policy number", CatalogEntry("Policy_Number", "identifier", frozenset({CP}))),
    ("Effective date", CatalogEntry("Effective_Date", "date", frozenset({CP}))),
    ("Anniversary date", CatalogEntry("Anniversary_Date", "date", frozenset({CP}))),
    ("Enrollment materials", CatalogEntry("Enrollment_Materials", doc_types=frozenset({CP}))),
    ("Payroll frequency", CatalogEntry("Payroll_Frequency", doc_types=frozenset({CP}))),
    (
        "Total employees / eligible",
        CatalogEntry("Total_Employees_Eligible", doc_types=frozenset({CP})),
    ),
    (
        "Retirees / domestic partners",
        CatalogEntry("Retirees_Domestic_Partners", doc_types=frozenset({CP})),
    ),
    (
        "Eligible employees in Texas?",
        CatalogEntry("Eligible_Employees_Texas", "boolean", frozenset({CP})),
    ),
    ("Class 1", CatalogEntry("Class_1", doc_types=frozenset({CP}))),
    ("Class 2", CatalogEntry("Class_2", doc_types=frozenset({CP}))),
    ("Waiting period", CatalogEntry("Waiting_Period", doc_types=frozenset({CP}))),
    ("Coverage start", CatalogEntry("Coverage_Start", doc_types=frozenset({CP}))),
    ("Vision coverage end", CatalogEntry("Vision_Coverage_End", doc_types=frozenset({CP}))),
    ("Dental coverage end", CatalogEntry("Dental_Coverage_End", doc_types=frozenset({CP}))),
    ("Other benefits end", CatalogEntry("Other_Benefits_End", doc_types=frozenset({CP}))),
    ("Section 125 plan?", CatalogEntry("Section_125_Plan", "boolean", frozenset({CP}))),
    ("Enrollment from", CatalogEntry("DOB_OE_From", "mmdd", frozenset({CP}))),
    ("Enrollment to", CatalogEntry("DOB_OE_To", "mmdd", frozenset({CP}))),
    ("Election transfer", CatalogEntry("DOB_OE_Transfer", "mmdd", frozenset({CP}))),
    ("Applicable coverages", CatalogEntry("Applicable_Coverages", doc_types=frozenset({CP}))),
    ("Bill / due", CatalogEntry("Bill_Due", doc_types=frozenset({CP}))),
    ("Electronic eligibility?", CatalogEntry("Electronic_Eligibility", "boolean", frozenset({CP}))),
    # Case Profile: benefits and commissions (one row per coverage)
    ("Accident", CatalogEntry("Benefit_Accident", doc_types=frozenset({CP}))),
    ("Basic Life", CatalogEntry("Benefit_Basic_Life", doc_types=frozenset({CP}))),
    ("Critical Illness", CatalogEntry("Benefit_Critical_Illness", doc_types=frozenset({CP}))),
    ("Dental PPO", CatalogEntry("Benefit_Dental_PPO", doc_types=frozenset({CP}))),
    ("Hospital Indemnity", CatalogEntry("Benefit_Hospital_Indemnity", doc_types=frozenset({CP}))),
    (
        "Long term disability",
        CatalogEntry("Benefit_Long_Term_Disability", doc_types=frozenset({CP})),
    ),
    (
        "Short term disability",
        CatalogEntry("Benefit_Short_Term_Disability", doc_types=frozenset({CP})),
    ),
    ("Vision", CatalogEntry("Benefit_Vision", doc_types=frozenset({CP}))),
    # Sold Quote: rate and census table, one entry per tier column
    ("Monthly Rate | Employee", CatalogEntry("Monthly_Rate_Employee", doc_types=frozenset({SQ}))),
    (
        "Monthly Rate | Employee & Spouse",
        CatalogEntry("Monthly_Rate_Employee_Spouse", doc_types=frozenset({SQ})),
    ),
    (
        "Monthly Rate | Employee & Child(ren)",
        CatalogEntry("Monthly_Rate_Employee_Child", doc_types=frozenset({SQ})),
    ),
    (
        "Monthly Rate | Full Family",
        CatalogEntry("Monthly_Rate_Full_Family", doc_types=frozenset({SQ})),
    ),
    (
        "Monthly Rate | Monthly Premium",
        CatalogEntry("Monthly_Premium_Total", doc_types=frozenset({SQ})),
    ),
    (
        "Monthly Rate | Annual Premium",
        CatalogEntry("Annual_Premium_Total", doc_types=frozenset({SQ})),
    ),
    ("Census | Employee", CatalogEntry("Census_Employee", "number", frozenset({SQ}))),
    (
        "Census | Employee & Spouse",
        CatalogEntry("Census_Employee_Spouse", "number", frozenset({SQ})),
    ),
    (
        "Census | Employee & Child(ren)",
        CatalogEntry("Census_Employee_Child", "number", frozenset({SQ})),
    ),
    ("Census | Full Family", CatalogEntry("Census_Full_Family", "number", frozenset({SQ}))),
    # Sold Quote: Vision pages and Dental plan highlights
    ("Rate Guarantee", CatalogEntry("Rate_Guarantee", doc_types=frozenset({SQ}))),
    (
        "Contribution/Participation",
        CatalogEntry("Contribution_Participation", doc_types=frozenset({SQ})),
    ),
    ("Dependent Age Limits", CatalogEntry("Dependent_Age_Limit_Vision", doc_types=frozenset({SQ}))),
    ("Network/Plan", CatalogEntry("Vision_Network_Plan", doc_types=frozenset({SQ}))),
    ("Copay", CatalogEntry("Vision_Copay", doc_types=frozenset({SQ}))),
    ("Low Vision", CatalogEntry("Low_Vision", doc_types=frozenset({SQ}))),
    ("Buy Up", CatalogEntry("Buy_Up", doc_types=frozenset({SQ}))),
    ("Include Vision Access", CatalogEntry("Include_Vision_Access", "boolean", frozenset({SQ}))),
    ("Vision Access Vendor", CatalogEntry("Vision_Access_Vendor", doc_types=frozenset({SQ}))),
    (
        "Coinsurance (In / Out of Network)",
        CatalogEntry("Coinsurance_In_Out_Network", doc_types=frozenset({SQ})),
    ),
    ("Deductible", CatalogEntry("Deductible", doc_types=frozenset({SQ}))),
    ("Annual Maximum", CatalogEntry("Annual_Maximum", doc_types=frozenset({SQ}))),
    ("Dependent Age Limit", CatalogEntry("Dependent_Age_Limit_Dental", doc_types=frozenset({SQ}))),
    ("Plan Type & Code", CatalogEntry("Plan_Type_Code", doc_types=frozenset({SQ}))),
]

CATALOG: dict[str, CatalogEntry] = {label_key(raw): entry for raw, entry in _RAW_CATALOG}

# Patterns applied to heading and paragraph text. Each match becomes a field with the text
# that matched as its evidence; the value is the captured group, unchanged.
TEXT_PATTERNS: list[tuple[str, str, str, Vt]] = [
    (r"PROPOSAL FOR\s+(.+?)\s*$", "Planholder_Name", SQ, "string"),
    (r"Tracking Code\s+([A-Z0-9-]+)", "Tracking_Code", SQ, "identifier"),
    (r"Valid until\s+(\d{2}/\d{2}/\d{4})", "Quote_Valid_Until", SQ, "date"),
    (r"Rate guarantee approved\s+(\d+)\s+months", "Rate_Guarantee_Months_Approved", SQ, "number"),
]

REQUIRED_FIELDS: dict[str, list[tuple[str, str | None]]] = {
    CP: [
        ("Policy_Number", None),
        ("Effective_Date", None),
        ("Anniversary_Date", None),
        ("DOB_OE_From", None),
        ("DOB_OE_To", None),
        ("DOB_OE_Transfer", None),
        ("Vision_Coverage_End", None),
        ("Eligible_Employees_Texas", None),
        ("Waiting_Period", None),
        ("Benefit_Vision", None),
        (
            "Situs_State",
            "Not stated as a field in the Case Profile. Source is open question Q17.",
        ),
    ],
    SQ: [
        ("Tracking_Code", None),
        ("Include_Vision_Access", None),
        ("Vision_Network_Plan", None),
        ("Low_Vision", None),
        ("Buy_Up", None),
    ],
}

# Identifiers that must be present for a document to be recognised as its type. Their absence
# is a technical finding (possible type or content mismatch), never a business decision.
IDENTIFIERS_BY_TYPE: dict[str, list[str]] = {
    CP: ["Policy_Number"],
    SQ: ["Tracking_Code"],
}


def _set(
    fld: ExtractedField,
    name: str,
    value_type: Vt | None,
    mapped: bool,
    note: str | None = None,
) -> ExtractedField:
    return fld.model_copy(
        update={
            "field_name": name,
            "mapped": mapped,
            "value_type": value_type or fld.value_type,
            "note": note or fld.note,
        }
    )


def _applies(entry: CatalogEntry | None, doc_type: str) -> bool:
    return entry is not None and (entry.doc_types is None or doc_type in entry.doc_types)


def canonicalize_field(fld: ExtractedField, doc_type: str) -> ExtractedField:
    key = label_key(fld.raw_label)
    entry = CATALOG.get(key)
    if not _applies(entry, doc_type) and "|" in key:
        # Table-derived label "row | column": the row label alone may be the catalog entry.
        entry = CATALOG.get(key.split("|")[0])
    if _applies(entry, doc_type):
        return _set(fld, entry.name, entry.value_type, True)
    return _set(fld, slug(fld.raw_label), None, False)


def derived_text_fields(blocks: list[ContentBlock], doc_type: str) -> list[ExtractedField]:
    """Fields found by pattern in heading and paragraph text. Evidence is the matched text."""
    out: list[ExtractedField] = []
    for pattern, name, only_for, vt in TEXT_PATTERNS:
        if only_for and only_for != doc_type:
            continue
        for b in blocks:
            m = re.search(pattern, b.text)
            if not m:
                continue
            out.append(
                ExtractedField(
                    field_name=name,
                    raw_label=name.replace("_", " "),
                    value=m.group(1).strip(),
                    value_type=vt,  # type: ignore[arg-type]
                    source=b.source,
                    method=b.method,
                    status=FieldStatus.EXTRACTED,
                    mapped=True,
                    note=f"pattern on text: {m.group(0)[:120]}",
                )
            )
            break
    return out


def workbook_case_rows(doc: ExtractedDocument, case_id: str) -> dict[str, list[dict[str, str]]]:
    """For a spreadsheet with a Case_ID column, the rows of that case by sheet.

    Each value keeps its own cell coordinate, so the output stays traceable. Rows are not
    flattened into single fields: a case can have several rows per sheet (for example, one per
    Coverage Provision)."""
    if doc.content is None:
        return {}
    by_sheet: dict[str, dict[int, dict[str, tuple[str, str]]]] = {}
    header_by_sheet: dict[str, dict[int, str]] = {}
    for c in doc.content.cells:
        if c.row == 1:
            header_by_sheet.setdefault(c.sheet, {})[c.column] = c.raw_value or ""
    for c in doc.content.cells:
        if c.row == 1 or c.raw_value is None:
            continue
        headers = header_by_sheet.get(c.sheet, {})
        if c.column not in headers:
            continue
        by_sheet.setdefault(c.sheet, {}).setdefault(c.row, {})[headers[c.column]] = (
            c.raw_value,
            c.coordinate,
        )
    out: dict[str, list[dict[str, str]]] = {}
    for sheet, rows in by_sheet.items():
        headers = header_by_sheet.get(sheet, {})
        case_col = next((col for col, h in headers.items() if h == "Case_ID"), None)
        if case_col is None:
            continue
        matching = []
        for r, values in sorted(rows.items()):
            cid = values.get("Case_ID", (None, None))[0]
            if cid == case_id:
                matching.append({h: v for h, (v, _) in values.items()} | {"_row": str(r)})
        if matching:
            out[sheet] = matching
    return out


def workbook_fields(doc: ExtractedDocument, case_id: str) -> list[ExtractedField]:
    """Emit one ExtractedField per matched cell, named Sheet.Header, with the cell coordinate."""
    if doc.content is None:
        return []
    out: list[ExtractedField] = []
    cells = {(c.sheet, c.row, c.column): c for c in doc.content.cells}
    rows = workbook_case_rows(doc, case_id)
    for sheet, records in rows.items():
        header_row = {
            c.column: c.raw_value
            for c in doc.content.cells
            if c.sheet == sheet and c.row == 1 and c.raw_value
        }
        for rec in records:
            row_no = int(rec["_row"])
            for col, header in header_row.items():
                cell = cells.get((sheet, row_no, col))
                if cell is None or cell.raw_value is None:
                    continue
                out.append(
                    ExtractedField(
                        field_name=f"{sheet}.{header}",
                        raw_label=header,
                        value=cell.raw_value,
                        value_type="string",
                        source=SourceLocation(
                            document=doc.file_name, sheet=sheet, cell=cell.coordinate
                        ),
                        method=ExtractionMethod.XLSX_CELL,
                        status=FieldStatus.EXTRACTED,
                        mapped=True,
                    )
                )
    return out


def normalize_document(doc: ExtractedDocument, doc_type: str, case_id: str) -> ExtractedDocument:
    """Return a copy of the document with canonical names, derived text fields and any
    workbook rows for the case. Raw values are never changed."""
    if doc.content is None:
        return doc
    fields = [canonicalize_field(f, doc_type) for f in doc.content.fields]
    existing = {f.field_name for f in fields}
    for d in derived_text_fields(doc.content.blocks, doc_type):
        if d.field_name not in existing:
            fields.append(d)
            existing.add(d.field_name)
    fields.extend(workbook_fields(doc, case_id))
    content = doc.content.model_copy(update={"fields": fields})
    return doc.model_copy(update={"content": content})


def missing_evidence(doc_type: str | None, fields: list[ExtractedField]) -> list[MissingEvidence]:
    if doc_type not in REQUIRED_FIELDS:
        return []
    present = {f.field_name for f in fields if f.value not in (None, "")}
    out = []
    for name, note in REQUIRED_FIELDS[doc_type]:
        if name not in present:
            out.append(
                MissingEvidence(
                    document_type=doc_type,
                    field_name=name,
                    reason=note or "NOT_FOUND_IN_SOURCE",
                )
            )
    return out


_RATE_TERM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(years?|months?)\s*$", re.IGNORECASE)


def _months(value: str) -> int | None:
    m = _RATE_TERM_RE.match(value)
    if not m:
        return None
    n = float(m.group(1))
    return int(n * 12) if m.group(2).lower().startswith("year") else int(n)


def conflicts(fields_by_doc: dict[str, list[ExtractedField]]) -> list[EvidenceConflict]:
    """Statements that disagree. Reported for review, never resolved here.

    Two kinds: the same canonical field with different values across documents, and the
    known within-quote pair of rate-guarantee statements (term given in the rate table and
    the approval sentence in the notes)."""
    out: list[EvidenceConflict] = []
    by_name: dict[str, list[ExtractedField]] = {}
    for flds in fields_by_doc.values():
        for f in flds:
            if f.mapped and f.value not in (None, ""):
                by_name.setdefault(f.field_name, []).append(f)
    for name, flds in by_name.items():
        if len({_norm_value(f.value) for f in flds}) > 1:
            out.append(EvidenceConflict(field_name=name, values=flds))
    # Rate guarantee: stated term vs approved months (compare as months).
    rg = [f for flds in fields_by_doc.values() for f in flds if f.field_name == "Rate_Guarantee"]
    ap = [
        f
        for flds in fields_by_doc.values()
        for f in flds
        if f.field_name == "Rate_Guarantee_Months_Approved"
    ]
    if rg and ap:
        term = _months(rg[0].value or "")
        approved = _months(f"{ap[0].value} months")
        if term is not None and approved is not None and term != approved:
            out.append(EvidenceConflict(field_name="Rate_Guarantee_Term", values=[rg[0], ap[0]]))
    return out


def _norm_value(v: str | None) -> str:
    return re.sub(r"\s+", " ", (v or "").strip()).lower()
