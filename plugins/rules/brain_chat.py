from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.brain import BrainContext
from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState
from core.vision import capture_screen_on_demand

logger = logging.getLogger(__name__)

_ZERO_SNARK_EXACT = frozenset(
    {
        "rough day",
        "bad day",
        "stressed",
        "overwhelmed",
        "chill",
        "chill mode",
        "no snark",
        "be nice",
    }
)
_ZERO_SNARK_PHRASE_RE = re.compile(
    r"\b(?:rough day|bad day|stressed|overwhelmed|chill mode|no snark|be nice)\b",
    flags=re.IGNORECASE,
)
_UNLOCK_SNARK_EXACT = frozenset({"snark on", "normal mode", "roast me"})
_FOCUS_PREFIXES: tuple[str, ...] = (
    "focus:",
    "/focus ",
    "contract:",
    "let's focus on ",
    "lets focus on ",
)
_FOCUS_DONE_EXACT = frozenset({"done", "done focusing", "finished", "contract done"})
_FOCUS_CANCEL_EXACT = frozenset({"cancel focus", "stop focus", "clear contract"})
_PRIVACY_ON_EXACT = frozenset({"/privacy on", "privacy mode", "offline mode"})
_PRIVACY_OFF_EXACT = frozenset({"/privacy off", "cloud mode"})
_REMEMBER_PREFIXES: tuple[str, ...] = ("remember:", "remember that ")

_VISION_TRIGGERS: tuple[str, ...] = (
    "look at my screen",
    "look at this",
    "on my screen",
    "on screen",
    "this screen",
    "this error",
    "this bug",
    "this code",
    "what am i looking at",
    "what's on my screen",
    "whats on my screen",
    "screenshot",
    "/see",
    "/vision",
)
_TUTOR_TRIGGERS: tuple[str, ...] = (
    "/tutor ",
    "tutor:",
    "explain ",
    "explain this",
    "why does",
    "why is",
    "why did",
    "how do i",
    "how does",
    "how to ",
    "debug ",
    "fix this",
    "what's wrong",
    "whats wrong",
    "what is wrong",
    "what does this",
    "traceback",
    "stack trace",
    "exception",
    "error",
    "help me with",
    "review this",
    "read this",
)


@dataclass(frozen=True, slots=True)
class QuickReplyClassification:
    """Result of classifying a user quick-reply or brain query."""

    kind: str
    mode: str
    needs_vision: bool
    clean_text: str
    argument: str = ""


def _strip_ci_prefix(raw: str, prefixes: tuple[str, ...]) -> tuple[bool, str]:
    low = raw.lower()
    for prefix in prefixes:
        if low.startswith(prefix):
            return True, raw[len(prefix) :].strip()
    return False, ""


def classify_quick_reply(
    text: str,
    include_vision_flag: bool = False,
) -> QuickReplyClassification:
    """Classify user quick-reply text into command shortcuts or banter/tutor chat."""
    raw = str(text or "").strip()
    low = raw.lower()
    needs_vision = bool(include_vision_flag) or any(tok in low for tok in _VISION_TRIGGERS)

    if low in _ZERO_SNARK_EXACT or _ZERO_SNARK_PHRASE_RE.search(low):
        return QuickReplyClassification(
            kind="zero_snark",
            mode="banter",
            needs_vision=needs_vision,
            clean_text=raw,
        )

    if low in _UNLOCK_SNARK_EXACT:
        return QuickReplyClassification(
            kind="unlock_snark",
            mode="banter",
            needs_vision=False,
            clean_text=raw,
        )

    matched_focus, focus_goal = _strip_ci_prefix(raw, _FOCUS_PREFIXES)
    if matched_focus:
        return QuickReplyClassification(
            kind="focus_set",
            mode="banter",
            needs_vision=False,
            clean_text=raw,
            argument=focus_goal,
        )

    if low in _FOCUS_DONE_EXACT:
        return QuickReplyClassification(
            kind="focus_done",
            mode="banter",
            needs_vision=False,
            clean_text=raw,
        )

    if low in _FOCUS_CANCEL_EXACT:
        return QuickReplyClassification(
            kind="focus_cancel",
            mode="banter",
            needs_vision=False,
            clean_text=raw,
        )

    if low in _PRIVACY_ON_EXACT:
        return QuickReplyClassification(
            kind="privacy_on",
            mode="banter",
            needs_vision=False,
            clean_text=raw,
        )

    if low in _PRIVACY_OFF_EXACT:
        return QuickReplyClassification(
            kind="privacy_off",
            mode="banter",
            needs_vision=False,
            clean_text=raw,
        )

    matched_remember, memory_fact = _strip_ci_prefix(raw, _REMEMBER_PREFIXES)
    if matched_remember:
        return QuickReplyClassification(
            kind="remember",
            mode="banter",
            needs_vision=False,
            clean_text=raw,
            argument=memory_fact,
        )

    is_tutor = (
        any(tok in low for tok in _TUTOR_TRIGGERS)
        or "```" in raw
        or len(raw) > 140
        or (needs_vision and any(q in low for q in ("why", "how", "what", "explain", "fix", "debug", "error")))
    )
    mode = "tutor" if is_tutor else "banter"
    return QuickReplyClassification(
        kind="chat",
        mode=mode,
        needs_vision=needs_vision,
        clean_text=raw,
    )


def _format_rolling_summary(summary: Any) -> str:
    if summary is None:
        return ""
    if isinstance(summary, str):
        return summary.strip()
    return (
        f"{getattr(summary, 'days', 7)}d: "
        f"{getattr(summary, 'completed_sessions', 0)} completed, "
        f"{getattr(summary, 'cancelled_sessions', 0)} cancelled, "
        f"{float(getattr(summary, 'total_focus_minutes', 0.0)):.1f}m focus, "
        f"{getattr(summary, 'total_distractions', 0)} distractions"
    )


@rule(
    "brain_chat",
    subscribes=("user.quick_reply", "brain.query", "state.privacy_mode.set"),
    priority=Priority.HIGH,
    description="Routes quick replies and brain queries through HybridBrain with shortcuts, vision, and memory",
)
class BrainChatRule:
    """Async quick-reply command router and HybridBrain turn orchestrator."""

    def __init__(
        self,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._now_dt_provider = now_dt_provider
        self._ctx: PluginContext | None = None
        self._generation: int = 0
        self._active_task: asyncio.Task[None] | None = None

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._generation = 0
        self._active_task = None

    async def stop(self) -> None:
        self._generation += 1
        task = self._active_task
        self._active_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    def _emit_reply_intent(
        self,
        *,
        text: str,
        pose: str,
        delay_seconds: float = 0.0,
        mood: str | None = None,
    ) -> None:
        if self._ctx is None:
            return
        state = self._state()
        if state is not None and state.fullscreen_active:
            return
        clean = str(text).strip()
        if not clean:
            return
        duration_ms = min(14000, max(5500, 3500 + len(clean) * 35))
        intent = ReactionIntent(
            rule_id="brain_chat",
            category="brain_reply",
            pose=pose,
            mood=mood or pose,
            text=clean,
            delay_seconds=delay_seconds,
            duration_ms=duration_ms,
            priority=Priority.HIGH,
            user_triggered=True,
            require_breakpoint=False,
            preserve_text_when_grounded=True,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="brain_chat",
                priority=Priority.HIGH,
            )
        )

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return

        if event.topic == "state.privacy_mode.set":
            enabled = bool(event.payload.get("enabled", False))
            if self._ctx.brain is not None:
                self._ctx.brain.set_privacy_mode(enabled)
            return

        if event.topic not in ("user.quick_reply", "brain.query"):
            return

        state = self._state()
        if event.topic == "user.quick_reply" and state is not None:
            if state.get_fact("study.quiz_consumed_ts") == event.ts:
                return

        if state is not None and state.fullscreen_active:
            return

        text = str(event.payload.get("text", "")).strip()
        if not text:
            return
        include_vision_flag = bool(event.payload.get("include_vision", False))
        classified = classify_quick_reply(text, include_vision_flag)

        snark_locked_now = bool(state.snark_locked or state.frustration_active) if state is not None else False

        if classified.kind == "unlock_snark":
            if state is not None:
                state.set_snark_lock(False, reason="user_quick_reply")
                state.set_frustration(False)
            self._ctx.bus.emit_nowait(
                Event(
                    topic="state.snark_lock.set",
                    payload={"locked": False, "reason": "user_quick_reply"},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            self._ctx.bus.emit_nowait(
                Event(
                    topic="state.frustration.set",
                    payload={"active": False, "reason": "user_quick_reply"},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            self._emit_reply_intent(
                text="Snark lock off. Fair warning.",
                pose="side_eye",
            )
            return

        if classified.kind == "focus_set":
            goal = classified.argument.strip()
            if not goal:
                self._emit_reply_intent(
                    text="Give me a goal after focus:, e.g. 'focus: auth tests'.",
                    pose="grounded" if snark_locked_now else "chill",
                )
                return
            self._ctx.bus.emit_nowait(
                Event(
                    topic="state.contract.set",
                    payload={"goal": goal},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            self._emit_reply_intent(
                text=f"Locked in: {goal}.",
                pose="grounded" if snark_locked_now else "copilot",
            )
            return

        if classified.kind == "focus_done":
            if state is not None and state.active_contract is not None:
                goal = state.active_contract.goal
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.cleared",
                        payload={"completed": True, "goal": goal},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                self._emit_reply_intent(
                    text=f"Session wrapped: {goal}.",
                    pose="grounded" if snark_locked_now else "hype",
                )
                return
            # No active contract: fall through as normal chat.
            classified = QuickReplyClassification(
                kind="chat",
                mode=classified.mode,
                needs_vision=classified.needs_vision,
                clean_text=classified.clean_text,
            )

        if classified.kind == "focus_cancel":
            goal = (
                state.active_contract.goal
                if (state is not None and state.active_contract is not None)
                else ""
            )
            self._ctx.bus.emit_nowait(
                Event(
                    topic="state.contract.cleared",
                    payload={"completed": False, "goal": goal},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            self._emit_reply_intent(
                text="Focus contract cleared.",
                pose="grounded" if snark_locked_now else "chill",
            )
            return

        if classified.kind == "privacy_on":
            if self._ctx.brain is not None:
                self._ctx.brain.set_privacy_mode(True)
            self._ctx.bus.emit_nowait(
                Event(
                    topic="state.privacy_mode.set",
                    payload={"enabled": True, "reason": "user_quick_reply"},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            self._emit_reply_intent(
                text="Privacy mode on (local Ollama only).",
                pose="grounded" if snark_locked_now else "chill",
            )
            return

        if classified.kind == "privacy_off":
            if self._ctx.brain is not None:
                self._ctx.brain.set_privacy_mode(False)
            self._ctx.bus.emit_nowait(
                Event(
                    topic="state.privacy_mode.set",
                    payload={"enabled": False, "reason": "user_quick_reply"},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            self._emit_reply_intent(
                text="Privacy mode off (cloud enabled).",
                pose="grounded" if snark_locked_now else "chill",
            )
            return

        if classified.kind == "remember":
            fact = classified.argument.strip()
            if not fact:
                self._emit_reply_intent(
                    text="Tell me what to remember after 'remember:'.",
                    pose="grounded" if snark_locked_now else "chill",
                )
                return
            if self._ctx.memory is None:
                self._emit_reply_intent(
                    text="Memory store is disabled right now.",
                    pose="grounded" if snark_locked_now else "chill",
                )
                return
            try:
                await asyncio.to_thread(
                    self._ctx.memory.add_memory,
                    category="preferences",
                    content=fact,
                    provenance="user_explicit",
                    importance=7,
                )
            except Exception:
                logger.warning("Failed storing explicit memory", exc_info=True)
                self._emit_reply_intent(
                    text="Couldn't save that memory—check the logs.",
                    pose="grounded" if snark_locked_now else "chill",
                )
                return
            self._emit_reply_intent(
                text=f"Noted: {fact}",
                pose="grounded" if snark_locked_now else "chill",
            )
            return

        if classified.kind == "zero_snark":
            if state is not None:
                state.set_snark_lock(True, reason="user_quick_reply")
            self._ctx.bus.emit_nowait(
                Event(
                    topic="state.snark_lock.set",
                    payload={"locked": True, "reason": "user_quick_reply"},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )

        mode = classified.mode
        if event.topic == "brain.query":
            raw_mode = str(event.payload.get("mode", "")).strip().lower()
            if raw_mode in ("banter", "tutor"):
                mode = raw_mode

        if self._ctx.brain is None:
            self._emit_reply_intent(
                text="Brain is disabled in plugins.toml.",
                pose="grounded" if (state is not None and (state.snark_locked or state.frustration_active)) else "chill",
            )
            return

        self._generation += 1
        gen = self._generation
        prev_task = self._active_task
        if prev_task is not None and not prev_task.done():
            prev_task.cancel()

        task = asyncio.create_task(
            self._run_brain_turn(
                gen=gen,
                clean_text=classified.clean_text,
                mode=mode,
                needs_vision=classified.needs_vision,
            ),
            name=f"brain_chat:turn:{gen}",
        )
        self._active_task = task

    async def _run_brain_turn(
        self,
        *,
        gen: int,
        clean_text: str,
        mode: str,
        needs_vision: bool,
    ) -> None:
        try:
            ctx = self._ctx
            if ctx is None or ctx.brain is None or gen != self._generation:
                return

            brain = ctx.brain
            state = self._state()
            snark_locked = bool(state.snark_locked or state.frustration_active) if state is not None else False

            if mode == "tutor":
                thinking_pose = "grounded" if snark_locked else "copilot"
                ctx.bus.emit_nowait(
                    Event(
                        topic="avatar.pose.set",
                        payload={"pose": thinking_pose, "reason": "brain_thinking"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )

            cur_win = state.current_window if state is not None else None
            privacy_active = bool(brain.privacy_mode) or (
                bool(getattr(state, "privacy_mode", False)) if state is not None else False
            )

            image_b64: str | None = None
            if needs_vision and not (state is not None and state.fullscreen_active):
                can_vision = (not privacy_active) or bool(brain.config.ollama_supports_vision)
                if can_vision:
                    try:
                        captured = await asyncio.to_thread(
                            capture_screen_on_demand,
                            target_hwnd=cur_win.hwnd if cur_win is not None else None,
                            target_title=cur_win.title if cur_win is not None else "",
                            max_dimension=brain.config.vision_max_dimension,
                            quality=brain.config.vision_jpeg_quality,
                            max_bytes=brain.config.vision_max_bytes,
                        )
                        image_b64 = captured.b64_jpeg
                    except Exception:
                        logger.warning("On-demand screen capture failed", exc_info=True)

            if gen != self._generation or self._ctx is None:
                return

            rolling_summary = ""
            retrieved_memories: tuple[str, ...] = ()
            if ctx.memory is not None:
                try:
                    summary_obj = await asyncio.to_thread(ctx.memory.get_rolling_summary, 7)
                    rolling_summary = _format_rolling_summary(summary_obj)
                    mem_limit = int(brain.config.memory_retrieval_limit)
                    if mem_limit > 0:
                        hits = await asyncio.to_thread(
                            ctx.memory.retrieve_on_demand,
                            clean_text,
                            limit=mem_limit,
                        )
                        retrieved_memories = tuple(
                            f"[{item.memory.category}] {item.memory.content}" for item in hits
                        )
                except Exception:
                    logger.warning("On-demand memory retrieval failed", exc_info=True)

            if gen != self._generation or self._ctx is None:
                return

            late_night = False
            if state is not None:
                late_night = bool(state.has_fact("late_night.pose_applied") or state.mood == "sleepy")

            brain_ctx = BrainContext(
                local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                active_window_process=cur_win.process if cur_win is not None else "",
                active_window_title=cur_win.title if cur_win is not None else "",
                contract_goal=state.active_contract.goal if (state is not None and state.active_contract is not None) else None,
                snark_locked=bool(state.snark_locked) if state is not None else False,
                frustration_active=bool(state.frustration_active) if state is not None else False,
                late_night=late_night,
                rolling_summary=rolling_summary,
                retrieved_memories=retrieved_memories,
                privacy_mode=privacy_active,
            )

            resp = await brain.respond(
                clean_text,
                context=brain_ctx,
                mode=mode,
                image_b64=image_b64,
            )

            if gen != self._generation or self._ctx is None:
                return

            state_after = self._state()
            if state_after is not None and state_after.fullscreen_active:
                return

            if resp.memory_candidate is not None and ctx.memory is not None:
                try:
                    await asyncio.to_thread(
                        ctx.memory.add_memory,
                        category=resp.memory_candidate["category"],
                        content=resp.memory_candidate["content"],
                        provenance="assistant_inferred",
                        importance=int(resp.memory_candidate["importance"]),
                    )
                except Exception:
                    logger.warning("Failed persisting inferred memory candidate", exc_info=True)

            self._emit_reply_intent(
                text=resp.bubble,
                pose=resp.mood,
                delay_seconds=resp.delay_seconds,
                mood=resp.mood,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in brain_chat background turn")
        finally:
            if gen == self._generation:
                self._active_task = None
