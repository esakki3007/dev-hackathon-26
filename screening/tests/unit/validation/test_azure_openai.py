"""AzureOpenAILLM with a FAKE OpenAI client (no network): message conversion, response shape,
the absence of any fallback, and the settings it needs."""

import json
from types import SimpleNamespace

import pytest

from app.agent.client import AzureOpenAILLM, chat_messages
from app.agent.extractor import extract_facts
from app.core.config import Settings
from tests.unit.validation.test_agent import doc
from tests.unit.validation.test_pipeline import good_payload

AZ = dict(
    AI_ENABLED=True,
    AI_PROVIDER="azure_openai",
    AZURE_OPENAI_ENDPOINT="https://example.invalid",
    AZURE_OPENAI_API_KEY="az-secret-1",
    AZURE_OPENAI_EXTRACTION_DEPLOYMENT="my-gpt-54",
)


def settings(**kw):
    return Settings(**{**AZ, **kw})


def response(text, finish="stop", model="gpt-5.4-2026"):
    msg = SimpleNamespace(content=text)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason=finish)],
        usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7),
        model=model,
    )


class FakeClient:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class Http400(Exception):
    status_code = 400


def test_settings_require_endpoint_key_and_deployment():
    with pytest.raises(ValueError, match="AZURE_OPENAI_API_KEY"):
        Settings(**{**AZ, "AZURE_OPENAI_API_KEY": ""})
    s = settings()
    assert s.llm_mode == "azure_openai" and s.model_name == "my-gpt-54"
    assert "az-secret-1" in s.secret_values()  # masked in logs


def test_blocks_become_chat_parts_and_replayed_answers_become_text():
    msgs = chat_messages(
        "SYS",
        [
            {"role": "user", "content": [
                {"type": "text", "text": "docs"},
                {"type": "image", "source": {"media_type": "image/png", "data": "QUJD"}},
            ]},
            {"role": "assistant", "content": [{"type": "text", "text": "{}"}]},
            {"role": "user", "content": "fix it"},
        ],
    )  # fmt: skip
    assert msgs[0] == {"role": "system", "content": "SYS"}
    assert msgs[1]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,QUJD"},
    }
    assert msgs[2] == {"role": "assistant", "content": "{}"}
    assert msgs[3] == {"role": "user", "content": "fix it"}


def test_answer_has_the_shape_the_extractor_reads():
    client = FakeClient([response('{"a": 1}')])
    llm = AzureOpenAILLM(settings(), client=client)
    out = llm.complete(system="S", messages=[{"role": "user", "content": "x"}], schema={})
    assert out["content"] == [{"type": "text", "text": '{"a": 1}'}]
    assert out["usage"] == {"input_tokens": 11, "output_tokens": 7, "cached_tokens": 0}
    assert out["model"] == "gpt-5.4-2026" and out["stop_reason"] == "stop"
    call = client.calls[0]
    assert call["model"] == "my-gpt-54" and call["response_format"]["type"] == "json_schema"
    assert "temperature" not in call and call["max_completion_tokens"] > 0


@pytest.mark.parametrize(
    ("finish", "stop"), [("length", "max_tokens"), ("content_filter", "refusal")]
)
def test_finish_reasons_map_to_extractor_stop_reasons(finish, stop):
    llm = AzureOpenAILLM(settings(), client=FakeClient([response("", finish=finish)]))
    assert llm.complete(system="S", messages=[], schema={})["stop_reason"] == stop


def test_a_rejected_schema_is_an_error_not_a_silent_fallback():
    client = FakeClient([Http400("unsupported")])
    llm = AzureOpenAILLM(settings(), client=client)
    with pytest.raises(Http400):
        llm.complete(system="S", messages=[], schema={"type": "object"})
    assert len(client.calls) == 1  # no second attempt in another mode


def test_other_errors_are_not_swallowed():
    llm = AzureOpenAILLM(settings(), client=FakeClient([RuntimeError("down")]))
    with pytest.raises(RuntimeError):
        llm.complete(system="S", messages=[], schema={})


def test_extractor_runs_unchanged_on_the_azure_answer():
    llm = AzureOpenAILLM(settings(), client=FakeClient([response(json.dumps(good_payload()))]))
    res = extract_facts(llm, [doc()])
    assert res.error is None and res.facts is not None and res.model == "gpt-5.4-2026"


def test_v1_endpoint_ignores_api_version_and_dated_version_uses_azure_client():
    import openai

    v1 = AzureOpenAILLM(
        settings(
            AZURE_OPENAI_ENDPOINT="https://x.openai.azure.com/openai/v1/",
            AZURE_OPENAI_API_VERSION="2026-03-05",
        )
    )
    assert type(v1._client) is openai.OpenAI
    assert str(v1._client.base_url) == "https://x.openai.azure.com/openai/v1/"
    dated = AzureOpenAILLM(settings(AZURE_OPENAI_API_VERSION="2025-04-01-preview"))
    assert isinstance(dated._client, openai.AzureOpenAI)
