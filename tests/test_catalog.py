"""The catalog table: which models are served, on which transport, with which levels and context sizes."""

from __future__ import annotations

import importlib

from catalogs import CHAT, WS, catalog, model, sample_catalog

catalog_module = importlib.import_module("copilot_compat.catalog")
parse = catalog_module.parse_catalog


def test_chat_models_are_listed_by_their_catalog_id_and_ws_models_get_the_ws_suffix():
    ids = parse(sample_catalog()).picker_ids

    assert "claude-haiku-5.5" in ids
    assert "gemini-3.8-flash" in ids
    assert "gpt-6-luna-ws" in ids
    assert "gpt-6-luna" not in ids


def test_a_model_that_advertises_both_transports_gets_both_entries():
    both = parse(catalog(model("dual", [*CHAT, "ws:/responses"]))).picker_ids

    assert both == ["dual", "dual-ws"]


def test_a_model_with_neither_transport_is_left_out():
    ids = parse(sample_catalog()).picker_ids

    assert not any(i.startswith(("grok-4.6", "text-embedding")) for i in ids)


def test_a_model_that_lists_responses_has_no_chat_completions_entry():
    # supported_endpoints as Copilot Business listed them on December 4, 2026 (Pi extension issue #11),
    # where Chat Completions answered both MAI Code 2 models with a 400.
    listed = parse(catalog(
        model("mai-code-2", ["/chat/completions", "/responses"]),
        model("mai-code-2-flash", ["/chat/completions", "/responses"]),
        model("gpt-6-luna", ["/chat/completions", "/responses", "ws:/responses"]),
        model("gemini-3.8-flash", ["/chat/completions"]),
    )).picker_ids

    assert listed == ["gpt-6-luna-ws", "gemini-3.8-flash"]


def test_a_model_the_policy_disables_or_without_tool_calls_is_left_out():
    ids = parse(sample_catalog()).picker_ids

    assert not any(i.startswith(("gpt-denied", "gpt-no-tools")) for i in ids)


def test_a_model_without_a_policy_is_served():
    assert "gpt-5.4-nano-ws" in parse(sample_catalog()).picker_ids


def test_a_contradictory_duplicate_cannot_add_a_denied_model_back():
    result = parse(catalog(model("m", CHAT, state="disabled"), model("m", CHAT)))

    assert result.picker_ids == []


def test_a_disabled_duplicate_removes_a_model_listed_before_it():
    result = parse(catalog(model("m", CHAT), model("m", CHAT, state="disabled")))

    assert result.picker_ids == []


def test_a_payload_that_is_not_a_catalog_lists_nothing():
    for payload in (None, [], {"data": "x"}, {"data": [1, None, {"id": 3}, {"id": ""}]}):
        assert parse(payload).picker_ids == []


def test_efforts_are_the_levels_the_catalog_declares_for_the_model_behind_a_picker_id():
    result = parse(sample_catalog())

    assert result.efforts("claude-haiku-5.5") == ("low", "medium", "high", "xhigh", "max")
    assert result.efforts("claude-haiku-5.5-long") == ("low", "medium", "high", "xhigh", "max")
    assert result.efforts("gpt-6-luna-ws") == ("none", "low", "medium", "high", "xhigh", "max")
    assert result.efforts("claude-haiku-4.5") == ()
    assert result.efforts("unknown") == ()


def test_levels_that_are_not_a_list_of_strings_are_not_declared():
    payload = catalog(model("m", CHAT, efforts=["low", 3]))  # type: ignore[list-item]

    assert parse(payload).efforts("m") == ()


def test_a_model_whose_recommended_size_is_smaller_has_a_long_entry_with_the_whole_budget():
    result = parse(sample_catalog())

    assert result.context_length("claude-haiku-5.5") == 100_000
    assert result.context_length("claude-haiku-5.5-long") == 872_000
    assert "claude-haiku-5.5-long" in result.picker_ids


def test_the_whole_budget_leaves_room_for_the_reply():
    result = parse(sample_catalog())

    assert result.context_length("gpt-6-luna-ws") == 872_000
    assert result.context_length("gemini-3.8-flash") == 983_040
    assert result.context_length("claude-haiku-4.5") == 136_000


def test_a_model_with_no_smaller_recommended_size_has_a_single_entry():
    ids = parse(sample_catalog()).picker_ids

    assert "claude-haiku-4.5-long" not in ids
    assert "gpt-6-luna-ws-long" not in ids


def test_a_ws_long_entry_runs_on_the_ws_transport_with_the_whole_budget():
    payload = catalog(model("w", WS, recommended=200_000, context=1_000_000))
    result = parse(payload)

    assert result.route("w-ws-long") == catalog_module.Route("w", "ws", True)
    assert result.context_length("w-ws") == 200_000
    assert result.context_length("w-ws-long") == 872_000


def test_an_earlier_catalog_that_spells_the_recommended_size_max_prompt_tokens_is_read():
    item = model("m", CHAT)
    item["billing"]["token_prices"]["default"] = {"max_prompt_tokens": 150_000}

    assert parse(catalog(item)).context_length("m") == 150_000


def test_a_model_with_no_limits_has_no_context_size():
    assert parse(catalog(model("m", CHAT, context=None, prompt=None, output=None))).context_length("m") is None


def test_routes_name_the_wire_id_and_the_transport():
    result = parse(sample_catalog())

    assert result.route("gpt-6-luna-ws") == catalog_module.Route("gpt-6-luna", "ws")
    assert result.route("claude-haiku-5.5-long") == catalog_module.Route("claude-haiku-5.5", "chat", True)


def test_an_id_the_catalog_does_not_list_is_read_by_its_suffixes():
    cold = catalog_module.Catalog()

    assert cold.route("gpt-6-luna-ws") == catalog_module.Route("gpt-6-luna", "ws")
    assert cold.route("gpt-6-luna-ws-long") == catalog_module.Route("gpt-6-luna", "ws", True)
    assert cold.route("claude-sonnet-5.5") == catalog_module.Route("claude-sonnet-5.5", "chat")
