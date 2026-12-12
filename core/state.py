from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from core.bus import Event, EventBus, Priority
from ui.protocol import is_valid_pose, is_valid_prop, normalize_props

WorkLabel = Literal["flowing", "stuck", "dodging", "unclear"]
VALID_WORK_LABELS: tuple[str, ...] = ("flowing", "stuck", "dodging", "unclear")
VALID_WORK_OVERRIDES: tuple[str, ...] = ("stuck", "dodging", "break")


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
        self.active_workspace_override: str | None = None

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
        if self.frustration_active and self.mood in ("side_eye", "exasperated"):
            self.mood = "grounded"

    def set_privacy_mode(self, enabled: bool) -> None:
        self.privacy_mode = bool(enabled)

    def set_allow_assistant_peek(self, enabled: bool) -> None:
        self.allow_assistant_peek = bool(enabled)

    def set_pending_approval(self, pending: Any) -> None:
        self.pending_approval = pending

    def clear_pending_approval(self) -> Any:
        prev = self.pending_approval
        self.pending_approval = None
        return prev

    def get_active_pending_approval(self, now: float | None = None) -> Any | None:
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
            "active_contract": contract_payload,
        }

    def apply_runtime_snapshot(
        self,
        snapshot: Mapping[str, Any] | None,
        *,
        contract_resume_max_hours: float = 6.0,
        now_epoch: float | None = None,
    ) -> dict[str, bool]:
        """Rehydrate persisted snark_locked, privacy_mode, and fresh active_contract."""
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
            self.mood = pose

    def _on_contract_set(self, event: Event) -> None:
        p = event.payload
        self.set_contract(
            str(p.get("goal", "Focus Session")),
            keywords=p.get("keywords", p.get("target_keywords", ())),
            processes=p.get("processes", p.get("target_processes", ())),
            inferred=bool(p.get("inferred", False)),
            source=str(p.get("source", "user") or "user"),
        )

    def _on_contract_cleared(self, event: Event) -> None:
        del event
        self.clear_contract()

    def _on_snark_lock_set(self, event: Event) -> None:
        p = event.payload
        self.set_snark_lock(bool(p.get("locked", False)), str(p.get("reason", "")))

    def _on_frustration_set(self, event: Event) -> None:
        self.set_frustration(bool(event.payload.get("active", False)))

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
