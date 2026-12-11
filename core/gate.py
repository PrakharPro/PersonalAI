from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from core.bus import Event, EventBus, Priority
from core.dialogue import GROUNDED_SAFE_CATEGORIES, DialogueEngine
from core.state import CompanionState
from plugins.senses._win32 import get_idle_seconds
from ui.protocol import is_valid_pose

logger = logging.getLogger(__name__)


def apply_jitter(
    base_seconds: float,
    jitter_ratio: float = 0.20,
    *,
    rng: random.Random | None = None,
    min_seconds: float = 0.05,
) -> float:
    """Return base_seconds jittered uniformly within +/- jitter_ratio."""
    base = max(0.0, float(base_seconds))
    ratio = max(0.0, min(0.95, float(jitter_ratio)))
    if base <= 0.0 or ratio <= 0.0:
        return base
    r = rng if rng is not None else random
    factor = 1.0 + r.uniform(-ratio, ratio)
    return max(min_seconds, base * factor)


@dataclass(slots=True)
class ReactionIntent:
    """Candidate reaction emitted by rules before gatekeeper arbitration."""

    rule_id: str
    category: str
    pose: str | None = None
    text: str | None = None
    priority: int = Priority.NORMAL
    visual_only: bool = False
    delay_seconds: float | None = None
    duration_ms: int | None = None
    mood: str | None = None
    tags: tuple[str, ...] = ()
    context: dict[str, Any] = field(default_factory=dict)
    user_triggered: bool = False
    allow_bypass_silence: bool = False
    is_distraction_nudge: bool = False
    strike: int = 0
    require_breakpoint: bool = True
    bypass_breakpoint: bool = False
    preserve_text_when_grounded: bool = False
    allow_silent_glance: bool = False
    glance_pose: str | None = None
    created_ts: float = 0.0

    def to_payload(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "pose": self.pose,
            "text": self.text,
            "priority": int(self.priority),
            "visual_only": bool(self.visual_only),
            "delay_seconds": self.delay_seconds,
            "duration_ms": self.duration_ms,
            "mood": self.mood,
            "tags": list(self.tags),
            "context": dict(self.context),
            "user_triggered": bool(self.user_triggered),
            "allow_bypass_silence": bool(self.allow_bypass_silence),
            "is_distraction_nudge": bool(self.is_distraction_nudge),
            "strike": int(self.strike),
            "require_breakpoint": bool(self.require_breakpoint),
            "bypass_breakpoint": bool(self.bypass_breakpoint),
            "preserve_text_when_grounded": bool(self.preserve_text_when_grounded),
            "allow_silent_glance": bool(self.allow_silent_glance),
            "glance_pose": self.glance_pose,
            "created_ts": float(self.created_ts),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], *, now: float | None = None) -> ReactionIntent:
        raw_tags = payload.get("tags", ())
        tags = (
            tuple(str(t).strip().lower() for t in raw_tags if str(t).strip())
            if isinstance(raw_tags, Iterable) and not isinstance(raw_tags, (str, bytes))
            else ()
        )
        raw_ctx = payload.get("context", {})
        context = dict(raw_ctx) if isinstance(raw_ctx, Mapping) else {}
        delay_raw = payload.get("delay_seconds")
        dur_raw = payload.get("duration_ms")
        created_raw = payload.get("created_ts")
        created_ts = float(created_raw) if created_raw is not None and float(created_raw) > 0 else (time.monotonic() if now is None else float(now))
        return cls(
            rule_id=str(payload.get("rule_id", "unknown")),
            category=str(payload.get("category", "")),
            pose=str(payload["pose"]) if payload.get("pose") else None,
            text=str(payload["text"]) if payload.get("text") is not None else None,
            priority=int(payload.get("priority", Priority.NORMAL)),
            visual_only=bool(payload.get("visual_only", False)),
            delay_seconds=None if delay_raw is None else max(0.0, float(delay_raw)),
            duration_ms=None if dur_raw is None else max(500, int(dur_raw)),
            mood=str(payload["mood"]) if payload.get("mood") else None,
            tags=tags,
            context=context,
            user_triggered=bool(payload.get("user_triggered", False)),
            allow_bypass_silence=bool(payload.get("allow_bypass_silence", False)),
            is_distraction_nudge=bool(payload.get("is_distraction_nudge", False)),
            strike=int(payload.get("strike", 0)),
            require_breakpoint=bool(payload.get("require_breakpoint", True)),
            bypass_breakpoint=bool(payload.get("bypass_breakpoint", False)),
            preserve_text_when_grounded=bool(payload.get("preserve_text_when_grounded", False)),
            allow_silent_glance=bool(payload.get("allow_silent_glance", False)),
            glance_pose=str(payload["glance_pose"]) if payload.get("glance_pose") else None,
            created_ts=created_ts,
        )


class InterruptionGate:
    """Central Gatekeeper enforcing lockouts, 1.5s debounce merger, breakpoint gating, and 2-strike backoff."""

    def __init__(
        self,
        *,
        bus: EventBus,
        state: CompanionState,
        dialogue: DialogueEngine,
        config: Mapping[str, Any] | None = None,
        overlay_config: Mapping[str, Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        idle_provider: Callable[[], float] = get_idle_seconds,
        rng: random.Random | None = None,
    ) -> None:
        self.bus = bus
        self.state = state
        self.dialogue = dialogue
        self._clock = clock
        self._idle_provider = idle_provider
        self._rng = rng or random.Random()

        cfg = dict(config or {})
        ov_cfg = dict(overlay_config or {})

        self.debounce_window_s: float = max(0.0, float(cfg.get("debounce_window_s", 1.5)))
        self.silence_floor_s: float = max(0.0, float(cfg.get("silence_floor_s", 180.0)))
        self.breakpoint_window_grace_s: float = max(0.0, float(cfg.get("breakpoint_window_grace_s", 5.0)))
        self.typing_pause_s: float = max(0.0, float(cfg.get("typing_pause_s", 2.0)))
        self.breakpoint_recheck_s: float = max(0.05, float(cfg.get("breakpoint_recheck_s", 3.0)))
        self.breakpoint_max_defer_s: float = max(0.0, float(cfg.get("breakpoint_max_defer_s", 30.0)))
        self.max_distraction_strikes: int = max(1, int(cfg.get("max_distraction_strikes", 2)))
        self.strike_backoff_s: float = max(0.0, float(cfg.get("strike_backoff_s", 3000.0)))
        self.jitter_ratio: float = max(0.0, min(0.5, float(cfg.get("jitter_ratio", 0.0))))
        self.silent_glance_chance: float = max(0.0, min(1.0, float(cfg.get("silent_glance_chance", 0.0))))
        self.silent_glance_min_s: float = max(0.05, float(cfg.get("silent_glance_min_s", 8.0)))
        self.silent_glance_max_s: float = max(
            self.silent_glance_min_s,
            float(cfg.get("silent_glance_max_s", 12.0)),
        )
        self.default_bubble_duration_ms: int = max(
            500,
            int(cfg.get("default_bubble_duration_ms", ov_cfg.get("bubble_duration_ms", 5500))),
        )

        self._loop: asyncio.AbstractEventLoop | None = None
        self._unsubscribers: list[Callable[[], None]] = []
        self._pending_intents: list[ReactionIntent] = []
        self._debounce_timer: asyncio.TimerHandle | None = None
        self._deferred_intent: ReactionIntent | None = None
        self._deferred_deadline: float = 0.0
        self._defer_timer: asyncio.TimerHandle | None = None
        self._glance_revert_timer: asyncio.TimerHandle | None = None
        self._glance_pose_active: str | None = None
        self._glance_baseline_pose: str | None = None

        self._last_bubble_ts: float | None = None
        self._bubble_may_be_active: bool = False

        self.stats: dict[str, int] = {
            "emitted_bubbles": 0,
            "emitted_visual": 0,
            "emitted_silent_glance": 0,
            "dropped_fullscreen": 0,
            "dropped_cooldown": 0,
            "merged_debounce": 0,
            "deferred": 0,
            "dropped_stale": 0,
            "suppressed_silence": 0,
        }

    @property
    def has_active_timers(self) -> bool:
        return (
            self._debounce_timer is not None
            or self._defer_timer is not None
            or self._glance_revert_timer is not None
        )

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._unsubscribers = [
            self.bus.subscribe(
                "reaction.intent",
                self._on_reaction_intent,
                priority=Priority.NORMAL,
                name="gate.reaction_intent",
            ),
            self.bus.subscribe(
                "sense.fullscreen.entered",
                self._on_fullscreen_entered,
                priority=Priority.HIGH,
                name="gate.fullscreen_entered",
            ),
            self.bus.subscribe(
                "sense.window.changed",
                self._on_window_changed,
                priority=Priority.NORMAL,
                name="gate.window_changed",
            ),
            self.bus.subscribe(
                "state.snark_lock.set",
                self._on_snark_lock_set,
                priority=Priority.HIGH,
                name="gate.snark_lock_set",
            ),
        ]

    async def stop(self) -> None:
        self._cancel_all_timers()
        self._pending_intents.clear()
        self._deferred_intent = None
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()

    def _cancel_debounce_timer(self) -> None:
        if self._debounce_timer is not None:
            self._debounce_timer.cancel()
            self._debounce_timer = None

    def _cancel_defer_timer(self) -> None:
        if self._defer_timer is not None:
            self._defer_timer.cancel()
            self._defer_timer = None

    def _cancel_glance_timer(self) -> None:
        if self._glance_revert_timer is not None:
            self._glance_revert_timer.cancel()
            self._glance_revert_timer = None
        self._glance_pose_active = None
        self._glance_baseline_pose = None

    def _cancel_all_timers(self) -> None:
        self._cancel_debounce_timer()
        self._cancel_defer_timer()
        self._cancel_glance_timer()

    def submit(self, intent: ReactionIntent) -> None:
        """Accept a candidate reaction intent and apply gatekeeper rules."""
        now = self._clock()
        if intent.created_ts <= 0.0:
            intent.created_ts = now

        if self.state.fullscreen_active:
            self.stats["dropped_fullscreen"] += 1
            logger.info(
                "Gate dropped intent rule=%s category=%s reason=fullscreen",
                intent.rule_id,
                intent.category,
            )
            return

        if not intent.user_triggered:
            if self.state.cooldown_until > 0.0 and now >= self.state.cooldown_until:
                self.state.cooldown_until = 0.0
                self.state.reset_strikes()
            if self.state.is_in_cooldown(now) and not intent.visual_only:
                self.stats["dropped_cooldown"] += 1
                remaining_s = max(0.0, self.state.cooldown_until - now)
                logger.info(
                    "Gate blocked intent rule=%s category=%s reason=backoff remaining_s=%.1f",
                    intent.rule_id,
                    intent.category,
                    remaining_s,
                )
                return

        if intent.user_triggered or self.debounce_window_s <= 0.0:
            self._try_dispatch_or_defer(intent)
            return

        self._pending_intents.append(intent)
        if self._debounce_timer is None:
            loop = self._ensure_loop()
            debounce_s = apply_jitter(
                self.debounce_window_s,
                self.jitter_ratio,
                rng=self._rng,
                min_seconds=0.05,
            )
            self._debounce_timer = loop.call_later(debounce_s, self._flush_debounce)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        return self._loop

    def _flush_debounce(self) -> None:
        self._debounce_timer = None
        if not self._pending_intents:
            return
        intents = list(self._pending_intents)
        self._pending_intents.clear()

        if len(intents) > 1:
            self.stats["merged_debounce"] += len(intents) - 1

        now = self._clock()
        intents.sort(
            key=lambda item: (
                item.priority,
                -self.dialogue.score_intent(item, self.state, now=now),
                item.created_ts,
            )
        )
        winner = intents[0]
        self._try_dispatch_or_defer(winner)

    def _is_natural_breakpoint(self, intent: ReactionIntent, now: float) -> bool:
        if intent.user_triggered or intent.visual_only or intent.bypass_breakpoint or not intent.require_breakpoint:
            return True
        if self.state.last_window_change_ts > 0.0 and (now - self.state.last_window_change_ts) <= self.breakpoint_window_grace_s:
            return True
        try:
            idle_s = float(self._idle_provider())
        except Exception:
            idle_s = 0.0
        return idle_s >= self.typing_pause_s

    def _try_dispatch_or_defer(self, intent: ReactionIntent) -> None:
        now = self._clock()
        if self.state.fullscreen_active:
            self.stats["dropped_fullscreen"] += 1
            logger.info(
                "Gate dropped intent rule=%s category=%s reason=fullscreen",
                intent.rule_id,
                intent.category,
            )
            return

        if not intent.user_triggered:
            if self.state.cooldown_until > 0.0 and now >= self.state.cooldown_until:
                self.state.cooldown_until = 0.0
                self.state.reset_strikes()
            if self.state.is_in_cooldown(now) and not intent.visual_only:
                self.stats["dropped_cooldown"] += 1
                remaining_s = max(0.0, self.state.cooldown_until - now)
                logger.info(
                    "Gate blocked intent rule=%s category=%s reason=backoff remaining_s=%.1f",
                    intent.rule_id,
                    intent.category,
                    remaining_s,
                )
                return

        if self._is_natural_breakpoint(intent, now):
            self._emit_intent(intent, now)
            return

        if self.breakpoint_max_defer_s <= 0.0:
            self.stats["dropped_stale"] += 1
            logger.info(
                "Gate dropped intent rule=%s category=%s reason=stale_breakpoint max_defer_s=0.0",
                intent.rule_id,
                intent.category,
            )
            return

        if self._deferred_intent is not None and self._deferred_intent.priority < intent.priority:
            return

        self._deferred_intent = intent
        self._deferred_deadline = now + self.breakpoint_max_defer_s
        self.stats["deferred"] += 1
        logger.info(
            "Gate deferred intent rule=%s category=%s reason=deferred_breakpoint max_defer_s=%.1f",
            intent.rule_id,
            intent.category,
            self.breakpoint_max_defer_s,
        )
        self._schedule_defer_recheck(now)

    def _schedule_defer_recheck(self, now: float) -> None:
        self._cancel_defer_timer()
        remaining = self._deferred_deadline - now
        if remaining <= 0.0:
            expired = self._deferred_intent
            self._deferred_intent = None
            self.stats["dropped_stale"] += 1
            if expired is not None:
                logger.info(
                    "Gate dropped stale intent rule=%s category=%s reason=stale_breakpoint",
                    expired.rule_id,
                    expired.category,
                )
            return
        delay = min(self.breakpoint_recheck_s, remaining)
        loop = self._ensure_loop()
        self._defer_timer = loop.call_later(delay, self._on_defer_recheck)

    def _on_defer_recheck(self) -> None:
        self._defer_timer = None
        intent = self._deferred_intent
        if intent is None:
            return
        now = self._clock()
        if self.state.fullscreen_active:
            self._deferred_intent = None
            self.stats["dropped_fullscreen"] += 1
            logger.info(
                "Gate dropped deferred intent rule=%s category=%s reason=fullscreen",
                intent.rule_id,
                intent.category,
            )
            return
        if now >= self._deferred_deadline:
            # 30s cap expired while user kept typing/clicking: drop silently (0 timers at rest).
            self._deferred_intent = None
            self.stats["dropped_stale"] += 1
            logger.info(
                "Gate dropped stale intent rule=%s category=%s reason=stale_breakpoint",
                intent.rule_id,
                intent.category,
            )
            return
        if self._is_natural_breakpoint(intent, now):
            self._deferred_intent = None
            self._emit_intent(intent, now)
            return
        self._schedule_defer_recheck(now)

    def _on_glance_revert(self) -> None:
        self._glance_revert_timer = None
        glance_pose = self._glance_pose_active
        baseline = self._glance_baseline_pose
        self._glance_pose_active = None
        self._glance_baseline_pose = None
        if not baseline or not glance_pose:
            return
        if self.state.fullscreen_active or self.state.snark_locked or self.state.frustration_active:
            return
        if self.state.mood != glance_pose:
            return
        if not is_valid_pose(baseline):
            baseline = "chill"
        self.state.set_mood(baseline)
        self.bus.emit_nowait(
            Event(
                topic="avatar.pose.set",
                payload={"pose": baseline, "reason": "silent_glance_revert"},
                source="gate",
                priority=Priority.LOW,
            )
        )

    def _should_take_silent_glance(self, intent: ReactionIntent) -> bool:
        if self.silent_glance_chance <= 0.0:
            return False
        if intent.user_triggered or intent.visual_only or intent.is_distraction_nudge:
            return False
        if intent.priority < Priority.LOW and not intent.allow_silent_glance:
            return False
        if intent.text and not intent.allow_silent_glance:
            return False
        return self._rng.random() < self.silent_glance_chance

    def _emit_intent(self, intent: ReactionIntent, now: float) -> None:
        snark_locked = self.state.snark_locked or self.state.frustration_active

        if intent.visual_only:
            self._cancel_glance_timer()
            pose = intent.pose or self.state.mood or "chill"
            if snark_locked and pose in ("side_eye", "exasperated"):
                pose = "grounded"
            if not is_valid_pose(pose):
                pose = "chill"
            self.state.set_mood(pose)
            self.dialogue.mark_rule_emitted(intent.rule_id, now=now)
            self.stats["emitted_visual"] += 1
            self.bus.emit_nowait(
                Event(
                    topic="avatar.pose.set",
                    payload={"pose": pose, "reason": intent.rule_id},
                    source="gate",
                    priority=Priority.NORMAL,
                )
            )
            return

        if self._should_take_silent_glance(intent):
            baseline = (
                self._glance_baseline_pose
                if self._glance_baseline_pose
                else (self.state.mood or "chill")
            )
            self._cancel_glance_timer()
            glance_pose = intent.glance_pose or (
                "side_eye" if intent.pose in (None, "", "chill") else intent.pose
            )
            if snark_locked and glance_pose in ("side_eye", "exasperated"):
                glance_pose = "grounded"
            if not is_valid_pose(glance_pose):
                glance_pose = "side_eye"
            self.state.set_mood(glance_pose)
            self.dialogue.mark_rule_emitted(intent.rule_id, now=now)
            self.stats["emitted_visual"] += 1
            self.stats["emitted_silent_glance"] += 1
            self.bus.emit_nowait(
                Event(
                    topic="avatar.pose.set",
                    payload={"pose": glance_pose, "reason": f"silent_glance:{intent.rule_id}"},
                    source="gate",
                    priority=Priority.LOW,
                )
            )
            hold_s = (
                self.silent_glance_min_s
                if self.silent_glance_max_s <= self.silent_glance_min_s
                else self._rng.uniform(self.silent_glance_min_s, self.silent_glance_max_s)
            )
            self._glance_pose_active = glance_pose
            self._glance_baseline_pose = baseline if is_valid_pose(baseline) else "chill"
            loop = self._ensure_loop()
            self._glance_revert_timer = loop.call_later(hold_s, self._on_glance_revert)
            return

        # Enforce global silence floor on routine proactive bubbles.
        if (
            not intent.user_triggered
            and not intent.allow_bypass_silence
            and intent.priority > Priority.HIGH
            and self._last_bubble_ts is not None
            and (now - self._last_bubble_ts) < self.silence_floor_s
        ):
            self.stats["suppressed_silence"] += 1
            logger.info(
                "Gate blocked intent rule=%s category=%s reason=silence_floor elapsed_s=%.1f floor_s=%.1f",
                intent.rule_id,
                intent.category,
                now - self._last_bubble_ts,
                self.silence_floor_s,
            )
            return

        category = intent.category
        pose = intent.pose or "chill"
        mood = intent.mood or pose
        explicit_text = intent.text
        tags = set(intent.tags)
        context = dict(intent.context)
        if self.state.active_contract is not None:
            tags.add("has_contract")
            context.setdefault("goal", self.state.active_contract.goal)
        if self.state.frustration_active:
            tags.add("frustration")

        # 2-Strike distraction tracking & automatic 45-60m backoff
        if intent.is_distraction_nudge:
            next_strike = max(intent.strike, self.state.ignored_strikes + 1)
            if next_strike >= self.max_distraction_strikes:
                self.state.ignored_strikes = self.max_distraction_strikes
                self.state.arm_cooldown(self.strike_backoff_s, now=now)
                category = "distraction_drift_strike2"
                pose = "exasperated"
                mood = "exasperated"
            else:
                self.state.ignored_strikes = next_strike

        # Snark / frustration lockout: 0% sarcasm guarantee
        if snark_locked:
            if category not in GROUNDED_SAFE_CATEGORIES:
                category = "grounded_support"
            pose = "grounded"
            mood = "grounded"
            if not intent.preserve_text_when_grounded:
                explicit_text = None

        selected = None
        line_id = ""
        delay_seconds = 0.0 if intent.delay_seconds is None else intent.delay_seconds
        if explicit_text:
            text = explicit_text
        else:
            selected = self.dialogue.select_line(
                category,
                tags=tags,
                snark_locked=snark_locked,
                context=context,
                now=now,
            )
            if selected is None:
                return
            text = selected.rendered_text
            line_id = selected.line.id
            if intent.pose is None or snark_locked or intent.is_distraction_nudge:
                pose = selected.pose
            if intent.mood is None or snark_locked or intent.is_distraction_nudge:
                mood = selected.mood
            if intent.delay_seconds is None:
                delay_seconds = selected.delay_seconds

        if snark_locked:
            pose = "grounded"
            mood = "grounded"
        if not is_valid_pose(pose):
            pose = "chill"
        if not is_valid_pose(mood):
            mood = pose

        if self.jitter_ratio > 0.0 and not intent.user_triggered and delay_seconds > 0.0:
            delay_seconds = round(
                apply_jitter(delay_seconds, self.jitter_ratio, rng=self._rng, min_seconds=0.05),
                3,
            )

        self._cancel_glance_timer()
        duration_ms = intent.duration_ms if intent.duration_ms is not None else self.default_bubble_duration_ms
        # User-triggered bubbles (test bubble, contract complete) must not consume the proactive silence floor.
        if not intent.user_triggered:
            self._last_bubble_ts = now
        self._bubble_may_be_active = True
        self.dialogue.mark_rule_emitted(intent.rule_id, now=now)
        self.state.set_mood(pose)
        self.stats["emitted_bubbles"] += 1

        self.bus.emit_nowait(
            Event(
                topic="avatar.bubble.show",
                payload={
                    "text": text,
                    "pose": pose,
                    "delay_seconds": delay_seconds,
                    "duration_ms": duration_ms,
                    "mood": mood,
                    "rule_id": intent.rule_id,
                    "line_id": line_id,
                },
                source="gate",
                priority=Priority.NORMAL,
            )
        )

    # --- Bus callbacks ---

    def _on_reaction_intent(self, event: Event) -> None:
        intent = ReactionIntent.from_payload(event.payload, now=self._clock())
        self.submit(intent)

    def _on_fullscreen_entered(self, event: Event) -> None:
        del event
        self._cancel_all_timers()
        self._pending_intents.clear()
        self._deferred_intent = None
        if self._bubble_may_be_active:
            self._bubble_may_be_active = False
            self.bus.emit_nowait(
                Event(
                    topic="avatar.bubble.clear",
                    payload={"reason": "fullscreen_entered"},
                    source="gate",
                    priority=Priority.HIGH,
                )
            )

    def _on_window_changed(self, event: Event) -> None:
        del event
        intent = self._deferred_intent
        if intent is None:
            return
        now = self._clock()
        self._cancel_defer_timer()
        self._deferred_intent = None
        if now >= self._deferred_deadline:
            self.stats["dropped_stale"] += 1
            logger.info(
                "Gate dropped deferred intent rule=%s category=%s reason=stale_breakpoint",
                intent.rule_id,
                intent.category,
            )
            return
        if not self.state.fullscreen_active:
            self._emit_intent(intent, now)

    def _on_snark_lock_set(self, event: Event) -> None:
        if not bool(event.payload.get("locked", False)):
            return
        if self.state.mood in ("side_eye", "exasperated"):
            self.state.set_mood("grounded")
        self.bus.emit_nowait(
            Event(
                topic="avatar.pose.set",
                payload={"pose": "grounded", "reason": "snark_locked"},
                source="gate",
                priority=Priority.HIGH,
            )
        )
        if self._bubble_may_be_active:
            self._bubble_may_be_active = False
            self.bus.emit_nowait(
                Event(
                    topic="avatar.bubble.clear",
                    payload={"reason": "snark_locked"},
                    source="gate",
                    priority=Priority.HIGH,
                )
            )
