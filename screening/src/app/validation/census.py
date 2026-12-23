"""Texas employee count from the employee census, deterministically (spec section 7).

A census sheet is a sheet that is not part of the business test workbook, with a header naming
a state (work / resident state preferred) and at least one header naming the person (employee,
member, name, id, ssn or date of birth). Values TX or Texas are counted. When no such sheet is
found the count is None and the caller falls back to the Case Profile answer with a WARNING."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.extraction.models import ExtractedDocument
from app.validation.constants import WORKBOOK_SHEETS
from app.validation.facts import sheet_rows

_STATE_RE = re.compile(r"state", re.IGNORECASE)
_PREFERRED_RE = re.compile(r"(work|resid|home)", re.IGNORECASE)
_PERSON_RE = re.compile(r"(employee|member|name|\bid\b|_id$|ssn|birth|dob)", re.IGNORECASE)


@dataclass
class CensusCount:
    texas: int | None
    detail: str  # what was counted, or why nothing was


def texas_count(doc: ExtractedDocument | None) -> CensusCount:
    if doc is None:
        return CensusCount(None, "no EMPLOYEE_CENSUS document")
    if doc.content is None:
        return CensusCount(None, "the census could not be read")
    for sheet in doc.content.sheets:
        if sheet.name in WORKBOOK_SHEETS:
            continue
        rows = sheet_rows(doc, sheet.name)
        if not rows:
            continue
        heads = [h for h in rows[0] if h != "_row"]
        states = [h for h in heads if _STATE_RE.search(h)]
        if not states or not any(_PERSON_RE.search(h) for h in heads if h not in states):
            continue
        col = next((h for h in states if _PREFERRED_RE.search(h)), states[0])
        if len(states) > 1 and not _PREFERRED_RE.search(col):
            continue  # several state columns and none is clearly the work/resident state
        n = sum(1 for r in rows if str(r.get(col, "")).strip().upper() in ("TX", "TEXAS"))
        return CensusCount(n, f"sheet '{sheet.name}', column '{col}', {len(rows)} row(s)")
    return CensusCount(None, "no census sheet with a state column")
