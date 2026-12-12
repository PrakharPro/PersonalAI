from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from plugins.senses._win32 import PowerStatus, get_system_power_status

logger = logging.getLogger(__name__)


@sense("battery_sense", description="Lightweight Win32 GetSystemPowerStatus battery & AC sense")
class BatterySense:
    """Sparse zero-psutil battery monitor; exits with 0 tasks on battery-less desktop PCs."""

    def __init__(
        self,
        *,
        power_provider: Callable[[], PowerStatus | None] = get_system_power_status,
    ) -> None:
        self._power_provider = power_provider
        self._ctx: PluginContext | None = None
        self._task: asyncio.Task[Any] | None = None
        self._check_interval_s: float = 60.0
        self._low_threshold_pct: int = 20
        self._reset_hysteresis_pct: int = 25
        self._last_ac: bool | None = None
        self._low_emitted: bool = False

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._check_interval_s = max(0.05, float(ctx.config.get("check_interval_s", 60.0)))
        self._low_threshold_pct = max(1, min(95, int(ctx.config.get("low_threshold_pct", 20))))
        self._reset_hysteresis_pct = max(
            self._low_threshold_pct + 1,
            min(100, int(ctx.config.get("reset_hysteresis_pct", 25))),
        )
        self._last_ac = None
        self._low_emitted = False

        initial = self._power_provider()
        if initial is None or not initial.has_battery:
            logger.info("No battery detected; battery_sense inactive (0 background tasks).")
            return

        self._last_ac = initial.ac_online
        if (
            initial.ac_online is False
            and initial.battery_percent is not None
            and initial.battery_percent <= self._low_threshold_pct
        ):
            self._low_emitted = True
            self._emit_low_battery(initial)

        self._task = asyncio.create_task(self._run_loop(), name="sense:battery_sense")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._ctx = None

    def _emit_low_battery(self, status: PowerStatus) -> None:
        if self._ctx is None:
            return
        self._ctx.bus.emit_nowait(
            Event(
                topic="sense.power.low_battery",
                payload={
                    "battery_percent": status.battery_percent,
                    "threshold_pct": self._low_threshold_pct,
                    "on_ac": False,
                },
                source="battery_sense",
                priority=Priority.NORMAL,
            )
        )

    def _emit_ac_changed(self, status: PowerStatus) -> None:
        if self._ctx is None:
            return
        self._ctx.bus.emit_nowait(
            Event(
                topic="sense.power.ac_changed",
                payload={
                    "on_ac": bool(status.ac_online),
                    "battery_percent": status.battery_percent,
                    "charging": status.charging,
                },
                source="battery_sense",
                priority=Priority.NORMAL,
            )
        )

    def _emit_recovered(self, status: PowerStatus) -> None:
        if self._ctx is None:
            return
        self._ctx.bus.emit_nowait(
            Event(
                topic="sense.power.recovered",
                payload={
                    "percent": status.battery_percent,
                    "battery_percent": status.battery_percent,
                    "on_ac": bool(status.ac_online),
                },
                source="battery_sense",
                priority=Priority.NORMAL,
            )
        )

    def _evaluate_tick(self, status: PowerStatus | None) -> None:
        if status is None or not status.has_battery:
            return

        if (
            status.ac_online is not None
            and self._last_ac is not None
            and status.ac_online != self._last_ac
        ):
            self._emit_ac_changed(status)
        if status.ac_online is not None:
            self._last_ac = status.ac_online

        if status.ac_online is True or (
            status.battery_percent is not None and status.battery_percent >= self._reset_hysteresis_pct
        ):
            if self._low_emitted:
                self._low_emitted = False
                self._emit_recovered(status)

        if (
            status.ac_online is False
            and status.battery_percent is not None
            and status.battery_percent <= self._low_threshold_pct
            and not self._low_emitted
        ):
            self._low_emitted = True
            self._emit_low_battery(status)

    async def _run_loop(self) -> None:
        assert self._ctx is not None
        try:
            while not self._ctx.stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        self._ctx.stop_event.wait(),
                        timeout=self._check_interval_s,
                    )
                    break
                except asyncio.TimeoutError:
                    pass
                if self._ctx.stop_event.is_set():
                    break
                self._evaluate_tick(self._power_provider())
        except asyncio.CancelledError:
            raise
