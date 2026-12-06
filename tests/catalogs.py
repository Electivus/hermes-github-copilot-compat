"""Catalog payloads in the shape Copilot's ``/models`` answers, built from a few fields per model."""

from __future__ import annotations

from typing import Any

CHAT = ["/chat/completions"]
WS = ["/responses", "ws:/responses"]


def model(
    model_id: str,
    endpoints: list[str] | None,
    *,
    efforts: list[str] | None = None,
    state: str | None = "enabled",
    tool_calls: bool | None = True,
    context: int | None = 1_000_000,
    prompt: int | None = 936_000,
    output: int | None = 128_000,
    recommended: int | None = None,
    long_context_tier: bool = True,
    name: str | None = None,
) -> dict[str, Any]:
    supports: dict[str, Any] = {}
    if tool_calls is not None:
        supports["tool_calls"] = tool_calls
    if efforts is not None:
        supports["reasoning_effort"] = efforts
    limits = {
        key: value
        for key, value in {
            "max_context_window_tokens": context,
            "max_prompt_tokens": prompt,
            "max_output_tokens": output,
        }.items()
        if value is not None
    }
    default_tier: dict[str, Any] = {"input_price": 1}
    if recommended is not None:
        default_tier["context_max"] = recommended
    prices: dict[str, Any] = {"default": default_tier}
    if long_context_tier:
        prices["long_context"] = {"input_price": 5}
    item: dict[str, Any] = {
        "id": model_id,
        "name": name or model_id.title(),
        "billing": {"token_prices": prices},
        "capabilities": {"limits": limits, "supports": supports},
    }
    if state is not None:
        item["policy"] = {"state": state}
    if endpoints is not None:
        item["supported_endpoints"] = endpoints
    return item


def catalog(*items: dict[str, Any]) -> dict[str, Any]:
    return {"object": "list", "data": list(items)}


def sample_catalog() -> dict[str, Any]:
    """The cases the provider tells apart, with the numbers a real catalog reported in December 2026."""
    return catalog(
        model("claude-haiku-5.5", CHAT, efforts=["low", "medium", "high", "xhigh", "max"], recommended=100_000),
        model("claude-haiku-4.5", CHAT, context=200_000, prompt=136_000, output=64_000, long_context_tier=False),
        model("gemini-3.8-flash", CHAT, efforts=["low", "medium", "high"], context=1_048_576, prompt=983_040, output=65_536),
        model("gpt-6-luna", WS, efforts=["none", "low", "medium", "high", "xhigh", "max"], context=1_000_000, prompt=872_000),
        model("gpt-5.4-nano", WS, efforts=["none", "low", "medium", "high"], state=None, context=400_000, prompt=272_000, long_context_tier=False),
        model("mai-code-2-flash", ["/chat/completions", "/responses"], efforts=["low", "medium"], long_context_tier=False),
        model("grok-4.6", ["/responses"], efforts=["low"], long_context_tier=False),
        model("gpt-denied", CHAT, state="disabled"),
        model("gpt-no-tools", CHAT, tool_calls=False),
        model("text-embedding-3-small", None, tool_calls=None, context=None, prompt=None, output=None),
    )
