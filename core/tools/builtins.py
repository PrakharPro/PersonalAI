from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping
from typing import Any

import core.vision as _vision_mod
from core.bus import Event, Priority
from core.memory import format_activity_micro_entry
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_VALID_MEMORY_CATEGORIES: tuple[str, ...] = (
    "goals",
    "habits",
    "preferences",
    "running_jokes",
    "session_logs",
)
_VALID_CLEAR_CATEGORIES: tuple[str, ...] = (*_VALID_MEMORY_CATEGORIES, "all")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_text(value: Any, *, max_len: int = 200) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(value or "")).split())
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def _parse_pos_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_bounded_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _notify_memory_mutated(ctx: ToolContext) -> None:
    if callable(ctx.on_memory_mutated):
        try:
            ctx.on_memory_mutated()
        except Exception:
            logger.debug("on_memory_mutated callback failed", exc_info=True)


async def _handle_memory_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    raw_cat = args.get("category")
    category: str | None = None
    if raw_cat is not None and not isinstance(raw_cat, bool):
        cat_str = str(raw_cat).strip().lower()
        if cat_str and cat_str != "all":
            if cat_str not in _VALID_MEMORY_CATEGORIES:
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": f"Unknown category: {cat_str!r}"}),
                    summary=f"invalid category {cat_str}",
                )
            category = cat_str

    limit = _parse_bounded_int(args.get("limit"), default=30, minimum=1, maximum=50)
    rows = await asyncio.to_thread(
        ctx.memory.list_active_compact,
        limit,
        categories=category,
    )
    items = [
        {"id": int(mid), "category": str(cat), "content": str(content)}
        for mid, cat, content in rows
    ]
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(items), "memories": items}, ensure_ascii=True),
        summary=f"listed {len(items)} active memories",
    )


async def _handle_memory_add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    category = str(args.get("category", "")).strip().lower()
    if category not in _VALID_MEMORY_CATEGORIES:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Invalid memory category: {category!r}"}),
            summary=f"invalid category {category}",
        )
    content = str(args.get("content", "")).strip()
    if not content:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory content must not be empty."}), summary="empty content")

    importance = _parse_bounded_int(args.get("importance"), default=5, minimum=1, maximum=10)
    rec = await asyncio.to_thread(
        ctx.memory.add_memory,
        category=category,
        content=content,
        provenance="user_explicit",
        importance=importance,
    )
    if hasattr(ctx.memory, "log_activity"):
        await asyncio.to_thread(
            ctx.memory.log_activity,
            "memory_add",
            _clean_text(f"Added {rec.category} memory #{rec.id}: {rec.content}", max_len=200),
            target_ids=[int(rec.id)],
            trigger_source="user_chat",
        )
    _notify_memory_mutated(ctx)
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "id": int(rec.id),
                "category": rec.category,
                "content": rec.content,
                "importance": int(rec.importance),
            },
            ensure_ascii=True,
        ),
        summary=f"added #{rec.id} [{rec.category}]",
    )


async def _handle_memory_forget(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    mem_id = _parse_pos_int(args.get("id"))
    if mem_id is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid positive integer memory id."}), summary="invalid id")

    def _do_forget() -> Any | None:
        rec = ctx.memory.get_memory(mem_id)
        if rec is None or rec.is_deleted or rec.valid_to is not None:
            return None
        if bool(ctx.memory.forget_memory(mem_id)):
            return rec
        return None

    forgotten = await asyncio.to_thread(_do_forget)
    if forgotten is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"No active memory found with id {mem_id}."}),
            summary=f"memory #{mem_id} not found",
        )
    if hasattr(ctx.memory, "log_activity"):
        await asyncio.to_thread(
            ctx.memory.log_activity,
            "memory_forget",
            _clean_text(f"Forgot {forgotten.category} memory #{mem_id}: {forgotten.content}", max_len=200),
            target_ids=[mem_id],
            trigger_source="user_chat",
        )
    _notify_memory_mutated(ctx)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "forgotten_id": mem_id, "category": forgotten.category}, ensure_ascii=True),
        summary=f"forgot #{mem_id}",
    )


async def _handle_memory_supersede(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    mem_id = _parse_pos_int(args.get("id"))
    if mem_id is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid positive integer memory id."}), summary="invalid id")

    content = str(args.get("content", "")).strip()
    if not content:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Replacement content must not be empty."}), summary="empty content")

    raw_imp = args.get("importance")
    importance: int | None = None
    if raw_imp is not None and not isinstance(raw_imp, bool):
        importance = _parse_bounded_int(raw_imp, default=5, minimum=1, maximum=10)

    try:
        rec = await asyncio.to_thread(
            ctx.memory.supersede_memory,
            mem_id,
            content,
            provenance="user_explicit",
            importance=importance,
        )
    except (LookupError, ValueError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"supersede #{mem_id} failed")

    if hasattr(ctx.memory, "log_activity"):
        await asyncio.to_thread(
            ctx.memory.log_activity,
            "memory_supersede",
            _clean_text(f"Updated {rec.category} memory #{mem_id} -> #{rec.id}: {rec.content}", max_len=200),
            target_ids=[mem_id, int(rec.id)],
            trigger_source="user_chat",
        )
    _notify_memory_mutated(ctx)
    return ToolResult(
        ok=True,
        output=json.dumps(
            {"ok": True, "old_id": mem_id, "new_id": int(rec.id), "category": rec.category, "content": rec.content},
            ensure_ascii=True,
        ),
        summary=f"superseded #{mem_id} -> #{rec.id}",
    )


async def _handle_memory_restore(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    mem_id = _parse_pos_int(args.get("id"))
    if mem_id is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid positive integer memory id."}), summary="invalid id")

    def _do_restore() -> Any | None:
        if not bool(ctx.memory.restore_memory(mem_id)):
            return None
        return ctx.memory.get_memory(mem_id)

    restored = await asyncio.to_thread(_do_restore)
    if restored is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"No restorable deleted memory found with id {mem_id}."}),
            summary=f"restore #{mem_id} failed",
        )
    if hasattr(ctx.memory, "log_activity"):
        await asyncio.to_thread(
            ctx.memory.log_activity,
            "memory_restore",
            _clean_text(f"Restored {restored.category} memory #{mem_id}: {restored.content}", max_len=200),
            target_ids=[mem_id],
            trigger_source="user_chat",
        )
    _notify_memory_mutated(ctx)
    return ToolResult(
        ok=True,
        output=json.dumps(
            {"ok": True, "id": mem_id, "category": restored.category, "content": restored.content},
            ensure_ascii=True,
        ),
        summary=f"restored #{mem_id}",
    )


async def _handle_memory_clear_category(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    category = str(args.get("category", "")).strip().lower()
    if category not in _VALID_CLEAR_CATEGORIES:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Invalid category to clear: {category!r}"}),
            summary=f"invalid category {category}",
        )

    def _do_clear() -> list[int]:
        cat_filter = None if category == "all" else [category]
        deleted_ids: list[int] = []
        while True:
            rows = ctx.memory.list_memories(
                categories=cat_filter,
                include_history=False,
                include_deleted=False,
                limit=500,
            )
            if not rows:
                break
            batch = 0
            for row in rows:
                if ctx.memory.forget_memory(row.id):
                    deleted_ids.append(int(row.id))
                    batch += 1
            if batch == 0:
                break
        return deleted_ids

    cleared_ids = await asyncio.to_thread(_do_clear)
    if cleared_ids and hasattr(ctx.memory, "log_activity"):
        label = "memories" if category == "all" else f"{category} memories"
        await asyncio.to_thread(
            ctx.memory.log_activity,
            "memory_clear_category",
            f"Cleared {len(cleared_ids)} {label}",
            target_ids=cleared_ids,
            trigger_source="user_chat",
        )
    if cleared_ids:
        _notify_memory_mutated(ctx)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "category": category, "cleared_count": len(cleared_ids), "cleared_ids": cleared_ids}, ensure_ascii=True),
        summary=f"cleared {len(cleared_ids)} ({category})",
    )


async def _handle_activity_log_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "get_activity_log"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Activity log unavailable."}), summary="activity log unavailable")

    days = _parse_bounded_int(args.get("days"), default=7, minimum=1, maximum=30)
    limit = _parse_bounded_int(args.get("limit"), default=25, minimum=1, maximum=50)
    raw_act = args.get("action_type")
    act_types: list[str] | None = None
    if raw_act is not None and not isinstance(raw_act, bool):
        act_str = str(raw_act).strip().lower()
        if act_str and act_str != "all":
            act_types = [act_str]

    rows = await asyncio.to_thread(
        ctx.memory.get_activity_log,
        days=days,
        action_types=act_types,
        limit=limit,
    )
    entries = [format_activity_micro_entry(row) for row in rows]
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(entries), "entries": entries}, ensure_ascii=True),
        summary=f"read {len(entries)} activity rows",
    )


async def _handle_recent_events_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    limit = _parse_bounded_int(args.get("limit"), default=15, minimum=1, maximum=20)
    events: list[dict[str, str]] = []
    if ctx.state is not None and hasattr(ctx.state, "get_recent_system_events"):
        events = ctx.state.get_recent_system_events(limit=limit)
    elif ctx.bus is not None and hasattr(ctx.bus, "get_recent_system_events"):
        events = ctx.bus.get_recent_system_events(limit=limit)
    formatted = [
        f"{ev.get('timestamp', '')} | {ev.get('event_name', '')} | {_clean_text(ev.get('summary', ''), max_len=140)}"
        for ev in events
    ]
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(formatted), "events": formatted}, ensure_ascii=True),
        summary=f"read {len(formatted)} recent events",
    )


async def _handle_contract_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action", "")).strip().lower()
    if action not in ("set", "complete", "cancel"):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Invalid contract action: {action!r}"}),
            summary=f"invalid contract action {action}",
        )

    state = ctx.state
    if action == "set":
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Goal must not be empty when setting contract."}), summary="empty goal")
        raw_kw = args.get("keywords")
        keywords = [str(k).strip() for k in raw_kw if str(k).strip()] if isinstance(raw_kw, list) else []
        if ctx.bus is not None:
            ctx.bus.emit_nowait(
                Event(
                    topic="state.contract.set",
                    payload={"goal": goal, "keywords": keywords},
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
        elif state is not None and hasattr(state, "set_contract"):
            state.set_contract(goal, keywords=keywords)
        if ctx.memory is not None and hasattr(ctx.memory, "log_activity"):
            await asyncio.to_thread(
                ctx.memory.log_activity,
                "contract_set",
                _clean_text(f"Set focus contract: {goal}", max_len=180),
                trigger_source="user_chat",
            )
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "action": "set", "goal": goal, "keywords": keywords}, ensure_ascii=True),
            summary=f"set contract: {_clean_text(goal, max_len=60)}",
        )

    if state is None or getattr(state, "active_contract", None) is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"No active focus contract to {action}."}),
            summary=f"no active contract to {action}",
        )
    goal_text = state.active_contract.goal
    completed = action == "complete"
    if ctx.bus is not None:
        ctx.bus.emit_nowait(
            Event(
                topic="state.contract.cleared",
                payload={"completed": completed, "goal": goal_text},
                source="brain_chat",
                priority=Priority.HIGH,
            )
        )
    elif hasattr(state, "clear_contract"):
        state.clear_contract()
    if ctx.memory is not None and hasattr(ctx.memory, "log_activity"):
        await asyncio.to_thread(
            ctx.memory.log_activity,
            "contract_complete" if completed else "contract_cancel",
            _clean_text(f"{'Completed' if completed else 'Cancelled'} focus contract: {goal_text}", max_len=180),
            trigger_source="user_chat",
        )
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "action": action, "goal": goal_text}, ensure_ascii=True),
        summary=f"{action} contract: {_clean_text(goal_text, max_len=60)}",
    )


async def _handle_screen_peek(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    state = ctx.state
    cur_win = getattr(state, "current_window", None) if state is not None else None
    privacy_active = bool(getattr(ctx.brain, "privacy_mode", False)) or (
        bool(getattr(state, "privacy_mode", False)) if state is not None else False
    )
    peek_enabled = bool(ctx.allow_screen_peek) and (
        bool(getattr(state, "allow_assistant_peek", True)) if state is not None else True
    )
    denylist = ctx.peek_denylist or _vision_mod.DEFAULT_PEEK_DENYLIST

    block_reason: str | None = None
    if not peek_enabled:
        block_reason = "screen peek disabled"
    elif privacy_active:
        block_reason = "privacy mode is on"
    elif state is not None and bool(getattr(state, "fullscreen_active", False)):
        block_reason = "fullscreen active"
    elif cur_win is not None and _vision_mod.check_sensitive_window(cur_win.title, cur_win.process, denylist=denylist) is not None:
        block_reason = "sensitive window"

    if block_reason is not None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "blocked": True, "reason": f"[SCREEN PEEK BLOCKED: {block_reason}]"}, ensure_ascii=True),
            summary=f"blocked ({block_reason})",
            denied=True,
        )

    cfg = ctx.brain.config if ctx.brain is not None else None
    max_dim = int(getattr(cfg, "vision_max_dimension", 1280))
    quality = int(getattr(cfg, "vision_jpeg_quality", 75))
    max_bytes = int(getattr(cfg, "vision_max_bytes", 350_000))
    reason = _clean_text(args.get("reason", "inspect screen"), max_len=120) or "inspect screen"

    try:
        captured = await asyncio.to_thread(
            _vision_mod.capture_screen_on_demand,
            target_hwnd=cur_win.hwnd if cur_win is not None else None,
            target_title=cur_win.title if cur_win is not None else "",
            max_dimension=max_dim,
            quality=quality,
            max_bytes=max_bytes,
        )
    except Exception as exc:
        logger.warning("screen_peek capture failed: %s", exc)
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "blocked": True, "reason": "[SCREEN PEEK BLOCKED: capture unavailable]"}, ensure_ascii=True),
            summary="capture unavailable",
        )

    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "reason": reason,
                "target_title": captured.target_title,
                "capture_scope": captured.capture_scope,
                "width": captured.width,
                "height": captured.height,
                "image_attached": True,
            },
            ensure_ascii=True,
        ),
        summary=f"captured {captured.capture_scope} ({captured.width}x{captured.height})",
        image_b64=captured.b64_jpeg,
    )


def register_builtin_tools(registry: ToolRegistry) -> None:
    """Register Phase 3-6 built-in capabilities on `registry`."""
    registry.register(
        ToolSpec(
            name="memory_list",
            description="List active long-term memories (optionally filtered by category).",
            parameters={
                "type": "object",
                "properties": {
                    "category": {
                        "type": ["string", "null"],
                        "enum": ["goals", "habits", "preferences", "running_jokes", "session_logs", "all", None],
                        "description": "Category filter or null for all.",
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": "Max rows to return (1..50).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_memory_list,
            mutating=False,
            worker_allowed=True,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="activity_log_read",
            description="Read recent assistant activity log entries (past edits, restores, tool calls, help turns).",
            parameters={
                "type": "object",
                "properties": {
                    "days": {"type": ["integer", "null"], "description": "Lookback window in days (1..30)."},
                    "action_type": {"type": ["string", "null"], "description": "Filter by action_type or null for all."},
                    "limit": {"type": ["integer", "null"], "description": "Max rows (1..50)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_activity_log_read,
            mutating=False,
            worker_allowed=True,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="recent_events_read",
            description="Read recent sanitized system events from the EventBus ring buffer.",
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": ["integer", "null"], "description": "Max events (1..20)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_recent_events_read,
            mutating=False,
            worker_allowed=True,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="screen_peek",
            description=(
                "Capture the active window or screen on demand ONLY for visual/UI issues. "
                "For code bugs, stack traces, logs, or git diffs, use dev_* tools instead."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Short 1-line reason for inspecting the screen."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_screen_peek,
            mutating=False,
            worker_allowed=False,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="memory_add",
            description="Save a durable user memory into SQLite.",
            parameters={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": list(_VALID_MEMORY_CATEGORIES),
                    },
                    "content": {"type": "string"},
                    "importance": {"type": ["integer", "null"], "description": "1..10 importance."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_memory_add,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="memory_forget",
            description="Soft-delete an active memory by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric memory ID to soft-delete."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_memory_forget,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="memory_supersede",
            description="Replace/update an active memory by ID while preserving history.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Active memory ID to replace."},
                    "content": {"type": "string", "description": "Updated memory content."},
                    "importance": {"type": ["integer", "null"], "description": "Optional updated importance (1..10)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_memory_supersede,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="memory_restore",
            description="Restore a previously soft-deleted memory by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Deleted memory ID to restore."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_memory_restore,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="memory_clear_category",
            description="Bulk soft-delete all active memories in a category (or 'all'). Requires user approval.",
            parameters={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": list(_VALID_CLEAR_CATEGORIES),
                    },
                },
            },
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=_handle_memory_clear_category,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="contract_manage",
            description="Set, complete, or cancel the active focus session contract.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["set", "complete", "cancel"]},
                    "goal": {"type": ["string", "null"], "description": "Focus goal when action='set'."},
                    "keywords": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional work keywords when action='set'.",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_contract_manage,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
