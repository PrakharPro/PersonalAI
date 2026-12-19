from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import time
from typing import Any

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

VALID_TODO_STATUSES: tuple[str, ...] = ("pending", "in_progress", "completed", "blocked")


class TodoStore:
    """In-memory per-thread structured execution checklist with live EventBus broadcasts."""

    def __init__(self) -> None:
        self._by_thread: dict[str, list[dict[str, Any]]] = {}

    def get(self, thread_id: str = "default") -> list[dict[str, Any]]:
        tid = str(thread_id or "default").strip() or "default"
        return [dict(item) for item in self._by_thread.get(tid, [])]

    def set_items(self, thread_id: str, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        tid = str(thread_id or "default").strip() or "default"
        now = time.time()
        normalized: list[dict[str, Any]] = []
        for idx, raw in enumerate(items[:25], start=1):
            if not isinstance(raw, Mapping):
                continue
            title = str(raw.get("title") or "").strip()[:160]
            if not title:
                continue
            st = str(raw.get("status") or "pending").strip().lower()
            if st not in VALID_TODO_STATUSES:
                st = "pending"
            item_id = str(raw.get("id") or f"t{idx}").strip()[:32] or f"t{idx}"
            normalized.append(
                {
                    "id": item_id,
                    "title": title,
                    "status": st,
                    "note": str(raw.get("note") or "").strip()[:240],
                    "updated_at": now,
                }
            )
        self._by_thread[tid] = normalized
        return self.get(tid)

    def update_item(
        self,
        thread_id: str,
        *,
        item_id: str,
        status: str | None = None,
        note: str | None = None,
        title: str | None = None,
    ) -> list[dict[str, Any]] | None:
        tid = str(thread_id or "default").strip() or "default"
        target_id = str(item_id or "").strip()
        items = self._by_thread.get(tid, [])
        for it in items:
            if it["id"] == target_id:
                if status is not None:
                    st = str(status).strip().lower()
                    if st not in VALID_TODO_STATUSES:
                        raise ValueError(f"Invalid todo status: {status!r}")
                    it["status"] = st
                if note is not None:
                    it["note"] = str(note).strip()[:240]
                if title is not None and str(title).strip():
                    it["title"] = str(title).strip()[:160]
                it["updated_at"] = time.time()
                return self.get(tid)
        return None

    def clear(self, thread_id: str = "default") -> list[dict[str, Any]]:
        tid = str(thread_id or "default").strip() or "default"
        self._by_thread.pop(tid, None)
        return []


_GLOBAL_TODO_STORE = TodoStore()


def get_todo_store(ctx: ToolContext | None = None) -> TodoStore:
    if ctx is not None and ctx.state is not None:
        store = getattr(ctx.state, "todo_store", None)
        if isinstance(store, TodoStore):
            return store
        store = TodoStore()
        try:
            setattr(ctx.state, "todo_store", store)
            return store
        except Exception:
            pass
    return _GLOBAL_TODO_STORE


def _emit_todos(ctx: ToolContext, thread_id: str, items: list[dict[str, Any]]) -> None:
    if ctx.bus is None:
        return
    try:
        ctx.bus.emit_nowait(
            Event(
                topic="agent.todos.updated",
                payload={"thread_id": thread_id, "items": items},
                source="todo_tools",
                priority=Priority.NORMAL,
            )
        )
    except Exception:
        pass


async def _handle_todo_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "list").strip().lower()
    tid = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
    store = get_todo_store(ctx)

    if action == "list":
        items = store.get(tid)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "thread_id": tid, "count": len(items), "items": items}, ensure_ascii=False),
            summary=f"{len(items)} todo item(s)",
        )
    if action == "clear":
        items = store.clear(tid)
        _emit_todos(ctx, tid, items)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "thread_id": tid, "items": items}, ensure_ascii=False),
            summary="cleared todo checklist",
        )
    if action == "set":
        raw_items = args.get("items")
        if not isinstance(raw_items, list):
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "items array is required for action='set'."}), summary="missing items")
        items = store.set_items(tid, raw_items)
        _emit_todos(ctx, tid, items)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "thread_id": tid, "count": len(items), "items": items}, ensure_ascii=False),
            summary=f"set {len(items)} todo item(s)",
        )
    if action == "update":
        item_id = str(args.get("item_id") or "").strip()
        if not item_id:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "item_id is required for action='update'."}), summary="missing item_id")
        try:
            items = store.update_item(
                tid,
                item_id=item_id,
                status=args.get("status"),
                note=args.get("note"),
                title=args.get("title"),
            )
        except ValueError as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))
        if items is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown todo item_id: {item_id!r}"}), summary="todo not found")
        _emit_todos(ctx, tid, items)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "thread_id": tid, "count": len(items), "items": items}, ensure_ascii=False),
            summary=f"updated todo {item_id}",
        )
    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown todo action: {action!r}"}), summary="invalid action")


def register_todo_tools(registry: ToolRegistry) -> None:
    """Register the structured live execution checklist tool."""
    registry.register(
        ToolSpec(
            name="todo_manage",
            description=(
                "Create, update, list, or clear a live structured step-by-step execution checklist for complex multi-step tasks "
                "(broadcasts live progress to Workbench UI)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["set", "update", "list", "clear"]},
                    "items": {
                        "type": ["array", "null"],
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": ["string", "null"]},
                                "title": {"type": "string"},
                                "status": {"type": ["string", "null"], "enum": ["pending", "in_progress", "completed", "blocked", None]},
                                "note": {"type": ["string", "null"]},
                            },
                        },
                        "description": "Checklist items for action='set'.",
                    },
                    "item_id": {"type": ["string", "null"], "description": "Target item ID for action='update'."},
                    "status": {"type": ["string", "null"], "enum": ["pending", "in_progress", "completed", "blocked", None]},
                    "title": {"type": ["string", "null"]},
                    "note": {"type": ["string", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_todo_manage,
            mutating=False,
            worker_allowed=False,
            source="todo",
        )
    )
