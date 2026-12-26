from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any

from core.bus import Event, Priority
from core.memory import format_activity_micro_entry
from core.projects.config import ProjectsConfig
from core.rsi.config import PROTECTED_SAFETY_PATHS, RSIConfig, _parse_cap_int
import core.self_model as _self_model_mod
from core.tools.artifact_tools import register_artifact_tools
from core.tools.mcp_client import MCP_AVAILABLE, parse_mcp_servers
from core.tools.python_interpreter import register_python_interpreter_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import WorkspaceManager
import core.vision as _vision_mod

logger = logging.getLogger(__name__)

_VALID_MEMORY_CATEGORIES: tuple[str, ...] = (
    "facts",
    "preferences",
    "goals",
    "projects",
    "entities",
    "decisions",
    "workflows",
    "habits",
    "running_jokes",
    "session_logs",
)
_LEGACY_FALLBACK_CATEGORY: dict[str, str] = {
    "facts": "preferences",
    "projects": "goals",
    "entities": "preferences",
    "decisions": "goals",
    "workflows": "preferences",
}
_VALID_CLEAR_CATEGORIES: tuple[str, ...] = (*_VALID_MEMORY_CATEGORIES, "all")
_VALID_SELF_INSPECT_SECTIONS: tuple[str, ...] = (
    "all",
    "capabilities",
    "vitality",
    "celestia",
    "state",
    "affect",
    "tools",
    "workspaces",
    "projects",
    "mcp",
    "worker",
    "budgets",
    "plugins",
    "rsi",
    "activity",
    "events",
)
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


async def _handle_memory_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    query = str(args.get("query") or "").strip()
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

    limit = _parse_bounded_int(args.get("limit"), default=20, minimum=1, maximum=50)
    scope = str(args.get("scope") or "").strip() or None

    if query:
        search_all_fn = getattr(ctx.memory, "search_all_memory", None)
        if callable(search_all_fn):
            try:
                res = await asyncio.to_thread(
                    search_all_fn,
                    query,
                    category=category,
                    scope=scope,
                    limit=limit,
                )
                if isinstance(res, Mapping):
                    return ToolResult(
                        ok=True,
                        output=json.dumps({"ok": True, "query": query, **dict(res)}, ensure_ascii=False),
                        summary=f"searched memory for '{query[:40]}'",
                    )
            except TypeError:
                try:
                    res = await asyncio.to_thread(search_all_fn, query, limit=limit)
                    if isinstance(res, Mapping):
                        return ToolResult(
                            ok=True,
                            output=json.dumps({"ok": True, "query": query, **dict(res)}, ensure_ascii=False),
                            summary=f"searched memory for '{query[:40]}'",
                        )
                except Exception:
                    pass
            except Exception:
                pass

        retrieve_fn = getattr(ctx.memory, "retrieve_on_demand", None)
        if callable(retrieve_fn):
            try:
                recs = await asyncio.to_thread(retrieve_fn, query, limit=limit)
                items = [
                    {
                        "id": int(getattr(r, "id", 0)),
                        "category": str(getattr(r, "category", "")),
                        "content": str(getattr(r, "content", "")),
                        "importance": int(getattr(r, "importance", 5)),
                        "pinned": bool(getattr(r, "pinned", False)),
                    }
                    for r in (recs or [])
                    if category is None or str(getattr(r, "category", "")) == category
                ]
                return ToolResult(
                    ok=True,
                    output=json.dumps({"ok": True, "query": query, "count": len(items), "memories": items}, ensure_ascii=False),
                    summary=f"matched {len(items)} memories for '{query[:40]}'",
                )
            except Exception:
                pass

    rows = await asyncio.to_thread(
        ctx.memory.list_active_compact,
        limit,
        categories=category,
    )
    items = [
        {"id": int(mid), "category": str(cat), "content": str(content)}
        for mid, cat, content in rows
        if not query or query.lower() in str(content).lower()
    ]
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(items), "memories": items}, ensure_ascii=False),
        summary=f"listed {len(items)} active memories",
    )


async def _handle_memory_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _handle_memory_search(
        {"query": "", "category": args.get("category"), "limit": args.get("limit") or 30},
        ctx,
    )


async def _handle_memory_add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    category = str(args.get("category") or "facts").strip().lower()
    if category not in _VALID_MEMORY_CATEGORIES:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Invalid memory category: {category!r}"}),
            summary=f"invalid category {category}",
        )
    content = str(args.get("content") or "").strip()
    if not content:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory content must not be empty."}), summary="empty content")

    importance = _parse_bounded_int(args.get("importance"), default=5, minimum=1, maximum=10)
    pinned = bool(args.get("pinned", False))
    scope = str(args.get("scope") or "").strip() or None

    def _do_add() -> Any:
        add_kw: dict[str, Any] = {
            "category": category,
            "content": content,
            "provenance": "user_explicit",
            "importance": importance,
        }
        try:
            if pinned:
                add_kw["pinned"] = True
            if scope:
                add_kw["scope"] = scope
            return ctx.memory.add_memory(**add_kw)
        except TypeError:
            return ctx.memory.add_memory(
                category=category,
                content=content,
                provenance="user_explicit",
                importance=importance,
            )
        except ValueError:
            fb_cat = _LEGACY_FALLBACK_CATEGORY.get(category, "preferences")
            return ctx.memory.add_memory(
                category=fb_cat,
                content=content,
                provenance="user_explicit",
                importance=importance,
            )

    rec = await asyncio.to_thread(_do_add)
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
            ensure_ascii=False,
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

    content = str(args.get("content") or "").strip()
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
            ensure_ascii=False,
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
            ensure_ascii=False,
        ),
        summary=f"restored #{mem_id}",
    )


async def _handle_memory_clear_category(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")

    category = str(args.get("category") or "").strip().lower()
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


async def _handle_memory_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "").strip().lower()
    if action == "add":
        return await _handle_memory_add(args, ctx)
    if action in ("update", "supersede"):
        return await _handle_memory_supersede(args, ctx)
    if action == "forget":
        return await _handle_memory_forget(args, ctx)
    if action == "restore":
        return await _handle_memory_restore(args, ctx)
    if action == "clear_category":
        return await _handle_memory_clear_category(args, ctx)
    if action == "pin":
        if ctx.memory is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory store unavailable."}), summary="memory unavailable")
        mem_id = _parse_pos_int(args.get("id"))
        if mem_id is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Valid id is required for action='pin'."}), summary="invalid id")
        pinned_val = True if args.get("pinned") is None else bool(args.get("pinned"))
        pin_fn = getattr(ctx.memory, "pin_memory", None)
        if callable(pin_fn):
            ok = bool(await asyncio.to_thread(pin_fn, mem_id, pinned_val))
            if ok:
                _notify_memory_mutated(ctx)
            return ToolResult(
                ok=ok,
                output=json.dumps({"ok": ok, "id": mem_id, "pinned": pinned_val}),
                summary=f"{'pinned' if pinned_val else 'unpinned'} memory #{mem_id}" if ok else f"memory #{mem_id} not found",
            )
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "pin_memory not supported on current MemoryStore."}), summary="pin unsupported")
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": f"Unknown memory_manage action: {action!r}"}),
        summary="invalid memory action",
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
    limit = _parse_bounded_int(args.get("limit"), default=15, minimum=1, maximum=50)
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

    if not peek_enabled:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "blocked": True, "reason": "[SCREEN PEEK BLOCKED: screen peek disabled]"}, ensure_ascii=True),
            summary="blocked (screen peek disabled)",
            denied=True,
        )
    if privacy_active:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "blocked": True, "reason": "[SCREEN PEEK BLOCKED: privacy mode is on]"}, ensure_ascii=True),
            summary="blocked (privacy mode is on)",
            denied=True,
        )

    cfg = ctx.brain.config if ctx.brain is not None else None
    max_dim = int(getattr(cfg, "vision_max_dimension", 2048))
    quality = int(getattr(cfg, "vision_jpeg_quality", 85))
    max_bytes = int(getattr(cfg, "vision_max_bytes", 800_000))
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
            output=json.dumps({"ok": False, "blocked": True, "reason": f"[SCREEN PEEK BLOCKED: {exc}]"}, ensure_ascii=True),
            summary="capture unavailable",
        )

    target_title = getattr(captured, "target_title", None) or getattr(captured, "window_title", "")
    capture_scope = getattr(captured, "capture_scope", "window")
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "reason": reason,
                "target_title": target_title,
                "capture_scope": capture_scope,
                "width": captured.width,
                "height": captured.height,
                "image_attached": True,
            },
            ensure_ascii=True,
        ),
        summary=f"captured {capture_scope} ({captured.width}x{captured.height})",
        image_b64=captured.b64_jpeg,
    )


def _resolve_worker_utc_now(ctx: ToolContext) -> datetime:
    now_provider = getattr(ctx.worker, "_now_utc_provider", None) if ctx.worker is not None else None
    raw = now_provider() if callable(now_provider) else datetime.now(timezone.utc)
    if raw.tzinfo is None:
        return raw.replace(tzinfo=timezone.utc)
    return raw.astimezone(timezone.utc)


def _inspect_tools_section(
    registry: ToolRegistry | None,
    global_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    _ = global_config
    if registry is None:
        return {
            "total": 0,
            "visible_to_llm": 0,
            "READ_ONLY": {"count": 0, "names": []},
            "SAFE_WRITE": {"count": 0, "names": []},
            "APPROVAL_REQUIRED": {"count": 0, "names": []},
            "by_source": {},
        }
    specs = [sp for sp in registry.list_specs(include_blocked=False) if not sp.hidden_from_llm]
    ro_names = sorted(sp.name for sp in specs if sp.tier == ToolTier.READ_ONLY)
    sw_names = sorted(sp.name for sp in specs if sp.tier == ToolTier.SAFE_WRITE)
    app_names = sorted(sp.name for sp in specs if sp.tier == ToolTier.APPROVAL_REQUIRED)
    by_source_raw: dict[str, list[str]] = {}
    for sp in specs:
        src = str(sp.source or "builtin").strip() or "builtin"
        by_source_raw.setdefault(src, []).append(sp.name)
    by_source = {src: sorted(names) for src, names in sorted(by_source_raw.items())}
    return {
        "total": len(registry.list_specs(include_blocked=False)),
        "visible_to_llm": len(specs),
        "READ_ONLY": {"count": len(ro_names), "names": ro_names},
        "SAFE_WRITE": {"count": len(sw_names), "names": sw_names},
        "APPROVAL_REQUIRED": {"count": len(app_names), "names": app_names},
        "by_source": by_source,
    }


def _inspect_workspaces_section(ctx: ToolContext) -> dict[str, Any]:
    ws_mgr = getattr(ctx, "workspace_manager", None)
    if ws_mgr is None and isinstance(ctx.global_config, Mapping):
        ws_mgr = WorkspaceManager.from_global_config(ctx.global_config)
    if ws_mgr is None:
        return {
            "aliases": [],
            "default_workspace": None,
            "active_workspace_path": getattr(ctx, "active_workspace_path", ""),
        }
    aliases = sorted(ws_mgr.list_workspaces().keys())
    resolved_alias, _ = ws_mgr.resolve_active_workspace(ctx.state)
    return {
        "aliases": aliases,
        "default_workspace": str(ws_mgr.default_workspace),
        "active_workspace": resolved_alias,
        "active_workspace_path": getattr(ctx, "active_workspace_path", ""),
    }


def _inspect_mcp_section(ctx: ToolContext, registry: ToolRegistry | None) -> dict[str, Any]:
    specs = registry.list_specs(include_blocked=False) if registry is not None else []
    mcp_mgr = getattr(ctx, "mcp_manager", None)
    servers_out: list[dict[str, Any]] = []
    if mcp_mgr is not None:
        configured = getattr(mcp_mgr, "configured_servers", {}) or {}
        active_names = set(getattr(mcp_mgr, "active_server_names", ()) or ())
        for srv_name in sorted(configured.keys()):
            cfg_obj = configured[srv_name]
            cached_count = sum(1 for sp in specs if sp.source == f"mcp:{srv_name}")
            default_tier = getattr(cfg_obj, "default_tier", ToolTier.SAFE_WRITE)
            tier_val = default_tier.value if isinstance(default_tier, ToolTier) else str(default_tier)
            servers_out.append(
                {
                    "name": str(srv_name),
                    "transport": str(getattr(cfg_obj, "transport", "stdio")),
                    "cached_tool_count": cached_count,
                    "status": "connected" if srv_name in active_names else "idle/lazy",
                    "default_tier": tier_val,
                }
            )
    else:
        for cfg_obj in sorted(parse_mcp_servers(ctx.global_config), key=lambda s: s.name):
            cached_count = sum(1 for sp in specs if sp.source == f"mcp:{cfg_obj.name}")
            servers_out.append(
                {
                    "name": cfg_obj.name,
                    "transport": cfg_obj.transport,
                    "cached_tool_count": cached_count,
                    "status": "idle/lazy",
                    "default_tier": cfg_obj.default_tier.value,
                }
            )
    return {
        "sdk_available": bool(MCP_AVAILABLE),
        "enabled_count": len(servers_out),
        "total_cached_tools": sum(int(srv["cached_tool_count"]) for srv in servers_out),
        "servers": servers_out,
    }


def _inspect_plugins_section(ctx: ToolContext) -> dict[str, Any]:
    raw_plugins = getattr(ctx, "loaded_plugins", None)
    keys: list[str] = []
    descriptions: dict[str, str] = {}
    if isinstance(raw_plugins, Mapping):
        keys = sorted(str(k).strip() for k in raw_plugins.keys() if str(k).strip())
        for k in keys:
            entry = raw_plugins.get(k)
            spec = getattr(entry, "spec", None)
            raw_desc = getattr(spec, "description", "") if spec is not None else ""
            clean_desc = _clean_text(raw_desc, max_len=160)
            if clean_desc:
                descriptions[k] = clean_desc
    senses = [k[6:] for k in keys if k.startswith("sense.")]
    rules = [k[5:] for k in keys if k.startswith("rule.")]
    reactions = [k[9:] for k in keys if k.startswith("reaction.")]
    raw_errors = getattr(ctx, "load_errors", ()) or ()
    clean_errors = [_clean_text(err, max_len=200) for err in raw_errors if str(err).strip()]
    return {
        "available": raw_plugins is not None,
        "total_loaded": len(keys),
        "senses": senses,
        "rules": rules,
        "reactions": reactions,
        "descriptions": descriptions,
        "load_error_count": len(clean_errors),
        "load_errors": clean_errors,
    }


async def _inspect_projects_section(
    ctx: ToolContext,
    registry: ToolRegistry | None,
    now_utc: datetime,
) -> dict[str, Any]:
    orch = getattr(ctx, "project_orchestrator", None)
    orch_cfg = getattr(orch, "config", None) if orch is not None else None
    proj_cfg = (
        orch_cfg
        if isinstance(orch_cfg, ProjectsConfig)
        else ProjectsConfig.from_global_config(ctx.global_config if isinstance(ctx.global_config, Mapping) else None)
    )
    installed = True if registry is None else (
        registry.get("project_run") is not None or registry.get("project_run_task") is not None
    )
    enabled = bool(proj_cfg.enabled)
    configured_roots = sorted(proj_cfg.roots.keys())
    is_busy = bool(orch.is_busy()) if orch is not None and callable(getattr(orch, "is_busy", None)) else False
    active_run_ids = (
        list(orch.active_run_ids())
        if orch is not None and callable(getattr(orch, "active_run_ids", None))
        else []
    )
    used_today = 0
    if ctx.memory is not None and hasattr(ctx.memory, "count_project_runs_since"):
        day_start_utc = now_utc.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        used_today = int(await asyncio.to_thread(ctx.memory.count_project_runs_since, day_start_utc))

    return {
        "installed": installed,
        "enabled": enabled,
        "configured": True,
        "status": "ready" if (installed and enabled) else "disabled",
        "configured_roots": configured_roots,
        "default_mode": str(proj_cfg.default_mode),
        "allow_auto_mode": bool(proj_cfg.allow_auto_mode),
        "max_concurrent_runs": int(proj_cfg.max_concurrent_runs),
        "orchestrator_available": orch is not None,
        "is_busy": is_busy,
        "active_run_ids": active_run_ids,
        "used_today": used_today,
    }


async def _inspect_rsi_section(ctx: ToolContext, now_utc: datetime) -> dict[str, Any]:
    raw_rsi_cfg = ctx.global_config.get("rsi", {}) if isinstance(ctx.global_config, Mapping) else {}
    if not isinstance(raw_rsi_cfg, Mapping):
        raw_rsi_cfg = {}
    orch = getattr(ctx, "rsi_orchestrator", None)
    deployer = getattr(ctx, "rsi_deployer", None)
    orch_cfg = getattr(orch, "config", None) if orch is not None else None
    fallback_cfg = RSIConfig.from_mapping(raw_rsi_cfg)
    enabled = bool(getattr(orch_cfg, "enabled", fallback_cfg.enabled))
    is_busy = bool(orch.is_busy()) if orch is not None and callable(getattr(orch, "is_busy", None)) else False
    active_run_ids = (
        list(orch.active_run_ids())
        if orch is not None and callable(getattr(orch, "active_run_ids", None))
        else []
    )
    merge_queue_obj = (
        getattr(orch, "merge_queue", None) or getattr(orch, "_merge_queue", None)
        if orch is not None
        else None
    )
    merge_queue_state = (
        merge_queue_obj.snapshot()
        if merge_queue_obj is not None and callable(getattr(merge_queue_obj, "snapshot", None))
        else None
    )
    used_today = {"total": 0, "self_diagnosis": 0, "user_request": 0}
    if ctx.memory is not None and hasattr(ctx.memory, "count_rsi_runs_today"):
        used_today["total"] = int(await asyncio.to_thread(ctx.memory.count_rsi_runs_today, now_utc=now_utc))
    return {
        "enabled": enabled,
        "target_branch": str(getattr(orch_cfg, "target_branch", fallback_cfg.target_branch) or "main"),
        "max_concurrent_runs": int(getattr(orch_cfg, "max_concurrent_runs", fallback_cfg.max_concurrent_runs)),
        "protected_safety_paths": list(PROTECTED_SAFETY_PATHS),
        "playbook_skill": "rsi-playbook",
        "orchestrator_available": orch is not None,
        "deployer_available": deployer is not None,
        "is_busy": is_busy,
        "active_run_ids": active_run_ids,
        "merge_queue": merge_queue_state,
        "used_today": used_today,
    }


def _inspect_vitality_section(ctx: ToolContext) -> dict[str, Any]:
    """Collect safe, live non-fatal status snapshots from v6–v10 engines attached to ctx.state."""
    state = ctx.state
    if state is None:
        return {"attached_engines": [], "engines": {}}

    engines: dict[str, Any] = {}
    attached: list[str] = []

    def _safe_call(name: str, fn: Any) -> None:
        try:
            res = fn()
            if res is not None:
                engines[name] = res
        except Exception as exc:
            engines[name] = {"ok": False, "error": _clean_text(str(exc), max_len=140)}

    def _get(attr: str) -> Any:
        obj = getattr(state, attr, None)
        if obj is not None:
            attached.append(attr)
        return obj

    immune = _get("immune_system")
    if immune is not None and hasattr(immune, "get_status"):
        def _immune_snap() -> dict[str, Any]:
            st = immune.get_status()
            return {
                "health_score": st.get("health_score"),
                "status": st.get("status"),
                "total_healed": st.get("total_healed"),
                "active_clusters": len(st.get("error_clusters") or ()),
                "recent_incidents": len(st.get("healed_incidents") or ()),
            }
        _safe_call("immune_system", _immune_snap)

    ouro = _get("ouroboros_engine")
    if ouro is not None and hasattr(ouro, "get_status"):
        def _ouro_snap() -> dict[str, Any]:
            st = ouro.get_status()
            last = st.get("last_cycle") if isinstance(st.get("last_cycle"), Mapping) else None
            return {
                "enabled": st.get("enabled"),
                "running": st.get("running"),
                "cadence_s": st.get("cadence_s"),
                "total_cycles": st.get("total_cycles"),
                "cumulative": st.get("cumulative"),
                "last_cycle_id": last.get("cycle_id") if last else None,
                "last_sentinel_score": last.get("sentinel_score") if last else None,
            }
        _safe_call("ouroboros_engine", _ouro_snap)

    hp = _get("heavenly_principles")
    if hp is not None and hasattr(hp, "get_status"):
        def _hp_snap() -> dict[str, Any]:
            st = hp.get_status()
            shades_summary = {
                sid: {
                    "name": sh.get("name"),
                    "status": sh.get("status"),
                    "mood_state": sh.get("mood_state"),
                    "merit_score": sh.get("merit_score"),
                    "stripped_authorities": sh.get("stripped_authorities"),
                }
                for sid, sh in (st.get("shades") or {}).items()
                if isinstance(sh, Mapping)
            }
            return {
                "auto_tribunal": st.get("auto_tribunal"),
                "shades": shades_summary,
                "recent_edicts": len(st.get("edicts") or ()),
            }
        _safe_call("heavenly_principles", _hp_snap)

    conclave = _get("shade_conclave")
    if conclave is not None and hasattr(conclave, "query_meetings"):
        def _conclave_snap() -> dict[str, Any]:
            q = conclave.query_meetings(limit=5)
            return {
                "stats": q.get("stats"),
                "recent_meetings": [
                    {"id": m.get("id"), "mode": m.get("mode"), "topic": m.get("topic"), "status": m.get("status")}
                    for m in (q.get("meetings") or ())
                ],
            }
        _safe_call("shade_conclave", _conclave_snap)

    tok_opt = _get("token_optimizer")
    if tok_opt is not None and hasattr(tok_opt, "get_stats"):
        _safe_call("token_optimizer", lambda: tok_opt.get_stats())

    gov = _get("compute_governor")
    if gov is not None and hasattr(gov, "get_status"):
        def _gov_snap() -> dict[str, Any]:
            telem = getattr(state, "telemetry_engine", None)
            st = gov.get_status(telemetry_engine=telem)
            return {
                "mode": st.get("mode"),
                "daily_budget_usd": st.get("daily_budget_usd"),
                "daily_spend_usd": st.get("daily_spend_usd"),
                "survival_active": st.get("survival_active"),
                "cache_hits": (st.get("cache") or {}).get("hits") if isinstance(st.get("cache"), Mapping) else st.get("cache_hits"),
            }
        _safe_call("compute_governor", _gov_snap)

    sent = _get("capability_sentinel")
    if sent is not None and hasattr(sent, "get_history"):
        def _sent_snap() -> dict[str, Any]:
            h = sent.get_history(limit=5)
            latest = h.get("latest") if isinstance(h.get("latest"), Mapping) else None
            return {
                "runs_count": len(h.get("runs") or ()),
                "latest_score": latest.get("score") if latest else None,
                "latest_passed": latest.get("passed") if latest else None,
                "latest_total": latest.get("total") if latest else None,
                "regression_detected": latest.get("regression_detected") if latest else False,
            }
        _safe_call("capability_sentinel", _sent_snap)

    evolver = _get("prompt_evolver")
    if evolver is not None and hasattr(evolver, "get_status"):
        def _ev_snap() -> dict[str, Any]:
            st = evolver.get_status()
            champs = st.get("champions") or []
            return {
                "domains": [c.get("domain") for c in champs if isinstance(c, Mapping)],
                "champion_count": len(champs),
                "total_generations": st.get("total_generations"),
            }
        _safe_call("prompt_evolver", _ev_snap)

    foresight = _get("foresight_engine")
    if foresight is not None:
        def _fs_snap() -> dict[str, Any]:
            if hasattr(foresight, "list_predictions"):
                preds = foresight.list_predictions(limit=5)
                return {"active_predictions": len(preds)}
            if hasattr(foresight, "get_status"):
                return dict(foresight.get_status())
            return {"attached": True}
        _safe_call("foresight_engine", _fs_snap)

    exp = _get("experience_engine")
    if exp is not None:
        def _exp_snap() -> dict[str, Any]:
            snap = exp.get_graph_snapshot(limit_nodes=25) if hasattr(exp, "get_graph_snapshot") else {}
            fixes = exp.list_fixes(limit=20) if hasattr(exp, "list_fixes") else []
            pbs = exp.list_playbooks(limit=20) if hasattr(exp, "list_playbooks") else []
            return {
                "graph_nodes": len(snap.get("nodes") or ()) if isinstance(snap, Mapping) else 0,
                "graph_edges": len(snap.get("edges") or ()) if isinstance(snap, Mapping) else 0,
                "learned_fixes": len(fixes),
                "playbooks": len(pbs),
            }
        _safe_call("experience_engine", _exp_snap)

    forge = _get("tool_forge")
    if forge is not None and hasattr(forge, "list_tools"):
        def _forge_snap() -> dict[str, Any]:
            items = forge.list_tools()
            return {
                "total_forged": len(items),
                "enabled_tools": [t.get("name") for t in items if isinstance(t, Mapping) and t.get("enabled", True)],
            }
        _safe_call("tool_forge", _forge_snap)

    missions = _get("mission_engine")
    if missions is not None and hasattr(missions, "list_missions"):
        def _mis_snap() -> dict[str, Any]:
            items = missions.list_missions()[:30]
            enabled = sum(1 for m in items if isinstance(m, Mapping) and m.get("status") == "active")
            return {"total_missions": len(items), "enabled_missions": enabled}
        _safe_call("mission_engine", _mis_snap)

    recall = _get("recall_engine")
    if recall is not None:
        def _rec_snap() -> dict[str, Any]:
            if hasattr(recall, "summarize_activity"):
                s = recall.summarize_activity(hours=24.0)
                return {
                    "snapshots_24h": s.get("total_snapshots", s.get("count")),
                    "top_apps": [a.get("app") if isinstance(a, Mapping) else str(a) for a in (s.get("top_apps") or ())[:5]],
                }
            return {"attached": True}
        _safe_call("recall_engine", _rec_snap)

    apps = _get("app_studio")
    if apps is not None and hasattr(apps, "list_apps"):
        _safe_call("app_studio", lambda: {"total_apps": len(apps.list_apps())})

    planner = _get("goal_planner")
    if planner is not None and hasattr(planner, "list_plans"):
        _safe_call("goal_planner", lambda: {"total_plans": len(planner.list_plans())})

    telem = _get("telemetry_engine")
    if telem is not None and hasattr(telem, "get_analytics"):
        def _tel_snap() -> dict[str, Any]:
            an = telem.get_analytics(hours=24.0)
            return {
                "calls_24h": an.get("total_calls"),
                "cost_24h_usd": an.get("total_cost_usd"),
                "avg_latency_ms": an.get("avg_latency_ms"),
            }
        _safe_call("telemetry_engine", _tel_snap)

    idx = _get("indexer")
    if idx is not None and hasattr(idx, "stats"):
        def _idx_snap() -> dict[str, Any]:
            st = idx.stats()
            return {
                "chunks": st.get("chunks", st.get("total_chunks")),
                "files": st.get("files", st.get("total_files")),
            }
        _safe_call("indexer", _idx_snap)

    teams = _get("team_coordinator")
    if teams is not None:
        _safe_call("team_coordinator", lambda: {"runs": len(teams.list_runs()) if hasattr(teams, "list_runs") else 0})

    wfs = _get("workflow_engine")
    if wfs is not None and hasattr(wfs, "list_workflows"):
        _safe_call("workflow_engine", lambda: {"total_workflows": len(wfs.list_workflows())})

    ckpts = _get("checkpoint_manager")
    if ckpts is not None and hasattr(ckpts, "list_checkpoints"):
        _safe_call("checkpoint_manager", lambda: {"total_checkpoints": len(ckpts.list_checkpoints())})

    remote = _get("remote_bridge")
    if remote is not None and hasattr(remote, "get_status"):
        def _rem_snap() -> dict[str, Any]:
            st = remote.get_status()
            return {
                "mobile_enabled": st.get("mobile_enabled"),
                "telegram_configured": st.get("telegram_configured"),
                "discord_configured": st.get("discord_configured"),
            }
        _safe_call("remote_bridge", _rem_snap)

    return {
        "attached_engines": sorted(set(attached)),
        "engines": engines,
    }


async def _handle_self_inspect(
    args: dict[str, Any],
    ctx: ToolContext,
    *,
    bound_registry: ToolRegistry | None = None,
) -> ToolResult:
    raw_section = args.get("section")
    section = str(raw_section).strip().lower() if raw_section is not None and not isinstance(raw_section, bool) else "all"
    if not section:
        section = "all"
    if section not in _VALID_SELF_INSPECT_SECTIONS:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Invalid section: {section!r}"}, ensure_ascii=True),
            summary=f"invalid section {section}",
        )

    eff_registry = ctx.registry if ctx.registry is not None else bound_registry
    want_all = section == "all"
    payload: dict[str, Any] = {"ok": True, "section": section}
    now_utc = _resolve_worker_utc_now(ctx)

    if want_all or section == "state":
        state = ctx.state
        privacy_mode = bool(getattr(ctx.brain, "privacy_mode", False)) or (
            bool(getattr(state, "privacy_mode", False)) if state is not None else False
        )
        raw_contract = getattr(state, "active_contract", None) if state is not None else None
        contract_info = (
            {
                "goal": str(getattr(raw_contract, "goal", "")),
                "keywords": list(getattr(raw_contract, "target_keywords", ()) or ()),
            }
            if raw_contract is not None
            else None
        )
        payload["state"] = {
            "privacy_mode": privacy_mode,
            "trust_mode": getattr(ctx, "trust_mode", "full_auto"),
            "allow_assistant_peek": bool(ctx.allow_screen_peek),
            "mood": str(getattr(state, "mood", "chill") or "chill") if state is not None else "chill",
            "active_contract": contract_info,
        }

    if want_all or section == "affect":
        digest_fn = getattr(_self_model_mod, "build_affective_self_digest", None)
        if callable(digest_fn):
            payload["affect"] = await asyncio.to_thread(digest_fn, state=ctx.state, memory=ctx.memory)
        else:
            payload["affect"] = {"mood": getattr(ctx.state, "mood", "chill") if ctx.state is not None else "chill"}

    if want_all or section == "tools":
        payload["tools"] = _inspect_tools_section(eff_registry, ctx.global_config)

    if want_all or section == "workspaces":
        payload["workspaces"] = _inspect_workspaces_section(ctx)

    if want_all or section == "mcp":
        payload["mcp"] = _inspect_mcp_section(ctx, eff_registry)

    if want_all or section == "worker":
        worker_cfg = getattr(ctx.worker, "config", None) if ctx.worker is not None else None
        raw_worker_cfg = ctx.global_config.get("worker", {}) if isinstance(ctx.global_config, Mapping) else {}
        if not isinstance(raw_worker_cfg, Mapping):
            raw_worker_cfg = {}
        job_counts = (
            await asyncio.to_thread(ctx.memory.count_jobs_by_status)
            if ctx.memory is not None and hasattr(ctx.memory, "count_jobs_by_status")
            else {"queued": 0, "running": 0, "completed": 0, "failed": 0, "cancelled": 0}
        )
        w_cap = _parse_cap_int(
            getattr(worker_cfg, "max_worker_jobs_per_day", raw_worker_cfg.get("max_worker_jobs_per_day", -1)),
            -1,
        )
        payload["worker"] = {
            "enabled": bool(getattr(worker_cfg, "enabled", raw_worker_cfg.get("enabled", True))),
            "max_worker_jobs_per_day": w_cap,
            "jobs": job_counts,
        }

    if want_all or section == "budgets":
        active_mem_count = (
            int(await asyncio.to_thread(ctx.memory.count_active_memories))
            if ctx.memory is not None and hasattr(ctx.memory, "count_active_memories")
            else 0
        )
        payload["budgets"] = {"active_memories": active_mem_count}

    if want_all or section == "plugins":
        payload["plugins"] = _inspect_plugins_section(ctx)

    if want_all or section == "rsi":
        payload["rsi"] = await _inspect_rsi_section(ctx, now_utc)

    if want_all or section == "projects":
        payload["projects"] = await _inspect_projects_section(ctx, eff_registry, now_utc)

    if section == "activity":
        act_res = await _handle_activity_log_read({"days": 7, "limit": 25}, ctx)
        payload["activity"] = json.loads(act_res.output)

    if section == "events":
        ev_res = await _handle_recent_events_read({"limit": 20}, ctx)
        payload["events"] = json.loads(ev_res.output)

    if want_all or section in ("vitality", "celestia"):
        vit = await asyncio.to_thread(_inspect_vitality_section, ctx)
        payload["vitality"] = vit
        if section == "celestia":
            payload["celestia"] = vit

    if want_all or section == "capabilities":
        cat_fn = getattr(_self_model_mod, "build_capabilities_catalog", None)
        if callable(cat_fn):
            projects_info = payload.get("projects") or await _inspect_projects_section(ctx, eff_registry, now_utc)
            workspaces_info = payload.get("workspaces") or _inspect_workspaces_section(ctx)
            mcp_info = payload.get("mcp") or _inspect_mcp_section(ctx, eff_registry)
            try:
                payload["capabilities"] = cat_fn(
                    eff_registry,
                    ctx.global_config,
                    getattr(ctx, "loaded_plugins", None),
                    projects_info=projects_info,
                    pc_info={"installed": True, "status": "ready"},
                    mcp_info=mcp_info,
                    worker_info=payload.get("worker"),
                    rsi_info=payload.get("rsi"),
                    workspaces_info=workspaces_info,
                    state_info=payload.get("state"),
                )
            except Exception:
                payload["capabilities"] = {"status": "ready"}

    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=True, sort_keys=True),
        summary=f"inspected {section}",
    )


def register_builtin_tools(registry: ToolRegistry) -> None:
    """Register core built-in memory, inspection, persona, python_exec, and artifact_publish tools."""
    # Ensure flagship Python Code Interpreter and Live Canvas Artifact tools are always registered
    if registry.get("python_exec") is None:
        register_python_interpreter_tools(registry)
    if registry.get("artifact_publish") is None:
        register_artifact_tools(registry)
    if registry.get("tool_evolution_migrate") is None:
        from core.tools.evolution.registry import register_tool_evolution_tools
        register_tool_evolution_tools(registry)

    registry.register(
        ToolSpec(
            name="memory_search",
            description="Search Kiri's long-term memory (hybrid semantic + keyword search) or list active memories by category.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": ["string", "null"],
                        "description": "Search query text, or null/empty to list active memories.",
                    },
                    "category": {
                        "type": ["string", "null"],
                        "enum": [*_VALID_MEMORY_CATEGORIES, "all", None],
                        "description": "Optional category filter.",
                    },
                    "scope": {
                        "type": ["string", "null"],
                        "description": "Optional workspace/project scope filter.",
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": "Max rows to return (1..50, default 20).",
                    },
                },
                "required": [],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_memory_search,
            mutating=False,
            worker_allowed=True,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="memory_manage",
            description="Add, update, pin/unpin, forget (soft-delete), restore, or bulk-clear durable user memories in SQLite.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["add", "update", "pin", "forget", "restore", "clear_category"],
                    },
                    "id": {
                        "type": ["integer", "null"],
                        "description": "Target memory ID (required for update, pin, forget, restore).",
                    },
                    "category": {
                        "type": ["string", "null"],
                        "enum": [*_VALID_CLEAR_CATEGORIES, None],
                        "description": "Category for action='add' or 'clear_category'.",
                    },
                    "content": {
                        "type": ["string", "null"],
                        "description": "Memory text for action='add' or 'update'.",
                    },
                    "importance": {
                        "type": ["integer", "null"],
                        "description": "Importance 1..10 (default 5).",
                    },
                    "pinned": {
                        "type": ["boolean", "null"],
                        "description": "Pin state for action='add' or 'pin'.",
                    },
                    "scope": {
                        "type": ["string", "null"],
                        "description": "Optional workspace/project scope.",
                    },
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_memory_manage,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="contract_manage",
            description="Set, complete, or cancel an explicit user-requested focus session contract.",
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
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_contract_manage,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )

    async def _self_inspect_handler(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _handle_self_inspect(args, ctx, bound_registry=registry)

    async def _handle_persona_configure(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.state is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Companion state unavailable."}), summary="state unavailable")
        patch: dict[str, Any] = {}
        settings_keys = (
            "assistant_name",
            "user_name",
            "user_honorific",
            "relationship_dynamic",
            "persona_intensity",
            "outfit_roleplay_strength",
            "allow_emotes",
            "response_length",
            "proactivity_level",
            "custom_instructions",
            "voice_enabled",
            "voice_hotkey",
            "voice_rate",
            "voice_pitch",
            "fast_model",
            "agent_model",
        )
        for k in settings_keys:
            if k in args and args[k] is not None:
                patch[k] = args[k]

        changed_parts: list[str] = []
        if patch and hasattr(ctx.state, "set_persona_settings"):
            ctx.state.set_persona_settings(patch, persist_file=True)
            changed_parts.extend(patch.keys())
            if ctx.bus is not None:
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.persona_settings.set",
                        payload={"settings": ctx.state.persona_settings.to_dict(), "reason": "tool_persona_configure"},
                        source="tool_persona_configure",
                        priority=Priority.HIGH,
                    )
                )

        raw_p = args.get("personality")
        if isinstance(raw_p, str) and raw_p.strip():
            if ctx.state.set_personality(raw_p.strip(), reason="tool_persona_configure"):
                changed_parts.append(f"personality={ctx.state.personality}")
            if ctx.bus is not None:
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.personality.set",
                        payload={"personality": ctx.state.personality, "reason": "tool_persona_configure"},
                        source="tool_persona_configure",
                        priority=Priority.HIGH,
                    )
                )

        raw_o = args.get("outfit")
        if isinstance(raw_o, str) and raw_o.strip():
            if ctx.state.set_outfit(raw_o.strip(), reason="tool_persona_configure"):
                changed_parts.append(f"outfit={ctx.state.outfit}")
            if ctx.bus is not None:
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.outfit.set",
                        payload={"outfit": ctx.state.outfit, "reason": "tool_persona_configure"},
                        source="tool_persona_configure",
                        priority=Priority.HIGH,
                    )
                )

        if ctx.memory is not None and hasattr(ctx.memory, "save_runtime_state") and hasattr(ctx.state, "to_runtime_snapshot"):
            await asyncio.to_thread(ctx.memory.save_runtime_state, ctx.state.to_runtime_snapshot())

        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "personality": getattr(ctx.state, "personality", "normal"),
                    "outfit": getattr(ctx.state, "outfit", "casual"),
                    "persona_settings": ctx.state.persona_settings.to_dict() if hasattr(ctx.state, "persona_settings") else {},
                    "updated": changed_parts,
                },
                ensure_ascii=False,
            ),
            summary=f"updated persona ({', '.join(changed_parts) or 'synced'})",
        )

    registry.register(
        ToolSpec(
            name="persona_configure",
            description=(
                "Live-update Kiri's Persona, Voice & Model preferences from chat (personality, outfit, assistant_name, "
                "user_name, response_length, proactivity_level, custom_instructions, voice_enabled, fast_model, agent_model)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "personality": {"type": ["string", "null"]},
                    "outfit": {"type": ["string", "null"]},
                    "assistant_name": {"type": ["string", "null"]},
                    "user_name": {"type": ["string", "null"]},
                    "user_honorific": {"type": ["string", "null"]},
                    "relationship_dynamic": {"type": ["string", "null"]},
                    "persona_intensity": {"type": ["string", "null"], "enum": ["subtle", "standard", "full", "maximum", None]},
                    "outfit_roleplay_strength": {"type": ["string", "null"], "enum": ["off", "subtle", "full", None]},
                    "allow_emotes": {"type": ["boolean", "null"]},
                    "response_length": {"type": ["string", "null"], "enum": ["concise", "natural", "detailed", None]},
                    "proactivity_level": {"type": ["number", "null"]},
                    "custom_instructions": {"type": ["string", "null"]},
                    "voice_enabled": {"type": ["boolean", "null"]},
                    "fast_model": {"type": ["string", "null"]},
                    "agent_model": {"type": ["string", "null"]},
                },
                "required": [],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_persona_configure,
            mutating=True,
            worker_allowed=False,
            source="builtin",
        )
    )
    registry.register(
        ToolSpec(
            name="self_inspect",
            description=(
                "Inspect Kiri's live runtime capabilities, registered tools, workspaces, projects, MCP servers, "
                "background worker, RSI status, plugins, recent activity log, or system events."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "section": {
                        "type": ["string", "null"],
                        "enum": [*_VALID_SELF_INSPECT_SECTIONS, None],
                        "description": "Section to inspect (defaults to 'all').",
                    },
                },
                "required": [],
            },
            tier=ToolTier.READ_ONLY,
            handler=_self_inspect_handler,
            mutating=False,
            worker_allowed=True,
            source="builtin",
        )
    )

    # Hidden backward-compatible aliases so internal Python callers & tests never break
    registry.register(ToolSpec(name="memory_list", description="Alias for memory_search.", parameters={"type": "object", "properties": {"category": {"type": ["string", "null"]}, "limit": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_memory_list, mutating=False, worker_allowed=True, source="builtin", hidden_from_llm=True))
    registry.register(ToolSpec(name="memory_add", description="Alias for memory_manage(action='add').", parameters={"type": "object", "properties": {"category": {"type": "string"}, "content": {"type": "string"}, "importance": {"type": ["integer", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_memory_add, mutating=True, worker_allowed=False, source="builtin", hidden_from_llm=True))
    registry.register(ToolSpec(name="memory_forget", description="Alias for memory_manage(action='forget').", parameters={"type": "object", "properties": {"id": {"type": "integer"}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_memory_forget, mutating=True, worker_allowed=False, source="builtin", hidden_from_llm=True))
    registry.register(ToolSpec(name="memory_supersede", description="Alias for memory_manage(action='update').", parameters={"type": "object", "properties": {"id": {"type": "integer"}, "content": {"type": "string"}, "importance": {"type": ["integer", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_memory_supersede, mutating=True, worker_allowed=False, source="builtin", hidden_from_llm=True))
    registry.register(ToolSpec(name="memory_restore", description="Alias for memory_manage(action='restore').", parameters={"type": "object", "properties": {"id": {"type": "integer"}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_memory_restore, mutating=True, worker_allowed=False, source="builtin", hidden_from_llm=True))
    registry.register(ToolSpec(name="memory_clear_category", description="Alias for memory_manage(action='clear_category').", parameters={"type": "object", "properties": {"category": {"type": "string"}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_memory_clear_category, mutating=True, worker_allowed=False, source="builtin", hidden_from_llm=True))
    registry.register(ToolSpec(name="activity_log_read", description="Alias for self_inspect(section='activity').", parameters={"type": "object", "properties": {"days": {"type": ["integer", "null"]}, "action_type": {"type": ["string", "null"]}, "limit": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_activity_log_read, mutating=False, worker_allowed=True, source="builtin", hidden_from_llm=True))
    registry.register(ToolSpec(name="recent_events_read", description="Alias for self_inspect(section='events').", parameters={"type": "object", "properties": {"limit": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_recent_events_read, mutating=False, worker_allowed=True, source="builtin", hidden_from_llm=True))
    registry.register(ToolSpec(name="screen_peek", description="Alias for screen_capture.", parameters={"type": "object", "properties": {"reason": {"type": ["string", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_screen_peek, mutating=False, worker_allowed=False, source="builtin", untrusted_output=False, hidden_from_llm=True))
