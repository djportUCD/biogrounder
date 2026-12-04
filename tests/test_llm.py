"""Any LLM as the server-side brain: provider settings, keys, and the OpenAI-compatible adapter
(structured output, fallbacks for servers that do not support it, validation and one retry)."""

from __future__ import annotations

import asyncio
import json
import os

import pytest
from httpx import Response

from description_to_ontology_plus_mcp import brain as brain_mod
from description_to_ontology_plus_mcp import credentials
from description_to_ontology_plus_mcp.brain import (
    AnthropicBrain,
    BrainError,
    OpenAICompatibleBrain,
    _json_from,
    make_brain,
)
from description_to_ontology_plus_mcp.config import Settings
from description_to_ontology_plus_mcp.pipeline import BrainUnavailable, Engine

from .test_core import CHOICE, READING

PROVIDER_KEYS = [p.key_env for p in brain_mod.PROVIDERS.values() if p.key_env]


@pytest.fixture
def env_keys_only(monkeypatch):
    """Keys come only from environment variables here, never from this computer's credential store."""
    for env in PROVIDER_KEYS:
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(
        credentials,
        "get_key",
        lambda source_id, env=None: (
            (os.environ.get(env), "environment") if env and os.environ.get(env) else (None, None)
        ),
    )


def settings_for(monkeypatch, brain: str, **env) -> Settings:
    monkeypatch.setenv("DESCRIPTION_TO_ONTOLOGY_BRAIN", brain)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings()


def test_providers_are_chosen_by_setting(knowledge_dir, env_keys_only, monkeypatch):
    assert make_brain(settings_for(monkeypatch, "client")) is None
    b = make_brain(settings_for(monkeypatch, "anthropic"))
    assert isinstance(b, AnthropicBrain) and b.model == "claude-opus-5-5"
    b = make_brain(settings_for(monkeypatch, "ollama"))
    assert isinstance(b, OpenAICompatibleBrain) and b.base == "http://localhost:11434/v1" and not b.model
    assert "Authorization" not in b.client.headers  # local: no key
    with pytest.raises(BrainError, match="keys set openai"):
        make_brain(settings_for(monkeypatch, "openai", DESCRIPTION_TO_ONTOLOGY_MODEL="some-model"))
    b = make_brain(settings_for(monkeypatch, "openai", OPENAI_API_KEY="sk-test"))
    assert b.client.headers["Authorization"] == "Bearer sk-test" and b.base == "https://api.openai.com/v1"
    b = make_brain(settings_for(monkeypatch, "ollama", DESCRIPTION_TO_ONTOLOGY_LLM_URL="http://gpu-box:11434/v1/"))
    assert b.base == "http://gpu-box:11434/v1"
    monkeypatch.delenv("DESCRIPTION_TO_ONTOLOGY_LLM_URL")
    with pytest.raises(BrainError, match="DESCRIPTION_TO_ONTOLOGY_LLM_URL"):
        make_brain(settings_for(monkeypatch, "openai-compatible"))
    with pytest.raises(BrainError, match="Unknown brain"):
        make_brain(settings_for(monkeypatch, "nonsense"))


def test_a_missing_key_is_reported_not_fatal(knowledge_dir, env_keys_only, monkeypatch):
    settings = settings_for(monkeypatch, "gemini")

    async def go():
        engine = Engine(settings)
        status = engine.status()
        try:
            await engine.analyze("Duchenne muscular dystrophy.")
        except BrainUnavailable as exc:
            return status, str(exc)
        finally:
            await engine.aclose()

    status, message = asyncio.run(go())
    assert status["brain"] == "gemini" and "keys set gemini" in status["brain_error"]
    assert "not ready" in message and "aistudio.google.com" in message


def test_json_is_found_in_untidy_replies():
    assert json.loads(_json_from('<think>hmm {not this}</think>\n```json\n{"a": 1}\n```')) == {"a": 1}
    assert json.loads(_json_from('Sure! Here it is: {"a": {"b": 2}} Hope that helps.')) == {"a": {"b": 2}}


class LocalServer:
    """An OpenAI-compatible server like a small local one: no JSON-schema support, chatty replies."""

    def __init__(self, answers: list[str]):
        self.answers = list(answers)
        self.bodies: list[dict] = []

    def models(self, request):
        return Response(200, json={"object": "list", "data": [{"id": "llama-test", "object": "model"}]})

    def chat(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        if (body.get("response_format") or {}).get("type") == "json_schema":
            return Response(400, json={"error": {"message": "response_format json_schema is not supported"}})
        content = self.answers.pop(0)
        return Response(
            200,
            json={
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}]
            },
        )


def test_analyze_end_to_end_with_a_local_model(knowledge_dir, fake_services, env_keys_only, monkeypatch):
    wrong = json.dumps({"notes": "forgot the decisions"})
    server = LocalServer(
        [
            "<think>Let me read it.</think>\n```json\n" + json.dumps(READING) + "\n```",
            wrong,  # does not match the schema: sent back once to fix
            json.dumps(CHOICE),
        ]
    )
    fake_services.get("http://localhost:11434/v1/models").mock(side_effect=server.models)
    fake_services.post("http://localhost:11434/v1/chat/completions").mock(side_effect=server.chat)
    settings = settings_for(monkeypatch, "ollama")

    async def go():
        engine = Engine(settings)
        res = await engine.analyze("Loss of dystrophin at the sarcolemma causes Duchenne muscular dystrophy.")
        status = engine.status()
        await engine.aclose()
        return res, status

    res, status = asyncio.run(go())
    by = {a.mention: a for a in res.annotations}
    assert by["Duchenne muscular dystrophy"].curie == "MONDO:0010679"
    assert by["sarcolemma"].curie is None  # the invented ID is still dropped, whatever the model
    assert res.brain == "ollama:llama-test" and status["model"] == "llama-test"  # the loaded model was picked
    first, *rest = server.bodies
    assert first["response_format"]["type"] == "json_schema"
    assert all(b["response_format"] == {"type": "json_object"} for b in rest)  # remembered after one refusal
    assert "JSON Schema" in rest[0]["messages"][0]["content"]
    assert "duchenne-dystrophin" in rest[0]["messages"][1]["content"]  # the worked example was shown
    retry = rest[-1]["messages"]
    assert retry[-2]["content"] == wrong and "did not match the schema" in retry[-1]["content"]
