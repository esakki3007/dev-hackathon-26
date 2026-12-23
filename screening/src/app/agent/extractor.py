"""One structured-output call per case: documents in, SourceFacts out (spec section 8).

If the output does not parse or validate, one retry is made with the validation error
appended; after that the extraction FAILS. A refusal, a truncated answer, a timeout or any API
error also FAILS: the caller decides what that means for the case. Document text is never
logged at INFO level; token usage is."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import anthropic
from pydantic import ValidationError

from app.agent.client import LLM
from app.agent.documents import DocText, wrap
from app.agent.prompts import PROMPT_VERSION, RETRY_TEMPLATE, SYSTEM_PROMPT, user_prompt
from app.agent.schema import SourceFacts

log = logging.getLogger(__name__)
SCHEMA = anthropic.transform_schema(SourceFacts)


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


def extract_facts(llm: LLM, docs: list[DocText]) -> ExtractionResult:
    out = ExtractionResult(facts=None, path=_path(docs), model=llm.model)
    messages: list[dict[str, Any]] = [{"role": "user", "content": _content(docs)}]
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
            "extraction call %s: model=%s path=%s input_tokens=%s output_tokens=%s",
            attempt, out.model, out.path, out.input_tokens, out.output_tokens,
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
