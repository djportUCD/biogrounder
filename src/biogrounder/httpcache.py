"""Answers from outside services, kept for a while and shared between identical requests in flight."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Hashable
from typing import Any


class RequestCache:
    """Keeps answers for `ttl` seconds (so a long-running server still sees ontology updates) and,
    when the same request is already on its way, waits for that one instead of sending it twice."""

    def __init__(self, ttl: float = 24 * 3600, max_items: int = 5000):
        self.ttl, self.max_items = ttl, max_items
        self._data: dict[Hashable, tuple[float, Any]] = {}
        self._inflight: dict[Hashable, asyncio.Future] = {}

    async def get(self, key: Hashable, fetch: Callable[[], Awaitable[Any]]) -> Any:
        hit = self._data.get(key)
        if hit is not None and time.monotonic() - hit[0] < self.ttl:
            return hit[1]
        task = self._inflight.get(key)
        if task is None or task.get_loop() is not asyncio.get_running_loop():
            task = asyncio.ensure_future(fetch())
            self._inflight[key] = task
            task.add_done_callback(lambda t, k=key: self._done(k, t))
        return await asyncio.shield(task)  # one caller giving up does not cancel it for the others

    def come_from(self, key: Hashable) -> str:
        """Where `get` would take the answer from now: for the record of a run."""
        hit = self._data.get(key)
        if hit is not None and time.monotonic() - hit[0] < self.ttl:
            return "memory"
        return "a request already on its way" if key in self._inflight else "the source"

    def _done(self, key: Hashable, task: asyncio.Future) -> None:
        if self._inflight.get(key) is task:
            del self._inflight[key]
        if task.cancelled() or task.exception() is not None:  # errors are not cached
            return
        while len(self._data) >= self.max_items:  # drop the oldest
            self._data.pop(next(iter(self._data)))
        self._data[key] = (time.monotonic(), task.result())

    def clear(self) -> None:
        self._data.clear()


# Keep connections open between the tool calls of an AI client (it often thinks for more than
# httpx's default 5 s), so each call does not pay a new TLS handshake.
def client_limits():
    import httpx

    return httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=60)
