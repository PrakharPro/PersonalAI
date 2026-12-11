from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from core.bus import Event, Priority
from core.gate import apply_jitter
from core.loader import PluginContext, rule
from core.state import CompanionState


@rule(
    "inner_life",
    subscribes=(
        "system.started",
        "sense.window.changed",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "state.contract.*",
        "sense.fullscreen.entered",
        "sense.fullscreen.exited",
    ),
    priority=Priority.LOW,
    description="Circadian visual props (coffee, notebook, zzz) and subtle pose shifts without bubbles",
)
class InnerLifeRule:
    """Zero-bubble circadian presence: manages props and sparse ambient pose shifts."""

    def __init__(
        self,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self._now_dt_provider = now_dt_provider
        self._clock = clock
        self._rng = rng or random.Random()
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._morning_start_hour: int = 5
        self._morning_end_hour: int = 11
        self._morning_coffee_duration_s: float = 2700.0
        self._zzz_idle_min_s: float = 60.0
        self._ambient_shift_min_s: float = 900.0
        self._ambient_shift_max_s: float = 1500.0
        self._jitter_ratio: float = 0.20

        self._coffee_date: date | None = None
        self._coffee_active: bool = False
        self._notebook_active: bool = False
        self._zzz_active: bool = False

        self._coffee_clear_timer: asyncio.TimerHandle | None = None
        self._ambient_shift_timer: asyncio.TimerHandle | None = None

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        cfg = ctx.config
        self._morning_start_hour = int(cfg.get("morning_start_hour", 5))
        self._morning_end_hour = int(cfg.get("morning_end_hour", 11))
        self._morning_coffee_duration_s = max(0.01, float(cfg.get("morning_coffee_duration_s", 2700.0)))
        self._zzz_idle_min_s = max(1.0, float(cfg.get("zzz_idle_min_s", 60.0)))
        self._ambient_shift_min_s = max(0.01, float(cfg.get("ambient_shift_min_s", 900.0)))
        self._ambient_shift_max_s = max(
            self._ambient_shift_min_s,
            float(cfg.get("ambient_shift_max_s", 1500.0)),
        )
        self._jitter_ratio = max(0.0, min(0.5, float(cfg.get("jitter_ratio", 0.20))))

        self._coffee_date = None
        self._coffee_active = False
        self._notebook_active = False
        self._zzz_active = False

        state = self._state()
        if state is not None and state.active_contract is not None:
            self._set_prop("notebook", True)
        self._schedule_ambient_shift()

    async def stop(self) -> None:
        self._cancel_coffee_timer()
        self._cancel_ambient_timer()
        if self._ctx is not None:
            if self._coffee_active:
                self._set_prop("coffee", False)
            if self._notebook_active:
                self._set_prop("notebook", False)
            if self._zzz_active:
                self._set_prop("zzz", False)
        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    def _cancel_coffee_timer(self) -> None:
        if self._coffee_clear_timer is not None:
            self._coffee_clear_timer.cancel()
            self._coffee_clear_timer = None

    def _cancel_ambient_timer(self) -> None:
        if self._ambient_shift_timer is not None:
            self._ambient_shift_timer.cancel()
            self._ambient_shift_timer = None

    def _set_prop(self, prop: str, enabled: bool) -> None:
        if self._ctx is None:
            return
        if prop == "coffee":
            if enabled == self._coffee_active:
                return
            self._coffee_active = enabled
        elif prop == "notebook":
            if enabled == self._notebook_active:
                return
            self._notebook_active = enabled
        elif prop == "zzz":
            if enabled == self._zzz_active:
                return
            self._zzz_active = enabled
        self._ctx.bus.emit_nowait(
            Event(
                topic="avatar.prop.set",
                payload={"prop": prop, "enabled": enabled, "reason": "inner_life"},
                source="inner_life",
                priority=Priority.LOW,
            )
        )

    def _maybe_morning_coffee(self) -> None:
        dt = self._now_dt_provider()
        today = dt.date()
        if not (self._morning_start_hour <= dt.hour < self._morning_end_hour):
            if self._coffee_active:
                self._cancel_coffee_timer()
                self._set_prop("coffee", False)
            return
        if self._coffee_date == today:
            return
        self._coffee_date = today
        self._set_prop("coffee", True)
        self._cancel_coffee_timer()
        dur = apply_jitter(self._morning_coffee_duration_s, self._jitter_ratio, rng=self._rng, min_seconds=0.1)
        loop = self._loop or asyncio.get_running_loop()
        self._coffee_clear_timer = loop.call_later(dur, self._on_coffee_timeout)

    def _on_coffee_timeout(self) -> None:
        self._coffee_clear_timer = None
        self._set_prop("coffee", False)

    def _schedule_ambient_shift(self) -> None:
        self._cancel_ambient_timer()
        state = self._state()
        if self._ctx is None or (state is not None and state.fullscreen_active):
            return
        if self._ambient_shift_max_s <= 0.0:
            return
        delay = (
            self._ambient_shift_min_s
            if self._ambient_shift_max_s <= self._ambient_shift_min_s
            else self._rng.uniform(self._ambient_shift_min_s, self._ambient_shift_max_s)
        )
        loop = self._loop or asyncio.get_running_loop()
        self._ambient_shift_timer = loop.call_later(delay, self._on_ambient_shift_ready)

    def _on_ambient_shift_ready(self) -> None:
        self._ambient_shift_timer = None
        if self._ctx is None:
            return
        state = self._state()
        if state is None or state.fullscreen_active:
            return

        if (
            not state.snark_locked
            and not state.frustration_active
            and not state.has_fact("late_night.pose_applied")
            and not self._zzz_active
        ):
            if state.mood == "chill":
                next_pose = "copilot"
            elif state.mood == "copilot":
                next_pose = "chill"
            else:
                next_pose = None
            if next_pose is not None:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="avatar.pose.set",
                        payload={"pose": next_pose, "reason": "inner_life_ambient"},
                        source="inner_life",
                        priority=Priority.LOW,
                    )
                )
        self._schedule_ambient_shift()

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        topic = event.topic
        state = self._state()

        if topic == "sense.fullscreen.entered":
            self._cancel_ambient_timer()
            return

        if topic == "sense.fullscreen.exited":
            self._schedule_ambient_shift()
            return

        if topic == "state.contract.set":
            self._set_prop("notebook", True)
            return

        if topic == "state.contract.cleared":
            self._set_prop("notebook", False)
            return

        if topic == "sense.idle.threshold":
            idle_s = float(event.payload.get("idle_seconds", event.payload.get("threshold_seconds", 0.0)) or 0.0)
            dt = self._now_dt_provider()
            is_after_midnight = 0 <= dt.hour < self._morning_start_hour
            if is_after_midnight and idle_s >= self._zzz_idle_min_s:
                self._set_prop("zzz", True)
            return

        if topic == "sense.idle.resumed":
            if self._zzz_active:
                self._set_prop("zzz", False)
            self._maybe_morning_coffee()
            return

        if topic == "sense.window.changed":
            if self._zzz_active:
                self._set_prop("zzz", False)
            self._maybe_morning_coffee()
            if state is not None and not state.fullscreen_active and self._ambient_shift_timer is None:
                self._schedule_ambient_shift()
            return

        if topic == "system.started":
            self._maybe_morning_coffee()
            if state is not None and not state.fullscreen_active and self._ambient_shift_timer is None:
                self._schedule_ambient_shift()
