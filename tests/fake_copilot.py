"""A fake Copilot: HTTP and WebSocket on one loopback port, recording every request it gets.

``/copilot_internal/v2/token`` (the token exchange), ``/models``, ``/chat/completions`` and ``/responses``.
A scenario is plain data set on the server before a request: the catalog, the frames a WebSocket plays, an
HTTP error to answer. Nothing here reaches a network beyond the loopback interface.
"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web

FAKE_TOKEN_BEARER = "tid=fake-api-token"
CLOSE = {"Connection": "close"}


@dataclass
class Seen:
    method: str
    path: str
    headers: dict[str, str]
    body: Any = None


@dataclass
class Scenario:
    catalog: dict[str, Any] = field(default_factory=lambda: {"data": []})
    exchange_status: int = 200
    exchange_body: dict[str, Any] | None = None
    models_status: int = 200
    models_gate: threading.Event | None = None
    chat_status: int = 200
    chat_error: dict[str, Any] | None = None
    chat_chunks: list[dict[str, Any]] = field(default_factory=list)
    chat_reply: dict[str, Any] | None = None
    chat_unauthorized_once: bool = False
    ws_handshake_status: int | None = None
    ws_unauthorized_once: bool = False
    ws_frames: list[Any] = field(default_factory=list)
    # Frames for the next sockets, one list per socket in order; ``ws_frames`` once they run out.
    ws_frames_per_socket: list[list[Any]] = field(default_factory=list)
    ws_close_after_frames: bool = True
    ws_hold: bool = False


class FakeCopilot:
    def __init__(self) -> None:
        self.scenario = Scenario()
        self.seen: list[Seen] = []
        self.ws_closed = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._runner: web.AppRunner | None = None
        self.port = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def requests(self, method: str, path: str) -> list[Seen]:
        return [seen for seen in self.seen if seen.method == method and seen.path == path]

    def start(self) -> "FakeCopilot":
        self._thread.start()
        assert self._ready.wait(10), "the fake Copilot did not start"
        return self

    def stop(self) -> None:
        if self._runner is not None:
            asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        app = web.Application()
        app.router.add_get("/copilot_internal/v2/token", self._exchange)
        app.router.add_get("/models", self._models)
        app.router.add_post("/chat/completions", self._chat)
        app.router.add_route("*", "/responses", self._responses)

        async def start() -> None:
            self._runner = web.AppRunner(app)
            await self._runner.setup()
            site = web.TCPSite(self._runner, "127.0.0.1", 0)
            await site.start()
            self.port = self._runner.addresses[0][1]

        self._loop.run_until_complete(start())
        self._ready.set()
        self._loop.run_forever()
        self._loop.close()

    async def _record(self, request: web.Request, *, json_body: bool = False) -> Seen:
        body = None
        if json_body and request.can_read_body:
            body = json.loads(await request.text())
        seen = Seen(request.method, request.path, {k.lower(): v for k, v in request.headers.items()}, body)
        self.seen.append(seen)
        return seen

    async def _exchange(self, request: web.Request) -> web.Response:
        await self._record(request)
        if self.scenario.exchange_status != 200:
            return web.Response(status=self.scenario.exchange_status, text="refused")
        body = self.scenario.exchange_body or {"token": FAKE_TOKEN_BEARER, "expires_at": 4_000_000_000}
        return web.json_response(body)

    async def _models(self, request: web.Request) -> web.Response:
        await self._record(request)
        if self.scenario.models_gate is not None:
            await asyncio.get_running_loop().run_in_executor(None, self.scenario.models_gate.wait, 10)
        if self.scenario.models_status != 200:
            return web.Response(status=self.scenario.models_status, text="no")
        return web.json_response(self.scenario.catalog)

    async def _chat(self, request: web.Request) -> web.StreamResponse:
        seen = await self._record(request, json_body=True)
        if self.scenario.chat_unauthorized_once:
            self.scenario.chat_unauthorized_once = False
            return web.Response(status=401, text="expired")
        if self.scenario.chat_error is not None:
            return web.json_response(self.scenario.chat_error, status=self.scenario.chat_status)
        if not self._serves_chat(seen.body.get("model")):
            # What catalog.py reads off the catalog: Copilot answers a model that lists /responses, or that does
            # not list /chat/completions, with a 400 on Chat Completions. The body is this fake's, not Copilot's.
            error = {"message": "model is not supported on /chat/completions", "code": "unsupported_api_for_model"}
            return web.json_response({"error": error}, status=400)
        if not seen.body.get("stream"):
            return web.json_response(self.scenario.chat_reply or {})
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        for chunk in self.scenario.chat_chunks:
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    def _serves_chat(self, model: Any) -> bool:
        for item in self.scenario.catalog.get("data", []):
            if item.get("id") == model and "supported_endpoints" in item:
                endpoints = item["supported_endpoints"] or []
                return "/chat/completions" in endpoints and "/responses" not in endpoints
        return True

    async def _responses(self, request: web.Request) -> web.StreamResponse:
        await self._record(request)
        if request.headers.get("upgrade", "").lower() != "websocket":
            return web.Response(status=404, text="no http responses")
        if self.scenario.ws_unauthorized_once:
            self.scenario.ws_unauthorized_once = False
            return web.Response(status=401, text="expired", headers=CLOSE)
        if self.scenario.ws_handshake_status is not None:
            return web.Response(status=self.scenario.ws_handshake_status, text="refused", headers=CLOSE)
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        message = await socket.receive()
        if message.type == WSMsgType.TEXT:
            self.seen[-1].body = json.loads(message.data)
            queued = self.scenario.ws_frames_per_socket
            for frame in queued.pop(0) if queued else self.scenario.ws_frames:
                await socket.send_str(frame if isinstance(frame, str) else json.dumps(frame))
            if self.scenario.ws_hold:
                async for _ in socket:
                    pass
            elif self.scenario.ws_close_after_frames:
                await socket.close()
        self.ws_closed.set()
        return socket
