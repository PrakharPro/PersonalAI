from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)


def _match_cron_field(field_expr: str, value: int, min_val: int, max_val: int) -> bool:
    expr = str(field_expr or "*").strip()
    if expr == "*":
        return True
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            try:
                step = max(1, int(step_s))
            except ValueError:
                return False
        else:
            base = part
        if base == "*":
            if (value - min_val) % step == 0:
                return True
            continue
        if "-" in base:
            lo_s, hi_s = base.split("-", 1)
            try:
                lo, hi = int(lo_s), int(hi_s)
            except ValueError:
                return False
            if lo <= value <= hi and (value - lo) % step == 0:
                return True
            continue
        try:
            exact = int(base)
        except ValueError:
            return False
        if exact == value:
            return True
    return False


def cron_matches(expr: str, dt: datetime) -> bool:
    """Return True if a standard 5-field cron expression ('min hour dom month dow') matches `dt`."""
    parts = str(expr or "").strip().split()
    if len(parts) != 5:
        return False
    minute_f, hour_f, dom_f, month_f, dow_f = parts
    # Convert Python weekday (Mon=0..Sun=6) to standard cron dow (Sun=0..Sat=6)
    cron_dow = (dt.weekday() + 1) % 7
    return (
        _match_cron_field(minute_f, dt.minute, 0, 59)
        and _match_cron_field(hour_f, dt.hour, 0, 23)
        and _match_cron_field(dom_f, dt.day, 1, 31)
        and _match_cron_field(month_f, dt.month, 1, 12)
        and (_match_cron_field(dow_f, cron_dow, 0, 7) or (cron_dow == 0 and _match_cron_field(dow_f, 7, 0, 7)))
    )


class AutomationEngine:
    """Runs cron & EventBus-triggered automations backed by SQLite `automations` table."""

    def __init__(self, *, memory: Any, bus: Any = None, tick_interval_s: float = 60.0) -> None:
        self._memory = memory
        self._bus = bus
        self._tick_interval_s = max(5.0, float(tick_interval_s))
        self._task: asyncio.Task[None] | None = None
        self._unsubs: list[Any] = []
        self._last_minute_key: str = ""

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._cron_loop(), name="kiri_automation_cron")
        if self._bus is not None and hasattr(self._bus, "subscribe"):
            self._unsubs.append(
                self._bus.subscribe(
                    "sense.window.changed",
                    self._on_app_event,
                    priority=Priority.LOW,
                    name="automations.app_event",
                )
            )
            self._unsubs.append(
                self._bus.subscribe(
                    "sense.system.alert",
                    self._on_system_event,
                    priority=Priority.LOW,
                    name="automations.system_threshold",
                )
            )

    async def stop(self) -> None:
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _cron_loop(self) -> None:
        while True:
            try:
                now = datetime.now()
                mkey = now.strftime("%Y-%m-%d %H:%M")
                if mkey != self._last_minute_key:
                    self._last_minute_key = mkey
                    await self.evaluate_cron(now)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Automation cron tick error", exc_info=True)
            await asyncio.sleep(self._tick_interval_s)

    async def evaluate_cron(self, now: datetime) -> list[int]:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return []
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        fired: list[int] = []
        for a in autos:
            if a.get("trigger_type") != "cron":
                continue
            expr = str((a.get("trigger_config") or {}).get("expr") or "")
            if expr and cron_matches(expr, now):
                await self.run_now(int(a["id"]))
                fired.append(int(a["id"]))
        return fired

    async def _on_app_event(self, event: Event) -> None:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return
        proc = str((event.payload or {}).get("process") or "").lower()
        title = str((event.payload or {}).get("title") or "").lower()
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        for a in autos:
            if a.get("trigger_type") != "app_event":
                continue
            pat = str((a.get("trigger_config") or {}).get("pattern") or "").strip().lower()
            if pat and (pat in proc or pat in title):
                await self.run_now(int(a["id"]))

    async def _on_system_event(self, event: Event) -> None:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return
        kind = str((event.payload or {}).get("kind") or "").lower()
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        for a in autos:
            if a.get("trigger_type") != "system_threshold":
                continue
            pat = str((a.get("trigger_config") or {}).get("pattern") or "").strip().lower()
            if not pat or pat in kind:
                await self.run_now(int(a["id"]))

    async def run_now(self, automation_id: int) -> dict[str, Any]:
        if self._memory is None or not hasattr(self._memory, "get_automation"):
            return {"ok": False, "error": "Memory store unavailable"}
        auto = await asyncio.to_thread(self._memory.get_automation, int(automation_id))
        if auto is None:
            return {"ok": False, "error": f"Automation #{automation_id} not found"}
        prompt = str(auto.get("action_prompt") or "").strip()
        if self._bus is not None and prompt:
            await self._bus.publish(
                Event(
                    topic="user.quick_reply",
                    payload={
                        "text": f"[Automation: {auto['name']}] {prompt}",
                        "provenance": "user_explicit",
                        "surface": "chat_window",
                        "stream_mode": True,
                    },
                    source="automations",
                    priority=Priority.NORMAL,
                )
            )
        await asyncio.to_thread(self._memory.record_automation_run, int(automation_id), status="triggered", output="Dispatched to Kiri")
        return {"ok": True, "id": int(automation_id), "name": auto["name"]}


async def _handle_automation_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "create_automation"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")
    item = await asyncio.to_thread(
        ctx.memory.create_automation,
        name=str(args.get("name") or "Automation"),
        trigger_type=str(args.get("trigger_type") or "cron"),
        trigger_config=args.get("trigger_config") if isinstance(args.get("trigger_config"), dict) else {},
        action_prompt=str(args.get("action_prompt") or ""),
        enabled=bool(args.get("enabled", True)),
    )
    return ToolResult(ok=True, output=json.dumps({"ok": True, "automation": item}, ensure_ascii=False), summary=f"created automation #{item['id']}")


async def _handle_automation_list(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "list_automations"):
        return ToolResult(ok=True, output=json.dumps({"ok": True, "automations": []}), summary="0 automations")
    items = await asyncio.to_thread(ctx.memory.list_automations)
    return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(items), "automations": items}, ensure_ascii=False), summary=f"{len(items)} automation(s)")


async def _handle_automation_toggle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    aid = int(args.get("automation_id") or 0)
    enabled = bool(args.get("enabled", True))
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")
    updated = await asyncio.to_thread(ctx.memory.update_automation, aid, enabled=enabled)
    if updated is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Automation #{aid} not found"}), summary="not found")
    return ToolResult(ok=True, output=json.dumps({"ok": True, "automation": updated}, ensure_ascii=False), summary=f"automation #{aid} enabled={enabled}")


async def _handle_automation_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    aid = int(args.get("automation_id") or 0)
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")
    ok = await asyncio.to_thread(ctx.memory.delete_automation, aid)
    return ToolResult(ok=ok, output=json.dumps({"ok": ok, "automation_id": aid}), summary=f"deleted automation #{aid}" if ok else "not found")


async def _handle_automation_run_now(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    aid = int(args.get("automation_id") or 0)
    eng = getattr(ctx, "automation_engine", None)
    if eng is None:
        eng = AutomationEngine(memory=ctx.memory, bus=ctx.bus)
    res = await eng.run_now(aid)
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"ran automation #{aid}")


def register_automation_tools(registry: ToolRegistry) -> None:
    """Register Pack 5 event & cron automation tools."""
    registry.register(
        ToolSpec(
            name="automation_create",
            description="Create a persistent cron or event-driven automation (cron, file_created, app_event, system_threshold).",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "trigger_type": {"type": "string", "enum": ["cron", "file_created", "app_event", "system_threshold"]},
                    "trigger_config": {"type": "object", "properties": {"expr": {"type": ["string", "null"]}, "pattern": {"type": ["string", "null"]}}},
                    "action_prompt": {"type": "string"},
                    "enabled": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_automation_create,
            mutating=True,
            worker_allowed=False,
            source="automations",
        )
    )
    registry.register(
        ToolSpec(
            name="automation_list",
            description="List all configured cron and event automations.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_automation_list,
            mutating=False,
            worker_allowed=True,
            source="automations",
        )
    )
    registry.register(
        ToolSpec(
            name="automation_toggle",
            description="Enable or disable an automation by ID.",
            parameters={
                "type": "object",
                "properties": {
                    "automation_id": {"type": "integer"},
                    "enabled": {"type": "boolean"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_automation_toggle,
            mutating=True,
            worker_allowed=False,
            source="automations",
        )
    )
    registry.register(
        ToolSpec(
            name="automation_delete",
            description="Delete an automation by ID.",
            parameters={"type": "object", "properties": {"automation_id": {"type": "integer"}}},
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_automation_delete,
            mutating=True,
            worker_allowed=False,
            source="automations",
        )
    )
    registry.register(
        ToolSpec(
            name="automation_run_now",
            description="Trigger an existing automation immediately.",
            parameters={"type": "object", "properties": {"automation_id": {"type": "integer"}}},
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_automation_run_now,
            mutating=True,
            worker_allowed=False,
            source="automations",
        )
    )
