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
    _get_activity_log_trusted,
    _get_v2_tier,
    _is_grounded_locked,
    _make_brain_context,
    resolve_open_loop,
    select_next_open_loop_to_surface,
)
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.memory import fetch_unprompted_self_log
from core.offpeak import is_deepseek_offpeak
from core.state import CompanionState
from plugins.rules.brain_chat import _resolve_event_provenance
from plugins.rules.late_night import is_late_night_time
from plugins.senses._win32 import get_idle_seconds
from ui.protocol import is_valid_pose

logger = logging.getLogger(__name__)

_MEANINGFUL_SELF_CHECK_TYPES: frozenset[str] = frozenset(
    {
        "tutor_help",
        "vision_help",
        "memory_add",
        "memory_forget",
        "memory_clear_category",
        "memory_supersede",
        "memory_restore",
        "contract_cancel",
        "contract_auto_set",
        "contract_set",
    }
)


def _inspect_local_self_check_candidates(
    memory: Any,
    *,
    now_wall: float,
) -> tuple[bool, tuple[str, ...]]:
    """Inspect 24h trusted activity log & focus sessions locally (0 tokens) before any LLM call."""
    if memory is None:
        return False, ()
    meaningful = False
    try:
        recent_acts = _get_activity_log_trusted(memory, since_hours=24, limit=15, now=now_wall)
        if any(
            str(row.get("action_type", "")).strip().lower() in _MEANINGFUL_SELF_CHECK_TYPES
            for row in recent_acts
        ):
            meaningful = True
    except Exception:
        logger.debug("Local self-check activity_log inspection failed", exc_info=True)

    if not meaningful and hasattr(memory, "list_focus_sessions"):
        try:
            cutoff = now_wall - 86400.0
            sessions = memory.list_focus_sessions(days=1, limit=10, now=now_wall)
            for sess in sessions:
                if getattr(sess, "source_trust", "system_observed") == "external_untrusted":
                    continue
                ref_ts = float(sess.ended_at if sess.ended_at is not None else sess.started_at)
                if ref_ts < cutoff:
                    continue
                if sess.status == "cancelled" or sess.ended_at is None:
                    meaningful = True
                    break
        except Exception:
            logger.debug("Local self-check focus_sessions inspection failed", exc_info=True)

    if not meaningful:
        return False, ()

    log_lines = fetch_unprompted_self_log(
        memory,
        hours=48.0,
        activity_limit=10,
        session_limit=5,
        now=now_wall,
    )
    if not log_lines:
        return False, ()
    return True, log_lines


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
    description="Sleep-time episodic diary consolidation, open_loops morning recall, and genuine engagement tracking",
)
class EpisodicRecallRule:
    """Zero-polling orchestrator for sleep-time diary consolidation, morning recall, and engagement stats."""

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
        self._self_check_timer: asyncio.TimerHandle | None = None
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._self_check_away_seconds: float = 1800.0
        self._self_check_cooldown_seconds: float = 14400.0
        self._self_check_armed: bool = False
        self._last_self_check_wall_ts: float = 0.0
        self._self_check_lock: asyncio.Lock = asyncio.Lock()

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
        self._self_check_away_seconds = max(60.0, float(ctx.config.get("self_check_away_seconds", 1800.0)))
        self._self_check_cooldown_seconds = max(0.0, float(ctx.config.get("self_check_cooldown_seconds", 14400.0)))
        self._self_check_armed = False
        self._last_self_check_wall_ts = 0.0
        self._self_check_lock = asyncio.Lock()
        self._cancel_morning_timer()
        self._cancel_self_check_timer()

    async def stop(self) -> None:
        self._cancel_morning_timer()
        self._cancel_self_check_timer()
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

    def _cancel_self_check_timer(self) -> None:
        if self._self_check_timer is not None:
            self._self_check_timer.cancel()
            self._self_check_timer = None

    def _arm_boot_self_check_timer(self) -> None:
        self._cancel_self_check_timer()
        if self._engine is None:
            return
        delay_s = max(0.0, float(self._engine.config.morning_settle_seconds))
        loop = self._loop or asyncio.get_running_loop()

        def _fire() -> None:
            self._self_check_timer = None
            state = self._state()
            if self._ctx is None or not self._self_check_armed:
                return
            if state is not None and state.fullscreen_active:
                return
            self._spawn_tracked(
                self._maybe_run_unprompted_self_check(),
                name="episodic_recall:boot_self_check",
            )

        self._self_check_timer = loop.call_later(delay_s, _fire)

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
        ctx = self._ctx
        late_cfg = ctx.global_config.get("rules", {}).get("late_night", {}) if ctx is not None else {}
        return (state is not None and state.has_fact("late_night.pose_applied")) or is_late_night_time(
            now_dt,
            bedtime_hour=int(late_cfg.get("bedtime_hour", 1)),
            bedtime_minute=int(late_cfg.get("bedtime_minute", 0)),
            morning_cutoff_hour=int(late_cfg.get("morning_cutoff_hour", 5)),
        )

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
        if engine.find_pending_morning_note(memory, today_str=today_str) is not None:
            return True
        if memory.get_meta("last_morning_callback_date") == today_str:
            return False
        if _get_v2_tier(memory) in ("settled", "old_roommate"):
            return select_next_open_loop_to_surface(memory, now_wall=now_wall) is not None
        return False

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
        if state is not None and (state.fullscreen_active or state.is_in_cooldown()):
            return

        try:
            idle_s = float(self._idle_provider())
        except Exception:
            idle_s = 0.0
        if idle_s >= engine.config.away_idle_cap_s:
            return

        res: tuple[str, str, Any] | None = await engine.build_and_consume_morning_callback(
            ctx.memory,
            ctx.brain,
            state=state,
        )
        if res is None and self._ctx is not None:
            res = await engine.build_and_consume_open_loop_callback(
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
        if _is_grounded_locked(state_after):
            pose = "grounded"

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

    async def _maybe_run_unprompted_self_check(self) -> None:
        async with self._self_check_lock:
            ctx = self._ctx
            engine = self._engine
            if (
                not self._self_check_armed
                or ctx is None
                or engine is None
                or ctx.memory is None
                or not engine.config.enabled
            ):
                return

            state = self._state()
            if state is not None and (state.fullscreen_active or state.is_in_cooldown()):
                return

            today_str = self._now_dt_provider().strftime("%Y-%m-%d")
            now_wall = float(self._wall_clock())
            memory = ctx.memory

            def _check_gates_and_log() -> tuple[str, tuple[str, ...]]:
                if self._morning_checked_date == today_str:
                    return "morning_fired", ()
                if memory.get_meta("last_morning_callback_date") == today_str:
                    return "morning_fired", ()
                if self._has_pending_morning_candidate(memory, today_str=today_str, now_wall=now_wall):
                    return "morning_pending", ()

                last_ts = self._last_self_check_wall_ts
                raw_meta_ts = memory.get_meta("last_self_check_ts")
                if raw_meta_ts:
                    try:
                        last_ts = max(last_ts, float(raw_meta_ts))
                    except (TypeError, ValueError):
                        pass
                if last_ts > 0.0 and (now_wall - last_ts) < self._self_check_cooldown_seconds:
                    return "cooldown", ()

                meaningful, lines = _inspect_local_self_check_candidates(memory, now_wall=now_wall)
                if not meaningful:
                    return "empty", ()
                return "ok", lines

            gate_status, log_lines = await asyncio.to_thread(_check_gates_and_log)
            if gate_status != "ok" or self._ctx is None:
                self._self_check_armed = False
                return

            self._self_check_armed = False
            brain = ctx.brain
            if brain is None:
                return
            can_ok, _reason = brain.can_attempt_autonomous_quip(
                state_privacy_mode=bool(state and state.privacy_mode),
                memory=memory,
            )
            if not can_ok:
                return

            grounded_locked = _is_grounded_locked(state)
            auto_grounded = bool(
                state.is_auto_grounded()
                if (state is not None and hasattr(state, "is_auto_grounded"))
                else getattr(state, "auto_grounded", False)
            )
            fam_line = ""
            try:
                fam_line = await asyncio.to_thread(lambda: memory.get_companion_stats().to_context_line())
            except Exception:
                fam_line = ""

            cur_win = state.current_window if state is not None else None
            active_contract = state.active_contract if state is not None else None
            brain_ctx = _make_brain_context(
                local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                active_window_process=cur_win.process if cur_win is not None else "",
                active_window_title=cur_win.title if cur_win is not None else "",
                contract_goal=active_contract.goal if active_contract is not None else None,
                snark_locked=bool(state and state.snark_locked),
                frustration_active=bool(state and state.frustration_active),
                auto_grounded=auto_grounded,
                privacy_mode=bool(state and state.privacy_mode),
                contract_keywords=active_contract.target_keywords if active_contract is not None else (),
                actions_allowed=False,
                familiarity_summary=fam_line,
                unprompted_self_log=log_lines,
                lookup_allowed=False,
                personality=str(getattr(state, "personality", "normal") or "normal") if state is not None else "normal",
                active_outfit=str(getattr(state, "outfit", "casual") or "casual") if state is not None else "casual",
                persona_settings=getattr(state, "persona_settings", None) if state is not None else None,
            )
            prompt = (
                "Unprompted self-check after boot or return. "
                "Using ONLY the verified entries in [UNPROMPTED SELF LOG], offer 1 brief in-character follow-up "
                "matching your active Persona & Outfit (<= 140 chars) on a recent unfinished/cancelled focus session, "
                "debugging help, or memory update. "
                "NEVER invent events not listed in [UNPROMPTED SELF LOG]. "
                "Set \"memory_candidate\": null, \"actions\": [], and \"lookup\": null."
            )
            resp = await brain.generate_autonomous_quip(
                prompt,
                context=brain_ctx,
                memory=memory,
                timeout_s=engine.config.llm_timeout_s,
            )
            if resp is None or not str(resp.bubble).strip() or self._ctx is None:
                return

            state_after = self._state()
            if state_after is not None and state_after.fullscreen_active:
                return
            grounded_after = _is_grounded_locked(state_after)

            self._last_self_check_wall_ts = now_wall
            clean_bubble = " ".join(str(resp.bubble).split())
            if len(clean_bubble) > 180:
                clean_bubble = clean_bubble[:177].rstrip() + "..."
            pose = "grounded" if grounded_after else (resp.mood if is_valid_pose(resp.mood) else "chill")

            def _record_check() -> None:
                memory.set_meta("last_self_check_ts", str(now_wall))
                if hasattr(memory, "log_activity"):
                    snip = clean_bubble[:137].rstrip() + "..." if len(clean_bubble) > 140 else clean_bubble
                    memory.log_activity(
                        "autonomous_quip",
                        f"Unprompted self-check: {snip}",
                        trigger_source="proactive_rule",
                        now=now_wall,
                    )

            try:
                await asyncio.to_thread(_record_check)
            except Exception:
                logger.debug("Failed persisting unprompted self-check metadata", exc_info=True)

            intent = ReactionIntent(
                rule_id="episodic_recall",
                category="self_log_followup",
                pose=pose,
                mood=pose,
                text=clean_bubble,
                delay_seconds=0.5,
                priority=Priority.LOW,
                require_breakpoint=True,
                allow_silent_glance=False,
                preserve_text_when_grounded=True,
            )
            self._ctx.bus.emit_nowait(
                Event(
                    topic="reaction.intent",
                    payload=intent.to_payload(),
                    source="episodic_recall",
                    priority=Priority.LOW,
                )
            )

    async def _run_digest(self, *, idle_seconds: float | None = None) -> Any:
        ctx = self._ctx
        engine = self._engine
        if ctx is None or engine is None or ctx.memory is None or not engine.config.enabled:
            return None
        try:
            now_utc = engine._resolve_now_utc()
            if (
                hasattr(ctx.memory, "upsert_episodic_diary")
                and hasattr(ctx.brain, "call_deepseek_json")
                and is_deepseek_offpeak(now_utc, holidays=engine.config.offpeak_holidays)
            ):
                return await engine.maybe_consolidate_sleep_time_diary(
                    ctx.memory,
                    ctx.brain,
                    state=self._state(),
                    now_utc=now_utc,
                    create_legacy_followup=True,
                    idle_seconds=idle_seconds,
                )
            else:
                return await engine.maybe_generate_daily_digest(
                    ctx.memory,
                    ctx.brain,
                    state=self._state(),
                )
        except Exception:
            logger.debug("Episodic diary/digest run failed", exc_info=True)
            return None

    async def _run_idle_tasks(self, idle_s: float) -> None:
        ctx = self._ctx
        engine = self._engine
        if ctx is None or engine is None or ctx.memory is None or not engine.config.enabled:
            return
        digest_ran: Any = None
        if idle_s >= engine.config.digest_idle_seconds:
            digest_ran = await self._run_digest(idle_seconds=idle_s)
        if digest_ran is None and idle_s >= 900.0 and hasattr(engine, "maybe_run_zeigarnik_rumination"):
            try:
                now_utc = engine._resolve_now_utc()
                await engine.maybe_run_zeigarnik_rumination(
                    ctx.memory,
                    ctx.brain,
                    state=self._state(),
                    idle_seconds=idle_s,
                    now_utc=now_utc,
                )
            except Exception:
                logger.debug("Idle Zeigarnik rumination failed", exc_info=True)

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
            # Zero passive uptime inflation: do NOT increment days_active or daily_engagement on boot.
            self._self_check_armed = True
            self._spawn_tracked(self._arm_morning_timer_if_pending(), name="episodic_recall:boot_arm")
            if state is None or not state.fullscreen_active:
                self._arm_boot_self_check_timer()
            return

        if topic == "system.stopping":
            await self._run_digest()
            return

        if topic == "sense.idle.threshold":
            idle_s = float(
                event.payload.get("idle_seconds", event.payload.get("threshold_seconds", 0.0)) or 0.0
            )
            self._engine.record_idle_threshold(idle_s)
            if idle_s >= 900.0 or idle_s >= self._engine.config.digest_idle_seconds:
                self._spawn_tracked(self._run_idle_tasks(idle_s), name="episodic_recall:idle_tasks")
            return

        if topic == "sense.idle.resumed":
            self._engine.record_idle_resumed()
            away_s = max(
                float(event.payload.get("was_idle_seconds", 0.0) or 0.0),
                float(event.payload.get("reached_threshold", 0.0) or 0.0),
            )
            if away_s >= self._self_check_away_seconds:
                self._self_check_armed = True
                if state is None or not state.fullscreen_active:
                    self._spawn_tracked(
                        self._maybe_run_unprompted_self_check(),
                        name="episodic_recall:idle_self_check",
                    )
            if (self._clock() - self._boot_or_return_ts) >= self._engine.config.morning_settle_seconds:
                self._spawn_tracked(
                    self._maybe_emit_morning_callback(),
                    name="episodic_recall:idle_morning",
                )
            return

        if topic in ("sense.window.changed", "sense.fullscreen.exited"):
            self._engine.record_activity()
            if self._self_check_armed and (state is None or not state.fullscreen_active):
                self._spawn_tracked(
                    self._maybe_run_unprompted_self_check(),
                    name="episodic_recall:breakpoint_self_check",
                )
            if (self._clock() - self._boot_or_return_ts) >= self._engine.config.morning_settle_seconds:
                self._spawn_tracked(
                    self._maybe_emit_morning_callback(),
                    name="episodic_recall:active_morning",
                )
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
                        for lp in memory.list_open_loops(statuses=("open", "surfaced"), limit=20):
                            lp_topic = " ".join(str(lp.get("topic", "")).split()).casefold()
                            if lp_topic and (lp_topic == goal_norm or lp_topic in goal_norm or goal_norm in lp_topic):
                                resolve_open_loop(memory, int(lp["id"]), status="resolved", now=now_wall)

                self._spawn_tracked(
                    asyncio.to_thread(_record_focus_engagement),
                    name="episodic_recall:focus_engagement",
                )
            return

        if topic == "user.quick_reply":
            if _resolve_event_provenance(event) == "user_explicit":
                self._engine.record_trusted_chat(str(event.payload.get("text", "")))
                self._engine.record_activity()
                self._record_daily_familiarity(now_dt=now_dt, state=state)
