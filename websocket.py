"""One Responses request over a WebSocket, answered as the server-sent events the OpenAI SDK reads.

Copilot's ``ws:/responses`` takes a ``response.create`` frame and answers with the same events the HTTP
Responses API streams, as one JSON text frame each. This module opens a socket per request, sends the
frame and turns each answer into an ``httpx.Response`` whose body is the event stream. There is no HTTP
fallback: a socket that cannot open, or that closes before a terminal event, is an error.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any
from collections.abc import Iterator, Mapping

import httpx
import openai
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus, InvalidURI
from websockets.sync.client import ClientConnection, connect

MAX_FRAME_BYTES = 32 * 1024 * 1024
DEFAULT_CONNECT_TIMEOUT = 15.0
CLOSE_TIMEOUT = 2.0
TERMINAL_EVENTS = frozenset({"response.completed", "response.incomplete", "response.failed"})
MAX_ERROR_MESSAGE = 500
_NEWLINES = re.compile(r"\r\n|\r|\n")


# The status of an error frame that has none, from its ``code`` up to any ``:``, or else its ``type``. Most
# codes are those VS Code's Copilot Chat client names a kind of failure by: rate limit, quota, content filter,
# not found, request too large, bad request, service unavailable. Each gets the HTTP status of that failure.
# The rest are codes Copilot or OpenAI send with an HTTP status: ``model_not_supported`` and
# ``unsupported_api_for_model`` with 400, ``extension_blocked`` and OpenAI's ``rate_limit_exceeded`` with 429.
# ``invalid_request_error`` is the type of the request errors in OpenAI's WebSocket mode.
_STATUS_BY_CODE: dict[str, int] = {
    **dict.fromkeys(
        ("rate_limited", "user_model_rate_limited", "user_global_rate_limited", "integration_rate_limited",
         "model_overloaded", "agent_mode_limit_exceeded", "rate_limit_exceeded", "extension_blocked"),
        429,
    ),
    **dict.fromkeys(
        ("quota_exceeded", "free_quota_exceeded", "overage_limit_reached", "billing_not_configured",
         "additional_spend_limit_reached"),
        402,
    ),
    "content_filter": 422,
    "not_found": 404,
    "request_too_large": 413,
    **dict.fromkeys(("bad_request", "model_not_supported", "unsupported_api_for_model", "invalid_request_error"), 400),
    "service_unavailable": 503,
}
# Any other code is a server error, as that client reads it: a transient one is retried instead of ending the
# turn, and a permanent one costs the retries Hermes gives a 500.
UNKNOWN_ERROR_STATUS = 500
# Codes VS Code's client gives up on whose status alone Hermes retries: a 404 whose message names no model, and
# a 429. The response for such a frame without a status carries ``FINAL_REFUSAL`` in its extensions, and the
# provider's error classifier tells Hermes not to send the request again.
FINAL_CODES = frozenset({"not_found", "extension_blocked"})
FINAL_REFUSAL = "github_copilot_compat_final_refusal"


def _status_of(message: Mapping[str, Any], detail: Mapping[str, Any]) -> tuple[int, bool]:
    """The status of an error frame, and whether it is a refusal Hermes must not send again."""
    for key in ("status", "status_code"):
        value = message.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 400 <= value <= 599:
            return value, False
    for value in (detail.get("code"), detail.get("type")):
        name = value.split(":")[0] if isinstance(value, str) else None
        if name in _STATUS_BY_CODE:
            return _STATUS_BY_CODE[name], name in FINAL_CODES
    return UNKNOWN_ERROR_STATUS, False


def error_response(
    status: int,
    message: str,
    code: str | None = None,
    kind: str | None = None,
    request: httpx.Request | None = None,
    *,
    final: bool = False,
) -> httpx.Response:
    """An HTTP error the OpenAI SDK raises as an API status error, so Hermes classifies it as it would a REST one."""
    error = {"message": message[:MAX_ERROR_MESSAGE], "code": code, "type": kind}
    return httpx.Response(
        status,
        json={"error": error},
        headers={"content-type": "application/json"},
        request=request,
        extensions={FINAL_REFUSAL: True} if final else {},
    )


def _error_frame_response(message: Mapping[str, Any], request: httpx.Request | None = None) -> httpx.Response:
    nested = message.get("error")
    detail: Mapping[str, Any] = nested if isinstance(nested, dict) else message
    text, code, kind = (detail.get(key) for key in ("message", "code", "type"))
    status, final = _status_of(message, detail)
    return error_response(
        status,
        text if isinstance(text, str) else "Copilot WebSocket returned an error",
        code if isinstance(code, str) else None,
        kind if isinstance(kind, str) else None,
        request,
        final=final,
    )


_STATUS_ERRORS: dict[int, type[openai.APIStatusError]] = {
    400: openai.BadRequestError,
    401: openai.AuthenticationError,
    403: openai.PermissionDeniedError,
    404: openai.NotFoundError,
    409: openai.ConflictError,
    422: openai.UnprocessableEntityError,
    429: openai.RateLimitError,
}


def _status_error(response: httpx.Response) -> openai.APIStatusError:
    """The error the OpenAI SDK raises for ``response`` when it is the answer to the request."""
    status, body = response.status_code, response.json()
    kind = _STATUS_ERRORS.get(status) or (openai.InternalServerError if status >= 500 else openai.APIStatusError)
    return kind(f"Error code: {status} - {body}", response=response, body=body["error"])


def _parse_frame(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    return message if isinstance(message, dict) and isinstance(message.get("type"), str) else None


def _sse(raw: str) -> bytes:
    return f"data: {_NEWLINES.sub(chr(10) + 'data: ', raw)}\n\n".encode()


class OpenSockets:
    """The sockets a client has open, so that closing the client cancels the requests still reading."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sockets: set[ClientConnection] = set()

    def add(self, socket: ClientConnection) -> None:
        with self._lock:
            self._sockets.add(socket)

    def discard(self, socket: ClientConnection) -> None:
        with self._lock:
            self._sockets.discard(socket)

    def close_all(self) -> None:
        with self._lock:
            sockets, self._sockets = list(self._sockets), set()
        for socket in sockets:
            _close(socket)


def _close(socket: ClientConnection) -> None:
    try:
        socket.close()
    except Exception:
        pass


class SocketStream(httpx.SyncByteStream):
    """The body of a response: each frame the socket delivers, as one event, until a terminal one.

    An error frame is Copilot's answer to the request, not a broken read. It ends the body with the same API
    status error the SDK raises for that frame before the first event, so Hermes retries both alike.
    """

    def __init__(
        self,
        socket: ClientConnection,
        first: str,
        read_timeout: float | None,
        sockets: OpenSockets,
        request: httpx.Request,
    ):
        self._socket = socket
        self._pending: str | None = first
        self._read_timeout = read_timeout
        self._sockets = sockets
        self._request = request
        self._closed = threading.Event()

    def __iter__(self) -> Iterator[bytes]:
        try:
            while True:
                raw = self._pending if self._pending is not None else self._receive()
                self._pending = None
                message = _parse_frame(raw)
                if message is None or not isinstance(raw, str):
                    raise httpx.ReadError("Invalid Copilot WebSocket response frame")
                if message["type"] == "error":
                    raise _status_error(_error_frame_response(message, self._request))
                yield _sse(raw)
                if message["type"] in TERMINAL_EVENTS:
                    return
        finally:
            self.close()

    def _receive(self) -> str | bytes:
        try:
            return self._socket.recv(timeout=self._read_timeout)
        except TimeoutError:
            raise httpx.ReadTimeout("Copilot WebSocket timed out waiting for a frame") from None
        except ConnectionClosed:
            if self._closed.is_set():
                raise httpx.ReadError("Copilot WebSocket request was cancelled") from None
            raise httpx.ReadError("Copilot WebSocket closed before a terminal response") from None
        except OSError:
            raise httpx.ReadError("Copilot WebSocket network error") from None

    def close(self) -> None:
        self._closed.set()
        self._sockets.discard(self._socket)
        _close(self._socket)


class _NoDebugLogger(logging.LoggerAdapter):
    """The websockets logger without its DEBUG level, which prints every handshake header, Authorization too."""

    def isEnabledFor(self, level: int) -> bool:
        return level > logging.DEBUG and self.logger.isEnabledFor(level)


SOCKET_LOGGER = _NoDebugLogger(logging.getLogger("websockets.client"))


def open_response_stream(
    url: str,
    headers: Mapping[str, str],
    frame: str,
    sockets: OpenSockets,
    request: httpx.Request,
    *,
    connect_timeout: float | None = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float | None = None,
) -> httpx.Response:
    """Send ``frame`` on a new socket to ``url`` and return the answer to ``request`` as an event stream.

    A handshake the server refuses, or an error frame before any event, becomes an HTTP error response with
    that status; an error frame after it, the API status error for that response. A socket that cannot be
    opened, that closes before a terminal event or that sends a frame that is not an event raises the matching
    ``httpx`` transport error.
    """
    try:
        socket = connect(
            url,
            additional_headers=dict(headers),
            user_agent_header=None,
            open_timeout=connect_timeout,
            close_timeout=CLOSE_TIMEOUT,
            max_size=MAX_FRAME_BYTES,
            logger=SOCKET_LOGGER,
        )
    except InvalidStatus as error:
        status = error.response.status_code
        return error_response(status, f"Copilot WebSocket handshake refused with HTTP {status}", kind="websocket_handshake")
    except TimeoutError:
        raise httpx.ConnectTimeout("Copilot WebSocket handshake timed out") from None
    except (OSError, InvalidHandshake, InvalidURI):
        raise httpx.ConnectError("Could not open the Copilot WebSocket") from None

    sockets.add(socket)
    try:
        socket.send(frame)
        first = socket.recv(timeout=read_timeout)
    except TimeoutError:
        _discard(sockets, socket)
        raise httpx.ReadTimeout("Copilot WebSocket timed out waiting for the first frame") from None
    except (ConnectionClosed, OSError):
        _discard(sockets, socket)
        raise httpx.ReadError("Copilot WebSocket closed before a response") from None
    message = _parse_frame(first)
    if message is None or not isinstance(first, str):
        _discard(sockets, socket)
        raise httpx.ReadError("Invalid Copilot WebSocket response frame")
    if message["type"] == "error":
        _discard(sockets, socket)
        return _error_frame_response(message)
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=SocketStream(socket, first, read_timeout, sockets, request),
    )


def _discard(sockets: OpenSockets, socket: ClientConnection) -> None:
    sockets.discard(socket)
    _close(socket)
