"""The httpx transport that carries a Hermes OpenAI client to Copilot.

Chat Completions and every other request go to Copilot over HTTP. A Responses request goes over a
WebSocket and never over HTTP. Each request is signed with a current Copilot API token, so a long session
does not outlive the token it started with.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx

from .credentials import UnusableToken, identity_headers
from .payload import Rejected, prepare_chat, prepare_websocket_frame
from .session import CompatSession, UntrustedEndpoint
from .websocket import DEFAULT_CONNECT_TIMEOUT, OpenSockets, error_response, open_response_stream

WEBSOCKET_API_VERSION = "2025-05-01"
INITIATORS = ("agent", "user")
HANDSHAKE_EXCLUDED = frozenset(
    {
        "accept",
        "accept-encoding",
        "authorization",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "copilot-integration-id",
        "editor-version",
        "expect",
        "host",
        "keep-alive",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
HANDSHAKE_EXCLUDED_PREFIXES = ("sec-websocket-", "x-stainless-")


def _timeout(request: httpx.Request, name: str) -> float | None:
    timeouts = request.extensions.get("timeout")
    value = timeouts.get(name) if isinstance(timeouts, dict) else None
    return float(value) if isinstance(value, (int, float)) else None


def _read_object(request: httpx.Request) -> dict[str, Any]:
    try:
        body = json.loads(request.read())
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise Rejected("The request body is not a JSON object", "invalid_request_body")
    return body


def handshake_headers(request: httpx.Request, bearer: str) -> dict[str, str]:
    headers = {
        name: value
        for name, value in request.headers.items()
        if name.lower() not in HANDSHAKE_EXCLUDED and not name.lower().startswith(HANDSHAKE_EXCLUDED_PREFIXES)
    }
    headers.update(
        {
            **identity_headers(bearer),
            "Authorization": f"Bearer {bearer}",
            "X-GitHub-Api-Version": WEBSOCKET_API_VERSION,
            "OpenAI-Intent": "conversation-edits",
            "X-Interaction-Type": "conversation-edits",
            "X-Request-Id": str(uuid.uuid4()),
            "X-Agent-Task-Id": str(uuid.uuid4()),
            "X-Interaction-Id": str(uuid.uuid4()),
        }
    )
    return headers


class CompatTransport(httpx.BaseTransport):
    def __init__(self, session: CompatSession):
        self.session = session
        self.sockets = OpenSockets()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            if request.method == "POST":
                path = request.url.path.rstrip("/")
                if path.endswith("/responses"):
                    return self._responses(request)
                if path.endswith("/chat/completions"):
                    return self._send(request, json.dumps(prepare_chat(_read_object(request), self.session.catalog())))
            return self._send(request)
        except Rejected as rejected:
            return error_response(rejected.status, str(rejected), rejected.code)
        except UntrustedEndpoint as refused:
            return error_response(400, str(refused), "untrusted_copilot_endpoint")
        except UnusableToken as refused:
            return error_response(401, str(refused), "unsupported_github_token")

    def close(self) -> None:
        self.sockets.close_all()
        self.session.close()

    def _send(self, request: httpx.Request, body: str | None = None) -> httpx.Response:
        response = self._send_once(request, body, force_token=False)
        if response.status_code != 401:
            return response
        response.close()
        return self._send_once(request, body, force_token=True)

    def _send_once(self, request: httpx.Request, body: str | None, *, force_token: bool) -> httpx.Response:
        token = self.session.api_token(force=force_token)
        origin = self.session.origin(token)
        headers = httpx.Headers(request.headers)
        # Hermes built the client's headers from its own key, which need not be the token sent here.
        headers.update(identity_headers(token.value))
        headers["Authorization"] = f"Bearer {token.value}"
        content: bytes = body.encode() if body is not None else request.read()
        # The request may move to another host (the account's endpoint): httpx sets Host and length anew.
        headers.pop("host", None)
        headers.pop("content-length", None)
        outgoing = httpx.Request(
            request.method,
            request.url.copy_with(scheme=origin.scheme, host=origin.host, port=origin.port),
            headers=headers,
            content=content,
            extensions=request.extensions,
        )
        sent = self.session.http.send(outgoing, stream=True)
        return httpx.Response(sent.status_code, headers=sent.headers, stream=sent.stream, extensions=sent.extensions)

    def _responses(self, request: httpx.Request) -> httpx.Response:
        initiator = request.headers.get("x-initiator", "agent").lower()
        frame = json.dumps(
            prepare_websocket_frame(
                _read_object(request), initiator if initiator in INITIATORS else "agent", self.session.catalog()
            )
        )
        connect_timeout = _timeout(request, "connect")
        for force_token in (False, True):
            token = self.session.api_token(force=force_token)
            origin = self.session.origin(token)
            response = open_response_stream(
                f"{origin.ws_base}{request.url.path}",
                handshake_headers(request, token.value),
                frame,
                self.sockets,
                request,
                connect_timeout=connect_timeout if connect_timeout is not None else DEFAULT_CONNECT_TIMEOUT,
                read_timeout=_timeout(request, "read"),
            )
            if response.status_code != 401 or force_token:
                return response
            response.close()
        raise AssertionError("unreachable")


def build_http_client(session: CompatSession) -> httpx.Client:
    return httpx.Client(transport=CompatTransport(session), timeout=httpx.Timeout(600.0, connect=15.0))
