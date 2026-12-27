"""Thread management REST API handlers extracted from core/web_server.py."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from core.bus import Event, Priority
from core.tools.policy import normalize_trust_mode as _default_normalize_trust_mode


async def _default_json_body(request: Request) -> dict[str, Any]:
    try:
        raw = await request.json()
        return dict(raw) if isinstance(raw, Mapping) else {}
    except Exception:
        return {}


def _copy_thread_message_kwargs(
    m: Mapping[str, Any],
    *,
    supports_shade_meta: bool,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "role": str(m.get("role") or "user"),
        "content": str(m.get("content") or m.get("text") or ""),
        "pose": str(m.get("pose") or ""),
        "mood": str(m.get("mood") or ""),
        "subvocal": str(m.get("subvocal") or ""),
        "source": str(m.get("source") or "chat"),
        "provider": str(m.get("provider") or ""),
        "model": str(m.get("model") or ""),
        "used_vision": bool(m.get("used_vision")),
        "tool_traces": m.get("tool_traces") if isinstance(m.get("tool_traces"), list) else None,
        "attachments": m.get("attachments") if isinstance(m.get("attachments"), list) else None,
        "created_at": str(m.get("created_at") or "") or None,
    }
    if supports_shade_meta and isinstance(m.get("shade_meta"), dict):
        kwargs["shade_meta"] = m.get("shade_meta")
    return kwargs


def build_thread_handlers(
    wctx: Any,
    *,
    validate_thread_id: Callable[[Any], str | None],
    parse_strict_int: Callable[..., int],
    json_body: Callable[[Request], Awaitable[dict[str, Any]]] = _default_json_body,
    normalize_trust_mode: Callable[[Any], str] = _default_normalize_trust_mode,
) -> dict[str, Callable[[Request], Awaitable[JSONResponse]]]:
    """Build Starlette handlers for `/api/threads*` without duplicating route declarations."""

    async def api_list_threads(_request: Request) -> JSONResponse:
        mem = wctx.memory
        if not mem or not hasattr(mem, "list_threads"):
            return JSONResponse({"ok": True, "threads": []})
        threads = await asyncio.to_thread(mem.list_threads, limit=200)
        return JSONResponse({"ok": True, "threads": threads})

    async def api_create_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        if not mem or not hasattr(mem, "create_thread"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await json_body(request)
        thread = await asyncio.to_thread(
            mem.create_thread,
            title=str(body.get("title") or "New Chat"),
            workspace_path=str(body.get("workspace_path") or ""),
            trust_mode=normalize_trust_mode(body.get("trust_mode", "full_auto")),
            pinned=bool(body.get("pinned", False)),
        )
        if wctx.state is not None:
            wctx.state.active_thread_id = thread["id"]
            if thread["workspace_path"]:
                wctx.state.active_workspace_path = thread["workspace_path"]
        return JSONResponse({"ok": True, "thread": thread})

    async def api_threads_collection(request: Request) -> JSONResponse:
        if request.method == "POST":
            return await api_create_thread(request)
        return await api_list_threads(request)

    async def api_search_threads(request: Request) -> JSONResponse:
        mem = wctx.memory
        q = str(request.query_params.get("q") or "").strip()
        if not q or not mem:
            return JSONResponse({"ok": True, "results": []})

        def _search_sync() -> list[dict[str, Any]]:
            q_low = q.lower()
            threads = mem.list_threads(limit=200) if hasattr(mem, "list_threads") else []
            title_map = {str(t.get("id") or ""): str(t.get("title") or "Chat") for t in threads}
            results: list[dict[str, Any]] = []

            conn_fn = getattr(mem, "_require_conn", None)
            lock_obj = getattr(mem, "_lock", None)
            if callable(conn_fn) and lock_obj is not None:
                try:
                    with lock_obj:
                        conn = conn_fn()
                        rows = conn.execute(
                            """
                            SELECT id, thread_id, role, content, created_at
                            FROM thread_messages
                            WHERE LOWER(content) LIKE ?
                            ORDER BY created_at DESC, id DESC
                            LIMIT 30
                            """,
                            (f"%{q_low}%",),
                        ).fetchall()
                    for r in rows:
                        tid_s = str(r["thread_id"] or "default")
                        body_s = str(r["content"] or "")
                        pos = body_s.lower().find(q_low)
                        start = max(0, pos - 48) if pos >= 0 else 0
                        snippet = body_s[start : start + 140].replace("\n", " ").strip()
                        if start > 0:
                            snippet = "…" + snippet
                        results.append(
                            {
                                "thread_id": tid_s,
                                "thread_title": title_map.get(tid_s, tid_s),
                                "message_id": int(r["id"]),
                                "role": str(r["role"] or "assistant"),
                                "snippet": snippet,
                                "created_at": str(r["created_at"] or ""),
                            }
                        )
                    return results
                except Exception:
                    pass

            if hasattr(mem, "list_thread_messages"):
                for t in threads[:30]:
                    tid_s = str(t.get("id") or "")
                    if not tid_s:
                        continue
                    for m in reversed(mem.list_thread_messages(tid_s, limit=80)):
                        body_s = str(m.get("content") or m.get("text") or "")
                        if q_low in body_s.lower():
                            results.append(
                                {
                                    "thread_id": tid_s,
                                    "thread_title": title_map.get(tid_s, tid_s),
                                    "message_id": m.get("id"),
                                    "role": str(m.get("role") or "assistant"),
                                    "snippet": body_s[:140].replace("\n", " "),
                                    "created_at": str(m.get("created_at") or ""),
                                }
                            )
                            if len(results) >= 30:
                                return results
            return results

        found = await asyncio.to_thread(_search_sync)
        return JSONResponse({"ok": True, "results": found})

    async def api_activate_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = validate_thread_id(request.path_params.get("thread_id") or "")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        target_thread: dict[str, Any] | None = None
        if mem and hasattr(mem, "list_threads"):
            threads = await asyncio.to_thread(mem.list_threads, limit=200)
            target_thread = next((dict(t) for t in threads if str(t.get("id")) == tid), None)
        if wctx.state is not None:
            wctx.state.active_thread_id = tid
            if target_thread is not None:
                ws_p = str(target_thread.get("workspace_path") or "").strip()
                wctx.state.active_workspace_path = ws_p
                if target_thread.get("trust_mode"):
                    wctx.state.trust_mode = normalize_trust_mode(target_thread["trust_mode"])
        return JSONResponse({"ok": True, "thread_id": tid, "thread": target_thread})

    async def api_update_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = validate_thread_id(request.path_params.get("thread_id") or "")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "update_thread"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await json_body(request)
        updated = await asyncio.to_thread(
            mem.update_thread,
            tid,
            title=body.get("title"),
            workspace_path=body.get("workspace_path"),
            trust_mode=normalize_trust_mode(body["trust_mode"]) if "trust_mode" in body else None,
            pinned=bool(body["pinned"]) if "pinned" in body else None,
        )
        if updated is None:
            return JSONResponse({"ok": False, "error": "Thread not found"}, status_code=404)
        if wctx.state is not None and getattr(wctx.state, "active_thread_id", "") == tid:
            if "workspace_path" in body:
                wctx.state.active_workspace_path = str(updated.get("workspace_path") or "")
            if "trust_mode" in body and updated.get("trust_mode"):
                wctx.state.trust_mode = normalize_trust_mode(updated["trust_mode"])
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(
                    topic="thread.updated",
                    payload={
                        "thread_id": str(updated["id"]),
                        "title": str(updated.get("title") or ""),
                        "pinned": bool(updated.get("pinned", False)),
                        "workspace_path": str(updated.get("workspace_path") or ""),
                        "trust_mode": str(updated.get("trust_mode") or "full_auto"),
                        "updated_at": str(updated.get("updated_at") or ""),
                    },
                    source="web_server",
                    priority=Priority.NORMAL,
                )
            )
        return JSONResponse({"ok": True, "thread": updated})

    async def api_delete_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = validate_thread_id(request.path_params.get("thread_id") or "")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "delete_thread"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        deleted = await asyncio.to_thread(mem.delete_thread, tid)
        if wctx.state is not None and getattr(wctx.state, "active_thread_id", "") == tid:
            wctx.state.active_thread_id = "default"
        return JSONResponse({"ok": deleted, "thread_id": tid})

    async def api_thread_item(request: Request) -> JSONResponse:
        if request.method == "DELETE":
            return await api_delete_thread(request)
        return await api_update_thread(request)

    async def api_thread_messages(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = validate_thread_id(request.path_params.get("thread_id") or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "list_thread_messages"):
            return JSONResponse({"ok": True, "thread_id": tid, "messages": []})
        msgs = await asyncio.to_thread(mem.list_thread_messages, tid, limit=300)
        from core.cognition.zero_stall_guard import filter_background_chat_noise

        return JSONResponse({"ok": True, "thread_id": tid, "messages": filter_background_chat_noise(msgs, thread_id=tid)})

    async def api_thread_artifacts(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = validate_thread_id(request.path_params.get("thread_id") or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "list_thread_artifacts"):
            return JSONResponse({"ok": True, "thread_id": tid, "artifacts": []})
        arts = await asyncio.to_thread(mem.list_thread_artifacts, tid, limit=100)
        return JSONResponse({"ok": True, "thread_id": tid, "artifacts": arts})

    async def api_truncate_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = validate_thread_id(request.path_params.get("thread_id") or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "list_thread_messages"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await json_body(request)
        try:
            keep_count = parse_strict_int(body.get("keep_count"), field="keep_count", default=0, min_value=0)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _truncate_sync() -> list[dict[str, Any]]:
            existing = mem.list_thread_messages(tid, limit=1000)
            kept = existing[:keep_count]
            if len(kept) == len(existing):
                return existing
            write_tx = getattr(mem, "_write_tx", None)
            if callable(write_tx) and kept and isinstance(kept[-1].get("id"), int):
                cutoff_id = int(kept[-1]["id"])
                with write_tx() as conn:
                    conn.execute(
                        "DELETE FROM thread_messages WHERE thread_id = ? AND id > ?",
                        (tid, cutoff_id),
                    )
                return mem.list_thread_messages(tid, limit=1000)
            if hasattr(mem, "clear_thread_messages"):
                mem.clear_thread_messages(tid)
            if hasattr(mem, "append_thread_message"):
                supports_sm = "shade_meta" in inspect.signature(mem.append_thread_message).parameters
                for m in kept:
                    mem.append_thread_message(
                        tid,
                        **_copy_thread_message_kwargs(m, supports_shade_meta=supports_sm),
                    )
            return mem.list_thread_messages(tid, limit=1000)

        kept_msgs = await asyncio.to_thread(_truncate_sync)
        if wctx.brain is not None and hasattr(wctx.brain, "clear_history"):
            try:
                wctx.brain.clear_history(tid)
            except TypeError:
                if tid == "default":
                    wctx.brain.clear_history()
        from core.cognition.agy_chat_bridge import clear_agy_chat_session_meta

        clear_agy_chat_session_meta(mem, tid)
        return JSONResponse({"ok": True, "thread_id": tid, "kept": len(kept_msgs), "messages": kept_msgs})

    async def api_branch_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        src_tid = validate_thread_id(request.path_params.get("thread_id") or "default")
        if src_tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "create_thread") or not hasattr(mem, "list_thread_messages"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await json_body(request)
        raw_upto = body.get("up_to_count")
        custom_title = str(body.get("title") or "").strip()

        def _branch_sync() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            threads = mem.list_threads(limit=200) if hasattr(mem, "list_threads") else []
            src_meta = next((t for t in threads if str(t.get("id")) == src_tid), None) or {}
            src_title = str(src_meta.get("title") or "Chat")
            new_thread = mem.create_thread(
                title=custom_title or f"{src_title} (Branch)",
                workspace_path=str(src_meta.get("workspace_path") or ""),
                trust_mode=normalize_trust_mode(src_meta.get("trust_mode", "full_auto")),
                pinned=False,
            )
            new_tid = str(new_thread["id"])
            src_msgs = mem.list_thread_messages(src_tid, limit=1000)
            if isinstance(raw_upto, int) and raw_upto >= 0:
                src_msgs = src_msgs[:raw_upto]
            copied: list[dict[str, Any]] = []
            if hasattr(mem, "append_thread_message"):
                supports_sm = "shade_meta" in inspect.signature(mem.append_thread_message).parameters
                for m in src_msgs:
                    copied.append(
                        mem.append_thread_message(
                            new_tid,
                            **_copy_thread_message_kwargs(m, supports_shade_meta=supports_sm),
                        )
                    )
            return new_thread, copied

        new_thread, copied_msgs = await asyncio.to_thread(_branch_sync)
        if wctx.state is not None:
            wctx.state.active_thread_id = str(new_thread["id"])
        return JSONResponse({"ok": True, "thread": new_thread, "messages": copied_msgs})

    async def api_clear_thread(request: Request) -> JSONResponse:
        tid = validate_thread_id(request.path_params.get("thread_id") or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        deleted = 0
        if wctx.memory is not None and hasattr(wctx.memory, "clear_thread_messages"):
            deleted = await asyncio.to_thread(wctx.memory.clear_thread_messages, tid)
        if wctx.brain is not None and hasattr(wctx.brain, "clear_history"):
            try:
                wctx.brain.clear_history(tid)
            except TypeError:
                if tid == "default":
                    wctx.brain.clear_history()
        from core.cognition.agy_chat_bridge import clear_agy_chat_session_meta

        clear_agy_chat_session_meta(wctx.memory, tid)
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(
                    topic="chat.clear",
                    payload={"thread_id": tid, "source": "web_workbench"},
                    source="web_server",
                    priority=Priority.HIGH,
                )
            )
        return JSONResponse({"ok": True, "thread_id": tid, "deleted": deleted})

    return {
        "threads": api_threads_collection,
        "search": api_search_threads,
        "thread_item": api_thread_item,
        "activate": api_activate_thread,
        "messages": api_thread_messages,
        "artifacts": api_thread_artifacts,
        "truncate": api_truncate_thread,
        "branch": api_branch_thread,
        "clear": api_clear_thread,
    }
