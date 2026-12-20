from __future__ import annotations

import re
from typing import Any

from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_short(text: Any, *, max_len: int = 120) -> str:
    cleaned = _CTRL_RE.sub(" ", str(text or "")).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


@rule(
    "ambient_senses",
    subscribes=(
        "sense.external.event",
        "sense.avatar.poked",
        "sense.avatar.touched",
        "sense.avatar.moved",
    ),
    priority=Priority.LOW,
    description="Routes direct user sprite touch/poke/drag interactions and explicit external webhook signals",
)
class AmbientSensesRule:
    """Zero-nag router for direct user avatar interactions and explicit external events."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._external_cooldown_s: float = 30.0
        self._poke_cooldown_s: float = 2.5
        self._touch_cooldown_s: float = 2.0
        self._move_cooldown_s: float = 8.0
        self._allow_external_bubbles: bool = True

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config
        self._external_cooldown_s = max(0.0, float(cfg.get("external_cooldown_s", 30.0)))
        self._poke_cooldown_s = max(0.0, float(cfg.get("poke_cooldown_s", 2.5)))
        self._touch_cooldown_s = max(0.0, float(cfg.get("touch_cooldown_s", 2.0)))
        self._move_cooldown_s = max(0.0, float(cfg.get("move_cooldown_s", 8.0)))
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

        if topic == "sense.external.event":
            if not self._allow_external_bubbles or state.has_fact("ambient.external_event.cooldown"):
                return
            ev_name = _clean_short(p.get("event", "external"), max_len=40)
            if not ev_name:
                return
            msg_text = _clean_short(p.get("message", ""), max_len=140)
            bubble_text = msg_text or f"Signal: {ev_name}."
            if self._external_cooldown_s > 0.0:
                state.set_fact("ambient.external_event.cooldown", True, ttl_s=self._external_cooldown_s)
            ev_low = ev_name.lower()
            pose = "hype" if any(tok in ev_low for tok in ("done", "finish", "pass", "complete", "ready")) else "chill"
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category="external_event",
                    pose=pose,
                    mood=pose,
                    text=bubble_text,
                    priority=Priority.LOW,
                    require_breakpoint=True,
                )
            )
            return

        if topic == "sense.avatar.poked":
            if state.has_fact("ambient.poke.cooldown"):
                return
            if self._poke_cooldown_s > 0.0:
                state.set_fact("ambient.poke.cooldown", True, ttl_s=self._poke_cooldown_s)
            poke_count = max(1, int(p.get("poke_count", 3) or 3))
            if poke_count >= 6:
                tier_tag, pose = "poke_max", "exasperated"
            elif poke_count >= 4:
                tier_tag, pose = "poke_medium", "side_eye"
            else:
                tier_tag, pose = "poke_mild", "side_eye"
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category="poke_escalate",
                    pose=pose,
                    mood=pose,
                    priority=Priority.HIGH,
                    tags=(tier_tag,),
                    context={"poke_count": poke_count},
                    user_triggered=True,
                    require_breakpoint=False,
                )
            )
            return

        if topic == "sense.avatar.touched":
            if state.has_fact("ambient.touch.cooldown"):
                return
            if self._touch_cooldown_s > 0.0:
                state.set_fact("ambient.touch.cooldown", True, ttl_s=self._touch_cooldown_s)
            zone = str(p.get("zone", "head") or "head").strip().lower()
            gesture = str(p.get("gesture", "pat") or "pat").strip().lower()
            intensity = max(1, int(p.get("intensity", 1) or 1))
            if gesture == "tickle":
                cat, pose = "touch_tickle", "hype"
            elif gesture == "tap" or zone == "shoulder":
                cat, pose = "touch_shoulder", "chill"
            elif gesture == "bonk":
                cat, pose = "touch_bonk", "exasperated"
            elif gesture == "poke":
                cat, pose = "poke_escalate", "side_eye"
            else:
                cat, pose = "touch_pat", "grounded"
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category=cat,
                    pose=pose,
                    mood=pose,
                    priority=Priority.HIGH,
                    tags=(zone, gesture),
                    context={"zone": zone, "gesture": gesture, "intensity": intensity},
                    user_triggered=True,
                    require_breakpoint=False,
                )
            )
            return

        if topic == "sense.avatar.moved":
            if state.has_fact("ambient.move.cooldown"):
                return
            if self._move_cooldown_s > 0.0:
                state.set_fact("ambient.move.cooldown", True, ttl_s=self._move_cooldown_s)
            edge = _clean_short(p.get("edge", "here"), max_len=24) or "here"
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category="avatar_dropped",
                    pose="chill",
                    mood="chill",
                    priority=Priority.NORMAL,
                    context={"edge": edge},
                    user_triggered=True,
                    require_breakpoint=False,
                )
            )
