"""What leaves for Copilot: ids rewritten to the wire, levels sent only when declared, bad requests refused."""

from __future__ import annotations

import importlib

import pytest
from catalogs import sample_catalog

payload = importlib.import_module("copilot_compat.payload")
catalog_module = importlib.import_module("copilot_compat.catalog")
CATALOG = catalog_module.parse_catalog(sample_catalog())


def test_chat_takes_the_copilot_id_of_a_long_entry():
    sent = payload.prepare_chat({"model": "claude-haiku-5.5-long", "messages": []}, CATALOG)

    assert sent["model"] == "claude-haiku-5.5"


def test_chat_keeps_a_declared_level():
    sent = payload.prepare_chat({"model": "claude-haiku-5.5", "reasoning_effort": "xhigh"}, CATALOG)

    assert sent["reasoning_effort"] == "xhigh"


def test_chat_drops_an_undeclared_level_instead_of_rounding_it():
    sent = payload.prepare_chat({"model": "gemini-3.8-flash", "reasoning_effort": "xhigh", "messages": []}, CATALOG)

    assert "reasoning_effort" not in sent
    assert sent["messages"] == []


def test_chat_drops_a_level_for_a_model_that_declares_none():
    assert "reasoning_effort" not in payload.prepare_chat({"model": "claude-haiku-4.5", "reasoning_effort": "low"}, CATALOG)


def test_chat_drops_every_level_while_the_catalog_is_unknown():
    cold = catalog_module.Catalog()

    assert "reasoning_effort" not in payload.prepare_chat({"model": "claude-haiku-5.5", "reasoning_effort": "low"}, cold)


def test_chat_does_not_change_the_body_it_was_given():
    body = {"model": "claude-haiku-5.5-long", "reasoning_effort": "bogus"}

    payload.prepare_chat(body, CATALOG)

    assert body == {"model": "claude-haiku-5.5-long", "reasoning_effort": "bogus"}


def test_chat_refuses_a_websocket_model():
    with pytest.raises(payload.Rejected) as refused:
        payload.prepare_chat({"model": "gpt-6-luna-ws"}, CATALOG)

    assert refused.value.code == "model_transport_mismatch"
    assert refused.value.status == 400


def test_chat_refuses_a_body_with_no_model():
    with pytest.raises(payload.Rejected):
        payload.prepare_chat({"messages": []}, CATALOG)


def test_the_websocket_frame_is_a_response_create_with_the_copilot_id_and_the_initiator():
    frame = payload.prepare_websocket_frame(
        {"model": "gpt-6-luna-ws-long", "stream": True, "input": [], "tools": [{"type": "function"}]}, "user", CATALOG
    )

    assert frame == {
        "model": "gpt-6-luna",
        "input": [],
        "tools": [{"type": "function"}],
        "type": "response.create",
        "initiator": "user",
    }


def test_the_websocket_frame_has_no_stream_and_no_previous_response():
    frame = payload.prepare_websocket_frame(
        {"model": "gpt-6-luna-ws", "stream": True, "previous_response_id": "resp_1", "input": []}, "agent", CATALOG
    )

    assert "stream" not in frame
    assert "previous_response_id" not in frame


def test_the_websocket_frame_keeps_a_declared_level_and_the_rest_of_reasoning():
    frame = payload.prepare_websocket_frame(
        {"model": "gpt-6-luna-ws", "stream": True, "reasoning": {"effort": "max", "summary": "auto"}}, "agent", CATALOG
    )

    assert frame["reasoning"] == {"effort": "max", "summary": "auto"}


def test_the_websocket_frame_drops_an_undeclared_level_and_keeps_the_rest_of_reasoning():
    frame = payload.prepare_websocket_frame(
        {"model": "gpt-5.4-nano-ws", "stream": True, "reasoning": {"effort": "max", "summary": "auto"}}, "agent", CATALOG
    )

    assert frame["reasoning"] == {"summary": "auto"}


def test_the_websocket_refuses_a_request_that_does_not_stream():
    with pytest.raises(payload.Rejected) as refused:
        payload.prepare_websocket_frame({"model": "gpt-6-luna-ws"}, "agent", CATALOG)

    assert refused.value.code == "stream_required"


def test_the_websocket_refuses_a_model_without_a_websocket_route():
    with pytest.raises(payload.Rejected) as refused:
        payload.prepare_websocket_frame({"model": "mai-code-2-flash", "stream": True}, "agent", CATALOG)

    assert refused.value.code == "model_transport_mismatch"
