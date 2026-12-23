"""Read-only report over the hackathon reference documents.

Produces `docs/reference-analysis.md` (document inventory, Excel worksheet/column inventory,
embedded images, PB-001 extraction report, all-25-case completeness table) and
an optional JSON of the normalized source data for all 25 cases (`--json PATH`).

It only reads local files and runs the technical extraction layer. It does not execute any
business rule, decide any outcome, or touch Azure, Phoenix or Zeus.

    uv run python scripts/reference_report.py [--ref DIR]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from app.extraction import normalize  # noqa: E402
from app.extraction.models import ExtractedDocument  # noqa: E402
from app.extraction.service import ExtractionService  # noqa: E402

SOURCE = ROOT / "docs" / "reference"
REFERENCE_FILES = [
    ("REFERENCE_SOP", "SOP_PlanBuild_Vision_Completed.docx"),
    ("REFERENCE_WORKBOOK", "PlanBuild_Vision_Hackathon_Test_Data_Completed.xlsx"),
    ("REFERENCE_QA", "Plan Build Agent Q & A.xlsx"),
    ("REFERENCE_DECK_ASIS", "Plan Build Process Map - AS-IS and TO-BE.pptx"),
    ("REFERENCE_DECK_CONTEXT", "Guardian_Plan_Build_Context_and_Process.pptx"),
    ("REFERENCE_GLOSSARY", "Plan Build Agent - Vision terms and terminology.html"),
]
CASE_SHEETS = ["Plan_Cases", "Phoenix_CPs", "Phoenix_VISBEN", "Zeus_Current"]


def _extract(svc: ExtractionService, path: Path, doc_type: str) -> ExtractedDocument:
    return svc.extract(path.read_bytes(), path.name, document_type=doc_type)


def _inventory(doc: ExtractedDocument) -> list[str]:
    c = doc.content
    out = [f"### {doc.file_name}", ""]
    out.append(
        f"- format `{c.format}`, status **{doc.extraction_status.value}**, "
        f"{doc.size_bytes:,} bytes, sha256 `{doc.sha256[:16]}…`"
    )
    out.append(
        f"- blocks {len(c.blocks)}, tables {len(c.tables)}, images {len(c.images)}, "
        f"fields {len(c.fields)}, cells {len(c.cells)}, excluded {len(c.excluded)}"
    )
    for u in c.units:
        out.append(
            f"  - {u.kind} {u.index}: {u.status} (text items {u.text_items}, "
            f"tables {u.tables}, images {u.images})"
        )
    for e in doc.errors + c.errors:
        out.append(f"- error `{e.code}`: {e.message}")
    out.append("")
    return out


def _worksheet_inventory(doc: ExtractedDocument) -> list[str]:
    c = doc.content
    headers: dict[str, list[tuple[int, str]]] = {}
    for cell in c.cells:
        if cell.row == 1 and cell.raw_value:
            headers.setdefault(cell.sheet, []).append((cell.column, cell.raw_value))
    out = [f"### Worksheets in {doc.file_name}", ""]
    out.append(
        "| Sheet | State | Rows × Cols | Non-empty cells | Merged | Images | Header row (row 1) |"
    )
    out.append("|---|---|---|---|---|---|---|")
    for s in c.sheets:
        cols = ", ".join(h for _, h in sorted(headers.get(s.name, [])))
        out.append(
            f"| {s.name} | {s.state} | {s.max_row} × {s.max_column} | {s.cell_count} | "
            f"{len(s.merged_ranges)} | {s.image_count} | {cols[:400] or '(no header row)'} |"
        )
    out.append("")
    return out


def _image_section(docs: list[ExtractedDocument]) -> list[str]:
    out = ["## Embedded images", ""]
    out.append("| Document | Where | Format | Size | Dimensions | Anchor | Status |")
    out.append("|---|---|---|---|---|---|---|")
    for d in docs:
        for im in d.content.images:
            where = im.source.sheet or im.source.slide or im.source.section or im.source.page
            dims = f"{im.width}×{im.height}" if im.width else "?"
            out.append(
                f"| {d.file_name} | {where} | {im.format} | {im.size_bytes:,} B | {dims} | "
                f"{im.anchor or ''} | {im.status} |"
            )
    out.append("")
    out.append(
        "Images are inventoried (hash, size, dimensions, location) but not transcribed. No OCR "
        "engine is configured, so each is `NEEDS_OCR` by decision. The Excel mapping image was "
        "read by a person and is a two-column Screen/Field list, not a source-to-target map."
    )
    out.append("")
    return out


def _pb001(svc: ExtractionService, workbook: ExtractedDocument) -> tuple[list[str], dict]:
    out = ["## PB-001 extraction report", ""]
    pdfs = []
    for doc_type, name in (
        ("CASE_PROFILE", "Mock_PB-001_Case_Profile.pdf"),
        ("SOLD_QUOTE", "Mock_PB-001_Sold_Quote_Vision.pdf"),
    ):
        pdfs.append(_extract(svc, SOURCE / name, doc_type))
    docs = [*pdfs, workbook]
    case = svc.build_case("PB-001", docs)
    for d in pdfs:
        out.append(f"### {d.document_type}: {d.file_name} ({d.extraction_status.value})")
        out.append("")
        out.append("| Field | Value | Source | Status |")
        out.append("|---|---|---|---|")
        for f in d.content.fields:
            if not f.mapped:
                continue
            src = f"p{f.source.page}" if f.source.page else ""
            value = (f.value or "").replace("|", "\\|")
            out.append(f"| {f.field_name} | {value} | {src} | {f.status.value} |")
        unmapped = sum(1 for f in d.content.fields if not f.mapped)
        out.append("")
        out.append(f"{unmapped} further label/value pairs were kept unmapped (nothing dropped).")
        out.append("")
    out.append("### Workbook rows for PB-001")
    out.append("")
    view = normalize.workbook_case_rows(workbook, "PB-001")
    for sheet in CASE_SHEETS:
        rows = view.get(sheet, [])
        out.append(f"- {sheet}: {len(rows)} row(s)")
    out.append("")
    out.append("### Missing evidence, conflicts, technical checks")
    out.append("")
    for m in case.missing_evidence:
        out.append(f"- MISSING {m.document_type}.{m.field_name}: {m.reason}")
    for cf in case.conflicts:
        vals = "; ".join(f"{v.source.document} = {v.value}" for v in cf.values)
        out.append(f"- CONFLICT {cf.field_name}: {vals}")
    for t in case.technical_checks:
        out.append(f"- check {t.name} {t.status}: {t.detail or ''} ({t.document or 'case'})")
    out.append("")
    return out, case.model_dump(mode="json")


def _all_cases(workbook: ExtractedDocument) -> tuple[list[str], dict]:
    out = ["## All 25 cases: workbook completeness", ""]
    out.append(
        "| Case | Plan_Cases | Phoenix_CPs | Phoenix_VISBEN | Zeus_Current | Cells with value |"
    )
    out.append("|---|---|---|---|---|---|")
    ids = sorted(
        {
            c.raw_value
            for c in workbook.content.cells
            if c.sheet == "Plan_Cases" and c.row > 1 and c.column == 1 and c.raw_value
        }
    )
    data: dict[str, dict] = {}
    for cid in ids:
        view = normalize.workbook_case_rows(workbook, cid)
        counts = [len(view.get(s, [])) for s in CASE_SHEETS]
        total = len(normalize.workbook_fields(workbook, cid))
        out.append(f"| {cid} | " + " | ".join(map(str, counts)) + f" | {total} |")
        data[cid] = {"rows": view, "field_count": total}
    out.append("")
    out.append(
        f"{len(ids)} cases found. Values are read exactly as stored (identifiers stay strings, "
        "leading zeros kept). Only PB-001 has mock Case Profile / Sold Quote PDFs; the other 24 "
        "cases have workbook data only."
    )
    out.append("")
    return out, data


def _mapping_section() -> list[str]:
    out = ["## Source-to-target field mapping (extraction layer)", ""]
    out.append(
        "Maps a label as printed in a source document to the normalized field name this layer "
        "emits. It is the layer's own catalog (`app/extraction/normalize.py`), built from the "
        "labels in the two mock PB-001 PDFs and the SOP. It is **not** a Phoenix or Zeus "
        "mapping: no source-to-Phoenix mapping exists in the supplied documents (the Excel "
        "mapping image only lists screen and field names). Labels not in the catalog are kept "
        "unmapped with their raw label."
    )
    out.append("")
    out.append("| Source document | Source label | Normalized field | Value type |")
    out.append("|---|---|---|---|")
    for raw, entry in normalize._RAW_CATALOG:
        docs = ", ".join(sorted(entry.doc_types)) if entry.doc_types else "any"
        out.append(f"| {docs} | {raw} | {entry.name} | {entry.value_type} |")
    for pattern, name, doc_type, vt in normalize.TEXT_PATTERNS:
        out.append(f"| {doc_type} | text pattern `{pattern}` | {name} | {vt} |")
    out.append("")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", type=Path, default=SOURCE)
    ap.add_argument("--json", type=Path, help="also write the normalized cases (about 1 MB)")
    args = ap.parse_args()
    svc = ExtractionService()

    docs: list[ExtractedDocument] = []
    for doc_type, name in REFERENCE_FILES:
        path = args.ref / name
        if not path.exists():
            print(f"missing reference file: {name}", file=sys.stderr)
            continue
        docs.append(_extract(svc, path, doc_type))
    workbook = next((d for d in docs if d.document_type == "REFERENCE_WORKBOOK"), None)
    if workbook is None:
        print("test workbook not found; cannot continue", file=sys.stderr)
        return 1

    lines = ["# Reference document analysis", ""]
    lines.append("Generated by `scripts/reference_report.py`. Technical extraction only.")
    lines.append("")
    lines.append("## Document inventory")
    lines.append("")
    for d in docs:
        lines += _inventory(d)
    lines.append("## Excel worksheet and column inventory")
    lines.append("")
    for d in docs:
        if d.content.format == "xlsx":
            lines += _worksheet_inventory(d)
    lines += _image_section(docs)
    pb_lines, pb_case = _pb001(svc, workbook)
    lines += pb_lines
    case_lines, cases = _all_cases(workbook)
    lines += case_lines
    lines += _mapping_section()

    (ROOT / "docs" / "reference-analysis.md").write_text("\n".join(lines), encoding="utf-8")
    if args.json:
        args.json.write_text(
            json.dumps({"PB-001_normalized": pb_case, "workbook_cases": cases}, indent=2),
            encoding="utf-8",
        )
    print(f"wrote docs/reference-analysis.md ({len(lines)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
