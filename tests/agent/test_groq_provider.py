import json

import httpx
import pytest
from groq import Groq

from backend.agent.models import AgentContext
from backend.agent.provider import DecisionError, DecisionProvider, ErrorKind
from backend.agent.providers.groq_provider import GroqProvider
from backend.engine.session import GameSession
from backend.engine.world import load_world


@pytest.fixture
def session():
    return GameSession(load_world())


def completion(content='{"action":{"type":"inspect","target":[3,6]},"explanation":"Check the floor."}',
               *, finish_reason="stop", refusal=None):
    return {
        "id": "chatcmpl-mock", "object": "chat.completion", "created": 0,
        "model": "openai/gpt-oss-20b",
        "choices": [{
            "index": 0, "finish_reason": finish_reason,
            "message": {"role": "assistant", "content": content, "refusal": refusal},
        }],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


def make_client(handler):
    return Groq(
        api_key="test-only-key", max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


@pytest.mark.parametrize("mode", ["strict", "json_object"])
def test_groq_request_format_metadata_and_isolation(session, mode):
    calls = []

    def handle(request):
        assert request.url.path == "/openai/v1/chat/completions"
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=completion())

    before = session.observation()
    with make_client(handle) as client:
        provider: DecisionProvider = GroqProvider(
            client, model="openai/gpt-oss-20b", max_output_tokens=500, response_mode=mode,
        )
        decision = provider.generate_decision(AgentContext(objective="Scout.", observation=before))

    request, = calls
    assert request["model"] == "openai/gpt-oss-20b"
    assert request["max_completion_tokens"] == 500 and request["n"] == 1
    assert "tools" not in request
    assert [message["role"] for message in request["messages"]] == ["system", "user"]
    assert json.loads(request["messages"][1]["content"])["objective"] == "Scout."
    result_format = request["response_format"]
    if mode == "strict":
        assert result_format["type"] == "json_schema"
        assert result_format["json_schema"]["strict"] is True
        schema = result_format["json_schema"]["schema"]
        assert set(schema["required"]) == {"action", "explanation"}
        assert schema["additionalProperties"] is False
        assert len(schema["properties"]["action"]["anyOf"]) == 5
        for definition in (entry for entry in schema["$defs"].values() if entry["type"] == "object"):
            assert definition["additionalProperties"] is False
            assert set(definition["required"]) == set(definition["properties"])
    else:
        assert result_format == {"type": "json_object"}
    assert decision.action.model_dump(mode="json") == {"type": "inspect", "target": [3, 6]}
    assert decision.provider == "groq" and decision.model == "openai/gpt-oss-20b"
    assert decision.usage.total_tokens == 120
    assert decision.latency_ms >= 0
    assert session.observation() == before
    assert session.history() == ()


@pytest.mark.parametrize(("status", "body", "kind"), [
    (None, None, ErrorKind.TIMEOUT),
    (429, {"error": {"message": "private diagnostic"}}, ErrorKind.RATE_LIMIT),
    (500, {"error": {"message": "private diagnostic"}}, ErrorKind.SERVICE),
    (404, {"error": {"message": "private diagnostic"}}, ErrorKind.CONFIGURATION),
    (400, {"error": {"code": "json_validate_failed"}}, ErrorKind.SCHEMA_VALIDATION),
    (200, {"unexpected": "payload"}, ErrorKind.SERVICE),
    (200, completion() | {"choices": []}, ErrorKind.EMPTY_RESPONSE),
    (200, completion(None), ErrorKind.EMPTY_RESPONSE),
    (200, completion(None, finish_reason="content_filter"), ErrorKind.EMPTY_RESPONSE),
    (200, completion(None, refusal="private diagnostic"), ErrorKind.EMPTY_RESPONSE),
    (200, completion(finish_reason="length"), ErrorKind.SCHEMA_VALIDATION),
    (200, completion("bad JSON"), ErrorKind.MALFORMED_JSON),
    (200, completion('{"action":[],"explanation":"Try two actions."}'), ErrorKind.SCHEMA_VALIDATION),
    (200, completion() | {"choices": completion()["choices"] * 2}, ErrorKind.SCHEMA_VALIDATION),
])
def test_groq_failures_are_categorized_and_never_retried(session, status, body, kind):
    calls = []

    def handle(request):
        calls.append(request)
        if status is None:
            raise httpx.ReadTimeout("private diagnostic", request=request)
        return httpx.Response(status, json=body)

    before = session.observation()
    with make_client(handle) as client:
        provider = GroqProvider(client, model="openai/gpt-oss-20b", max_output_tokens=500, response_mode="strict")
        with pytest.raises(DecisionError) as caught:
            provider.generate_decision(AgentContext(objective="Scout.", observation=before))
    assert caught.value.kind == kind
    assert "private diagnostic" not in str(caught.value)
    assert len(calls) == 1
    assert session.observation() == before
    assert session.history() == ()
