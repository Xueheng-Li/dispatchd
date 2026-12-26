"""Coalescing in-process event bus backing SSE /v1/events subscribers.

Snapshot updates (``tasks``) are coalesced within 0.5 s while discrete events
(``task.event``, ``task.trace``, ``prefs``) are published immediately. Each
subscriber holds a bounded queue that drops the oldest entry on overflow.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("dispatchd.bus")

CLOSED = "__closed__"


class EventBus:
    """Fan-out event bus with snapshot coalescing and clean shutdown signaling."""

    def __init__(
        self,
        snapshot: Callable[[], dict[str, Any]],
        *,
        coalesce: float = 0.5,
        maxsize: int = 200,
    ) -> None:
        self._snapshot = snapshot
        self._coalesce = coalesce
        self._maxsize = maxsize
        self._subs: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()
        self._flush_task: asyncio.Task[Any] | None = None
        self.closed = False

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(self._maxsize)
        self._subs.add(q)
        if self.closed:
            q.put_nowait((CLOSED, {}))
        return q

    def close(self) -> None:
        """Signal all SSE subscribers to exit so HTTP servers can shut down cleanly."""
        self.closed = True
        for q in list(self._subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait((CLOSED, {}))

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subs.discard(q)

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        if self.closed:
            return
        for q in list(self._subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait((event, data))

    def mark_dirty(self) -> None:
        """Schedule a coalesced ``tasks`` snapshot frame within ``self._coalesce`` s."""
        if self._flush_task is not None and not self._flush_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._flush_task = loop.create_task(self._flush())

    async def _flush(self) -> None:
        await asyncio.sleep(self._coalesce)
        if not self._subs:
            return
        try:
            snap = self._snapshot()
        except Exception:  # noqa: BLE001
            logger.exception("failed to build coalesced task snapshot")
            return
        self.publish("tasks", snap)

    async def aclose(self) -> None:
        if self._flush_task is not None:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._flush_task
