"""The OpenAI client Hermes holds for this provider, and its async twin for Hermes' auxiliary tasks.

Hermes' auxiliary client asks a client class for its async counterpart through ``HERMES_ASYNC_CLIENT``; the
default rebuild would drop the transport and send the request to Copilot over plain HTTP. The twin here runs
the sync client in a worker thread, so both transports, the model ids and the levels behave the same.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from collections.abc import AsyncIterator, Iterable

import openai


class AsyncCompatClient:
    def __init__(self, sync_client: openai.OpenAI):
        self._sync = self._real_client = sync_client
        self.api_key, self.base_url = sync_client.api_key, sync_client.base_url
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))
        self.responses = SimpleNamespace(create=self._responses)

    async def _chat(self, **kwargs: Any) -> Any:
        return await self._call(self._sync.chat.completions.create, kwargs)

    async def _responses(self, **kwargs: Any) -> Any:
        return await self._call(self._sync.responses.create, kwargs)

    @staticmethod
    async def _call(create: Any, kwargs: dict[str, Any]) -> Any:
        result = await asyncio.to_thread(create, **kwargs)
        return _events(result) if kwargs.get("stream") else result

    async def close(self) -> None:
        await asyncio.to_thread(self._sync.close)


async def _events(stream: Iterable[Any]) -> AsyncIterator[Any]:
    iterator, done = iter(stream), object()
    try:
        while (item := await asyncio.to_thread(next, iterator, done)) is not done:
            yield item
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            await asyncio.to_thread(close)


class CompatClient(openai.OpenAI):
    HERMES_ASYNC_CLIENT = AsyncCompatClient
