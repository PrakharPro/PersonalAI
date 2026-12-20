from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any, Final

from core.bus import Event, Priority
from core.loader import PluginContext, rule
from core.personalities import get_personality_default_pose, get_personality_profile
from core.state import CompanionState
from ui.protocol import is_valid_pose

CHOREO_VALID_PROPS: Final[tuple[str, ...]] = (
    "headphones",
    "coffee",
    "notebook",
    "rsi_wrench",
    "zzz",
)
_PROP_PRIORITY_ORDER: Final[tuple[str, ...]] = (
    "rsi_wrench",
    "headphones",
    "notebook",
    "coffee",
    "zzz",
)
MAX_SIMULTANEOUS_PROPS: Final[int] = 3

_DAYLIGHT_AMBIENT: Final[dict[str, Any]] = {
    "tint_name": "daylight_neutral",
    "tint_hex": "#000000",
    "tint_alpha": 0.0,
    "lamp_mode": "off",
}
_WARM_LOAD_AMBIENT: Final[dict[str, Any]] = {
    "tint_name": "warm_load_glow",
    "tint_hex": "#FF9E64",
    "tint_alpha": 0.08,
    "lamp_mode": "warm_room",
}
_LOW_BATTERY_AMBIENT: Final[dict[str, Any]] = {
    "tint_name": "dim_low_battery",
    "tint_hex": "#1A1816",
    "tint_alpha": 0.16,
    "lamp_mode": "dim",
}
_LATE_NIGHT_AMBIENT: Final[dict[str, Any]] = {
    "tint_name": "amber_late_night",
    "tint_hex": "#FFB86C",
    "tint_alpha": 0.12,
    "lamp_mode": "warm_amber",
}

_THINKING_CHAT_STATUSES: Final[frozenset[str]] = frozenset(
    {"thinking", "tool_calling", "streaming", "busy", "working"}
)
_IDLE_CHAT_STATUSES: Final[frozenset[str]] = frozenset(
    {"idle", "done", "error", "cancelled", "ready"}
)


def _is_late_night_time(
    dt: datetime,
    *,
    bedtime_hour: int = 1,
    bedtime_minute: int = 0,
    morning_cutoff_hour: int = 5,
) -> bool:
    cur = dt.hour * 60 + dt.minute
    start = int(bedtime_hour) * 60 + int(bedtime_minute)
    end = int(morning_cutoff_hour) * 60
    if start <= end:
        return start <= cur < end
    return cur >= start or cur < end


def _is_grounded_locked(state: CompanionState | None) -> bool:
    if state is None:
        return False
    if hasattr(state, "is_grounded_locked"):
        return bool(state.is_grounded_locked())
    return bool(getattr(state, "snark_locked", False))


def _read_attr_or_call(obj: Any, attr: str, default: Any) -> Any:
    val = getattr(obj, attr, None)
    if val is None:
        return default
    if callable(val):
        try:
            return val()
        except Exception:
            return default
    return val


@rule(
    "sensory_choreographer",
    subscribes=(
        "system.started",
        "sense.fullscreen.entered",
        "sense.fullscreen.exited",
        "sense.window.changed",
        "sense.power.low_battery",
        "sense.power.ac_changed",
        "sense.power.recovered",
        "sense.system.high_load",
        "sense.system.recovered",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "sense.avatar.poked",
        "sense.avatar.patted",
        "sense.avatar.touched",
        "sense.avatar.moved",
        "avatar.patted",
        "avatar.bubble.show",
        "avatar.bubble.clear",
        "chat.status",
        "chat.assistant.reply",
        "state.snark_lock.set",
        "state.personality.set",
        "state.outfit.set",
        "state.contract.*",
        "worker.job.started",
        "worker.job.finished",
        "rsi.run.started",
        "rsi.run.finished",
        "project.run.started",
        "project.run.finished",
    ),
    priority=Priority.LOW,
    description="Lean deterministic EventBus arbiter for pose, props, ambient tint, and activity status",
)
class SensoryChoreographerRule:
    """Deterministic EventBus visual arbiter (zero LLM calls, zero polling loops)."""

    def __init__(
        self,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        clock: Callable[[], float] = time.monotonic,
        idle_provider: Callable[[], float] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._now_dt_provider = now_dt_provider
        self._clock = clock
        self._idle_provider = idle_provider
        self._rng = rng or random.Random()

        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._speech_hold_s: float = 5.5
        self._touch_hold_s: float = 3.0
        self._chat_thinking_hold_s: float = 30.0
        self._bedtime_hour: int = 1
        self._bedtime_minute: int = 0
        self._morning_cutoff_hour: int = 5
        self._morning_start_hour: int = 5
        self._morning_end_hour: int = 11
        self._morning_coffee_duration_s: float = 2700.0
        self._zzz_idle_min_s: float = 60.0

        self._bubble_active: bool = False
        self._chat_thinking: bool = False
        self._touch_active: bool = False
        self._high_load_effective: bool = False
        self._low_battery_effective: bool = False
        self._late_night_effective: bool = False

        self._active_worker_jobs: set[Any] = set()
        self._active_rsi_runs: set[Any] = set()
        self._active_project_runs: set[Any] = set()
        self._last_worker_job_type: str = ""
        self._last_rsi_slug: str = ""
        self._last_project_slug: str = ""

        self._coffee_date: date | None = None
        self._coffee_active: bool = False
        self._zzz_active: bool = False

        self._late_night_boundary_timer: asyncio.TimerHandle | None = None
        self._coffee_timer: asyncio.TimerHandle | None = None
        self._bubble_timer: asyncio.TimerHandle | None = None
        self._touch_timer: asyncio.TimerHandle | None = None
        self._chat_thinking_timer: asyncio.TimerHandle | None = None

        self._last_ambient: dict[str, Any] | None = None
        self._last_pose: str | None = None
        self._last_props: tuple[str, ...] = ()
        self._last_activity: tuple[str, str, str] | None = None

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        cfg = ctx.config

        self._speech_hold_s = max(0.05, float(cfg.get("speech_hold_s", 5.5)))
        self._touch_hold_s = max(0.05, float(cfg.get("touch_hold_s", 3.0)))
        self._chat_thinking_hold_s = max(0.5, float(cfg.get("chat_thinking_hold_s", 30.0)))
        self._bedtime_hour = int(cfg.get("bedtime_hour", 1))
        self._bedtime_minute = int(cfg.get("bedtime_minute", 0))
        self._morning_cutoff_hour = int(cfg.get("morning_cutoff_hour", 5))
        self._morning_start_hour = int(cfg.get("morning_start_hour", 5))
        self._morning_end_hour = int(cfg.get("morning_end_hour", 11))
        self._morning_coffee_duration_s = max(0.01, float(cfg.get("morning_coffee_duration_s", 2700.0)))
        self._zzz_idle_min_s = max(1.0, float(cfg.get("zzz_idle_min_s", 60.0)))

        state = self._state()
        if state is not None:
            state.set_fact("choreographer.active", True)
            self._last_pose = state.mood
            self._last_props = tuple(sorted(getattr(state, "active_props", ()) or ()))
            self._low_battery_effective = bool(state.has_fact("power.battery_low"))
        else:
            self._last_pose = "chill"
            self._last_props = ()

        dt = self._now_dt_provider()
        self._evaluate_late_night(dt)
        self._evaluate_morning_coffee(dt)
        self._schedule_late_night_boundary(dt)
        self._reconcile(reason="start")

    async def stop(self) -> None:
        for attr in (
            "_late_night_boundary_timer",
            "_coffee_timer",
            "_bubble_timer",
            "_touch_timer",
            "_chat_thinking_timer",
        ):
            h = getattr(self, attr)
            if h is not None:
                h.cancel()
                setattr(self, attr, None)
        state = self._state()
        if state is not None:
            state.delete_fact("choreographer.active")
        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    def _evaluate_late_night(self, dt: datetime) -> None:
        self._late_night_effective = _is_late_night_time(
            dt,
            bedtime_hour=self._bedtime_hour,
            bedtime_minute=self._bedtime_minute,
            morning_cutoff_hour=self._morning_cutoff_hour,
        )
        state = self._state()
        if state is not None:
            if self._late_night_effective:
                state.set_fact("late_night.pose_applied", True)
            else:
                state.delete_fact("late_night.pose_applied")

    def _schedule_late_night_boundary(self, dt: datetime) -> None:
        if self._late_night_boundary_timer is not None:
            self._late_night_boundary_timer.cancel()
            self._late_night_boundary_timer = None
        if self._loop is None:
            return
        if self._late_night_effective:
            target = dt.replace(hour=self._morning_cutoff_hour % 24, minute=0, second=0, microsecond=0)
        else:
            target = dt.replace(hour=self._bedtime_hour % 24, minute=self._bedtime_minute % 60, second=0, microsecond=0)
        if target <= dt:
            target += timedelta(days=1)
        delay_s = max(1.0, (target - dt).total_seconds())
        self._late_night_boundary_timer = self._loop.call_later(delay_s, self._on_late_night_boundary)

    def _on_late_night_boundary(self) -> None:
        self._late_night_boundary_timer = None
        if self._ctx is None:
            return
        dt = self._now_dt_provider()
        self._evaluate_late_night(dt)
        self._evaluate_morning_coffee(dt)
        self._schedule_late_night_boundary(dt)
        self._reconcile(reason="late_night_boundary")

    def _evaluate_morning_coffee(self, dt: datetime) -> None:
        if not (self._morning_start_hour <= dt.hour < self._morning_end_hour):
            if self._coffee_timer is not None:
                self._coffee_timer.cancel()
                self._coffee_timer = None
            self._coffee_active = False
            return
        today = dt.date()
        if self._coffee_date == today:
            return
        self._coffee_date = today
        self._coffee_active = True
        if self._coffee_timer is not None:
            self._coffee_timer.cancel()
        if self._loop is not None:
            self._coffee_timer = self._loop.call_later(self._morning_coffee_duration_s, self._on_coffee_timeout)

    def _on_coffee_timeout(self) -> None:
        self._coffee_timer = None
        self._coffee_active = False
        self._reconcile(reason="coffee_timeout")

    def _on_bubble_timeout(self) -> None:
        self._bubble_timer = None
        self._bubble_active = False
        self._reconcile(reason="bubble_timeout")

    def _on_touch_timeout(self) -> None:
        self._touch_timer = None
        self._touch_active = False
        self._reconcile(reason="touch_timeout")

    def _on_chat_thinking_timeout(self) -> None:
        self._chat_thinking_timer = None
        self._chat_thinking = False
        self._reconcile(reason="chat_thinking_timeout")

    @property
    def _tinkering_effective(self) -> bool:
        return bool(self._active_worker_jobs or self._active_rsi_runs or self._active_project_runs)

    def _compute_props(self, state: CompanionState | None) -> tuple[str, ...]:
        has_contract = state is not None and state.active_contract is not None
        candidates: list[str] = []
        if self._tinkering_effective:
            candidates.append("rsi_wrench")
        if self._tinkering_effective or has_contract:
            candidates.append("notebook")
        if self._coffee_active:
            candidates.append("coffee")
        if self._zzz_active:
            candidates.append("zzz")

        selected: set[str] = set()
        for prop in _PROP_PRIORITY_ORDER:
            if prop in candidates and len(selected) < MAX_SIMULTANEOUS_PROPS:
                selected.add(prop)
        return tuple(prop for prop in CHOREO_VALID_PROPS if prop in selected)

    def _compute_activity_status(self, state: CompanionState | None) -> tuple[str, str, str]:
        if self._active_rsi_runs:
            detail = self._last_rsi_slug or "self-upgrade"
            return ("rsi", f"RSI: {detail[:48]}", detail)
        if self._active_project_runs:
            detail = self._last_project_slug or "project"
            return ("project", f"Project: {detail[:48]}", detail)
        if self._active_worker_jobs:
            detail = self._last_worker_job_type or "background_job"
            return ("worker_job", f"Worker: {detail[:48]}", detail)
        if state is not None and state.active_contract is not None:
            goal = str(state.active_contract.goal or "Focus Session").strip()
            return ("focus", f"Focus: {goal[:48]}", goal)
        return ("idle", "Idle", "")

    def _reconcile(self, *, reason: str) -> None:
        if self._ctx is None:
            return
        state = self._state()
        fullscreen = bool(state.fullscreen_active) if state is not None else False
        grounded_locked = _is_grounded_locked(state)

        if self._high_load_effective:
            amb_base = _WARM_LOAD_AMBIENT
        elif self._low_battery_effective:
            amb_base = _LOW_BATTERY_AMBIENT
        elif self._late_night_effective:
            amb_base = _LATE_NIGHT_AMBIENT
        else:
            amb_base = _DAYLIGHT_AMBIENT

        active_personality = str(getattr(state, "personality", "normal") or "normal") if state is not None else "normal"
        persona_profile = get_personality_profile(active_personality)
        if not grounded_locked and amb_base is _DAYLIGHT_AMBIENT and getattr(persona_profile, "ambient_tint", None) is not None:
            amb_base = persona_profile.ambient_tint

        posture_hint = (
            "focused"
            if (self._tinkering_effective or (state is not None and state.active_contract is not None))
            else ("tired" if self._low_battery_effective else "normal")
        )
        ambient_payload: dict[str, Any] = {
            "tint_name": amb_base["tint_name"],
            "tint_hex": amb_base["tint_hex"],
            "tint_alpha": float(amb_base["tint_alpha"]),
            "lamp_mode": amb_base["lamp_mode"],
            "posture_hint": posture_hint,
            "cadence_bpm": 0,
            "tinkering_active": bool(self._tinkering_effective and not fullscreen),
            "suspend_render": fullscreen,
            "tone_mode": "grounded" if grounded_locked else "normal",
        }
        if ambient_payload != self._last_ambient:
            self._last_ambient = dict(ambient_payload)
            self._ctx.bus.emit_nowait(
                Event(
                    topic="avatar.ambient.set",
                    payload={**ambient_payload, "reason": reason},
                    source="sensory_choreographer",
                    priority=Priority.LOW,
                )
            )

        act_tuple = self._compute_activity_status(state)
        if act_tuple != self._last_activity:
            self._last_activity = act_tuple
            self._ctx.bus.emit_nowait(
                Event(
                    topic="avatar.activity.status",
                    payload={"kind": act_tuple[0], "label": act_tuple[1], "detail": act_tuple[2]},
                    source="sensory_choreographer",
                    priority=Priority.LOW,
                )
            )

        if fullscreen:
            return

        p2_hold = self._bubble_active or self._chat_thinking or self._touch_active
        desired_pose: str | None
        if grounded_locked:
            desired_pose = "grounded"
        elif p2_hold:
            desired_pose = None
        elif self._tinkering_effective:
            desired_pose = "copilot"
        elif self._low_battery_effective or self._late_night_effective:
            desired_pose = "sleepy"
        elif state is not None and state.active_contract is not None:
            desired_pose = "copilot"
        else:
            desired_pose = get_personality_default_pose(active_personality)

        if desired_pose is not None:
            current_mood = state.mood if state is not None else self._last_pose
            if desired_pose != current_mood or desired_pose != self._last_pose:
                self._last_pose = desired_pose
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="avatar.pose.set",
                        payload={"pose": desired_pose, "reason": f"choreo:{reason}"},
                        source="sensory_choreographer",
                        priority=Priority.LOW,
                    )
                )

        desired_props = self._compute_props(state)
        if desired_props != self._last_props:
            self._last_props = desired_props
            self._ctx.bus.emit_nowait(
                Event(
                    topic="avatar.props.set",
                    payload={"props": list(desired_props), "reason": f"choreo:{reason}"},
                    source="sensory_choreographer",
                    priority=Priority.LOW,
                )
            )

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        topic = event.topic
        p = event.payload or {}
        dt = self._now_dt_provider()

        if topic == "system.started":
            self._evaluate_late_night(dt)
            self._evaluate_morning_coffee(dt)
            self._schedule_late_night_boundary(dt)
        elif topic in ("sense.window.changed", "sense.idle.resumed"):
            self._zzz_active = False
            self._evaluate_late_night(dt)
            self._evaluate_morning_coffee(dt)
        elif topic == "sense.idle.threshold":
            idle_s = float(p.get("idle_seconds", p.get("threshold_seconds", 0.0)) or 0.0)
            if 0 <= dt.hour < self._morning_cutoff_hour and idle_s >= self._zzz_idle_min_s:
                self._zzz_active = True
        elif topic == "sense.power.low_battery":
            self._low_battery_effective = True
        elif topic == "sense.power.recovered":
            self._low_battery_effective = False
        elif topic == "sense.power.ac_changed":
            if bool(p.get("on_ac", False)):
                self._low_battery_effective = False
        elif topic == "sense.system.high_load":
            self._high_load_effective = True
        elif topic == "sense.system.recovered":
            self._high_load_effective = False
        elif topic in ("sense.avatar.poked", "sense.avatar.patted", "sense.avatar.touched", "avatar.patted", "sense.avatar.moved"):
            self._touch_active = True
            if self._touch_timer is not None:
                self._touch_timer.cancel()
            if self._loop is not None:
                self._touch_timer = self._loop.call_later(self._touch_hold_s, self._on_touch_timeout)
        elif topic == "avatar.bubble.show":
            self._bubble_active = True
            if self._bubble_timer is not None:
                self._bubble_timer.cancel()
            raw_dur = p.get("duration_ms")
            hold_s = max(0.05, float(raw_dur) / 1000.0) if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and raw_dur > 0 else self._speech_hold_s
            if self._loop is not None:
                self._bubble_timer = self._loop.call_later(hold_s, self._on_bubble_timeout)
        elif topic == "avatar.bubble.clear":
            if self._bubble_timer is not None:
                self._bubble_timer.cancel()
                self._bubble_timer = None
            self._bubble_active = False
        elif topic == "chat.status":
            st_val = str(p.get("status", "idle") or "idle").strip().lower()
            if st_val in _THINKING_CHAT_STATUSES:
                self._chat_thinking = True
                if self._chat_thinking_timer is not None:
                    self._chat_thinking_timer.cancel()
                if self._loop is not None:
                    self._chat_thinking_timer = self._loop.call_later(self._chat_thinking_hold_s, self._on_chat_thinking_timeout)
            elif st_val in _IDLE_CHAT_STATUSES:
                if self._chat_thinking_timer is not None:
                    self._chat_thinking_timer.cancel()
                    self._chat_thinking_timer = None
                self._chat_thinking = False
        elif topic == "chat.assistant.reply":
            if self._chat_thinking_timer is not None:
                self._chat_thinking_timer.cancel()
                self._chat_thinking_timer = None
            self._chat_thinking = False
        elif topic == "worker.job.started":
            self._active_worker_jobs.add(p.get("job_id", "default"))
            self._last_worker_job_type = str(p.get("job_type", "") or "").strip()
        elif topic == "worker.job.finished":
            self._active_worker_jobs.discard(p.get("job_id", "default"))
            if "job_id" not in p:
                self._active_worker_jobs.clear()
        elif topic == "rsi.run.started":
            self._active_rsi_runs.add(p.get("run_id", "default"))
            self._last_rsi_slug = str(p.get("slug", "") or "").strip()
        elif topic == "rsi.run.finished":
            self._active_rsi_runs.discard(p.get("run_id", "default"))
            if "run_id" not in p:
                self._active_rsi_runs.clear()
        elif topic == "project.run.started":
            self._active_project_runs.add(p.get("run_id", "default"))
            self._last_project_slug = str(p.get("slug", "") or "").strip()
        elif topic == "project.run.finished":
            self._active_project_runs.discard(p.get("run_id", "default"))
            if "run_id" not in p:
                self._active_project_runs.clear()

        self._reconcile(reason=topic)
