"""The async twin Hermes' auxiliary tasks use: both transports, from a coroutine."""

from __future__ import annotations

import asyncio
import importlib

import pytest
from catalogs import sample_catalog
from test_chat import chunk
from test_websocket import text_events

client_module = importlib.import_module("copilot_compat.client")


def test_a_chat_request_streams_from_a_coroutine(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"role": "assistant", "content": "Hel"}), chunk({"content": "lo"}), chunk({}, "stop")]

    async def run():
        twin = client_module.AsyncCompatClient(h.client)
        stream = await twin.chat.completions.create(model="claude-haiku-5.5-long", messages=[{"role": "user", "content": "hi"}], stream=True)
        return "".join([c.choices[0].delta.content or "" async for c in stream if c.choices])

    assert asyncio.run(run()) == "Hello"
    assert fake.requests("POST", "/chat/completions")[0].body["model"] == "claude-haiku-5.5"


def test_a_chat_request_that_does_not_stream_returns_its_answer(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_reply = {
        "id": "c", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}],
    }

    async def run():
        return await client_module.AsyncCompatClient(h.client).chat.completions.create(
            model="claude-haiku-5.5", messages=[{"role": "user", "content": "hi"}]
        )

    assert asyncio.run(run()).choices[0].message.content == "Hi"


def test_a_responses_request_streams_over_the_websocket_from_a_coroutine(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("Hel", "lo")

    async def run():
        twin = client_module.AsyncCompatClient(h.client)
        stream = await twin.responses.create(model="gpt-6-luna-ws", input="hi", stream=True)
        return [event.type async for event in stream]

    kinds = asyncio.run(run())

    assert kinds[-1] == "response.completed"
    assert fake.requests("POST", "/responses") == []


def test_an_error_reaches_the_awaiting_caller(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_handshake_status = 403

    async def run():
        return await client_module.AsyncCompatClient(h.client).responses.create(model="gpt-6-luna-ws", input="hi", stream=True)

    import openai

    with pytest.raises(openai.PermissionDeniedError):
        asyncio.run(run())


def test_the_client_class_names_its_async_twin():
    assert client_module.CompatClient.HERMES_ASYNC_CLIENT is client_module.AsyncCompatClient
