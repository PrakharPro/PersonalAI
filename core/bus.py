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

    def track_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        """Register an externally created task so drain() and shutdown() wait for it."""
        if not task.done():
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)
        return task

    def _spawn_task(self, coro: Awaitable[Any], *, name: str) -> asyncio.Task[Any]:
        loop = self._loop
        if loop is None:
            loop = asyncio.get_running_loop()
            self._loop = loop
        task = loop.create_task(coro, name=name)  # type: ignore[arg-type]
        return self.track_task(task)

    def emit_nowait(self, event: Event) -> int:
        """Schedule matching handlers as isolated tasks, completing CRITICAL handlers first."""
        loop = self._loop
        if loop is None:
            loop = asyncio.get_running_loop()
            self._loop = loop

        matches = self._matching_subs(event.topic)
        if not matches:
            return 0

        critical_subs = [sub for sub in matches if sub.priority <= Priority.CRITICAL]
        other_subs = [sub for sub in matches if sub.priority > Priority.CRITICAL]

        async_critical_coros: list[Awaitable[Any]] = []
        for sub in critical_subs:
            if inspect.iscoroutinefunction(sub.handler):
                async_critical_coros.append(self._run_isolated(sub, event))
            else:
                try:
                    res = sub.handler(event)
                except Exception:
                    self.error_count += 1
                    logger.exception(
                        "Crash-isolated subscriber '%s' failed handling topic '%s'",
                        sub.name,
                        event.topic,
                    )
                else:
                    if inspect.isawaitable(res):
                        async_critical_coros.append(
                            self._await_isolated(sub, event, res)
                        )

        if async_critical_coros:
            self._spawn_task(
                self._dispatch_after_critical(event, async_critical_coros, other_subs),
                name=f"bus:critical_gate:{event.topic}",
            )
        else:
            for sub in other_subs:
                self._spawn_task(
                    self._run_isolated(sub, event),
                    name=f"bus:{sub.name}:{event.topic}",
                )
        return len(matches)

    async def _await_isolated(
        self,
        sub: _Subscription,
        event: Event,
        awaitable: Awaitable[Any],
    ) -> None:
        try:
            await awaitable
        except asyncio.CancelledError:
            raise
        except Exception:
            self.error_count += 1
            logger.exception(
                "Crash-isolated subscriber '%s' failed handling topic '%s'",
                sub.name,
                event.topic,
            )

    async def _dispatch_after_critical(
        self,
        event: Event,
        critical_coros: list[Awaitable[Any]],
        other_subs: list[_Subscription],
    ) -> None:
        await asyncio.gather(*critical_coros, return_exceptions=True)
        for sub in other_subs:
            self._spawn_task(
                self._run_isolated(sub, event),
                name=f"bus:{sub.name}:{event.topic}",
            )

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
        """Wait up to timeout seconds for all in-flight and cascading handler tasks."""
        loop = self._loop
        if loop is not None:
            deadline = loop.time() + max(0.0, timeout)
        else:
            deadline = time.monotonic() + max(0.0, timeout)

        while self._inflight:
            now = loop.time() if loop is not None else time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                logger.warning(
                    "%d event bus task(s) did not finish within %.2fs",
                    len(self._inflight),
                    timeout,
                )
                return
            pending = list(self._inflight)
            done, not_done = await asyncio.wait(pending, timeout=remaining)
            del done
            if not_done:
                logger.warning(
                    "%d event bus task(s) did not finish within %.2fs",
                    len(not_done),
                    timeout,
                )
                return

    async def shutdown(self, timeout: float = 2.0) -> None:
        """Drain in-flight tasks, then cancel and await any stragglers."""
        await self.drain(timeout=timeout)
        if not self._inflight:
            return
        stragglers = list(self._inflight)
        for task in stragglers:
            task.cancel()
        await asyncio.gather(*stragglers, return_exceptions=True)
