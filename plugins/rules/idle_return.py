from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def classify_away_tier(
    away_seconds: float,
    *,
    min_idle_seconds: float = 300.0,
    long_idle_seconds: float = 900.0,
    long_away_seconds: float = 1800.0,
    new_day_seconds: float = 21600.0,
) -> tuple[str, list[str]] | None:
    """Map away duration in seconds to (dialogue_category, tier_tags) or None."""
    if away_seconds < min_idle_seconds:
        return None
    if away_seconds >= new_day_seconds:
        return "new_day_return", ["new_day", "long_away"]
    if away_seconds >= long_away_seconds:
        return "idle_return", ["long_away", "long_idle"]
    tags = ["short_away"]
    if away_seconds >= long_idle_seconds:
        tags.append("long_idle")
    return "idle_return", tags


@rule(
    "idle_return",
    subscribes=("sense.idle.resumed", "sense.window.changed", "system.started", "system.stopping"),
    priority=Priority.LOW,
    description="Reacts to short/long breaks and overnight/new-day returns with persisted activity time",
)
class IdleReturnRule:
    """Tracks last_active_ts and emits tiered short_away / long_away / new_day reactions."""

    def __init__(self, *, wall_clock: Callable[[], float] = time.time) -> None:
        self._wall_clock = wall_clock
        self._ctx: PluginContext | None = None
        self._min_idle_seconds: float = 300.0
        self._long_idle_seconds: float = 900.0
        self._long_away_seconds: float = 1800.0
        self._new_day_seconds: float = 21600.0
        self._persist_interval_s: float = 60.0
        self._state_path: Path | None = None
        self._last_active_ts: float | None = None
        self._last_persisted_ts: float = 0.0

    def _resolve_state_path(self, raw_path: Any) -> Path | None:
        clean = str(raw_path or "").strip()
        if not clean:
            return None
        p = Path(clean)
        return p if p.is_absolute() else (PROJECT_ROOT / p)

    def _load_persisted_ts(self) -> float | None:
        if self._state_path is None or not self._state_path.is_file():
            return None
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            ts = data.get("last_active_ts")
            return float(ts) if isinstance(ts, (int, float)) and ts > 0 else None
        except Exception:
            return None

    def _save_persisted_ts(self, ts: float) -> None:
        if self._state_path is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(
                json.dumps({"last_active_ts": float(ts)}, indent=2),
                encoding="utf-8",
            )
            self._last_persisted_ts = ts
        except Exception:
            logger.debug("Failed persisting idle_return state", exc_info=True)

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config
        self._min_idle_seconds = max(1.0, float(cfg.get("min_idle_seconds", 300.0)))
        self._long_idle_seconds = max(
            self._min_idle_seconds,
            float(cfg.get("long_idle_seconds", 900.0)),
        )
        self._long_away_seconds = max(
            self._long_idle_seconds,
            float(cfg.get("long_away_seconds", 1800.0)),
        )
        self._new_day_seconds = max(
            self._long_away_seconds,
            float(cfg.get("new_day_seconds", 21600.0)),
        )
        self._persist_interval_s = max(5.0, float(cfg.get("persist_interval_s", 60.0)))
        self._state_path = self._resolve_state_path(cfg.get("state_path", ""))
        self._last_active_ts = self._load_persisted_ts()
        self._last_persisted_ts = self._last_active_ts or 0.0

    async def stop(self) -> None:
        if self._last_active_ts is not None:
            self._save_persisted_ts(self._last_active_ts)
        self._ctx = None

    def _emit_return_intent(
        self,
        *,
        category: str,
        tags: list[str],
        away_seconds: float,
    ) -> None:
        if self._ctx is None:
            return
        state = self._ctx.state if isinstance(self._ctx.state, CompanionState) else None
        full_tags = list(tags)
        if state is not None and state.active_contract is not None:
            full_tags.append("has_contract")
        if state is not None and state.has_fact("late_night.pose_applied"):
            full_tags.append("late_night")

        pose = "copilot" if (state is not None and state.active_contract is not None) else "chill"
        intent = ReactionIntent(
            rule_id="idle_return",
            category=category,
            pose=pose,
            mood=pose,
            delay_seconds=0.6,
            priority=Priority.LOW,
            tags=tuple(dict.fromkeys(full_tags)),
            context={
                "goal": state.active_contract.goal if (state and state.active_contract) else "",
                "idle_seconds": int(round(away_seconds)),
                "minutes": max(1, int(round(away_seconds / 60.0))),
            },
            require_breakpoint=True,
            allow_silent_glance=(category == "idle_return" and "short_away" in full_tags),
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="idle_return",
                priority=Priority.LOW,
            )
        )

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return

        now_wall = self._wall_clock()
        topic = event.topic

        if topic == "system.started":
            prev_ts = self._last_active_ts
            self._last_active_ts = now_wall
            self._save_persisted_ts(now_wall)
            if prev_ts is not None:
                away = max(0.0, now_wall - prev_ts)
                if away >= self._new_day_seconds:
                    self._emit_return_intent(
                        category="new_day_return",
                        tags=["new_day", "long_away"],
                        away_seconds=away,
                    )
            return

        if topic == "system.stopping":
            self._last_active_ts = now_wall
            self._save_persisted_ts(now_wall)
            return

        if topic == "sense.window.changed":
            self._last_active_ts = now_wall
            if (now_wall - self._last_persisted_ts) >= self._persist_interval_s:
                self._save_persisted_ts(now_wall)
            return

        if topic != "sense.idle.resumed":
            return

        was_idle = float(event.payload.get("was_idle_seconds", 0.0) or 0.0)
        reached = float(event.payload.get("reached_threshold", 0.0) or 0.0)
        wall_away = (
            max(0.0, now_wall - self._last_active_ts)
            if self._last_active_ts is not None
            else 0.0
        )
        effective_away = max(was_idle, reached, wall_away)

        self._last_active_ts = now_wall
        self._save_persisted_ts(now_wall)

        classified = classify_away_tier(
            effective_away,
            min_idle_seconds=self._min_idle_seconds,
            long_idle_seconds=self._long_idle_seconds,
            long_away_seconds=self._long_away_seconds,
            new_day_seconds=self._new_day_seconds,
        )
        if classified is None:
            return
        category, tags = classified
        self._emit_return_intent(category=category, tags=tags, away_seconds=effective_away)
