from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from core.affect import KiriAffectEngine
from core.bus import Event, EventBus, Priority
from ui.protocol import (
    DEFAULT_OUTFIT,
    DEFAULT_PERSONALITY,
    is_valid_personality,
    is_valid_pose,
    is_valid_prop,
    normalize_props,
    sanitize_outfit_id,
)

WorkLabel = Literal["flowing", "stuck", "dodging", "unclear"]
VALID_WORK_LABELS: tuple[str, ...] = ("flowing", "stuck", "dodging", "unclear")
VALID_WORK_OVERRIDES: tuple[str, ...] = ("stuck", "dodging", "break")

KIRI_AXES: Final[tuple[str, ...]] = (
    "energy",
    "curiosity",
    "warmth",
    "focus_sync",
    "restlessness",
)
KIRI_AXIS_DEFAULTS: Final[dict[str, float]] = {
    "energy": 0.72,
    "curiosity": 0.45,
    "warmth": 0.50,
    "focus_sync": 0.35,
    "restlessness": 0.20,
}
KIRI_AXIS_DECAY_RATES: Final[dict[str, float]] = {
    "energy": 0.00385,
    "curiosity": 0.01540,
    "warmth": 0.00289,
    "focus_sync": 0.02310,
    "restlessness": 0.02773,
}
CANONICAL_INNER_BANDS: Final[tuple[str, ...]] = (
    "grounded_steady",
    "quiet_sleepy",
    "focused_copilot",
    "restless_fidget",
    "curious_alert",
    "warm_chill",
)
_WARMTH_EVENT_SOFT_FLOOR: Final[float] = 0.25


def _clamp01(value: Any, *, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(0.0, min(1.0, num))


class KiriStateVector:
    """5-axis internal state with lazy analytical Ornstein-Uhlenbeck decay (zero polling)."""

    def __init__(
        self,
        *,
        energy: float = KIRI_AXIS_DEFAULTS["energy"],
        curiosity: float = KIRI_AXIS_DEFAULTS["curiosity"],
        warmth: float = KIRI_AXIS_DEFAULTS["warmth"],
        focus_sync: float = KIRI_AXIS_DEFAULTS["focus_sync"],
        restlessness: float = KIRI_AXIS_DEFAULTS["restlessness"],
        last_evaluated_ts: float | None = None,
        last_event_topic: str = "",
        clock: Callable[[], float] = time.time,
        cooldown_clock: Callable[[], float] | None = None,
        now_dt_provider: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._clock = clock
        self._cooldown_clock = cooldown_clock
        self._now_dt_provider = now_dt_provider
        self.energy: float = _clamp01(energy, default=KIRI_AXIS_DEFAULTS["energy"])
        self.curiosity: float = _clamp01(curiosity, default=KIRI_AXIS_DEFAULTS["curiosity"])
        self.warmth: float = _clamp01(warmth, default=KIRI_AXIS_DEFAULTS["warmth"])
        self.focus_sync: float = _clamp01(focus_sync, default=KIRI_AXIS_DEFAULTS["focus_sync"])
        self.restlessness: float = _clamp01(restlessness, default=KIRI_AXIS_DEFAULTS["restlessness"])
        init_ts = float(clock()) if last_evaluated_ts is None else float(last_evaluated_ts)
        self.last_evaluated_ts: float = init_ts if math.isfinite(init_ts) else float(clock())
        self.last_event_topic: str = str(last_event_topic or "")
        self._cooldowns: dict[str, float] = {}
        self._flushed_axes: dict[str, float] = self.axes
        self._last_flush_ts: float = self._current_cooldown_now()

    def _current_cooldown_now(self) -> float:
        fn = self._cooldown_clock if self._cooldown_clock is not None else self._clock
        return float(fn())

    @property
    def axes(self) -> dict[str, float]:
        return {
            "energy": self.energy,
            "curiosity": self.curiosity,
            "warmth": self.warmth,
            "focus_sync": self.focus_sync,
            "restlessness": self.restlessness,
        }

    def compute_targets(
        self,
        *,
        hour: int | None = None,
        late_night: bool | None = None,
        battery_low: bool = False,
        active_contract: bool = False,
        idle_s: float = 0.0,
        zzz_active: bool = False,
        familiarity_tier: str = "new",
    ) -> dict[str, float]:
        eff_hour = self._now_dt_provider().hour if hour is None else (int(hour) % 24)
        eff_late_night = (1 <= eff_hour < 5) if late_night is None else bool(late_night)
        eff_idle = max(0.0, float(idle_s))

        if 1 <= eff_hour < 5:
            energy_target = 0.30
        elif eff_hour >= 22 or eff_hour < 7:
            energy_target = 0.55
        else:
            energy_target = 0.72
        if battery_low:
            energy_target -= 0.15
        energy_target = _clamp01(energy_target, default=0.72)

        if active_contract:
            curiosity_target = 0.55
        elif eff_idle >= 600.0:
            curiosity_target = 0.30
        else:
            curiosity_target = 0.45

        tier_norm = str(familiarity_tier or "new").strip().lower()
        tier_bonus = 0.15 if tier_norm == "old_roommate" else (0.08 if tier_norm == "settled" else 0.0)
        warmth_target = min(0.85, 0.50 + tier_bonus + (0.05 if eff_late_night else 0.0))

        if active_contract:
            focus_target = 0.75
        elif eff_idle >= 300.0:
            focus_target = 0.15
        else:
            focus_target = 0.35

        if zzz_active:
            restless_target = 0.08
        elif 180.0 <= eff_idle < 900.0 and not eff_late_night:
            restless_target = 0.35
        else:
            restless_target = 0.20

        return {
            "energy": energy_target,
            "curiosity": curiosity_target,
            "warmth": warmth_target,
            "focus_sync": focus_target,
            "restlessness": restless_target,
        }

    def evaluate(
        self,
        *,
        now: float | None = None,
        hour: int | None = None,
        late_night: bool | None = None,
        battery_low: bool = False,
        active_contract: bool = False,
        idle_s: float = 0.0,
        zzz_active: bool = False,
        familiarity_tier: str = "new",
    ) -> dict[str, float]:
        cur = float(self._clock()) if now is None else float(now)
        dt_min = max(0.0, (cur - self.last_evaluated_ts) / 60.0)
        targets = self.compute_targets(
            hour=hour,
            late_night=late_night,
            battery_low=battery_low,
            active_contract=active_contract,
            idle_s=idle_s,
            zzz_active=zzz_active,
            familiarity_tier=familiarity_tier,
        )
        if dt_min > 0.0:
            for axis in KIRI_AXES:
                x_prev = getattr(self, axis)
                x_target = targets[axis]
                lam = KIRI_AXIS_DECAY_RATES[axis]
                x_next = _clamp01(
                    x_target + (x_prev - x_target) * math.exp(-lam * dt_min),
                    default=KIRI_AXIS_DEFAULTS[axis],
                )
                setattr(self, axis, x_next)
        self.last_evaluated_ts = cur
        return self.axes

    def _resolve_event_spec(
        self,
        topic: str,
        payload: Mapping[str, Any],
    ) -> tuple[str, float, tuple[float, float, float, float, float]] | None:
        t = str(topic or "").strip().lower()
        if not t:
            return None

        if t == "user.quick_reply":
            if str(payload.get("provenance", "")).strip().lower() == "external_untrusted":
                return None
            mode = str(payload.get("mode", "banter") or "banter").strip().lower()
            if mode == "tutor":
                return ("user.quick_reply:tutor", 10.0, (-0.01, 0.10, 0.04, 0.08, -0.10))
            return ("user.quick_reply:chat", 10.0, (0.02, 0.06, 0.04, 0.02, -0.08))

        if t == "state.contract.set":
            return ("state.contract.set", 30.0, (0.04, 0.06, 0.02, 0.22, -0.12))

        if t == "state.contract.cleared":
            if bool(payload.get("completed", False)):
                return ("state.contract.cleared:completed", 30.0, (-0.03, 0.04, 0.10, 0.10, -0.15))
            return ("state.contract.cleared:cancelled", 30.0, (-0.02, 0.00, 0.00, -0.15, 0.08))

        if t == "reaction.intent":
            if not bool(payload.get("is_distraction_nudge", False)):
                return None
            raw_strike = payload.get("strike", 1)
            strike = 1 if isinstance(raw_strike, bool) else int(raw_strike or 1)
            if strike >= 2:
                return ("reaction.intent:distraction_2", 300.0, (-0.02, -0.05, -0.04, -0.20, -0.05))
            return ("reaction.intent:distraction_1", 60.0, (0.00, -0.03, -0.02, -0.14, 0.10))

        if t == "rule.self_corrected":
            return ("rule.self_corrected", 120.0, (0.02, 0.03, 0.04, 0.14, -0.08))

        if t == "rule.debug_spiral" or (
            t == "work_assessment" and str(payload.get("label", "")).strip().lower() == "stuck"
        ):
            return ("rule.debug_spiral", 300.0, (-0.05, 0.08, 0.06, 0.05, 0.06))

        if t in ("sense.power.low_battery", "sense.battery.low"):
            return ("sense.power.low_battery", 600.0, (-0.15, -0.04, 0.00, -0.04, -0.05))

        if t in ("sense.power.ac_restored", "sense.power.recovered", "sense.battery.ac_restored") or (
            t == "sense.power.ac_changed" and bool(payload.get("on_ac", False))
        ):
            return ("sense.power.recovered", 600.0, (0.12, 0.02, 0.00, 0.00, 0.00))

        if t in ("sense.system.high_load", "sense.system_load.high"):
            return ("sense.system.high_load", 600.0, (-0.06, 0.07, 0.00, -0.03, 0.08))

        if t == "sense.media.playing":
            if "playing" in payload and not bool(payload.get("playing")):
                return None
            if "state" in payload and str(payload.get("state", "")).strip().lower() != "playing":
                return None
            return ("sense.media.playing", 120.0, (0.02, 0.03, 0.04, 0.05, -0.10))

        if t == "sense.idle.threshold":
            raw_idle = payload.get("idle_seconds", payload.get("seconds", payload.get("threshold")))
            if raw_idle is not None and not isinstance(raw_idle, bool):
                try:
                    if float(raw_idle) < 600.0:
                        return None
                except (TypeError, ValueError):
                    return None
            return ("sense.idle.threshold", 300.0, (0.08, -0.08, 0.00, -0.10, -0.15))

        if t == "sense.idle.resumed":
            raw_idle = payload.get("was_idle", payload.get("idle_seconds", payload.get("duration_s")))
            if raw_idle is not None and not isinstance(raw_idle, bool):
                try:
                    if float(raw_idle) < 1800.0:
                        return None
                except (TypeError, ValueError):
                    return None
            return ("sense.idle.resumed", 300.0, (0.10, 0.08, 0.05, 0.00, -0.05))

        if t in ("avatar.patted", "sense.avatar.patted"):
            raw_pats = payload.get("pat_count", 1)
            pat_count = 0 if isinstance(raw_pats, bool) else int(raw_pats or 0)
            if pat_count < 1:
                return None
            return ("avatar.patted", 6.0, (0.01, 0.03, 0.05, 0.00, -0.06))

        if t in ("sense.avatar.poked", "avatar.poked"):
            raw_pokes = payload.get("poke_count", 1)
            poke_count = 1 if isinstance(raw_pokes, bool) else int(raw_pokes or 0)
            if poke_count >= 3:
                return ("sense.avatar.poked:annoyed", 60.0, (-0.02, -0.02, -0.04, -0.03, 0.12))
            if poke_count >= 1:
                return ("sense.avatar.poked:gentle", 30.0, (0.01, 0.04, 0.05, 0.00, -0.06))
            return None

        if t in ("sense.avatar.touched", "avatar.touched"):
            gesture = str(payload.get("gesture", "pat") or "pat").strip().lower()
            if gesture == "tickle":
                return ("avatar.touched:tickle", 4.0, (0.04, 0.06, 0.05, 0.00, 0.04))
            if gesture in ("pat", "tap"):
                return (f"avatar.touched:{gesture}", 4.0, (0.01, 0.03, 0.05, 0.00, -0.05))
            if gesture in ("bonk", "poke"):
                return (f"avatar.touched:{gesture}", 10.0, (-0.02, -0.01, -0.03, -0.02, 0.08))
            return None

        if t in ("worker.job.finished", "background_job.completed"):
            status = str(payload.get("status", "completed") or "").strip().lower()
            if status != "completed":
                return None
            return ("worker.job.finished", 60.0, (-0.02, 0.06, 0.03, 0.02, -0.08))

        return None

    def apply_event(
        self,
        topic: str,
        payload: Mapping[str, Any] | None = None,
        *,
        now: float | None = None,
        hour: int | None = None,
        late_night: bool | None = None,
        battery_low: bool = False,
        active_contract: bool = False,
        idle_s: float = 0.0,
        zzz_active: bool = False,
        familiarity_tier: str = "new",
    ) -> bool:
        """Apply a deterministic numeric delta from a trusted structural/numeric event."""
        p = payload if isinstance(payload, Mapping) else {}
        spec = self._resolve_event_spec(topic, p)
        if spec is None:
            return False

        self.evaluate(
            now=now,
            hour=hour,
            late_night=late_night,
            battery_low=battery_low,
            active_contract=active_contract,
            idle_s=idle_s,
            zzz_active=zzz_active,
            familiarity_tier=familiarity_tier,
        )

        cd_key, cooldown_s, deltas = spec
        cd_now = self._current_cooldown_now() if now is None else float(now)
        if cd_key in self._cooldowns and cd_now < self._cooldowns[cd_key]:
            return False

        self._cooldowns[cd_key] = cd_now + max(0.0, float(cooldown_s))
        for axis, delta in zip(KIRI_AXES, deltas, strict=True):
            old_val = getattr(self, axis)
            new_val = _clamp01(old_val + delta, default=old_val)
            if axis == "warmth" and delta < 0.0:
                soft_floor = min(old_val, _WARMTH_EVENT_SOFT_FLOOR)
                new_val = max(soft_floor, new_val)
            setattr(self, axis, new_val)
        self.last_event_topic = str(topic or "").strip()
        return True

    def tone_mode(
        self,
        *,
        snark_locked: bool = False,
        frustration_active: bool = False,
        auto_grounded: bool = False,
    ) -> str:
        if snark_locked or frustration_active or auto_grounded:
            return "grounded"
        return "normal"

    def band(
        self,
        *,
        snark_locked: bool = False,
        frustration_active: bool = False,
        auto_grounded: bool = False,
        late_night: bool = False,
    ) -> str:
        if self.tone_mode(
            snark_locked=snark_locked,
            frustration_active=frustration_active,
            auto_grounded=auto_grounded,
        ) == "grounded":
            return "grounded_steady"
        if self.energy <= 0.38 or (late_night and self.energy <= 0.50):
            return "quiet_sleepy"
        if self.focus_sync >= 0.65:
            return "focused_copilot"
        if self.restlessness >= 0.55:
            return "restless_fidget"
        if self.curiosity >= 0.65:
            return "curious_alert"
        return "warm_chill"

    @property
    def breath_period_ms(self) -> int:
        return max(3400, min(5600, round(5200 - 1600 * self.energy)))

    @property
    def blink_interval_ms(self) -> int:
        return max(
            3500,
            min(9000, round(4500 + 4000 * self.focus_sync - 1500 * max(0.0, self.restlessness - 0.4))),
        )

    def derived(
        self,
        *,
        snark_locked: bool = False,
        frustration_active: bool = False,
        auto_grounded: bool = False,
        late_night: bool = False,
    ) -> dict[str, Any]:
        t_mode = self.tone_mode(
            snark_locked=snark_locked,
            frustration_active=frustration_active,
            auto_grounded=auto_grounded,
        )
        return {
            "band": self.band(
                snark_locked=snark_locked,
                frustration_active=frustration_active,
                auto_grounded=auto_grounded,
                late_night=late_night,
            ),
            "tone_mode": t_mode,
            "breath_period_ms": self.breath_period_ms,
            "blink_interval_ms": self.blink_interval_ms,
        }

    def to_prompt_summary(
        self,
        *,
        snark_locked: bool = False,
        frustration_active: bool = False,
        auto_grounded: bool = False,
        late_night: bool = False,
    ) -> str:
        b = self.band(
            snark_locked=snark_locked,
            frustration_active=frustration_active,
            auto_grounded=auto_grounded,
            late_night=late_night,
        )
        return (
            f"energy={self.energy:.2f}, curiosity={self.curiosity:.2f}, "
            f"warmth={self.warmth:.2f}, focus_sync={self.focus_sync:.2f}, "
            f"restlessness={self.restlessness:.2f} (band={b})"
        )

    def max_delta_since_flush(self) -> float:
        return max(abs(getattr(self, axis) - self._flushed_axes.get(axis, getattr(self, axis))) for axis in KIRI_AXES)

    def is_dirty(self, *, threshold: float = 0.03) -> bool:
        return self.max_delta_since_flush() >= max(0.0, float(threshold))

    def should_flush(
        self,
        *,
        now: float | None = None,
        threshold: float = 0.03,
        debounce_s: float = 15.0,
    ) -> bool:
        if not self.is_dirty(threshold=threshold):
            return False
        cur = self._current_cooldown_now() if now is None else float(now)
        return (cur - self._last_flush_ts) >= max(0.0, float(debounce_s))

    def mark_flushed(self, *, now: float | None = None) -> None:
        self._flushed_axes = self.axes
        self._last_flush_ts = self._current_cooldown_now() if now is None else float(now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "energy": self.energy,
            "curiosity": self.curiosity,
            "warmth": self.warmth,
            "focus_sync": self.focus_sync,
            "restlessness": self.restlessness,
            "last_evaluated_ts": self.last_evaluated_ts,
            "last_event_topic": self.last_event_topic,
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any] | None,
        *,
        clock: Callable[[], float] = time.time,
        cooldown_clock: Callable[[], float] | None = None,
        now_dt_provider: Callable[[], datetime] = datetime.now,
    ) -> KiriStateVector:
        if not isinstance(data, Mapping):
            return cls(clock=clock, cooldown_clock=cooldown_clock, now_dt_provider=now_dt_provider)
        raw_ts = data.get("last_evaluated_ts")
        ts_val: float | None = None
        if raw_ts is not None and not isinstance(raw_ts, bool):
            try:
                cand = float(raw_ts)
                if math.isfinite(cand):
                    ts_val = cand
            except (TypeError, ValueError):
                ts_val = None
        return cls(
            energy=_clamp01(data.get("energy", KIRI_AXIS_DEFAULTS["energy"]), default=KIRI_AXIS_DEFAULTS["energy"]),
            curiosity=_clamp01(data.get("curiosity", KIRI_AXIS_DEFAULTS["curiosity"]), default=KIRI_AXIS_DEFAULTS["curiosity"]),
            warmth=_clamp01(data.get("warmth", KIRI_AXIS_DEFAULTS["warmth"]), default=KIRI_AXIS_DEFAULTS["warmth"]),
            focus_sync=_clamp01(data.get("focus_sync", KIRI_AXIS_DEFAULTS["focus_sync"]), default=KIRI_AXIS_DEFAULTS["focus_sync"]),
            restlessness=_clamp01(data.get("restlessness", KIRI_AXIS_DEFAULTS["restlessness"]), default=KIRI_AXIS_DEFAULTS["restlessness"]),
            last_evaluated_ts=ts_val,
            last_event_topic=str(data.get("last_event_topic", "") or ""),
            clock=clock,
            cooldown_clock=cooldown_clock,
            now_dt_provider=now_dt_provider,
        )


@dataclass(slots=True)
class WorkAssessment:
    """Bounded in-memory behavioral assessment distinguishing stuck vs dodging."""

    label: WorkLabel = "flowing"
    confidence: float = 0.0
    friction_score: float = 0.0
    avoidance_score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    user_override: str | None = None
    override_expires_at: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True, slots=True)
class FocusContract:
    """Active user focus contract used by rules and dialogue personalization."""

    goal: str
    target_keywords: tuple[str, ...] = ()
    target_processes: tuple[str, ...] = ()
    started_ts: float = 0.0
    inferred: bool = False
    source: str = "user"

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "keywords": list(self.target_keywords),
            "processes": list(self.target_processes),
            "started_ts": self.started_ts,
            "inferred": self.inferred,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, started_ts: float | None = None) -> FocusContract:
        goal = str(data.get("goal", "")).strip() or "Focus Session"
        raw_kw = data.get("keywords", data.get("target_keywords", ()))
        raw_proc = data.get("processes", data.get("target_processes", ()))
        keywords = tuple(str(k).strip().lower() for k in raw_kw if str(k).strip()) if isinstance(raw_kw, Iterable) and not isinstance(raw_kw, (str, bytes)) else ()
        processes = tuple(str(p).strip().lower() for p in raw_proc if str(p).strip()) if isinstance(raw_proc, Iterable) and not isinstance(raw_proc, (str, bytes)) else ()
        ts_val = float(data["started_ts"]) if "started_ts" in data else (time.monotonic() if started_ts is None else float(started_ts))
        inferred = bool(data.get("inferred", False))
        source = str(data.get("source", "user") or "user").strip() or "user"
        return cls(
            goal=goal,
            target_keywords=keywords,
            target_processes=processes,
            started_ts=ts_val,
            inferred=inferred,
            source=source,
        )


@dataclass(frozen=True, slots=True)
class WindowTransition:
    """Bounded RAM record of an observed foreground window switch."""

    hwnd: int
    pid: int
    process: str
    title: str
    class_name: str
    ts: float


@dataclass(slots=True)
class FactEntry:
    """Valve Left 4 Dead-style blackboard fact with optional monotonic TTL."""

    value: Any
    set_at: float
    expires_at: float | None = None


class CompanionState:
    """Single source of truth for companion mood, locks, focus contract, history, and facts."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        default_mood: str = "chill",
        privacy_mode: bool = False,
        allow_assistant_peek: bool = True,
        max_transitions: int = 64,
        max_facts: int = 256,
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self.mood: str = default_mood if is_valid_pose(default_mood) else "chill"
        self.privacy_mode: bool = bool(privacy_mode)
        self.allow_assistant_peek: bool = bool(allow_assistant_peek)
        self.fullscreen_active: bool = False
        self.snark_locked: bool = False
        self.snark_lock_reason: str = ""
        self.frustration_active: bool = False
        self.auto_grounded: bool = False
        self.auto_grounded_reason: str = ""
        self.auto_grounded_expires_at: float = 0.0
        sv_eval_clock = clock if (clock is not time.monotonic and wall_clock is time.time) else wall_clock
        self.state_vector: KiriStateVector = KiriStateVector(
            clock=sv_eval_clock,
            cooldown_clock=clock,
        )
        self.affect_engine: KiriAffectEngine = KiriAffectEngine(
            last_wall_ts=float(sv_eval_clock()),
        )
        self.active_contract: FocusContract | None = None
        self.contract_started_epoch: float | None = None
        self._runtime_rehydrated: bool = False
        self.work_assessment: WorkAssessment = WorkAssessment()
        self.ignored_strikes: int = 0
        self.cooldown_until: float = 0.0
        self.last_window_change_ts: float = 0.0
        self.active_props: set[str] = set()
        self.window_history: deque[WindowTransition] = deque(maxlen=max(1, int(max_transitions)))
        self._max_facts = max(16, int(max_facts))
        self._facts: dict[str, FactEntry] = {}
        self._unsubscribers: list[Callable[[], None]] = []
        self._bus: EventBus | None = None
        self._local_system_events: deque[dict[str, str]] = deque(maxlen=20)
        self.pending_approval: Any = None
        self.pending_approvals_by_thread: dict[str, Any] = {}
        self.active_chat_threads: dict[str, dict[str, Any]] = {}
        self.active_workspace_override: str | None = None
        self.trust_mode: str = "full_auto"
        self.dnd_mode: bool = False
        self.active_thread_id: str = "default"
        self.active_workspace_path: str = ""
        self.compact_overlay_mode: bool = False
        self.personality: str = DEFAULT_PERSONALITY
        self.outfit: str = DEFAULT_OUTFIT
        self._personality_switched_pending: bool = False
        from core.personalities import PersonaSettings, load_persona_settings_file

        self.persona_settings: PersonaSettings = load_persona_settings_file()

    def attach(self, bus: EventBus) -> None:
        """Subscribe synchronous CRITICAL handlers so state updates before rules read it."""
        self.detach()
        self._bus = bus
        self._unsubscribers = [
            bus.subscribe(
                "sense.fullscreen.entered",
                self._on_fullscreen_entered,
                priority=Priority.CRITICAL,
                name="state.fullscreen_entered",
            ),
            bus.subscribe(
                "sense.fullscreen.exited",
                self._on_fullscreen_exited,
                priority=Priority.CRITICAL,
                name="state.fullscreen_exited",
            ),
            bus.subscribe(
                "sense.window.changed",
                self._on_window_changed,
                priority=Priority.CRITICAL,
                name="state.window_changed",
            ),
            bus.subscribe(
                "avatar.pose.set",
                self._on_pose_set,
                priority=Priority.CRITICAL,
                name="state.pose_set",
            ),
            bus.subscribe(
                "state.contract.set",
                self._on_contract_set,
                priority=Priority.CRITICAL,
                name="state.contract_set",
            ),
            bus.subscribe(
                "state.contract.cleared",
                self._on_contract_cleared,
                priority=Priority.CRITICAL,
                name="state.contract_cleared",
            ),
            bus.subscribe(
                "state.snark_lock.set",
                self._on_snark_lock_set,
                priority=Priority.CRITICAL,
                name="state.snark_lock_set",
            ),
            bus.subscribe(
                "state.frustration.set",
                self._on_frustration_set,
                priority=Priority.CRITICAL,
                name="state.frustration_set",
            ),
            bus.subscribe(
                "state.auto_grounded.set",
                self._on_auto_grounded_set,
                priority=Priority.CRITICAL,
                name="state.auto_grounded_set",
            ),
            bus.subscribe(
                "state.privacy_mode.set",
                self._on_privacy_mode_set,
                priority=Priority.CRITICAL,
                name="state.privacy_mode_set",
            ),
            bus.subscribe(
                "state.screen_peek.set",
                self._on_screen_peek_set,
                priority=Priority.CRITICAL,
                name="state.screen_peek_set",
            ),
            bus.subscribe(
                "state.work_override.set",
                self._on_work_override_set,
                priority=Priority.CRITICAL,
                name="state.work_override_set",
            ),
            bus.subscribe(
                "avatar.prop.set",
                self._on_prop_set,
                priority=Priority.CRITICAL,
                name="state.prop_set",
            ),
            bus.subscribe(
                "avatar.props.set",
                self._on_props_set,
                priority=Priority.CRITICAL,
                name="state.props_set",
            ),
            bus.subscribe(
                "state.personality.set",
                self._on_personality_set,
                priority=Priority.CRITICAL,
                name="state.personality_set",
            ),
            bus.subscribe(
                "state.outfit.set",
                self._on_outfit_set,
                priority=Priority.CRITICAL,
                name="state.outfit_set",
            ),
            bus.subscribe(
                "state.persona_settings.set",
                self._on_persona_settings_set,
                priority=Priority.CRITICAL,
                name="state.persona_settings_set",
            ),
        ]

    def detach(self) -> None:
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()
        self._bus = None

    def get_recent_system_events(self, limit: int = 10) -> list[dict[str, str]]:
        """Return up to `limit` sanitized recent system milestone events from the attached EventBus."""
        eff_limit = max(0, min(20, int(limit)))
        if eff_limit <= 0:
            return []
        if self._bus is not None and hasattr(self._bus, "get_recent_system_events"):
            return self._bus.get_recent_system_events(limit=eff_limit)
        return [dict(item) for item in list(self._local_system_events)[-eff_limit:]]

    def set_mood(self, mood: str) -> bool:
        if not is_valid_pose(mood):
            return False
        if self.is_grounded_locked():
            self.mood = "grounded"
            return True
        self.mood = mood
        return True

    def set_prop(self, prop: str, enabled: bool) -> bool:
        name = str(prop).strip().lower()
        if not is_valid_prop(name):
            return False
        if enabled:
            if name in self.active_props:
                return False
            self.active_props.add(name)
            return True
        if name not in self.active_props:
            return False
        self.active_props.remove(name)
        return True

    def set_props(self, props: Iterable[str]) -> bool:
        normalized = set(normalize_props(props))
        if normalized == self.active_props:
            return False
        self.active_props = normalized
        return True

    def set_contract(
        self,
        goal: str,
        *,
        keywords: Iterable[str] = (),
        processes: Iterable[str] = (),
        inferred: bool = False,
        source: str = "user",
        started_at_epoch: float | None = None,
    ) -> FocusContract:
        contract = FocusContract(
            goal=str(goal).strip() or "Focus Session",
            target_keywords=tuple(str(k).strip().lower() for k in keywords if str(k).strip()),
            target_processes=tuple(str(p).strip().lower() for p in processes if str(p).strip()),
            started_ts=self._clock(),
            inferred=bool(inferred),
            source=str(source or "user").strip() or "user",
        )
        self.active_contract = contract
        self.contract_started_epoch = float(self._wall_clock() if started_at_epoch is None else started_at_epoch)
        self.ignored_strikes = 0
        self.cooldown_until = 0.0
        self.clear_facts(prefix="distraction.")
        self.clear_work_override()
        return contract

    def clear_contract(self) -> FocusContract | None:
        prev = self.active_contract
        self.active_contract = None
        self.contract_started_epoch = None
        self.ignored_strikes = 0
        self.cooldown_until = 0.0
        self.clear_facts(prefix="distraction.")
        self.clear_work_override()
        return prev

    def set_snark_lock(self, locked: bool, reason: str = "") -> None:
        self.snark_locked = bool(locked)
        self.snark_lock_reason = str(reason) if self.snark_locked else ""
        if self.snark_locked and self.mood in ("side_eye", "exasperated"):
            self.mood = "grounded"

    def set_frustration(self, active: bool) -> None:
        self.frustration_active = bool(active)

    def _emit_auto_grounded_event(self) -> None:
        if self._bus is None:
            return
        try:
            self._bus.emit_nowait(
                Event(
                    topic="state.auto_grounded.set",
                    payload={
                        "active": bool(self.auto_grounded),
                        "reason": str(self.auto_grounded_reason),
                        "expires_at": float(self.auto_grounded_expires_at),
                    },
                    source="state",
                    priority=Priority.HIGH,
                )
            )
        except RuntimeError:
            # No running event loop in synchronous unit tests.
            pass

    def set_auto_grounded(
        self,
        active: bool,
        reason: str = "",
        ttl_s: float = 1800.0,
        *,
        now: float | None = None,
        _emit: bool = True,
    ) -> bool:
        """Activate or clear auto-grounded protection with monotonic TTL; returns True on transition."""
        current = self._clock() if now is None else float(now)
        prev_active = bool(self.auto_grounded)
        prev_reason = str(self.auto_grounded_reason)
        eff_ttl = max(0.0, float(ttl_s))

        if active and eff_ttl > 0.0:
            self.auto_grounded = True
            self.auto_grounded_reason = str(reason or "").strip()
            self.auto_grounded_expires_at = current + eff_ttl
        else:
            self.auto_grounded = False
            self.auto_grounded_reason = ""
            self.auto_grounded_expires_at = 0.0

        transitioned = (prev_active != self.auto_grounded) or (
            self.auto_grounded and prev_reason != self.auto_grounded_reason
        )
        if transitioned and _emit:
            self._emit_auto_grounded_event()
        return transitioned

    def is_auto_grounded(self, now: float | None = None) -> bool:
        """Return True while auto_grounded is active and unexpired, auto-clearing on expiry."""
        if not self.auto_grounded:
            return False
        current = self._clock() if now is None else float(now)
        if self.auto_grounded_expires_at > 0.0 and current >= self.auto_grounded_expires_at:
            self.set_auto_grounded(False, now=current)
            return False
        return True

    def is_grounded_locked(self, now: float | None = None) -> bool:
        """Return True ONLY when manual Chill Mode (snark_locked) is enabled; never auto-mute user persona."""
        _ = now
        return bool(self.snark_locked)

    def set_personality(self, personality: str, *, reason: str = "user") -> bool:
        """Update active personality profile (built-in or custom); returns True when valid and changed."""
        del reason
        from core.personalities import is_valid_personality_with_custom

        p_norm = str(personality or "").strip().lower()
        custom_map = getattr(self.persona_settings, "custom_personalities", None)
        if not is_valid_personality_with_custom(p_norm, custom_map):
            return False
        changed = p_norm != self.personality
        self.personality = p_norm
        if changed:
            self._personality_switched_pending = True
        return changed

    def set_persona_settings(
        self,
        settings_or_patch: Any,
        *,
        persist_file: bool = True,
    ) -> bool:
        """Update PersonaSettings (accepts PersonaSettings or partial dict patch) and flag tone pivot on change."""
        from core.personalities import (
            PersonaSettings,
            compute_persona_signature,
            save_persona_settings_file,
        )

        old_sig = compute_persona_signature(self.personality, self.outfit, self.persona_settings)
        if isinstance(settings_or_patch, PersonaSettings):
            new_settings = settings_or_patch
        elif isinstance(settings_or_patch, Mapping):
            new_settings = self.persona_settings.merged_with_patch(settings_or_patch)
        else:
            return False
        self.persona_settings = new_settings
        new_sig = compute_persona_signature(self.personality, self.outfit, self.persona_settings)
        changed = new_sig != old_sig
        if changed:
            self._personality_switched_pending = True
        if persist_file:
            try:
                save_persona_settings_file(self.persona_settings)
            except Exception:
                pass
        return changed

    def consume_personality_switched(self) -> bool:
        """Return True once after a personality transition to emit a prompt boundary cue."""
        val = bool(self._personality_switched_pending)
        self._personality_switched_pending = False
        return val

    def set_outfit(self, outfit: str, *, reason: str = "user") -> bool:
        """Update active outfit pack ID; returns True when changed and flags persona switch for tone fencing."""
        del reason
        clean = sanitize_outfit_id(outfit)
        changed = clean != self.outfit
        self.outfit = clean
        if changed:
            self._personality_switched_pending = True
        return changed

    def set_privacy_mode(self, enabled: bool) -> None:
        self.privacy_mode = bool(enabled)

    def set_allow_assistant_peek(self, enabled: bool) -> None:
        self.allow_assistant_peek = bool(enabled)

    def set_pending_approval(self, pending: Any, *, thread_id: str | None = None) -> None:
        if pending is None:
            if thread_id is not None:
                tid = str(thread_id or "default").strip() or "default"
                self.pending_approvals_by_thread.pop(tid, None)
                if self.pending_approval is not None and (
                    str(getattr(self.pending_approval, "thread_id", "default") or "default").strip() or "default"
                ) == tid:
                    self.pending_approval = next(iter(self.pending_approvals_by_thread.values()), None)
            else:
                if self.pending_approval is not None:
                    prev_tid = str(getattr(self.pending_approval, "thread_id", "default") or "default").strip() or "default"
                    self.pending_approvals_by_thread.pop(prev_tid, None)
                self.pending_approval = None
            return
        tid = str(thread_id or getattr(pending, "thread_id", "default") or "default").strip() or "default"
        self.pending_approvals_by_thread[tid] = pending
        self.pending_approval = pending

    def clear_pending_approval(self, *, thread_id: str | None = None) -> Any:
        if thread_id is not None:
            tid = str(thread_id or "default").strip() or "default"
            prev = self.pending_approvals_by_thread.pop(tid, None)
            if self.pending_approval is not None and (
                str(getattr(self.pending_approval, "thread_id", "default") or "default").strip() or "default"
            ) == tid:
                self.pending_approval = next(iter(self.pending_approvals_by_thread.values()), None)
            return prev
        prev = self.pending_approval
        self.pending_approval = None
        if prev is not None:
            prev_tid = str(getattr(prev, "thread_id", "default") or "default").strip() or "default"
            if self.pending_approvals_by_thread.get(prev_tid) is prev:
                self.pending_approvals_by_thread.pop(prev_tid, None)
        return prev

    def get_active_pending_approval(self, now: float | None = None, *, thread_id: str | None = None) -> Any | None:
        if thread_id is not None:
            tid = str(thread_id or "default").strip() or "default"
            pending = self.pending_approvals_by_thread.get(tid)
            if pending is None and self.pending_approval is not None:
                p_tid = str(getattr(self.pending_approval, "thread_id", "default") or "default").strip() or "default"
                if p_tid == tid:
                    pending = self.pending_approval
        else:
            pending = self.pending_approval
        if pending is None:
            return None
        cur = self._clock() if now is None else float(now)
        is_exp = getattr(pending, "is_expired", None)
        if callable(is_exp) and is_exp(cur):
            return None
        exp_at = getattr(pending, "expires_at", None)
        if isinstance(exp_at, (int, float)) and cur >= float(exp_at):
            return None
        return pending

    def to_runtime_snapshot(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        """Serialize persistent runtime state flags and active contract for restart continuity."""
        ts_epoch = float(self._wall_clock() if now_epoch is None else now_epoch)
        contract_payload: dict[str, Any] | None = None
        if self.active_contract is not None:
            started_epoch = (
                float(self.contract_started_epoch)
                if self.contract_started_epoch is not None and math.isfinite(self.contract_started_epoch)
                else ts_epoch
            )
            contract_payload = {
                **self.active_contract.to_dict(),
                "started_at_epoch": started_epoch,
            }
        return {
            "version": 1,
            "updated_at": ts_epoch,
            "snark_locked": bool(self.snark_locked),
            "snark_lock_reason": str(self.snark_lock_reason or ""),
            "privacy_mode": bool(self.privacy_mode),
            "personality": str(self.personality or DEFAULT_PERSONALITY),
            "outfit": str(self.outfit or DEFAULT_OUTFIT),
            "persona_settings": self.persona_settings.to_dict(),
            "active_contract": contract_payload,
        }

    def apply_runtime_snapshot(
        self,
        snapshot: Mapping[str, Any] | None,
        *,
        contract_resume_max_hours: float = 6.0,
        now_epoch: float | None = None,
    ) -> dict[str, bool]:
        """Rehydrate persisted snark_locked, privacy_mode, personality, outfit, and fresh active_contract."""
        self._runtime_rehydrated = True
        if not isinstance(snapshot, Mapping):
            return {
                "snark_locked": bool(self.snark_locked),
                "privacy_mode": bool(self.privacy_mode),
                "contract_resumed": False,
                "contract_expired": False,
            }

        if "snark_locked" in snapshot:
            locked = bool(snapshot.get("snark_locked", False))
            reason = str(snapshot.get("snark_lock_reason", "") or "")
            self.set_snark_lock(locked, reason=reason)
        if "privacy_mode" in snapshot:
            self.set_privacy_mode(bool(snapshot.get("privacy_mode", False)))
        if "persona_settings" in snapshot and isinstance(snapshot.get("persona_settings"), Mapping):
            self.set_persona_settings(snapshot["persona_settings"], persist_file=False)
            self._personality_switched_pending = False
        if "personality" in snapshot:
            self.set_personality(str(snapshot.get("personality", DEFAULT_PERSONALITY)), reason="rehydrate")
            self._personality_switched_pending = False
        if "outfit" in snapshot:
            self.set_outfit(str(snapshot.get("outfit", DEFAULT_OUTFIT)), reason="rehydrate")
            self._personality_switched_pending = False

        contract_resumed = False
        contract_expired = False
        raw_contract = snapshot.get("active_contract")
        if isinstance(raw_contract, Mapping):
            ts_epoch = float(self._wall_clock() if now_epoch is None else now_epoch)
            max_age_s = max(0.0, float(contract_resume_max_hours)) * 3600.0
            raw_started = raw_contract.get("started_at_epoch", snapshot.get("updated_at"))
            started_epoch: float | None = None
            if not isinstance(raw_started, bool) and raw_started is not None:
                try:
                    cand = float(raw_started)
                    if math.isfinite(cand):
                        started_epoch = cand
                except (TypeError, ValueError):
                    started_epoch = None
            if started_epoch is None:
                contract_expired = True
            else:
                age_s = ts_epoch - started_epoch
                if -300.0 <= age_s <= max_age_s:
                    restored = FocusContract.from_dict(raw_contract, started_ts=self._clock())
                    self.set_contract(
                        restored.goal,
                        keywords=restored.target_keywords,
                        processes=restored.target_processes,
                        inferred=restored.inferred,
                        source=restored.source,
                        started_at_epoch=started_epoch,
                    )
                    contract_resumed = True
                else:
                    contract_expired = True

        return {
            "snark_locked": bool(self.snark_locked),
            "privacy_mode": bool(self.privacy_mode),
            "contract_resumed": contract_resumed,
            "contract_expired": contract_expired,
        }

    def sync_to_state_vector(self) -> dict[str, float]:
        """Project multi-timescale affect_engine onto legacy 5-axis KiriStateVector."""
        return self.affect_engine.sync_to_state_vector(
            self.state_vector,
            active_contract=(self.active_contract is not None),
        )

    def rehydrate_affect_state(
        self,
        row: Mapping[str, Any] | None,
        *,
        now_wall: float | None = None,
        local_dt: datetime | None = None,
    ) -> KiriAffectEngine:
        """Rehydrate affect_engine from SQLite v4 affect_state, advance lazily across gap, and sync."""
        now_f = float(self._wall_clock() if now_wall is None else now_wall)
        if isinstance(row, Mapping):
            self.affect_engine = KiriAffectEngine.from_db_dict(row)
        dt_gap = max(0.0, now_f - float(self.affect_engine.last_wall_ts))
        if dt_gap > 0.0:
            self.affect_engine.advance_to(
                now_f,
                local_dt=local_dt if local_dt is not None else datetime.fromtimestamp(now_f),
                idle_s_at_end=dt_gap,
            )
        self.sync_to_state_vector()
        return self.affect_engine

    def active_work_override(self, now: float | None = None) -> str | None:
        """Return active non-expired user work-state override, clearing expired ones."""
        wa = self.work_assessment
        if wa.user_override is None:
            return None
        current = self._clock() if now is None else float(now)
        if wa.override_expires_at > 0.0 and current >= wa.override_expires_at:
            self.clear_work_override(now=current)
            return None
        return wa.user_override

    def set_work_override(
        self,
        override: str | None,
        *,
        ttl_s: float = 1500.0,
        now: float | None = None,
    ) -> bool:
        """Set or clear a temporary user calibration override ('stuck'|'dodging'|'break')."""
        current = self._clock() if now is None else float(now)
        if override is None or not str(override).strip():
            return self.clear_work_override(now=current)
        norm = str(override).strip().lower()
        if norm not in VALID_WORK_OVERRIDES:
            return False
        wa = self.work_assessment
        wa.user_override = norm
        wa.override_expires_at = current + max(0.0, float(ttl_s))
        wa.label = "flowing" if norm == "break" else norm  # type: ignore[assignment]
        wa.confidence = 1.0
        wa.reasons = [f"user said {norm}"]
        wa.updated_at = current
        return True

    def clear_work_override(self, *, now: float | None = None) -> bool:
        """Clear any active user calibration override and restore heuristic fallback label."""
        wa = self.work_assessment
        had_override = wa.user_override is not None
        wa.user_override = None
        wa.override_expires_at = 0.0
        if not had_override:
            return False
        current = self._clock() if now is None else float(now)
        wa.reasons = [r for r in wa.reasons if not r.startswith("user said ")][:3]
        if wa.updated_at > 0.0 and (current - wa.updated_at) >= 1200.0:
            wa.friction_score = 0.0
            wa.avoidance_score = 0.0
        if wa.friction_score >= 0.55:
            wa.label = "stuck"
            wa.confidence = round(min(1.0, max(0.0, wa.friction_score)), 2)
        elif wa.avoidance_score >= 0.55 and wa.friction_score < 0.35:
            wa.label = "dodging"
            wa.confidence = round(min(1.0, max(0.0, wa.avoidance_score)), 2)
        else:
            wa.label = "flowing"
            wa.confidence = 0.0
        wa.updated_at = current
        return True

    def update_work_assessment(
        self,
        *,
        label: WorkLabel,
        confidence: float,
        friction_score: float,
        avoidance_score: float,
        reasons: Iterable[str],
        now: float | None = None,
    ) -> bool:
        """Update WorkAssessment fields and return True when the label changed."""
        current = self._clock() if now is None else float(now)
        wa = self.work_assessment
        prev_label = wa.label
        eff_label: WorkLabel = label if label in VALID_WORK_LABELS else "flowing"  # type: ignore[assignment]
        wa.label = eff_label
        wa.confidence = round(max(0.0, min(1.0, float(confidence))), 2)
        wa.friction_score = round(max(0.0, min(1.0, float(friction_score))), 2)
        wa.avoidance_score = round(max(0.0, min(1.0, float(avoidance_score))), 2)
        wa.reasons = [str(r).strip() for r in reasons if str(r).strip()][:3]
        wa.updated_at = current
        return eff_label != prev_label

    def format_work_signal(self, now: float | None = None) -> str:
        """Format compact [DYNAMIC CONTEXT] line when non-flowing, else empty string."""
        self.active_work_override(now=now)
        wa = self.work_assessment
        if wa.label == "flowing":
            return ""
        reasons_str = ", ".join(wa.reasons[:3]) if wa.reasons else "behavioral signal"
        return f"Work Signal: {wa.label} (confidence={wa.confidence:.2f}, reasons={reasons_str})"

    def is_in_cooldown(self, now: float | None = None) -> bool:
        current = self._clock() if now is None else float(now)
        return self.cooldown_until > 0.0 and current < self.cooldown_until

    def arm_cooldown(self, duration_s: float, now: float | None = None) -> float:
        current = self._clock() if now is None else float(now)
        self.cooldown_until = current + max(0.0, float(duration_s))
        return self.cooldown_until

    def reset_strikes(self) -> None:
        self.ignored_strikes = 0

    def record_window_transition(
        self,
        *,
        hwnd: int = 0,
        pid: int = 0,
        process: str = "",
        title: str = "",
        class_name: str = "",
        ts: float | None = None,
    ) -> WindowTransition:
        now = self._clock() if ts is None else float(ts)
        self.last_window_change_ts = now
        entry = WindowTransition(
            hwnd=int(hwnd),
            pid=int(pid),
            process=str(process),
            title=str(title),
            class_name=str(class_name),
            ts=now,
        )
        self.window_history.append(entry)
        return entry

    @property
    def current_window(self) -> WindowTransition | None:
        return self.window_history[-1] if self.window_history else None

    @property
    def previous_window(self) -> WindowTransition | None:
        return self.window_history[-2] if len(self.window_history) >= 2 else None

    def recent_windows(self, limit: int = 10) -> list[WindowTransition]:
        if limit <= 0:
            return []
        return list(self.window_history)[-limit:]

    # --- Key-value fact blackboard (Left 4 Dead style) ---

    def _prune_facts(self, now: float) -> None:
        expired = [k for k, entry in self._facts.items() if entry.expires_at is not None and now >= entry.expires_at]
        for k in expired:
            del self._facts[k]
        while len(self._facts) > self._max_facts:
            oldest_key = min(self._facts, key=lambda k: self._facts[k].set_at)
            del self._facts[oldest_key]

    def set_fact(self, key: str, value: Any, *, ttl_s: float | None = None) -> None:
        now = self._clock()
        expires_at = None if ttl_s is None else now + max(0.0, float(ttl_s))
        self._facts[key] = FactEntry(value=value, set_at=now, expires_at=expires_at)
        self._prune_facts(now)

    def get_fact(self, key: str, default: Any = None) -> Any:
        entry = self._facts.get(key)
        if entry is None:
            return default
        now = self._clock()
        if entry.expires_at is not None and now >= entry.expires_at:
            del self._facts[key]
            return default
        return entry.value

    def has_fact(self, key: str) -> bool:
        entry = self._facts.get(key)
        if entry is None:
            return False
        now = self._clock()
        if entry.expires_at is not None and now >= entry.expires_at:
            del self._facts[key]
            return False
        return True

    def delete_fact(self, key: str) -> bool:
        return self._facts.pop(key, None) is not None

    def clear_facts(self, *, prefix: str | None = None) -> int:
        if prefix is None:
            count = len(self._facts)
            self._facts.clear()
            return count
        keys = [k for k in self._facts if k.startswith(prefix)]
        for k in keys:
            del self._facts[k]
        return len(keys)

    # --- Synchronous CRITICAL event handlers ---

    def _on_fullscreen_entered(self, event: Event) -> None:
        del event
        self.fullscreen_active = True

    def _on_fullscreen_exited(self, event: Event) -> None:
        del event
        self.fullscreen_active = False

    def _on_window_changed(self, event: Event) -> None:
        p = event.payload
        self.record_window_transition(
            hwnd=int(p.get("hwnd", 0) or 0),
            pid=int(p.get("pid", 0) or 0),
            process=str(p.get("process", "")),
            title=str(p.get("title", "")),
            class_name=str(p.get("class_name", "")),
        )

    def _on_pose_set(self, event: Event) -> None:
        pose = str(event.payload.get("pose", ""))
        if is_valid_pose(pose):
            self.mood = "grounded" if self.is_grounded_locked() else pose

    def _on_contract_set(self, event: Event) -> None:
        p = event.payload
        self.set_contract(
            str(p.get("goal", "Focus Session")),
            keywords=p.get("keywords", p.get("target_keywords", ())),
            processes=p.get("processes", p.get("target_processes", ())),
            inferred=bool(p.get("inferred", False)),
            source=str(p.get("source", "user") or "user"),
        )
        self.state_vector.apply_event(
            "state.contract.set",
            p,
            active_contract=True,
        )

    def _on_contract_cleared(self, event: Event) -> None:
        p = event.payload
        self.clear_contract()
        self.state_vector.apply_event(
            "state.contract.cleared",
            p,
            active_contract=False,
        )

    def _on_snark_lock_set(self, event: Event) -> None:
        p = event.payload
        self.set_snark_lock(bool(p.get("locked", False)), str(p.get("reason", "")))

    def _on_frustration_set(self, event: Event) -> None:
        self.set_frustration(bool(event.payload.get("active", False)))

    def _on_auto_grounded_set(self, event: Event) -> None:
        if event.source == "state":
            return
        p = event.payload
        raw_ttl = p.get("ttl_s", 1800.0)
        ttl_s = 1800.0 if raw_ttl is None else float(raw_ttl)
        self.set_auto_grounded(
            bool(p.get("active", False)),
            reason=str(p.get("reason", "") or ""),
            ttl_s=ttl_s,
            _emit=False,
        )

    def _on_privacy_mode_set(self, event: Event) -> None:
        self.set_privacy_mode(bool(event.payload.get("enabled", False)))

    def _on_screen_peek_set(self, event: Event) -> None:
        self.set_allow_assistant_peek(bool(event.payload.get("enabled", True)))

    def _on_work_override_set(self, event: Event) -> None:
        p = event.payload
        raw_override = p.get("override")
        ttl_raw = p.get("ttl_s", 1500.0)
        ttl_s = 1500.0 if ttl_raw is None else float(ttl_raw)
        self.set_work_override(
            None if raw_override is None else str(raw_override),
            ttl_s=ttl_s,
        )

    def _on_prop_set(self, event: Event) -> None:
        prop = str(event.payload.get("prop", ""))
        enabled = bool(event.payload.get("enabled", False))
        self.set_prop(prop, enabled)

    def _on_props_set(self, event: Event) -> None:
        raw = event.payload.get("props", ())
        if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
            self.set_props(raw)

    def _on_personality_set(self, event: Event) -> None:
        raw_p = str(event.payload.get("personality", DEFAULT_PERSONALITY) or DEFAULT_PERSONALITY)
        self.set_personality(raw_p, reason=str(event.payload.get("reason", "bus") or "bus"))

    def _on_outfit_set(self, event: Event) -> None:
        raw_o = str(event.payload.get("outfit", DEFAULT_OUTFIT) or DEFAULT_OUTFIT)
        self.set_outfit(raw_o, reason=str(event.payload.get("reason", "bus") or "bus"))

    def _on_persona_settings_set(self, event: Event) -> None:
        raw = event.payload.get("settings") or event.payload.get("patch")
        if isinstance(raw, Mapping):
            self.set_persona_settings(raw, persist_file=True)
