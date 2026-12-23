"""The model call: one small wrapper over the official Anthropic SDK.

The repo already used the Anthropic SDK, so it is reused (spec section 3 allows reusing an
existing LLM client instead of Azure OpenAI). Settings for claude-opus-5-5: adaptive thinking
(cannot be switched off on this model), effort set explicitly, structured output bound to the
SourceFacts JSON schema, no temperature (rejected by this model), SDK retries from settings, and
the server-side refusal fallback when enabled.

The call is streamed and the SDK assembles the final message. LLM_TIMEOUT_SECONDS is therefore
the longest wait for the next piece of the answer, not a cap on a long but healthy answer.
Automatic prompt caching is on, so the one retry after invalid output reads the documents from
the cache instead of paying for them again."""

from __future__ import annotations

from typing import Any, Protocol

from app.core.config import Settings

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLM(Protocol):
    model: str

    def complete(self, *, system: str, messages: list[dict], schema: dict[str, Any]) -> Any: ...


class AnthropicLLM:
    def __init__(self, s: Settings):
        import anthropic  # noqa: PLC0415

        if s.ai_api_key is None:  # Settings already refuses AI_ENABLED without a key
            raise ValueError("AI_API_KEY is not set")
        self._client = anthropic.Anthropic(
            api_key=s.ai_api_key.get_secret_value(),
            timeout=float(s.llm_timeout_seconds),
            max_retries=s.llm_max_retries,
        )
        self.model = s.ai_model
        self._effort = s.ai_effort
        self._max_tokens = s.ai_max_tokens
        self._fallbacks = s.ai_server_fallbacks

    def complete(self, *, system: str, messages: list[dict], schema: dict[str, Any]) -> Any:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "system": system,
            "cache_control": {"type": "ephemeral"},  # caches system + documents for the retry
            "thinking": {"type": "adaptive"},
            "output_config": {
                "effort": self._effort,
                "format": {"type": "json_schema", "schema": schema},
            },
            "messages": messages,
        }
        if self._fallbacks:
            stream = self._client.beta.messages.stream(
                betas=[FALLBACK_BETA], fallbacks="default", **kwargs
            )
        else:
            stream = self._client.messages.stream(**kwargs)
        with stream as s:
            return s.get_final_message()


# Chat-completions finish reasons mapped to the stop reasons the extractor understands.
_FINISH = {"length": "max_tokens", "content_filter": "refusal"}


def _chat_content(content: Any) -> Any:
    """Anthropic-style blocks (text, base64 image) to chat-completions content parts."""
    if isinstance(content, str):
        return content
    parts: list[dict[str, Any]] = []
    for b in content:
        if b.get("type") == "text":
            parts.append({"type": "text", "text": b["text"]})
        elif b.get("type") == "image":
            src = b["source"]
            url = f"data:{src['media_type']};base64,{src['data']}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def chat_messages(system: str, messages: list[dict]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        if m["role"] == "assistant" and not isinstance(content, str):  # replayed answer: text only
            content = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        else:
            content = _chat_content(content)
        out.append({"role": m["role"], "content": content})
    return out


class AzureOpenAILLM:
    """An Azure AI Foundry / Azure OpenAI chat deployment (e.g. GPT-5.4) behind the same LLM
    protocol. The answer is returned in the shape the extractor reads (model, usage,
    stop_reason, text content blocks), so extraction, Pydantic validation, grounding and the one
    retry are unchanged. Structured output uses the SourceFacts JSON schema in strict mode, so
    the reply always parses; Pydantic still validates it."""

    def __init__(self, s: Settings, client: Any = None):
        if not (s.azure_openai_endpoint and s.azure_openai_api_key and s.azure_openai_deployment):
            raise ValueError("Azure OpenAI endpoint, key and deployment are required")
        self.model = s.azure_openai_deployment
        self._max_tokens = s.ai_max_tokens
        if client is not None:
            self._client = client
            return
        import openai  # noqa: PLC0415

        key = s.azure_openai_api_key.get_secret_value()
        common = {"timeout": float(s.llm_timeout_seconds), "max_retries": s.llm_max_retries}
        endpoint = s.azure_openai_endpoint.rstrip("/")
        # An endpoint that already names the v1 API (".../openai/v1") never takes an api-version.
        if s.azure_openai_api_version and not endpoint.endswith("/openai/v1"):
            self._client = openai.AzureOpenAI(
                azure_endpoint=endpoint,
                api_key=key,
                api_version=s.azure_openai_api_version,
                **common,
            )
        else:  # Foundry v1 API: no api-version needed
            base = endpoint if endpoint.endswith("/openai/v1") else f"{endpoint}/openai/v1"
            self._client = openai.OpenAI(base_url=f"{base}/", api_key=key, **common)

    def complete(self, *, system: str, messages: list[dict], schema: dict[str, Any]) -> Any:
        resp = self._client.chat.completions.create(
            model=self.model,
            messages=chat_messages(system, messages),
            response_format={
                "type": "json_schema",
                # strict: the reply always matches the schema, so no second call for bad JSON
                "json_schema": {"name": "SourceFacts", "schema": schema, "strict": True},
            },
            max_completion_tokens=self._max_tokens,
        )
        choice = resp.choices[0]
        usage = getattr(resp, "usage", None)
        return {
            "model": getattr(resp, "model", None) or self.model,
            "usage": {
                "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
                "cached_tokens": getattr(
                    getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0
                )
                or 0,
            },
            "stop_reason": _FINISH.get(choice.finish_reason, choice.finish_reason),
            "content": [{"type": "text", "text": choice.message.content or ""}],
        }
