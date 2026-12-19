from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_VALID_TRIGGER_TYPES: frozenset[str] = frozenset(
    {"cron", "file_created", "app_event", "system_threshold"}
)
_DIGITS_RE = re.compile(r"^\d+$")


def _parse_automation_id(raw: Any) -> int | None:
    """Safely parse a positive integer automation ID, rejecting booleans and malformed values."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer():
            val = int(raw)
            return val if val > 0 else None
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if _DIGITS_RE.fullmatch(text):
            val = int(text)
            return val if val > 0 else None
        return None
    return None


def _parse_cron_part(part: str, min_val: int, max_val: int) -> tuple[int, int, int] | None:
    """Parse one comma-separated cron token into (lo, hi, step), or None if invalid."""
    token = part.strip()
    if not token:
        return None
    step = 1
    has_step = "/" in token
    if has_step:
        base, step_s = token.split("/", 1)
        if not _DIGITS_RE.fullmatch(step_s.strip()):
            return None
        step = int(step_s.strip())
        if step <= 0:
            return None
    else:
        base = token
    base = base.strip()
    if base == "*":
        return (min_val, max_val, step)
    if "-" in base:
        lo_s, hi_s = base.split("-", 1)
        lo_s, hi_s = lo_s.strip(), hi_s.strip()
        if not (_DIGITS_RE.fullmatch(lo_s) and _DIGITS_RE.fullmatch(hi_s)):
            return None
        lo, hi = int(lo_s), int(hi_s)
        if lo < min_val or hi > max_val or lo > hi:
            return None
        return (lo, hi, step)
    if has_step:
        return None
    if not _DIGITS_RE.fullmatch(base):
        return None
    exact = int(base)
    if exact < min_val or exact > max_val:
        return None
    return (exact, exact, 1)


def _validate_cron_field(field_expr: str, min_val: int, max_val: int) -> bool:
    expr = field_expr.strip()
    if not expr:
        return False
    parts = expr.split(",")
    return all(_parse_cron_part(part, min_val, max_val) is not None for part in parts)


def validate_cron_expr(expr: Any) -> tuple[bool, str]:
    """Validate a standard 5-field cron expression ('min hour dom month dow')."""
    if not isinstance(expr, str) or not expr.strip():
        return False, "cron trigger_config.expr must be a non-empty 5-field cron string."
    parts = expr.strip().split()
    if len(parts) != 5:
        return False, f"Invalid cron expression (expected 5 fields): {expr!r}"
    bounds = (
        ("minute", 0, 59),
        ("hour", 0, 23),
        ("day-of-month", 1, 31),
        ("month", 1, 12),
        ("day-of-week", 0, 7),
    )
    for field_val, (label, lo, hi) in zip(parts, bounds):
        if not _validate_cron_field(field_val, lo, hi):
            return False, f"Invalid cron {label} field: {field_val!r}"
    return True, ""


def _match_cron_field(field_expr: str, value: int, min_val: int, max_val: int) -> bool:
    expr = str(field_expr or "").strip()
    if not expr:
        return False
    if expr == "*":
        return min_val <= value <= max_val
    matched = False
    for part in expr.split(","):
        parsed = _parse_cron_part(part, min_val, max_val)
        if parsed is None:
            return False
        lo, hi, step = parsed
        if lo <= value <= hi and (value - lo) % step == 0:
            matched = True
    return matched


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
            try:
                if not isinstance(a, Mapping) or a.get("trigger_type") != "cron":
                    continue
                cfg = a.get("trigger_config")
                if not isinstance(cfg, Mapping):
                    continue
                expr = str(cfg.get("expr") or "")
                aid = _parse_automation_id(a.get("id"))
                if aid is None:
                    continue
                if expr and cron_matches(expr, now):
                    await self.run_now(aid)
                    fired.append(aid)
            except Exception:
                logger.warning("Automation cron evaluation failed for entry %r", a, exc_info=True)
        return fired

    async def _on_app_event(self, event: Event) -> None:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return
        proc = str((event.payload or {}).get("process") or "").lower()
        title = str((event.payload or {}).get("title") or "").lower()
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        for a in autos:
            try:
                if not isinstance(a, Mapping) or a.get("trigger_type") != "app_event":
                    continue
                cfg = a.get("trigger_config")
                if not isinstance(cfg, Mapping):
                    continue
                aid = _parse_automation_id(a.get("id"))
                if aid is None:
                    continue
                pat = str(cfg.get("pattern") or "").strip().lower()
                if pat and (pat in proc or pat in title):
                    await self.run_now(aid)
            except Exception:
                logger.warning("Automation app_event evaluation failed for entry %r", a, exc_info=True)

    async def _on_system_event(self, event: Event) -> None:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return
        kind = str((event.payload or {}).get("kind") or "").lower()
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        for a in autos:
            try:
                if not isinstance(a, Mapping) or a.get("trigger_type") != "system_threshold":
                    continue
                cfg = a.get("trigger_config")
                if cfg is not None and not isinstance(cfg, Mapping):
                    continue
                aid = _parse_automation_id(a.get("id"))
                if aid is None:
                    continue
                pat = str((cfg or {}).get("pattern") or "").strip().lower()
                if not pat or pat in kind:
                    await self.run_now(aid)
            except Exception:
                logger.warning("Automation system_threshold evaluation failed for entry %r", a, exc_info=True)

    async def run_now(self, automation_id: int) -> dict[str, Any]:
        if self._memory is None or not hasattr(self._memory, "get_automation"):
            return {"ok": False, "error": "Memory store unavailable"}
        aid = _parse_automation_id(automation_id)
        if aid is None:
            return {"ok": False, "error": "Invalid automation_id."}
        auto = await asyncio.to_thread(self._memory.get_automation, aid)
        if auto is None:
            return {"ok": False, "error": f"Automation #{aid} not found"}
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
        await asyncio.to_thread(self._memory.record_automation_run, aid, status="triggered", output="Dispatched to Kiri")
        return {"ok": True, "id": aid, "name": auto["name"]}


async def _handle_automation_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "create_automation"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")

    raw_name = args.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "name must be a non-empty string."}), summary="invalid name")
    name = raw_name.strip()

    raw_trigger = args.get("trigger_type")
    if not isinstance(raw_trigger, str) or raw_trigger.strip() not in _VALID_TRIGGER_TYPES:
        allowed = ", ".join(sorted(_VALID_TRIGGER_TYPES))
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Invalid trigger_type (expected one of: {allowed})."}),
            summary="invalid trigger_type",
        )
    trigger_type = raw_trigger.strip()

    raw_prompt = args.get("action_prompt")
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "action_prompt must be a non-empty string."}), summary="empty action_prompt")
    action_prompt = raw_prompt.strip()

    raw_cfg = args.get("trigger_config")
    if raw_cfg is None:
        trigger_config: dict[str, Any] = {}
    elif isinstance(raw_cfg, dict):
        trigger_config = dict(raw_cfg)
    else:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "trigger_config must be an object."}), summary="invalid trigger_config")

    if trigger_type == "cron":
        ok_cron, cron_err = validate_cron_expr(trigger_config.get("expr"))
        if not ok_cron:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": cron_err}), summary="invalid cron")
        trigger_config["expr"] = str(trigger_config["expr"]).strip()
    elif trigger_type in ("app_event", "file_created"):
        pat = trigger_config.get("pattern")
        if not isinstance(pat, str) or not pat.strip():
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"{trigger_type} requires a non-empty trigger_config.pattern."}),
                summary="invalid pattern",
            )
        trigger_config["pattern"] = pat.strip()
    elif trigger_type == "system_threshold":
        pat = trigger_config.get("pattern")
        if pat is not None and not isinstance(pat, str):
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "system_threshold trigger_config.pattern must be a string or null."}),
                summary="invalid pattern",
            )
        if isinstance(pat, str):
            trigger_config["pattern"] = pat.strip()

    raw_enabled = args.get("enabled")
    if raw_enabled is None:
        enabled = True
    elif isinstance(raw_enabled, bool):
        enabled = raw_enabled
    else:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "enabled must be a boolean."}), summary="invalid enabled")

    item = await asyncio.to_thread(
        ctx.memory.create_automation,
        name=name,
        trigger_type=trigger_type,
        trigger_config=trigger_config,
        action_prompt=action_prompt,
        enabled=enabled,
    )
    return ToolResult(ok=True, output=json.dumps({"ok": True, "automation": item}, ensure_ascii=False), summary=f"created automation #{item['id']}")


async def _handle_automation_list(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "list_automations"):
        return ToolResult(ok=True, output=json.dumps({"ok": True, "automations": []}), summary="0 automations")
    items = await asyncio.to_thread(ctx.memory.list_automations)
    return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(items), "automations": items}, ensure_ascii=False), summary=f"{len(items)} automation(s)")


async def _handle_automation_toggle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "update_automation"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")
    aid = _parse_automation_id(args.get("automation_id"))
    if aid is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid automation_id."}), summary="invalid id")
    raw_enabled = args.get("enabled")
    if raw_enabled is None:
        enabled = True
    elif isinstance(raw_enabled, bool):
        enabled = raw_enabled
    else:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "enabled must be a boolean."}), summary="invalid enabled")
    updated = await asyncio.to_thread(ctx.memory.update_automation, aid, enabled=enabled)
    if updated is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Automation #{aid} not found"}), summary="not found")
    return ToolResult(ok=True, output=json.dumps({"ok": True, "automation": updated}, ensure_ascii=False), summary=f"automation #{aid} enabled={enabled}")


async def _handle_automation_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "delete_automation"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")
    aid = _parse_automation_id(args.get("automation_id"))
    if aid is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid automation_id."}), summary="invalid id")
    ok = await asyncio.to_thread(ctx.memory.delete_automation, aid)
    return ToolResult(ok=ok, output=json.dumps({"ok": ok, "automation_id": aid}), summary=f"deleted automation #{aid}" if ok else "not found")


async def _handle_automation_run_now(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    aid = _parse_automation_id(args.get("automation_id"))
    if aid is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid automation_id."}), summary="invalid id")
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
