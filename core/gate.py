from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import random
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from core.brain import BrainContext
from core.bus import Event, EventBus, Priority
from core.dialogue import GROUNDED_SAFE_CATEGORIES, DialogueEngine
from core.state import CompanionState
from plugins.senses._win32 import get_idle_seconds
from ui.protocol import is_valid_pose

logger = logging.getLogger(__name__)

AUTONOMOUS_QUIP_CATEGORIES: Final[frozenset[str]] = frozenset(
    {
        "post_game_long",
        "post_game_short",
        "track_repeated",
        "new_day_return",
        "late_night",
        "contract_complete",
        "distraction_drift_strike1",
        "debug_spiral",
        "debug_spiral_help",
    }
)

TOUCH_QUIP_CATEGORIES: Final[frozenset[str]] = frozenset(
    {
        "touch_pat",
        "touch_shoulder",
        "touch_tickle",
        "touch_bonk",
        "poke_escalate",
    }
)


def apply_jitter(
    base_seconds: float,
    jitter_ratio: float = 0.20,
    *,
    rng: random.Random | None = None,
    min_seconds: float = 0.05,
) -> float:
    base = max(0.0, float(base_seconds))
    ratio = max(0.0, min(0.95, float(jitter_ratio)))
    if base <= 0.0 or ratio <= 0.0:
        return base
    r = rng if rng is not None else random
    return max(min_seconds, base * (1.0 + r.uniform(-ratio, ratio)))


def _make_lean_brain_context(**kwargs: Any) -> BrainContext:
    valid_fields = {f.name for f in dataclasses.fields(BrainContext)}
    filtered = {k: v for k, v in kwargs.items() if k in valid_fields}
    ctx = BrainContext(**filtered)
    if "persona_settings" in kwargs and "persona_settings" not in valid_fields and hasattr(ctx, "persona_settings"):
        object.__setattr__(ctx, "persona_settings", kwargs["persona_settings"])
    return ctx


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
    actions: tuple[dict[str, str], ...] = ()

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
            "actions": [dict(a) for a in self.actions],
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
        created_ts = (
            float(created_raw)
            if created_raw is not None and float(created_raw) > 0
            else (time.monotonic() if now is None else float(now))
        )
        raw_actions = payload.get("actions", ())
        actions = (
            tuple(dict(a) for a in raw_actions if isinstance(a, Mapping))
            if isinstance(raw_actions, Iterable) and not isinstance(raw_actions, (str, bytes))
            else ()
        )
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
            actions=actions,
        )


class InterruptionGate:
    """Central Gatekeeper enforcing DND/fullscreen lockouts, debounce merging, and breakpoint gating."""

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
        brain: Any = None,
        memory: Any = None,
    ) -> None:
        self.bus = bus
        self.state = state
        self.dialogue = dialogue
        self.brain = brain
        self.memory = memory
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
        self._autonomous_tasks: set[asyncio.Task[Any]] = set()

        self.stats: dict[str, int] = {
            "emitted_bubbles": 0,
            "emitted_visual": 0,
            "emitted_silent_glance": 0,
            "emitted_autonomous_llm": 0,
            "autonomous_local_fallbacks": 0,
            "autonomous_budget_exhausted": 0,
            "autonomous_roll_local": 0,
            "autonomous_privacy_skipped": 0,
            "dropped_fullscreen": 0,
            "dropped_cooldown": 0,
            "merged_debounce": 0,
            "deferred": 0,
            "dropped_stale": 0,
            "suppressed_silence": 0,
        }

    def attach_intelligence(self, *, brain: Any = None, memory: Any = None) -> None:
        self.brain = brain
        self.memory = memory

    @property
    def has_active_timers(self) -> bool:
        return (
            self._debounce_timer is not None
            or self._defer_timer is not None
            or self._glance_revert_timer is not None
            or bool(self._autonomous_tasks)
        )

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._unsubscribers = [
            self.bus.subscribe("reaction.intent", self._on_reaction_intent, priority=Priority.NORMAL, name="gate.reaction_intent"),
            self.bus.subscribe("sense.fullscreen.entered", self._on_fullscreen_entered, priority=Priority.HIGH, name="gate.fullscreen_entered"),
            self.bus.subscribe("sense.window.changed", self._on_window_changed, priority=Priority.NORMAL, name="gate.window_changed"),
            self.bus.subscribe("state.snark_lock.set", self._on_snark_lock_set, priority=Priority.HIGH, name="gate.snark_lock_set"),
        ]

    async def stop(self) -> None:
        self._cancel_all_timers()
        self._cancel_autonomous_tasks()
        if self._autonomous_tasks:
            await asyncio.gather(*list(self._autonomous_tasks), return_exceptions=True)
            self._autonomous_tasks.clear()
        self._pending_intents.clear()
        self._deferred_intent = None
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()

    def _cancel_autonomous_tasks(self) -> None:
        for task in list(self._autonomous_tasks):
            if not task.done():
                task.cancel()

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

    def _custom_personalities(self) -> Mapping[str, Any] | None:
        p_set = getattr(self.state, "persona_settings", None)
        custom = getattr(p_set, "custom_personalities", None) if p_set is not None else None
        return custom if isinstance(custom, Mapping) else None

    def effective_silence_floor_s(self) -> float:
        base = float(self.silence_floor_s)
        if base <= 0.0:
            return 0.0
        p_set = getattr(self.state, "persona_settings", None)
        proact = float(getattr(p_set, "proactivity_level", 0.7)) if p_set is not None else 0.7
        if proact <= 0.05:
            return max(base, 900.0)
        scale = 0.7 / max(0.15, min(1.0, proact))
        return max(min(60.0, base), min(max(900.0, base), base * scale))

    def submit(self, intent: ReactionIntent) -> None:
        now = self._clock()
        if intent.created_ts <= 0.0:
            intent.created_ts = now

        if self.state.fullscreen_active:
            self.stats["dropped_fullscreen"] += 1
            return

        if not intent.user_triggered and bool(getattr(self.state, "dnd_mode", False)):
            self.stats["dropped_dnd"] = self.stats.get("dropped_dnd", 0) + 1
            return

        if not intent.user_triggered:
            if self.state.cooldown_until > 0.0 and now >= self.state.cooldown_until:
                self.state.cooldown_until = 0.0
                self.state.reset_strikes()
            if self.state.is_in_cooldown(now) and not intent.visual_only:
                self.stats["dropped_cooldown"] += 1
                return

        if intent.user_triggered or intent.category in TOUCH_QUIP_CATEGORIES or self.debounce_window_s <= 0.0:
            self._try_dispatch_or_defer(intent)
            return

        self._pending_intents.append(intent)
        if self._debounce_timer is None:
            loop = self._ensure_loop()
            debounce_s = apply_jitter(self.debounce_window_s, self.jitter_ratio, rng=self._rng, min_seconds=0.05)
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
        self._try_dispatch_or_defer(intents[0])

    def _is_natural_breakpoint(self, intent: ReactionIntent, now: float) -> bool:
        if (
            intent.user_triggered
            or intent.category in TOUCH_QUIP_CATEGORIES
            or intent.visual_only
            or intent.bypass_breakpoint
            or not intent.require_breakpoint
        ):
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
            return

        if not intent.user_triggered and bool(getattr(self.state, "dnd_mode", False)):
            self.stats["dropped_dnd"] = self.stats.get("dropped_dnd", 0) + 1
            return

        if not intent.user_triggered:
            if self.state.cooldown_until > 0.0 and now >= self.state.cooldown_until:
                self.state.cooldown_until = 0.0
                self.state.reset_strikes()
            if self.state.is_in_cooldown(now) and not intent.visual_only:
                self.stats["dropped_cooldown"] += 1
                return

        if self._is_natural_breakpoint(intent, now):
            self._emit_intent(intent, now)
            return

        if self.breakpoint_max_defer_s <= 0.0:
            self.stats["dropped_stale"] += 1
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
            self._deferred_intent = None
            self.stats["dropped_stale"] += 1
            return
        loop = self._ensure_loop()
        self._defer_timer = loop.call_later(min(self.breakpoint_recheck_s, remaining), self._on_defer_recheck)

    def _on_defer_recheck(self) -> None:
        self._defer_timer = None
        intent = self._deferred_intent
        if intent is None:
            return
        now = self._clock()
        if self.state.fullscreen_active:
            self._deferred_intent = None
            self.stats["dropped_fullscreen"] += 1
            return
        if now >= self._deferred_deadline:
            self._deferred_intent = None
            self.stats["dropped_stale"] += 1
            return
        if self._is_natural_breakpoint(intent, now):
            self._deferred_intent = None
            self._emit_intent(intent, now)
            return
        self._schedule_defer_recheck(now)

    def _is_grounded_locked(self, now: float | None = None) -> bool:
        fn = getattr(self.state, "is_grounded_locked", None)
        if callable(fn):
            return bool(fn(now))
        return bool(
            getattr(self.state, "snark_locked", False)
            or getattr(self.state, "frustration_active", False)
            or getattr(self.state, "auto_grounded", False)
        )

    def _on_glance_revert(self) -> None:
        self._glance_revert_timer = None
        glance_pose = self._glance_pose_active
        baseline = self._glance_baseline_pose
        self._glance_pose_active = None
        self._glance_baseline_pose = None
        if not baseline or not glance_pose or self.state.fullscreen_active or self._is_grounded_locked():
            return
        if self.state.mood != glance_pose:
            return
        if not is_valid_pose(baseline):
            baseline = "chill"
        self.state.set_mood(baseline)
        self.bus.emit_nowait(
            Event(topic="avatar.pose.set", payload={"pose": baseline, "reason": "silent_glance_revert"}, source="gate", priority=Priority.LOW)
        )

    def _emit_silent_glance(self, intent: ReactionIntent, *, snark_locked: bool, now: float) -> None:
        baseline = self._glance_baseline_pose or (self.state.mood or "chill")
        self._cancel_glance_timer()
        glance_pose = intent.glance_pose or ("side_eye" if intent.pose in (None, "", "chill") else intent.pose)
        if snark_locked and glance_pose in ("side_eye", "exasperated"):
            glance_pose = "grounded"
        if not is_valid_pose(glance_pose):
            glance_pose = "side_eye"
        self.state.set_mood(glance_pose)
        self.dialogue.mark_rule_emitted(intent.rule_id, now=now)
        self.stats["emitted_visual"] += 1
        self.stats["emitted_silent_glance"] += 1
        self.bus.emit_nowait(
            Event(topic="avatar.pose.set", payload={"pose": glance_pose, "reason": f"silent_glance:{intent.rule_id}"}, source="gate", priority=Priority.LOW)
        )
        hold_s = (
            self.silent_glance_min_s
            if self.silent_glance_max_s <= self.silent_glance_min_s
            else self._rng.uniform(self.silent_glance_min_s, self.silent_glance_max_s)
        )
        self._glance_pose_active = glance_pose
        self._glance_baseline_pose = baseline if is_valid_pose(baseline) else "chill"
        self._glance_revert_timer = self._ensure_loop().call_later(hold_s, self._on_glance_revert)

    def _should_take_silent_glance(self, intent: ReactionIntent) -> bool:
        if self.silent_glance_chance <= 0.0:
            return False
        if intent.user_triggered or intent.category in TOUCH_QUIP_CATEGORIES or intent.visual_only or intent.is_distraction_nudge:
            return False
        if intent.priority < Priority.LOW and not intent.allow_silent_glance:
            return False
        if intent.text and not intent.allow_silent_glance:
            return False
        return self._rng.random() < self.silent_glance_chance

    def _emit_intent(self, intent: ReactionIntent, now: float) -> None:
        snark_locked = self._is_grounded_locked(now)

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
                Event(topic="avatar.pose.set", payload={"pose": pose, "reason": intent.rule_id}, source="gate", priority=Priority.NORMAL)
            )
            return

        if self._should_take_silent_glance(intent):
            self._emit_silent_glance(intent, snark_locked=snark_locked, now=now)
            return

        is_touch = intent.category in TOUCH_QUIP_CATEGORIES
        p_settings = getattr(self.state, "persona_settings", None)
        proact = float(getattr(p_settings, "proactivity_level", 0.7)) if p_settings is not None else 0.7
        if not intent.user_triggered and not is_touch and proact <= 0.0:
            self.stats["suppressed_silence"] += 1
            return

        eff_silence_floor = self.effective_silence_floor_s()
        if (
            not intent.user_triggered
            and not is_touch
            and not intent.allow_bypass_silence
            and intent.priority > Priority.HIGH
            and self._last_bubble_ts is not None
            and (now - self._last_bubble_ts) < eff_silence_floor
        ):
            self.stats["suppressed_silence"] += 1
            logger.info(
                "Gate blocked intent rule=%s category=%s reason=silence_floor elapsed_s=%.1f floor_s=%.1f",
                intent.rule_id,
                intent.category,
                now - self._last_bubble_ts,
                eff_silence_floor,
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

        if snark_locked and not intent.preserve_text_when_grounded:
            explicit_text = None

        # Touch interactions ALWAYS emit in 0ms from local lines — never burning cloud LLM calls.
        is_autonomous_eligible = (
            not is_touch
            and (
                category in AUTONOMOUS_QUIP_CATEGORIES
                or (category == "idle_return" and "long_away" in tags)
            )
        )
        if self.brain is not None and explicit_text is None and is_autonomous_eligible:
            can_ok, reason = self.brain.can_attempt_autonomous_quip(
                state_privacy_mode=self.state.privacy_mode,
                memory=self.memory,
            )
            if not can_ok:
                if reason == "privacy_mode":
                    self.stats["autonomous_privacy_skipped"] += 1
                elif reason == "budget_exhausted":
                    self.stats["autonomous_budget_exhausted"] += 1
                self.stats["autonomous_local_fallbacks"] += 1
                self._emit_local_bubble(
                    intent=intent, category=category, pose=pose, mood=mood,
                    explicit_text=explicit_text, tags=tags, context=context,
                    snark_locked=snark_locked, now=now,
                )
                return

            prob = float(getattr(self.brain.config, "autonomous_quip_probability", 1.0))
            if prob <= 0.0 or (prob < 1.0 and self._rng.random() >= prob):
                self.stats["autonomous_roll_local"] += 1
                self._emit_local_bubble(
                    intent=intent, category=category, pose=pose, mood=mood,
                    explicit_text=explicit_text, tags=tags, context=context,
                    snark_locked=snark_locked, now=now,
                )
                return

            if not intent.user_triggered:
                self._last_bubble_ts = now
            self.dialogue.mark_rule_emitted(intent.rule_id, now=now)
            loop = self._ensure_loop()
            task = loop.create_task(
                self._run_autonomous_quip(
                    intent=intent, category=category, pose=pose, mood=mood,
                    tags=tags, context=context, snark_locked_initial=snark_locked,
                ),
                name=f"gate:autonomous:{category}",
            )
            self._autonomous_tasks.add(task)
            task.add_done_callback(self._autonomous_tasks.discard)
            self.bus.track_task(task)
            return

        self._emit_local_bubble(
            intent=intent, category=category, pose=pose, mood=mood,
            explicit_text=explicit_text, tags=tags, context=context,
            snark_locked=snark_locked, now=now,
        )

    def _emit_local_bubble(
        self,
        *,
        intent: ReactionIntent,
        category: str,
        pose: str,
        mood: str,
        explicit_text: str | None,
        tags: set[str],
        context: dict[str, Any],
        snark_locked: bool,
        now: float,
        floor_already_marked: bool = False,
    ) -> None:
        eff_category = category
        eff_pose = pose
        eff_mood = mood
        eff_text = explicit_text

        if snark_locked:
            if eff_category not in GROUNDED_SAFE_CATEGORIES:
                eff_category = "grounded_support"
            eff_pose = "grounded"
            eff_mood = "grounded"
            if not intent.preserve_text_when_grounded:
                eff_text = None

        line_id = ""
        delay_seconds = 0.0 if intent.delay_seconds is None else intent.delay_seconds
        if eff_text:
            text = eff_text
        else:
            selected = self.dialogue.select_line(
                eff_category,
                tags=tags,
                snark_locked=snark_locked,
                context=context,
                now=now,
                personality=str(getattr(self.state, "personality", "normal") or "normal"),
                custom_personalities=self._custom_personalities(),
            )
            if selected is None:
                return
            text = selected.rendered_text
            line_id = selected.line.id
            if intent.pose is None or snark_locked or intent.is_distraction_nudge:
                eff_pose = selected.pose
            if intent.mood is None or snark_locked or intent.is_distraction_nudge:
                eff_mood = selected.mood
            if intent.delay_seconds is None:
                delay_seconds = selected.delay_seconds

        if snark_locked:
            eff_pose = "grounded"
            eff_mood = "grounded"
        if not is_valid_pose(eff_pose):
            eff_pose = "chill"
        if not is_valid_pose(eff_mood):
            eff_mood = eff_pose

        if self.jitter_ratio > 0.0 and not intent.user_triggered and delay_seconds > 0.0:
            delay_seconds = round(apply_jitter(delay_seconds, self.jitter_ratio, rng=self._rng, min_seconds=0.05), 3)

        self._cancel_glance_timer()
        duration_ms = intent.duration_ms if intent.duration_ms is not None else self.default_bubble_duration_ms
        if not floor_already_marked:
            if not intent.user_triggered and intent.category not in TOUCH_QUIP_CATEGORIES:
                self._last_bubble_ts = now
            self.dialogue.mark_rule_emitted(intent.rule_id, now=now)
        self._bubble_may_be_active = True
        self.state.set_mood(eff_pose)
        self.stats["emitted_bubbles"] += 1

        bubble_payload: dict[str, Any] = {
            "text": text,
            "pose": eff_pose,
            "delay_seconds": delay_seconds,
            "duration_ms": duration_ms,
            "mood": eff_mood,
            "rule_id": intent.rule_id,
            "line_id": line_id,
        }
        if intent.actions:
            bubble_payload["actions"] = [dict(a) for a in intent.actions]
        self.bus.emit_nowait(
            Event(topic="avatar.bubble.show", payload=bubble_payload, source="gate", priority=Priority.NORMAL)
        )

    def _fetch_lean_memories(self, *, category: str, tags: set[str], context: Mapping[str, Any], limit: int) -> tuple[str, ...]:
        if self.memory is None or limit <= 0:
            return ()
        parts: list[str] = [category.replace("_", " ")]
        if tags:
            parts.extend(sorted(tags))
        for key in ("app", "title", "goal", "topic"):
            val = context.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
        try:
            hits = self.memory.retrieve_on_demand(
                " ".join(parts),
                limit=limit,
                touch_accessed=False,
            )
            return tuple(f"[{item.memory.category}] {' '.join(item.memory.content.split())}" for item in hits)
        except Exception:
            return ()

    async def _run_autonomous_quip(
        self,
        *,
        intent: ReactionIntent,
        category: str,
        pose: str,
        mood: str,
        tags: set[str],
        context: dict[str, Any],
        snark_locked_initial: bool,
    ) -> None:
        brain = self.brain
        if brain is None:
            self._emit_local_bubble(
                intent=intent, category=category, pose=pose, mood=mood,
                explicit_text=None, tags=tags, context=context,
                snark_locked=self._is_grounded_locked(), now=self._clock(), floor_already_marked=True,
            )
            return

        timeout_s = max(0.05, float(getattr(brain.config, "autonomous_timeout_s", 3.5)))
        mem_limit = max(0, min(2, int(getattr(brain.config, "autonomous_memory_limit", 2))))

        async def _call_lean() -> Any:
            retrieved = await asyncio.to_thread(
                self._fetch_lean_memories,
                category=category,
                tags=tags,
                context=context,
                limit=mem_limit,
            )
            cur_win = self.state.current_window
            active_contract = self.state.active_contract
            snark_now = self._is_grounded_locked()
            brain_ctx = _make_lean_brain_context(
                active_window_process=cur_win.process if cur_win is not None else "",
                active_window_title=cur_win.title if cur_win is not None else "",
                contract_goal=active_contract.goal if active_contract is not None else None,
                snark_locked=snark_now,
                frustration_active=bool(self.state.frustration_active),
                retrieved_memories=retrieved,
                privacy_mode=bool(self.state.privacy_mode),
                personality=str(getattr(self.state, "personality", "normal") or "normal"),
                active_outfit=str(getattr(self.state, "outfit", "casual") or "casual"),
                persona_settings=getattr(self.state, "persona_settings", None),
            )
            compact_ctx = {k: v for k, v in context.items() if v not in (None, "", [], {})}
            details = json.dumps(compact_ctx, ensure_ascii=False, default=str)[:240]
            prompt = (
                f"Proactive moment [{category}]: {details}. "
                "Offer 1 brief, helpful, natural remark (<= 140 chars) in your active voice."
            )
            return await brain.generate_autonomous_quip(
                prompt,
                context=brain_ctx,
                memory=self.memory,
                timeout_s=timeout_s,
            )

        resp = None
        try:
            resp = await asyncio.wait_for(_call_lean(), timeout=timeout_s + 0.1)
        except asyncio.CancelledError:
            raise
        except Exception:
            resp = None

        if self.state.fullscreen_active:
            self.stats["dropped_fullscreen"] += 1
            return

        snark_locked_now = self._is_grounded_locked()
        bubble_text = str(getattr(resp, "bubble", "") or "").strip() if resp is not None else ""
        if resp is not None and bubble_text and not (snark_locked_now and not snark_locked_initial):
            resp_mood = getattr(resp, "mood", None)
            eff_pose = "grounded" if snark_locked_now else (resp_mood if is_valid_pose(resp_mood) else pose)
            if not is_valid_pose(eff_pose):
                eff_pose = "chill"
            eff_mood = "grounded" if snark_locked_now else eff_pose
            delay_seconds = float(getattr(resp, "delay_seconds", 0.0) or 0.0) if intent.delay_seconds is None else intent.delay_seconds

            self._cancel_glance_timer()
            duration_ms = intent.duration_ms if intent.duration_ms is not None else self.default_bubble_duration_ms
            self._bubble_may_be_active = True
            self.state.set_mood(eff_pose)
            self.stats["emitted_autonomous_llm"] += 1
            self.stats["emitted_bubbles"] += 1

            llm_payload: dict[str, Any] = {
                "text": bubble_text,
                "pose": eff_pose,
                "delay_seconds": delay_seconds,
                "duration_ms": duration_ms,
                "mood": eff_mood,
                "rule_id": intent.rule_id,
                "line_id": f"llm:{category}",
            }
            if intent.actions:
                llm_payload["actions"] = [dict(a) for a in intent.actions]
            self.bus.emit_nowait(
                Event(topic="avatar.bubble.show", payload=llm_payload, source="gate", priority=Priority.NORMAL)
            )
            if self.memory is not None and hasattr(self.memory, "log_activity"):
                try:
                    await asyncio.to_thread(
                        self.memory.log_activity,
                        "autonomous_quip",
                        f"Autonomous quip [{category}]: {bubble_text[:137]}",
                        trigger_source="proactive_rule",
                    )
                except Exception:
                    pass
            return

        self.stats["autonomous_local_fallbacks"] += 1
        self._emit_local_bubble(
            intent=intent, category=category, pose=pose, mood=mood,
            explicit_text=None, tags=tags, context=context,
            snark_locked=snark_locked_now, now=self._clock(), floor_already_marked=True,
        )

    def _on_reaction_intent(self, event: Event) -> None:
        self.submit(ReactionIntent.from_payload(event.payload, now=self._clock()))

    def _on_fullscreen_entered(self, event: Event) -> None:
        del event
        self._cancel_all_timers()
        self._cancel_autonomous_tasks()
        self._pending_intents.clear()
        self._deferred_intent = None
        if self._bubble_may_be_active:
            self._bubble_may_be_active = False
            self.bus.emit_nowait(
                Event(topic="avatar.bubble.clear", payload={"reason": "fullscreen_entered"}, source="gate", priority=Priority.HIGH)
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
            return
        if not self.state.fullscreen_active:
            self._emit_intent(intent, now)

    def _on_snark_lock_set(self, event: Event) -> None:
        if not bool(event.payload.get("locked", False)):
            return
        if self.state.mood in ("side_eye", "exasperated"):
            self.state.set_mood("grounded")
        self.bus.emit_nowait(
            Event(topic="avatar.pose.set", payload={"pose": "grounded", "reason": "snark_locked"}, source="gate", priority=Priority.HIGH)
        )
        if self._bubble_may_be_active:
            self._bubble_may_be_active = False
            self.bus.emit_nowait(
                Event(topic="avatar.bubble.clear", payload={"reason": "snark_locked"}, source="gate", priority=Priority.HIGH)
            )
