from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import re
from typing import Any

from core.automations import next_cron_datetime, validate_cron_expr
from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _parse_optional_int(raw: Any, field_name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be an integer.")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer():
            return int(raw)
        raise ValueError(f"{field_name} must be an integer.")
    if isinstance(raw, str):
        text = raw.strip()
        if _INT_STR_RE.fullmatch(text):
            return int(text)
        raise ValueError(f"{field_name} must be an integer.")
    raise ValueError(f"{field_name} must be an integer.")


def _parse_utc_iso(raw: str) -> datetime:
    s = str(raw or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _compute_next_daily_utc(daily_hhmm: str, now_utc: datetime) -> datetime:
    if not isinstance(daily_hhmm, str):
        raise ValueError(f"Invalid HH:MM time (expected string 'HH:MM'): {daily_hhmm!r}")
    match = _HHMM_RE.fullmatch(daily_hhmm.strip())
    if match is None:
        raise ValueError(f"Invalid HH:MM time (expected 00:00-23:59): {daily_hhmm!r}")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Out-of-range HH:MM time (expected 00:00-23:59): {daily_hhmm!r}")
    local_now = now_utc.astimezone()
    cand_local = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand_local <= local_now:
        cand_local = cand_local + timedelta(days=1)
    return cand_local.astimezone(timezone.utc)


def _compute_next_cron_utc(cron_expr: str, now_utc: datetime) -> datetime:
    ok, err = validate_cron_expr(cron_expr)
    if not ok:
        raise ValueError(err)
    local_now = now_utc.astimezone()
    nxt_local = next_cron_datetime(cron_expr.strip(), local_now)
    if nxt_local is None:
        raise ValueError(f"Cron expression has no upcoming match within 5 years: {cron_expr!r}")
    return nxt_local.astimezone(timezone.utc)


class TaskScheduler:
    """Zero-polling SQLite-persisted timer, interval, daily, and cron scheduler wired to BackgroundWorker."""

    def __init__(self, *, memory: Any, worker: Any, bus: Any = None) -> None:
        self.memory = memory
        self.worker = worker
        self.bus = bus
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[Any] | None = None
        self._unsub: Any = None

    def wake(self) -> None:
        self._wake_event.set()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        if self.bus is not None and hasattr(self.bus, "subscribe"):
            self._unsub = self.bus.subscribe(
                "worker.job.finished",
                self._on_worker_job_finished,
                priority=Priority.LOW,
                name="scheduler.worker_finished",
            )
        self._task = asyncio.create_task(self._run_loop(), name="kiri-task-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if callable(self._unsub):
            try:
                self._unsub()
            except Exception:
                pass
            self._unsub = None
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=3.0)
            except Exception:
                self._task.cancel()
            self._task = None

    async def _on_worker_job_finished(self, event: Event) -> None:
        if self.memory is None or not hasattr(self.memory, "update_scheduled_task"):
            return
        p = event.payload if isinstance(event.payload, Mapping) else {}
        sid = p.get("schedule_id")
        if not isinstance(sid, int) or isinstance(sid, bool) or sid <= 0:
            return
        summary = str(p.get("result_summary") or p.get("error") or p.get("status") or "").strip()[:300]
        if summary:
            try:
                await asyncio.to_thread(
                    self.memory.update_scheduled_task,
                    sid,
                    last_result=summary,
                )
            except Exception:
                logger.debug("Failed recording scheduled task #%d result", sid, exc_info=True)

    async def tick_once(self, *, now_utc: datetime | None = None) -> int:
        if self.memory is None or not hasattr(self.memory, "claim_due_scheduled_tasks"):
            return 0
        now = now_utc or datetime.now(timezone.utc)
        due = await asyncio.to_thread(self.memory.claim_due_scheduled_tasks, now)
        fired = 0
        for item in due:
            tid: int | None = None
            try:
                if not isinstance(item, Mapping):
                    raise ValueError("Scheduled task record must be a mapping.")
                tid = _parse_optional_int(item.get("id"), "id")
                if tid is None or tid <= 0:
                    raise ValueError(f"Invalid scheduled task id: {item.get('id')!r}")
                kind = str(item.get("schedule_kind") or "").strip().lower()
                raw_daily_or_cron = str(item.get("daily_time_local") or "").strip()
                is_cron_stored = kind == "cron" or (kind == "daily" and len(raw_daily_or_cron.split()) == 5)
                if kind not in ("once", "interval", "daily", "cron"):
                    raise ValueError(f"Unsupported schedule_kind: {item.get('schedule_kind')!r}")
                raw_prompt = item.get("prompt")
                prompt = raw_prompt.strip() if isinstance(raw_prompt, str) else ""
                if not prompt:
                    raise ValueError("Scheduled task prompt must not be empty.")
                raw_name = item.get("name")
                name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "Scheduled Task"

                next_run_at: datetime | None = None
                disable_after = False
                if kind == "once":
                    disable_after = True
                elif kind == "interval":
                    raw_iv = item.get("interval_seconds")
                    parsed_iv = _parse_optional_int(raw_iv, "interval_seconds")
                    if parsed_iv is None or parsed_iv <= 0:
                        raise ValueError(f"Invalid interval_seconds: {raw_iv!r}")
                    iv = max(10, parsed_iv)
                    next_run_at = now + timedelta(seconds=iv)
                elif is_cron_stored:
                    next_run_at = _compute_next_cron_utc(raw_daily_or_cron, now)
                elif kind == "daily":
                    next_run_at = _compute_next_daily_utc(raw_daily_or_cron, now + timedelta(seconds=61))

                payload = {
                    "title": name,
                    "prompt": prompt,
                    "schedule_id": tid,
                    "thread_id": f"sched_{tid}",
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

                if disable_after:
                    await asyncio.to_thread(
                        self.memory.update_scheduled_task,
                        tid,
                        last_run_at=now,
                        enabled=False,
                        increment_run_count=True,
                        now=now,
                    )
                else:
                    await asyncio.to_thread(
                        self.memory.update_scheduled_task,
                        tid,
                        last_run_at=now,
                        next_run_at=next_run_at,
                        increment_run_count=True,
                        now=now,
                    )
                fired += 1
            except Exception as exc:
                logger.warning("TaskScheduler disabling malformed task #%s: %s", tid, exc, exc_info=True)
                if tid is not None and tid > 0 and hasattr(self.memory, "update_scheduled_task"):
                    try:
                        await asyncio.to_thread(
                            self.memory.update_scheduled_task,
                            tid,
                            enabled=False,
                            last_result=f"disabled: {exc}"[:200],
                            now=now,
                        )
                    except Exception:
                        logger.warning("TaskScheduler failed to disable malformed task #%s", tid, exc_info=True)
        return fired

    async def _compute_sleep_s(self) -> float | None:
        if self.memory is None or not hasattr(self.memory, "list_scheduled_tasks"):
            return None
        tasks = await asyncio.to_thread(self.memory.list_scheduled_tasks, include_disabled=False)
        if not tasks:
            return None
        try:
            earliest = _parse_utc_iso(str(tasks[0]["next_run_at"]))
            delta = (earliest - datetime.now(timezone.utc)).total_seconds()
            return max(0.2, min(3600.0, delta))
        except Exception:
            return 30.0

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await self.tick_once()
            except Exception:
                logger.warning("TaskScheduler tick failed", exc_info=True)
            if self._stop_event.is_set():
                break
            sleep_s = await self._compute_sleep_s()
            if self._stop_event.is_set():
                break
            if sleep_s is None:
                await self._wake_event.wait()
            else:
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
    tid = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
    ws = str(getattr(ctx, "active_workspace_path", "") or "").strip()
    job = await asyncio.to_thread(
        ctx.memory.enqueue_job,
        "agent_task",
        payload={"title": title, "prompt": prompt, "thread_id": tid, "workspace_path": ws},
        priority="now",
    )
    if ctx.worker is not None and hasattr(ctx.worker, "wake"):
        ctx.worker.wake()
    jid = int(job["id"]) if isinstance(job, dict) else int(getattr(job, "id", 0))
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "job_id": jid, "title": title, "priority": "now", "thread_id": tid}, ensure_ascii=False),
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
    cron_expr = args.get("cron_expr")

    if daily_local is not None and not isinstance(daily_local, str):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Invalid daily_time_local (use HH:MM)."}),
            summary="invalid time",
        )
    if cron_expr is not None and not isinstance(cron_expr, str):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Invalid cron_expr (expected 5-field cron string)."}),
            summary="invalid cron",
        )

    try:
        parsed_delay = _parse_optional_int(delay_s, "delay_seconds")
        parsed_interval = _parse_optional_int(interval_s, "interval_seconds")
    except ValueError as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}),
            summary="invalid schedule value",
        )

    if isinstance(cron_expr, str) and cron_expr.strip():
        try:
            next_run = _compute_next_cron_utc(cron_expr.strip(), now_utc)
        except ValueError as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid cron")
        # Persist 5-field cron expression in daily_time_local with schedule_kind='daily' for SQLite CHECK constraint safety
        row = await asyncio.to_thread(
            ctx.memory.create_scheduled_task,
            name=name,
            prompt=prompt,
            schedule_kind="daily",
            daily_time_local=cron_expr.strip(),
            next_run_at=next_run,
            now=now_utc,
        )
    elif isinstance(daily_local, str) and daily_local.strip():
        try:
            next_run = _compute_next_daily_utc(daily_local.strip(), now_utc)
        except ValueError as exc:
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
    elif parsed_interval is not None:
        iv = max(10, parsed_interval)
        first_delay = max(1, parsed_delay) if parsed_delay is not None else iv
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
        delay = max(1, parsed_delay) if parsed_delay is not None else 60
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
        parsed_sid = _parse_optional_int(args.get("schedule_id"), "schedule_id")
    except ValueError:
        parsed_sid = None
    sid = parsed_sid if parsed_sid is not None else 0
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
    """Register immediate async background task + persistent timer/recurring/cron schedule tools."""
    registry.register(
        ToolSpec(
            name="task_run_background",
            description="Launch an immediate asynchronous background agent task on a dedicated priority worker lane and notify when done.",
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Full instructions for the background task."},
                    "title": {"type": ["string", "null"], "description": "Optional short task title."},
                },
                "required": ["prompt"],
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
            description=(
                "Create a persistent one-shot timer (delay_seconds), recurring interval (interval_seconds), "
                "daily time (daily_time_local 'HH:MM'), or 5-field cron schedule (cron_expr)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "prompt": {"type": "string"},
                    "delay_seconds": {"type": ["integer", "null"]},
                    "interval_seconds": {"type": ["integer", "null"]},
                    "daily_time_local": {"type": ["string", "null"], "description": "24-hour local time 'HH:MM' for daily schedule."},
                    "cron_expr": {"type": ["string", "null"], "description": "Optional 5-field cron expression ('min hour dom month dow')."},
                },
                "required": ["name", "prompt"],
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
                "required": ["schedule_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_schedule_cancel,
            mutating=True,
            worker_allowed=False,
            source="scheduler",
        )
    )
