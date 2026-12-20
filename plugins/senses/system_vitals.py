from __future__ import annotations

import asyncio
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from plugins.senses._win32 import (
    MemoryStatus,
    PowerStatus,
    SystemCpuTimes,
    compute_cpu_percent,
    get_system_cpu_times,
    get_system_memory_status,
    get_system_power_status,
)


@sense("system_vitals", description="Passive zero-nag battery, CPU, and RAM vitals telemetry")
class SystemVitalsSense:
    """Samples Win32 power, CPU, and RAM vitals silently for status UI and system_threshold automations."""

    def __init__(
        self,
        *,
        power_provider: Callable[[], PowerStatus | None] = get_system_power_status,
        cpu_provider: Callable[[], SystemCpuTimes | None] = get_system_cpu_times,
        memory_provider: Callable[[], MemoryStatus | None] = get_system_memory_status,
    ) -> None:
        self._power_provider = power_provider
        self._cpu_provider = cpu_provider
        self._memory_provider = memory_provider
        self._ctx: PluginContext | None = None
        self._task: asyncio.Task[Any] | None = None
        self._interval_s: float = 30.0
        self._low_batt_pct: int = 20
        self._reset_batt_pct: int = 25
        self._cpu_high_pct: float = 90.0
        self._ram_high_pct: float = 90.0
        self._prev_cpu: SystemCpuTimes | None = None
        self._cpu_streak: int = 0
        self._high_load: bool = False
        self._low_batt: bool = False
        self._last_ac: bool | None = None

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config
        self._interval_s = max(5.0, float(cfg.get("sample_interval_s", 30.0)))
        self._low_batt_pct = max(1, min(95, int(cfg.get("low_battery_pct", 20))))
        self._reset_batt_pct = max(self._low_batt_pct + 1, min(100, int(cfg.get("reset_battery_pct", 25))))
        self._cpu_high_pct = max(10.0, min(100.0, float(cfg.get("cpu_threshold_pct", 90.0))))
        self._ram_high_pct = max(10.0, min(100.0, float(cfg.get("ram_threshold_pct", 90.0))))
        self._prev_cpu = self._cpu_provider()
        self._cpu_streak = 0
        self._high_load = False
        self._low_batt = False
        self._last_ac = None
        self._sample_once()
        self._task = asyncio.create_task(self._run_loop(), name="sense:system_vitals")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._ctx = None

    def _sample_once(self) -> None:
        if self._ctx is None:
            return
        st = self._ctx.state
        if bool(getattr(st, "fullscreen_active", False)):
            return

        cpu_pct = 0.0
        curr_cpu = self._cpu_provider()
        if curr_cpu is not None and self._prev_cpu is not None:
            cpu_pct = round(compute_cpu_percent(self._prev_cpu, curr_cpu), 1)
            self._cpu_streak = (self._cpu_streak + 1) if cpu_pct >= self._cpu_high_pct else 0
        self._prev_cpu = curr_cpu

        mem = self._memory_provider()
        ram_pct = round(float(mem.percent_used), 1) if mem is not None else 0.0
        pwr = self._power_provider()

        if st is not None and hasattr(st, "set_fact"):
            st.set_fact("vitals.cpu_percent", cpu_pct)
            st.set_fact("vitals.ram_percent", ram_pct)
            if mem is not None:
                st.set_fact("vitals.ram_avail_mb", round(mem.avail_mb, 1))
            if pwr is not None and pwr.has_battery:
                st.set_fact("vitals.battery_percent", pwr.battery_percent)
                st.set_fact("vitals.on_ac", pwr.ac_online)

        is_high = self._cpu_streak >= 3 or (mem is not None and ram_pct >= self._ram_high_pct)
        if is_high and not self._high_load:
            self._high_load = True
            reason = "cpu" if self._cpu_streak >= 3 else "ram"
            self._ctx.bus.emit_nowait(
                Event(topic="sense.system.high_load", payload={"reason": reason, "cpu_percent": cpu_pct, "ram_percent": ram_pct}, source="system_vitals", priority=Priority.LOW)
            )
        elif not is_high and self._high_load and cpu_pct < (self._cpu_high_pct - 15.0) and ram_pct < (self._ram_high_pct - 10.0):
            self._high_load = False
            self._ctx.bus.emit_nowait(
                Event(topic="sense.system.recovered", payload={"cpu_percent": cpu_pct, "ram_percent": ram_pct}, source="system_vitals", priority=Priority.LOW)
            )

        if pwr is not None and pwr.has_battery:
            if pwr.ac_online is not None and self._last_ac is not None and pwr.ac_online != self._last_ac:
                self._ctx.bus.emit_nowait(
                    Event(topic="sense.power.ac_changed", payload={"on_ac": bool(pwr.ac_online), "battery_percent": pwr.battery_percent, "charging": pwr.charging}, source="system_vitals")
                )
            if pwr.ac_online is not None:
                self._last_ac = pwr.ac_online
            if pwr.ac_online is False and pwr.battery_percent is not None and pwr.battery_percent <= self._low_batt_pct and not self._low_batt:
                self._low_batt = True
                if st is not None and hasattr(st, "set_fact"):
                    st.set_fact("power.battery_low", True)
                self._ctx.bus.emit_nowait(
                    Event(topic="sense.power.low_battery", payload={"battery_percent": pwr.battery_percent, "on_ac": False}, source="system_vitals")
                )
            elif self._low_batt and (pwr.ac_online is True or (pwr.battery_percent is not None and pwr.battery_percent >= self._reset_batt_pct)):
                self._low_batt = False
                if st is not None and hasattr(st, "delete_fact"):
                    st.delete_fact("power.battery_low")
                self._ctx.bus.emit_nowait(
                    Event(topic="sense.power.recovered", payload={"battery_percent": pwr.battery_percent, "on_ac": bool(pwr.ac_online)}, source="system_vitals")
                )

    async def _run_loop(self) -> None:
        assert self._ctx is not None
        while not self._ctx.stop_event.is_set():
            try:
                await asyncio.wait_for(self._ctx.stop_event.wait(), timeout=self._interval_s)
                break
            except asyncio.TimeoutError:
                self._sample_once()
