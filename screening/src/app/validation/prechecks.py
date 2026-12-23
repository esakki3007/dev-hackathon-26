"""Pre-checks PRE-01 .. PRE-18 (spec section 7). Pure functions; the orchestrator supplies data.

Stage A (before download, no LLM): PRE-01 .. PRE-05
Stage B (after download, no LLM):  PRE-06 .. PRE-09
Stage C (after the LLM):           PRE-10 .. PRE-18

A FAIL stops the case on the FAILED path, before the next stage (so no LLM call is made after a
Stage A or B failure). A WARNING is recorded and the run continues. Every message says what to
fix."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from app.agent.documents import DocText
from app.agent.grounding import GroundingResult
from app.agent.schema import REQUIRED_FACTS, SourceFacts
from app.extraction.models import ExtractedDocument, ExtractionStatus
from app.validation.facts import (
    Facts,
    Prefill,
    mmdd_parts,
    normalise_network,
    normalise_state,
    parse_date,
)
from app.validation.models import RuleStatus

REQUIRED_TYPES = ("CASE_PROFILE", "SOLD_QUOTE")

# Product -> rule sets. Only the Vision rule set exists in the reference documents.
PRODUCT_RULE_SETS = {"VISION": ("VISION",), "DENTAL": ("DENTAL",), "ALL": ("VISION", "DENTAL")}
AVAILABLE_RULE_SETS = frozenset({"VISION"})
DENTAL_NOT_EVALUATED = (
    "No Dental rule set exists in the reference documents (only VIS-R01..R14), so Dental "
    "rules were not evaluated. A person must check the Dental part."
)


def rule_sets(product: str | None) -> tuple[str, ...]:
    return PRODUCT_RULE_SETS.get(str(product or "").strip().upper(), ())


PREFILL_TYPE = "PHOENIX_PREFILL"


def doc_type_key(value: str | None) -> str:
    """'caseProfile', 'CASE_PROFILE' and 'Case Profile' all give 'CASEPROFILE'."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


@dataclass
class PreCheck:
    code: str
    result: RuleStatus
    message: str

    @property
    def failed(self) -> bool:
        return self.result is RuleStatus.FAIL


def _ok(code: str, msg: str) -> PreCheck:
    return PreCheck(code, RuleStatus.PASS, msg)


def _fail(code: str, msg: str) -> PreCheck:
    return PreCheck(code, RuleStatus.FAIL, msg)


def _warn(code: str, msg: str) -> PreCheck:
    return PreCheck(code, RuleStatus.WARNING, msg)


# ----------------------------------------------------------------------------- stage A


def stage_a(
    *,
    case_row: dict[str, Any] | None,
    product: str | None,
    product_column_found: bool,
    documents: list[dict[str, Any]],
    blob_sizes: dict[str, int | None],
    max_bytes: int,
    products: tuple[str, ...] = ("VISION",),
) -> list[PreCheck]:
    """documents: rows from CaseRepository.list_case_documents. blob_sizes: blob name -> size
    (None when the blob does not exist). products: the products this service processes."""
    out: list[PreCheck] = []
    if case_row is None:
        return [_fail("PRE-01", "Case not found. Check the CaseId.")]
    out.append(_ok("PRE-01", "Case exists and was claimed."))
    if not product_column_found:
        out.append(
            _warn("PRE-02", "No Product column was found on [Case]; VISION could not be confirmed.")
        )
    elif (p := str(product or "").strip().upper()) not in products or not rule_sets(p):
        allowed = ", ".join(products)
        out.append(_fail("PRE-02", f"Product is '{product}'; this service validates {allowed}."))
    elif "VISION" not in rule_sets(p):
        out.append(_fail("PRE-02", f"Product = {p}. {DENTAL_NOT_EVALUATED}"))
    else:
        sets = " + ".join(rule_sets(p))
        out.append(_ok("PRE-02", f"Product = {p} (rule sets: {sets})."))

    by_type: dict[str, list[dict[str, Any]]] = {}
    for d in documents:
        by_type.setdefault(doc_type_key(d.get("document_type")), []).append(d)
    missing = [t for t in REQUIRED_TYPES if doc_type_key(t) not in by_type]
    if missing:
        out.append(
            _fail(
                "PRE-03",
                f"Required document(s) missing: {', '.join(missing)}. Upload them to CaseDocuments.",
            )
        )
    else:
        out.append(_ok("PRE-03", "Case Profile and Sold Quote are present."))
    dups = [t for t in (*REQUIRED_TYPES, PREFILL_TYPE) if len(by_type.get(doc_type_key(t), [])) > 1]
    if dups:
        out.append(
            _fail(
                "PRE-04",
                f"More than one document of type {', '.join(dups)}. Remove the extra document(s).",
            )
        )
    else:
        out.append(_ok("PRE-04", "No duplicate required document."))

    problems = []
    for d in documents:
        name = d.get("blob_name")
        if not name:
            problems.append(f"document {d.get('document_id')} has no blob path")
            continue
        size = blob_sizes.get(name)
        if size is None:
            problems.append(f"{PurePosixPath(name).name} does not exist in Blob Storage")
        elif size <= 0:
            problems.append(f"{PurePosixPath(name).name} is empty")
        elif size > max_bytes:
            problems.append(
                f"{PurePosixPath(name).name} is larger than {max_bytes // (1024 * 1024)} MB"
            )
    if problems:
        out.append(
            _fail("PRE-05", "Blob problem(s): " + "; ".join(problems) + ". Re-upload the file(s).")
        )
    else:
        out.append(_ok("PRE-05", f"All {len(documents)} blob(s) exist with a valid size."))
    return out


# ----------------------------------------------------------------------------- stage B

_SIGNATURES = {
    ".pdf": b"%PDF",
    ".xlsx": b"PK\x03\x04",
    ".docx": b"PK\x03\x04",
    ".pptx": b"PK\x03\x04",
}


def stage_b(
    *,
    files: list[tuple[ExtractedDocument, bytes]],
    texts: list[DocText],
    prefill: Prefill | None,
) -> list[PreCheck]:
    out: list[PreCheck] = []
    if prefill is None:
        out.append(
            _fail(
                "PRE-06",
                "No Phoenix pre-fill document (PHOENIX_PREFILL, or a workbook with a Phoenix_CPs sheet) was found. Add it to CaseDocuments.",
            )
        )
    elif not prefill.plan_numbers:
        out.append(_fail("PRE-06", "The Phoenix pre-fill has no CP rows."))
    else:
        out.append(_ok("PRE-06", f"Phoenix pre-fill found in {prefill.source}."))

    bad_sig = []
    for doc, data in files:
        sig = _SIGNATURES.get(PurePosixPath(doc.file_name).suffix.lower())
        if (
            sig is not None
            and not data.startswith(sig)
            or any(e.code == "FORMAT_MISMATCH" for e in doc.errors)
        ):
            bad_sig.append(doc.file_name)
    if bad_sig:
        out.append(
            _fail(
                "PRE-07",
                f"File content does not match its extension: {', '.join(bad_sig)}. Upload the real file.",
            )
        )
    else:
        out.append(_ok("PRE-07", "Every file signature matches its extension."))

    broken = []
    for doc, _ in files:
        codes = {e.code for e in doc.errors} | {
            e.code for e in (doc.content.errors if doc.content else [])
        }
        if doc.extraction_status in (ExtractionStatus.FAILED, ExtractionStatus.UNSUPPORTED) or codes & {
            "PDF_ENCRYPTED", "PDF_CORRUPT", "XLSX_ENCRYPTED", "XLSX_CORRUPT", "DOCX_CORRUPT", "PPTX_CORRUPT",
        }:  # fmt: skip
            broken.append(
                f"{doc.file_name} ({', '.join(sorted(codes)) or doc.extraction_status.value})"
            )
    if broken:
        out.append(
            _fail(
                "PRE-08",
                f"Encrypted, corrupt or unsupported file(s): {'; '.join(broken)}. Upload a readable copy.",
            )
        )
    else:
        out.append(_ok("PRE-08", "No file is encrypted or corrupt."))

    pdfs = [t for t in texts if t.file_name.lower().endswith(".pdf")]
    no_text = [t for t in pdfs if not t.has_text]
    unrecoverable = [t.file_name for t in no_text if not t.images]
    if unrecoverable:
        out.append(
            _fail(
                "PRE-09",
                f"PDF(s) with no text layer that could not be rendered: {', '.join(unrecoverable)}.",
            )
        )
    elif no_text:
        out.append(
            _warn(
                "PRE-09",
                "No text layer in "
                + ", ".join(t.file_name for t in no_text)
                + "; pages are sent as images (vision fallback). Check those facts.",
            )
        )
    else:
        out.append(_ok("PRE-09", "Every PDF has a text layer."))
    return out


# ----------------------------------------------------------------------------- stage C


def stage_c(
    *,
    grounding: GroundingResult,
    facts: Facts,
    prefill: Prefill,
    sit_states: set[str],
    case_name: str | None,
) -> list[PreCheck]:
    sf: SourceFacts = grounding.facts
    out: list[PreCheck] = []
    if grounding.rejected or grounding.unverified:
        parts = []
        if grounding.rejected:
            parts.append(
                "Value(s) set to null because the evidence was not found: "
                + "; ".join(grounding.rejected[:12])
                + "."
            )
        if grounding.unverified:
            parts.append(
                "Value(s) read from page images, not verifiable against text (check them): "
                + "; ".join(grounding.unverified[:12])
                + "."
            )
        out.append(_warn("PRE-10", " ".join(parts)))
    else:
        out.append(_ok("PRE-10", "Every extracted value has evidence found on the cited page."))

    missing = [n for n in REQUIRED_FACTS if sf.value(n) is None]
    eff, ann = parse_date(sf.value("effective_date")), parse_date(sf.value("anniversary_date"))
    if eff is None and "effective_date" not in missing:
        missing.append("effective_date (not a date)")
    if ann is None and "anniversary_date" not in missing:
        missing.append("anniversary_date (not a date)")
    if missing:
        out.append(
            _fail(
                "PRE-11",
                f"Required fact(s) missing: {', '.join(missing)}. Correct the source documents.",
            )
        )
    elif not ann > eff:  # type: ignore[operator]
        out.append(
            _fail("PRE-11", f"Anniversary date {ann} is not after the effective date {eff}.")
        )
    else:
        out.append(_ok("PRE-11", "All required facts are present."))

    situs = normalise_state(sf.value("legal_address_state"))
    if situs is None:
        out.append(_fail("PRE-12", "Situs state is missing or not a US state."))
    elif situs not in sit_states:
        out.append(
            _fail(
                "PRE-12",
                f"Situs state {situs} is not in SIT_State_Rules. Add it to the reference data.",
            )
        )
    else:
        out.append(_ok("PRE-12", f"Situs state {situs} is in SIT_State_Rules."))

    network = normalise_network(sf.value("vision_network_plan_text"))
    if network is None:
        out.append(
            _fail(
                "PRE-13",
                f"Vision network '{sf.value('vision_network_plan_text')}' does not normalise to VSP, Davis or Avesis.",
            )
        )
    else:
        out.append(_ok("PRE-13", f"Vision network is {network}."))

    plan = facts.plan_number
    if plan is None:
        out.append(_fail("PRE-14", "Plan number is missing."))
    elif plan not in prefill.plan_numbers:
        out.append(
            _fail(
                "PRE-14",
                f"Plan number {plan} is not in the Phoenix pre-fill ({', '.join(sorted(prefill.plan_numbers)) or 'none'}).",
            )
        )
    else:
        out.append(_ok("PRE-14", f"Plan number {plan} matches the Phoenix pre-fill."))

    cp01 = next((c for c in prefill.cps if c.cp_no == "01" and not c.is_vision_access), None)
    if cp01 is None:
        out.append(_fail("PRE-15", "The Phoenix pre-fill has no Vision CP 01 for this plan."))
    elif situs and cp01.state != situs:
        out.append(
            _fail(
                "PRE-15",
                f"Situs {situs} differs from Phoenix Vision CP 01 state {cp01.state}. Correct the CP state or the source.",
            )
        )
    else:
        out.append(_ok("PRE-15", "Situs equals Phoenix Vision CP 01 state."))

    if facts.non_contributory is False and not facts.tied:
        oe = [n for n in ("oe_from", "oe_to", "oe_transfer") if mmdd_parts(sf.value(n)) is None]
        if oe:
            out.append(
                _fail(
                    "PRE-16",
                    f"Contributory, not tied plan without open enrollment {', '.join(oe)} (MM/DD).",
                )
            )
        else:
            out.append(_ok("PRE-16", "Open enrollment dates are present."))
    else:
        out.append(_ok("PRE-16", "N/A: tied or non-contributory; no open enrollment dates needed."))

    if situs == "WA" and sf.value("low_vision_included") is None:
        out.append(_fail("PRE-17", "Situs is WA but the Sold Quote Low Vision values are missing."))
    elif situs == "WA" and sf.value("low_vision_included") and sf.value("low_vision_max") is None:
        out.append(
            _fail("PRE-17", "Situs is WA and Low Vision is included, but the maximum is missing.")
        )
    else:
        out.append(_ok("PRE-17", "Low Vision values present or not needed."))

    holder = sf.value("planholder_name")
    if not case_name or not holder:
        out.append(_warn("PRE-18", "Case name or planholder name is missing; not compared."))
    else:
        ratio = difflib.SequenceMatcher(None, _name(case_name), _name(holder)).ratio()
        if ratio < 0.8:
            out.append(
                _warn(
                    "PRE-18",
                    f"Case name '{case_name}' and planholder '{holder}' differ (similarity {ratio:.2f}).",
                )
            )
        else:
            out.append(_ok("PRE-18", "Case name matches the planholder."))
    return out


def _name(text: str) -> str:
    t = re.sub(r"\(masked\)", "", text, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()
