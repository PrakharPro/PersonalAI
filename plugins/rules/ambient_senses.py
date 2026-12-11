from __future__ import annotations

import logging
import re
from typing import Any

from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState

logger = logging.getLogger(__name__)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_short(text: Any, *, max_len: int = 120) -> str:
    cleaned = _CTRL_RE.sub(" ", str(text or "")).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


@rule(
    "ambient_senses",
    subscribes=(
        "sense.power.low_battery",
        "sense.browser.tab_count",
        "sense.system.high_load",
        "sense.external.event",
    ),
    priority=Priority.LOW,
    description="Routes ambient battery, tab hoarding, system load, and external events through InterruptionGate",
)
class AmbientSensesRule:
    """Breakpoint-gated, cooldown-protected router for Phase 5 drop-in senses."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._tab_threshold: int = 25
        self._tab_cooldown_s: float = 1800.0
        self._battery_cooldown_s: float = 1800.0
        self._load_cooldown_s: float = 900.0
        self._external_cooldown_s: float = 30.0
        self._allow_external_bubbles: bool = True

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config
        self._tab_threshold = max(1, int(cfg.get("tab_threshold", 25)))
        self._tab_cooldown_s = max(0.0, float(cfg.get("tab_cooldown_s", 1800.0)))
        self._battery_cooldown_s = max(0.0, float(cfg.get("battery_cooldown_s", 1800.0)))
        self._load_cooldown_s = max(0.0, float(cfg.get("load_cooldown_s", 900.0)))
        self._external_cooldown_s = max(0.0, float(cfg.get("external_cooldown_s", 30.0)))
        self._allow_external_bubbles = bool(cfg.get("allow_external_bubbles", True))

    async def stop(self) -> None:
        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    def _emit_intent(self, intent: ReactionIntent) -> None:
        if self._ctx is None:
            return
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="ambient_senses",
                priority=intent.priority,
            )
        )

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        state = self._state()
        if state is None or state.fullscreen_active:
            return

        topic = event.topic
        p = event.payload

        if topic == "sense.power.low_battery":
            if state.has_fact("ambient.low_battery.cooldown"):
                return
            if self._battery_cooldown_s > 0.0:
                state.set_fact("ambient.low_battery.cooldown", True, ttl_s=self._battery_cooldown_s)
            pct = p.get("battery_percent")
            pct_str = str(int(pct)) if isinstance(pct, (int, float)) else "low"
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category="low_battery",
                    pose="side_eye",
                    mood="side_eye",
                    priority=Priority.NORMAL,
                    context={"battery_percent": pct_str},
                    require_breakpoint=True,
                )
            )
            return

        if topic == "sense.browser.tab_count":
            count = int(p.get("count", 0) or 0)
            if count < self._tab_threshold:
                return
            if state.has_fact("ambient.tab_hoarding.cooldown"):
                return
            if self._tab_cooldown_s > 0.0:
                state.set_fact("ambient.tab_hoarding.cooldown", True, ttl_s=self._tab_cooldown_s)
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category="tab_hoarding",
                    pose="side_eye",
                    mood="side_eye",
                    priority=Priority.LOW,
                    context={"tab_count": count},
                    require_breakpoint=True,
                )
            )
            return

        if topic == "sense.system.high_load":
            if state.has_fact("ambient.high_load.cooldown"):
                return
            if self._load_cooldown_s > 0.0:
                state.set_fact("ambient.high_load.cooldown", True, ttl_s=self._load_cooldown_s)
            reason = str(p.get("reason", "cpu")).strip().lower()
            reason_tag = "ram" if reason == "ram" else "cpu"
            cpu_val = p.get("cpu_percent", 0)
            ram_val = p.get("ram_percent", 0)
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category="high_system_load",
                    pose="copilot",
                    mood="copilot",
                    priority=Priority.LOW,
                    tags=(reason_tag,),
                    context={
                        "cpu_percent": int(round(float(cpu_val))),
                        "ram_percent": int(round(float(ram_val))),
                    },
                    require_breakpoint=True,
                )
            )
            return

        if topic == "sense.external.event":
            if not self._allow_external_bubbles:
                return
            if state.has_fact("ambient.external_event.cooldown"):
                return
            ev_name = _clean_short(p.get("event", "external"), max_len=40)
            if not ev_name:
                return
            msg_text = _clean_short(p.get("message", ""), max_len=120)
            bubble_text = msg_text or f"External signal: {ev_name}."
            if self._external_cooldown_s > 0.0:
                state.set_fact("ambient.external_event.cooldown", True, ttl_s=self._external_cooldown_s)
            ev_low = ev_name.lower()
            pose = (
                "hype"
                if any(tok in ev_low for tok in ("done", "finish", "pass", "complete", "ready"))
                else "chill"
            )
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category="external_event",
                    pose=pose,
                    mood=pose,
                    text=bubble_text,
                    priority=Priority.LOW,
                    require_breakpoint=True,
                    preserve_text_when_grounded=False,
                )
            )
