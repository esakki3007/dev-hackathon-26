"""Document text sent to the model, built deterministically from the downloaded files.

Each document becomes <document id="DOC-001" type="CASE_PROFILE"><page n="1">...</page></document>.
The same page text is used for the grounding check, so a quote is verified against exactly what
the model was shown. Personal data that no rule needs (e-mail, SSN-like, card-like and phone
numbers) is masked first; control characters are removed."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import escape

from app.extraction.models import ExtractedDocument
from app.extraction.pdf import pdf_page_texts, render_pages

MAX_PAGE_CHARS = 20_000
MAX_PAGES_PER_DOCUMENT = 30
VISION_MAX_PAGES = 10

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACES_RE = re.compile(r"[ \t\u00a0]+")
_BLANK_LINES_RE = re.compile(r"\n\s*\n+")
_MASKS = (
    (re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b"), "[EMAIL]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[SSN]"),
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "[CARD]"),
    (re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)"), "[PHONE]"),
)


def mask_text(text: str) -> str:
    """Masks personal data, removes control characters and collapses runs of spaces and blank
    lines (fewer tokens; the grounding check ignores whitespace, so quotes still match)."""
    for rx, label in _MASKS:
        text = rx.sub(label, text)
    text = _SPACES_RE.sub(" ", _CONTROL_RE.sub(" ", text))
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(line.strip() for line in text.split("\n"))).strip()


@dataclass
class DocText:
    document_id: str  # DOC-001, DOC-002 ... in inserted order
    document_type: str
    file_name: str
    pages: list[str] = field(default_factory=list)  # masked page text, page n = index + 1
    images: list[bytes] = field(default_factory=list)  # PNG pages when there is no text layer
    sql_document_id: str | None = None

    @property
    def has_text(self) -> bool:
        return any(p.strip() for p in self.pages)

    def page(self, n: int | None) -> str | None:
        if n is None or not 1 <= n <= len(self.pages):
            return None
        return self.pages[n - 1]


def _office_text(doc: ExtractedDocument) -> str:
    c = doc.content
    if c is None:
        return ""
    lines = [b.text for b in c.blocks]
    for t in c.tables:
        if t.headers:
            lines.append(" | ".join(t.headers))
        lines += [" | ".join(r) for r in t.rows]
    return "\n".join(lines)


def build_doc_text(
    index: int, doc: ExtractedDocument, data: bytes, *, vision_fallback: bool = True
) -> DocText:
    out = DocText(
        document_id=f"DOC-{index:03d}",
        document_type=doc.document_type,
        file_name=doc.file_name,
        sql_document_id=doc.document_id,
    )
    fmt = (doc.content.format if doc.content else "").upper()
    if fmt == "PDF":
        out.pages = [
            mask_text(p)[:MAX_PAGE_CHARS] for p in pdf_page_texts(data, MAX_PAGES_PER_DOCUMENT)
        ]
        if not out.has_text and vision_fallback:
            try:
                out.images = render_pages(data, VISION_MAX_PAGES)
            except Exception:  # noqa: BLE001 - damaged file: PRE-08 reports it, like pdf_page_texts
                out.images = []
    elif fmt in ("DOCX", "HTML", "PPTX"):
        out.pages = [mask_text(_office_text(doc))[:MAX_PAGE_CHARS]]
    return out


def wrap(docs: list[DocText]) -> str:
    parts = []
    for d in docs:
        pages = "".join(
            f'<page n="{n}">{escape(text, quote=False)}</page>' for n, text in enumerate(d.pages, 1)
        )
        if d.images and not d.has_text:
            pages = f"<note>No text layer: {len(d.images)} page image(s) follow, in order.</note>"
        parts.append(
            f'<document id="{d.document_id}" type="{escape(d.document_type)}">{pages}</document>'
        )
    return "\n".join(parts)
