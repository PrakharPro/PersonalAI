from __future__ import annotations

import asyncio
import fnmatch
import inspect
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import IntEnum
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

_SYS_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SYS_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", flags=re.IGNORECASE)
_SYS_SECRET_KEY_RE = re.compile(
    r"(?:\b(?:sk|rk|pk|ghp|gho|AIza)[A-Za-z0-9_\-]{8,}\b|(?<![A-Za-z0-9_])AQ\.[A-Za-z0-9._\-]{12,})",
    flags=re.IGNORECASE,
)
_WILDCARD_CHARS = frozenset({"*", "?", "["})

# High-frequency streaming topics where synchronous non-awaitable subscribers execute inline
# instead of allocating an asyncio.Task per token delta.
_INLINE_FAST_TOPICS: frozenset[str] = frozenset(
    {
        "chat.stream.start",
        "chat.stream.delta",
        "chat.stream.thinking",
        "chat.stream.end",
        "chat.tool_trace",
        "voice.state",
        "subagent.progress",
        "worker.job.progress",
        "celestia.stream.delta",
        "celestia.stream.thinking",
        "celestia.meeting.turn_delta",
    }
)

MAX_SYSTEM_EVENTS: int = 100


def _is_wildcard_pattern(pattern: str) -> bool:
    return any(ch in pattern for ch in _WILDCARD_CHARS)


def _sanitize_system_summary(text: Any, *, max_len: int = 220) -> str:
    """Redact credentials/tokens while preserving local paths and URLs for accurate diagnostics."""
    raw = str(text or "")
    raw = _SYS_BEARER_RE.sub(r"\1***", raw)
    raw = _SYS_SECRET_KEY_RE.sub("[redacted]", raw)
    cleaned = " ".join(_SYS_CTRL_RE.sub(" ", raw).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def _summarize_system_event(event: Event) -> str | None:
    """Return a concise, secret-free milestone summary for allowlisted EventBus topics."""
    topic = event.topic
    p = event.payload if isinstance(event.payload, dict) else {}

    if topic.startswith("sense.browser."):
        if topic == "sense.browser.tab_count":
            count = p.get("count", 0)
            return f"tab_count={int(count) if not isinstance(count, bool) else 0}"
        domain = _sanitize_system_summary(p.get("domain", ""), max_len=60)
        title = _sanitize_system_summary(p.get("title", ""), max_len=80)
        url = _sanitize_system_summary(p.get("url", ""), max_len=100)
        parts = [f"domain={domain}" if domain else "domain=unknown"]
        if title:
            parts.append(f"title={title}")
        if url:
            parts.append(f"url={url}")
        return _sanitize_system_summary(", ".join(parts), max_len=220)

    if topic == "sense.media.changed":
        status = _sanitize_system_summary(p.get("status", "unknown"), max_len=24) or "unknown"
        title = _sanitize_system_summary(p.get("title", ""), max_len=70)
        artist = _sanitize_system_summary(p.get("artist", ""), max_len=40)
        parts = [f"status={status}"]
        if title:
            parts.append(f"title={title}")
        if artist:
            parts.append(f"artist={artist}")
        return _sanitize_system_summary(", ".join(parts), max_len=220)

    if topic in ("sense.fullscreen.entered", "sense.fullscreen.exited"):
        proc = _sanitize_system_summary(p.get("process", ""), max_len=48)
        dur = p.get("duration_s")
        parts = [f"process={proc}" if proc else "fullscreen_toggle"]
        if dur is not None and not isinstance(dur, bool):
            try:
                parts.append(f"duration_s={int(round(float(dur)))}")
            except (TypeError, ValueError):
                pass
        return _sanitize_system_summary(", ".join(parts), max_len=220)

    if topic in ("sense.power.low_battery", "sense.power.ac_changed"):
        pct = p.get("battery_percent")
        on_ac = p.get("on_ac")
        pct_str = f"{int(pct)}%" if isinstance(pct, (int, float)) and not isinstance(pct, bool) else "unknown"
        return _sanitize_system_summary(f"battery={pct_str}, on_ac={bool(on_ac)}", max_len=220)

    if topic in ("sense.system.high_load", "sense.vitals.updated"):
        cpu = p.get("cpu_percent", p.get("cpu", 0))
        ram = p.get("ram_percent", p.get("ram", 0))
        if topic == "sense.vitals.updated" and float(cpu or 0) < 85.0 and float(ram or 0) < 85.0:
            return None
        reason = _sanitize_system_summary(p.get("reason", "load"), max_len=24)
        return _sanitize_system_summary(f"reason={reason}, cpu={cpu}%, ram={ram}%", max_len=220)

    if topic == "state.contract.set":
        goal = _sanitize_system_summary(p.get("goal", "Focus Session"), max_len=80) or "Focus Session"
        inferred = bool(p.get("inferred", False))
        return _sanitize_system_summary(f"goal={goal}, inferred={str(inferred).lower()}", max_len=220)

    if topic == "state.contract.cleared":
        goal = _sanitize_system_summary(p.get("goal", ""), max_len=80)
        completed = bool(p.get("completed", False))
        dismissed = bool(p.get("dismissed", False))
        parts = [f"completed={str(completed).lower()}"]
        if dismissed:
            parts.append("dismissed=true")
        if goal:
            parts.append(f"goal={goal}")
        return _sanitize_system_summary(", ".join(parts), max_len=220)

    if topic in ("subagent.started", "subagent.finished"):
        sid = _sanitize_system_summary(p.get("id", ""), max_len=32)
        role = _sanitize_system_summary(p.get("role", ""), max_len=48)
        status = _sanitize_system_summary(p.get("status", ""), max_len=24)
        ws = _sanitize_system_summary(p.get("workspace_path", ""), max_len=80)
        parts = [f"id={sid}", f"role={role}", f"status={status}"]
        if ws:
            parts.append(f"ws={ws}")
        return _sanitize_system_summary(", ".join(parts), max_len=220)

    if topic in ("worker.job.started", "worker.job.finished"):
        jid = p.get("job_id", "")
        jtype = _sanitize_system_summary(p.get("job_type", ""), max_len=36)
        status = _sanitize_system_summary(p.get("status", "running"), max_len=24)
        return _sanitize_system_summary(f"job_id={jid}, type={jtype}, status={status}", max_len=220)

    if topic.startswith(("system.plugin.", "system.health.")):
        plugin = _sanitize_system_summary(p.get("plugin", p.get("name", event.source)), max_len=48)
        status = _sanitize_system_summary(p.get("status", p.get("error", "ok")), max_len=100)
        return _sanitize_system_summary(f"plugin={plugin}, status={status}", max_len=220)

    if topic == "system.started":
        return "runtime started"

    return None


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
    is_coro: bool = False


class EventBus:
    """Asyncio event bus with O(1) exact-topic indexing, wildcard support, inline stream fast-path, and crash isolation."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subs: list[_Subscription] = []
        self._exact_subs: dict[str, list[_Subscription]] = {}
        self._wildcard_subs: list[_Subscription] = []
        self._seq: int = 0
        self._inflight: set[asyncio.Task[Any]] = set()
        self.error_count: int = 0
        self._system_events: deque[dict[str, str]] = deque(maxlen=MAX_SYSTEM_EVENTS)

    def record_system_event(
        self,
        event_name: str,
        summary: str,
        *,
        ts: float | None = None,
    ) -> None:
        """Append a sanitized milestone event to the bounded in-memory ring buffer."""
        clean_name = _sanitize_system_summary(event_name, max_len=64)
        clean_summary = _sanitize_system_summary(summary, max_len=220)
        if not clean_name or not clean_summary:
            return
        eff_ts = float(time.time() if ts is None else ts)
        iso_ts = datetime.fromtimestamp(eff_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._system_events.append(
            {
                "timestamp": iso_ts,
                "event_name": clean_name,
                "summary": clean_summary,
            }
        )

    def _record_if_milestone(self, event: Event) -> None:
        if event.topic in _INLINE_FAST_TOPICS:
            return
        summary = _summarize_system_event(event)
        if summary is not None:
            self.record_system_event(event.topic, summary, ts=event.ts)

    def get_recent_system_events(self, limit: int = 20) -> list[dict[str, str]]:
        """Return up to `limit` sanitized recent milestone events (oldest-to-newest slice)."""
        eff_limit = max(0, min(MAX_SYSTEM_EVENTS, int(limit)))
        if eff_limit <= 0 or not self._system_events:
            return []
        return [dict(item) for item in list(self._system_events)[-eff_limit:]]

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
        """Register a handler for an exact topic or fnmatch pattern and return an unsubscribe callback."""
        self._seq += 1
        sub_name = name or getattr(handler, "__qualname__", repr(handler))
        sub = _Subscription(
            pattern=pattern,
            handler=handler,
            priority=int(priority),
            name=sub_name,
            seq=self._seq,
            is_coro=inspect.iscoroutinefunction(handler),
        )
        self._subs.append(sub)
        self._subs.sort(key=lambda item: (item.priority, item.seq))

        is_wc = _is_wildcard_pattern(pattern)
        if is_wc:
            self._wildcard_subs.append(sub)
            self._wildcard_subs.sort(key=lambda item: (item.priority, item.seq))
        else:
            bucket = self._exact_subs.setdefault(pattern, [])
            bucket.append(sub)
            bucket.sort(key=lambda item: (item.priority, item.seq))

        def _unsubscribe() -> None:
            try:
                self._subs.remove(sub)
            except ValueError:
                pass
            if is_wc:
                try:
                    self._wildcard_subs.remove(sub)
                except ValueError:
                    pass
            else:
                b = self._exact_subs.get(pattern)
                if b is not None:
                    try:
                        b.remove(sub)
                    except ValueError:
                        pass
                    if not b:
                        self._exact_subs.pop(pattern, None)

        return _unsubscribe

    def _matching_subs(self, topic: str) -> list[_Subscription]:
        exact = self._exact_subs.get(topic)
        if not self._wildcard_subs:
            return list(exact) if exact else []
        wc_matches = [sub for sub in self._wildcard_subs if fnmatch.fnmatchcase(topic, sub.pattern)]
        if not exact:
            return wc_matches
        if not wc_matches:
            return list(exact)
        merged = [*exact, *wc_matches]
        merged.sort(key=lambda item: (item.priority, item.seq))
        return merged

    def track_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        """Register an externally created task so drain() and shutdown() wait for it."""
        if not task.done():
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)
        return task

    def _resolve_active_loop(self) -> asyncio.AbstractEventLoop:
        """Return a live asyncio loop, refreshing `self._loop` if unset or closed."""
        try:
            running = asyncio.get_running_loop()
            if self._loop is None or self._loop.is_closed() or self._loop is not running:
                self._loop = running
            return running
        except RuntimeError:
            loop = self._loop
            if loop is None or loop.is_closed():
                raise
            return loop

    def _spawn_task(self, coro: Awaitable[Any], *, name: str) -> asyncio.Task[Any]:
        try:
            loop = self._resolve_active_loop()
            task = loop.create_task(coro, name=name)  # type: ignore[arg-type]
            return self.track_task(task)
        except Exception:
            if inspect.iscoroutine(coro):
                coro.close()
            raise

    def _invoke_inline_sync(self, sub: _Subscription, event: Event) -> Awaitable[Any] | None:
        """Execute a synchronous handler inline with crash isolation; return awaitable if it returned one."""
        try:
            res = sub.handler(event)
        except Exception as exc:
            self.error_count += 1
            self.record_system_event(
                "plugin.error",
                f"subscriber={sub.name}, topic={event.topic}, error={type(exc).__name__}",
            )
            logger.exception(
                "Crash-isolated subscriber '%s' failed handling topic '%s'",
                sub.name,
                event.topic,
            )
            return None
        return res if inspect.isawaitable(res) else None

    def _dispatch_non_critical(self, event: Event, subs: list[_Subscription], *, inline_sync: bool) -> None:
        for sub in subs:
            if inline_sync and not sub.is_coro:
                maybe_awaitable = self._invoke_inline_sync(sub, event)
                if maybe_awaitable is not None:
                    self._spawn_task(
                        self._await_isolated(sub, event, maybe_awaitable),
                        name=f"bus:{sub.name}:{event.topic}",
                    )
            else:
                self._spawn_task(
                    self._run_isolated(sub, event),
                    name=f"bus:{sub.name}:{event.topic}",
                )

    def emit_nowait(self, event: Event) -> int:
        """Schedule matching handlers as isolated tasks (or inline for synchronous streaming callbacks)."""
        self._record_if_milestone(event)
        self._resolve_active_loop()

        matches = self._matching_subs(event.topic)
        if not matches:
            return 0

        inline_sync = event.topic in _INLINE_FAST_TOPICS
        critical_subs = [sub for sub in matches if sub.priority <= Priority.CRITICAL]
        other_subs = [sub for sub in matches if sub.priority > Priority.CRITICAL]

        async_critical_coros: list[Awaitable[Any]] = []
        try:
            for sub in critical_subs:
                if sub.is_coro:
                    async_critical_coros.append(self._run_isolated(sub, event))
                else:
                    maybe_awaitable = self._invoke_inline_sync(sub, event)
                    if maybe_awaitable is not None:
                        async_critical_coros.append(self._await_isolated(sub, event, maybe_awaitable))

            if async_critical_coros:
                self._spawn_task(
                    self._dispatch_after_critical(event, async_critical_coros, other_subs, inline_sync=inline_sync),
                    name=f"bus:critical_gate:{event.topic}",
                )
            else:
                self._dispatch_non_critical(event, other_subs, inline_sync=inline_sync)
        except Exception:
            for c in async_critical_coros:
                if inspect.iscoroutine(c):
                    c.close()
            raise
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
        except Exception as exc:
            self.error_count += 1
            self.record_system_event(
                "plugin.error",
                f"subscriber={sub.name}, topic={event.topic}, error={type(exc).__name__}",
            )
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
        *,
        inline_sync: bool = False,
    ) -> None:
        await asyncio.gather(*critical_coros, return_exceptions=True)
        self._dispatch_non_critical(event, other_subs, inline_sync=inline_sync)

    async def publish(self, event: Event) -> int:
        """Bind the running loop if needed and dispatch matching handlers."""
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
        except Exception as exc:
            self.error_count += 1
            self.record_system_event(
                "plugin.error",
                f"subscriber={sub.name}, topic={event.topic}, error={type(exc).__name__}",
            )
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
