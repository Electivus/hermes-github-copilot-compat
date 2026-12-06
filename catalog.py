"""Copilot's ``/models`` catalog as a table of the models this provider serves.

Pure: no I/O and no Hermes imports. ``parse_catalog`` turns the payload into a ``Catalog``;
every other module asks the ``Catalog`` which ids exist, which transport an id uses, which
``reasoning_effort`` levels Copilot declares for it and how large its context is.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal
from collections.abc import Mapping

CHAT_ENDPOINT = "/chat/completions"
RESPONSES_ENDPOINT = "/responses"
WS_ENDPOINT = "ws:/responses"
WS_SUFFIX = "-ws"
LONG_SUFFIX = "-long"
DEFAULT_OUTPUT_TOKENS = 4096

Transport = Literal["chat", "ws"]


@dataclass(frozen=True)
class ContextWindow:
    """``full`` is the whole prompt budget; ``recommended`` is Copilot's default size when smaller."""

    full: int
    recommended: int | None = None


@dataclass(frozen=True)
class CatalogModel:
    id: str
    name: str
    chat: bool
    ws: bool
    efforts: tuple[str, ...]
    window: ContextWindow | None


@dataclass(frozen=True)
class Route:
    """What a picker id stands for: the Copilot model id on the wire and the transport that carries it."""

    wire_id: str
    transport: Transport
    long: bool = False


@dataclass(frozen=True)
class Catalog:
    models: Mapping[str, CatalogModel] = field(default_factory=dict)
    routes: Mapping[str, Route] = field(default_factory=dict)

    @property
    def picker_ids(self) -> list[str]:
        return list(self.routes)

    def route(self, model_id: str) -> Route:
        """The route of a picker id. An id the catalog does not list is read by its suffixes."""
        return self.routes.get(model_id) or route_from_suffix(model_id)

    def efforts(self, model_id: str) -> tuple[str, ...]:
        """The ``reasoning_effort`` levels Copilot declares for the model behind a picker id; empty when none."""
        model = self.models.get(self.route(model_id).wire_id)
        return model.efforts if model else ()

    def context_length(self, model_id: str) -> int | None:
        route = self.routes.get(model_id)
        model = self.models.get(route.wire_id) if route else None
        if not route or not model or not model.window:
            return None
        window = model.window
        if route.long:
            return window.full
        return window.recommended or window.full


def route_from_suffix(model_id: str) -> Route:
    """Read ``-long`` and ``-ws`` off an id when no catalog lists it, so a cold cache still picks the transport."""
    wire_id, long = model_id, False
    if wire_id.endswith(LONG_SUFFIX):
        wire_id, long = wire_id[: -len(LONG_SUFFIX)], True
    if wire_id.endswith(WS_SUFFIX):
        return Route(wire_id[: -len(WS_SUFFIX)], "ws", long)
    return Route(wire_id, "chat", long)


def _record(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _strings(value: Any) -> tuple[str, ...]:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return ()


def _positive(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value > 0 else None


def _context_window(item: Mapping[str, Any]) -> ContextWindow | None:
    """VS Code's rule: the whole prompt budget leaves room for the reply inside the context window.

    A model that bills a long-context tier gets its whole window as the base. The recommended size is
    the first price tier's prompt limit, which an earlier catalog spelled ``context_max``.
    """
    limits = _record(_record(item.get("capabilities")).get("limits"))
    prices = _record(_record(item.get("billing")).get("token_prices"))
    context_window = _positive(limits.get("max_context_window_tokens"))
    if "long_context" in prices and context_window is not None:
        base = context_window
    else:
        base = _positive(limits.get("max_prompt_tokens")) or context_window
    if base is None:
        return None
    output = int(min(_positive(limits.get("max_output_tokens")) or DEFAULT_OUTPUT_TOKENS, base * 0.15))
    full = min(base, (context_window if context_window is not None else base + output) - output)
    if full <= 0:
        return None
    tier = _record(prices.get("default"))
    recommended = _positive(tier.get("max_prompt_tokens")) or _positive(tier.get("context_max"))
    if recommended is not None and recommended < full:
        return ContextWindow(full, recommended)
    return ContextWindow(full)


def parse_catalog(payload: Any) -> Catalog:
    """Read a ``/models`` payload.

    A model is served on Chat Completions when it advertises ``/chat/completions`` and not ``/responses``,
    and gets a ``-ws`` entry when it advertises ``ws:/responses``. A model that a policy disables or that
    has no tool calls is left out, and a contradictory duplicate cannot add it back.
    """
    data = _record(payload).get("data")
    denied: set[str] = set()
    models: dict[str, CatalogModel] = {}
    for raw in data if isinstance(data, list) else []:
        item = _record(raw)
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        supports = _record(_record(item.get("capabilities")).get("supports"))
        if _record(item.get("policy")).get("state") == "disabled" or supports.get("tool_calls") is False:
            denied.add(model_id)
            models.pop(model_id, None)
            continue
        if model_id in denied:
            continue
        endpoints = _strings(item.get("supported_endpoints"))
        # VS Code calls a model that lists /responses on the Responses API only. Copilot answers a Chat
        # Completions request to such a model (mai-code-2, mai-code-2-flash) with a 400.
        chat = CHAT_ENDPOINT in endpoints and RESPONSES_ENDPOINT not in endpoints
        ws = WS_ENDPOINT in endpoints
        if not (chat or ws):
            continue
        name = item.get("name")
        models[model_id] = CatalogModel(
            id=model_id,
            name=name if isinstance(name, str) and name else model_id,
            chat=chat,
            ws=ws,
            efforts=_strings(supports.get("reasoning_effort")),
            window=_context_window(item),
        )
    return Catalog(models=models, routes=_routes(models))


def _routes(models: Mapping[str, CatalogModel]) -> dict[str, Route]:
    routes: dict[str, Route] = {}
    for model in models.values():
        variants: list[tuple[str, Transport]] = [(model.id, "chat")] if model.chat else []
        if model.ws:
            variants.append((model.id + WS_SUFFIX, "ws"))
        for picker_id, transport in variants:
            routes[picker_id] = Route(model.id, transport)
            if model.window and model.window.recommended is not None:
                routes[picker_id + LONG_SUFFIX] = Route(model.id, transport, long=True)
    return routes
