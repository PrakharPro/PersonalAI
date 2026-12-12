from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Iterable
from typing import Any

from core.bus import Event, Priority
from core.gate import ReactionIntent, apply_jitter
from core.loader import PluginContext, rule
from core.state import CompanionState, FocusContract

logger = logging.getLogger(__name__)

DEFAULT_DISTRACTION_KEYWORDS: tuple[str, ...] = (
    "youtube",
    "reddit",
    "x.com",
    " / x",
    "twitter",
    "twitch",
    "netflix",
    "tiktok",
    "instagram",
)
DEFAULT_DISTRACTION_PROCESSES: tuple[str, ...] = ()


def _infer_distraction_tag(matched_token: str, process: str, title: str) -> tuple[str, str]:
    hay = f"{matched_token} {process} {title}".lower()
    if "youtube" in hay:
        return "youtube", "YouTube"
    if "reddit" in hay:
        return "reddit", "Reddit"
    if "twitch" in hay:
        return "twitch", "Twitch"
    if "twitter" in hay or "x.com" in hay or " / x" in hay:
        return "x", "X"
    return "distraction", (process or matched_token or "that tab")


def classify_window(
    process: str,
    title: str,
    contract: FocusContract | None,
    *,
    distraction_keywords: Iterable[str] = DEFAULT_DISTRACTION_KEYWORDS,
    distraction_processes: Iterable[str] = DEFAULT_DISTRACTION_PROCESSES,
) -> tuple[bool, str, str]:
    """Return (is_distraction, tag, app_label), respecting active contract exemptions."""
    if contract is None:
        return False, "", ""

    proc_l = process.strip().lower()
    title_l = title.strip().lower()

    # On-task exemption always wins (e.g. YouTube lecture when contract targets youtube).
    if proc_l and proc_l in contract.target_processes:
        return False, "", ""
    for kw in contract.target_keywords:
        if kw and (kw in title_l or kw in proc_l):
            return False, "", ""

    for d_proc in distraction_processes:
        token = str(d_proc).strip().lower()
        if token and proc_l == token:
            tag, label = _infer_distraction_tag(token, process, title)
            return True, tag, label

    for d_kw in distraction_keywords:
        token = str(d_kw).strip().lower()
        if token and (token in title_l or token in proc_l):
            tag, label = _infer_distraction_tag(token, process, title)
            return True, tag, label

    return False, "", ""


@rule(
    "distraction_drift",
    subscribes=("sense.window.changed", "state.contract.*", "sense.fullscreen.entered", "state.work_override.set"),
    priority=Priority.NORMAL,
    description="90s grace period distraction drift escalation + silent self-correction",
)
class DistractionDriftRule:
    """Detects drifting to distraction apps/sites during an active focus contract."""

    def __init__(self, *, rng: random.Random | None = None) -> None:
        self._rng = rng or random.Random()
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._grace_period_s: float = 90.0
        self._strike2_delay_s: float = 120.0
        self._inferred_grace_multiplier: float = 1.25
        self._jitter_ratio: float = 0.0
        self._self_correct_pose: str = "copilot"
        self._distraction_keywords: tuple[str, ...] = DEFAULT_DISTRACTION_KEYWORDS
        self._distraction_processes: tuple[str, ...] = DEFAULT_DISTRACTION_PROCESSES

        self._grace_handle: asyncio.TimerHandle | None = None
        self._strike2_handle: asyncio.TimerHandle | None = None
        self._in_distraction: bool = False
        self._strike1_sent: bool = False
        self._strike2_sent: bool = False
        self._current_tag: str = "distraction"
        self._current_label: str = ""
        self._unclear_asked_session: bool = False

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        cfg = ctx.config
        self._grace_period_s = max(0.05, float(cfg.get("grace_period_s", 90.0)))
        self._strike2_delay_s = max(0.05, float(cfg.get("strike2_delay_s", 120.0)))
        auto_focus_cfg = ctx.global_config.get("rules", {}).get("auto_focus", {})
        self._inferred_grace_multiplier = max(
            1.0,
            float(cfg.get("inferred_grace_multiplier", auto_focus_cfg.get("grace_multiplier", 1.25))),
        )
        if "jitter_ratio" in cfg:
            self._jitter_ratio = max(0.0, min(0.5, float(cfg["jitter_ratio"])))
        else:
            self._jitter_ratio = 0.20 if self._grace_period_s >= 1.0 else 0.0
        self._self_correct_pose = str(cfg.get("self_correct_pose", "copilot"))

        raw_kw = cfg.get("distraction_keywords", DEFAULT_DISTRACTION_KEYWORDS)
        self._distraction_keywords = tuple(str(k).strip().lower() for k in raw_kw if str(k).strip())
        raw_proc = cfg.get("distraction_processes", DEFAULT_DISTRACTION_PROCESSES)
        self._distraction_processes = tuple(str(p).strip().lower() for p in raw_proc if str(p).strip())

    async def stop(self) -> None:
        self._cancel_timers()
        self._reset_tracking()
        self._unclear_asked_session = False

    def _cancel_timers(self) -> None:
        if self._grace_handle is not None:
            self._grace_handle.cancel()
            self._grace_handle = None
        if self._strike2_handle is not None:
            self._strike2_handle.cancel()
            self._strike2_handle = None

    def _reset_tracking(self) -> None:
        self._in_distraction = False
        self._strike1_sent = False
        self._strike2_sent = False
        self._current_tag = "distraction"
        self._current_label = ""

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        state = self._state()

        if event.topic in ("state.contract.cleared", "sense.fullscreen.entered"):
            self._cancel_timers()
            self._reset_tracking()
            if event.topic == "state.contract.cleared":
                self._unclear_asked_session = False
            return

        if event.topic == "state.work_override.set":
            if state is not None and (
                state.active_work_override() == "break" or state.work_assessment.label == "stuck"
            ):
                self._cancel_timers()
                self._reset_tracking()
            return

        if event.topic == "state.contract.set":
            self._cancel_timers()
            self._reset_tracking()
            self._unclear_asked_session = False
            if (
                state is not None
                and state.active_contract is not None
                and not state.fullscreen_active
                and state.current_window is not None
            ):
                self._evaluate_window(
                    state.current_window.process,
                    state.current_window.title,
                    state,
                )
            return

        if event.topic != "sense.window.changed":
            return

        if state is None or state.active_contract is None or state.fullscreen_active:
            self._cancel_timers()
            self._reset_tracking()
            return

        process = str(event.payload.get("process", ""))
        title = str(event.payload.get("title", ""))
        self._evaluate_window(process, title, state)

    def _evaluate_window(self, process: str, title: str, state: CompanionState) -> None:
        if self._ctx is None or state.active_contract is None or state.fullscreen_active:
            return
        is_distraction, tag, label = classify_window(
            process,
            title,
            state.active_contract,
            distraction_keywords=self._distraction_keywords,
            distraction_processes=self._distraction_processes,
        )

        if is_distraction:
            # Update current distraction target without resetting active grace/strike2 timers.
            self._current_tag = tag
            self._current_label = label or process or tag
            if self._in_distraction:
                return
            self._in_distraction = True
            if state.is_in_cooldown() or state.active_work_override() == "break":
                return
            if self._grace_handle is None and not self._strike1_sent:
                loop = self._loop or asyncio.get_running_loop()
                base_grace_s = self._grace_period_s
                if state.active_contract.inferred:
                    base_grace_s *= self._inferred_grace_multiplier
                grace_s = apply_jitter(base_grace_s, self._jitter_ratio, rng=self._rng)
                self._grace_handle = loop.call_later(grace_s, self._on_grace_expired)
            return

        # Returned to an on-task or neutral window.
        was_strike1 = self._strike1_sent
        was_strike2 = self._strike2_sent
        self._cancel_timers()
        self._reset_tracking()

        if state.ignored_strikes > 0 and not state.is_in_cooldown():
            state.reset_strikes()

        if was_strike1 and not was_strike2:
            pose = "grounded" if (state.snark_locked or state.frustration_active) else self._self_correct_pose
            self._ctx.bus.emit_nowait(
                Event(
                    topic="avatar.pose.set",
                    payload={"pose": pose, "reason": "self_corrected"},
                    source="distraction_drift",
                    priority=Priority.NORMAL,
                )
            )

    def _on_grace_expired(self) -> None:
        self._grace_handle = None
        if self._ctx is None or not self._in_distraction:
            return
        state = self._state()
        if state is None or state.active_contract is None or state.fullscreen_active:
            return
        if state.is_in_cooldown():
            return

        override = state.active_work_override()
        if override == "break":
            return

        work_label = state.work_assessment.label
        if work_label == "stuck":
            intent = ReactionIntent(
                rule_id="distraction_drift",
                category="stuck_escape_support",
                pose="grounded",
                mood="grounded",
                delay_seconds=0.4,
                priority=Priority.NORMAL,
                tags=(self._current_tag, "has_contract", "stuck"),
                context={"goal": state.active_contract.goal, "app": self._current_label},
                is_distraction_nudge=False,
                strike=0,
                require_breakpoint=False,
                bypass_breakpoint=True,
            )
            self._ctx.bus.emit_nowait(
                Event(
                    topic="reaction.intent",
                    payload=intent.to_payload(),
                    source="distraction_drift",
                    priority=Priority.NORMAL,
                )
            )
            return

        if work_label == "unclear" and not self._unclear_asked_session:
            self._unclear_asked_session = True
            pose = "grounded" if (state.snark_locked or state.frustration_active) else "chill"
            intent = ReactionIntent(
                rule_id="distraction_drift",
                category="stuck_or_dodging_ask",
                pose=pose,
                mood=pose,
                delay_seconds=0.6,
                priority=Priority.NORMAL,
                tags=(self._current_tag, "has_contract"),
                context={"goal": state.active_contract.goal, "app": self._current_label},
                is_distraction_nudge=False,
                strike=0,
                require_breakpoint=False,
                bypass_breakpoint=True,
            )
            self._ctx.bus.emit_nowait(
                Event(
                    topic="reaction.intent",
                    payload=intent.to_payload(),
                    source="distraction_drift",
                    priority=Priority.NORMAL,
                )
            )
            return

        self._strike1_sent = True
        tags: tuple[str, ...] = (self._current_tag, "has_contract")
        intent = ReactionIntent(
            rule_id="distraction_drift",
            category="distraction_drift_strike1",
            pose="side_eye",
            mood="side_eye",
            delay_seconds=1.2,
            priority=Priority.NORMAL,
            tags=tags,
            context={"goal": state.active_contract.goal, "app": self._current_label},
            is_distraction_nudge=True,
            strike=1,
            require_breakpoint=False,
            bypass_breakpoint=True,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="distraction_drift",
                priority=Priority.NORMAL,
            )
        )

        if self._strike2_handle is None and not self._strike2_sent:
            loop = self._loop or asyncio.get_running_loop()
            delay2_s = apply_jitter(self._strike2_delay_s, self._jitter_ratio, rng=self._rng)
            self._strike2_handle = loop.call_later(delay2_s, self._on_strike2_expired)

    def _on_strike2_expired(self) -> None:
        self._strike2_handle = None
        if self._ctx is None or not self._in_distraction:
            return
        state = self._state()
        if state is None or state.active_contract is None or state.fullscreen_active:
            return
        if state.is_in_cooldown():
            return
        if state.active_work_override() == "break" or state.work_assessment.label == "stuck":
            return

        self._strike2_sent = True
        tags: tuple[str, ...] = (self._current_tag, "has_contract")
        intent = ReactionIntent(
            rule_id="distraction_drift",
            category="distraction_drift_strike2",
            pose="exasperated",
            mood="exasperated",
            delay_seconds=1.0,
            priority=Priority.NORMAL,
            tags=tags,
            context={"goal": state.active_contract.goal, "app": self._current_label},
            allow_bypass_silence=True,
            is_distraction_nudge=True,
            strike=2,
            require_breakpoint=False,
            bypass_breakpoint=True,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="distraction_drift",
                priority=Priority.NORMAL,
            )
        )
