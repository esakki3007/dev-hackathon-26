"""One structured-output call per case: documents in, SourceFacts out (spec section 8).

If the output does not parse or validate, one retry is made with the validation error
appended; after that the extraction FAILS. A refusal, a truncated answer, a timeout or any API
error also FAILS: the caller decides what that means for the case. Document text is never
logged at INFO level; token usage is."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Any

import anthropic
from pydantic import ValidationError

from app.agent.client import LLM
from app.agent.documents import DocText, wrap
from app.agent.prompts import PROMPT_VERSION, RETRY_TEMPLATE, SYSTEM_PROMPT, user_prompt
from app.agent.schema import SourceFacts

log = logging.getLogger(__name__)


def _compact(node: Any) -> Any:
    """The schema without its "title" labels: the model does not need them and they cost
    input tokens on every call. Field names under "properties" are kept. A "$ref" keeps no
    sibling keywords: strict structured output rejects them (the MM/DD hint on the OE dates
    is also in system prompt rule 7)."""
    if isinstance(node, dict) and "$ref" in node:
        return {"$ref": node["$ref"]}
    if isinstance(node, dict):
        return {
            k: ({n: _compact(v) for n, v in node[k].items()} if k == "properties" else _compact(v))
            for k, v in node.items()
            if not (k == "title" and isinstance(v, str))
        }
    if isinstance(node, list):
        return [_compact(v) for v in node]
    return node


SCHEMA = _compact(anthropic.transform_schema(SourceFacts))
REUSE_LIMIT = 64  # extraction results kept for unchanged documents (per process)
_reuse: OrderedDict[str, ExtractionResult] = OrderedDict()
_reuse_lock = threading.Lock()


@dataclass
class ExtractionResult:
    facts: SourceFacts | None
    path: str  # text | vision | text+vision
    model: str
    prompt_version: str = PROMPT_VERSION
    input_tokens: int = 0
    output_tokens: int = 0
    attempts: int = 0
    error: str | None = None  # technical code, never document text
    notes: list[str] = field(default_factory=list)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _content(docs: list[DocText]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [{"type": "text", "text": user_prompt(wrap(docs))}]
    for d in docs:
        if d.has_text:
            continue
        for n, png in enumerate(d.images, 1):
            blocks.append({"type": "text", "text": f"{d.document_id} page {n}:"})
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": base64.b64encode(png).decode("ascii"),
                    },
                }
            )
    return blocks


def _path(docs: list[DocText]) -> str:
    text = any(d.has_text for d in docs)
    vision = any(d.images and not d.has_text for d in docs)
    return "text+vision" if text and vision else "vision" if vision else "text"


def _reuse_key(llm: LLM, content: list[dict[str, Any]]) -> str:
    body = json.dumps([llm.model, PROMPT_VERSION, SYSTEM_PROMPT, SCHEMA, content], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def extract_facts(llm: LLM, docs: list[DocText]) -> ExtractionResult:
    """One model call for the documents. The same documents, prompt and model again (for
    example a re-run after a failed pre-check was fixed elsewhere) reuse the earlier answer:
    no tokens, same facts."""
    content = _content(docs)
    key = _reuse_key(llm, content)
    with _reuse_lock:
        hit = _reuse.get(key)
        if hit is not None:
            _reuse.move_to_end(key)
    if hit is not None:
        log.info("extraction reused for unchanged documents: model=%s path=%s", hit.model, hit.path)
        return replace(hit, input_tokens=0, output_tokens=0, attempts=0, notes=["reused"])
    out = _extract(llm, docs, content)
    if out.facts is not None and out.error is None:
        with _reuse_lock:
            _reuse[key] = out
            while len(_reuse) > REUSE_LIMIT:
                _reuse.popitem(last=False)
    return out


def _extract(llm: LLM, docs: list[DocText], content: list[dict[str, Any]]) -> ExtractionResult:
    out = ExtractionResult(facts=None, path=_path(docs), model=llm.model)
    messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
    for attempt in (1, 2):
        out.attempts = attempt
        try:
            resp = llm.complete(system=SYSTEM_PROMPT, messages=messages, schema=SCHEMA)
        except Exception as exc:  # timeouts, connection and API errors: never echo details
            out.error = f"LLM_CALL_FAILED:{type(exc).__name__}"
            log.error("extraction call failed: %s", type(exc).__name__)
            return out
        out.model = str(_get(resp, "model", None) or llm.model)  # a fallback may have answered
        usage = _get(resp, "usage")
        out.input_tokens += int(_get(usage, "input_tokens", 0) or 0)
        out.output_tokens += int(_get(usage, "output_tokens", 0) or 0)
        log.info(
            "extraction call %s: model=%s path=%s input_tokens=%s cached=%s output_tokens=%s",
            attempt, out.model, out.path, out.input_tokens,
            _get(usage, "cached_tokens", 0) or 0, out.output_tokens,
        )  # fmt: skip
        stop = _get(resp, "stop_reason")
        if stop == "refusal":
            out.error = "LLM_REFUSED"
            return out
        if stop == "max_tokens":
            out.error = "LLM_OUTPUT_TRUNCATED"
            return out
        content = list(_get(resp, "content", []) or [])
        text = "".join(_get(b, "text", "") for b in content if _get(b, "type") == "text")
        try:
            out.facts = SourceFacts.model_validate(json.loads(text))
            return out
        except (json.JSONDecodeError, ValidationError) as exc:
            detail = (
                "invalid JSON"
                if isinstance(exc, json.JSONDecodeError)
                else "; ".join(
                    f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:10]
                )
            )
            out.notes.append(f"attempt {attempt}: {detail}")
            # Replay the assistant turn unchanged (thinking blocks included), then ask again.
            messages = [
                *messages,
                {"role": "assistant", "content": [_as_param(b) for b in content]},
                {"role": "user", "content": RETRY_TEMPLATE.format(error=detail)},
            ]
    out.error = "LLM_SCHEMA_INVALID"
    return out


def _as_param(block: Any) -> Any:
    """SDK response blocks back to request params, unchanged in content."""
    if hasattr(block, "model_dump"):
        return block.model_dump(mode="json", exclude_none=True)
    return block
