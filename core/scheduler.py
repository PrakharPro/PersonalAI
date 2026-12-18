from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)


def _parse_utc_iso(raw: str) -> datetime:
    s = str(raw or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _compute_next_daily_utc(daily_hhmm: str, now_utc: datetime) -> datetime:
    parts = str(daily_hhmm or "").strip().split(":")
    hour = max(0, min(23, int(parts[0])))
    minute = max(0, min(59, int(parts[1]))) if len(parts) > 1 else 0
    local_now = now_utc.astimezone()
    cand_local = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand_local <= local_now:
        cand_local = cand_local + timedelta(days=1)
    return cand_local.astimezone(timezone.utc)


class TaskScheduler:
    """Zero-polling SQLite-persisted timer and recurring task scheduler wired to BackgroundWorker."""

    def __init__(self, *, memory: Any, worker: Any, bus: Any = None) -> None:
        self.memory = memory
        self.worker = worker
        self.bus = bus
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[Any] | None = None

    def wake(self) -> None:
        self._wake_event.set()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="kiri-task-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=3.0)
            except Exception:
                self._task.cancel()
            self._task = None

    async def tick_once(self, *, now_utc: datetime | None = None) -> int:
        if self.memory is None or not hasattr(self.memory, "claim_due_scheduled_tasks"):
            return 0
        now = now_utc or datetime.now(timezone.utc)
        due = await asyncio.to_thread(self.memory.claim_due_scheduled_tasks, now)
        fired = 0
        for item in due:
            tid = int(item["id"])
            kind = str(item["schedule_kind"])
            payload = {
                "title": str(item["name"]),
                "prompt": str(item["prompt"]),
                "schedule_id": tid,
            }
            if hasattr(self.memory, "enqueue_job"):
                await asyncio.to_thread(
                    self.memory.enqueue_job,
                    "agent_task",
                    payload=payload,
                    priority="now",
                    now=now,
                )
            if self.worker is not None and hasattr(self.worker, "wake"):
                self.worker.wake()

            if kind == "once":
                await asyncio.to_thread(
                    self.memory.update_scheduled_task,
                    tid,
                    last_run_at=now,
                    enabled=False,
                    increment_run_count=True,
                    now=now,
                )
            elif kind == "interval":
                iv = max(10, int(item.get("interval_seconds") or 3600))
                await asyncio.to_thread(
                    self.memory.update_scheduled_task,
                    tid,
                    last_run_at=now,
                    next_run_at=now + timedelta(seconds=iv),
                    increment_run_count=True,
                    now=now,
                )
            elif kind == "daily":
                hhmm = str(item.get("daily_time_local") or "09:00")
                nxt = _compute_next_daily_utc(hhmm, now + timedelta(seconds=61))
                await asyncio.to_thread(
                    self.memory.update_scheduled_task,
                    tid,
                    last_run_at=now,
                    next_run_at=nxt,
                    increment_run_count=True,
                    now=now,
                )
            fired += 1
        return fired

    async def _compute_sleep_s(self) -> float:
        if self.memory is None or not hasattr(self.memory, "list_scheduled_tasks"):
            return 300.0
        tasks = await asyncio.to_thread(self.memory.list_scheduled_tasks, include_disabled=False)
        if not tasks:
            return 300.0
        try:
            earliest = _parse_utc_iso(str(tasks[0]["next_run_at"]))
            delta = (earliest - datetime.now(timezone.utc)).total_seconds()
            return max(0.2, min(300.0, delta))
        except Exception:
            return 30.0

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except Exception:
                logger.warning("TaskScheduler tick failed", exc_info=True)
            sleep_s = await self._compute_sleep_s()
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_s)
            except TimeoutError:
                pass


async def _handle_task_run_background(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "enqueue_job"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory/worker store unavailable."}), summary="worker unavailable")
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "prompt must not be empty."}), summary="empty prompt")
    title = str(args.get("title") or prompt[:60]).strip()
    job = await asyncio.to_thread(
        ctx.memory.enqueue_job,
        "agent_task",
        payload={"title": title, "prompt": prompt},
        priority="now",
    )
    if ctx.worker is not None and hasattr(ctx.worker, "wake"):
        ctx.worker.wake()
    jid = int(job["id"]) if isinstance(job, dict) else int(getattr(job, "id", 0))
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "job_id": jid, "title": title, "priority": "now"}, ensure_ascii=False),
        summary=f"queued immediate background agent task #{jid}",
    )


async def _handle_schedule_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "create_scheduled_task"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Scheduler store unavailable."}), summary="scheduler unavailable")
    name = str(args.get("name") or "Scheduled Task").strip()
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "prompt must not be empty."}), summary="empty prompt")

    now_utc = datetime.now(timezone.utc)
    delay_s = args.get("delay_seconds")
    interval_s = args.get("interval_seconds")
    daily_local = args.get("daily_time_local")

    if isinstance(daily_local, str) and daily_local.strip():
        try:
            next_run = _compute_next_daily_utc(daily_local.strip(), now_utc)
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Invalid daily_time_local (use HH:MM): {exc}"}), summary="invalid time")
        row = await asyncio.to_thread(
            ctx.memory.create_scheduled_task,
            name=name,
            prompt=prompt,
            schedule_kind="daily",
            daily_time_local=daily_local.strip(),
            next_run_at=next_run,
            now=now_utc,
        )
    elif interval_s is not None and not isinstance(interval_s, bool):
        iv = max(10, int(interval_s))
        first_delay = max(1, int(delay_s)) if (delay_s is not None and not isinstance(delay_s, bool)) else iv
        row = await asyncio.to_thread(
            ctx.memory.create_scheduled_task,
            name=name,
            prompt=prompt,
            schedule_kind="interval",
            interval_seconds=iv,
            next_run_at=now_utc + timedelta(seconds=first_delay),
            now=now_utc,
        )
    else:
        delay = max(1, int(delay_s)) if (delay_s is not None and not isinstance(delay_s, bool)) else 60
        row = await asyncio.to_thread(
            ctx.memory.create_scheduled_task,
            name=name,
            prompt=prompt,
            schedule_kind="once",
            next_run_at=now_utc + timedelta(seconds=delay),
            now=now_utc,
        )

    if ctx.scheduler is not None and hasattr(ctx.scheduler, "wake"):
        ctx.scheduler.wake()
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "schedule": row}, ensure_ascii=False),
        summary=f"scheduled '{name}' (#{row['id']})",
    )


async def _handle_schedule_list(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "list_scheduled_tasks"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Scheduler store unavailable."}), summary="scheduler unavailable")
    rows = await asyncio.to_thread(ctx.memory.list_scheduled_tasks, include_disabled=True)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(rows), "schedules": rows}, ensure_ascii=False),
        summary=f"listed {len(rows)} schedule(s)",
    )


async def _handle_schedule_cancel(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "delete_scheduled_task"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Scheduler store unavailable."}), summary="scheduler unavailable")
    try:
        sid = int(args.get("schedule_id") or 0)
    except (TypeError, ValueError):
        sid = 0
    if sid <= 0:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid schedule_id."}), summary="invalid id")
    deleted = await asyncio.to_thread(ctx.memory.delete_scheduled_task, sid)
    if ctx.scheduler is not None and hasattr(ctx.scheduler, "wake"):
        ctx.scheduler.wake()
    return ToolResult(
        ok=deleted,
        output=json.dumps({"ok": deleted, "schedule_id": sid}),
        summary=f"cancelled schedule #{sid}" if deleted else f"schedule #{sid} not found",
    )


def register_scheduler_tools(registry: ToolRegistry) -> None:
    """Register immediate async background task + persistent timer/recurring schedule tools."""
    registry.register(
        ToolSpec(
            name="task_run_background",
            description="Launch an immediate asynchronous background agent task with full laptop tool access and notify the user when done.",
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Full instructions for the background task."},
                    "title": {"type": ["string", "null"], "description": "Optional short task title."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_task_run_background,
            mutating=True,
            worker_allowed=False,
            source="scheduler",
        )
    )
    registry.register(
        ToolSpec(
            name="schedule_create",
            description="Create a persistent one-shot timer (delay_seconds), recurring interval (interval_seconds), or daily automation (daily_time_local 'HH:MM') with full tool access.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "prompt": {"type": "string"},
                    "delay_seconds": {"type": ["integer", "null"]},
                    "interval_seconds": {"type": ["integer", "null"]},
                    "daily_time_local": {"type": ["string", "null"], "description": "24-hour local time 'HH:MM' for daily schedule."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_schedule_create,
            mutating=True,
            worker_allowed=False,
            source="scheduler",
        )
    )
    registry.register(
        ToolSpec(
            name="schedule_list",
            description="List all persisted timers and recurring scheduled tasks.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_schedule_list,
            mutating=False,
            worker_allowed=True,
            source="scheduler",
        )
    )
    registry.register(
        ToolSpec(
            name="schedule_cancel",
            description="Cancel and delete a scheduled task or timer by its numeric schedule_id.",
            parameters={
                "type": "object",
                "properties": {
                    "schedule_id": {"type": "integer"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_schedule_cancel,
            mutating=True,
            worker_allowed=False,
            source="scheduler",
        )
    )
