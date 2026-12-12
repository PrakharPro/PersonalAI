from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime

from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState

_CODING_PROCESSES = frozenset({"code.exe", "cursor.exe", "pycharm64.exe", "devenv.exe", "wt.exe"})


def is_late_night_time(
    dt: datetime,
    *,
    bedtime_hour: int = 1,
    bedtime_minute: int = 0,
    morning_cutoff_hour: int = 5,
) -> bool:
    """Return True if dt's local wall-clock time falls within [bedtime, morning_cutoff)."""
    current_min = dt.hour * 60 + dt.minute
    start_min = int(bedtime_hour) * 60 + int(bedtime_minute)
    end_min = int(morning_cutoff_hour) * 60
    if start_min <= end_min:
        return start_min <= current_min < end_min
    return current_min >= start_min or current_min < end_min


@rule(
    "late_night",
    subscribes=("sense.window.changed", "sense.idle.resumed", "system.started"),
    priority=Priority.LOW,
    description="Shifts ambient pose to sleepy and emits sparse dry check-ins after bedtime",
)
class LateNightRule:
    """Zero-polling late-night awareness driven by natural activity events."""

    def __init__(
        self,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._now_dt_provider = now_dt_provider
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._bedtime_hour: int = 1
        self._bedtime_minute: int = 0
        self._morning_cutoff_hour: int = 5
        self._checkin_interval_s: float = 1800.0
        self._startup_grace_s: float = 15.0
        self._started_ts: float = 0.0

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config
        self._bedtime_hour = int(cfg.get("bedtime_hour", 1))
        self._bedtime_minute = int(cfg.get("bedtime_minute", 0))
        self._morning_cutoff_hour = int(cfg.get("morning_cutoff_hour", 5))
        self._checkin_interval_s = max(10.0, float(cfg.get("checkin_interval_s", 1800.0)))
        self._startup_grace_s = max(0.0, float(cfg.get("startup_grace_s", 15.0)))
        self._started_ts = self._clock()

    async def stop(self) -> None:
        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        state = self._state()
        if state is None:
            return

        if event.topic == "system.started":
            self._started_ts = self._clock()

        dt = self._now_dt_provider()
        late = is_late_night_time(
            dt,
            bedtime_hour=self._bedtime_hour,
            bedtime_minute=self._bedtime_minute,
            morning_cutoff_hour=self._morning_cutoff_hour,
        )

        if not late:
            if state.has_fact("late_night.pose_applied"):
                state.delete_fact("late_night.pose_applied")
                if state.mood == "sleepy" and not state.has_fact("choreographer.active"):
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="avatar.pose.set",
                            payload={"pose": "chill", "reason": "morning_reset"},
                            source="late_night",
                            priority=Priority.LOW,
                        )
                    )
            return

        # Shift ambient pose to sleepy when not locked/distraction-engaged.
        if (
            not state.has_fact("late_night.pose_applied")
            and not state.snark_locked
            and not state.frustration_active
            and state.mood not in ("side_eye", "exasperated", "grounded", "sleepy")
        ):
            state.set_fact("late_night.pose_applied", True)
            if not state.has_fact("choreographer.active"):
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="avatar.pose.set",
                        payload={"pose": "sleepy", "reason": "late_night"},
                        source="late_night",
                        priority=Priority.LOW,
                    )
                )
        elif not state.has_fact("late_night.pose_applied"):
            state.set_fact("late_night.pose_applied", True)

        if state.fullscreen_active:
            return
        if (self._clock() - self._started_ts) < self._startup_grace_s:
            return
        if state.has_fact("late_night.last_checkin"):
            return

        state.set_fact("late_night.last_checkin", True, ttl_s=self._checkin_interval_s)
        tags: list[str] = []
        if 2 <= dt.hour < self._morning_cutoff_hour:
            tags.append("after_2am")
        if state.active_contract is not None:
            tags.append("has_contract")
        cur_win = state.current_window
        if cur_win is not None and cur_win.process.lower() in _CODING_PROCESSES:
            tags.append("coding")

        intent = ReactionIntent(
            rule_id="late_night",
            category="late_night",
            pose="sleepy",
            mood="sleepy",
            delay_seconds=0.8,
            priority=Priority.LOW,
            tags=tuple(tags),
            context={
                "goal": state.active_contract.goal if state.active_contract else "",
            },
            require_breakpoint=True,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="late_night",
                priority=Priority.LOW,
            )
        )
