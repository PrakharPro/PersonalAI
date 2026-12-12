from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from plugins.senses._win32 import (
    MemoryStatus,
    SystemCpuTimes,
    compute_cpu_percent,
    get_system_cpu_times,
    get_system_memory_status,
)

logger = logging.getLogger(__name__)


@sense("system_load", description="Sparse fullscreen-suspended CPU and RAM high-load monitor")
class SystemLoadSense:
    """Detects sustained high CPU (>=90% x3) or RAM (>=90%); suspends completely in fullscreen."""

    def __init__(
        self,
        *,
        cpu_times_provider: Callable[[], SystemCpuTimes | None] = get_system_cpu_times,
        memory_provider: Callable[[], MemoryStatus | None] = get_system_memory_status,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cpu_times_provider = cpu_times_provider
        self._memory_provider = memory_provider
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._task: asyncio.Task[Any] | None = None
        self._unsubs: list[Callable[[], None]] = []

        self._not_fullscreen: asyncio.Event | None = None
        self._fs_entered_event: asyncio.Event | None = None

        self._sample_interval_s: float = 30.0
        self._cpu_threshold_pct: float = 90.0
        self._cpu_consecutive_samples: int = 3
        self._ram_threshold_pct: float = 90.0
        self._cooldown_s: float = 900.0

        self._prev_cpu: SystemCpuTimes | None = None
        self._cpu_streak: int = 0
        self._last_emit_ts: float | None = None
        self._high_active: bool = False
        self._recovery_streak: int = 0

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._sample_interval_s = max(0.02, float(ctx.config.get("sample_interval_s", 30.0)))
        self._cpu_threshold_pct = max(1.0, min(100.0, float(ctx.config.get("cpu_threshold_pct", 90.0))))
        self._cpu_consecutive_samples = max(1, int(ctx.config.get("cpu_consecutive_samples", 3)))
        self._ram_threshold_pct = max(1.0, min(100.0, float(ctx.config.get("ram_threshold_pct", 90.0))))
        self._cooldown_s = max(0.0, float(ctx.config.get("cooldown_s", 900.0)))

        self._prev_cpu = None
        self._cpu_streak = 0
        self._last_emit_ts = None
        self._high_active = False
        self._recovery_streak = 0

        self._not_fullscreen = asyncio.Event()
        self._fs_entered_event = asyncio.Event()

        fs_active = bool(getattr(ctx.state, "fullscreen_active", False))
        if fs_active:
            self._not_fullscreen.clear()
            self._fs_entered_event.set()
        else:
            self._not_fullscreen.set()
            self._fs_entered_event.clear()

        self._unsubs = [
            ctx.bus.subscribe(
                "sense.fullscreen.entered",
                self._on_fullscreen_entered,
                priority=Priority.HIGH,
                name="system_load.fullscreen_entered",
            ),
            ctx.bus.subscribe(
                "sense.fullscreen.exited",
                self._on_fullscreen_exited,
                priority=Priority.HIGH,
                name="system_load.fullscreen_exited",
            ),
        ]
        self._task = asyncio.create_task(self._run_loop(), name="sense:system_load")

    async def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._not_fullscreen is not None:
            self._not_fullscreen.set()
        if self._fs_entered_event is not None:
            self._fs_entered_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._ctx = None

    def _on_fullscreen_entered(self, event: Event) -> None:
        del event
        self._prev_cpu = None
        self._cpu_streak = 0
        self._recovery_streak = 0
        if self._not_fullscreen is not None:
            self._not_fullscreen.clear()
        if self._fs_entered_event is not None:
            self._fs_entered_event.set()

    def _on_fullscreen_exited(self, event: Event) -> None:
        del event
        self._prev_cpu = None
        self._cpu_streak = 0
        self._recovery_streak = 0
        if self._fs_entered_event is not None:
            self._fs_entered_event.clear()
        if self._not_fullscreen is not None:
            self._not_fullscreen.set()

    async def _wait_until_active(self) -> bool:
        assert self._ctx is not None
        assert self._not_fullscreen is not None
        if self._not_fullscreen.is_set():
            return not self._ctx.stop_event.is_set()
        stop_wait = asyncio.create_task(self._ctx.stop_event.wait())
        resume_wait = asyncio.create_task(self._not_fullscreen.wait())
        try:
            await asyncio.wait({stop_wait, resume_wait}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (stop_wait, resume_wait):
                if not t.done():
                    t.cancel()
            await asyncio.gather(stop_wait, resume_wait, return_exceptions=True)
        return not self._ctx.stop_event.is_set()

    async def _sleep_sample_interval(self) -> bool:
        assert self._ctx is not None
        assert self._fs_entered_event is not None
        stop_wait = asyncio.create_task(self._ctx.stop_event.wait())
        fs_wait = asyncio.create_task(self._fs_entered_event.wait())
        try:
            await asyncio.wait(
                {stop_wait, fs_wait},
                timeout=self._sample_interval_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (stop_wait, fs_wait):
                if not t.done():
                    t.cancel()
            await asyncio.gather(stop_wait, fs_wait, return_exceptions=True)
        return not self._ctx.stop_event.is_set()

    def _sample_once(self) -> None:
        if self._ctx is None or self._not_fullscreen is None or not self._not_fullscreen.is_set():
            return
        curr_cpu = self._cpu_times_provider()
        cpu_pct = 0.0
        has_cpu_sample = False
        if curr_cpu is not None:
            if self._prev_cpu is None:
                self._prev_cpu = curr_cpu
            else:
                cpu_pct = compute_cpu_percent(self._prev_cpu, curr_cpu)
                self._prev_cpu = curr_cpu
                has_cpu_sample = True
                if cpu_pct >= self._cpu_threshold_pct:
                    self._cpu_streak += 1
                else:
                    self._cpu_streak = 0

        mem = self._memory_provider()
        ram_pct = float(mem.percent_used) if mem is not None else 0.0

        cpu_high = self._cpu_streak >= self._cpu_consecutive_samples
        ram_high = mem is not None and ram_pct >= self._ram_threshold_pct
        if cpu_high or ram_high:
            self._recovery_streak = 0
            now = self._clock()
            if self._last_emit_ts is not None and (now - self._last_emit_ts) < self._cooldown_s:
                return

            self._last_emit_ts = now
            self._high_active = True
            reason = "cpu_and_ram" if (cpu_high and ram_high) else ("cpu" if cpu_high else "ram")
            streak_sent = self._cpu_streak
            self._cpu_streak = 0

            self._ctx.bus.emit_nowait(
                Event(
                    topic="sense.system.high_load",
                    payload={
                        "reason": reason,
                        "cpu_percent": round(cpu_pct, 1),
                        "ram_percent": round(ram_pct, 1),
                        "consecutive_cpu_samples": streak_sent,
                    },
                    source="system_load",
                    priority=Priority.LOW,
                )
            )
            return

        if self._high_active:
            cpu_recover_pct = 75.0 if self._cpu_threshold_pct >= 80.0 else max(1.0, self._cpu_threshold_pct - 15.0)
            ram_recover_pct = 80.0 if self._ram_threshold_pct >= 85.0 else max(1.0, self._ram_threshold_pct - 10.0)
            cpu_ok = has_cpu_sample and cpu_pct < cpu_recover_pct
            ram_ok = ram_pct < ram_recover_pct
            if cpu_ok and ram_ok:
                self._recovery_streak += 1
                if self._recovery_streak >= 2:
                    self._high_active = False
                    self._recovery_streak = 0
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="sense.system.recovered",
                            payload={
                                "cpu_percent": round(cpu_pct, 1),
                                "ram_percent": round(ram_pct, 1),
                            },
                            source="system_load",
                            priority=Priority.LOW,
                        )
                    )
            else:
                self._recovery_streak = 0

    async def _run_loop(self) -> None:
        assert self._ctx is not None
        assert self._not_fullscreen is not None
        try:
            while not self._ctx.stop_event.is_set():
                if not await self._wait_until_active():
                    break
                if self._prev_cpu is None:
                    self._prev_cpu = self._cpu_times_provider()
                if not await self._sleep_sample_interval():
                    break
                if self._ctx.stop_event.is_set() or not self._not_fullscreen.is_set():
                    continue
                self._sample_once()
        except asyncio.CancelledError:
            raise
