"""Which GitHub token goes to Copilot, and the identity a request carries with it."""

from __future__ import annotations

import importlib

import openai
import pytest
from catalogs import sample_catalog
from conftest import FAKE_PAT, FAKE_RAW_TOKEN
from fake_copilot import FAKE_TOKEN_BEARER
from test_chat import chunk, stream_text
from test_websocket import ask, text_events

credentials = importlib.import_module("copilot_compat.credentials")

CLASSIC = "ghp_classic-token-copilot-refuses"
CLI_IDENTITY = ("copilot-developer-cli", "copilot/1.0.99")
VSCODE_IDENTITY = ("vscode-chat", "vscode/1.104.1")


def send(transport, h, fake):
    if transport == "chat":
        fake.scenario.chat_chunks = [chunk({"content": "x"}, "stop")]
        stream_text(h.client)
        return fake.requests("POST", "/chat/completions")[-1].headers
    fake.scenario.ws_frames = text_events("x")
    ask(h.client)
    return fake.requests("GET", "/responses")[-1].headers


def identity(headers):
    return headers["copilot-integration-id"], headers["editor-version"]


@pytest.mark.parametrize("transport", ["chat", "ws"])
@pytest.mark.parametrize(
    ("hermes_key", "raw_token", "bearer", "expected"),
    [
        (CLASSIC, FAKE_PAT, FAKE_PAT, CLI_IDENTITY),
        (FAKE_PAT, FAKE_RAW_TOKEN, FAKE_TOKEN_BEARER, VSCODE_IDENTITY),
    ],
    ids=["classic-key-fine-grained-sent", "fine-grained-key-exchanged-sent"],
)
def test_a_request_carries_the_identity_of_the_token_it_sends_not_of_the_key_hermes_built_headers_from(
    harness, fake, transport, hermes_key, raw_token, bearer, expected
):
    h = harness(sample_catalog(), raw_token=raw_token, hermes_key=hermes_key)

    headers = send(transport, h, fake)

    assert headers["authorization"] == f"Bearer {bearer}"
    assert identity(headers) == expected


@pytest.mark.parametrize("token", [CLASSIC, "not-a-github-token", ""])
def test_a_token_copilot_does_not_take_is_refused_before_the_exchange_with_the_token_to_use(fake, token):
    exchange = credentials.TokenExchange(f"{fake.base_url}/copilot_internal/v2/token")

    with pytest.raises(credentials.UnusableToken) as refused:
        exchange.api_token(token)

    assert fake.seen == []
    assert "github_pat_" in str(refused.value) and "COPILOT_GITHUB_TOKEN" in str(refused.value)
    assert not token or token not in str(refused.value)


@pytest.mark.parametrize("transport", ["chat", "ws"])
def test_a_classic_token_never_leaves_on_either_transport(harness, fake, transport):
    h = harness(sample_catalog(), raw_token=CLASSIC)

    with pytest.raises(openai.AuthenticationError, match="classic personal access token"):
        send(transport, h, fake)

    assert fake.seen == []
