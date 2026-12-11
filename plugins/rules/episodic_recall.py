from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from core.bus import Event, Priority
from core.episodic import EpisodicEngine
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState
from plugins.rules.brain_chat import _resolve_event_provenance
from plugins.rules.late_night import is_late_night_time
from plugins.senses._win32 import get_idle_seconds

logger = logging.getLogger(__name__)


@rule(
    "episodic_recall",
    subscribes=(
        "system.started",
        "system.stopping",
        "sense.window.changed",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "sense.fullscreen.exited",
        "state.contract.cleared",
        "user.quick_reply",
    ),
    priority=Priority.LOW,
    description="End-of-day episodic digest, next-day morning recall callback, and daily familiarity stats",
)
class EpisodicRecallRule:
    """Zero-polling orchestrator for episodic digests, next-day morning recall, and familiarity counters."""

    def __init__(
        self,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        wall_clock: Callable[[], float] = time.time,
        clock: Callable[[], float] = time.monotonic,
        idle_provider: Callable[[], float] = get_idle_seconds,
    ) -> None:
        self._now_dt_provider = now_dt_provider
        self._wall_clock = wall_clock
        self._clock = clock
        self._idle_provider = idle_provider

        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._engine: EpisodicEngine | None = None
        self._boot_or_return_ts: float = 0.0
        self._session_date: str = ""
        self._recorded_active_date: str = ""
        self._recorded_late_night_date: str = ""
        self._morning_checked_date: str = ""
        self._morning_timer: asyncio.TimerHandle | None = None
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    @property
    def engine(self) -> EpisodicEngine | None:
        return self._engine

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        self._engine = EpisodicEngine(
            ctx.config,
            now_dt_provider=self._now_dt_provider,
            wall_clock=self._wall_clock,
        )
        self._boot_or_return_ts = self._clock()
        self._session_date = self._now_dt_provider().strftime("%Y-%m-%d")
        self._recorded_active_date = ""
        self._recorded_late_night_date = ""
        self._morning_checked_date = ""
        self._cancel_morning_timer()

    async def stop(self) -> None:
        self._cancel_morning_timer()
        ctx = self._ctx
        engine = self._engine

        if (
            ctx is not None
            and engine is not None
            and ctx.memory is not None
            and ctx.brain is not None
            and engine.config.enabled
        ):
            try:
                has_act = await asyncio.to_thread(engine.has_meaningful_activity, ctx.memory)
                if has_act:
                    await asyncio.wait_for(
                        engine.maybe_generate_daily_digest(
                            ctx.memory,
                            ctx.brain,
                            state=self._state(),
                        ),
                        timeout=engine.config.llm_timeout_s + 0.5,
                    )
            except Exception:
                logger.debug("Graceful shutdown episodic digest skipped/failed", exc_info=True)

        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)
            self._pending_tasks.clear()

        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    def _cancel_morning_timer(self) -> None:
        if self._morning_timer is not None:
            self._morning_timer.cancel()
            self._morning_timer = None

    def _spawn_tracked(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        loop = self._loop or asyncio.get_running_loop()
        task = loop.create_task(coro, name=name)
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        bus = self._ctx.bus if self._ctx is not None else None
        if bus is not None and hasattr(bus, "track_task"):
            bus.track_task(task)
        return task

    def _record_daily_familiarity(self, *, now_dt: datetime, state: CompanionState | None) -> None:
        ctx = self._ctx
        if ctx is None or ctx.memory is None:
            return
        memory = ctx.memory
        today_str = now_dt.strftime("%Y-%m-%d")

        need_active = self._recorded_active_date != today_str
        late_cfg = ctx.global_config.get("rules", {}).get("late_night", {})
        is_late = (state is not None and state.has_fact("late_night.pose_applied")) or is_late_night_time(
            now_dt,
            bedtime_hour=int(late_cfg.get("bedtime_hour", 1)),
            bedtime_minute=int(late_cfg.get("bedtime_minute", 0)),
            morning_cutoff_hour=int(late_cfg.get("morning_cutoff_hour", 5)),
        )
        need_late = is_late and self._recorded_late_night_date != today_str
        if not need_active and not need_late:
            return

        if need_active:
            self._recorded_active_date = today_str
        if need_late:
            self._recorded_late_night_date = today_str

        async def _persist() -> None:
            try:
                if need_late and hasattr(memory, "record_late_night_shared"):
                    await asyncio.to_thread(memory.record_late_night_shared, today_str)
                elif need_active and hasattr(memory, "record_active_day"):
                    await asyncio.to_thread(memory.record_active_day, today_str)
            except Exception:
                logger.debug("Failed recording daily familiarity stats", exc_info=True)

        self._spawn_tracked(_persist(), name="episodic_recall:familiarity")

    async def _arm_morning_timer_if_pending(self) -> None:
        ctx = self._ctx
        engine = self._engine
        if ctx is None or engine is None or ctx.memory is None or not engine.config.enabled:
            return
        today_str = self._now_dt_provider().strftime("%Y-%m-%d")
        pending = await asyncio.to_thread(
            engine.find_pending_morning_note,
            ctx.memory,
            today_str=today_str,
        )
        if pending is None or self._ctx is None:
            return

        elapsed = max(0.0, self._clock() - self._boot_or_return_ts)
        remaining = max(0.0, engine.config.morning_settle_seconds - elapsed)
        if remaining <= 0.0:
            await self._maybe_emit_morning_callback()
            return
        if self._morning_timer is None:
            loop = self._loop or asyncio.get_running_loop()
            self._morning_timer = loop.call_later(remaining, self._on_morning_timer_fired)

    def _on_morning_timer_fired(self) -> None:
        self._morning_timer = None
        if self._ctx is None:
            return
        self._spawn_tracked(self._maybe_emit_morning_callback(), name="episodic_recall:morning_timer")

    async def _maybe_emit_morning_callback(self) -> None:
        ctx = self._ctx
        engine = self._engine
        if ctx is None or engine is None or ctx.memory is None or not engine.config.enabled:
            return

        today_str = self._now_dt_provider().strftime("%Y-%m-%d")
        if self._morning_checked_date == today_str:
            return

        elapsed = self._clock() - self._boot_or_return_ts
        if elapsed < engine.config.morning_settle_seconds:
            return

        state = self._state()
        if state is not None and (state.fullscreen_active or state.is_in_cooldown()):
            return

        try:
            idle_s = float(self._idle_provider())
        except Exception:
            idle_s = 0.0
        if idle_s >= engine.config.away_idle_cap_s:
            return

        res = await engine.build_and_consume_morning_callback(
            ctx.memory,
            ctx.brain,
            state=state,
        )
        if res is None or self._ctx is None:
            return

        self._morning_checked_date = today_str
        self._cancel_morning_timer()
        text, pose, _rec = res
        state_after = self._state()
        if state_after is not None and state_after.fullscreen_active:
            return

        intent = ReactionIntent(
            rule_id="episodic_recall",
            category="morning_recall",
            pose=pose,
            mood=pose,
            text=text,
            delay_seconds=0.5,
            priority=Priority.NORMAL,
            allow_bypass_silence=True,
            require_breakpoint=True,
            allow_silent_glance=False,
            preserve_text_when_grounded=True,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="episodic_recall",
                priority=Priority.NORMAL,
            )
        )

    async def _run_digest(self) -> None:
        ctx = self._ctx
        engine = self._engine
        if ctx is None or engine is None or ctx.memory is None or not engine.config.enabled:
            return
        try:
            await engine.maybe_generate_daily_digest(
                ctx.memory,
                ctx.brain,
                state=self._state(),
            )
        except Exception:
            logger.debug("Episodic digest run failed", exc_info=True)

    async def on_event(self, event: Event) -> None:
        if self._ctx is None or self._engine is None or self._ctx.memory is None:
            return
        if not self._engine.config.enabled:
            return

        topic = event.topic
        state = self._state()
        now_dt = self._now_dt_provider()
        today_str = now_dt.strftime("%Y-%m-%d")

        if topic in ("sense.window.changed", "sense.idle.resumed") and today_str != self._session_date:
            self._session_date = today_str
            self._boot_or_return_ts = self._clock()
            self._cancel_morning_timer()
            self._spawn_tracked(
                self._arm_morning_timer_if_pending(),
                name="episodic_recall:rollover_arm",
            )

        if topic == "system.started":
            self._boot_or_return_ts = self._clock()
            self._session_date = today_str
            self._engine.record_activity()
            self._record_daily_familiarity(now_dt=now_dt, state=state)
            self._spawn_tracked(self._arm_morning_timer_if_pending(), name="episodic_recall:boot_arm")
            return

        if topic == "system.stopping":
            await self._run_digest()
            return

        if topic == "sense.idle.threshold":
            idle_s = float(
                event.payload.get("idle_seconds", event.payload.get("threshold_seconds", 0.0)) or 0.0
            )
            self._engine.record_idle_threshold(idle_s)
            if idle_s >= self._engine.config.digest_idle_seconds:
                self._spawn_tracked(self._run_digest(), name="episodic_recall:idle_digest")
            return

        if topic == "sense.idle.resumed":
            self._engine.record_idle_resumed()
            self._record_daily_familiarity(now_dt=now_dt, state=state)
            if (self._clock() - self._boot_or_return_ts) >= self._engine.config.morning_settle_seconds:
                self._spawn_tracked(
                    self._maybe_emit_morning_callback(),
                    name="episodic_recall:idle_morning",
                )
            return

        if topic in ("sense.window.changed", "sense.fullscreen.exited"):
            self._engine.record_activity()
            self._record_daily_familiarity(now_dt=now_dt, state=state)
            if (self._clock() - self._boot_or_return_ts) >= self._engine.config.morning_settle_seconds:
                self._spawn_tracked(
                    self._maybe_emit_morning_callback(),
                    name="episodic_recall:active_morning",
                )
            return

        if topic == "state.contract.cleared":
            self._engine.record_focus_session()
            self._engine.record_activity()
            self._record_daily_familiarity(now_dt=now_dt, state=state)
            return

        if topic == "user.quick_reply":
            if _resolve_event_provenance(event) == "user_explicit":
                self._engine.record_trusted_chat(str(event.payload.get("text", "")))
                self._engine.record_activity()
                self._record_daily_familiarity(now_dt=now_dt, state=state)
