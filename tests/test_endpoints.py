"""Where the Copilot token may go: Copilot's API hosts over HTTPS and nowhere else."""

from __future__ import annotations

import importlib
import logging

import openai
import pytest
from catalogs import sample_catalog
from conftest import FAKE_RAW_TOKEN
from fake_copilot import FAKE_TOKEN_BEARER
from test_chat import chunk, stream_text
from test_websocket import ask, text_events

credentials = importlib.import_module("copilot_compat.credentials")
session_module = importlib.import_module("copilot_compat.session")
wire = importlib.import_module("copilot_compat.wire")


def session_for(base_url, fake=None):
    exchange = credentials.TokenExchange(f"{fake.base_url}/copilot_internal/v2/token") if fake else None
    return session_module.CompatSession(
        base_url, lambda: FAKE_RAW_TOKEN, exchange=exchange, catalogs=session_module.CatalogStore()
    )


@pytest.mark.parametrize(
    "base_url",
    [
        "https://example.com",
        "http://api.githubcopilot.com",
        "https://api.githubcopilot.com.example.com",
        "https://example.com/api.githubcopilot.com",
        "https://evil@example.com",
    ],
)
def test_a_base_url_off_copilots_api_hosts_is_refused(base_url):
    with pytest.raises(session_module.UntrustedEndpoint) as refused:
        session_for(base_url)

    assert "api.githubcopilot.com" in str(refused.value)


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.githubcopilot.com",
        "https://api.individual.githubcopilot.com",
        "https://api.business.githubcopilot.com",
        "https://api.enterprise.githubcopilot.com",
    ],
)
def test_copilots_api_hosts_are_accepted(base_url):
    assert session_for(base_url).base_url == base_url


@pytest.mark.parametrize("transport", ["chat", "ws"])
def test_an_account_endpoint_off_copilots_api_hosts_gets_no_request_and_no_token(fake, transport):
    fake.scenario.exchange_body = {
        "token": FAKE_TOKEN_BEARER,
        "expires_at": 4_000_000_000,
        "endpoints": {"api": "https://copilot.example.com"},
    }
    session = session_for(session_module.DEFAULT_BASE_URL, fake)
    session.catalogs.put(session_module.parse_catalog(sample_catalog()))
    client = openai.OpenAI(
        api_key=FAKE_RAW_TOKEN, base_url=session_module.DEFAULT_BASE_URL, max_retries=0,
        http_client=wire.build_http_client(session),
    )

    with pytest.raises(openai.BadRequestError) as refused:
        if transport == "chat":
            client.chat.completions.create(model="claude-haiku-5.5", messages=[{"role": "user", "content": "hi"}])
        else:
            list(client.responses.create(model="gpt-6-luna-ws", input="hi", stream=True))
    client.close()

    assert refused.value.code == "untrusted_copilot_endpoint"
    assert "copilot.example.com" in str(refused.value)
    assert [seen.path for seen in fake.seen] == ["/copilot_internal/v2/token"]


def test_a_refused_url_does_not_repeat_the_credentials_written_into_it():
    with pytest.raises(session_module.UntrustedEndpoint) as refused:
        session_for(f"https://user:{FAKE_RAW_TOKEN}@example.com")

    assert FAKE_RAW_TOKEN not in str(refused.value) and FAKE_RAW_TOKEN not in repr(refused.value)


@pytest.mark.parametrize("transport", ["chat", "ws"])
def test_no_token_and_no_authorization_header_reach_a_log_even_at_debug_level(harness, fake, caplog, transport):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"content": "ok"}, "stop")]
    fake.scenario.ws_frames = text_events("ok")
    caplog.set_level(logging.DEBUG)

    if transport == "chat":
        stream_text(h.client)
    else:
        ask(h.client)

    assert caplog.text
    assert FAKE_TOKEN_BEARER not in caplog.text and FAKE_RAW_TOKEN not in caplog.text
    assert "authorization" not in caplog.text.lower()


def test_a_request_moved_to_another_host_names_that_host(harness, fake):
    h = harness(sample_catalog())
    fake.scenario.chat_chunks = [chunk({"content": "ok"}, "stop")]
    client = openai.OpenAI(api_key=FAKE_RAW_TOKEN, base_url="https://api.githubcopilot.com", http_client=h.http, max_retries=0)

    stream_text(client)

    assert fake.requests("POST", "/chat/completions")[0].headers["host"] == f"127.0.0.1:{fake.port}"
