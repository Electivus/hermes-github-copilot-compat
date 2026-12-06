"""What leaves for Copilot: the request bodies, rewritten for the model's route and the catalog's levels.

Pure: no I/O. ``prepare_chat`` and ``prepare_websocket_frame`` take the body the OpenAI SDK built for a
picker id and return the body Copilot takes, or raise ``Rejected`` for a request that must not be sent.
"""

from __future__ import annotations

from typing import Any
from collections.abc import Mapping

from .catalog import Catalog


class Rejected(Exception):
    """A request this provider refuses to send. ``status`` is the HTTP status it is answered with."""

    def __init__(self, message: str, code: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _model_of(body: Mapping[str, Any]) -> str:
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise Rejected("The request names no model", "model_required")
    return model


def prepare_chat(body: Mapping[str, Any], catalog: Catalog) -> dict[str, Any]:
    """A Chat Completions body for the model's Copilot id, with ``reasoning_effort`` only when declared.

    A level the catalog does not declare for the model is dropped, never rounded to a declared one:
    Copilot answers a level outside the declared ones with a 400.
    """
    model = _model_of(body)
    route = catalog.route(model)
    if route.transport != "chat":
        raise Rejected(
            f"{model} runs over the Responses WebSocket and is not served on Chat Completions",
            "model_transport_mismatch",
        )
    prepared = dict(body)
    prepared["model"] = route.wire_id
    if "reasoning_effort" in prepared and prepared["reasoning_effort"] not in catalog.efforts(model):
        del prepared["reasoning_effort"]
    return prepared


def prepare_websocket_frame(body: Mapping[str, Any], initiator: str, catalog: Catalog) -> dict[str, Any]:
    """The ``response.create`` frame for a streaming Responses body.

    The frame carries no ``stream`` and no ``previous_response_id`` (each request opens its own socket),
    and ``reasoning.effort`` only when the catalog declares it for the model.
    """
    if body.get("stream") is not True:
        raise Rejected("Copilot WebSocket requires a streaming Responses request", "stream_required")
    model = _model_of(body)
    route = catalog.route(model)
    if route.transport != "ws":
        raise Rejected(f"{model} has no Responses WebSocket route. Use its -ws entry", "model_transport_mismatch")
    frame = {key: value for key, value in body.items() if key not in ("stream", "previous_response_id")}
    reasoning = frame.get("reasoning")
    if isinstance(reasoning, dict) and "effort" in reasoning and reasoning["effort"] not in catalog.efforts(model):
        frame["reasoning"] = {key: value for key, value in reasoning.items() if key != "effort"}
    frame.update({"type": "response.create", "model": route.wire_id, "initiator": initiator})
    return frame
