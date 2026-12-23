"""Grounding check (PRE-10): every non-null value must have an evidence quote that exists, after
whitespace and case normalisation, in the page text of the document it cites. A value that fails
is set to null and the reason is recorded. A made-up value therefore never reaches the rules.

Pages that were sent as images (no text layer) cannot be checked against text. Values cited to
them are kept but listed as unverified, so a person checks them (PRE-10 WARNING)."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from app.agent.documents import DocText
from app.agent.schema import SourceFacts, TextFact, _Fact


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text)).strip().casefold()


def quote_in_page(quote: str | None, page_text: str | None) -> bool:
    q = _squash(quote or "")
    return len(q) >= 2 and page_text is not None and q in _squash(page_text)


@dataclass
class GroundingResult:
    facts: SourceFacts
    rejected: list[str] = field(default_factory=list)  # "field: reason"
    unverified: list[str] = field(default_factory=list)  # cited to an image-only page
    cleared: list[str] = field(default_factory=list)  # grounded, but the quote does not say it


# dental_on_plan: Python decides whether the quoted line actually states inclusion or exclusion.
_DENTAL_RE = re.compile(r"\bdental\b", re.IGNORECASE)
_DENTAL_EXCLUDED_RE = re.compile(
    r"\b(not\s+(included|offered|sold|elected|on\s+(the\s+)?plan)|excluded|declined|no\s+dental"
    r"|dental\s*[:\-]?\s*(no|none|n/?a)\b)",
    re.IGNORECASE,
)
# Lines that mention Dental without saying it was sold: benefit-end lines, age limits, policy
# notes about tying, document titles.
_DENTAL_NOT_EVIDENCE_RE = re.compile(
    r"coverage\s+end|age\s+limit|\btied\s+to\b|\bsold\s+with\b|lock-?in|\bwhen\b|\bif\b"
    r"|plan\s+highlights|\bquote\b",
    re.IGNORECASE,
)


def dental_reason(value: bool, evidence: str) -> str | None:
    """None when the quote supports the value; else why the value is cleared."""
    if not _DENTAL_RE.search(evidence):
        return "the quote does not mention Dental"
    if _DENTAL_EXCLUDED_RE.search(evidence):
        return None if value is False else "the quote says Dental is excluded"
    if value is False:
        return "the quote does not explicitly exclude Dental"
    if _DENTAL_NOT_EVIDENCE_RE.search(evidence):
        return "the quote mentions Dental but does not say it is sold on this plan"
    return None


def _check(name: str, fact: _Fact, docs: dict[str, DocText], out: GroundingResult) -> bool:
    """True to keep the value."""
    value = getattr(fact, "value", None)
    if value is None:
        return True
    doc = docs.get(fact.document_id or "")
    if doc is None:
        out.rejected.append(f"{name}: cites unknown document '{fact.document_id}'")
        return False
    if not fact.evidence:
        out.rejected.append(f"{name}: no evidence quote")
        return False
    if not doc.has_text and doc.images:
        if fact.page is None or not 1 <= fact.page <= len(doc.images):
            out.rejected.append(f"{name}: page {fact.page} does not exist in {doc.document_id}")
            return False
        if name.startswith("tied_statements"):  # tied must be grounded in text (spec)
            out.unverified.append(f"{name}: on an image page, not used to decide tied")
            return False
        out.unverified.append(f"{name}: cited to image page {fact.page} of {doc.document_id}")
        return True
    if not quote_in_page(fact.evidence, doc.page(fact.page)):
        out.rejected.append(f"{name}: evidence not found on page {fact.page} of {doc.document_id}")
        return False
    return True


def ground(facts: SourceFacts, docs: list[DocText]) -> GroundingResult:
    by_id = {d.document_id: d for d in docs}
    data = facts.model_copy(deep=True)
    out = GroundingResult(facts=data)
    for name in data.scalar_fields():
        fact = getattr(data, name)
        if not _check(name, fact, by_id, out):
            setattr(data, name, type(fact).blank())
    dental = data.dental_on_plan
    if dental.value is not None:
        why = dental_reason(dental.value, dental.evidence or "")
        if why:
            out.cleared.append(f"dental_on_plan: {dental.value} cleared to null, {why}")
            data.dental_on_plan = type(dental).blank()
    kept: list[TextFact] = []
    for i, st in enumerate(data.tied_statements):
        if _check(f"tied_statements[{i}]", st, by_id, out) and st.value:
            kept.append(st)
    data.tied_statements = kept
    return out
