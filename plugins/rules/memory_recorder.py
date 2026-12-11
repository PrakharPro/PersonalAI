from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.bus import Event, Priority
from core.loader import PluginContext, rule

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _ActiveFocusSession:
    goal: str
    started_at: float
    distraction_count: int = 0
    inferred: bool = False


def _build_session_note(
    *,
    goal: str,
    started_at: float,
    ended_at: float,
    status: str,
    distraction_count: int,
) -> str:
    mins = max(0.0, (float(ended_at) - float(started_at)) / 60.0)
    verb = "Completed" if status == "completed" else "Cancelled"
    return f"{verb} focus session '{goal}' ({mins:.1f} min, {distraction_count} distraction nudge(s))."


@rule(
    "memory_recorder",
    subscribes=("state.contract.set", "state.contract.cleared", "reaction.intent", "system.stopping"),
    priority=Priority.LOW,
    description="Logs focus sessions and distraction strikes into local SQLite memory asynchronously",
)
class MemoryRecorderRule:
    """Persists completed/cancelled focus sessions and session logs without blocking the event loop."""

    def __init__(self, *, wall_clock: Callable[[], float] = time.time) -> None:
        self._wall_clock = wall_clock
        self._ctx: PluginContext | None = None
        self._memory: Any = None
        self._log_session_memories: bool = True
        self._active_session: _ActiveFocusSession | None = None
        self._persist_lock: asyncio.Lock = asyncio.Lock()
        self._pending_tasks: set[asyncio.Task[None]] = set()

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._memory = ctx.memory
        self._log_session_memories = bool(ctx.config.get("log_session_memories", True))
        self._active_session = None
        self._persist_lock = asyncio.Lock()

    async def stop(self) -> None:
        memory = self._memory
        session = self._active_session
        self._active_session = None

        if memory is not None and session is not None:
            now = self._wall_clock()
            self._spawn_persist(
                memory=memory,
                goal=session.goal,
                started_at=session.started_at,
                ended_at=now,
                status="cancelled",
                distraction_count=session.distraction_count,
                inferred=session.inferred,
            )

        while self._pending_tasks:
            pending = list(self._pending_tasks)
            await asyncio.gather(*pending, return_exceptions=True)

        self._memory = None
        self._ctx = None

    def _spawn_persist(
        self,
        *,
        memory: Any,
        goal: str,
        started_at: float,
        ended_at: float,
        status: str,
        distraction_count: int,
        inferred: bool = False,
    ) -> asyncio.Task[None]:
        log_memories = self._log_session_memories and not inferred

        async def _runner() -> None:
            notes = _build_session_note(
                goal=goal,
                started_at=started_at,
                ended_at=ended_at,
                status=status,
                distraction_count=distraction_count,
            )
            try:
                async with self._persist_lock:
                    await asyncio.to_thread(
                        self._persist_session,
                        memory=memory,
                        goal=goal,
                        started_at=started_at,
                        ended_at=ended_at,
                        status=status,
                        distraction_count=distraction_count,
                        notes=notes,
                        log_session_memories=log_memories,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Failed persisting focus session %r (%s)", goal, status)

        task = asyncio.create_task(_runner(), name=f"memory_recorder:persist:{status}")
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return task

    @staticmethod
    def _persist_session(
        *,
        memory: Any,
        goal: str,
        started_at: float,
        ended_at: float,
        status: str,
        distraction_count: int,
        notes: str,
        log_session_memories: bool,
    ) -> None:
        memory.record_focus_session(
            goal=goal,
            started_at=started_at,
            ended_at=ended_at,
            status=status,
            distraction_count=distraction_count,
            notes=notes,
        )
        if log_session_memories:
            importance = 4 if status == "completed" else 3
            memory.add_memory(
                category="session_logs",
                content=notes,
                provenance="system_observed",
                importance=importance,
                now=ended_at,
            )

    async def on_event(self, event: Event) -> None:
        memory = self._memory
        if memory is None:
            return

        topic = event.topic
        if topic == "state.contract.set":
            now = self._wall_clock()
            prev = self._active_session
            goal = str(event.payload.get("goal") or "").strip() or "Focus Session"
            inferred = bool(event.payload.get("inferred", False))
            self._active_session = _ActiveFocusSession(
                goal=goal,
                started_at=now,
                distraction_count=0,
                inferred=inferred,
            )
            if prev is not None:
                task = self._spawn_persist(
                    memory=memory,
                    goal=prev.goal,
                    started_at=prev.started_at,
                    ended_at=now,
                    status="cancelled",
                    distraction_count=prev.distraction_count,
                    inferred=prev.inferred,
                )
                await task
            return

        if topic == "reaction.intent":
            if bool(event.payload.get("is_distraction_nudge")) and self._active_session is not None:
                self._active_session.distraction_count += 1
            return

        if topic == "state.contract.cleared":
            now = self._wall_clock()
            session = self._active_session
            self._active_session = None
            if session is None:
                goal = str(event.payload.get("goal") or "").strip() or "Focus Session"
                started_at = now
                distraction_count = 0
                inferred = bool(event.payload.get("inferred", False))
            else:
                goal = session.goal
                started_at = session.started_at
                distraction_count = session.distraction_count
                inferred = session.inferred or bool(event.payload.get("inferred", False))
            status = "completed" if bool(event.payload.get("completed")) else "cancelled"
            task = self._spawn_persist(
                memory=memory,
                goal=goal,
                started_at=started_at,
                ended_at=now,
                status=status,
                distraction_count=distraction_count,
                inferred=inferred,
            )
            await task
            return

        if topic == "system.stopping":
            now = self._wall_clock()
            session = self._active_session
            self._active_session = None
            if session is not None:
                task = self._spawn_persist(
                    memory=memory,
                    goal=session.goal,
                    started_at=session.started_at,
                    ended_at=now,
                    status="cancelled",
                    distraction_count=session.distraction_count,
                    inferred=session.inferred,
                )
                await task
