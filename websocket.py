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
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus, InvalidURI
from websockets.sync.client import ClientConnection, connect

MAX_FRAME_BYTES = 32 * 1024 * 1024
DEFAULT_CONNECT_TIMEOUT = 15.0
CLOSE_TIMEOUT = 2.0
TERMINAL_EVENTS = frozenset({"response.completed", "response.incomplete", "response.failed"})
MAX_ERROR_MESSAGE = 500
_NEWLINES = re.compile(r"\r\n|\r|\n")


def _status_of(message: Mapping[str, Any]) -> int:
    for key in ("status", "status_code"):
        value = message.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 400 <= value <= 599:
            return value
    return 400


def error_response(status: int, message: str, code: str | None = None, kind: str | None = None) -> httpx.Response:
    """An HTTP error the OpenAI SDK raises as an API status error, so Hermes classifies it as it would a REST one."""
    error = {"message": message[:MAX_ERROR_MESSAGE], "code": code, "type": kind}
    return httpx.Response(status, json={"error": error}, headers={"content-type": "application/json"})


def _error_frame_response(message: Mapping[str, Any]) -> httpx.Response:
    nested = message.get("error")
    detail: Mapping[str, Any] = nested if isinstance(nested, dict) else message
    text, code, kind = (detail.get(key) for key in ("message", "code", "type"))
    return error_response(
        _status_of(message),
        text if isinstance(text, str) else "Copilot WebSocket returned an error",
        code if isinstance(code, str) else None,
        kind if isinstance(kind, str) else None,
    )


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
    """The body of a response: each frame the socket delivers, as one event, until a terminal one."""

    def __init__(self, socket: ClientConnection, first: str, read_timeout: float | None, sockets: OpenSockets):
        self._socket = socket
        self._pending: str | None = first
        self._read_timeout = read_timeout
        self._sockets = sockets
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
                    raise httpx.ReadError(_error_frame_text(message))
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


def _error_frame_text(message: Mapping[str, Any]) -> str:
    body = _error_frame_response(message).json()["error"]
    code = f" ({body['code']})" if body.get("code") else ""
    return f"Copilot WebSocket error{code}: {body['message']}"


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
    *,
    connect_timeout: float | None = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float | None = None,
) -> httpx.Response:
    """Send ``frame`` on a new socket to ``url`` and return the answer as an event stream.

    A handshake the server refuses, or an error frame before any event, becomes an HTTP error response with
    that status. A socket that cannot be opened raises the matching ``httpx`` transport error.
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
        stream=SocketStream(socket, first, read_timeout, sockets),
    )


def _discard(sockets: OpenSockets, socket: ClientConnection) -> None:
    sockets.discard(socket)
    _close(socket)
