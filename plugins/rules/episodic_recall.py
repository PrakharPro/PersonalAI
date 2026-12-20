from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from core.bus import Event, Priority
from core.episodic import (
    EpisodicEngine,
    resolve_open_loop,
    select_next_open_loop_to_surface,
)
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState
from plugins.senses._win32 import get_idle_seconds

logger = logging.getLogger(__name__)


def _is_late_night_hour(dt: datetime, *, bedtime_hour: int = 1, morning_cutoff_hour: int = 5) -> bool:
    if bedtime_hour <= morning_cutoff_hour:
        return bedtime_hour <= dt.hour < morning_cutoff_hour
    return dt.hour >= bedtime_hour or dt.hour < morning_cutoff_hour


@rule(
    "episodic_recall",
    subscribes=(
        "system.started",
        "system.stopping",
        "sense.window.changed",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "sense.fullscreen.exited",
        "state.contract.set",
        "state.contract.cleared",
        "user.quick_reply",
    ),
    priority=Priority.LOW,
    description="Idle/boot episodic diary consolidation, open_loops morning recall, and engagement tracking",
)
class EpisodicRecallRule:
    """Zero-polling orchestrator for episodic diary consolidation and open-loop morning recall."""

    def __init__(
        self,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        wall_clock: Callable[[], float] = time.time,
        clock: Callable[[], float] = time.monotonic,
        idle_provider: Callable[[], float] = get_idle_seconds,
        now_utc_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self._now_dt_provider = now_dt_provider
        self._wall_clock = wall_clock
        self._clock = clock
        self._idle_provider = idle_provider
        self._now_utc_provider = now_utc_provider

        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._engine: EpisodicEngine | None = None
        self._boot_or_return_ts: float = 0.0
        self._session_date: str = ""
        self._recorded_active_date: str = ""
        self._recorded_late_night_date: str = ""
        self._morning_checked_date: str = ""
        self._contract_started_wall_ts: float | None = None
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
            now_utc_provider=self._now_utc_provider,
        )
        self._boot_or_return_ts = self._clock()
        self._session_date = self._now_dt_provider().strftime("%Y-%m-%d")
        self._recorded_active_date = ""
        self._recorded_late_night_date = ""
        self._morning_checked_date = ""
        self._contract_started_wall_ts = None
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
                        self._run_digest(),
                        timeout=engine.config.llm_timeout_s + 0.5,
                    )
            except Exception:
                logger.debug("Graceful shutdown episodic digest/diary skipped/failed", exc_info=True)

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

    def _is_late_night(self, *, now_dt: datetime, state: CompanionState | None) -> bool:
        return (state is not None and state.has_fact("late_night.pose_applied")) or _is_late_night_hour(now_dt)

    def _record_daily_familiarity(self, *, now_dt: datetime, state: CompanionState | None) -> None:
        ctx = self._ctx
        if ctx is None or ctx.memory is None:
            return
        memory = ctx.memory
        today_str = now_dt.strftime("%Y-%m-%d")

        need_active = self._recorded_active_date != today_str
        is_late = self._is_late_night(now_dt=now_dt, state=state)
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

    def _has_pending_morning_candidate(self, memory: Any, *, today_str: str, now_wall: float) -> bool:
        engine = self._engine
        if engine is None or memory is None:
            return False
        if hasattr(engine, "find_pending_morning_note") and engine.find_pending_morning_note(memory, today_str=today_str) is not None:
            return True
        if memory.get_meta("last_morning_callback_date") == today_str:
            return False
        return select_next_open_loop_to_surface(memory, now_wall=now_wall) is not None

    async def _arm_morning_timer_if_pending(self) -> None:
        ctx = self._ctx
        engine = self._engine
        if ctx is None or engine is None or ctx.memory is None or not engine.config.enabled:
            return
        today_str = self._now_dt_provider().strftime("%Y-%m-%d")
        now_wall = float(self._wall_clock())
        has_pending = await asyncio.to_thread(
            self._has_pending_morning_candidate,
            ctx.memory,
            today_str=today_str,
            now_wall=now_wall,
        )
        if not has_pending or self._ctx is None:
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
        if state is not None and (state.fullscreen_active or getattr(state, "dnd_mode", False) or state.is_in_cooldown()):
            return

        try:
            idle_s = float(self._idle_provider())
        except Exception:
            idle_s = 0.0
        if idle_s >= engine.config.away_idle_cap_s:
            return

        res: tuple[str, str, Any] | None = None
        if hasattr(engine, "build_and_consume_morning_callback"):
            res = await engine.build_and_consume_morning_callback(ctx.memory, ctx.brain, state=state)
        if res is None and self._ctx is not None and hasattr(engine, "build_and_consume_open_loop_callback"):
            res = await engine.build_and_consume_open_loop_callback(ctx.memory, ctx.brain, state=state)
        if res is None or self._ctx is None:
            return

        self._morning_checked_date = today_str
        self._cancel_morning_timer()
        text, pose, _rec = res
        state_after = self._state()
        if state_after is not None and state_after.fullscreen_active:
            return
        if state_after is not None and state_after.snark_locked:
            pose = "grounded"

        intent = ReactionIntent(
            rule_id="episodic_recall",
            category="morning_recall",
            pose=pose,
            mood=pose,
            text=text,
            delay_seconds=0.4,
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

    async def _run_digest(self, *, idle_seconds: float | None = None) -> Any:
        ctx = self._ctx
        engine = self._engine
        if ctx is None or engine is None or ctx.memory is None or not engine.config.enabled:
            return None
        try:
            now_utc = engine._resolve_now_utc()
            if hasattr(ctx.memory, "upsert_episodic_diary") and hasattr(engine, "maybe_consolidate_sleep_time_diary"):
                return await engine.maybe_consolidate_sleep_time_diary(
                    ctx.memory,
                    ctx.brain,
                    state=self._state(),
                    now_utc=now_utc,
                    create_legacy_followup=True,
                    idle_seconds=idle_seconds,
                )
            if hasattr(engine, "maybe_generate_daily_digest"):
                return await engine.maybe_generate_daily_digest(
                    ctx.memory,
                    ctx.brain,
                    state=self._state(),
                )
        except Exception:
            logger.debug("Episodic diary consolidation failed", exc_info=True)
        return None

    async def _run_idle_tasks(self, idle_s: float) -> None:
        ctx = self._ctx
        engine = self._engine
        if ctx is None or engine is None or ctx.memory is None or not engine.config.enabled:
            return
        if idle_s >= engine.config.digest_idle_seconds:
            await self._run_digest(idle_seconds=idle_s)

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
            self._spawn_tracked(self._arm_morning_timer_if_pending(), name="episodic_recall:rollover_arm")

        if topic == "system.started":
            self._boot_or_return_ts = self._clock()
            self._session_date = today_str
            self._engine.record_activity()
            self._spawn_tracked(self._arm_morning_timer_if_pending(), name="episodic_recall:boot_arm")
            return

        if topic == "system.stopping":
            await self._run_digest()
            return

        if topic == "sense.idle.threshold":
            idle_s = float(event.payload.get("idle_seconds", event.payload.get("threshold_seconds", 0.0)) or 0.0)
            self._engine.record_idle_threshold(idle_s)
            if idle_s >= self._engine.config.digest_idle_seconds:
                self._spawn_tracked(self._run_idle_tasks(idle_s), name="episodic_recall:idle_tasks")
            return

        if topic == "sense.idle.resumed":
            self._engine.record_idle_resumed()
            if (self._clock() - self._boot_or_return_ts) >= self._engine.config.morning_settle_seconds:
                self._spawn_tracked(self._maybe_emit_morning_callback(), name="episodic_recall:idle_morning")
            return

        if topic in ("sense.window.changed", "sense.fullscreen.exited"):
            self._engine.record_activity()
            if (self._clock() - self._boot_or_return_ts) >= self._engine.config.morning_settle_seconds:
                self._spawn_tracked(self._maybe_emit_morning_callback(), name="episodic_recall:active_morning")
            return

        if topic == "state.contract.set":
            self._contract_started_wall_ts = float(self._wall_clock())
            return

        if topic == "state.contract.cleared":
            now_wall = float(self._wall_clock())
            completed = bool(event.payload.get("completed", False))
            inferred = bool(event.payload.get("inferred", False))
            dismissed = bool(event.payload.get("dismissed", False))
            goal = str(event.payload.get("goal", "") or "").strip()

            focus_minutes = 0.0
            if event.payload.get("focus_minutes") is not None:
                try:
                    focus_minutes = float(event.payload["focus_minutes"])
                except (TypeError, ValueError):
                    focus_minutes = 0.0
            elif event.payload.get("duration_s") is not None:
                try:
                    focus_minutes = float(event.payload["duration_s"]) / 60.0
                except (TypeError, ValueError):
                    focus_minutes = 0.0
            else:
                start_epoch = (
                    float(state.contract_started_epoch)
                    if (state is not None and state.contract_started_epoch is not None)
                    else self._contract_started_wall_ts
                )
                if start_epoch is not None and now_wall >= start_epoch:
                    focus_minutes = (now_wall - start_epoch) / 60.0
            self._contract_started_wall_ts = None
            focus_minutes = max(0.0, min(720.0, focus_minutes))

            is_real_focus = completed or (not inferred and not dismissed and focus_minutes >= 1.0)
            if is_real_focus:
                self._engine.record_focus_session()
                self._engine.record_activity()
                self._record_daily_familiarity(now_dt=now_dt, state=state)
                memory = self._ctx.memory
                is_late = self._is_late_night(now_dt=now_dt, state=state)

                def _record_focus_engagement() -> None:
                    if hasattr(memory, "record_daily_engagement"):
                        memory.record_daily_engagement(
                            today_str,
                            sessions_completed_delta=1 if completed else 0,
                            focus_minutes_delta=focus_minutes,
                            late_night_shared=is_late,
                            now=now_wall,
                        )
                    if completed and goal and hasattr(memory, "list_open_loops") and hasattr(memory, "resolve_open_loop"):
                        goal_norm = " ".join(goal.split()).casefold()
                        for lp in memory.list_open_loops(statuses=("open", "surfaced"), limit=25):
                            lp_topic = " ".join(str(lp.get("topic", "")).split()).casefold()
                            if lp_topic and (lp_topic == goal_norm or lp_topic in goal_norm or goal_norm in lp_topic):
                                resolve_open_loop(memory, int(lp["id"]), status="resolved", now=now_wall)

                self._spawn_tracked(asyncio.to_thread(_record_focus_engagement), name="episodic_recall:focus_engagement")
            return

        if topic == "user.quick_reply":
            prov = str(event.payload.get("provenance") or "user_explicit").strip().lower()
            if prov == "user_explicit":
                self._engine.record_trusted_chat(str(event.payload.get("text", "")))
                self._engine.record_activity()
                self._record_daily_familiarity(now_dt=now_dt, state=state)
