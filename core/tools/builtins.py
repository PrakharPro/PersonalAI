from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import re
from collections.abc import Mapping
from typing import Any

import core.vision as _vision_mod
from core.bus import Event, Priority
from core.memory import format_activity_micro_entry
from core.offpeak import is_deepseek_offpeak, next_offpeak_utc
from core.projects.config import ProjectsConfig
from core.rsi.config import PROTECTED_SAFETY_PATHS, RSIConfig, _parse_cap_int
from core.self_model import build_affective_self_digest, build_capabilities_catalog
from core.tools.dev_runner import load_dev_presets
from core.tools.mcp_client import MCP_AVAILABLE, parse_mcp_servers
from core.tools.pc_awareness import PCJail
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import WorkspaceManager

logger = logging.getLogger(__name__)

_VALID_MEMORY_CATEGORIES: tuple[str, ...] = (
    "goals",
    "habits",
    "preferences",
    "running_jokes",
    "session_logs",
)
_VALID_CLEAR_CATEGORIES: tuple[str, ...] = (*_VALID_MEMORY_CATEGORIES, "all")
_VALID_SELF_INSPECT_SECTIONS: tuple[str, ...] = (
    "all",
    "capabilities",
    "state",
    "affect",
    "tools",
    "workspaces",
    "pc_awareness",
    "projects",
    "mcp",
    "worker",
    "budgets",
    "plugins",
    "rsi",
)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DOTENV_RE = re.compile(r"\.env\b", flags=re.IGNORECASE)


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
    if registry is None:
        return {
            "total": 0,
            "READ_ONLY": {"count": 0, "names": []},
            "SAFE_WRITE": {"count": 0, "names": []},
            "APPROVAL_REQUIRED": {"count": 0, "names": []},
            "by_source": {},
            "dev_check_presets": [],
            "dynamic_tier_notes": {},
        }
    specs = registry.list_specs(include_blocked=False)
    ro_names = sorted(sp.name for sp in specs if sp.tier == ToolTier.READ_ONLY)
    sw_names = sorted(sp.name for sp in specs if sp.tier == ToolTier.SAFE_WRITE)
    app_names = sorted(sp.name for sp in specs if sp.tier == ToolTier.APPROVAL_REQUIRED)
    by_source_raw: dict[str, list[str]] = {}
    for sp in specs:
        src = str(sp.source or "builtin").strip() or "builtin"
        by_source_raw.setdefault(src, []).append(sp.name)
    by_source = {src: sorted(names) for src, names in sorted(by_source_raw.items())}

    dev_check_presets: list[dict[str, Any]] = []
    if registry.get("dev_run_check") is not None:
        presets = load_dev_presets(global_config)
        for p_name in sorted(presets.keys()):
            preset = presets[p_name]
            dev_check_presets.append(
                {
                    "name": preset.name,
                    "read_only": bool(preset.read_only_check),
                    "auto_approve": bool(preset.auto_approve),
                    "supports_target": bool(preset.supports_target),
                }
            )

    dynamic_notes: dict[str, str] = {}
    for sp in specs:
        if sp.tier_resolver is not None:
            if sp.name == "dev_run_check":
                dynamic_notes[sp.name] = (
                    "READ_ONLY for auto_approve+read_only_check presets; "
                    "APPROVAL_REQUIRED otherwise."
                )
            elif sp.name == "project_run_task":
                dynamic_notes[sp.name] = (
                    "READ_ONLY for mode='plan'; APPROVAL_REQUIRED for 'accept-edits', 'auto', or default mode."
                )
            elif sp.name == "project_continue_task":
                dynamic_notes[sp.name] = (
                    "READ_ONLY when mode='plan' is explicitly requested; "
                    "APPROVAL_REQUIRED otherwise (including inherited mode)."
                )
            else:
                dynamic_notes[sp.name] = f"Dynamic tier resolver (default={sp.tier.value})."
    if sw_names:
        dynamic_notes["SAFE_WRITE"] = (
            "Auto-executed only on untainted user_explicit turns; "
            "excluded from worker scope and blocked when session_tainted=True."
        )
    return {
        "total": len(specs),
        "READ_ONLY": {"count": len(ro_names), "names": ro_names},
        "SAFE_WRITE": {"count": len(sw_names), "names": sw_names},
        "APPROVAL_REQUIRED": {"count": len(app_names), "names": app_names},
        "by_source": by_source,
        "dev_check_presets": dev_check_presets,
        "dynamic_tier_notes": dynamic_notes,
    }


def _inspect_workspaces_section(ctx: ToolContext) -> dict[str, Any]:
    ws_mgr = getattr(ctx, "workspace_manager", None)
    if ws_mgr is None and isinstance(ctx.global_config, Mapping):
        agent_cfg = ctx.global_config.get("agent", {})
        if isinstance(agent_cfg, Mapping) and isinstance(agent_cfg.get("workspaces"), Mapping):
            ws_mgr = WorkspaceManager.from_global_config(ctx.global_config)
    if ws_mgr is None:
        return {
            "aliases": [],
            "default_workspace": None,
            "override": None,
            "active_workspace": None,
            "resolution_note": "workspace manager unavailable",
        }
    aliases = sorted(ws_mgr.list_workspaces().keys())
    resolved_alias, amb_err = ws_mgr.resolve_active_workspace(ctx.state)
    override = getattr(ctx.state, "active_workspace_override", None) if ctx.state is not None else None
    return {
        "aliases": aliases,
        "default_workspace": str(ws_mgr.default_workspace),
        "override": override,
        "active_workspace": resolved_alias,
        "resolution_note": amb_err,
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
            default_tier = getattr(cfg_obj, "default_tier", ToolTier.APPROVAL_REQUIRED)
            tier_val = default_tier.value if isinstance(default_tier, ToolTier) else str(default_tier)
            ro_tools = getattr(cfg_obj, "read_only_tools", ()) or ()
            servers_out.append(
                {
                    "name": str(srv_name),
                    "transport": str(getattr(cfg_obj, "transport", "stdio")),
                    "cached_tool_count": cached_count,
                    "status": "connected" if srv_name in active_names else "idle/lazy",
                    "default_tier": tier_val,
                    "allow_remote": bool(getattr(cfg_obj, "allow_remote", False)),
                    "read_only_tool_count": len(ro_tools),
                    "untrusted_output": bool(getattr(cfg_obj, "untrusted_output", True)),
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
                    "allow_remote": bool(cfg_obj.allow_remote),
                    "read_only_tool_count": len(cfg_obj.read_only_tools),
                    "untrusted_output": bool(getattr(cfg_obj, "untrusted_output", True)),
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
            clean_desc = _DOTENV_RE.sub("secret files", _clean_text(raw_desc, max_len=160))
            if clean_desc:
                descriptions[k] = clean_desc
    elif raw_plugins is not None:
        try:
            keys = sorted(str(k).strip() for k in raw_plugins if str(k).strip())
        except TypeError:
            keys = []
    senses = [k[6:] for k in keys if k.startswith("sense.")]
    rules = [k[5:] for k in keys if k.startswith("rule.")]
    reactions = [k[9:] for k in keys if k.startswith("reaction.")]
    other = [k for k in keys if not k.startswith(("sense.", "rule.", "reaction."))]
    raw_errors = getattr(ctx, "load_errors", ()) or ()
    clean_errors = [_clean_text(err, max_len=200) for err in raw_errors if str(err).strip()]
    return {
        "available": raw_plugins is not None,
        "total_loaded": len(keys),
        "senses": senses,
        "rules": rules,
        "reactions": reactions,
        "other": other,
        "descriptions": descriptions,
        "load_error_count": len(clean_errors),
        "load_errors": clean_errors,
    }


def _inspect_pc_awareness_section(
    ctx: ToolContext,
    registry: ToolRegistry | None,
) -> dict[str, Any]:
    jail = PCJail.from_global_config(ctx.global_config)
    app_usage_reg = True if registry is None else (registry.get("pc_usage_summary") is not None)
    fs_reg = True if registry is None else (registry.get("pc_list_dir") is not None)
    installed = bool(app_usage_reg or fs_reg)
    raw_plugins = getattr(ctx, "loaded_plugins", None)
    tracker_loaded: bool | None = None
    if isinstance(raw_plugins, Mapping):
        tracker_loaded = "rule.app_usage_tracker" in raw_plugins
    elif raw_plugins is not None:
        try:
            tracker_loaded = "rule.app_usage_tracker" in set(str(k) for k in raw_plugins)
        except TypeError:
            tracker_loaded = None

    configured_roots = list(jail.configured_aliases)
    rejected_roots = sorted(jail._rejected.keys())
    pc_roots_configured = bool(configured_roots)
    if not installed:
        status = "disabled"
        setup_note = "PC awareness tools are not registered."
    elif pc_roots_configured:
        status = "ready"
        setup_note = "pc_usage_summary and read-only pc_* folder browsing are ready."
    else:
        status = "usage_only_pc_roots_unconfigured"
        setup_note = (
            "pc_usage_summary is ready; pc_* folder browsing is installed but requires "
            "[agent.pc_roots] aliases in plugins.toml."
        )
    return {
        "installed": installed,
        "app_usage_tool_registered": app_usage_reg,
        "app_usage_tracker_loaded": tracker_loaded,
        "filesystem_tools_registered": fs_reg,
        "pc_roots_configured": pc_roots_configured,
        "configured_pc_roots": configured_roots,
        "rejected_pc_roots": rejected_roots,
        "status": status,
        "setup_note": setup_note,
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
    installed = True if registry is None else (registry.get("project_list_roots") is not None)
    enabled = bool(proj_cfg.enabled)
    configured_roots = sorted(proj_cfg.roots.keys())
    rejected_roots = sorted(proj_cfg.rejected_roots.keys())
    configured = bool(configured_roots)

    if not (installed and enabled):
        status = "disabled"
        setup_note = "Projects (agy) is disabled in plugins.toml or project tools are not registered."
    elif configured:
        status = "ready"
        setup_note = (
            "Projects (agy) is ready; use project_list_roots for live CLI preflight, "
            "project_create (approval required) to create/adopt folders, and project_run_task for async runs."
        )
    else:
        status = "installed_unconfigured"
        setup_note = (
            "project_* tools, Approval Cards, and live progress/Cancel UI are installed, "
            "but [projects.roots] has no parent folders configured in plugins.toml."
        )

    is_busy = bool(orch.is_busy()) if orch is not None and callable(getattr(orch, "is_busy", None)) else False
    active_run_ids = (
        list(orch.active_run_ids())
        if orch is not None and callable(getattr(orch, "active_run_ids", None))
        else []
    )

    registered_projects: list[dict[str, Any]] = []
    used_today = 0
    recent_runs: list[dict[str, Any]] = []
    if ctx.memory is not None:
        if hasattr(ctx.memory, "list_projects"):
            proj_rows = await asyncio.to_thread(ctx.memory.list_projects, limit=25)
            for p in proj_rows:
                pid = int(p["id"])
                registered_projects.append(
                    {
                        "id": pid,
                        "workspace_alias": f"project_{pid}",
                        "root_alias": str(p.get("root_alias", "")),
                        "slug": _clean_text(p.get("slug", ""), max_len=64),
                        "active_run_id": p.get("active_run_id"),
                    }
                )
        if hasattr(ctx.memory, "count_project_runs_since"):
            day_start_utc = now_utc.astimezone(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            used_today = int(
                await asyncio.to_thread(ctx.memory.count_project_runs_since, day_start_utc)
            )
        if hasattr(ctx.memory, "list_project_runs"):
            run_rows = await asyncio.to_thread(ctx.memory.list_project_runs, limit=5)
            for r in run_rows:
                recent_runs.append(
                    {
                        "id": int(r["id"]),
                        "project_id": int(r["project_id"]),
                        "mode": str(r.get("mode", "")),
                        "status": str(r.get("status", "")),
                        "summary": _DOTENV_RE.sub(
                            "secret files",
                            _clean_text(r.get("summary") or "", max_len=120),
                        ),
                    }
                )

    max_per_day = int(proj_cfg.max_project_runs_per_day)
    return {
        "installed": installed,
        "enabled": enabled,
        "configured": configured,
        "status": status,
        "transport": str(proj_cfg.transport),
        "configured_roots": configured_roots,
        "rejected_roots": rejected_roots,
        "default_root": str(proj_cfg.default_root or ""),
        "default_mode": str(proj_cfg.default_mode),
        "allow_auto_mode": bool(proj_cfg.allow_auto_mode),
        "exclusive_with_rsi": bool(proj_cfg.exclusive_with_rsi),
        "max_concurrent_runs": int(proj_cfg.max_concurrent_runs),
        "max_project_runs_per_day": max_per_day,
        "unlimited": bool(max_per_day < 0),
        "policy": {
            "allow_test_commands": bool(proj_cfg.policy.allow_test_commands),
            "allow_web_read": bool(proj_cfg.policy.allow_web_read),
            "extra_allow": list(proj_cfg.policy.extra_allow),
            "extra_deny": list(proj_cfg.policy.extra_deny),
        },
        "orchestrator_available": orch is not None,
        "is_busy": is_busy,
        "active_run_ids": active_run_ids,
        "registered_projects": registered_projects,
        "used_today": used_today,
        "recent_runs": recent_runs,
        "setup_note": setup_note,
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
    auto_diagnose_offpeak = bool(
        getattr(orch_cfg, "auto_diagnose_offpeak", fallback_cfg.auto_diagnose_offpeak)
    )
    max_rsi_runs = int(getattr(orch_cfg, "max_rsi_runs_per_day", fallback_cfg.max_rsi_runs_per_day))
    caps = {
        "max_rsi_runs_per_day": max_rsi_runs,
        "max_auto_rsi_runs_per_day": int(
            getattr(orch_cfg, "max_auto_rsi_runs_per_day", fallback_cfg.max_auto_rsi_runs_per_day)
        ),
        "max_user_rsi_runs_per_day": int(
            getattr(orch_cfg, "max_user_rsi_runs_per_day", fallback_cfg.max_user_rsi_runs_per_day)
        ),
        "max_diagnosis_attempts_per_day": int(
            getattr(orch_cfg, "max_diagnosis_attempts_per_day", fallback_cfg.max_diagnosis_attempts_per_day)
        ),
        "max_daily_rsi_tokens": int(
            getattr(orch_cfg, "max_daily_rsi_tokens", fallback_cfg.max_daily_rsi_tokens)
        ),
        "max_daily_rsi_cost_usd": float(
            getattr(orch_cfg, "max_daily_rsi_cost_usd", fallback_cfg.max_daily_rsi_cost_usd)
        ),
        "max_curiosity_wonderings_per_day": _parse_cap_int(
            getattr(orch_cfg, "max_curiosity_wonderings_per_day", fallback_cfg.max_curiosity_wonderings_per_day),
            1,
        ),
        "max_curiosity_tokens_per_day": _parse_cap_int(
            getattr(orch_cfg, "max_curiosity_tokens_per_day", fallback_cfg.max_curiosity_tokens_per_day),
            4000,
        ),
        "max_plan_turns": _parse_cap_int(
            getattr(orch_cfg, "max_plan_turns", fallback_cfg.max_plan_turns),
            2,
        ),
        "max_repair_turns": _parse_cap_int(
            getattr(orch_cfg, "max_repair_turns", fallback_cfg.max_repair_turns),
            1,
        ),
        "cooldown_minutes": max(0, _parse_cap_int(getattr(orch_cfg, "cooldown_minutes", fallback_cfg.cooldown_minutes), 180)),
        "unlimited": bool(max_rsi_runs < 0),
    }
    target_branch = str(getattr(orch_cfg, "target_branch", fallback_cfg.target_branch) or "main").strip() or "main"
    auto_checkout_target = bool(
        getattr(orch_cfg, "auto_checkout_target_branch", fallback_cfg.auto_checkout_target_branch)
    )
    allow_untracked = bool(getattr(orch_cfg, "allow_untracked_files", fallback_cfg.allow_untracked_files))
    land_user_requests = bool(
        getattr(orch_cfg, "land_user_requests_on_target_branch", fallback_cfg.land_user_requests_on_target_branch)
    )
    require_offpeak_diag = bool(
        getattr(orch_cfg, "require_offpeak_for_self_diagnosis", fallback_cfg.require_offpeak_for_self_diagnosis)
    )
    is_busy = bool(orch.is_busy()) if orch is not None and callable(getattr(orch, "is_busy", None)) else False
    active_run_id = getattr(orch, "_active_run_id", None) if is_busy else None
    active_stage = getattr(orch, "_active_stage", None) if is_busy else None
    active_run_ids = (
        list(orch.active_run_ids())
        if orch is not None and callable(getattr(orch, "active_run_ids", None))
        else ([active_run_id] if active_run_id is not None else [])
    )
    merge_queue_obj = getattr(orch, "_merge_queue", None) if orch is not None else None
    merge_queue_state = (
        merge_queue_obj.snapshot()
        if merge_queue_obj is not None and callable(getattr(merge_queue_obj, "snapshot", None))
        else None
    )

    used_today = {"total": 0, "self_diagnosis": 0, "user_request": 0}
    recent_runs: list[dict[str, Any]] = []
    if ctx.memory is not None and hasattr(ctx.memory, "count_rsi_runs_today"):
        used_today = {
            "total": int(await asyncio.to_thread(ctx.memory.count_rsi_runs_today, now_utc=now_utc)),
            "self_diagnosis": int(
                await asyncio.to_thread(ctx.memory.count_rsi_runs_today, trigger_source="self_diagnosis", now_utc=now_utc)
            ),
            "user_request": int(
                await asyncio.to_thread(ctx.memory.count_rsi_runs_today, trigger_source="user_request", now_utc=now_utc)
            ),
        }
    if ctx.memory is not None and hasattr(ctx.memory, "list_rsi_runs"):
        rows = await asyncio.to_thread(ctx.memory.list_rsi_runs, limit=5)
        recent_runs = [
            {
                "id": int(r["id"]),
                "slug": _clean_text(r.get("slug", ""), max_len=64),
                "status": str(r.get("status", "")),
                "trigger_source": str(r.get("trigger_source", "")),
            }
            for r in rows
        ]
    return {
        "enabled": enabled,
        "auto_diagnose_offpeak": auto_diagnose_offpeak,
        "target_branch": target_branch,
        "auto_checkout_target_branch": auto_checkout_target,
        "allow_untracked_files": allow_untracked,
        "land_user_requests_on_target_branch": land_user_requests,
        "land_autonomous_runs_on_target_branch": bool(
            getattr(orch_cfg, "land_autonomous_runs_on_target_branch", fallback_cfg.land_autonomous_runs_on_target_branch)
        ),
        "auto_push_after_boot_verify": bool(
            getattr(orch_cfg, "auto_push_after_boot_verify", fallback_cfg.auto_push_after_boot_verify)
        ),
        "max_concurrent_runs": int(getattr(orch_cfg, "max_concurrent_runs", fallback_cfg.max_concurrent_runs)),
        "max_parallel_verifiers": int(getattr(orch_cfg, "max_parallel_verifiers", fallback_cfg.max_parallel_verifiers)),
        "enable_native_fallback": bool(getattr(orch_cfg, "enable_native_fallback", fallback_cfg.enable_native_fallback)),
        "autonomous_idle_enabled": bool(getattr(orch_cfg, "autonomous_idle_enabled", fallback_cfg.autonomous_idle_enabled)),
        "require_offpeak_for_self_diagnosis": require_offpeak_diag,
        "verify_timeout_s": float(getattr(orch_cfg, "verify_timeout_s", fallback_cfg.verify_timeout_s)),
        "protected_safety_paths": list(PROTECTED_SAFETY_PATHS),
        "playbook_skill": "rsi-playbook",
        "orchestrator_available": orch is not None,
        "deployer_available": deployer is not None,
        "is_busy": is_busy,
        "active_run_id": active_run_id,
        "active_run_ids": active_run_ids,
        "active_stage": active_stage,
        "merge_queue": merge_queue_state,
        "caps": caps,
        "used_today": used_today,
        "recent_runs": recent_runs,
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

    if want_all or section == "state":
        state = ctx.state
        privacy_mode = bool(getattr(ctx.brain, "privacy_mode", False)) or (
            bool(getattr(state, "privacy_mode", False)) if state is not None else False
        )
        snark_locked = bool(getattr(state, "snark_locked", False)) if state is not None else False
        allow_peek = bool(ctx.allow_screen_peek) and (
            bool(getattr(state, "allow_assistant_peek", True)) if state is not None else True
        )
        raw_contract = getattr(state, "active_contract", None) if state is not None else None
        contract_info: dict[str, Any] | None = None
        if raw_contract is not None:
            contract_info = {
                "goal": str(getattr(raw_contract, "goal", "")),
                "keywords": list(getattr(raw_contract, "target_keywords", ()) or ()),
                "inferred": bool(getattr(raw_contract, "inferred", False)),
                "source": str(getattr(raw_contract, "source", "user")),
            }
        work_info: dict[str, Any] = {"label": "unknown", "confidence": 0.0, "user_override": None}
        if state is not None and hasattr(state, "work_assessment"):
            if callable(getattr(state, "active_work_override", None)):
                state.active_work_override()
            wa = state.work_assessment
            work_info = {
                "label": str(getattr(wa, "label", "flowing")),
                "confidence": float(getattr(wa, "confidence", 0.0)),
                "user_override": getattr(wa, "user_override", None),
            }
        familiarity_tier = "unknown"
        if ctx.memory is not None and hasattr(ctx.memory, "get_companion_stats"):
            stats_obj = await asyncio.to_thread(ctx.memory.get_companion_stats)
            familiarity_tier = str(getattr(stats_obj, "familiarity_tier", "unknown"))
        auto_grounded = (
            bool(state.is_auto_grounded())
            if state is not None and callable(getattr(state, "is_auto_grounded", None))
            else (bool(getattr(state, "auto_grounded", False)) if state is not None else False)
        )
        payload["state"] = {
            "privacy_mode": privacy_mode,
            "snark_locked": snark_locked,
            "snark_lock_reason": _clean_text(getattr(state, "snark_lock_reason", "") or "", max_len=80)
            if state is not None
            else "",
            "frustration_active": bool(getattr(state, "frustration_active", False)) if state is not None else False,
            "auto_grounded": auto_grounded,
            "session_tainted": bool(getattr(ctx, "session_tainted", False)),
            "session_tainted_scope": "current_turn_only",
            "allow_assistant_peek": allow_peek,
            "fullscreen_active": bool(getattr(state, "fullscreen_active", False)) if state is not None else False,
            "mood": str(getattr(state, "mood", "chill") or "chill") if state is not None else "chill",
            "active_props": sorted(str(p) for p in (getattr(state, "active_props", ()) or ())) if state is not None else [],
            "active_contract": contract_info,
            "work_assessment": work_info,
            "familiarity_tier": familiarity_tier,
        }

    if want_all or section == "affect":
        payload["affect"] = await asyncio.to_thread(
            build_affective_self_digest,
            state=ctx.state,
            memory=ctx.memory,
        )

    if want_all or section == "tools":
        payload["tools"] = _inspect_tools_section(eff_registry, ctx.global_config)

    if want_all or section == "workspaces":
        payload["workspaces"] = _inspect_workspaces_section(ctx)

    if want_all or section == "pc_awareness":
        payload["pc_awareness"] = _inspect_pc_awareness_section(ctx, eff_registry)

    if want_all or section == "mcp":
        payload["mcp"] = _inspect_mcp_section(ctx, eff_registry)

    worker_cfg = getattr(ctx.worker, "config", None) if ctx.worker is not None else None
    raw_worker_cfg = ctx.global_config.get("worker", {}) if isinstance(ctx.global_config, Mapping) else {}
    if not isinstance(raw_worker_cfg, Mapping):
        raw_worker_cfg = {}
    now_utc = _resolve_worker_utc_now(ctx)

    if want_all or section == "worker":
        worker_enabled = bool(getattr(worker_cfg, "enabled", raw_worker_cfg.get("enabled", True)))
        holidays = getattr(worker_cfg, "offpeak_holidays", raw_worker_cfg.get("offpeak_holidays", ()))
        offpeak = bool(is_deepseek_offpeak(now_utc, holidays=holidays))
        next_off = next_offpeak_utc(now_utc, holidays=holidays).isoformat()
        if ctx.memory is not None and hasattr(ctx.memory, "count_jobs_by_status"):
            job_counts = await asyncio.to_thread(ctx.memory.count_jobs_by_status)
        else:
            job_counts = {"queued": 0, "running": 0, "completed": 0, "failed": 0, "cancelled": 0}
        eligible_names = (
            sorted(
                sp.name
                for sp in eff_registry.list_specs(include_blocked=False)
                if eff_registry.is_worker_eligible(sp)
            )
            if eff_registry is not None
            else []
        )
        worker_stats = (
            dict(getattr(ctx.worker, "stats", {}) or {})
            if ctx.worker is not None and isinstance(getattr(ctx.worker, "stats", None), Mapping)
            else {}
        )
        w_cap_worker = _parse_cap_int(
            getattr(worker_cfg, "max_worker_jobs_per_day", raw_worker_cfg.get("max_worker_jobs_per_day", 10)),
            10,
        )
        payload["worker"] = {
            "enabled": worker_enabled,
            "is_offpeak": offpeak,
            "next_offpeak_utc": next_off,
            "max_worker_jobs_per_day": w_cap_worker,
            "eligible_tool_count": len(eligible_names),
            "eligible_tool_names": eligible_names,
            "jobs": job_counts,
            "stats": worker_stats,
        }

    if want_all or section == "budgets":
        brain = ctx.brain
        quips_info: dict[str, Any] | None = None
        fuse_info: dict[str, Any] | None = None
        if brain is not None:
            q_cap = int(brain.config.max_autonomous_quips_per_day)
            q_used = int(await asyncio.to_thread(brain.autonomous_quips_used_today, memory=ctx.memory))
            q_rem = int(await asyncio.to_thread(brain.autonomous_quips_remaining, memory=ctx.memory))
            if q_cap < 0:
                quips_info = {"cap": -1, "used_today": q_used, "remaining": -1, "unlimited": True}
            else:
                quips_info = {"cap": q_cap, "used_today": q_used, "remaining": q_rem}

            hops_cap = int(brain.config.max_daily_lookup_hops)
            hops_used = int(brain.lookup_hops_used_today())
            hops_rem = int(brain.lookup_hops_remaining())
            if hops_cap < 0:
                hops_info: dict[str, Any] = {"cap": -1, "used_today": hops_used, "remaining": -1, "unlimited": True}
            else:
                hops_info = {"cap": hops_cap, "used_today": hops_used, "remaining": hops_rem}
            tool_steps_cap = -1 if int(brain.config.max_tool_steps) < 0 else int(brain.config.max_tool_steps)
            tool_calls_cap = (
                -1 if int(brain.config.max_tool_calls_per_turn) < 0 else int(brain.config.max_tool_calls_per_turn)
            )
            per_turn_limits: dict[str, Any] = {
                "max_tool_steps": tool_steps_cap,
                "max_tool_calls_per_turn": tool_calls_cap,
            }
            if tool_steps_cap < 0 and tool_calls_cap < 0:
                per_turn_limits["unlimited"] = True
            fuse_info = {
                "daily_lookup_hops": hops_info,
                "per_turn_tool_limits": per_turn_limits,
            }

        w_cap = _parse_cap_int(
            getattr(worker_cfg, "max_worker_jobs_per_day", raw_worker_cfg.get("max_worker_jobs_per_day", 10)),
            10,
        )
        if ctx.memory is not None and hasattr(ctx.memory, "count_jobs_run_today"):
            w_used = int(await asyncio.to_thread(ctx.memory.count_jobs_run_today, now_utc=now_utc))
        else:
            w_used = 0
        if w_cap < 0:
            worker_jobs_info: dict[str, Any] = {"cap": -1, "used_today": w_used, "remaining": -1, "unlimited": True}
        else:
            worker_jobs_info = {"cap": w_cap, "used_today": w_used, "remaining": max(0, w_cap - w_used)}

        active_mem_count = 0
        if ctx.memory is not None and hasattr(ctx.memory, "count_active_memories"):
            active_mem_count = int(await asyncio.to_thread(ctx.memory.count_active_memories))

        payload["budgets"] = {
            "autonomous_quips": quips_info,
            "worker_jobs": worker_jobs_info,
            "chat_safety_fuse": fuse_info,
            "active_memories": active_mem_count,
        }

    if want_all or section == "plugins":
        payload["plugins"] = _inspect_plugins_section(ctx)

    if want_all or section == "rsi":
        payload["rsi"] = await _inspect_rsi_section(ctx, now_utc)

    if want_all or section == "projects":
        payload["projects"] = await _inspect_projects_section(ctx, eff_registry, now_utc)

    if want_all or section == "capabilities":
        pc_info = (
            payload["pc_awareness"]
            if "pc_awareness" in payload
            else _inspect_pc_awareness_section(ctx, eff_registry)
        )
        projects_info = (
            payload["projects"]
            if "projects" in payload
            else await _inspect_projects_section(ctx, eff_registry, now_utc)
        )
        workspaces_info = (
            payload["workspaces"]
            if "workspaces" in payload
            else _inspect_workspaces_section(ctx)
        )
        mcp_info = (
            payload["mcp"]
            if "mcp" in payload
            else _inspect_mcp_section(ctx, eff_registry)
        )
        state_info = payload.get("state") or {
            "allow_assistant_peek": bool(ctx.allow_screen_peek)
            and (bool(getattr(ctx.state, "allow_assistant_peek", True)) if ctx.state is not None else True)
        }
        payload["capabilities"] = build_capabilities_catalog(
            eff_registry,
            ctx.global_config,
            getattr(ctx, "loaded_plugins", None),
            projects_info=projects_info,
            pc_info=pc_info,
            mcp_info=mcp_info,
            worker_info=payload.get("worker"),
            rsi_info=payload.get("rsi"),
            workspaces_info=workspaces_info,
            state_info=state_info,
        )

    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=True, sort_keys=True),
        summary=f"inspected {section}",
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
            untrusted_output=True,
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
            tier=ToolTier.SAFE_WRITE,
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
            tier=ToolTier.SAFE_WRITE,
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
            tier=ToolTier.SAFE_WRITE,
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
            tier=ToolTier.SAFE_WRITE,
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
                "Live-update Kiri's Persona & Agent Studio settings directly from chat (personality, outfit, assistant_name, "
                "user_name, user_honorific, relationship_dynamic, persona_intensity, outfit_roleplay_strength, allow_emotes, "
                "response_length, proactivity_level, custom_instructions, voice_enabled, fast_model, agent_model)."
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
                "Inspect live runtime capabilities, installed/configured features, registered tool groups & dev check presets, "
                "state toggles, consolidated affective self-model (diary, self-beliefs, open loops), workspaces, "
                "PC awareness roots, agy projects & runs, MCP servers, off-peak worker, RSI, plugins, and budgets. "
                "Call this whenever asked what features/tools were added, what you can do, or how you have been feeling lately."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "section": {
                        "type": "string",
                        "enum": list(_VALID_SELF_INSPECT_SECTIONS),
                        "description": "Section to inspect ('all' for full live snapshot).",
                    },
                },
                "required": ["section"],
                "additionalProperties": False,
            },
            tier=ToolTier.READ_ONLY,
            handler=_self_inspect_handler,
            mutating=False,
            worker_allowed=True,
            source="builtin",
        )
    )
