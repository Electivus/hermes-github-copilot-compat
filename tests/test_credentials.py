"""The GitHub credential: which token Hermes holds, and how it becomes a Copilot API token."""

from __future__ import annotations

import importlib

import pytest
from conftest import FAKE_PAT, FAKE_RAW_TOKEN
from fake_copilot import FAKE_TOKEN_BEARER

credentials = importlib.import_module("copilot_compat.credentials")


def exchange_for(fake, clock=None):
    kwargs = {"clock": clock} if clock else {}
    return credentials.TokenExchange(f"{fake.base_url}/copilot_internal/v2/token", **kwargs)


def test_the_token_comes_from_the_first_env_var_that_holds_a_supported_one(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "gho_third")
    monkeypatch.setenv("GH_TOKEN", "ghp_a-classic-token-copilot-refuses")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "")

    assert credentials.resolve_token() == ("gho_third", "GITHUB_TOKEN")


def test_copilot_github_token_wins_over_the_general_github_variables(monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "ghu_copilot")
    monkeypatch.setenv("GH_TOKEN", "gho_general")

    assert credentials.resolve_token()[0] == "ghu_copilot"


def test_no_token_resolves_to_nothing():
    assert credentials.resolve_token() == ("", "")


def test_a_token_family_copilot_refuses_is_not_supported():
    assert not credentials.is_supported_token("ghp_classic")
    assert not credentials.is_supported_token("random")
    assert all(credentials.is_supported_token(t) for t in ("gho_a", "ghu_a", "github_pat_a"))


def test_a_pool_row_is_used_when_no_env_token_is_set(monkeypatch):
    rows = {"github-copilot-compat": "", "copilot": "gho_from-the-copilot-pool"}
    monkeypatch.setattr(credentials, "pool_token", lambda name: rows[name])

    assert credentials.resolve_token() == ("gho_from-the-copilot-pool", "credential_pool:copilot")


def test_this_providers_own_pool_row_comes_before_the_copilot_pool(monkeypatch):
    rows = {"github-copilot-compat": "gho_own", "copilot": "gho_other"}
    monkeypatch.setattr(credentials, "pool_token", lambda name: rows[name])

    assert credentials.resolve_token() == ("gho_own", "credential_pool:github-copilot-compat")


def test_this_providers_own_pool_row_comes_before_the_token_variables_as_in_hermes(monkeypatch):
    rows = {"github-copilot-compat": "gho_own", "copilot": ""}
    monkeypatch.setattr(credentials, "pool_token", lambda name: rows[name])
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "gho_env")

    assert credentials.resolve_token() == ("gho_own", "credential_pool:github-copilot-compat")


def test_the_token_variables_come_before_the_copilot_pool(monkeypatch):
    rows = {"github-copilot-compat": "ghp_classic-in-the-own-pool", "copilot": "gho_other"}
    monkeypatch.setattr(credentials, "pool_token", lambda name: rows[name])
    monkeypatch.setenv("GITHUB_TOKEN", "gho_env")

    assert credentials.resolve_token() == ("gho_env", "GITHUB_TOKEN")


def test_the_exchange_trades_the_github_token_for_an_api_token(fake):
    token = exchange_for(fake).api_token(FAKE_RAW_TOKEN)

    assert token.value == FAKE_TOKEN_BEARER
    assert token.exchanged
    request = fake.requests("GET", "/copilot_internal/v2/token")[0]
    assert request.headers["authorization"] == f"token {FAKE_RAW_TOKEN}"


def test_the_exchange_answer_is_kept_until_it_nears_expiry(fake):
    now = [1_000.0]
    fake.scenario.exchange_body = {"token": "tid=one", "expires_at": 1_000 + 600}
    exchange = exchange_for(fake, clock=lambda: now[0])

    exchange.api_token(FAKE_RAW_TOKEN)
    exchange.api_token(FAKE_RAW_TOKEN)
    assert len(fake.requests("GET", "/copilot_internal/v2/token")) == 1

    now[0] += 600 - credentials.REFRESH_MARGIN_SECONDS + 1
    fake.scenario.exchange_body = {"token": "tid=two", "expires_at": 9_999_999_999}
    assert exchange.api_token(FAKE_RAW_TOKEN).value == "tid=two"


def test_an_account_endpoint_in_the_exchange_answer_is_kept(fake):
    fake.scenario.exchange_body = {
        "token": "tid=x",
        "expires_at": 9_999_999_999,
        "endpoints": {"api": "https://api.business.githubcopilot.com/"},
    }

    assert exchange_for(fake).api_token(FAKE_RAW_TOKEN).base_url == "https://api.business.githubcopilot.com"


def test_forcing_the_exchange_asks_again(fake):
    exchange = exchange_for(fake)

    exchange.api_token(FAKE_RAW_TOKEN)
    exchange.api_token(FAKE_RAW_TOKEN, force=True)

    assert len(fake.requests("GET", "/copilot_internal/v2/token")) == 2


def test_a_refused_exchange_uses_the_github_token_as_the_bearer_and_is_not_asked_again_at_once(fake):
    fake.scenario.exchange_status = 403
    exchange = exchange_for(fake)

    first = exchange.api_token(FAKE_RAW_TOKEN)
    second = exchange.api_token(FAKE_RAW_TOKEN)

    assert (first.value, first.exchanged) == (FAKE_RAW_TOKEN, False)
    assert second.value == FAKE_RAW_TOKEN
    assert len(fake.requests("GET", "/copilot_internal/v2/token")) == 1


def test_an_unreachable_exchange_falls_back_to_the_github_token():
    exchange = credentials.TokenExchange("http://127.0.0.1:9/copilot_internal/v2/token", timeout=1.0)

    assert exchange.api_token(FAKE_RAW_TOKEN).value == FAKE_RAW_TOKEN


def test_a_fine_grained_token_is_the_bearer_and_is_never_exchanged(fake):
    token = exchange_for(fake).api_token(FAKE_PAT)

    assert token.value == FAKE_PAT
    assert fake.requests("GET", "/copilot_internal/v2/token") == []


def test_a_fine_grained_token_presents_the_copilot_cli_identity():
    headers = credentials.editor_headers(FAKE_PAT)

    assert headers["Copilot-Integration-Id"] == "copilot-developer-cli"
    assert credentials.editor_headers(FAKE_RAW_TOKEN)["Copilot-Integration-Id"] == "vscode-chat"


def test_the_initiator_and_vision_flags_reach_the_headers():
    headers = credentials.editor_headers(FAKE_RAW_TOKEN, initiator="user", vision=True)

    assert headers["x-initiator"] == "user"
    assert headers["Copilot-Vision-Request"] == "true"


@pytest.mark.parametrize("status", [403, 500])
def test_a_failed_exchange_never_puts_the_token_in_a_log(fake, caplog, status):
    fake.scenario.exchange_status = status
    caplog.set_level("DEBUG")

    exchange_for(fake).api_token(FAKE_RAW_TOKEN)

    assert FAKE_RAW_TOKEN not in caplog.text


def test_an_api_token_never_shows_its_value(fake):
    exchanged = exchange_for(fake).api_token(FAKE_RAW_TOKEN)
    raw = credentials.ApiToken(FAKE_RAW_TOKEN, 0.0)

    assert FAKE_TOKEN_BEARER not in repr(exchanged) and FAKE_TOKEN_BEARER not in str(exchanged)
    assert FAKE_RAW_TOKEN not in repr(raw) and FAKE_RAW_TOKEN not in f"{[raw]}"
