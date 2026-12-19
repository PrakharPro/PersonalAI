from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from core.bus import Event, Priority
from core.personalities import save_persona_settings_file
from core.providers import list_provider_catalog
from core.tools.policy import normalize_trust_mode

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class WorkbenchContext:
    bus: Any = None
    state: Any = None
    memory: Any = None
    brain: Any = None
    config: dict[str, Any] | None = None
    tools: Any = None
    mcp_manager: Any = None
    project_orchestrator: Any = None
    subagent_manager: Any = None
    automation_engine: Any = None
    skill_manager: Any = None
    browser_bridge: Any = None
    ws_url: str = "ws://127.0.0.1:8765"
    web_dist_dir: Path | None = None


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        raw = await request.json()
        return dict(raw) if isinstance(raw, Mapping) else {}
    except Exception:
        return {}


def build_workbench_app(wctx: WorkbenchContext) -> Starlette:
    """Create the Starlette ASGI application for Kiri Workbench REST API + static React SPA."""
    cfg = wctx.config or {}
    wb_cfg = cfg.get("workbench", {}) if isinstance(cfg.get("workbench"), Mapping) else {}
    default_dist = Path(__file__).resolve().parent.parent / "web" / "dist"
    dist_dir = Path(wctx.web_dist_dir) if wctx.web_dist_dir is not None else default_dist

    async def api_health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "service": "kiri_workbench", "ws_url": wctx.ws_url})

    async def api_bootstrap(_request: Request) -> JSONResponse:
        st = wctx.state
        mem = wctx.memory
        brain = wctx.brain
        threads = await asyncio.to_thread(mem.list_threads, limit=100) if (mem and hasattr(mem, "list_threads")) else []
        active_tid = str(getattr(st, "active_thread_id", "default") or "default") if st else "default"
        messages = (
            await asyncio.to_thread(mem.list_thread_messages, active_tid, limit=200)
            if (mem and hasattr(mem, "list_thread_messages"))
            else []
        )
        artifacts = (
            await asyncio.to_thread(mem.list_thread_artifacts, active_tid, limit=50)
            if (mem and hasattr(mem, "list_thread_artifacts"))
            else []
        )
        models = list_provider_catalog(brain.config) if (brain and hasattr(brain, "config")) else []
        p_set = getattr(st, "persona_settings", None) if st else None
        p_dict = p_set.to_dict() if (p_set is not None and hasattr(p_set, "to_dict")) else {}
        skills_mgr = wctx.skill_manager or (getattr(st, "skill_manager", None) if st else None)
        skills = skills_mgr.list_skills() if (skills_mgr and hasattr(skills_mgr, "list_skills")) else []
        automations = (
            await asyncio.to_thread(mem.list_automations)
            if (mem and hasattr(mem, "list_automations"))
            else []
        )
        sub_mgr = wctx.subagent_manager or (getattr(st, "subagent_manager", None) if st else None)
        subagents = sub_mgr.list_runs(limit=20) if (sub_mgr and hasattr(sub_mgr, "list_runs")) else []
        ve = getattr(st, "voice_engine", None) if st else None
        voice_state = {
            "state": (
                "recording"
                if (ve is not None and bool(getattr(ve, "is_recording", False)))
                else (
                    "speaking"
                    if (ve is not None and bool(getattr(ve, "is_speaking", False)))
                    else ("listening" if (ve is not None and bool(getattr(ve, "live_mode", False))) else "idle")
                )
            ),
            "level": 0.0,
            "live_mode": bool(getattr(ve, "live_mode", False)) if ve is not None else False,
        }

        return JSONResponse(
            {
                "ok": True,
                "ws_url": wctx.ws_url,
                "theme": str(wb_cfg.get("theme", "obsidian") or "obsidian"),
                "state": {
                    "mood": str(getattr(st, "mood", "chill") or "chill") if st else "chill",
                    "personality": str(getattr(st, "personality", "normal") or "normal") if st else "normal",
                    "outfit": str(getattr(st, "outfit", "casual") or "casual") if st else "casual",
                    "trust_mode": str(getattr(st, "trust_mode", "full_auto") or "full_auto") if st else "full_auto",
                    "dnd_mode": bool(getattr(st, "dnd_mode", False)) if st else False,
                    "compact_overlay_mode": bool(getattr(st, "compact_overlay_mode", False)) if st else False,
                    "privacy_mode": bool(getattr(st, "privacy_mode", False)) if st else False,
                    "snark_locked": bool(getattr(st, "snark_locked", False)) if st else False,
                    "active_thread_id": active_tid,
                    "active_workspace_path": str(getattr(st, "active_workspace_path", "") or "") if st else "",
                },
                "voice_state": voice_state,
                "threads": threads,
                "messages": messages,
                "artifacts": artifacts,
                "models": models,
                "persona_settings": p_dict,
                "skills": skills,
                "automations": automations,
                "subagents": subagents,
            }
        )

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
        body = await _json_body(request)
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

    async def api_update_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = str(request.path_params.get("thread_id") or "").strip()
        if not mem or not hasattr(mem, "update_thread"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await _json_body(request)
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
        return JSONResponse({"ok": True, "thread": updated})

    async def api_delete_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = str(request.path_params.get("thread_id") or "").strip()
        if not mem or not hasattr(mem, "delete_thread"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        deleted = await asyncio.to_thread(mem.delete_thread, tid)
        if wctx.state is not None and getattr(wctx.state, "active_thread_id", "") == tid:
            wctx.state.active_thread_id = "default"
        return JSONResponse({"ok": deleted, "thread_id": tid})

    async def api_thread_messages(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = str(request.path_params.get("thread_id") or "default").strip()
        if wctx.state is not None:
            wctx.state.active_thread_id = tid
        if not mem or not hasattr(mem, "list_thread_messages"):
            return JSONResponse({"ok": True, "thread_id": tid, "messages": []})
        msgs = await asyncio.to_thread(mem.list_thread_messages, tid, limit=300)
        return JSONResponse({"ok": True, "thread_id": tid, "messages": msgs})

    async def api_thread_artifacts(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = str(request.path_params.get("thread_id") or "default").strip()
        if not mem or not hasattr(mem, "list_thread_artifacts"):
            return JSONResponse({"ok": True, "thread_id": tid, "artifacts": []})
        arts = await asyncio.to_thread(mem.list_thread_artifacts, tid, limit=100)
        return JSONResponse({"ok": True, "thread_id": tid, "artifacts": arts})

    async def api_chat_send(request: Request) -> JSONResponse:
        body = await _json_body(request)
        text = str(body.get("text") or "").strip()
        attachments = body.get("attachments") if isinstance(body.get("attachments"), list) else []
        if not text and not attachments:
            return JSONResponse({"ok": False, "error": "Empty message"}, status_code=400)
        tid = str(body.get("thread_id") or "default").strip() or "default"
        ws_path = str(body.get("workspace_path") or "").strip()
        if wctx.state is not None:
            wctx.state.active_thread_id = tid
            if ws_path:
                wctx.state.active_workspace_path = ws_path
        payload: dict[str, Any] = {
            "text": text or "Please inspect the attached file(s).",
            "include_vision": bool(body.get("include_vision", False)),
            "provenance": "user_explicit",
            "surface": "chat_window",
            "requested_mode": str(body.get("mode") or "auto"),
            "thread_id": tid,
            "workspace_path": ws_path,
            "stream_mode": bool(body.get("stream_mode", True)),
        }
        for key in ("provider_override", "model_override", "effort_override", "context_refs"):
            if body.get(key):
                payload[key] = body[key]
        if attachments:
            payload["attachments"] = attachments
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(topic="user.quick_reply", payload=payload, source="web_server", priority=Priority.HIGH)
            )
        return JSONResponse({"ok": True, "thread_id": tid})

    async def api_chat_approval(request: Request) -> JSONResponse:
        body = await _json_body(request)
        decision = str(body.get("decision") or "deny").strip().lower()
        if decision not in ("approve", "deny"):
            decision = "deny"
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(
                    topic="user.approval_response",
                    payload={
                        "approval_id": str(body.get("approval_id") or ""),
                        "decision": decision,
                    },
                    source="web_server",
                    priority=Priority.HIGH,
                )
            )
        return JSONResponse({"ok": True, "decision": decision})

    async def api_trust(request: Request) -> JSONResponse:
        if request.method == "GET":
            tm = str(getattr(wctx.state, "trust_mode", "full_auto") or "full_auto") if wctx.state else "full_auto"
            return JSONResponse({"ok": True, "trust_mode": tm})
        body = await _json_body(request)
        tm = normalize_trust_mode(body.get("trust_mode", "full_auto"))
        if wctx.state is not None:
            wctx.state.trust_mode = tm
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(topic="state.trust_mode.set", payload={"trust_mode": tm}, source="web_server", priority=Priority.HIGH)
            )
        return JSONResponse({"ok": True, "trust_mode": tm})

    async def api_dnd(request: Request) -> JSONResponse:
        if request.method == "GET":
            enabled = bool(getattr(wctx.state, "dnd_mode", False)) if wctx.state else False
            return JSONResponse({"ok": True, "enabled": enabled})
        body = await _json_body(request)
        enabled = bool(body.get("enabled", False))
        if wctx.state is not None:
            wctx.state.dnd_mode = enabled
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(topic="state.dnd_mode.set", payload={"enabled": enabled}, source="web_server", priority=Priority.HIGH)
            )
        return JSONResponse({"ok": True, "enabled": enabled})

    async def api_overlay_compact(request: Request) -> JSONResponse:
        body = await _json_body(request)
        compact = bool(body.get("compact", False))
        if wctx.state is not None:
            wctx.state.compact_overlay_mode = compact
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(topic="overlay.compact.set", payload={"compact": compact}, source="web_server", priority=Priority.HIGH)
            )
        return JSONResponse({"ok": True, "compact": compact})

    async def api_models(_request: Request) -> JSONResponse:
        brain = wctx.brain
        models = list_provider_catalog(brain.config) if (brain and hasattr(brain, "config")) else []
        return JSONResponse({"ok": True, "models": models})

    async def api_settings(request: Request) -> JSONResponse:
        st = wctx.state
        if request.method == "GET":
            p_set = getattr(st, "persona_settings", None) if st else None
            return JSONResponse(
                {
                    "ok": True,
                    "personality": str(getattr(st, "personality", "normal") or "normal") if st else "normal",
                    "outfit": str(getattr(st, "outfit", "casual") or "casual") if st else "casual",
                    "persona_settings": p_set.to_dict() if (p_set and hasattr(p_set, "to_dict")) else {},
                }
            )
        body = await _json_body(request)
        if st is not None:
            if "personality" in body and hasattr(st, "set_personality"):
                st.set_personality(str(body["personality"]))
            if "outfit" in body and hasattr(st, "set_outfit"):
                st.set_outfit(str(body["outfit"]))
            if isinstance(body.get("persona_settings"), Mapping) and hasattr(st, "set_persona_settings"):
                st.set_persona_settings(body["persona_settings"], persist_file=True)
                updated = st.persona_settings
                voice_eng = getattr(st, "voice_engine", None)
                if voice_eng is not None and hasattr(voice_eng, "set_enabled"):
                    voice_eng.set_enabled(
                        bool(updated.voice_enabled),
                        hotkey=str(updated.voice_hotkey or "ctrl+alt+v"),
                    )
                if wctx.bus is not None:
                    await wctx.bus.publish(
                        Event(
                            topic="state.persona_settings.set",
                            payload={"settings": updated.to_dict(), "reason": "workbench"},
                            source="web_server",
                            priority=Priority.HIGH,
                        )
                    )
        p_set = getattr(st, "persona_settings", None) if st else None
        return JSONResponse(
            {
                "ok": True,
                "personality": str(getattr(st, "personality", "normal") or "normal") if st else "normal",
                "outfit": str(getattr(st, "outfit", "casual") or "casual") if st else "casual",
                "persona_settings": p_set.to_dict() if (p_set and hasattr(p_set, "to_dict")) else {},
            }
        )

    async def api_memory(request: Request) -> JSONResponse:
        mem = wctx.memory
        if not mem:
            return JSONResponse({"ok": True, "memories": [], "diary": [], "open_loops": [], "activity": []})
        query = str(request.query_params.get("q") or "").strip()
        if query and hasattr(mem, "search_memories"):
            memories = await asyncio.to_thread(mem.search_memories, query, limit=40)
        elif hasattr(mem, "list_active_memories"):
            memories = await asyncio.to_thread(mem.list_active_memories, limit=80)
        else:
            memories = []
        diary = (
            await asyncio.to_thread(mem.list_diary_entries, limit=30)
            if hasattr(mem, "list_diary_entries")
            else []
        )
        open_loops = (
            await asyncio.to_thread(mem.list_open_loops, statuses=("open",), limit=30)
            if hasattr(mem, "list_open_loops")
            else []
        )
        activity = (
            await asyncio.to_thread(mem.list_activity_log, days=14, limit=60)
            if hasattr(mem, "list_activity_log")
            else []
        )
        return JSONResponse(
            {
                "ok": True,
                "memories": memories,
                "diary": diary,
                "open_loops": open_loops,
                "activity": activity,
            }
        )

    async def api_delete_memory(request: Request) -> JSONResponse:
        mem = wctx.memory
        raw_id = request.path_params.get("mem_id", "")
        try:
            mid = int(raw_id)
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid memory ID"}, status_code=400)
        if not mem or not hasattr(mem, "forget_memory"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        ok = await asyncio.to_thread(mem.forget_memory, mid)
        return JSONResponse({"ok": bool(ok), "id": mid})

    async def api_automations(request: Request) -> JSONResponse:
        mem = wctx.memory
        if request.method == "GET":
            items = await asyncio.to_thread(mem.list_automations) if (mem and hasattr(mem, "list_automations")) else []
            return JSONResponse({"ok": True, "automations": items})
        if not mem or not hasattr(mem, "create_automation"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await _json_body(request)
        item = await asyncio.to_thread(
            mem.create_automation,
            name=str(body.get("name") or "Automation"),
            trigger_type=str(body.get("trigger_type") or "cron"),
            trigger_config=body.get("trigger_config") if isinstance(body.get("trigger_config"), Mapping) else {},
            action_prompt=str(body.get("action_prompt") or ""),
            enabled=bool(body.get("enabled", True)),
        )
        return JSONResponse({"ok": True, "automation": item})

    async def api_automation_item(request: Request) -> JSONResponse:
        mem = wctx.memory
        try:
            aid = int(request.path_params.get("aid", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid automation ID"}, status_code=400)
        if not mem:
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        if request.method == "DELETE":
            ok = await asyncio.to_thread(mem.delete_automation, aid)
            return JSONResponse({"ok": bool(ok), "id": aid})
        body = await _json_body(request)
        updated = await asyncio.to_thread(
            mem.update_automation,
            aid,
            name=body.get("name"),
            trigger_type=body.get("trigger_type"),
            trigger_config=body.get("trigger_config") if isinstance(body.get("trigger_config"), Mapping) else None,
            action_prompt=body.get("action_prompt"),
            enabled=bool(body["enabled"]) if "enabled" in body else None,
        )
        if updated is None:
            return JSONResponse({"ok": False, "error": "Automation not found"}, status_code=404)
        return JSONResponse({"ok": True, "automation": updated})

    async def api_automation_run(request: Request) -> JSONResponse:
        eng = wctx.automation_engine or (getattr(wctx.state, "automation_engine", None) if wctx.state else None)
        try:
            aid = int(request.path_params.get("aid", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid automation ID"}, status_code=400)
        if eng is not None and hasattr(eng, "run_now"):
            res = await eng.run_now(aid)
            return JSONResponse({"ok": True, "result": res})
        return JSONResponse({"ok": False, "error": "Automation engine not active"}, status_code=503)

    async def api_skills(request: Request) -> JSONResponse:
        mgr = wctx.skill_manager or (getattr(wctx.state, "skill_manager", None) if wctx.state else None)
        if request.method == "GET":
            items = mgr.list_skills() if (mgr and hasattr(mgr, "list_skills")) else []
            return JSONResponse({"ok": True, "skills": items})
        if not mgr or not hasattr(mgr, "create_skill"):
            return JSONResponse({"ok": False, "error": "Skill manager unavailable"}, status_code=503)
        body = await _json_body(request)
        skill = mgr.create_skill(
            name=str(body.get("name") or "Custom Skill"),
            description=str(body.get("description") or ""),
            instructions=str(body.get("instructions") or ""),
            triggers=body.get("triggers") if isinstance(body.get("triggers"), list) else [],
        )
        return JSONResponse({"ok": True, "skill": skill})

    async def api_delete_skill(request: Request) -> JSONResponse:
        mgr = wctx.skill_manager or (getattr(wctx.state, "skill_manager", None) if wctx.state else None)
        slug = str(request.path_params.get("slug") or "").strip()
        if not mgr or not hasattr(mgr, "delete_skill"):
            return JSONResponse({"ok": False, "error": "Skill manager unavailable"}, status_code=503)
        ok = mgr.delete_skill(slug)
        return JSONResponse({"ok": bool(ok), "slug": slug})

    async def api_mcp(request: Request) -> JSONResponse:
        mcp = wctx.mcp_manager
        from core.tools.mcp_client import MCP_PRESET_CATALOG

        servers: list[dict[str, Any]] = []
        if mcp is not None and hasattr(mcp, "list_servers"):
            servers = mcp.list_servers()
        return JSONResponse({"ok": True, "servers": servers, "presets": MCP_PRESET_CATALOG})

    async def api_mcp_install(request: Request) -> JSONResponse:
        mcp = wctx.mcp_manager
        if not mcp or not hasattr(mcp, "install_preset"):
            return JSONResponse({"ok": False, "error": "MCP manager unavailable"}, status_code=503)
        body = await _json_body(request)
        preset_id = str(body.get("preset_id") or "").strip()
        env_overrides = body.get("env") if isinstance(body.get("env"), Mapping) else None
        extra_args = body.get("args") if isinstance(body.get("args"), list) else None
        try:
            entry = mcp.install_preset(preset_id, extra_args=extra_args, env_overrides=env_overrides)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "server": entry})

    async def api_mcp_delete(request: Request) -> JSONResponse:
        mcp = wctx.mcp_manager
        name = str(request.path_params.get("name") or "").strip()
        if not mcp or not hasattr(mcp, "remove_server"):
            return JSONResponse({"ok": False, "error": "MCP manager unavailable"}, status_code=503)
        ok = mcp.remove_server(name, registry=wctx.tools)
        return JSONResponse({"ok": bool(ok), "name": name})

    async def api_runs(_request: Request) -> JSONResponse:
        from core.tools.shell_tools import get_background_process_manager

        sub_mgr = wctx.subagent_manager or (getattr(wctx.state, "subagent_manager", None) if wctx.state else None)
        subagents = sub_mgr.list_runs(limit=30) if (sub_mgr and hasattr(sub_mgr, "list_runs")) else []
        proj_runs = (
            await asyncio.to_thread(wctx.memory.list_project_runs, limit=30)
            if (wctx.memory and hasattr(wctx.memory, "list_project_runs"))
            else []
        )
        shell_jobs = get_background_process_manager().list_all()
        return JSONResponse(
            {
                "ok": True,
                "subagents": subagents,
                "project_runs": proj_runs,
                "shell_jobs": shell_jobs,
            }
        )

    async def api_cancel_run(request: Request) -> JSONResponse:
        rid = str(request.path_params.get("run_id") or "").strip()
        sub_mgr = wctx.subagent_manager or (getattr(wctx.state, "subagent_manager", None) if wctx.state else None)
        if rid.startswith("sub_") and sub_mgr and hasattr(sub_mgr, "cancel"):
            return JSONResponse({"ok": sub_mgr.cancel(rid), "run_id": rid})
        if wctx.project_orchestrator and rid.isdigit():
            res = await wctx.project_orchestrator.cancel_run(int(rid), reason="workbench_cancel")
            return JSONResponse({"ok": bool(res.get("ok")), "run_id": rid})
        return JSONResponse({"ok": False, "error": f"Unknown run: {rid}"}, status_code=404)

    async def api_context_windows(_request: Request) -> JSONResponse:
        st = wctx.state
        hist = []
        if st is not None and hasattr(st, "window_history"):
            seen: set[str] = set()
            for tr in reversed(list(st.window_history)):
                key = f"{getattr(tr, 'process', '')}|{getattr(tr, 'title', '')}"
                if key in seen:
                    continue
                seen.add(key)
                hist.append(
                    {
                        "process": str(getattr(tr, "process", "")),
                        "title": str(getattr(tr, "title", "")),
                    }
                )
                if len(hist) >= 15:
                    break
        return JSONResponse({"ok": True, "windows": hist})

    async def api_context_tabs(_request: Request) -> JSONResponse:
        bb = wctx.browser_bridge
        tabs: list[dict[str, Any]] = []
        if bb is not None and hasattr(bb, "list_tabs"):
            try:
                res = await bb.list_tabs()
                if isinstance(res, list):
                    tabs = res
                elif isinstance(res, Mapping) and isinstance(res.get("tabs"), list):
                    tabs = list(res["tabs"])
            except Exception:
                pass
        return JSONResponse({"ok": True, "tabs": tabs})

    async def api_context_files(request: Request) -> JSONResponse:
        base_raw = str(
            request.query_params.get("dir")
            or (getattr(wctx.state, "active_workspace_path", "") if wctx.state else "")
            or os.getcwd()
        ).strip()
        q = str(request.query_params.get("q") or "").strip().lower()
        base = Path(os.path.expandvars(os.path.expanduser(base_raw))).resolve(strict=False)
        items: list[dict[str, Any]] = []
        if base.is_dir():
            try:
                for entry in sorted(base.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                    if entry.name.startswith(".") and entry.name not in (".env.example",):
                        continue
                    if entry.name in ("node_modules", "__pycache__", ".venv", ".git", "dist"):
                        continue
                    if q and q not in entry.name.lower():
                        continue
                    items.append(
                        {
                            "name": entry.name,
                            "path": str(entry),
                            "is_dir": entry.is_dir(),
                        }
                    )
                    if len(items) >= 40:
                        break
            except OSError:
                pass
        return JSONResponse({"ok": True, "dir": str(base), "files": items})

    async def api_voice_ptt(request: Request) -> JSONResponse:
        body = await _json_body(request)
        payload: dict[str, Any] = {}
        if "active" in body and body["active"] is not None:
            payload["active"] = bool(body["active"])
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(topic="voice.cmd.voice_ptt", payload=payload, source="web_server", priority=Priority.HIGH)
            )
        return JSONResponse({"ok": True})

    async def api_voice_live(request: Request) -> JSONResponse:
        body = await _json_body(request)
        enabled = bool(body.get("enabled", False))
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(
                    topic="voice.cmd.voice_live_set",
                    payload={"enabled": enabled},
                    source="web_server",
                    priority=Priority.HIGH,
                )
            )
        return JSONResponse({"ok": True, "enabled": enabled})

    async def api_voice_barge_in(_request: Request) -> JSONResponse:
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(topic="voice.cmd.voice_barge_in", payload={}, source="web_server", priority=Priority.HIGH)
            )
        return JSONResponse({"ok": True})

    async def spa_fallback(request: Request) -> Response:
        index_html = dist_dir / "index.html"
        if index_html.is_file():
            return FileResponse(index_html)
        return JSONResponse(
            {
                "ok": True,
                "message": "Kiri Workbench API is running. Run `npm.cmd run build` in web/ to build the UI bundle.",
                "path": str(request.url.path),
            }
        )

    routes: list[Any] = [
        Route("/api/health", api_health, methods=["GET"]),
        Route("/api/bootstrap", api_bootstrap, methods=["GET"]),
        Route("/api/threads", api_list_threads, methods=["GET"]),
        Route("/api/threads", api_create_thread, methods=["POST"]),
        Route("/api/threads/{thread_id}", api_update_thread, methods=["PATCH"]),
        Route("/api/threads/{thread_id}", api_delete_thread, methods=["DELETE"]),
        Route("/api/threads/{thread_id}/messages", api_thread_messages, methods=["GET"]),
        Route("/api/threads/{thread_id}/artifacts", api_thread_artifacts, methods=["GET"]),
        Route("/api/chat/send", api_chat_send, methods=["POST"]),
        Route("/api/chat/approval", api_chat_approval, methods=["POST"]),
        Route("/api/trust", api_trust, methods=["GET", "POST"]),
        Route("/api/dnd", api_dnd, methods=["GET", "POST"]),
        Route("/api/overlay/compact", api_overlay_compact, methods=["POST"]),
        Route("/api/voice/ptt", api_voice_ptt, methods=["POST"]),
        Route("/api/voice/live", api_voice_live, methods=["POST"]),
        Route("/api/voice/barge_in", api_voice_barge_in, methods=["POST"]),
        Route("/api/models", api_models, methods=["GET"]),
        Route("/api/settings", api_settings, methods=["GET", "POST"]),
        Route("/api/memory", api_memory, methods=["GET"]),
        Route("/api/memory/{mem_id}", api_delete_memory, methods=["DELETE"]),
        Route("/api/automations", api_automations, methods=["GET", "POST"]),
        Route("/api/automations/{aid}", api_automation_item, methods=["PATCH", "DELETE"]),
        Route("/api/automations/{aid}/run", api_automation_run, methods=["POST"]),
        Route("/api/skills", api_skills, methods=["GET", "POST"]),
        Route("/api/skills/{slug}", api_delete_skill, methods=["DELETE"]),
        Route("/api/mcp", api_mcp, methods=["GET"]),
        Route("/api/mcp/install", api_mcp_install, methods=["POST"]),
        Route("/api/mcp/{name}", api_mcp_delete, methods=["DELETE"]),
        Route("/api/runs", api_runs, methods=["GET"]),
        Route("/api/runs/{run_id}/cancel", api_cancel_run, methods=["POST"]),
        Route("/api/context/windows", api_context_windows, methods=["GET"]),
        Route("/api/context/tabs", api_context_tabs, methods=["GET"]),
        Route("/api/context/files", api_context_files, methods=["GET"]),
    ]

    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        routes.append(Mount("/assets", app=StaticFiles(directory=str(assets_dir)), name="assets"))
    routes.append(Route("/{path:path}", spa_fallback, methods=["GET"]))

    app = Starlette(routes=routes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8768",
            "http://localhost:8768",
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return app


class WorkbenchServer:
    """Async Uvicorn loopback server hosting Kiri Workbench REST API & static SPA."""

    def __init__(
        self,
        wctx: WorkbenchContext,
        *,
        host: str = "127.0.0.1",
        port: int = 8768,
    ) -> None:
        self.wctx = wctx
        self.host = str(host or "127.0.0.1")
        env_port = str(os.environ.get("DESKTOP_FRIEND_WEB_PORT", "") or "").strip()
        if env_port.isdigit():
            self.port = int(env_port)
        else:
            self.port = int(port)
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def start(self) -> None:
        import uvicorn

        app = build_workbench_app(self.wctx)
        config = uvicorn.Config(
            app,
            host=self.host,
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._task = asyncio.create_task(self._server.serve(), name="kiri_workbench_http")
        # Wait briefly until sockets bind or fail
        for _ in range(30):
            if getattr(self._server, "started", False) or self._task.done():
                break
            await asyncio.sleep(0.05)
        logger.info("Kiri Workbench HTTP gateway listening on %s", self.url)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=3.0)
            except TimeoutError:
                self._task.cancel()
        self._server = None
        self._task = None
