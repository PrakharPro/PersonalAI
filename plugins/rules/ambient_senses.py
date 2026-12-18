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
        "sense.media.track_repeated",
        "sense.avatar.poked",
        "sense.avatar.touched",
        "sense.avatar.moved",
    ),
    priority=Priority.LOW,
    description="Routes ambient battery, tab hoarding, load, media repeat, avatar touch, and external events",
)
class AmbientSensesRule:
    """Breakpoint-gated, cooldown-protected router for ambient and physical senses."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._tab_threshold: int = 25
        self._tab_cooldown_s: float = 1800.0
        self._battery_cooldown_s: float = 1800.0
        self._load_cooldown_s: float = 900.0
        self._external_cooldown_s: float = 30.0
        self._media_repeat_cooldown_s: float = 1800.0
        self._poke_cooldown_s: float = 2.5
        self._touch_cooldown_s: float = 2.0
        self._move_cooldown_s: float = 8.0
        self._allow_external_bubbles: bool = True

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config
        self._tab_threshold = max(1, int(cfg.get("tab_threshold", 25)))
        self._tab_cooldown_s = max(0.0, float(cfg.get("tab_cooldown_s", 1800.0)))
        self._battery_cooldown_s = max(0.0, float(cfg.get("battery_cooldown_s", 1800.0)))
        self._load_cooldown_s = max(0.0, float(cfg.get("load_cooldown_s", 900.0)))
        self._external_cooldown_s = max(0.0, float(cfg.get("external_cooldown_s", 30.0)))
        self._media_repeat_cooldown_s = max(0.0, float(cfg.get("media_repeat_cooldown_s", 1800.0)))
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
                    actions=(
                        {"id": "review_tabs", "label": "Review Tabs", "prompt": "List my open browser tabs and help me clean up clutter."},
                    ),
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
                    actions=(
                        {"id": "check_load", "label": "Check Load", "prompt": "Check top CPU/RAM processes and listening ports right now."},
                    ),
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
            return

        if topic == "sense.media.track_repeated":
            if state.has_fact("ambient.media_repeat.cooldown"):
                return
            if self._media_repeat_cooldown_s > 0.0:
                state.set_fact("ambient.media_repeat.cooldown", True, ttl_s=self._media_repeat_cooldown_s)
            title = _clean_short(p.get("title", ""), max_len=60) or "that track"
            artist = _clean_short(p.get("artist", ""), max_len=40)
            play_count = max(2, int(p.get("play_count", 3) or 3))
            self._emit_intent(
                ReactionIntent(
                    rule_id="ambient_senses",
                    category="track_repeated",
                    pose="chill",
                    mood="chill",
                    priority=Priority.LOW,
                    context={"title": title, "artist": artist, "play_count": play_count},
                    require_breakpoint=True,
                    allow_silent_glance=True,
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
                tier_tag = "poke_max"
                pose = "exasperated"
            elif poke_count >= 4:
                tier_tag = "poke_medium"
                pose = "side_eye"
            else:
                tier_tag = "poke_mild"
                pose = "side_eye"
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
