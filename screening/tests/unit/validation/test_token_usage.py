"""Token savings in the model call: strict schema, compact schema, whitespace, reuse."""

import json

from app.agent import extractor
from app.agent.client import AzureOpenAILLM
from app.agent.documents import DocText, mask_text
from app.agent.extractor import SCHEMA, extract_facts
from app.agent.grounding import quote_in_page
from app.agent.schema import empty_facts


class FakeLLM:
    model = "fake-model"

    def __init__(self, answer=None, stop="end_turn"):
        self.calls = 0
        self.answer = answer or empty_facts().model_dump_json()
        self.stop = stop

    def complete(self, *, system, messages, schema):
        self.calls += 1
        return {
            "model": self.model,
            "usage": {"input_tokens": 100, "output_tokens": 20},
            "stop_reason": self.stop,
            "content": [{"type": "text", "text": self.answer}],
        }


def docs(text="Plan number: 90000100"):
    return [DocText("DOC-001", "CASE_PROFILE", "cp.pdf", pages=[text])]


def test_schema_has_no_title_labels_but_keeps_field_names():
    text = json.dumps(SCHEMA)
    assert '"title":' not in text
    assert "plan_number" in text and "evidence" in text and '"required"' in text


def test_ref_has_no_sibling_keywords_for_strict_mode():
    def refs(node):
        if isinstance(node, dict):
            if "$ref" in node:
                yield node
            for v in node.values():
                yield from refs(v)
        elif isinstance(node, list):
            for v in node:
                yield from refs(v)

    found = list(refs(SCHEMA))
    assert found and all(set(r) == {"$ref"} for r in found)


def test_azure_call_uses_strict_structured_output():
    sent = {}

    class Client:
        class chat:  # noqa: N801
            class completions:  # noqa: N801
                @staticmethod
                def create(**kw):
                    sent.update(kw)

                    class R:
                        model = "m"
                        usage = None
                        choices = [
                            type("C", (), {"finish_reason": "stop",
                                           "message": type("M", (), {"content": "{}"})()})()
                        ]  # fmt: skip

                    return R()

    s = type("S", (), {"azure_openai_endpoint": "https://x", "azure_openai_api_key": 1,
                       "azure_openai_deployment": "d", "ai_max_tokens": 1000})()  # fmt: skip
    AzureOpenAILLM(s, client=Client()).complete(system="s", messages=[], schema=SCHEMA)
    assert sent["response_format"]["json_schema"]["strict"] is True


def test_whitespace_is_collapsed_and_quotes_still_match():
    raw = "Plan   number:\t 90000100   \n\n\n\n  Situs state:  NJ  "
    clean = mask_text(raw)
    assert clean == "Plan number: 90000100\n\nSitus state: NJ"
    assert quote_in_page("Plan number: 90000100", clean)
    assert quote_in_page("Plan   number:  90000100", clean)


def test_same_documents_reuse_the_answer_without_a_call():
    llm = FakeLLM()
    first = extract_facts(llm, docs())
    second = extract_facts(llm, docs())
    assert llm.calls == 1
    assert first.input_tokens == 100 and second.input_tokens == 0 and second.notes == ["reused"]
    assert second.facts == first.facts


def test_changed_documents_call_the_model_again():
    llm = FakeLLM()
    extract_facts(llm, docs("Plan number: 90000100"))
    extract_facts(llm, docs("Plan number: 90000200"))
    assert llm.calls == 2


def test_a_failed_answer_is_not_reused():
    bad = FakeLLM(stop="refusal")
    assert extract_facts(bad, docs()).error == "LLM_REFUSED"
    assert not extractor._reuse
    assert extract_facts(bad, docs()).error == "LLM_REFUSED" and bad.calls == 2
