"""The plugin inside a real Hermes: registration, per-model hooks and a turn of the agent on each transport.

Runs only through ``tests/run_with_hermes.py`` (see its docstring). Plain ``pytest`` skips this file.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from catalogs import sample_catalog
from conftest import FAKE_PAT, ROOT
from fake_copilot import FAKE_TOKEN_BEARER
from test_catalog_renewal import wait_for
from test_chat import chunk
from test_websocket import RESPONSE, event, text_events

providers = pytest.importorskip("providers", reason="needs a Hermes checkout: tests/run_with_hermes.py")

PACKAGE = "copilot_compat_hermes"


def load_plugin():
    if PACKAGE not in sys.modules:
        spec = importlib.util.spec_from_file_location(PACKAGE, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[PACKAGE] = module
        spec.loader.exec_module(module)
    return sys.modules[PACKAGE]


load_plugin()
session_module = sys.modules[f"{PACKAGE}.session"]
catalog_module = sys.modules[f"{PACKAGE}.catalog"]
PROFILE = providers.get_provider_profile("github-copilot-compat")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, fake):
    session_module.CATALOGS.clear()
    monkeypatch.setattr(session_module, "TEST_HOSTS", frozenset({"127.0.0.1"}), raising=False)
    monkeypatch.setenv("COPILOT_COMPAT_BASE_URL", fake.base_url)
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", FAKE_PAT)
    yield
    session_module.CATALOGS.clear()


def load_catalog(payload=None):
    session_module.CATALOGS.put(catalog_module.parse_catalog(payload or sample_catalog()))


def test_the_provider_is_registered_with_its_alias():
    assert PROFILE is not None
    assert providers.get_provider_profile("copilot-compat") is PROFILE
    assert (PROFILE.auth_type, PROFILE.strict_client, PROFILE.ambient_credentials) == ("api_key", True, True)
    assert PROFILE.base_url == "https://github-copilot-compat.invalid"


def test_a_ws_model_runs_on_the_responses_wire_and_the_others_on_chat_completions():
    load_catalog()

    assert PROFILE.api_mode_for_model("gpt-6-luna-ws") == "codex_responses"
    assert PROFILE.api_mode_for_model("gpt-6-luna-ws-long") == "codex_responses"
    assert PROFILE.api_mode_for_model("claude-haiku-5.5") == "chat_completions"
    assert PROFILE.api_mode_for_model("claude-haiku-5.5-long") == "chat_completions"


def test_the_wire_is_known_before_the_catalog_is_read():
    assert PROFILE.api_mode_for_model("gpt-6-luna-ws") == "codex_responses"
    assert PROFILE.api_mode_for_model("claude-sonnet-5.5") == "chat_completions"


def test_the_runtime_resolves_the_provider_with_the_wire_of_the_model():
    from hermes_cli.runtime_provider import resolve_runtime_provider

    chat = resolve_runtime_provider(requested="github-copilot-compat", target_model="claude-haiku-5.5")
    ws = resolve_runtime_provider(requested="github-copilot-compat", target_model="gpt-6-luna-ws")

    assert (chat["provider"], chat["api_mode"], chat["base_url"]) == ("github-copilot-compat", "chat_completions", PROFILE.base_url)
    assert (ws["provider"], ws["api_mode"]) == ("github-copilot-compat", "codex_responses")


def test_a_base_url_configured_for_this_provider_is_refused_with_the_setting_to_use_instead():
    with pytest.raises(ValueError, match="COPILOT_COMPAT_BASE_URL"):
        PROFILE.create_client(api_key=FAKE_PAT, base_url="https://api.business.githubcopilot.com")


def test_a_copilot_base_url_off_copilots_api_hosts_is_refused_before_any_request(fake, monkeypatch):
    monkeypatch.setenv("COPILOT_COMPAT_BASE_URL", "https://example.com")

    with pytest.raises(session_module.UntrustedEndpoint):
        PROFILE.create_client(api_key=FAKE_PAT, base_url=PROFILE.base_url)
    assert PROFILE.fetch_models(api_key=FAKE_PAT, base_url=PROFILE.base_url) is None
    assert fake.seen == []


def add_pool_row(pool_name, token):
    from agent.credential_pool import PooledCredential, load_pool

    load_pool(pool_name).add_entry(PooledCredential(
        provider=pool_name, id=f"row-{pool_name}", label="added", auth_type="api_key", priority=0,
        source="manual", access_token=token,
    ))


def token_copilot_receives(fake):
    """The bearer of one request on the client Hermes builds from its own runtime resolution."""
    from hermes_cli.runtime_provider import resolve_runtime_provider

    runtime = resolve_runtime_provider(requested="github-copilot-compat", target_model="claude-haiku-5.5")
    fake.scenario.catalog = sample_catalog()
    fake.scenario.chat_chunks = [chunk({"content": "ok"}, "stop")]
    client = PROFILE.create_client(api_key=runtime["api_key"], base_url=runtime["base_url"])
    try:
        list(client.chat.completions.create(model="claude-haiku-5.5", messages=[{"role": "user", "content": "hi"}], stream=True))
    finally:
        client.close()
    return runtime["api_key"], fake.requests("POST", "/chat/completions")[-1].headers["authorization"]


def test_a_row_added_for_this_provider_wins_over_the_copilot_token_variable(fake, monkeypatch):
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
    add_pool_row("github-copilot-compat", "github_pat_added-row")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "github_pat_variable")

    assert token_copilot_receives(fake) == ("github_pat_added-row", "Bearer github_pat_added-row")


def test_the_token_variable_is_used_when_this_providers_pool_has_no_row(fake):
    assert token_copilot_receives(fake) == (FAKE_PAT, f"Bearer {FAKE_PAT}")


def test_a_classic_token_hermes_picks_is_passed_over_for_the_next_supported_one(fake, monkeypatch):
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
    monkeypatch.setenv("GH_TOKEN", "ghp_classic-token-copilot-refuses")
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_general")

    assert token_copilot_receives(fake)[1] == "Bearer github_pat_general"


def test_a_copilot_pool_row_is_used_when_hermes_holds_nothing_else(fake, monkeypatch):
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
    add_pool_row("copilot", "github_pat_copilot-row")

    assert token_copilot_receives(fake)[1] == "Bearer github_pat_copilot-row"


CLASSIC = "ghp_classic-token-copilot-refuses"


def hold_classic_token(where, monkeypatch):
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
    if where == "GH_TOKEN":
        monkeypatch.setenv("GH_TOKEN", CLASSIC)
    else:
        add_pool_row("github-copilot-compat", CLASSIC)


def runtime_agent(model):
    """The agent Hermes builds for this provider from its own runtime resolution, and the key it picked."""
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from run_agent import AIAgent

    runtime = resolve_runtime_provider(requested="github-copilot-compat", target_model=model)
    agent = AIAgent(
        base_url=runtime["base_url"], model=model, api_key=runtime["api_key"], provider="github-copilot-compat",
        api_mode=runtime["api_mode"], quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[],
    )
    return runtime["api_key"], agent


def last_copilot_request(fake, model):
    return (fake.requests("GET", "/responses") if model.endswith("-ws") else fake.requests("POST", "/chat/completions"))[-1]


@pytest.mark.parametrize("model", ["claude-haiku-5.5", "gpt-6-luna-ws"])
@pytest.mark.parametrize("where", ["GH_TOKEN", "pool"])
def test_a_classic_key_hermes_picks_does_not_lend_its_identity_to_the_fine_grained_token_sent(fake, monkeypatch, where, model):
    hold_classic_token(where, monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_general")
    fake.scenario.catalog = sample_catalog()
    fake.scenario.chat_chunks = [chunk({"role": "assistant", "content": "ok"}), chunk({}, "stop")]
    fake.scenario.ws_frames = text_events("ok")

    key, agent = runtime_agent(model)
    try:
        agent.chat("hi")
    finally:
        agent.close()

    assert key == CLASSIC
    headers = last_copilot_request(fake, model).headers
    assert headers["authorization"] == "Bearer github_pat_general"
    assert (headers["copilot-integration-id"], headers["editor-version"]) == ("copilot-developer-cli", "copilot/1.0.99")


@pytest.mark.parametrize("model", ["claude-haiku-5.5", "gpt-6-luna-ws"])
@pytest.mark.parametrize("where", ["GH_TOKEN", "pool"])
def test_a_classic_key_hermes_holds_alone_is_refused_before_any_request(fake, monkeypatch, where, model):
    hold_classic_token(where, monkeypatch)
    fake.scenario.catalog = sample_catalog()
    fake.scenario.chat_chunks = [chunk({"role": "assistant", "content": "ok"}), chunk({}, "stop")]
    fake.scenario.ws_frames = text_events("ok")

    with pytest.raises(RuntimeError, match=r"classic personal access token \(ghp_\).*COPILOT_GITHUB_TOKEN.*github_pat_") as refused:
        key, agent = runtime_agent(model)
        try:
            agent.chat("hi")
        finally:
            agent.close()

    assert fake.seen == []
    assert CLASSIC not in str(refused.value)


def test_context_sizes_come_from_the_catalog():
    load_catalog()

    assert PROFILE.get_model_context_length("claude-haiku-5.5") == 100_000
    assert PROFILE.get_model_context_length("claude-haiku-5.5-long") == 872_000
    assert PROFILE.get_model_context_length("unknown") is None


def test_a_declared_level_is_sent_and_an_undeclared_one_is_dropped_on_chat_completions():
    load_catalog()

    assert PROFILE.build_api_kwargs_extras(model="claude-haiku-5.5", reasoning_config={"effort": "xhigh"}) == ({}, {"reasoning_effort": "xhigh"})
    assert PROFILE.build_api_kwargs_extras(model="gemini-3.8-flash", reasoning_config={"effort": "xhigh"}) == ({}, {})
    assert PROFILE.build_api_kwargs_extras(model="claude-haiku-4.5", reasoning_config={"effort": "low"}) == ({}, {})
    assert PROFILE.build_api_kwargs_extras(model="claude-haiku-5.5", reasoning_config=None) == ({}, {})


def test_a_disabled_reasoning_is_none_only_when_the_model_declares_it():
    load_catalog()

    assert PROFILE.build_api_kwargs_extras(model="gpt-6-luna-ws", reasoning_config={"enabled": False}) == ({}, {"reasoning_effort": "none"})
    assert PROFILE.build_api_kwargs_extras(model="claude-haiku-5.5", reasoning_config={"enabled": False}) == ({}, {})


def test_the_responses_reasoning_follows_the_same_rule():
    load_catalog()
    payload = lambda model, config: PROFILE.reasoning_payload(model, config, base_url=PROFILE.base_url)  # noqa: E731

    assert payload("gpt-6-luna-ws", {"effort": "max"}) == {"effort": "max"}
    assert payload("gpt-5.4-nano-ws", {"effort": "max"}) is None
    assert payload("gpt-6-luna-ws", {"enabled": False}) == {"effort": "none"}


def test_the_copilot_headers_and_the_token_parameter_come_with_this_provider():
    from agent.provider_route_hooks import route_answer

    headers = route_answer("client_headers", provider="github-copilot-compat", base_url=PROFILE.base_url, api_key="gho_x")
    assert headers["Copilot-Integration-Id"] == "vscode-chat"
    assert PROFILE.request_headers(base_url=PROFILE.base_url, user_initiated=True) == {"x-initiator": "user"}
    assert PROFILE.request_headers(base_url=PROFILE.base_url, user_initiated=False) == {}
    assert PROFILE.max_tokens_param(base_url=PROFILE.base_url) == "max_completion_tokens"


def test_the_header_hook_answers_for_the_token_that_will_be_sent_not_for_a_classic_key():
    from agent.provider_route_hooks import route_answer

    headers = route_answer("client_headers", provider="github-copilot-compat", base_url=PROFILE.base_url, api_key=CLASSIC)

    assert headers["Copilot-Integration-Id"] == "copilot-developer-cli"


def test_no_other_endpoint_gets_this_providers_answers():
    from agent.provider_route_hooks import route_profiles
    from providers import profile_for_host

    assert profile_for_host("https://api.githubcopilot.com") is not PROFILE
    assert PROFILE not in route_profiles("client_headers", "custom", "https://api.githubcopilot.com")
    assert profile_for_host(PROFILE.base_url) is PROFILE


def test_the_picker_lists_the_catalog_for_a_home_that_chose_copilot(fake):
    fake.scenario.catalog = sample_catalog()

    ids = PROFILE.fetch_models(api_key=FAKE_PAT, base_url=PROFILE.base_url)

    assert ids and "gpt-6-luna-ws" in ids and "claude-haiku-5.5-long" in ids
    assert "gpt-denied" not in ids


def test_the_picker_reads_nothing_for_a_home_that_only_has_a_general_github_token(fake, monkeypatch):
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
    monkeypatch.setenv("GH_TOKEN", "gho_general-github-token")
    fake.scenario.catalog = sample_catalog()

    assert PROFILE.fetch_models(api_key="gho_general-github-token", base_url=PROFILE.base_url) is None
    assert fake.seen == []


def test_the_picker_reads_the_catalog_when_the_config_names_the_provider(fake, monkeypatch):
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
    monkeypatch.setenv("GH_TOKEN", FAKE_PAT)
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model:\n  provider: github-copilot-compat\n  default: claude-haiku-5.5\n")
    fake.scenario.catalog = sample_catalog()

    assert PROFILE.fetch_models(api_key=FAKE_PAT, base_url=PROFILE.base_url)


def test_an_unreadable_catalog_lists_no_model(fake):
    fake.scenario.models_status = 500

    assert PROFILE.fetch_models(api_key=FAKE_PAT, base_url=PROFILE.base_url) is None


def test_the_client_hermes_gets_is_ours_and_its_async_twin_keeps_the_transport(fake):
    from agent.auxiliary_client import _to_async_client

    client = PROFILE.create_client(api_key=FAKE_PAT, base_url=PROFILE.base_url, auxiliary_chain=True, command="x")
    twin, model = _to_async_client(client, "claude-haiku-5.5")

    assert type(client).__name__ == "CompatClient"
    assert type(twin).__name__ == "AsyncCompatClient"
    assert model == "claude-haiku-5.5"


def agent_for(fake, model, api_mode, **kwargs):
    from run_agent import AIAgent

    return AIAgent(
        base_url=PROFILE.base_url, model=model, api_key=FAKE_PAT, provider="github-copilot-compat", api_mode=api_mode,
        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[], **kwargs,
    )


def test_an_agent_turn_runs_on_chat_completions(fake):
    fake.scenario.catalog = sample_catalog()
    fake.scenario.chat_chunks = [chunk({"role": "assistant", "content": "hello from chat"}), chunk({}, "stop")]

    reply = agent_for(fake, "claude-haiku-5.5-long", "chat_completions").chat("say hi")

    assert "hello from chat" in reply
    body = fake.requests("POST", "/chat/completions")[0].body
    assert body["model"] == "claude-haiku-5.5"
    assert fake.requests("GET", "/responses") == []


def test_an_agent_turn_runs_on_the_websocket(fake):
    fake.scenario.catalog = sample_catalog()
    fake.scenario.ws_frames = text_events("hello from ws")

    reply = agent_for(fake, "gpt-6-luna-ws", "codex_responses").chat("say hi")

    assert "hello from ws" in reply
    frame = fake.requests("GET", "/responses")[0].body
    assert frame["type"] == "response.create"
    assert frame["model"] == "gpt-6-luna"
    assert fake.requests("POST", "/responses") == []


def test_a_fresh_process_reads_the_catalog_when_it_builds_the_client_so_the_first_turn_knows_the_levels(fake):
    fake.scenario.catalog = sample_catalog()
    fake.scenario.chat_chunks = [chunk({"role": "assistant", "content": "ok"}), chunk({}, "stop")]

    agent_for(fake, "claude-haiku-5.5", "chat_completions", reasoning_config={"effort": "max"}).chat("hi")

    assert fake.requests("POST", "/chat/completions")[0].body["reasoning_effort"] == "max"


def test_an_undeclared_level_never_leaves_on_chat_completions_even_when_the_agent_asks_for_it(fake):
    fake.scenario.catalog = sample_catalog()
    fake.scenario.chat_chunks = [chunk({"role": "assistant", "content": "ok"}), chunk({}, "stop")]

    agent_for(fake, "gemini-3.8-flash", "chat_completions", reasoning_config={"effort": "xhigh"}).chat("hi")

    assert "reasoning_effort" not in fake.requests("POST", "/chat/completions")[0].body


def test_a_declared_level_is_the_reasoning_effort_of_a_websocket_turn(fake):
    fake.scenario.catalog = sample_catalog()
    fake.scenario.ws_frames = text_events("ok")

    agent_for(fake, "gpt-6-luna-ws", "codex_responses", reasoning_config={"effort": "high"}).chat("hi")

    assert fake.requests("GET", "/responses")[0].body["reasoning"]["effort"] == "high"


def test_closing_the_agent_stops_a_catalog_renewal_in_flight_without_waiting_for_models(fake, monkeypatch):
    load_catalog()
    monkeypatch.setattr(session_module, "CATALOG_TTL_SECONDS", 0.0)
    fake.scenario.catalog = sample_catalog()
    fake.scenario.chat_chunks = [chunk({"role": "assistant", "content": "ok"}), chunk({}, "stop")]
    fake.scenario.models_gate = gate = threading.Event()
    agent = agent_for(fake, "claude-haiku-5.5", "chat_completions")
    try:
        reply = agent.chat("hi")
        reached = wait_for(lambda: fake.requests("GET", "/models"))
        threads = [thread for thread in threading.enumerate() if thread.name == "copilot-compat-catalog"]
        started = time.monotonic()
        agent.close()
        closed_in = time.monotonic() - started
        stopped = wait_for(lambda: not any(thread.is_alive() for thread in threads), 2.0)
    finally:
        gate.set()

    assert "ok" in reply and reached
    assert threads and all(thread.daemon for thread in threads)
    assert closed_in < 1 and stopped


@pytest.fixture
def auxiliary():
    """Hermes' auxiliary client, with no client cached from another test's fake Copilot."""
    from agent import auxiliary_client

    auxiliary_client.shutdown_cached_clients()
    yield auxiliary_client
    auxiliary_client.shutdown_cached_clients()


def main_runtime(model):
    """The runtime a turn hands Hermes' auxiliary tasks when this provider is the main one."""
    from hermes_cli.runtime_provider import resolve_runtime_provider

    runtime = resolve_runtime_provider(requested="github-copilot-compat", target_model=model)
    return {"model": model, "provider": "github-copilot-compat", "base_url": runtime["base_url"],
            "api_key": runtime["api_key"], "api_mode": runtime["api_mode"]}


def test_the_session_title_of_a_ws_model_comes_over_the_websocket(fake, auxiliary):
    from agent.title_generator import generate_title

    fake.scenario.catalog = sample_catalog()
    fake.scenario.ws_frames = text_events('{"title": "Favourite colour"}')

    title = generate_title("Remember that my favourite colour is teal.", main_runtime=main_runtime("gpt-6-luna-ws"))

    assert title == "Favourite colour"
    frame = fake.requests("GET", "/responses")[0].body
    assert (frame["type"], frame["model"], frame["initiator"]) == ("response.create", "gpt-6-luna", "agent")
    assert fake.requests("POST", "/chat/completions") == []


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_an_auxiliary_task_on_a_ws_model_answers_from_the_websocket(fake, auxiliary, mode):
    fake.scenario.catalog = sample_catalog()
    fake.scenario.ws_frames = text_events("the summary")
    request = dict(task="compression", messages=[{"role": "user", "content": "summarise this"}],
                   main_runtime=main_runtime("gpt-6-luna-ws"))

    if mode == "sync":
        response = auxiliary.call_llm(**request)
    else:
        response = asyncio.run(auxiliary.async_call_llm(**request))

    assert response.choices[0].message.content == "the summary"
    assert fake.requests("GET", "/responses")[0].body["model"] == "gpt-6-luna"
    assert fake.requests("POST", "/chat/completions") == []


def test_a_copilot_failure_in_an_auxiliary_task_is_reported_with_its_reason_and_no_token(fake, auxiliary):
    from agent.title_generator import generate_title

    fake.scenario.catalog = sample_catalog()
    failed = {**RESPONSE, "status": "failed", "error": {"code": "server_error", "message": "The model failed."}}
    fake.scenario.ws_frames = [event("response.created", response={**RESPONSE, "status": "in_progress"}),
                               event("response.failed", response=failed)]
    failures = []

    title = generate_title("Remember that my favourite colour is teal.", main_runtime=main_runtime("gpt-6-luna-ws"),
                           failure_callback=lambda task, error: failures.append(str(error)))

    assert title is None
    assert len(failures) == 1 and "server_error" in failures[0] and "The model failed." in failures[0]
    assert FAKE_PAT not in failures[0] and FAKE_TOKEN_BEARER not in failures[0]


def test_a_claude_turns_opaque_reasoning_goes_back_with_the_next_request(fake):
    fake.scenario.catalog = sample_catalog()
    fake.scenario.chat_chunks = [
        chunk({"role": "assistant", "content": "", "reasoning_text": "thinking it over", "reasoning_opaque": "sealed-blob"}),
        chunk({"content": "first answer"}),
        chunk({}, "stop"),
    ]
    agent = agent_for(fake, "claude-haiku-5.5", "chat_completions")

    first = agent.run_conversation("first question")
    agent.run_conversation("second question", conversation_history=first["messages"])

    replayed = [m for m in fake.requests("POST", "/chat/completions")[1].body["messages"] if m["role"] == "assistant"]
    assert replayed and replayed[0]["reasoning_opaque"] == "sealed-blob"
    assert replayed[0]["reasoning_text"] == "thinking it over"
