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
CANONICAL_INNER_BANDS: Final[tuple[str, ...]] = (
    "grounded_steady",
    "quiet_sleepy",
    "focused_copilot",
    "restless_fidget",
    "curious_alert",
    "warm_chill",
)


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
    """Lightweight HUD/avatar projection facade backed directly by `KiriAffectEngine` (zero duplicate physics)."""

    def __init__(
        self,
        *,
        affect_getter: Callable[[], Any] | None = None,
        contract_getter: Callable[[], bool] | None = None,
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
        self._affect_getter = affect_getter
        self._contract_getter = contract_getter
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
        self._flushed_axes: dict[str, float] = dict(self.axes)
        self._last_flush_ts: float = float((cooldown_clock or clock)())

    def bind(self, affect_getter: Callable[[], Any], contract_getter: Callable[[], bool]) -> None:
        self._affect_getter = affect_getter
        self._contract_getter = contract_getter
        self.sync_from_affect()

    def sync_from_affect(self, *, active_contract: bool | None = None) -> dict[str, float]:
        aff = self._affect_getter() if callable(self._affect_getter) else None
        has_contract = (
            bool(active_contract)
            if active_contract is not None
            else (bool(self._contract_getter()) if callable(self._contract_getter) else False)
        )
        if aff is not None:
            sync_fn = getattr(aff, "sync_to_state_vector", None)
            if callable(sync_fn):
                try:
                    projected = sync_fn(self, active_contract=has_contract)
                    if isinstance(projected, Mapping):
                        for k in KIRI_AXES:
                            if k in projected:
                                setattr(self, k, _clamp01(projected[k], default=getattr(self, k)))
                        return self.axes
                except Exception:
                    pass
            # Direct lightweight CompanionMood projection fallback
            energy_val = getattr(aff, "energy", None)
            valence_val = float(getattr(aff, "valence", 0.1) or 0.0)
            arousal_val = float(getattr(aff, "arousal", 0.45) or 0.45)
            rapport_val = float(getattr(aff, "rapport", 0.55) or 0.55)
            self.energy = _clamp01(energy_val if energy_val is not None else (0.45 + 0.45 * arousal_val), default=0.72)
            self.warmth = _clamp01(0.45 + 0.35 * rapport_val + 0.20 * max(-0.5, valence_val), default=0.50)
            self.curiosity = _clamp01(0.40 + 0.30 * arousal_val + (0.12 if has_contract else 0.0), default=0.45)
            self.focus_sync = _clamp01(0.75 if has_contract else (0.30 + 0.20 * self.energy), default=0.35)
            self.restlessness = _clamp01(0.12 if has_contract else max(0.08, 0.30 - 0.20 * rapport_val), default=0.20)
            self.last_evaluated_ts = float(getattr(aff, "last_wall_ts", self._clock()) or self._clock())
        return self.axes

    @property
    def axes(self) -> dict[str, float]:
        return {
            "energy": self.energy,
            "curiosity": self.curiosity,
            "warmth": self.warmth,
            "focus_sync": self.focus_sync,
            "restlessness": self.restlessness,
        }

    def evaluate(self, *, active_contract: bool | None = None, **kwargs: Any) -> dict[str, float]:
        now = kwargs.get("now")
        self.last_evaluated_ts = float(self._clock()) if now is None else float(now)
        return self.sync_from_affect(active_contract=active_contract)

    def apply_event(self, topic: str, payload: Mapping[str, Any] | None = None, **kwargs: Any) -> bool:
        del payload
        t = str(topic or "").strip()
        if not t:
            return False
        self.last_event_topic = t
        self.sync_from_affect(active_contract=kwargs.get("active_contract"))
        return True

    def tone_mode(self, *, snark_locked: bool = False, **_kwargs: Any) -> str:
        return "grounded" if snark_locked else "normal"

    def band(self, *, snark_locked: bool = False, late_night: bool = False, **_kwargs: Any) -> str:
        if snark_locked:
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
        aff = self._affect_getter() if callable(self._affect_getter) else None
        bp = getattr(aff, "breath_period_ms", None) if aff is not None else None
        if callable(bp):
            try:
                return int(bp())
            except Exception:
                pass
        elif isinstance(bp, (int, float)):
            return int(bp)
        return max(3400, min(5600, round(5200 - 1600 * self.energy)))

    @property
    def blink_interval_ms(self) -> int:
        aff = self._affect_getter() if callable(self._affect_getter) else None
        bi = getattr(aff, "blink_interval_ms", None) if aff is not None else None
        if callable(bi):
            try:
                return int(bi())
            except Exception:
                pass
        elif isinstance(bi, (int, float)):
            return int(bi)
        return max(
            3500,
            min(9000, round(4500 + 4000 * self.focus_sync - 1500 * max(0.0, self.restlessness - 0.4))),
        )

    def derived(self, *, snark_locked: bool = False, late_night: bool = False, **_kwargs: Any) -> dict[str, Any]:
        return {
            "band": self.band(snark_locked=snark_locked, late_night=late_night),
            "tone_mode": self.tone_mode(snark_locked=snark_locked),
            "breath_period_ms": self.breath_period_ms,
            "blink_interval_ms": self.blink_interval_ms,
        }

    def to_prompt_summary(self, *, snark_locked: bool = False, late_night: bool = False, **_kwargs: Any) -> str:
        b = self.band(snark_locked=snark_locked, late_night=late_night)
        return (
            f"energy={self.energy:.2f}, curiosity={self.curiosity:.2f}, "
            f"warmth={self.warmth:.2f}, focus_sync={self.focus_sync:.2f}, "
            f"restlessness={self.restlessness:.2f} (band={b})"
        )

    def max_delta_since_flush(self) -> float:
        return max(abs(getattr(self, axis) - self._flushed_axes.get(axis, getattr(self, axis))) for axis in KIRI_AXES)

    def is_dirty(self, *, threshold: float = 0.03) -> bool:
        return self.max_delta_since_flush() >= max(0.0, float(threshold))

    def should_flush(self, *, now: float | None = None, threshold: float = 0.03, debounce_s: float = 15.0) -> bool:
        if not self.is_dirty(threshold=threshold):
            return False
        cur = float((self._cooldown_clock or self._clock)()) if now is None else float(now)
        return (cur - self._last_flush_ts) >= max(0.0, float(debounce_s))

    def mark_flushed(self, *, now: float | None = None) -> None:
        self._flushed_axes = dict(self.axes)
        self._last_flush_ts = float((self._cooldown_clock or self._clock)()) if now is None else float(now)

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
        keywords = (
            tuple(str(k).strip().lower() for k in raw_kw if str(k).strip())
            if isinstance(raw_kw, Iterable) and not isinstance(raw_kw, (str, bytes))
            else ()
        )
        processes = (
            tuple(str(p).strip().lower() for p in raw_proc if str(p).strip())
            if isinstance(raw_proc, Iterable) and not isinstance(raw_proc, (str, bytes))
            else ()
        )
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
    """Blackboard fact with optional monotonic TTL."""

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
        self.affect_engine: KiriAffectEngine = KiriAffectEngine(
            last_wall_ts=float(sv_eval_clock()),
        )
        self.active_contract: FocusContract | None = None
        self.state_vector: KiriStateVector = KiriStateVector(
            affect_getter=lambda: self.affect_engine,
            contract_getter=lambda: self.active_contract is not None,
            clock=sv_eval_clock,
            cooldown_clock=clock,
        )
        self.state_vector.sync_from_affect()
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
        self._local_system_events: deque[dict[str, str]] = deque(maxlen=100)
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
            bus.subscribe("sense.fullscreen.entered", self._on_fullscreen_entered, priority=Priority.CRITICAL, name="state.fullscreen_entered"),
            bus.subscribe("sense.fullscreen.exited", self._on_fullscreen_exited, priority=Priority.CRITICAL, name="state.fullscreen_exited"),
            bus.subscribe("sense.window.changed", self._on_window_changed, priority=Priority.CRITICAL, name="state.window_changed"),
            bus.subscribe("avatar.pose.set", self._on_pose_set, priority=Priority.CRITICAL, name="state.pose_set"),
            bus.subscribe("state.contract.set", self._on_contract_set, priority=Priority.CRITICAL, name="state.contract_set"),
            bus.subscribe("state.contract.cleared", self._on_contract_cleared, priority=Priority.CRITICAL, name="state.contract_cleared"),
            bus.subscribe("state.snark_lock.set", self._on_snark_lock_set, priority=Priority.CRITICAL, name="state.snark_lock_set"),
            bus.subscribe("state.privacy_mode.set", self._on_privacy_mode_set, priority=Priority.CRITICAL, name="state.privacy_mode_set"),
            bus.subscribe("state.screen_peek.set", self._on_screen_peek_set, priority=Priority.CRITICAL, name="state.screen_peek_set"),
            bus.subscribe("state.work_override.set", self._on_work_override_set, priority=Priority.CRITICAL, name="state.work_override_set"),
            bus.subscribe("avatar.prop.set", self._on_prop_set, priority=Priority.CRITICAL, name="state.prop_set"),
            bus.subscribe("avatar.props.set", self._on_props_set, priority=Priority.CRITICAL, name="state.props_set"),
            bus.subscribe("state.personality.set", self._on_personality_set, priority=Priority.CRITICAL, name="state.personality_set"),
            bus.subscribe("state.outfit.set", self._on_outfit_set, priority=Priority.CRITICAL, name="state.outfit_set"),
            bus.subscribe("state.persona_settings.set", self._on_persona_settings_set, priority=Priority.CRITICAL, name="state.persona_settings_set"),
        ]

    def detach(self) -> None:
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()
        self._bus = None

    def get_recent_system_events(self, limit: int = 20) -> list[dict[str, str]]:
        """Return up to `limit` sanitized recent system milestone events from the attached EventBus."""
        eff_limit = max(0, min(100, int(limit)))
        if eff_limit <= 0:
            return []
        if self._bus is not None and hasattr(self._bus, "get_recent_system_events"):
            return self._bus.get_recent_system_events(limit=eff_limit)
        return [dict(item) for item in list(self._local_system_events)[-eff_limit:]]

    def set_mood(self, mood: str) -> bool:
        if not is_valid_pose(mood):
            return False
        self.mood = "grounded" if self.is_grounded_locked() else mood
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
        self.state_vector.sync_from_affect(active_contract=True)
        return contract

    def clear_contract(self) -> FocusContract | None:
        prev = self.active_contract
        self.active_contract = None
        self.contract_started_epoch = None
        self.ignored_strikes = 0
        self.cooldown_until = 0.0
        self.clear_facts(prefix="distraction.")
        self.clear_work_override()
        self.state_vector.sync_from_affect(active_contract=False)
        return prev

    def set_snark_lock(self, locked: bool, reason: str = "") -> None:
        self.snark_locked = bool(locked)
        self.snark_lock_reason = str(reason) if self.snark_locked else ""
        if self.snark_locked and self.mood in ("side_eye", "exasperated"):
            self.mood = "grounded"

    def set_frustration(self, active: bool) -> None:
        self.frustration_active = bool(active)

    def set_auto_grounded(
        self,
        active: bool,
        reason: str = "",
        ttl_s: float = 1800.0,
        *,
        now: float | None = None,
        _emit: bool = True,
    ) -> bool:
        del active, reason, ttl_s, now, _emit
        self.auto_grounded = False
        self.auto_grounded_reason = ""
        self.auto_grounded_expires_at = 0.0
        return False

    def is_auto_grounded(self, now: float | None = None) -> bool:
        del now
        return False

    def is_grounded_locked(self, now: float | None = None) -> bool:
        """Return True ONLY when manual Chill Mode (`snark_locked`) is enabled."""
        del now
        return bool(self.snark_locked)

    def set_personality(self, personality: str, *, reason: str = "user") -> bool:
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
        val = bool(self._personality_switched_pending)
        self._personality_switched_pending = False
        return val

    def set_outfit(self, outfit: str, *, reason: str = "user") -> bool:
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
        """Project `affect_engine` onto the HUD `state_vector` facade."""
        self.state_vector.bind(lambda: self.affect_engine, lambda: self.active_contract is not None)
        return self.state_vector.sync_from_affect(active_contract=(self.active_contract is not None))

    def rehydrate_affect_state(
        self,
        row: Mapping[str, Any] | None,
        *,
        now_wall: float | None = None,
        local_dt: datetime | None = None,
    ) -> KiriAffectEngine:
        now_f = float(self._wall_clock() if now_wall is None else now_wall)
        if isinstance(row, Mapping):
            from_db = getattr(KiriAffectEngine, "from_db_dict", None) or getattr(KiriAffectEngine, "from_dict", None)
            if callable(from_db):
                self.affect_engine = from_db(row)
        last_ts = float(getattr(self.affect_engine, "last_wall_ts", now_f) or now_f)
        dt_gap = max(0.0, now_f - last_ts)
        adv_fn = getattr(self.affect_engine, "advance_to", None)
        if dt_gap > 0.0 and callable(adv_fn):
            try:
                adv_fn(
                    now_f,
                    local_dt=local_dt if local_dt is not None else datetime.fromtimestamp(now_f),
                    idle_s_at_end=dt_gap,
                )
            except TypeError:
                adv_fn(now_f)
        self.sync_to_state_vector()
        return self.affect_engine

    def active_work_override(self, now: float | None = None) -> str | None:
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

    # --- Key-value fact blackboard ---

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
        self.state_vector.apply_event("state.contract.set", p, active_contract=True)

    def _on_contract_cleared(self, event: Event) -> None:
        p = event.payload
        self.clear_contract()
        self.state_vector.apply_event("state.contract.cleared", p, active_contract=False)

    def _on_snark_lock_set(self, event: Event) -> None:
        p = event.payload
        self.set_snark_lock(bool(p.get("locked", False)), str(p.get("reason", "")))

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
