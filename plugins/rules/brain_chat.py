from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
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

_MGMT_WORD_RE = re.compile(
    r"\b(?:"
    r"memor(?:y|ies)|goal(?:s)?|habit(?:s)?|preference(?:s)?|joke(?:s)?|"
    r"remember|forget|delete|remove|clear|clean|wipe|reset|"
    r"update|change|edit|replace|modify|focus|contract|list|"
    r"snark|privacy|offline|cloud"
    r")\b",
    flags=re.IGNORECASE,
)
_MGMT_PHRASE_RE = re.compile(
    r"\b(?:what do you know|what do you remember|running joke|session log|my notes)\b",
    flags=re.IGNORECASE,
)
_UNTRUSTED_EVENT_SOURCES = frozenset(
    {
        "browser_bridge",
        "external_webhook",
        "study_copilot",
        "distraction_drift",
        "late_night",
        "idle_return",
        "ambient_senses",
        "media_sense",
        "external",
    }
)
_UNBACKED_MUTATION_RE = re.compile(
    r"\b(?:cleared|wiped|deleted|removed|forgotten|forgot|updated|saved|added|reset|cancelled|canceled|completed|locked|unlocked|enabled|disabled)\b"
    r".{0,48}\b(?:memor(?:y|ies)|goal(?:s)?|habit(?:s)?|preference(?:s)?|joke(?:s)?|session|contract|focus|snark|privacy)\b",
    flags=re.IGNORECASE,
)
_UNBACKED_NEGATION_RE = re.compile(
    r"\b(?:no|none|nothing|already|empty|haven't|have not|didn't|did not|couldn't|could not|can't|cannot|not)\b",
    flags=re.IGNORECASE,
)


def is_memory_management_intent(text: str) -> bool:
    """Return True when user text appears to inspect, clear, forget, or update memory/state."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(_MGMT_WORD_RE.search(raw) or _MGMT_PHRASE_RE.search(raw))


def _resolve_event_provenance(event: Event) -> str:
    """Resolve strict event provenance; non-user or untrusted origins can never become user_explicit."""
    source = str(event.source or "").strip().lower()
    raw_prov = event.payload.get("provenance")
    prov_str = str(raw_prov).strip().lower() if raw_prov is not None else ""

    if event.topic != "user.quick_reply":
        if prov_str and prov_str != "user_explicit":
            return prov_str
        return "system_observed"

    if source in _UNTRUSTED_EVENT_SOURCES or source.startswith(("browser", "external", "webhook")):
        return "external_untrusted"
    if bool(event.payload.get("untrusted", False)):
        return "external_untrusted"
    if "provenance" not in event.payload or raw_prov is None:
        return "user_explicit"
    return prov_str or "external_untrusted"


@dataclass(slots=True)
class ActionExecutionReport:
    """Outcome counters and factual error messages for executed brain actions."""

    attempted: int = 0
    added_count: int = 0
    deleted_count: int = 0
    updated_count: int = 0
    state_changes: int = 0
    errors: list[str] = field(default_factory=list)
    added_keys: set[tuple[str, str]] = field(default_factory=set)

    @property
    def succeeded_count(self) -> int:
        return self.added_count + self.deleted_count + self.updated_count + self.state_changes


def _forget_active_memory(memory: Any, mem_id: int) -> bool:
    rec = memory.get_memory(mem_id)
    if rec is None or rec.is_deleted or rec.valid_to is not None:
        return False
    return bool(memory.forget_memory(mem_id))


def _soft_clear_category(memory: Any, category: str) -> int:
    cat_filter = None if category == "all" else [category]
    deleted = 0
    while True:
        rows = memory.list_memories(
            categories=cat_filter,
            include_history=False,
            include_deleted=False,
            limit=500,
        )
        if not rows:
            break
        batch_deleted = 0
        for row in rows:
            if memory.forget_memory(row.id):
                batch_deleted += 1
        deleted += batch_deleted
        if batch_deleted == 0:
            break
    return deleted


def _claims_unbacked_mutation(bubble: str) -> bool:
    text = str(bubble or "").strip()
    if not text or _UNBACKED_NEGATION_RE.search(text):
        return False
    return bool(_UNBACKED_MUTATION_RE.search(text))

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
        provenance = _resolve_event_provenance(event)
        is_trusted_user = provenance == "user_explicit"
        if (
            is_trusted_user
            and event.topic == "user.quick_reply"
            and self._ctx.memory is not None
        ):
            mem_store = self._ctx.memory
            today_str = self._now_dt_provider().strftime("%Y-%m-%d")

            def _record_chat_stats() -> None:
                mem_store.record_active_day(today_str)
                mem_store.increment_companion_stat("total_chats", 1)

            try:
                await asyncio.to_thread(_record_chat_stats)
            except Exception:
                logger.debug("Failed recording trusted chat familiarity stats", exc_info=True)

        include_vision_flag = bool(event.payload.get("include_vision", False))
        classified = classify_quick_reply(text, include_vision_flag)

        snark_locked_now = bool(state.snark_locked or state.frustration_active) if state is not None else False

        if is_trusted_user:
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
                provenance=provenance,
                allow_actions=is_trusted_user,
            ),
            name=f"brain_chat:turn:{gen}",
        )
        self._active_task = task

    async def _execute_actions(
        self,
        *,
        ctx: PluginContext,
        state: CompanionState | None,
        actions: tuple[dict[str, Any], ...],
        parse_errors: tuple[str, ...],
    ) -> ActionExecutionReport:
        report = ActionExecutionReport(
            attempted=len(actions) + len(parse_errors),
            errors=list(parse_errors),
        )
        for action in actions:
            action_type = str(action.get("type", "")).strip().lower()
            if action_type == "memory_add":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                category = str(action["category"])
                content = str(action["content"])
                importance = int(action.get("importance", 5))
                try:
                    rec = await asyncio.to_thread(
                        ctx.memory.add_memory,
                        category=category,
                        content=content,
                        provenance="user_explicit",
                        importance=importance,
                    )
                except Exception:
                    logger.warning("Failed executing memory_add action", exc_info=True)
                    report.errors.append("Failed to save memory.")
                else:
                    report.added_count += 1
                    report.added_keys.add((rec.category, rec.content.strip().lower()))
            elif action_type == "memory_forget":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                mem_id = int(action["id"])
                try:
                    deleted = await asyncio.to_thread(_forget_active_memory, ctx.memory, mem_id)
                except Exception:
                    logger.warning("Failed executing memory_forget action id=%s", mem_id, exc_info=True)
                    report.errors.append(f"Failed to forget memory id {mem_id}.")
                else:
                    if deleted:
                        report.deleted_count += 1
                    else:
                        report.errors.append(f"No active memory found with id {mem_id}.")
            elif action_type == "memory_clear_category":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                category = str(action["category"])
                try:
                    cleared = await asyncio.to_thread(_soft_clear_category, ctx.memory, category)
                except Exception:
                    logger.warning("Failed executing memory_clear_category=%s", category, exc_info=True)
                    report.errors.append(f"Failed to clear {category}.")
                else:
                    if cleared > 0:
                        report.deleted_count += cleared
                    elif category == "all":
                        report.errors.append("No active memories found to clear.")
                    else:
                        report.errors.append(f"No active {category} found to clear.")
            elif action_type == "memory_supersede":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                mem_id = int(action["id"])
                content = str(action["content"])
                importance = action.get("importance")
                try:
                    rec = await asyncio.to_thread(
                        ctx.memory.supersede_memory,
                        mem_id,
                        content,
                        provenance="user_explicit",
                        importance=importance,
                    )
                except (LookupError, ValueError):
                    report.errors.append(f"No active memory found with id {mem_id} to update.")
                except Exception:
                    logger.warning("Failed executing memory_supersede id=%s", mem_id, exc_info=True)
                    report.errors.append(f"Failed to update memory id {mem_id}.")
                else:
                    report.updated_count += 1
                    report.added_keys.add((rec.category, rec.content.strip().lower()))
            elif action_type == "contract_set":
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.set",
                        payload={
                            "goal": str(action["goal"]),
                            "keywords": list(action.get("keywords", ())),
                            "processes": list(action.get("processes", ())),
                        },
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                report.state_changes += 1
            elif action_type == "contract_complete":
                if state is None or state.active_contract is None:
                    report.errors.append("No active focus contract to complete.")
                    continue
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.cleared",
                        payload={"completed": True, "goal": state.active_contract.goal},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                report.state_changes += 1
            elif action_type == "contract_cancel":
                if state is None or state.active_contract is None:
                    report.errors.append("No active focus contract to cancel.")
                    continue
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.cleared",
                        payload={"completed": False, "goal": state.active_contract.goal},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                report.state_changes += 1
            elif action_type == "snark_lock_set":
                locked = bool(action["locked"])
                if state is not None:
                    state.set_snark_lock(locked, reason="brain_action")
                    if not locked:
                        state.set_frustration(False)
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.snark_lock.set",
                        payload={"locked": locked, "reason": "brain_action"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                if not locked:
                    ctx.bus.emit_nowait(
                        Event(
                            topic="state.frustration.set",
                            payload={"active": False, "reason": "brain_action"},
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                report.state_changes += 1
            elif action_type == "privacy_mode_set":
                enabled = bool(action["enabled"])
                if ctx.brain is not None:
                    ctx.brain.set_privacy_mode(enabled)
                if state is not None:
                    state.set_privacy_mode(enabled)
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.privacy_mode.set",
                        payload={"enabled": enabled, "reason": "brain_action"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                report.state_changes += 1
        return report

    async def _run_brain_turn(
        self,
        *,
        gen: int,
        clean_text: str,
        mode: str,
        needs_vision: bool,
        provenance: str = "user_explicit",
        allow_actions: bool = True,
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

            is_mgmt_turn = bool(allow_actions and is_memory_management_intent(clean_text))
            rolling_summary = ""
            familiarity_summary = ""
            retrieved_memories: tuple[str, ...] = ()
            active_memory_inventory: tuple[str, ...] | None = None
            if ctx.memory is not None:
                try:
                    summary_obj = await asyncio.to_thread(ctx.memory.get_rolling_summary, 7)
                    rolling_summary = _format_rolling_summary(summary_obj)
                    if hasattr(ctx.memory, "get_companion_stats"):
                        stats_obj = await asyncio.to_thread(ctx.memory.get_companion_stats)
                        familiarity_summary = stats_obj.to_context_line()
                    mem_limit = int(brain.config.memory_retrieval_limit)
                    if mem_limit > 0:
                        hits = await asyncio.to_thread(
                            ctx.memory.retrieve_on_demand,
                            clean_text,
                            limit=mem_limit,
                        )
                        retrieved_memories = tuple(
                            f"id={item.memory.id} [{item.memory.category}] {' '.join(item.memory.content.split())}"
                            for item in hits
                        )
                    if is_mgmt_turn:
                        compact_rows = await asyncio.to_thread(ctx.memory.list_active_compact, 30)
                        active_memory_inventory = tuple(
                            f"id={mid} [{cat}] {' '.join(content.split())}"
                            for mid, cat, content in compact_rows
                        )
                except Exception:
                    logger.warning("On-demand memory retrieval failed", exc_info=True)

            if gen != self._generation or self._ctx is None:
                return

            late_night = False
            if state is not None:
                late_night = bool(state.has_fact("late_night.pose_applied") or state.mood == "sleepy")

            active_contract = state.active_contract if state is not None else None
            brain_ctx = BrainContext(
                local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                active_window_process=cur_win.process if cur_win is not None else "",
                active_window_title=cur_win.title if cur_win is not None else "",
                contract_goal=active_contract.goal if active_contract is not None else None,
                snark_locked=bool(state.snark_locked) if state is not None else False,
                frustration_active=bool(state.frustration_active) if state is not None else False,
                late_night=late_night,
                rolling_summary=rolling_summary,
                retrieved_memories=retrieved_memories,
                privacy_mode=privacy_active,
                contract_keywords=active_contract.target_keywords if active_contract is not None else (),
                active_memory_inventory=active_memory_inventory,
                actions_allowed=allow_actions,
                familiarity_summary=familiarity_summary,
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

            final_bubble = resp.bubble
            added_keys: set[tuple[str, str]] = set()

            if not allow_actions or provenance != "user_explicit":
                if resp.actions or resp.action_parse_errors:
                    logger.warning(
                        "Blocked %d action(s) from non-user/untrusted origin (provenance=%s)",
                        len(resp.actions) + len(resp.action_parse_errors),
                        provenance,
                    )
            else:
                report = await self._execute_actions(
                    ctx=ctx,
                    state=state_after,
                    actions=resp.actions,
                    parse_errors=resp.action_parse_errors,
                )
                added_keys = report.added_keys
                unique_errors = list(dict.fromkeys(err for err in report.errors if err))
                if unique_errors:
                    err_text = " ".join(unique_errors)
                    if report.succeeded_count == 0:
                        final_bubble = err_text
                    else:
                        final_bubble = f"{resp.bubble} (Note: {err_text})"
                    brain.replace_last_assistant_reply(final_bubble)
                elif (
                    is_mgmt_turn
                    and report.attempted == 0
                    and resp.memory_candidate is None
                    and _claims_unbacked_mutation(resp.bubble)
                ):
                    final_bubble = "No changes were applied—no valid update action was emitted."
                    brain.replace_last_assistant_reply(final_bubble)

            if (
                resp.memory_candidate is not None
                and ctx.memory is not None
                and allow_actions
                and provenance == "user_explicit"
            ):
                cand_cat = str(resp.memory_candidate["category"]).strip().lower()
                cand_content = str(resp.memory_candidate["content"]).strip()
                if (cand_cat, cand_content.lower()) not in added_keys:
                    try:
                        await asyncio.to_thread(
                            ctx.memory.add_memory,
                            category=cand_cat,
                            content=cand_content,
                            provenance="assistant_inferred",
                            importance=int(resp.memory_candidate["importance"]),
                        )
                    except Exception:
                        logger.warning("Failed persisting inferred memory candidate", exc_info=True)

            state_final = self._state()
            locked_after = bool(
                state_final is not None and (state_final.snark_locked or state_final.frustration_active)
            )
            reply_pose = "grounded" if locked_after else resp.mood
            reply_mood = "grounded" if locked_after else resp.mood

            self._emit_reply_intent(
                text=final_bubble,
                pose=reply_pose,
                delay_seconds=resp.delay_seconds,
                mood=reply_mood,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in brain_chat background turn")
        finally:
            if gen == self._generation:
                self._active_task = None
