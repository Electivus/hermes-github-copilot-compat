"""Chat Completions through the transport: every catalog model that advertises /chat/completions."""

from __future__ import annotations

import json

import openai
import pytest
from catalogs import sample_catalog
from fake_copilot import FAKE_TOKEN_BEARER


def chunk(delta, finish=None, **extra):
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        **extra,
    }


def stream_text(client, model="claude-haiku-5.5", **kwargs):
    stream = client.chat.completions.create(model=model, messages=[{"role": "user", "content": "hi"}], stream=True, **kwargs)
    return "".join(c.choices[0].delta.content or "" for c in stream if c.choices)


def test_a_chat_request_streams_the_answer_with_the_exchanged_token(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"role": "assistant", "content": "Hel"}), chunk({"content": "lo"}), chunk({}, "stop")]

    assert stream_text(h.client) == "Hello"

    sent = fake.requests("POST", "/chat/completions")[0]
    assert sent.headers["authorization"] == f"Bearer {FAKE_TOKEN_BEARER}"
    assert sent.headers["copilot-integration-id"] == "vscode-chat"
    assert sent.body["stream"] is True


def test_the_catalog_is_read_before_the_first_request_and_with_the_exchanged_token(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]

    stream_text(h.client)

    models = fake.requests("GET", "/models")
    assert len(models) == 1
    assert models[0].headers["authorization"] == f"Bearer {FAKE_TOKEN_BEARER}"
    assert models[0].headers["x-github-api-version"] == "2026-06-01"


def test_a_long_entry_is_sent_under_the_copilot_model_id(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]

    stream_text(h.client, model="claude-haiku-5.5-long")

    assert fake.requests("POST", "/chat/completions")[0].body["model"] == "claude-haiku-5.5"


def test_a_declared_reasoning_effort_is_sent(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]

    stream_text(h.client, reasoning_effort="max")

    assert fake.requests("POST", "/chat/completions")[0].body["reasoning_effort"] == "max"


def test_an_undeclared_reasoning_effort_is_dropped_not_rounded(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]

    stream_text(h.client, model="gemini-3.8-flash", reasoning_effort="xhigh")

    body = fake.requests("POST", "/chat/completions")[0].body
    assert "reasoning_effort" not in body
    assert body["model"] == "gemini-3.8-flash"


def test_tool_calls_stream_through(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [
        chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "weather", "arguments": ""}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"city":'}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"Recife"}'}}]}),
        chunk({}, "tool_calls"),
    ]
    tools = [{"type": "function", "function": {"name": "weather", "parameters": {"type": "object", "properties": {}}}}]

    stream = h.client.chat.completions.create(model="claude-haiku-5.5", messages=[{"role": "user", "content": "?"}], tools=tools, stream=True)
    calls: dict[int, dict[str, str]] = {}
    for part in stream:
        for call in part.choices[0].delta.tool_calls or []:
            slot = calls.setdefault(call.index, {"name": "", "arguments": ""})
            slot["name"] += call.function.name or ""
            slot["arguments"] += call.function.arguments or ""

    assert calls == {0: {"name": "weather", "arguments": '{"city":"Recife"}'}}
    assert fake.requests("POST", "/chat/completions")[0].body["tools"] == tools


def test_a_request_that_does_not_stream_gets_its_json_answer(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_reply = {
        "id": "c", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}],
    }

    reply = h.client.chat.completions.create(model="claude-haiku-5.5", messages=[{"role": "user", "content": "hi"}])

    assert reply.choices[0].message.content == "Hi"


def test_a_server_error_reaches_the_caller_with_its_status_and_message(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_status = 400
    fake.scenario.chat_error = {"error": {"message": "reasoning_effort is not supported", "code": "invalid_request"}}

    with pytest.raises(openai.BadRequestError) as error:
        stream_text(h.client)

    assert "reasoning_effort is not supported" in str(error.value)


def test_a_rate_limit_keeps_its_status(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_status = 429
    fake.scenario.chat_error = {"error": {"message": "slow down", "code": "rate_limited"}}

    with pytest.raises(openai.RateLimitError):
        stream_text(h.client)


def test_an_expired_token_is_exchanged_again_once_and_the_request_retried(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_unauthorized_once = True
    fake.scenario.chat_chunks = [chunk({"content": "ok"}, "stop")]

    assert stream_text(h.client) == "ok"

    assert len(fake.requests("POST", "/chat/completions")) == 2
    assert len(fake.requests("GET", "/copilot_internal/v2/token")) == 2


def test_a_websocket_model_is_refused_on_chat_completions_without_a_request(harness, fake):
    h = harness(sample_catalog())

    with pytest.raises(openai.BadRequestError) as error:
        stream_text(h.client, model="gpt-6-luna-ws")

    assert "Responses WebSocket" in str(error.value)
    assert fake.requests("POST", "/chat/completions") == []


def test_other_requests_pass_through_signed(harness, fake):
    h = harness(sample_catalog())

    h.http.get(f"{fake.base_url}/models")

    assert fake.requests("GET", "/models")[-1].headers["authorization"] == f"Bearer {FAKE_TOKEN_BEARER}"


def test_a_chat_request_never_carries_the_github_token(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]

    stream_text(h.client)

    for seen in fake.seen:
        if seen.path != "/copilot_internal/v2/token":
            assert "gho_" not in json.dumps(seen.headers)
