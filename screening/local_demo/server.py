"""Local demo backend for document_validation_demo.html. Standalone: it changes no project file.

It runs the existing validation engine (app.validation.pipeline.CaseProcessor: pre-checks,
Python extraction, one Azure AI Foundry GPT-5.4 call, grounding, the 14 Vision rules, BuildOutput)
on files uploaded from the browser. SQL and Blob are replaced by in-memory stand-ins that hold only
the uploaded files, so nothing is read from or written to Azure SQL or Azure Blob. The engine runs
in dry-run mode (write=False).

When the upload is missing a document the rules need (Case Profile, Sold Quote, the Phoenix/Zeus
pre-fill workbook), the engine stops at its pre-checks. The demo then also returns a clearly
labelled PARTIAL result: what Python and the model could extract from the files given, with no
rules run and no outcome.

Start from the project folder:
    uv run --with python-multipart uvicorn server:app --app-dir local_demo \
        --host 127.0.0.1 --port 8100
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app.agent.documents import build_doc_text
from app.agent.extractor import extract_facts
from app.agent.grounding import ground
from app.core.config import Settings
from app.extraction.base import ExtractionLimits
from app.extraction.service import ExtractionService
from app.validation.factory import default_llm, run_status_map, status_map
from app.validation.pipeline import CaseProcessor, OutputCache
from app.validation.rules_store import get_rules

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
log = logging.getLogger("local_demo")

# Upload slots -> the document category the engine expects, and the allowed file types.
SLOTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "case_profile": ("caseProfile", (".pdf",)),
    "sold_quote": ("soldQuote", (".pdf",)),
    "census": ("employeeCensus", (".xlsx", ".csv")),
    "supporting": ("supportingGuidance", (".pdf", ".docx", ".xlsx")),
}
MAX_SUPPORTING = 5
DEMO_PRODUCT = "VISION"
_PDF_MAGIC = b"%PDF-"


# ---------------------------------------------------------------------------- stand-ins


class _Col(SimpleNamespace):
    """The two column descriptors the engine asks the repository for (product, case name)."""


class MemoryCaseRepository:
    """The read methods CaseProcessor uses in dry-run mode, answered from the upload only."""

    def __init__(self, case_id: str, case_name: str, documents: list[dict[str, Any]]):
        self._row = {"CaseId": case_id, "CaseName": case_name, "Product": DEMO_PRODUCT}
        self._docs = documents

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        return dict(self._row) if case_id == self._row["CaseId"] else None

    def list_case_documents(self, case_id: str, limit: int) -> list[dict[str, Any]]:
        return [dict(d) for d in self._docs[:limit]] if case_id == self._row["CaseId"] else []

    def case_product_column(self) -> _Col:
        return _Col(name="Product")

    def case_name_column(self) -> _Col:
        return _Col(name="CaseName")


class MemoryBlobs:
    """Read-only store of the uploaded bytes. Any write raises."""

    def __init__(self, files: dict[str, tuple[bytes, str]]):
        self._files = files

    def get_properties(self, name: str):
        data, ctype = self._files[name]
        return SimpleNamespace(size=len(data), content_type=ctype)

    def download_bytes(self, name: str):
        data, ctype = self._files[name]
        return data, SimpleNamespace(size=len(data), content_type=ctype)

    def upload_json(self, name: str, data: bytes) -> None:
        raise RuntimeError("local demo: Blob writes are disabled")


class RecordingExtraction:
    """The real ExtractionService; keeps each result so the page can show what was extracted."""

    def __init__(self, inner: ExtractionService):
        self._inner, self.docs = inner, {}

    def extract(self, data: bytes, file_name: str, **kw):
        doc = self._inner.extract(data, file_name, **kw)
        self.docs[kw.get("blob_name") or file_name] = doc
        return doc


# ---------------------------------------------------------------------------- app state

settings = Settings(_env_file=ROOT / ".env")
MAX_BYTES = settings.max_document_mb * 1024 * 1024
LLM = default_llm(settings)
STORE = get_rules()
EXTRACTION = ExtractionService(
    ExtractionLimits(
        max_pdf_pages=settings.extraction_max_pdf_pages,
        max_sheet_cells=settings.extraction_max_sheet_cells,
    )
)
WRITER = SimpleNamespace(statuses=status_map(settings), run_statuses=run_status_map(settings))
_BUSY = threading.Semaphore(2)  # at most two validations at once

app = FastAPI(title="Document validation - local demo", docs_url=None, redoc_url=None)
# The page is normally served from this server (same origin). "null" allows opening the HTML file
# straight from disk; only local origins are accepted.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["null", "http://127.0.0.1:8100", "http://localhost:8100"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@app.get("/")
def page() -> FileResponse:
    return FileResponse(HERE / "document_validation_demo.html", media_type="text/html")


@app.get("/api/config")
def config() -> dict[str, Any]:
    """What the page needs to check uploads. No secrets."""
    return {
        "ai_enabled": LLM is not None,
        "model": settings.model_name if LLM is not None else None,
        "max_file_mb": settings.max_document_mb,
        "product": DEMO_PRODUCT,
        "slots": {k: {"category": c, "types": list(t)} for k, (c, t) in SLOTS.items()},
    }


def _summary(doc) -> dict[str, Any]:
    c = doc.content
    out: dict[str, Any] = {
        "status": str(getattr(doc.extraction_status, "value", doc.extraction_status)),
        "format": c.format if c else None,
        "errors": [e.message for e in (doc.errors or [])],
    }
    if c is not None:
        out["blocks"] = len(c.blocks or [])
        out["tables"] = len(c.tables or [])
        out["sheets"] = [getattr(s, "name", str(s)) for s in (c.sheets or [])]
        pages = [u for u in (c.units or []) if u.kind == "page"]
        out["pages"] = len(pages) or None
    return out


async def _read(slot: str, up: UploadFile) -> tuple[str, bytes]:
    name = PurePosixPath(up.filename or "").name
    ext = PurePosixPath(name.lower()).suffix
    allowed = SLOTS[slot][1]
    if ext not in allowed:
        raise HTTPException(
            415,
            f"{name or 'file'}: type {ext or '(none)'} is not allowed here; "
            f"use {', '.join(allowed)}",
        )
    data = await up.read(MAX_BYTES + 1)
    if not data:
        raise HTTPException(400, f"{name}: the file is empty")
    if len(data) > MAX_BYTES:
        raise HTTPException(413, f"{name}: larger than {settings.max_document_mb} MB")
    if ext == ".pdf" and not data.startswith(_PDF_MAGIC):
        raise HTTPException(415, f"{name}: not a PDF file (content does not start with %PDF-)")
    return name, data


@app.post("/api/validate")
async def validate(
    case_profile: Annotated[UploadFile, File()],
    sold_quote: Annotated[UploadFile | None, File()] = None,
    census: Annotated[UploadFile | None, File()] = None,
    supporting: Annotated[list[UploadFile] | None, File()] = None,
    case_name: Annotated[str, Form()] = "",
) -> JSONResponse:
    uploads: list[tuple[str, UploadFile]] = [("case_profile", case_profile)]
    if sold_quote is not None and sold_quote.filename:
        uploads.append(("sold_quote", sold_quote))
    if census is not None and census.filename:
        uploads.append(("census", census))
    extra = [u for u in (supporting or []) if u.filename]
    if len(extra) > MAX_SUPPORTING:
        raise HTTPException(400, f"at most {MAX_SUPPORTING} supporting documents")
    uploads += [("supporting", u) for u in extra]

    case_id = f"demo-{uuid.uuid4().hex[:12]}"
    blobs: dict[str, tuple[bytes, str]] = {}
    docs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for slot, up in uploads:
        name, data = await _read(slot, up)
        category = SLOTS[slot][0]
        doc_id = uuid.uuid4().hex
        blob = f"{case_id}/{category}/{doc_id}{PurePosixPath(name.lower()).suffix}"
        blobs[blob] = (data, up.content_type or "application/octet-stream")
        docs.append({"document_id": doc_id, "document_type": category, "blob_name": blob})
        files.append({"file_name": name, "category": category, "size": len(data), "blob": blob})

    if not _BUSY.acquire(blocking=False):
        raise HTTPException(429, "the demo is already validating two uploads; try again shortly")
    try:
        result = await _run_in_thread(case_id, case_name.strip()[:200] or None, docs, blobs, files)
    finally:
        _BUSY.release()
    return JSONResponse(result)


async def _run_in_thread(case_id, case_name, docs, blobs, files) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(_process, case_id, case_name, docs, blobs, files)


def _process(case_id, case_name, docs, blobs, files) -> dict[str, Any]:
    recorder = RecordingExtraction(EXTRACTION)
    proc = CaseProcessor(
        repo=MemoryCaseRepository(case_id, case_name, docs),  # type: ignore[arg-type]
        blobs=MemoryBlobs(blobs),  # type: ignore[arg-type]
        extraction=recorder,  # type: ignore[arg-type]
        store=STORE,
        writer=WRITER,  # type: ignore[arg-type]
        llm=LLM,
        write=False,
        save_output_blob=False,
        max_document_bytes=MAX_BYTES,
        products=settings.products,
        cache=OutputCache(4),
    )
    run = proc.process(case_id)
    output = run.output.model_dump(mode="json")

    # The engine stops before extracting when a required document is missing. Extract the files
    # anyway (Python only) so the page can show what each file contains.
    for f in files:
        doc = recorder.docs.get(f["blob"])
        if doc is None:
            data, ctype = blobs[f["blob"]]
            doc = recorder.extract(
                data, f["file_name"], document_type=f["category"], blob_name=f["blob"],
                content_type=ctype,
            )  # fmt: skip
        f["extraction"] = _summary(doc)

    missing = _missing(files, output)
    partial = None
    if output["status"] == "FAILED" and missing and LLM is not None:
        partial = _partial(files, blobs, recorder)
    mode = (
        "FULL" if output["status"] == "COMPLETED" else ("PARTIAL" if partial else output["status"])
    )
    # Show the uploaded file names instead of the internal upload ids (e.g. in "source").
    output = _with_file_names(output, files)
    for f in files:
        f.pop("blob", None)
    return {
        "mode": mode,
        "status": output["status"],
        "files": files,
        "missing_documents": missing,
        "output": output,
        "partial": partial,
        "error": run.detail,
        "notes": [
            "Local demo: nothing is read from or written to Azure SQL or Azure Blob.",
            f"Product is set to {DEMO_PRODUCT} for the demo.",
        ],
    }


def _with_file_names(output: dict[str, Any], files: list[dict[str, Any]]) -> dict[str, Any]:
    text = json.dumps(output)
    for f in files:
        internal = PurePosixPath(f["blob"]).name
        text = text.replace(json.dumps(internal)[1:-1], json.dumps(f["file_name"])[1:-1])
    return json.loads(text)


def _missing(files: list[dict[str, Any]], output: dict[str, Any]) -> list[str]:
    have = {f["category"] for f in files}
    need = []
    if "soldQuote" not in have:
        need.append("Sold Quote (PDF): required by pre-check PRE-03")
    prefill_seen = any(
        {"Phoenix_CPs", "Phoenix_VISBEN"} & set(f.get("extraction", {}).get("sheets") or [])
        for f in files
    )
    pre06 = any(p["rule_id"] == "PRE-06" and p["result"] == "FAIL" for p in output["prechecks"])
    if not prefill_seen or pre06:
        need.append(
            "Phoenix/Zeus pre-fill workbook (XLSX with Phoenix_CPs, Phoenix_VISBEN, Zeus_Current "
            "sheets) as Supporting Guidance: required by PRE-06; the rules compare against it"
        )
    return need


def _partial(files, blobs, recorder) -> dict[str, Any]:
    """Facts from the given PDFs: the engine's model call and grounding, but no rules."""
    texts = []
    for f in files:
        if f["category"] not in ("caseProfile", "soldQuote", "supportingGuidance"):
            continue
        doc = recorder.docs[f["blob"]]
        if doc.content is None or doc.content.format.upper() == "XLSX":
            continue
        texts.append(build_doc_text(len(texts) + 1, doc, blobs[f["blob"]][0]))
    if not texts:
        return {"error": "No readable PDF or Word text to extract facts from."}
    res = extract_facts(LLM, texts)
    if res.facts is None:
        return {"error": res.error or "The model returned no usable facts.", "model": res.model}
    g = ground(res.facts, texts)
    return {
        "label": "PARTIAL: facts extracted from the uploaded files only. "
        "No business rules were run "
        "and no outcome is given, because required documents are missing.",
        "model": res.model,
        "input_tokens": res.input_tokens,
        "output_tokens": res.output_tokens,
        "documents": [{"document_id": t.document_id, "file_name": t.file_name} for t in texts],
        "source_facts": g.facts.model_dump(mode="json"),
        "rejected": g.rejected,
        "cleared": g.cleared,
    }
