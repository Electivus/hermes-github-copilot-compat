"""Responses over WebSocket through the transport: every `-ws` model, WebSocket only, no HTTP fallback."""

from __future__ import annotations

import json
import threading

import httpx
import openai
import pytest
from catalogs import sample_catalog
from conftest import FAKE_RAW_TOKEN
from fake_copilot import FAKE_TOKEN_BEARER

RESPONSE = {"id": "resp_1", "object": "response", "created_at": 0, "model": "gpt-6-luna", "parallel_tool_calls": True,
            "tool_choice": "auto", "tools": [], "output": []}


def event(kind: str, **fields):
    return {"type": kind, **fields}


def text_events(*pieces: str):
    item = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "".join(pieces), "annotations": []}]}
    return [
        event("response.created", response={**RESPONSE, "status": "in_progress"}),
        event("response.output_item.added", output_index=0, item={**item, "status": "in_progress", "content": []}),
        *[event("response.output_text.delta", item_id="msg_1", output_index=0, content_index=0, delta=p) for p in pieces],
        event("response.output_item.done", output_index=0, item=item),
        event("response.completed", response={**RESPONSE, "status": "completed", "output": [item]}),
    ]


def tool_events(name: str, arguments: str):
    item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": name, "arguments": arguments, "status": "completed"}
    return [
        event("response.created", response={**RESPONSE, "status": "in_progress"}),
        event("response.output_item.added", output_index=0, item={**item, "arguments": "", "status": "in_progress"}),
        event("response.function_call_arguments.delta", item_id="fc_1", output_index=0, delta=arguments),
        event("response.function_call_arguments.done", item_id="fc_1", output_index=0, arguments=arguments, name=name),
        event("response.output_item.done", output_index=0, item=item),
        event("response.completed", response={**RESPONSE, "status": "completed", "output": [item]}),
    ]


TRANSPORT_FAILURE = (openai.APIConnectionError, httpx.TransportError)


def cause_of(error: BaseException) -> BaseException:
    """Some SDK versions wrap a transport failure in APIConnectionError and keep the original as its cause."""
    while error.__cause__ is not None:
        error = error.__cause__
    return error


def ask(client, model="gpt-6-luna-ws", **kwargs):
    return list(client.responses.create(model=model, input="hi", stream=True, **kwargs))


def test_a_response_streams_over_the_websocket(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("Hel", "lo")

    events = ask(h.client)

    assert "".join(e.delta for e in events if e.type == "response.output_text.delta") == "Hello"
    assert events[-1].type == "response.completed"
    assert events[-1].response.output[0].content[0].text == "Hello"


def test_the_frame_is_a_response_create_for_the_copilot_model(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("x")

    ask(h.client, instructions="be brief", reasoning={"effort": "max", "summary": "auto"})

    frame = fake.requests("GET", "/responses")[0].body
    assert frame["type"] == "response.create"
    assert frame["model"] == "gpt-6-luna"
    assert frame["instructions"] == "be brief"
    assert frame["reasoning"] == {"effort": "max", "summary": "auto"}
    assert frame["initiator"] == "agent"
    assert "stream" not in frame


def test_a_long_ws_entry_is_sent_under_the_copilot_model_id(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("x")

    ask(h.client, model="gpt-6-luna-ws-long")

    assert fake.requests("GET", "/responses")[0].body["model"] == "gpt-6-luna"


def test_the_initiator_follows_the_request_header(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("x")

    ask(h.client, extra_headers={"x-initiator": "user"})

    assert fake.requests("GET", "/responses")[0].body["initiator"] == "user"


def test_the_handshake_carries_the_exchanged_token_and_copilot_headers_without_http_only_ones(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("x")

    ask(h.client)

    headers = fake.requests("GET", "/responses")[0].headers
    assert headers["authorization"] == f"Bearer {FAKE_TOKEN_BEARER}"
    assert headers["copilot-integration-id"] == "vscode-chat"
    assert headers["x-github-api-version"] == "2025-05-01"
    assert headers["openai-intent"] == "conversation-edits"
    assert headers["x-interaction-type"] == "conversation-edits"
    assert {"x-request-id", "x-agent-task-id", "x-interaction-id"} <= headers.keys()
    assert not [name for name in headers if name.startswith("x-stainless")]
    assert "content-type" not in headers
    assert FAKE_RAW_TOKEN not in json.dumps(headers)


def test_each_request_gets_its_own_ids(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("x")

    ask(h.client)
    ask(h.client)

    first, second = (seen.headers["x-request-id"] for seen in fake.requests("GET", "/responses"))
    assert first != second


def test_a_tool_call_streams_through(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = tool_events("weather", '{"city":"Recife"}')
    tools = [{"type": "function", "name": "weather", "parameters": {"type": "object", "properties": {}}}]

    events = ask(h.client, tools=tools)

    done = [e for e in events if e.type == "response.output_item.done"][0].item
    assert (done.type, done.name, done.call_id, done.arguments) == ("function_call", "weather", "call_1", '{"city":"Recife"}')
    assert fake.requests("GET", "/responses")[0].body["tools"] == tools


def test_a_declared_reasoning_effort_is_sent_and_an_undeclared_one_is_dropped(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("x")

    ask(h.client, model="gpt-6-luna-ws", reasoning={"effort": "none"})
    ask(h.client, model="gpt-5.4-nano-ws", reasoning={"effort": "max", "summary": "auto"})

    declared, undeclared = (seen.body["reasoning"] for seen in fake.requests("GET", "/responses"))
    assert declared == {"effort": "none"}
    assert undeclared == {"summary": "auto"}


def test_the_websocket_never_falls_back_to_http_when_the_handshake_is_refused(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_handshake_status = 403

    with pytest.raises(openai.PermissionDeniedError):
        ask(h.client)

    assert [seen for seen in fake.seen if seen.path == "/responses" and "upgrade" not in seen.headers] == []
    assert fake.requests("POST", "/responses") == []


def test_an_unreachable_websocket_is_a_connection_error_and_not_an_http_request(harness, fake):
    h = harness(sample_catalog())
    h.session.catalog()
    h.session.base_url = "http://127.0.0.1:9"
    h.session.default_endpoint = False

    with pytest.raises(TRANSPORT_FAILURE):
        ask(h.client)

    assert fake.requests("POST", "/responses") == []


def test_an_expired_token_is_exchanged_again_once_and_the_handshake_retried(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_unauthorized_once = True
    fake.scenario.ws_frames = text_events("ok")

    assert ask(h.client)[-1].type == "response.completed"

    assert len(fake.requests("GET", "/copilot_internal/v2/token")) == 2


def test_an_error_frame_before_any_event_is_an_http_error_with_its_status(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = [event("error", status=429, error={"code": "rate_limited", "message": "slow down"})]

    with pytest.raises(openai.RateLimitError) as error:
        ask(h.client)

    assert "slow down" in str(error.value)


@pytest.mark.parametrize("key", ["status", "status_code"])
def test_an_error_frame_with_a_status_of_its_own_keeps_it_whatever_its_code(harness, fake, key):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = [event("error", **{key: 503}, error={"code": "not_found", "message": "gone for now"})]

    with pytest.raises(openai.InternalServerError) as raised:
        ask(h.client)

    assert raised.value.status_code == 503


ERRORS_WITHOUT_A_STATUS = [
    ({"code": "service_unavailable"}, openai.InternalServerError, 503),
    ({"code": "internal_error"}, openai.InternalServerError, 500),
    ({"code": "a_code_copilot_has_not_documented"}, openai.InternalServerError, 500),
    ({"code": "model_overloaded"}, openai.RateLimitError, 429),
    ({"code": "user_global_rate_limited:enterprise"}, openai.RateLimitError, 429),
    ({"code": "rate_limit_exceeded"}, openai.RateLimitError, 429),
    ({"code": "extension_blocked"}, openai.RateLimitError, 429),
    ({"code": "quota_exceeded"}, openai.APIStatusError, 402),
    ({"code": "content_filter"}, openai.UnprocessableEntityError, 422),
    ({"code": "not_found"}, openai.NotFoundError, 404),
    ({"code": "request_too_large"}, openai.APIStatusError, 413),
    ({"code": "bad_request"}, openai.BadRequestError, 400),
    ({"code": "model_not_supported"}, openai.BadRequestError, 400),
    ({"code": "unsupported_api_for_model"}, openai.BadRequestError, 400),
    ({"code": "model_not_supported", "type": "invalid_request_error"}, openai.BadRequestError, 400),
    ({"code": "a_code_copilot_has_not_documented", "type": "invalid_request_error"}, openai.BadRequestError, 400),
]


@pytest.mark.parametrize(("error", "kind", "status"), ERRORS_WITHOUT_A_STATUS,
                         ids=[" ".join(error.values()) for error, _, _ in ERRORS_WITHOUT_A_STATUS])
def test_an_error_frame_without_a_status_gets_the_status_copilot_gives_its_code(harness, fake, error, kind, status):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = [event("error", error={**error, "message": "from Copilot"})]

    with pytest.raises(openai.APIStatusError) as raised:
        ask(h.client)

    assert type(raised.value) is kind
    assert raised.value.status_code == status
    assert raised.value.code == error["code"]


@pytest.mark.parametrize("frame", [
    event("error", status=429, error={"code": "rate_limited", "message": "slow down"}),
    event("error", status=503, error={"type": "server_error", "code": "overloaded", "message": "try later"}),
    event("error", error={"code": "model_not_supported", "message": "no such model"}),
    event("error", error={"code": "service_unavailable", "message": "service temporarily unavailable, please retry"}),
])
def test_an_error_frame_in_the_middle_of_the_stream_is_the_error_it_is_before_any_event(harness, fake, frame):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = [frame]
    with pytest.raises(openai.APIStatusError) as before:
        ask(h.client)
    fake.scenario.ws_frames = [*text_events("a")[:3], frame]
    seen = []

    with pytest.raises(openai.APIStatusError) as during:
        for item in h.client.responses.create(model="gpt-6-luna-ws", input="hi", stream=True):
            seen.append(item.type)

    assert type(during.value) is type(before.value)
    assert (during.value.status_code, during.value.body) == (before.value.status_code, before.value.body)
    assert frame["error"]["code"] in str(during.value) and frame["error"]["message"] in str(during.value)
    assert FAKE_RAW_TOKEN not in str(during.value) and FAKE_TOKEN_BEARER not in str(during.value)
    assert seen == ["response.created", "response.output_item.added", "response.output_text.delta"]


def test_a_socket_that_closes_before_a_terminal_event_is_an_error(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("a")[:3]

    with pytest.raises(TRANSPORT_FAILURE) as error:
        ask(h.client)

    assert "before a terminal response" in str(cause_of(error.value))


def test_a_frame_that_is_not_an_event_is_an_error(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = ["not json"]

    with pytest.raises(TRANSPORT_FAILURE) as error:
        ask(h.client)

    assert isinstance(cause_of(error.value), httpx.ReadError)


def test_a_response_failed_event_ends_the_stream_and_reaches_the_caller(harness, fake):
    h = harness(sample_catalog())
    failed = event("response.failed", response={**RESPONSE, "status": "failed", "error": {"code": "server_error", "message": "x"}})
    fake.scenario.ws_frames = [event("response.created", response={**RESPONSE, "status": "in_progress"}), failed]

    assert [e.type for e in ask(h.client)] == ["response.created", "response.failed"]


def test_a_request_that_does_not_stream_is_refused_without_opening_a_socket(harness, fake):
    h = harness(sample_catalog())

    with pytest.raises(openai.BadRequestError) as error:
        h.client.responses.create(model="gpt-6-luna-ws", input="hi")

    assert "streaming" in str(error.value)
    assert fake.requests("GET", "/responses") == []


def test_a_chat_model_is_refused_on_responses(harness, fake):
    h = harness(sample_catalog())

    with pytest.raises(openai.BadRequestError):
        ask(h.client, model="claude-haiku-5.5")

    assert fake.requests("GET", "/responses") == []
    assert fake.requests("POST", "/responses") == []


def test_closing_the_client_cancels_a_request_that_is_still_reading(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.ws_frames = text_events("a")[:3]
    fake.scenario.ws_hold = True
    stream = h.client.responses.create(model="gpt-6-luna-ws", input="hi", stream=True)
    next(iter(stream))
    failure: list[BaseException] = []

    def read():
        try:
            for _ in stream:
                pass
        except BaseException as error:
            failure.append(error)

    reader = threading.Thread(target=read)
    reader.start()
    h.transport.close()
    reader.join(10)

    assert not reader.is_alive()
    assert failure and isinstance(cause_of(failure[0]), httpx.ReadError)
