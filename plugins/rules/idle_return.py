from __future__ import annotations

from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState


@rule(
    "idle_return",
    subscribes=("sense.idle.resumed",),
    priority=Priority.LOW,
    description="Reacts lightly when the user returns after a long idle stretch",
)
class IdleReturnRule:
    """Emits a light idle_return reaction intent when sense.idle.resumed >= 300s."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._min_idle_seconds: float = 300.0
        self._long_idle_seconds: float = 900.0

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._min_idle_seconds = max(1.0, float(ctx.config.get("min_idle_seconds", 300.0)))
        self._long_idle_seconds = max(
            self._min_idle_seconds,
            float(ctx.config.get("long_idle_seconds", 900.0)),
        )

    async def stop(self) -> None:
        self._ctx = None

    async def on_event(self, event: Event) -> None:
        if self._ctx is None or event.topic != "sense.idle.resumed":
            return
        was_idle = float(event.payload.get("was_idle_seconds", 0.0) or 0.0)
        reached = float(event.payload.get("reached_threshold", 0.0) or 0.0)
        effective_idle = max(was_idle, reached)
        if effective_idle < self._min_idle_seconds:
            return

        state = self._ctx.state if isinstance(self._ctx.state, CompanionState) else None
        tags: list[str] = []
        if effective_idle >= self._long_idle_seconds:
            tags.append("long_idle")
        if state is not None and state.active_contract is not None:
            tags.append("has_contract")
        if state is not None and state.has_fact("late_night.pose_applied"):
            tags.append("late_night")

        pose = "copilot" if (state is not None and state.active_contract is not None) else "chill"
        intent = ReactionIntent(
            rule_id="idle_return",
            category="idle_return",
            pose=pose,
            mood=pose,
            delay_seconds=0.6,
            priority=Priority.LOW,
            tags=tuple(tags),
            context={
                "goal": state.active_contract.goal if (state and state.active_contract) else "",
                "idle_seconds": int(round(effective_idle)),
            },
            require_breakpoint=True,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="idle_return",
                priority=Priority.LOW,
            )
        )
