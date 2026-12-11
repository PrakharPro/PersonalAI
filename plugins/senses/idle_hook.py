from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from plugins.senses._win32 import get_idle_seconds

logger = logging.getLogger(__name__)


@sense("idle_hook", description="Adaptive GetLastInputInfo user idle/resume tracker")
class IdleHookSense:
    """Emits sense.idle.threshold and sense.idle.resumed with zero busy polling."""

    def __init__(
        self,
        *,
        idle_provider: Callable[[], float] = get_idle_seconds,
    ) -> None:
        self._idle_provider = idle_provider
        self._ctx: PluginContext | None = None
        self._task: asyncio.Task[Any] | None = None
        self._wake_event: asyncio.Event | None = None
        self._unsub_window: Callable[[], None] | None = None
        self._thresholds: list[int] = [60, 300, 600]
        self._wake_check_interval_s: float = 2.0
        self._active_reset_s: float = 5.0

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        raw_thresholds = ctx.config.get("thresholds_s", [60, 300, 600])
        self._thresholds = sorted({int(v) for v in raw_thresholds if int(v) > 0})
        if not self._thresholds:
            self._thresholds = [60]
        self._wake_check_interval_s = max(0.05, float(ctx.config.get("wake_check_interval_s", 2.0)))
        self._active_reset_s = max(0.05, float(ctx.config.get("active_reset_s", 5.0)))
        self._wake_event = asyncio.Event()

        self._unsub_window = ctx.bus.subscribe(
            "sense.window.changed",
            self._on_window_changed,
            priority=Priority.LOW,
            name="idle_hook.wake_on_window",
        )
        self._task = asyncio.create_task(self._run_loop(), name="sense:idle_hook")

    async def stop(self) -> None:
        if self._unsub_window is not None:
            self._unsub_window()
            self._unsub_window = None
        if self._wake_event is not None:
            self._wake_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def _on_window_changed(self, event: Event) -> None:
        del event
        if self._wake_event is not None:
            self._wake_event.set()

    async def _sleep_interruptible(self, seconds: float) -> None:
        assert self._ctx is not None
        assert self._wake_event is not None
        self._wake_event.clear()
        stop_wait = asyncio.create_task(self._ctx.stop_event.wait())
        wake_wait = asyncio.create_task(self._wake_event.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_wait, wake_wait},
                timeout=max(0.01, seconds),
                return_when=asyncio.FIRST_COMPLETED,
            )
            del done
            for task in pending:
                task.cancel()
        finally:
            for task in (stop_wait, wake_wait):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_wait, wake_wait, return_exceptions=True)

    async def _run_loop(self) -> None:
        assert self._ctx is not None
        fired_index = 0
        last_idle_s = 0.0

        try:
            while not self._ctx.stop_event.is_set():
                idle_s = float(self._idle_provider())

                # Detect return from idle
                if fired_index > 0 and (
                    idle_s < self._active_reset_s or (idle_s + 1.0 < last_idle_s)
                ):
                    reached = self._thresholds[fired_index - 1]
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="sense.idle.resumed",
                            payload={
                                "was_idle_seconds": round(last_idle_s, 3),
                                "reached_threshold": reached,
                            },
                            source="idle_hook",
                            priority=Priority.NORMAL,
                        )
                    )
                    fired_index = 0

                # Emit any newly crossed thresholds in order
                while fired_index < len(self._thresholds) and idle_s >= self._thresholds[fired_index]:
                    threshold = self._thresholds[fired_index]
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="sense.idle.threshold",
                            payload={
                                "idle_seconds": round(idle_s, 3),
                                "threshold_seconds": threshold,
                            },
                            source="idle_hook",
                            priority=Priority.LOW,
                        )
                    )
                    fired_index += 1

                last_idle_s = idle_s

                # Adaptive sleep: wait until next threshold or wake check
                if fired_index == 0:
                    sleep_for = max(1.0, self._thresholds[0] - idle_s)
                elif fired_index < len(self._thresholds):
                    time_to_next = max(0.05, self._thresholds[fired_index] - idle_s)
                    sleep_for = min(self._wake_check_interval_s, time_to_next)
                else:
                    sleep_for = self._wake_check_interval_s

                await self._sleep_interruptible(sleep_for)
        except asyncio.CancelledError:
            raise
