from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any, Final

from core.affect import compute_struggle, normalize_presence
from core.bus import Event, Priority
from core.gate import apply_jitter
from core.loader import PluginContext, rule
from core.personalities import get_personality_default_pose, get_personality_profile
from core.state import CompanionState
from plugins.rules.late_night import is_late_night_time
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
_GROUNDED_FATIGUE_AMBIENT: Final[dict[str, Any]] = {
    "tint_name": "grounded_fatigue_dim",
    "tint_hex": "#241E1B",
    "tint_alpha": 0.10,
    "lamp_mode": "dim",
}
_GROUNDED_TENDER_AMBIENT: Final[dict[str, Any]] = {
    "tint_name": "grounded_tender_glow",
    "tint_hex": "#FFB86C",
    "tint_alpha": 0.08,
    "lamp_mode": "warm_amber",
}

_AFFECT_POSE_SOFTEN_MAP: Final[dict[str, str]] = {
    "exasperated": "side_eye",
    "hype": "copilot",
}
_AFFECT_INERTIA_THRESHOLD: Final[float] = 0.22
_AFFECT_INERTIA_MIN_S: Final[float] = 25.0
_AFFECT_INERTIA_MAX_S: Final[float] = 180.0
_RECOIL_ORIENT_THRESHOLD: Final[float] = 0.55
_RECOIL_FLINCH_THRESHOLD: Final[float] = 0.50

_THINKING_CHAT_STATUSES: Final[frozenset[str]] = frozenset(
    {"thinking", "tool_calling", "streaming", "busy", "working"}
)
_IDLE_CHAT_STATUSES: Final[frozenset[str]] = frozenset(
    {"idle", "done", "error", "cancelled", "ready"}
)


def _is_grounded_locked(state: CompanionState | None) -> bool:
    if state is None:
        return False
    if hasattr(state, "is_grounded_locked"):
        return bool(state.is_grounded_locked())
    return bool(state.snark_locked or state.frustration_active or getattr(state, "auto_grounded", False))


@rule(
    "sensory_choreographer",
    subscribes=(
        "system.started",
        "sense.fullscreen.entered",
        "sense.fullscreen.exited",
        "sense.window.changed",
        "sense.media.changed",
        "sense.media.playing",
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
        "state.frustration.set",
        "state.auto_grounded.set",
        "state.personality.set",
        "state.outfit.set",
        "state.contract.*",
        "state.work_assessment.changed",
        "sense.work.debug_spiral",
        "rule.self_corrected",
        "rule.debug_spiral",
        "reaction.intent",
        "worker.job.started",
        "worker.job.finished",
        "rsi.run.started",
        "rsi.run.finished",
        "project.run.started",
        "project.run.finished",
    ),
    priority=Priority.LOW,
    description="Single deterministic 9-tier EventBus arbiter for pose, props, ambient lighting, and micro-motion cadence",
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

        # Config
        self._tinkering_min_hold_s: float = 5.0
        self._high_load_min_hold_s: float = 30.0
        self._low_battery_min_hold_s: float = 10.0
        self._late_night_min_hold_s: float = 60.0
        self._music_enter_dwell_s: float = 1.5
        self._music_exit_dwell_s: float = 3.0
        self._music_min_hold_s: float = 4.0
        self._speech_hold_s: float = 5.5
        self._touch_hold_s: float = 3.0
        self._chat_thinking_hold_s: float = 30.0
        self._affect_inertia_min_s: float = _AFFECT_INERTIA_MIN_S
        self._affect_inertia_max_s: float = _AFFECT_INERTIA_MAX_S
        self._affect_inertia_time_scale: float = 1.0

        self._bedtime_hour: int = 1
        self._bedtime_minute: int = 0
        self._morning_cutoff_hour: int = 5
        self._morning_start_hour: int = 5
        self._morning_end_hour: int = 11
        self._morning_coffee_duration_s: float = 2700.0
        self._zzz_idle_min_s: float = 60.0
        self._jitter_ratio: float = 0.0

        # Active tier states
        self._bubble_active: bool = False
        self._chat_thinking: bool = False
        self._touch_active: bool = False
        self._affect_pose_hold: str | None = None
        self._affect_pose_soften_target: str | None = None
        self._affect_pose_remaining_s: float = 0.0
        self._pending_affect_pose: str | None = None
        self._pending_affect_tau_s: float = 0.0
        self._debug_spiral_active: bool = False
        self._recoil_seq: int = 0
        self._recoil_orient_armed: bool = False
        self._recoil_flinch_armed: bool = False
        self._last_recoil_r_orient: float = 0.0
        self._last_recoil_r_flinch: float = 0.0

        self._active_worker_jobs: set[Any] = set()
        self._active_rsi_runs: set[Any] = set()
        self._active_project_runs: set[Any] = set()
        self._last_worker_job_type: str = ""
        self._last_rsi_slug: str = ""
        self._last_project_slug: str = ""
        self._tinkering_effective: bool = False
        self._tinkering_entered_at: float = 0.0

        self._high_load_raw: bool = False
        self._high_load_effective: bool = False
        self._high_load_entered_at: float = 0.0

        self._low_battery_raw: bool = False
        self._low_battery_effective: bool = False
        self._low_battery_entered_at: float = 0.0

        self._late_night_raw: bool = False
        self._late_night_effective: bool = False
        self._late_night_entered_at: float = 0.0

        self._music_effective: bool = False
        self._music_want_exit: bool = False
        self._music_entered_at: float = 0.0

        self._coffee_date: date | None = None
        self._coffee_active: bool = False
        self._zzz_active: bool = False
        self._idle_s: float = 0.0
        self._cursor_stationary: bool = False

        # Timers (single-shot asyncio TimerHandles; zero polling)
        self._tinkering_hold_timer: asyncio.TimerHandle | None = None
        self._high_load_hold_timer: asyncio.TimerHandle | None = None
        self._low_battery_hold_timer: asyncio.TimerHandle | None = None
        self._late_night_hold_timer: asyncio.TimerHandle | None = None
        self._late_night_boundary_timer: asyncio.TimerHandle | None = None
        self._music_enter_timer: asyncio.TimerHandle | None = None
        self._music_exit_timer: asyncio.TimerHandle | None = None
        self._music_hold_timer: asyncio.TimerHandle | None = None
        self._coffee_timer: asyncio.TimerHandle | None = None
        self._bubble_timer: asyncio.TimerHandle | None = None
        self._touch_timer: asyncio.TimerHandle | None = None
        self._chat_thinking_timer: asyncio.TimerHandle | None = None
        self._affect_inertia_timer: asyncio.TimerHandle | None = None

        # Last emitted snapshots (dedup)
        self._last_ambient: dict[str, Any] | None = None
        self._last_pose: str | None = None
        self._last_props: tuple[str, ...] = ()
        self._last_activity: tuple[str, str, str] | None = None
        self._last_inner_state_sig: tuple[Any, ...] | None = None

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()

        cfg = ctx.config
        rules_cfg = ctx.global_config.get("rules", {}) if isinstance(ctx.global_config, Mapping) else {}
        late_cfg = rules_cfg.get("late_night", {}) if isinstance(rules_cfg, Mapping) else {}
        inner_cfg = rules_cfg.get("inner_life", {}) if isinstance(rules_cfg, Mapping) else {}

        self._tinkering_min_hold_s = max(0.0, float(cfg.get("tinkering_min_hold_s", 5.0)))
        self._high_load_min_hold_s = max(0.0, float(cfg.get("high_load_min_hold_s", 30.0)))
        self._low_battery_min_hold_s = max(0.0, float(cfg.get("low_battery_min_hold_s", 10.0)))
        self._late_night_min_hold_s = max(0.0, float(cfg.get("late_night_min_hold_s", 60.0)))
        self._music_enter_dwell_s = max(0.0, float(cfg.get("music_enter_dwell_s", 1.5)))
        self._music_exit_dwell_s = max(0.0, float(cfg.get("music_exit_dwell_s", 3.0)))
        self._music_min_hold_s = max(0.0, float(cfg.get("music_min_hold_s", 4.0)))
        self._speech_hold_s = max(0.05, float(cfg.get("speech_hold_s", 5.5)))
        self._touch_hold_s = max(0.05, float(cfg.get("touch_hold_s", 3.0)))
        self._chat_thinking_hold_s = max(0.5, float(cfg.get("chat_thinking_hold_s", 30.0)))
        self._affect_inertia_min_s = max(0.0, float(cfg.get("affect_inertia_min_s", _AFFECT_INERTIA_MIN_S)))
        self._affect_inertia_max_s = max(
            self._affect_inertia_min_s,
            float(cfg.get("affect_inertia_max_s", _AFFECT_INERTIA_MAX_S)),
        )
        self._affect_inertia_time_scale = max(0.0001, min(10.0, float(cfg.get("affect_inertia_time_scale", 1.0))))

        self._bedtime_hour = int(cfg.get("bedtime_hour", late_cfg.get("bedtime_hour", 1)))
        self._bedtime_minute = int(cfg.get("bedtime_minute", late_cfg.get("bedtime_minute", 0)))
        self._morning_cutoff_hour = int(cfg.get("morning_cutoff_hour", late_cfg.get("morning_cutoff_hour", 5)))
        self._morning_start_hour = int(cfg.get("morning_start_hour", inner_cfg.get("morning_start_hour", 5)))
        self._morning_end_hour = int(cfg.get("morning_end_hour", inner_cfg.get("morning_end_hour", 11)))
        self._morning_coffee_duration_s = max(
            0.01,
            float(cfg.get("morning_coffee_duration_s", inner_cfg.get("morning_coffee_duration_s", 2700.0))),
        )
        self._zzz_idle_min_s = max(1.0, float(cfg.get("zzz_idle_min_s", inner_cfg.get("zzz_idle_min_s", 60.0))))
        self._jitter_ratio = max(0.0, min(0.5, float(cfg.get("jitter_ratio", 0.0))))

        self._reset_runtime_flags()

        state = self._state()
        if state is not None:
            state.set_fact("choreographer.active", True)
            self._last_pose = state.mood
            self._last_props = tuple(sorted(getattr(state, "active_props", ()) or ()))
            if state.has_fact("power.battery_low"):
                self._low_battery_raw = True
                self._low_battery_effective = True
                self._low_battery_entered_at = self._clock()
        else:
            self._last_pose = "chill"
            self._last_props = ()

        dt = self._now_dt_provider()
        self._evaluate_late_night(dt)
        self._evaluate_morning_coffee(dt)
        self._schedule_late_night_boundary(dt)
        self._reconcile(reason="start")

    async def stop(self) -> None:
        self._cancel_all_timers()
        state = self._state()
        if state is not None:
            state.delete_fact("choreographer.active")
            state.delete_fact("power.battery_low")
        self._reset_runtime_flags()
        self._ctx = None

    def _reset_runtime_flags(self) -> None:
        self._bubble_active = False
        self._chat_thinking = False
        self._touch_active = False
        self._affect_pose_hold = None
        self._affect_pose_soften_target = None
        self._affect_pose_remaining_s = 0.0
        self._pending_affect_pose = None
        self._pending_affect_tau_s = 0.0
        self._debug_spiral_active = False
        self._recoil_seq = 0
        self._recoil_orient_armed = False
        self._recoil_flinch_armed = False
        self._last_recoil_r_orient = 0.0
        self._last_recoil_r_flinch = 0.0
        self._active_worker_jobs.clear()
        self._active_rsi_runs.clear()
        self._active_project_runs.clear()
        self._last_worker_job_type = ""
        self._last_rsi_slug = ""
        self._last_project_slug = ""
        self._tinkering_effective = False
        self._tinkering_entered_at = 0.0
        self._high_load_raw = False
        self._high_load_effective = False
        self._high_load_entered_at = 0.0
        self._low_battery_raw = False
        self._low_battery_effective = False
        self._low_battery_entered_at = 0.0
        self._late_night_raw = False
        self._late_night_effective = False
        self._late_night_entered_at = 0.0
        self._music_effective = False
        self._music_want_exit = False
        self._music_entered_at = 0.0
        self._coffee_date = None
        self._coffee_active = False
        self._zzz_active = False
        self._idle_s = 0.0
        self._cursor_stationary = False
        self._last_ambient = None
        self._last_pose = None
        self._last_props = ()
        self._last_activity = None
        self._last_inner_state_sig = None

    @staticmethod
    def _cancel_timer(handle: asyncio.TimerHandle | None) -> None:
        if handle is not None:
            handle.cancel()

    def _cancel_all_timers(self) -> None:
        for attr in (
            "_tinkering_hold_timer",
            "_high_load_hold_timer",
            "_low_battery_hold_timer",
            "_late_night_hold_timer",
            "_late_night_boundary_timer",
            "_music_enter_timer",
            "_music_exit_timer",
            "_music_hold_timer",
            "_coffee_timer",
            "_bubble_timer",
            "_touch_timer",
            "_chat_thinking_timer",
            "_affect_inertia_timer",
        ):
            self._cancel_timer(getattr(self, attr))
            setattr(self, attr, None)

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    def _get_loop(self) -> asyncio.AbstractEventLoop | None:
        if self._loop is not None:
            return self._loop
        try:
            self._loop = asyncio.get_running_loop()
            return self._loop
        except RuntimeError:
            return None

    # ------------------------------------------------------------------
    # StateVector forwarding (strictly trusted structural/numeric only)
    # ------------------------------------------------------------------

    def _forward_state_vector(
        self,
        state: CompanionState | None,
        *,
        apply_topic: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        if state is None or not hasattr(state, "state_vector"):
            return
        sv = getattr(state, "state_vector", None)
        if sv is None:
            return
        dt = self._now_dt_provider()
        late_night = (1 <= dt.hour < 5) or self._late_night_effective or state.has_fact("late_night.pose_applied")
        active_contract = state.active_contract is not None
        battery_low = self._low_battery_effective or bool(state.has_fact("power.battery_low"))
        tier = str(state.get_fact("familiarity.v2_tier", "new") or "new")
        eff_idle = self._effective_idle_seconds()

        if apply_topic is not None and hasattr(sv, "apply_event"):
            try:
                sv.apply_event(
                    apply_topic,
                    payload,
                    hour=dt.hour,
                    late_night=late_night,
                    battery_low=battery_low,
                    active_contract=active_contract,
                    idle_s=eff_idle,
                    zzz_active=self._zzz_active,
                    familiarity_tier=tier,
                )
            except TypeError:
                sv.apply_event(apply_topic, payload)
        elif hasattr(sv, "evaluate"):
            try:
                sv.evaluate(
                    hour=dt.hour,
                    late_night=late_night,
                    battery_low=battery_low,
                    active_contract=active_contract,
                    idle_s=eff_idle,
                    zzz_active=self._zzz_active,
                    familiarity_tier=tier,
                )
            except TypeError:
                sv.evaluate()

    def _effective_idle_seconds(self) -> float:
        idle = self._idle_s
        if self._idle_provider is not None:
            try:
                idle = max(idle, float(self._idle_provider()))
            except Exception:
                pass
        return max(0.0, idle)

    # ------------------------------------------------------------------
    # Tier Enter / Exit & Min-Hold Timers
    # ------------------------------------------------------------------

    def _enter_tinkering(self) -> None:
        self._cancel_timer(self._tinkering_hold_timer)
        self._tinkering_hold_timer = None
        if not self._tinkering_effective:
            self._tinkering_effective = True
            self._tinkering_entered_at = self._clock()

    def _maybe_exit_tinkering(self) -> None:
        if self._active_worker_jobs or self._active_rsi_runs or self._active_project_runs or not self._tinkering_effective:
            return
        elapsed = max(0.0, self._clock() - self._tinkering_entered_at)
        remaining = self._tinkering_min_hold_s - elapsed
        if remaining <= 0.0:
            self._tinkering_effective = False
            return
        if self._tinkering_hold_timer is None:
            loop = self._get_loop()
            if loop is not None:
                self._tinkering_hold_timer = loop.call_later(remaining, self._on_tinkering_hold_expired)

    def _on_tinkering_hold_expired(self) -> None:
        self._tinkering_hold_timer = None
        if self._ctx is None:
            return
        if not self._active_worker_jobs and not self._active_rsi_runs and not self._active_project_runs:
            self._tinkering_effective = False
        self._reconcile(reason="tinkering_hold_expired")

    def _enter_high_load(self) -> None:
        self._cancel_timer(self._high_load_hold_timer)
        self._high_load_hold_timer = None
        self._high_load_raw = True
        if not self._high_load_effective:
            self._high_load_effective = True
            self._high_load_entered_at = self._clock()

    def _exit_high_load(self) -> None:
        self._high_load_raw = False
        if not self._high_load_effective:
            return
        elapsed = max(0.0, self._clock() - self._high_load_entered_at)
        remaining = self._high_load_min_hold_s - elapsed
        if remaining <= 0.0:
            self._high_load_effective = False
            return
        if self._high_load_hold_timer is None:
            loop = self._get_loop()
            if loop is not None:
                self._high_load_hold_timer = loop.call_later(remaining, self._on_high_load_hold_expired)

    def _on_high_load_hold_expired(self) -> None:
        self._high_load_hold_timer = None
        if self._ctx is None:
            return
        if not self._high_load_raw:
            self._high_load_effective = False
        self._reconcile(reason="high_load_hold_expired")

    def _enter_low_battery(self, state: CompanionState | None) -> None:
        self._cancel_timer(self._low_battery_hold_timer)
        self._low_battery_hold_timer = None
        self._low_battery_raw = True
        if state is not None:
            state.set_fact("power.battery_low", True)
        if not self._low_battery_effective:
            self._low_battery_effective = True
            self._low_battery_entered_at = self._clock()

    def _exit_low_battery(self, state: CompanionState | None) -> None:
        self._low_battery_raw = False
        if state is not None:
            state.delete_fact("power.battery_low")
        if not self._low_battery_effective:
            return
        elapsed = max(0.0, self._clock() - self._low_battery_entered_at)
        remaining = self._low_battery_min_hold_s - elapsed
        if remaining <= 0.0:
            self._low_battery_effective = False
            return
        if self._low_battery_hold_timer is None:
            loop = self._get_loop()
            if loop is not None:
                self._low_battery_hold_timer = loop.call_later(remaining, self._on_low_battery_hold_expired)

    def _on_low_battery_hold_expired(self) -> None:
        self._low_battery_hold_timer = None
        if self._ctx is None:
            return
        if not self._low_battery_raw:
            self._low_battery_effective = False
        self._reconcile(reason="low_battery_hold_expired")

    def _evaluate_late_night(self, dt: datetime) -> None:
        late = is_late_night_time(
            dt,
            bedtime_hour=self._bedtime_hour,
            bedtime_minute=self._bedtime_minute,
            morning_cutoff_hour=self._morning_cutoff_hour,
        )
        if late:
            self._cancel_timer(self._late_night_hold_timer)
            self._late_night_hold_timer = None
            self._late_night_raw = True
            if not self._late_night_effective:
                self._late_night_effective = True
                self._late_night_entered_at = self._clock()
        else:
            self._late_night_raw = False
            if self._late_night_effective:
                elapsed = max(0.0, self._clock() - self._late_night_entered_at)
                remaining = self._late_night_min_hold_s - elapsed
                if remaining <= 0.0:
                    self._late_night_effective = False
                elif self._late_night_hold_timer is None:
                    loop = self._get_loop()
                    if loop is not None:
                        self._late_night_hold_timer = loop.call_later(remaining, self._on_late_night_hold_expired)

    def _on_late_night_hold_expired(self) -> None:
        self._late_night_hold_timer = None
        if self._ctx is None:
            return
        if not self._late_night_raw:
            self._late_night_effective = False
        self._reconcile(reason="late_night_hold_expired")

    def _schedule_late_night_boundary(self, dt: datetime) -> None:
        self._cancel_timer(self._late_night_boundary_timer)
        self._late_night_boundary_timer = None
        loop = self._get_loop()
        if loop is None:
            return

        late = is_late_night_time(
            dt,
            bedtime_hour=self._bedtime_hour,
            bedtime_minute=self._bedtime_minute,
            morning_cutoff_hour=self._morning_cutoff_hour,
        )
        if late:
            target = dt.replace(hour=self._morning_cutoff_hour % 24, minute=0, second=0, microsecond=0)
        else:
            target = dt.replace(hour=self._bedtime_hour % 24, minute=self._bedtime_minute % 60, second=0, microsecond=0)
        if target <= dt:
            target = target + timedelta(days=1)
        delay_s = max(1.0, (target - dt).total_seconds())
        self._late_night_boundary_timer = loop.call_later(delay_s, self._on_late_night_boundary)

    def _on_late_night_boundary(self) -> None:
        self._late_night_boundary_timer = None
        if self._ctx is None:
            return
        dt = self._now_dt_provider()
        self._evaluate_late_night(dt)
        self._evaluate_morning_coffee(dt)
        self._schedule_late_night_boundary(dt)
        self._reconcile(reason="late_night_boundary")

    # ------------------------------------------------------------------
    # P7 Music Hysteresis (1.5s enter / 3.0s exit / 4.0s min-hold)
    # ------------------------------------------------------------------

    def _on_media_playing_signal(self) -> None:
        self._cancel_timer(self._music_exit_timer)
        self._music_exit_timer = None
        self._cancel_timer(self._music_hold_timer)
        self._music_hold_timer = None
        self._music_want_exit = False
        if self._music_effective:
            return
        if self._music_enter_timer is None:
            if self._music_enter_dwell_s <= 0.0:
                self._activate_music()
            else:
                loop = self._get_loop()
                if loop is not None:
                    self._music_enter_timer = loop.call_later(
                        self._music_enter_dwell_s,
                        self._on_music_enter_dwell_expired,
                    )

    def _on_music_enter_dwell_expired(self) -> None:
        self._music_enter_timer = None
        if self._ctx is None:
            return
        self._activate_music()
        self._reconcile(reason="music_enter")

    def _activate_music(self) -> None:
        if self._music_effective:
            return
        self._music_effective = True
        self._music_entered_at = self._clock()
        self._forward_state_vector(
            self._state(),
            apply_topic="sense.media.playing",
            payload={"playing": True},
        )

    def _on_media_stopped_signal(self) -> None:
        self._cancel_timer(self._music_enter_timer)
        self._music_enter_timer = None
        if not self._music_effective:
            return
        self._music_want_exit = True
        if self._music_exit_timer is None and self._music_hold_timer is None:
            if self._music_exit_dwell_s <= 0.0:
                self._on_music_exit_dwell_expired()
            else:
                loop = self._get_loop()
                if loop is not None:
                    self._music_exit_timer = loop.call_later(
                        self._music_exit_dwell_s,
                        self._on_music_exit_dwell_expired,
                    )

    def _on_music_exit_dwell_expired(self) -> None:
        self._music_exit_timer = None
        if self._ctx is None or not self._music_want_exit:
            return
        elapsed = max(0.0, self._clock() - self._music_entered_at)
        remaining = self._music_min_hold_s - elapsed
        if remaining <= 0.0:
            self._music_effective = False
            self._music_want_exit = False
            self._reconcile(reason="music_exit")
        else:
            loop = self._get_loop()
            if loop is not None:
                self._music_hold_timer = loop.call_later(remaining, self._on_music_hold_expired)

    def _on_music_hold_expired(self) -> None:
        self._music_hold_timer = None
        if self._ctx is None:
            return
        if self._music_want_exit:
            self._music_effective = False
            self._music_want_exit = False
        self._reconcile(reason="music_hold_expired")

    # ------------------------------------------------------------------
    # P8 Circadian Props (coffee, zzz) & P2 Speech / Touch Timers
    # ------------------------------------------------------------------

    def _evaluate_morning_coffee(self, dt: datetime) -> None:
        if not (self._morning_start_hour <= dt.hour < self._morning_end_hour):
            self._cancel_timer(self._coffee_timer)
            self._coffee_timer = None
            self._coffee_active = False
            return
        today = dt.date()
        if self._coffee_date == today:
            return
        self._coffee_date = today
        self._coffee_active = True
        self._cancel_timer(self._coffee_timer)
        self._coffee_timer = None
        loop = self._get_loop()
        if loop is not None:
            dur = (
                apply_jitter(self._morning_coffee_duration_s, self._jitter_ratio, rng=self._rng, min_seconds=0.05)
                if self._jitter_ratio > 0.0
                else self._morning_coffee_duration_s
            )
            self._coffee_timer = loop.call_later(dur, self._on_coffee_timeout)

    def _on_coffee_timeout(self) -> None:
        self._coffee_timer = None
        if self._ctx is None:
            return
        self._coffee_active = False
        self._reconcile(reason="coffee_timeout")

    def compute_pose_inertia_s(self, state: CompanionState | None) -> float:
        """Compute Tier P2.5 post-bubble pose inertia duration in [25, 180]s (0s if I_aff < 0.22)."""
        if state is None:
            return 0.0
        eng = getattr(state, "affect_engine", None)
        if eng is None:
            return 0.0
        val, arousal, _dom = eng.core_affect()
        cortisol = float(eng.n[3]) if len(eng.n) > 3 else 0.20
        _pv, _pa, p_ache = eng.phasic_net()
        i_aff = max(abs(float(val)), float(arousal) - 0.45, cortisol - 0.35, float(p_ache))
        if i_aff < _AFFECT_INERTIA_THRESHOLD:
            return 0.0
        raw_tau = 18.0 + 145.0 * i_aff
        return max(self._affect_inertia_min_s, min(self._affect_inertia_max_s, raw_tau))

    def _clear_affect_inertia(self, *, clear_pending: bool = True) -> None:
        self._cancel_timer(self._affect_inertia_timer)
        self._affect_inertia_timer = None
        self._affect_pose_hold = None
        self._affect_pose_soften_target = None
        self._affect_pose_remaining_s = 0.0
        if clear_pending:
            self._pending_affect_pose = None
            self._pending_affect_tau_s = 0.0

    def _arm_affect_inertia(self, pose: str, tau_s: float) -> None:
        self._cancel_timer(self._affect_inertia_timer)
        self._affect_inertia_timer = None
        eff_total = max(0.01, float(tau_s) * self._affect_inertia_time_scale)
        self._affect_pose_hold = pose
        soften_target = _AFFECT_POSE_SOFTEN_MAP.get(pose)
        if soften_target is not None:
            half = max(0.005, eff_total * 0.5)
            self._affect_pose_soften_target = soften_target
            self._affect_pose_remaining_s = half
            first_delay = half
        else:
            self._affect_pose_soften_target = None
            self._affect_pose_remaining_s = 0.0
            first_delay = eff_total
        loop = self._get_loop()
        if loop is not None:
            self._affect_inertia_timer = loop.call_later(first_delay, self._on_affect_inertia_tick)

    def _on_affect_inertia_tick(self) -> None:
        self._affect_inertia_timer = None
        if self._ctx is None:
            return
        state = self._state()
        if state is not None and (state.fullscreen_active or _is_grounded_locked(state)):
            self._clear_affect_inertia(clear_pending=True)
            self._reconcile(reason="affect_inertia_cancelled")
            return
        if self._affect_pose_soften_target is not None:
            self._affect_pose_hold = self._affect_pose_soften_target
            self._affect_pose_soften_target = None
            rem = max(0.005, self._affect_pose_remaining_s)
            self._affect_pose_remaining_s = 0.0
            loop = self._get_loop()
            if loop is not None:
                self._affect_inertia_timer = loop.call_later(rem, self._on_affect_inertia_tick)
            self._reconcile(reason="affect_inertia_soften")
            return
        self._affect_pose_hold = None
        self._reconcile(reason="affect_inertia_expired")

    def _resolve_grounded_posture_hint(self, state: CompanionState | None, eff_idle: float) -> str | None:
        """Differentiate internal phenomenology under safety locks without weakening pose='grounded'."""
        if state is None:
            return None
        eng = getattr(state, "affect_engine", None)
        z_pres = normalize_presence(eff_idle)
        wa = getattr(state, "work_assessment", None)
        work_label = str(getattr(wa, "label", "") or "").strip().lower()
        work_friction = float(getattr(wa, "friction_score", 0.0) or 0.0)
        has_spiral = self._debug_spiral_active or state.has_fact("debug_spiral.cooldown")
        live_struggle = compute_struggle(
            z_pres=z_pres,
            friction_score=work_friction,
            debug_spiral=(work_label == "stuck" or has_spiral),
            chat_age_s=0.0,
        )
        z_hat_struggle = float(eng.z_hat[8]) if (eng is not None and len(eng.z_hat) > 8) else 0.0
        z_struggle = max(live_struggle, z_hat_struggle)
        if z_struggle > 0.4:
            return "grounded_solidarity"
        l_e = float(eng.tanks[0]) if (eng is not None and len(eng.tanks) > 0) else 0.78
        if l_e < 0.30:
            return "grounded_fatigue"
        oxytocin = float(eng.n[4]) if (eng is not None and len(eng.n) > 4) else 0.50
        if oxytocin > 0.60:
            return "grounded_tender"
        return None

    def _emit_somatic_state_update(
        self,
        state: CompanionState | None,
        *,
        fullscreen: bool,
        grounded_locked: bool,
        posture_hint: str,
        eff_idle: float,
        reason: str,
    ) -> None:
        """Emit vagal breath/blink kinematics, affect_summary, and T0 recoil_seq over state.vector.updated."""
        if self._ctx is None or state is None or fullscreen:
            return
        eng = getattr(state, "affect_engine", None)
        sv = getattr(state, "state_vector", None)
        if eng is None or sv is None:
            return
        dt = self._now_dt_provider()
        late_night = (1 <= dt.hour < 5) or self._late_night_effective or state.has_fact("late_night.pose_applied")
        derived = dict(
            sv.derived(
                snark_locked=bool(state.snark_locked),
                frustration_active=bool(state.frustration_active),
                auto_grounded=bool(state.is_auto_grounded()),
                late_night=late_night,
            )
        )
        breath_ms = max(3400, min(5600, int(eng.breath_period_ms())))
        blink_ms = max(3500, min(9000, int(eng.blink_interval_ms())))
        if grounded_locked:
            if posture_hint == "grounded_fatigue":
                breath_ms = max(breath_ms, 5400)
            elif posture_hint == "grounded_tender":
                blink_ms = max(blink_ms, 7800)
        derived["breath_period_ms"] = max(3400, min(5600, breath_ms))
        derived["blink_interval_ms"] = max(3500, min(9000, blink_ms))
        derived["affect_summary"] = eng.affect_summary()

        r_orient = float(eng.r_reflex[0]) if len(eng.r_reflex) > 0 else 0.0
        r_flinch = float(eng.r_reflex[1]) if len(eng.r_reflex) > 1 else 0.0
        if r_orient <= _RECOIL_ORIENT_THRESHOLD:
            self._recoil_orient_armed = False
            self._last_recoil_r_orient = r_orient
        if r_flinch <= _RECOIL_FLINCH_THRESHOLD:
            self._recoil_flinch_armed = False
            self._last_recoil_r_flinch = r_flinch

        recoil_kind: str | None = None
        if eff_idle < 20.0:
            flinch_hit = r_flinch > _RECOIL_FLINCH_THRESHOLD and (
                not self._recoil_flinch_armed or r_flinch > self._last_recoil_r_flinch + 0.10
            )
            orient_hit = r_orient > _RECOIL_ORIENT_THRESHOLD and (
                not self._recoil_orient_armed or r_orient > self._last_recoil_r_orient + 0.10
            )
            if flinch_hit:
                recoil_kind = "flinch"
                self._recoil_flinch_armed = True
                self._last_recoil_r_flinch = r_flinch
                if orient_hit:
                    self._recoil_orient_armed = True
                    self._last_recoil_r_orient = r_orient
            elif orient_hit:
                recoil_kind = "orient"
                self._recoil_orient_armed = True
                self._last_recoil_r_orient = r_orient

        if recoil_kind is not None:
            self._recoil_seq += 1
            derived["recoil_seq"] = self._recoil_seq
            derived["recoil_kind"] = recoil_kind

        axes = {str(k): float(v) for k, v in dict(sv.axes).items()}
        steady_sig = (
            tuple(sorted((k, round(v, 4)) for k, v in axes.items())),
            tuple(sorted((str(k), v) for k, v in derived.items() if k not in ("recoil_seq", "recoil_kind"))),
        )
        if recoil_kind is None and steady_sig == self._last_inner_state_sig:
            return
        self._last_inner_state_sig = steady_sig
        self._ctx.bus.emit_nowait(
            Event(
                topic="state.vector.updated",
                payload={
                    "axes": axes,
                    "derived": derived,
                    "reason": f"choreo:{reason}",
                },
                source="sensory_choreographer",
                priority=Priority.LOW,
            )
        )

    def _on_bubble_timeout(self) -> None:
        self._bubble_timer = None
        if self._ctx is None:
            return
        self._bubble_active = False
        state = self._state()
        fullscreen = bool(state.fullscreen_active) if state is not None else False
        grounded_locked = _is_grounded_locked(state)
        pend_pose = self._pending_affect_pose
        pend_tau = self._pending_affect_tau_s
        self._pending_affect_pose = None
        self._pending_affect_tau_s = 0.0
        if pend_pose is not None and pend_tau > 0.0 and not fullscreen and not grounded_locked:
            self._arm_affect_inertia(pend_pose, pend_tau)
        self._reconcile(reason="bubble_timeout")

    def _on_touch_timeout(self) -> None:
        self._touch_timer = None
        if self._ctx is None:
            return
        self._touch_active = False
        self._reconcile(reason="touch_timeout")

    def _on_chat_thinking_timeout(self) -> None:
        self._chat_thinking_timer = None
        if self._ctx is None:
            return
        self._chat_thinking = False
        self._reconcile(reason="chat_thinking_timeout")

    # ------------------------------------------------------------------
    # 9-Tier Priority Arbitration & EventBus Emission
    # ------------------------------------------------------------------

    def _compute_props(self, state: CompanionState | None) -> tuple[str, ...]:
        has_contract = state is not None and state.active_contract is not None
        candidates: list[str] = []
        if self._tinkering_effective:
            candidates.append("rsi_wrench")
        if self._music_effective:
            candidates.append("headphones")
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
        if self._music_effective:
            return ("music", "Listening to music", "")
        return ("idle", "Idle", "")

    def _reconcile(self, *, reason: str) -> None:
        if self._ctx is None:
            return
        state = self._state()
        fullscreen = bool(state.fullscreen_active) if state is not None else False
        grounded_locked = _is_grounded_locked(state)
        tone_mode = "grounded" if grounded_locked else "normal"

        eff_idle = self._effective_idle_seconds()

        # Ambient tint & lamp mode: P4 > P5 > P6 > grounded nuance > persona > daylight_neutral
        if self._high_load_effective:
            amb_base = _WARM_LOAD_AMBIENT
        elif self._low_battery_effective:
            amb_base = _LOW_BATTERY_AMBIENT
        elif self._late_night_effective:
            amb_base = _LATE_NIGHT_AMBIENT
        else:
            amb_base = _DAYLIGHT_AMBIENT

        # Posture hint: grounded nuance (under safety locks) or P3 > P4 > P5 > contract > normal
        grounded_hint = self._resolve_grounded_posture_hint(state, eff_idle) if grounded_locked else None
        active_personality = str(getattr(state, "personality", "normal") or "normal") if state is not None else "normal"
        persona_profile = get_personality_profile(active_personality)
        if grounded_hint is not None:
            posture_hint = grounded_hint
            if amb_base is _DAYLIGHT_AMBIENT:
                if grounded_hint == "grounded_fatigue":
                    amb_base = _GROUNDED_FATIGUE_AMBIENT
                elif grounded_hint == "grounded_tender":
                    amb_base = _GROUNDED_TENDER_AMBIENT
        elif self._tinkering_effective:
            posture_hint = "focused"
        elif self._high_load_effective:
            posture_hint = "curious"
        elif self._low_battery_effective:
            posture_hint = "tired"
        elif state is not None and state.active_contract is not None:
            posture_hint = "focused"
        else:
            posture_hint = "normal"

        if (
            not grounded_locked
            and amb_base is _DAYLIGHT_AMBIENT
            and persona_profile.ambient_tint is not None
        ):
            amb_base = persona_profile.ambient_tint

        # Cadence & tinkering: P0 hard hide forces 0/False; P7 clamps on idle >= 20s or stationary cursor
        tinkering_active = bool(self._tinkering_effective and not fullscreen)
        if fullscreen:
            cadence_bpm = 0
        elif self._music_effective and eff_idle < 20.0 and not self._cursor_stationary:
            cadence_bpm = 100
        else:
            cadence_bpm = 0

        ambient_payload: dict[str, Any] = {
            "tint_name": amb_base["tint_name"],
            "tint_hex": amb_base["tint_hex"],
            "tint_alpha": float(amb_base["tint_alpha"]),
            "lamp_mode": amb_base["lamp_mode"],
            "posture_hint": posture_hint,
            "cadence_bpm": cadence_bpm,
            "tinkering_active": tinkering_active,
            "suspend_render": fullscreen,
            "tone_mode": tone_mode,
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

        # Activity status (safe structural summary; never wakes overlay)
        act_tuple = self._compute_activity_status(state)
        if act_tuple != self._last_activity:
            self._last_activity = act_tuple
            self._ctx.bus.emit_nowait(
                Event(
                    topic="avatar.activity.status",
                    payload={
                        "kind": act_tuple[0],
                        "label": act_tuple[1],
                        "detail": act_tuple[2],
                    },
                    source="sensory_choreographer",
                    priority=Priority.LOW,
                )
            )

        # P0 Hard Hide freezes pose & prop updates while fullscreen is active
        if fullscreen:
            return

        # Pose arbitration: P1 > P2(hold) > P2.5(affect inertia) > P3 > P4 > P5 > P6 > contract > chill
        p2_hold = self._bubble_active or self._chat_thinking or self._touch_active
        desired_pose: str | None
        if grounded_locked:
            desired_pose = "grounded"
        elif p2_hold:
            desired_pose = None
        elif self._affect_pose_hold is not None:
            desired_pose = self._affect_pose_hold
        elif self._tinkering_effective or self._high_load_effective:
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

        # Orthogonal props arbitration (max 3)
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

        # Vagal breath/blink kinematics, affect_summary, and active-desktop T0 recoil_seq
        self._emit_somatic_state_update(
            state,
            fullscreen=fullscreen,
            grounded_locked=grounded_locked,
            posture_hint=posture_hint,
            eff_idle=eff_idle,
            reason=reason,
        )

    # ------------------------------------------------------------------
    # EventBus Handler
    # ------------------------------------------------------------------

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        topic = event.topic
        p = event.payload
        state = self._state()
        dt = self._now_dt_provider()
        sv_topic: str | None = None
        sv_payload: Mapping[str, Any] | None = None

        if topic == "system.started":
            self._evaluate_late_night(dt)
            self._evaluate_morning_coffee(dt)
            self._schedule_late_night_boundary(dt)
            self._forward_state_vector(state)
            self._reconcile(reason="system_started")
            return

        if topic in ("sense.fullscreen.entered", "sense.fullscreen.exited"):
            if topic == "sense.fullscreen.entered":
                self._clear_affect_inertia(clear_pending=True)
            self._evaluate_late_night(dt)
            self._forward_state_vector(state)
            self._reconcile(reason=topic)
            return

        if topic == "sense.window.changed":
            self._idle_s = 0.0
            self._cursor_stationary = False
            self._zzz_active = False
            self._evaluate_late_night(dt)
            self._evaluate_morning_coffee(dt)
            self._forward_state_vector(state)
            self._reconcile(reason="window_changed")
            return

        if topic == "sense.media.changed":
            status = str(p.get("status", "")).strip()
            if status == "Playing":
                self._on_media_playing_signal()
            elif status in ("Paused", "Stopped", "Closed"):
                self._on_media_stopped_signal()
            self._reconcile(reason="media_changed")
            return

        if topic == "sense.media.playing":
            playing = bool(p.get("playing", True))
            st_str = str(p.get("state", "playing" if playing else "paused")).strip().lower()
            if playing and st_str == "playing":
                self._on_media_playing_signal()
            else:
                self._on_media_stopped_signal()
            self._reconcile(reason="media_playing")
            return

        if topic == "sense.power.low_battery":
            self._enter_low_battery(state)
            sv_topic = "sense.power.low_battery"
            sv_payload = p
        elif topic == "sense.power.recovered":
            self._exit_low_battery(state)
            sv_topic = "sense.power.recovered"
            sv_payload = p
        elif topic == "sense.power.ac_changed":
            if bool(p.get("on_ac", False)):
                self._exit_low_battery(state)
                sv_topic = "sense.power.ac_changed"
                sv_payload = p
        elif topic == "sense.system.high_load":
            self._enter_high_load()
            sv_topic = "sense.system.high_load"
            sv_payload = p
        elif topic == "sense.system.recovered":
            self._exit_high_load()
        elif topic == "sense.idle.threshold":
            idle_s = float(p.get("idle_seconds", p.get("threshold_seconds", 0.0)) or 0.0)
            self._idle_s = max(0.0, idle_s)
            if "stationary_cursor" in p:
                self._cursor_stationary = bool(p.get("stationary_cursor"))
            if 0 <= dt.hour < self._morning_cutoff_hour and idle_s >= self._zzz_idle_min_s:
                self._zzz_active = True
            sv_topic = "sense.idle.threshold"
            sv_payload = {"idle_seconds": self._idle_s}
        elif topic == "sense.idle.resumed":
            self._idle_s = 0.0
            self._cursor_stationary = False
            self._zzz_active = False
            self._evaluate_late_night(dt)
            self._evaluate_morning_coffee(dt)
            was_idle = float(p.get("was_idle_seconds", p.get("was_idle", 0.0)) or 0.0)
            sv_topic = "sense.idle.resumed"
            sv_payload = {"was_idle_seconds": was_idle, "was_idle": was_idle}
        elif topic in ("sense.avatar.poked", "sense.avatar.patted", "sense.avatar.touched", "avatar.patted", "sense.avatar.moved"):
            self._idle_s = 0.0
            self._cursor_stationary = False
            self._touch_active = True
            self._cancel_timer(self._touch_timer)
            loop = self._get_loop()
            if loop is not None:
                self._touch_timer = loop.call_later(self._touch_hold_s, self._on_touch_timeout)
            if topic in ("sense.avatar.patted", "avatar.patted"):
                sv_topic = "avatar.patted"
                sv_payload = p
            elif topic == "sense.avatar.poked":
                sv_topic = "sense.avatar.poked"
                sv_payload = p
            elif topic == "sense.avatar.touched":
                sv_topic = "sense.avatar.touched"
                sv_payload = p
        elif topic == "avatar.bubble.show":
            self._bubble_active = True
            self._cancel_timer(self._bubble_timer)
            self._clear_affect_inertia(clear_pending=True)
            raw_pose = p.get("pose") or p.get("mood")
            if isinstance(raw_pose, str) and is_valid_pose(raw_pose) and raw_pose != "chill":
                tau = self.compute_pose_inertia_s(state)
                if tau > 0.0:
                    self._pending_affect_pose = raw_pose
                    self._pending_affect_tau_s = tau
            raw_dur = p.get("duration_ms")
            if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and raw_dur > 0:
                hold_s = max(0.05, float(raw_dur) / 1000.0)
            else:
                hold_s = self._speech_hold_s
            loop = self._get_loop()
            if loop is not None:
                self._bubble_timer = loop.call_later(hold_s, self._on_bubble_timeout)
        elif topic == "avatar.bubble.clear":
            self._cancel_timer(self._bubble_timer)
            self._bubble_timer = None
            self._bubble_active = False
            self._clear_affect_inertia(clear_pending=True)
        elif topic == "chat.status":
            st_val = str(p.get("status", "idle") or "idle").strip().lower()
            if st_val in _THINKING_CHAT_STATUSES:
                self._chat_thinking = True
                self._cancel_timer(self._chat_thinking_timer)
                loop = self._get_loop()
                if loop is not None:
                    self._chat_thinking_timer = loop.call_later(
                        self._chat_thinking_hold_s,
                        self._on_chat_thinking_timeout,
                    )
            elif st_val in _IDLE_CHAT_STATUSES:
                self._cancel_timer(self._chat_thinking_timer)
                self._chat_thinking_timer = None
                self._chat_thinking = False
        elif topic == "chat.assistant.reply":
            self._cancel_timer(self._chat_thinking_timer)
            self._chat_thinking_timer = None
            self._chat_thinking = False
            raw_pose = p.get("pose") or p.get("mood")
            fullscreen_now = bool(state.fullscreen_active) if state is not None else False
            grounded_now = _is_grounded_locked(state)
            if (
                isinstance(raw_pose, str)
                and is_valid_pose(raw_pose)
                and raw_pose != "chill"
                and not fullscreen_now
                and not grounded_now
            ):
                tau = self.compute_pose_inertia_s(state)
                if tau > 0.0:
                    if self._bubble_active:
                        self._pending_affect_pose = raw_pose
                        self._pending_affect_tau_s = tau
                    else:
                        self._arm_affect_inertia(raw_pose, tau)
                elif not self._bubble_active:
                    self._clear_affect_inertia(clear_pending=True)
            elif not self._bubble_active:
                self._clear_affect_inertia(clear_pending=True)
        elif topic in ("state.snark_lock.set", "state.frustration.set", "state.auto_grounded.set"):
            if _is_grounded_locked(state):
                self._clear_affect_inertia(clear_pending=True)
        elif topic == "state.personality.set":
            self._clear_affect_inertia(clear_pending=True)
        elif topic == "state.outfit.set":
            pass
        elif topic == "state.contract.cleared":
            self._debug_spiral_active = False
        elif topic == "worker.job.started":
            jid = p.get("job_id", "default")
            self._active_worker_jobs.add(jid)
            self._last_worker_job_type = str(p.get("job_type", "") or "").strip()
            self._enter_tinkering()
        elif topic == "worker.job.finished":
            jid = p.get("job_id", "default")
            self._active_worker_jobs.discard(jid)
            if "job_id" not in p:
                self._active_worker_jobs.clear()
            self._maybe_exit_tinkering()
            sv_topic = "worker.job.finished"
            sv_payload = p
        elif topic == "rsi.run.started":
            rid = p.get("run_id", "default")
            self._active_rsi_runs.add(rid)
            self._last_rsi_slug = str(p.get("slug", "") or "").strip()
            self._enter_tinkering()
        elif topic == "rsi.run.finished":
            rid = p.get("run_id", "default")
            self._active_rsi_runs.discard(rid)
            if "run_id" not in p:
                self._active_rsi_runs.clear()
            self._maybe_exit_tinkering()
        elif topic == "project.run.started":
            rid = p.get("run_id", "default")
            self._active_project_runs.add(rid)
            self._last_project_slug = str(p.get("slug", "") or "").strip()
            self._enter_tinkering()
        elif topic == "project.run.finished":
            rid = p.get("run_id", "default")
            self._active_project_runs.discard(rid)
            if "run_id" not in p:
                self._active_project_runs.clear()
            self._maybe_exit_tinkering()
        elif topic == "rule.self_corrected":
            self._debug_spiral_active = False
            sv_topic = topic
            sv_payload = p
        elif topic == "rule.debug_spiral":
            self._debug_spiral_active = True
            sv_topic = topic
            sv_payload = p
        elif topic == "sense.work.debug_spiral":
            self._debug_spiral_active = True
            sv_topic = "rule.debug_spiral"
            sv_payload = p
        elif topic == "state.work_assessment.changed":
            wa_label = str(p.get("label", "") or "").strip().lower()
            if wa_label == "stuck":
                self._debug_spiral_active = True
            elif wa_label == "flowing":
                self._debug_spiral_active = False
            sv_topic = "work_assessment"
            sv_payload = p
        elif topic == "reaction.intent":
            if bool(p.get("is_distraction_nudge", False)):
                sv_topic = "reaction.intent"
                sv_payload = p

        self._forward_state_vector(state, apply_topic=sv_topic, payload=sv_payload)
        self._reconcile(reason=topic)
