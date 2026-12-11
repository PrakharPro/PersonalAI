from __future__ import annotations

import asyncio
import fnmatch
import inspect
import logging
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)


class Priority(IntEnum):
    """Event and subscriber dispatch priority (lower runs first)."""

    CRITICAL = 0
    HIGH = 25
    NORMAL = 50
    LOW = 100


@dataclass(frozen=True, slots=True)
class Event:
    """Immutable message dispatched through the EventBus."""

    topic: str
    payload: dict[str, Any] = field(default_factory=dict)
    source: str = "unknown"
    priority: int = Priority.NORMAL
    ts: float = field(default_factory=time.time)


EventHandler = Callable[[Event], Awaitable[Any] | Any]


@dataclass(slots=True)
class _Subscription:
    pattern: str
    handler: EventHandler
    priority: int
    name: str
    seq: int


class EventBus:
    """Asyncio event bus supporting fnmatch wildcards and per-handler crash isolation."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subs: list[_Subscription] = []
        self._seq: int = 0
        self._inflight: set[asyncio.Task[Any]] = set()
        self.error_count: int = 0

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Bind an asyncio event loop for cross-thread publishing."""
        self._loop = loop

    def subscribe(
        self,
        pattern: str,
        handler: EventHandler,
        *,
        priority: int = Priority.NORMAL,
        name: str | None = None,
    ) -> Callable[[], None]:
        """Register a handler for a topic or fnmatch pattern and return an unsubscribe callback."""
        self._seq += 1
        sub_name = name or getattr(handler, "__qualname__", repr(handler))
        sub = _Subscription(
            pattern=pattern,
            handler=handler,
            priority=int(priority),
            name=sub_name,
            seq=self._seq,
        )
        self._subs.append(sub)
        self._subs.sort(key=lambda item: (item.priority, item.seq))

        def _unsubscribe() -> None:
            try:
                self._subs.remove(sub)
            except ValueError:
                pass

        return _unsubscribe

    def _matching_subs(self, topic: str) -> list[_Subscription]:
        return [sub for sub in self._subs if fnmatch.fnmatchcase(topic, sub.pattern)]

    def emit_nowait(self, event: Event) -> int:
        """Schedule matching handlers as isolated tasks on the bound running loop."""
        loop = self._loop
        if loop is None:
            loop = asyncio.get_running_loop()
            self._loop = loop

        matches = self._matching_subs(event.topic)
        for sub in matches:
            task = loop.create_task(
                self._run_isolated(sub, event),
                name=f"bus:{sub.name}:{event.topic}",
            )
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)
        return len(matches)

    async def publish(self, event: Event) -> int:
        """Bind the running loop if needed and dispatch matching handlers."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        return self.emit_nowait(event)

    def publish_threadsafe(self, event: Event) -> None:
        """Safely dispatch an event from another OS thread (e.g., Win32 hook thread)."""
        loop = self._loop
        if loop is None or loop.is_closed():
            logger.warning("Dropping threadsafe event %s: event loop unavailable", event.topic)
            return
        try:
            loop.call_soon_threadsafe(self.emit_nowait, event)
        except RuntimeError as exc:
            logger.warning("Dropping threadsafe event %s: %s", event.topic, exc)

    async def _run_isolated(self, sub: _Subscription, event: Event) -> None:
        try:
            result = sub.handler(event)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            self.error_count += 1
            logger.exception(
                "Crash-isolated subscriber '%s' failed handling topic '%s'",
                sub.name,
                event.topic,
            )

    async def drain(self, timeout: float = 2.0) -> None:
        """Wait up to timeout seconds for currently in-flight handler tasks to complete."""
        if not self._inflight:
            return
        pending = list(self._inflight)
        done, not_done = await asyncio.wait(pending, timeout=timeout)
        del done
        if not_done:
            logger.warning("%d event bus task(s) did not finish within %.2fs", len(not_done), timeout)

    async def shutdown(self, timeout: float = 2.0) -> None:
        """Drain in-flight tasks, then cancel and await any stragglers."""
        await self.drain(timeout=timeout)
        if not self._inflight:
            return
        stragglers = list(self._inflight)
        for task in stragglers:
            task.cancel()
        await asyncio.gather(*stragglers, return_exceptions=True)
