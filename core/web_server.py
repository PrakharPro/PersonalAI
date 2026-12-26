from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from core.bus import Event, Priority
from core.providers import list_provider_catalog
from core.rsi.config import assert_git_repo_root, is_forbidden_secret_path, sanitize_rsi_text
from core.tools.approval_cards import build_approval_card
from core.tools.policy import normalize_trust_mode

try:
    from core.tools.workspace import hidden_window_creationflags, is_reparse_or_junction
except ImportError:
    _REPARSE_ATTR = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))

    def hidden_window_creationflags() -> dict[str, Any]:
        if sys.platform == "win32":
            return {"creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))}
        return {}

    def is_reparse_or_junction(path: Path) -> bool:
        try:
            st_res = os.lstat(path)
            if stat.S_ISLNK(st_res.st_mode):
                return True
            return bool(getattr(st_res, "st_file_attributes", 0) & _REPARSE_ATTR)
        except OSError:
            return False


logger = logging.getLogger(__name__)

_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MAX_UPLOAD_FILE_BYTES = 20 * 1024 * 1024
_MAX_UPLOAD_REQUEST_BYTES = 25 * 1024 * 1024
_MAX_UPLOAD_FILES = 20
_RASTER_EXT_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_TEXT_CODE_EXTS: frozenset[str] = frozenset(
    {
        ".txt",
        ".md",
        ".csv",
        ".tsv",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".html",
        ".htm",
        ".xml",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".css",
        ".scss",
        ".less",
        ".sql",
        ".sh",
        ".ps1",
        ".bat",
        ".cmd",
        ".log",
        ".rs",
        ".go",
        ".java",
        ".c",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".kt",
        ".scala",
        ".graphql",
        ".prisma",
        ".proto",
        ".ipynb",
        ".dockerfile",
        ".ini",
        ".cfg",
        ".conf",
        ".vue",
        ".svelte",
        ".astro",
    }
)
_DOC_EXTS: frozenset[str] = frozenset({".pdf", ".docx", ".xlsx"})
_ALLOWED_UPLOAD_EXTS: frozenset[str] = frozenset(_RASTER_EXT_MIMES) | _TEXT_CODE_EXTS | _DOC_EXTS
_TERMINAL_PROJECT_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled", "timed_out", "quota_exhausted", "interrupted"}
)
_ACTIVE_WORKER_STATUSES: frozenset[str] = frozenset({"queued", "running", "requeued"})
_ACTIVE_RSI_STATUSES: frozenset[str] = frozenset(
    {"queued", "diagnosing", "planning", "building", "verifying", "queued_for_merge", "merging", "running"}
)
_IGNORED_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".rsi_worktrees",
        "project_worktrees",
    }
)


class _UploadAbort(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = str(message)


def _get_uploads_root(wctx: WorkbenchContext) -> Path:
    cfg = wctx.config or {}
    raw_custom = cfg.get("uploads_dir")
    if isinstance(raw_custom, (str, Path)) and str(raw_custom).strip():
        return Path(raw_custom).resolve(strict=False)
    mem = wctx.memory
    if mem is not None:
        db_path = getattr(mem, "db_path", None)
        if db_path is not None and str(db_path) != ":memory:":
            return (Path(db_path).resolve(strict=False).parent / "uploads").resolve(strict=False)
    return (Path(__file__).resolve().parent.parent / "data" / "uploads").resolve(strict=False)


def _validate_thread_id(raw: Any) -> str | None:
    tid = str(raw or "").strip()
    if not tid or not _THREAD_ID_RE.fullmatch(tid):
        return None
    return tid


def _sanitize_upload_filename(raw_name: str) -> str:
    base = Path(str(raw_name or "").replace("\\", "/")).name
    base = _CTRL_CHARS_RE.sub("", base).strip()
    if not base or base in (".", ".."):
        return "file"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip(".")
    if not cleaned:
        return "file"
    if len(cleaned) > 120:
        stem = Path(cleaned).stem[:96]
        ext = Path(cleaned).suffix[:20]
        cleaned = f"{stem}{ext}"
    return cleaned


def _jail_attachment_path(raw_path: str, thread_upload_dir: Path) -> Path | None:
    p_str = str(raw_path or "").strip()
    if not p_str:
        return None
    try:
        if not thread_upload_dir.is_dir() or is_reparse_or_junction(thread_upload_dir):
            return None
        cand_raw = Path(p_str)
        if cand_raw.is_symlink() or is_reparse_or_junction(cand_raw):
            return None
        resolved_dir = thread_upload_dir.resolve(strict=True)
        resolved_cand = cand_raw.resolve(strict=True)
        if resolved_cand.parent != resolved_dir:
            return None
        if not resolved_cand.is_file() or is_reparse_or_junction(resolved_cand):
            return None
        return resolved_cand
    except OSError:
        return None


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
    worker: Any = None
    rsi_orchestrator: Any = None
    automation_engine: Any = None
    skill_manager: Any = None
    browser_bridge: Any = None
    indexer: Any = None
    team_coordinator: Any = None
    workflow_engine: Any = None
    research_engine: Any = None
    computer_use_agent: Any = None
    experience_engine: Any = None
    tool_forge: Any = None
    checkpoint_manager: Any = None
    mission_engine: Any = None
    council_engine: Any = None
    recall_engine: Any = None
    app_studio: Any = None
    goal_planner: Any = None
    telemetry_engine: Any = None
    remote_bridge: Any = None
    celestia_reasoner: Any = None
    simulation_arena: Any = None
    foresight_engine: Any = None
    prompt_evolver: Any = None
    immune_system: Any = None
    ouroboros_engine: Any = None
    compute_governor: Any = None
    capability_sentinel: Any = None
    token_optimizer: Any = None
    heavenly_principles: Any = None
    shade_conclave: Any = None
    celestia_autonomy: Any = None
    celestia_parliament: Any = None
    celestia_jobs: Any = None
    steward_engine: Any = None
    user_twin: Any = None
    ws_url: str = "ws://127.0.0.1:8765"
    web_dist_dir: Path | None = None
    repo_root: Path | None = None


_TREE_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        "data",
        ".rsi_worktrees",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".next",
        "target",
    }
)

_DEFAULT_VOICE_PRESETS: dict[str, dict[str, Any]] = {
    "aria": {"id": "aria", "label": "Aria (Expressive)", "voice": "en-US-AriaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "friendly"},
    "jenny": {"id": "jenny", "label": "Jenny (Warm)", "voice": "en-US-JennyNeural", "rate": "+0%", "pitch": "+0Hz", "style": "assistant"},
    "guy": {"id": "guy", "label": "Guy (Clear)", "voice": "en-US-GuyNeural", "rate": "+0%", "pitch": "+0Hz", "style": "newscast"},
    "sonia": {"id": "sonia", "label": "Sonia (British)", "voice": "en-GB-SoniaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "cheerful"},
    "ryan": {"id": "ryan", "label": "Ryan (British)", "voice": "en-GB-RyanNeural", "rate": "+0%", "pitch": "+0Hz", "style": "chat"},
    "steffan": {"id": "steffan", "label": "Steffan (Studio)", "voice": "en-US-SteffanNeural", "rate": "+0%", "pitch": "+0Hz", "style": "calm"},
}


def _to_jsonable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_to_jsonable(v) for v in obj]
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return _to_jsonable(to_dict())
    if hasattr(obj, "__dataclass_fields__"):
        from dataclasses import asdict

        return _to_jsonable(asdict(obj))
    if hasattr(obj, "__dict__"):
        return {
            str(k): _to_jsonable(v)
            for k, v in vars(obj).items()
            if not str(k).startswith("_") and not callable(v)
        }
    return str(obj)


_COMMAND_CENTER_ACTIVITY_TOPICS: tuple[str, ...] = (
    "steward.*",
    "chat.tool_trace",
    "self_rag.*",
    "rag.*",
    "indexer.progress",
    "memory.*",
    "experience.fix.recorded",
    "experience.playbook.recorded",
    "experience.graph.updated",
    "telemetry.turn.recorded",
)
_RAG_TOOL_NAMES: frozenset[str] = frozenset({"knowledge_search", "knowledge_manage"})
_MEMORY_TOOL_NAMES: frozenset[str] = frozenset(
    {"memory_add", "memory_manage", "memory_update", "memory_forget", "experience_record"}
)


def _normalize_rag_status(raw: Any) -> dict[str, Any]:
    d = _to_jsonable(raw) if isinstance(raw, Mapping) else {}
    if not isinstance(d, dict):
        d = {}
    raw_chunks = d.get("chunks") if d.get("chunks") is not None else (
        d.get("total_chunks") if d.get("total_chunks") is not None else (d.get("chunk_count") or 0)
    )
    raw_files = d.get("files") if d.get("files") is not None else (
        d.get("total_files") if d.get("total_files") is not None else (d.get("file_count") or 0)
    )
    try:
        chunks = int(raw_chunks)
    except (TypeError, ValueError):
        chunks = 0
    try:
        files = int(raw_files)
    except (TypeError, ValueError):
        files = 0
    d["chunks"] = chunks
    d["total_chunks"] = chunks
    d["files"] = files
    d["total_files"] = files
    return d


def _parse_activity_ts(raw_ts: Any) -> tuple[float, str]:
    epoch: float | None = None
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        val = float(raw_ts)
        if math.isfinite(val) and val > 0:
            epoch = val
    elif isinstance(raw_ts, str) and raw_ts.strip():
        txt = raw_ts.strip()
        try:
            parsed = float(txt)
            if math.isfinite(parsed) and parsed > 0:
                epoch = parsed
        except ValueError:
            try:
                dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                epoch = dt.timestamp()
            except ValueError:
                epoch = None
    if epoch is None:
        epoch = time.time()
    iso_ts = datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return epoch, iso_ts


def _sanitize_activity_details(obj: Any, *, depth: int = 0) -> Any:
    if depth >= 4:
        if isinstance(obj, str):
            return sanitize_rsi_text(obj, max_len=300)
        return _to_jsonable(obj) if isinstance(obj, (int, float, bool)) or obj is None else sanitize_rsi_text(str(obj), max_len=300)
    j = _to_jsonable(obj)
    if j is None or isinstance(j, (int, float, bool)):
        return j
    if isinstance(j, str):
        return sanitize_rsi_text(j, max_len=1600)
    if isinstance(j, list):
        return [_sanitize_activity_details(v, depth=depth + 1) for v in j[:12]]
    if isinstance(j, Mapping):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(j.items()):
            if idx >= 24:
                break
            out[sanitize_rsi_text(str(k), max_len=64, single_line=True)] = _sanitize_activity_details(v, depth=depth + 1)
        return out
    return sanitize_rsi_text(str(j), max_len=400)


def format_command_center_activity_event(
    topic: str,
    payload: Mapping[str, Any] | None,
    *,
    ts: Any = None,
    source: str = "",
    event_id: str | None = None,
) -> dict[str, Any]:
    tp = str(topic or "activity").strip() or "activity"
    p: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    epoch, iso_ts = _parse_activity_ts(ts if ts is not None else (p.get("ts") or p.get("created_at") or p.get("updated_at")))
    details: dict[str, Any] = dict(p)
    category = "tool"
    eff_source = str(source or "").strip()
    title = tp.replace(".", " ").title()
    summary = tp
    status = "ok"
    eid = str(event_id or "").strip()

    if tp == "chat.tool_trace":
        tool_name = str(p.get("tool_name") or p.get("tool") or p.get("name") or "tool").strip()
        raw_status = str(p.get("status") or "").strip().lower()
        if raw_status == "running":
            status = "running"
        elif raw_status in ("err", "error", "failed") or p.get("ok") is False or bool(p.get("error")):
            status = "error"
        else:
            status = "ok"
        if not eid:
            eid = f"tool:{p['trace_id']}" if p.get("trace_id") else f"tool:{tool_name}:{int(epoch * 1000)}"
        if tool_name in _RAG_TOOL_NAMES:
            category = "self_rag"
            eff_source = eff_source or "self_rag"
            parsed_out: Mapping[str, Any] | None = None
            raw_preview = p.get("output_preview")
            if isinstance(raw_preview, str) and raw_preview.strip().startswith("{"):
                try:
                    cand = json.loads(raw_preview)
                    if isinstance(cand, Mapping):
                        parsed_out = cand
                except (ValueError, TypeError):
                    parsed_out = None
            hit_count: int | None = None
            if parsed_out is not None and isinstance(parsed_out.get("results"), list):
                res_list = parsed_out["results"]
                details["chunks"] = res_list[:8]
                if parsed_out.get("query") is not None:
                    details["query"] = parsed_out.get("query")
                if parsed_out.get("scope") is not None:
                    details["scope"] = parsed_out.get("scope")
                raw_cnt = parsed_out.get("count")
                hit_count = int(raw_cnt) if isinstance(raw_cnt, (int, float)) and not isinstance(raw_cnt, bool) else len(res_list)
                details["hit_count"] = hit_count
            title = f"Self-RAG {tool_name} ({hit_count} hits)" if hit_count is not None else f"Self-RAG {tool_name}"
            q_hint = str(parsed_out.get("query") or "") if parsed_out is not None else ""
            summary = str(p.get("summary") or q_hint or p.get("args_preview") or tool_name)
        elif tool_name in _MEMORY_TOOL_NAMES:
            category = "memory"
            eff_source = eff_source or "memory"
            title = f"Memory tool: {tool_name}"
            summary = str(p.get("summary") or p.get("args_preview") or tool_name)
        else:
            category = "tool"
            eff_source = eff_source or "brain"
            dur = p.get("duration_ms")
            dur_suffix = f" ({int(dur)}ms)" if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur > 0 else ""
            title = f"Tool: {tool_name}{dur_suffix}"
            summary = str(p.get("summary") or p.get("error") or p.get("args_preview") or tool_name)
    elif tp.startswith(("self_rag.", "rag.")) or tp == "indexer.progress":
        category = "self_rag"
        eff_source = eff_source or "indexer"
        stage_val = str(p.get("stage") or "").strip().lower()
        trace_id_val = str(p.get("trace_id") or "").strip()
        if tp == "indexer.progress":
            st_lbl = str(p.get("status") or p.get("action") or "indexed").strip()
            fp = str(p.get("file_path") or p.get("root_path") or "").strip()
            title = f"RAG index {st_lbl}: {Path(fp).name if fp else 'workspace'}"
            chunks_n = p.get("chunks_indexed") if p.get("chunks_indexed") is not None else p.get("files_indexed")
            summary = str(p.get("message") or (f"{fp} ({chunks_n} chunks)" if chunks_n is not None and fp else fp or st_lbl))
            status = "error" if st_lbl in ("error", "failed") else ("running" if st_lbl in ("started", "indexing") else "ok")
        elif tp == "self_rag.retrieval_start" or stage_val == "retrieval_start":
            eff_source = str(source or "brain").strip() or "brain"
            query = str(p.get("query") or "").strip()
            scope = str(p.get("scope") or "all").strip()
            details["stage"] = "retrieval_start"
            title = str(p.get("title") or f"Self-RAG retrieval started ({scope})")
            summary = str(p.get("summary") or (f"[{scope}] {query}" if query else f"Searching {scope}..."))
            status = "running"
            if not eid:
                eid = f"rag:start:{trace_id_val}" if trace_id_val else f"rag:{tp}:{int(epoch * 1_000_000)}"
        elif tp == "self_rag.chunks_fetched" or stage_val == "chunks_fetched":
            eff_source = str(source or "brain").strip() or "brain"
            raw_hits = p.get("chunks") if isinstance(p.get("chunks"), list) else []
            raw_hc = p.get("hit_count")
            hit_count = int(raw_hc) if isinstance(raw_hc, (int, float)) and not isinstance(raw_hc, bool) else len(raw_hits)
            query = str(p.get("query") or "").strip()
            scope = str(p.get("scope") or "all").strip()
            details["stage"] = "chunks_fetched"
            details["chunks"] = raw_hits[:8]
            details["hit_count"] = hit_count
            dur = p.get("duration_ms")
            dur_s = f" ({int(dur)}ms)" if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur > 0 else ""
            title = str(p.get("title") or f"Self-RAG fetched {hit_count} chunk{'s' if hit_count != 1 else ''}{dur_s}")
            summary = str(p.get("summary") or (f"[{scope}] {query}" if query else f"{hit_count} chunk(s) retrieved"))
            status = "error" if p.get("error") else "ok"
            if not eid:
                eid = f"rag:chunks:{trace_id_val}" if trace_id_val else f"rag:{tp}:{int(epoch * 1_000_000)}"
        elif tp == "self_rag.citation_ready" or stage_val == "citation_ready":
            eff_source = str(source or "brain").strip() or "brain"
            raw_cites = p.get("citations") if isinstance(p.get("citations"), list) else []
            raw_cc = p.get("citation_count")
            cite_count = int(raw_cc) if isinstance(raw_cc, (int, float)) and not isinstance(raw_cc, bool) else len(raw_cites)
            details["stage"] = "citation_ready"
            details["citations"] = raw_cites[:12]
            details["citation_count"] = cite_count
            title = str(p.get("title") or f"Self-RAG citations ready ({cite_count})")
            cite_labels = [
                str(c.get("label") or (Path(str(c["file_path"])).name if c.get("file_path") else ""))
                for c in raw_cites[:3]
                if isinstance(c, Mapping)
            ]
            cite_labels = [lbl for lbl in cite_labels if lbl]
            summary = str(p.get("summary") or (", ".join(cite_labels) if cite_labels else f"{cite_count} verified source(s)"))
            status = "error" if p.get("error") else "ok"
            if not eid:
                eid = f"rag:cite:{trace_id_val}" if trace_id_val else f"rag:{tp}:{int(epoch * 1_000_000)}"
        else:
            raw_hits = p.get("chunks") if isinstance(p.get("chunks"), list) else (
                p.get("hits") if isinstance(p.get("hits"), list) else (p.get("results") if isinstance(p.get("results"), list) else [])
            )
            raw_hc = p.get("hit_count")
            hit_count = int(raw_hc) if isinstance(raw_hc, (int, float)) and not isinstance(raw_hc, bool) else len(raw_hits)
            query = str(p.get("query") or "").strip()
            scope = str(p.get("scope") or "all").strip()
            if raw_hits:
                details["chunks"] = raw_hits[:8]
            title = str(p.get("title") or f"Self-RAG retrieval ({hit_count} hit{'s' if hit_count != 1 else ''})")
            top_fp = ""
            if raw_hits and isinstance(raw_hits[0], Mapping) and raw_hits[0].get("file_path"):
                top_fp = Path(str(raw_hits[0]["file_path"])).name
            if p.get("summary"):
                summary = str(p["summary"])
            elif query:
                summary = f"[{scope}] {query}" + (f" -> {top_fp}" if top_fp else "")
            else:
                summary = top_fp or tp
            status = "error" if p.get("error") else "ok"
        if not eid:
            seq_val = p.get("seq")
            eid = f"rag:{tp}:{seq_val}" if seq_val is not None else f"rag:{tp}:{int(epoch * 1000)}"
    elif tp.startswith("steward."):
        category = "steward"
        eff_source = eff_source or "steward"
        title = str(p.get("title") or tp.replace(".", " ").title())
        summary = str(p.get("summary") or p.get("where_you_left_off") or p.get("workspace") or p.get("regime") or p.get("status") or tp)
        if tp == "steward.proposal.created" or str(p.get("status") or "").lower() == "pending":
            status = "pending"
        elif p.get("error"):
            status = "error"
        else:
            status = "ok"
        if not eid:
            eid = f"steward:{p['id']}" if p.get("id") else f"steward:{tp}:{int(epoch * 1000)}"
    elif tp.startswith(("memory.", "experience.")):
        category = "memory"
        eff_source = eff_source or ("experience" if tp.startswith("experience.") else "memory")
        cat_tag = str(p.get("category") or p.get("action_type") or "").strip()
        title = str(p.get("title") or p.get("error_signature") or (f"Memory write [{cat_tag}]" if cat_tag else tp.replace(".", " ").title()))
        summary = str(p.get("summary") or p.get("content") or p.get("winning_fix") or tp)
        status = "error" if p.get("error") else "ok"
        if not eid:
            eid = f"mem:{tp}:{p['id']}" if p.get("id") is not None else f"mem:{tp}:{int(epoch * 1000)}"
    else:
        category = "tool"
        eff_source = eff_source or "brain"
        prov = str(p.get("provider") or "brain").strip()
        mod = str(p.get("model") or "").strip()
        tk = str(p.get("task_kind") or "general").strip()
        title = f"Brain turn: {prov}/{mod}" if mod else f"Brain turn: {prov}"
        try:
            total_ms = int(round(float(p.get("total_ms") or 0)))
        except (TypeError, ValueError):
            total_ms = 0
        try:
            in_t = int(p.get("input_tokens") or 0)
        except (TypeError, ValueError):
            in_t = 0
        try:
            hit_t = int(p.get("cached_tokens") or 0)
        except (TypeError, ValueError):
            hit_t = 0
        try:
            out_t = int(p.get("output_tokens") or 0)
        except (TypeError, ValueError):
            out_t = 0
        summary = f"{tk} • {total_ms}ms • {in_t} in ({hit_t} cached) / {out_t} out"
        status = "ok" if (p.get("ok", True) and not p.get("error_kind")) else "error"
        if not eid:
            eid = f"turn:{p['id']}" if p.get("id") is not None else f"turn:{prov}:{int(epoch * 1000)}"

    clean_details = _sanitize_activity_details(details)
    return {
        "id": sanitize_rsi_text(eid, max_len=128, single_line=True),
        "category": category,
        "topic": sanitize_rsi_text(tp, max_len=80, single_line=True),
        "title": sanitize_rsi_text(title, max_len=120, single_line=True),
        "summary": sanitize_rsi_text(summary, max_len=240, single_line=True),
        "status": status,
        "ts": epoch,
        "iso_ts": iso_ts,
        "source": sanitize_rsi_text(eff_source or category, max_len=48, single_line=True),
        "details": clean_details if isinstance(clean_details, dict) else {},
    }


def _derive_citation_from_chunk(raw: Mapping[str, Any], idx: int) -> dict[str, Any]:
    fp = str(raw.get("file_path") or "").strip()
    raw_mid = raw.get("memory_id") if raw.get("memory_id") is not None else (raw.get("id") if str(raw.get("source_type") or "") == "memory" else None)
    memory_id: int | None = None
    if isinstance(raw_mid, (int, str)) and not isinstance(raw_mid, bool):
        try:
            cand = int(str(raw_mid).strip())
            if cand > 0:
                memory_id = cand
        except ValueError:
            memory_id = None
    is_mem = str(raw.get("source_type") or "") == "memory" or (not fp and memory_id is not None)
    raw_score = raw.get("score")
    score: float | None = None
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) and math.isfinite(float(raw_score)):
        score = round(float(raw_score), 4)
    sl = int(raw.get("start_line") or 0) if isinstance(raw.get("start_line"), (int, float)) and not isinstance(raw.get("start_line"), bool) else 0
    el = int(raw.get("end_line") or sl) if isinstance(raw.get("end_line"), (int, float)) and not isinstance(raw.get("end_line"), bool) else sl
    category = str(raw.get("category") or raw.get("kind") or ("memory" if is_mem else "code")).strip()
    default_label = (
        (f"Memory #{memory_id} [{category}]" if memory_id is not None else f"Memory [{category}]")
        if is_mem
        else f"{Path(fp).name if fp else 'source'}:{sl}-{el}" if el != sl else f"{Path(fp).name if fp else 'source'}:{sl}"
    )
    return {
        "citation_id": str(raw.get("citation_id") or (f"M{idx}" if is_mem else f"S{idx}")),
        "source_type": "memory" if is_mem else "file",
        "label": str(raw.get("label") or default_label),
        "file_path": fp,
        "start_line": sl,
        "end_line": el,
        "symbol": str(raw.get("symbol") or ""),
        "memory_id": memory_id,
        "category": category,
        "scope": str(raw.get("scope") or ("memory" if is_mem else "workspace")),
        "score": score,
        "snippet": str(raw.get("snippet") or raw.get("content") or "")[:320],
    }


def aggregate_rag_traces(events: Sequence[Mapping[str, Any]], *, limit: int = 20) -> list[dict[str, Any]]:
    ordered_stages = ("retrieval_start", "chunks_fetched", "citation_ready")
    by_trace: dict[str, dict[str, Any]] = {}
    chronological = sorted(
        (ev for ev in events if isinstance(ev, Mapping)),
        key=lambda e: (float(e.get("ts") or 0.0), str(e.get("id") or "")),
    )
    for ev in chronological:
        if ev.get("category") != "self_rag":
            continue
        topic = str(ev.get("topic") or "")
        if topic == "indexer.progress":
            continue
        details = ev.get("details") if isinstance(ev.get("details"), Mapping) else {}
        trace_id = str(details.get("trace_id") or ev.get("id") or "").strip()
        if not trace_id:
            continue
        rec = by_trace.get(trace_id)
        if rec is None:
            rec = {
                "trace_id": trace_id,
                "thread_id": str(details.get("thread_id") or ""),
                "query": str(details.get("query") or ""),
                "scope": str(details.get("scope") or "all"),
                "source_kind": str(details.get("source_kind") or ("memory" if details.get("scope") == "memory" else "file")),
                "status": "retrieving",
                "stages": [],
                "hit_count": 0,
                "duration_ms": None,
                "chunks": [],
                "citations": [],
                "ts": float(ev.get("ts") or 0.0),
                "iso_ts": str(ev.get("iso_ts") or ""),
            }
            by_trace[trace_id] = rec
        ev_ts = float(ev.get("ts") or 0.0)
        if ev_ts >= float(rec["ts"]):
            rec["ts"] = ev_ts
            rec["iso_ts"] = str(ev.get("iso_ts") or rec["iso_ts"])
        if details.get("query"):
            rec["query"] = str(details["query"])
        if details.get("scope"):
            rec["scope"] = str(details["scope"])
        if details.get("source_kind"):
            rec["source_kind"] = str(details["source_kind"])
        if details.get("thread_id"):
            rec["thread_id"] = str(details["thread_id"])
        dur = details.get("duration_ms")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and math.isfinite(float(dur)):
            rec["duration_ms"] = int(round(float(dur)))
        raw_stage = str(details.get("stage") or "").strip().lower()
        if not raw_stage:
            if topic.endswith("retrieval_start"):
                raw_stage = "retrieval_start"
            elif topic.endswith("chunks_fetched"):
                raw_stage = "chunks_fetched"
            elif topic.endswith("citation_ready"):
                raw_stage = "citation_ready"
        if raw_stage in ordered_stages and raw_stage not in rec["stages"]:
            rec["stages"] = [s for s in ordered_stages if s in rec["stages"] or s == raw_stage]
        if isinstance(details.get("chunks"), list) and details["chunks"]:
            rec["chunks"] = [dict(c) for c in details["chunks"][:8] if isinstance(c, Mapping)]
        if isinstance(details.get("hit_count"), (int, float)) and not isinstance(details.get("hit_count"), bool):
            rec["hit_count"] = int(details["hit_count"])
        elif rec["chunks"] and not rec["hit_count"]:
            rec["hit_count"] = len(rec["chunks"])
        if isinstance(details.get("citations"), list) and details["citations"]:
            rec["citations"] = [
                _derive_citation_from_chunk(c, i)
                for i, c in enumerate((x for x in details["citations"][:12] if isinstance(x, Mapping)), start=1)
            ]
        ev_status = str(ev.get("status") or "").lower()
        if ev_status == "error" or details.get("error"):
            rec["status"] = "error"
        elif "citation_ready" in rec["stages"] or (topic in ("self_rag.retrieval", "chat.tool_trace") and ev_status == "ok"):
            rec["status"] = "ready"
        elif "chunks_fetched" in rec["stages"]:
            rec["status"] = "fetched"
        else:
            rec["status"] = "retrieving"

    out = list(by_trace.values())
    for rec in out:
        if not rec["citations"] and rec["chunks"]:
            rec["citations"] = [
                _derive_citation_from_chunk(c, i)
                for i, c in enumerate((x for x in rec["chunks"][:12] if isinstance(x, Mapping)), start=1)
            ]
    out.sort(key=lambda r: (float(r.get("ts") or 0.0), str(r.get("trace_id") or "")), reverse=True)
    return out[: max(1, int(limit))]


def format_sse_event(data: Any, *, event: str = "activity", event_id: str | None = None) -> str:
    lines: list[str] = []
    if event_id:
        clean_id = _CTRL_CHARS_RE.sub("", str(event_id)).strip()
        if clean_id:
            lines.append(f"id: {clean_id}")
    clean_ev = _CTRL_CHARS_RE.sub("", str(event or "activity")).strip() or "activity"
    lines.append(f"event: {clean_ev}")
    payload = json.dumps(_to_jsonable(data), ensure_ascii=False, separators=(",", ":"))
    lines.append(f"data: {payload}")
    return "\n".join(lines) + "\n\n"


def _resolve_indexer(wctx: WorkbenchContext) -> Any:
    if wctx.indexer is not None:
        return wctx.indexer
    if wctx.state is not None and getattr(wctx.state, "indexer", None) is not None:
        return getattr(wctx.state, "indexer")
    try:
        from core.indexer import KnowledgeIndexer

        mem_db = getattr(wctx.memory, "db_path", None) if wctx.memory is not None else None
        if mem_db is not None and str(mem_db) != ":memory:":
            idx_db = Path(mem_db).resolve(strict=False).parent / "knowledge_index.db"
        else:
            idx_db = _get_repo_root(wctx) / "data" / "knowledge_index.db"
        embedder = getattr(wctx.memory, "embedder", None) if wctx.memory is not None else None
        sig = inspect.signature(KnowledgeIndexer.__init__)
        kwargs: dict[str, Any] = {}
        if "db_path" in sig.parameters:
            kwargs["db_path"] = idx_db
        if "embedder" in sig.parameters and embedder is not None:
            kwargs["embedder"] = embedder
        inst = KnowledgeIndexer(**kwargs)
        wctx.indexer = inst
        return inst
    except Exception:
        logger.debug("KnowledgeIndexer unavailable", exc_info=True)
        return None


def _resolve_team_coordinator(wctx: WorkbenchContext) -> Any:
    if wctx.team_coordinator is not None:
        return wctx.team_coordinator
    if wctx.state is not None and getattr(wctx.state, "team_coordinator", None) is not None:
        return getattr(wctx.state, "team_coordinator")
    try:
        from core.team import TeamCoordinator

        sig = inspect.signature(TeamCoordinator.__init__)
        kwargs: dict[str, Any] = {}
        if "subagent_manager" in sig.parameters:
            kwargs["subagent_manager"] = wctx.subagent_manager
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        if "memory" in sig.parameters:
            kwargs["memory"] = wctx.memory
        inst = TeamCoordinator(**kwargs)
        wctx.team_coordinator = inst
        return inst
    except Exception:
        logger.debug("TeamCoordinator unavailable", exc_info=True)
        return None


def _resolve_workflow_engine(wctx: WorkbenchContext) -> Any:
    if wctx.workflow_engine is not None:
        return wctx.workflow_engine
    if wctx.state is not None and getattr(wctx.state, "workflow_engine", None) is not None:
        return getattr(wctx.state, "workflow_engine")
    try:
        from core.workflows import WorkflowEngine

        mem_db = getattr(wctx.memory, "db_path", None) if wctx.memory is not None else None
        if mem_db is not None and str(mem_db) != ":memory:":
            base_dir = Path(mem_db).resolve(strict=False).parent
        else:
            base_dir = _get_repo_root(wctx) / "data"
        sig = inspect.signature(WorkflowEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "workflows_path" in sig.parameters:
            kwargs["workflows_path"] = base_dir / "workflows.json"
        if "runs_path" in sig.parameters:
            kwargs["runs_path"] = base_dir / "workflow_runs.json"
        if "data_dir" in sig.parameters:
            kwargs["data_dir"] = base_dir
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        if "tools" in sig.parameters:
            kwargs["tools"] = wctx.tools
        if "memory" in sig.parameters:
            kwargs["memory"] = wctx.memory
        inst = WorkflowEngine(**kwargs)
        wctx.workflow_engine = inst
        return inst
    except Exception:
        logger.debug("WorkflowEngine unavailable", exc_info=True)
        return None


def _resolve_research_engine(wctx: WorkbenchContext) -> Any:
    if wctx.research_engine is not None:
        return wctx.research_engine
    if wctx.state is not None and getattr(wctx.state, "research_engine", None) is not None:
        return getattr(wctx.state, "research_engine")
    try:
        from core.research import DeepResearchEngine

        sig = inspect.signature(DeepResearchEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        if "tools" in sig.parameters:
            kwargs["tools"] = wctx.tools
        inst = DeepResearchEngine(**kwargs)
        wctx.research_engine = inst
        return inst
    except Exception:
        logger.debug("DeepResearchEngine unavailable", exc_info=True)
        return None


def _v7_data_dir(wctx: WorkbenchContext) -> Path:
    mem_db = getattr(wctx.memory, "db_path", None) if wctx.memory is not None else None
    if mem_db is not None and str(mem_db) != ":memory:":
        return Path(mem_db).resolve(strict=False).parent
    return _get_repo_root(wctx) / "data"


_V11_TEMP_DIRS: dict[int, Path] = {}


def _v11_data_dir(wctx: WorkbenchContext) -> Path:
    mem_db = getattr(wctx.memory, "db_path", None) if wctx.memory is not None else None
    if mem_db is not None and str(mem_db) != ":memory:":
        return Path(mem_db).resolve(strict=False).parent
    if wctx.repo_root is not None:
        return Path(wctx.repo_root).resolve(strict=False) / "data"
    wid = id(wctx)
    if wid not in _V11_TEMP_DIRS:
        import tempfile

        _V11_TEMP_DIRS[wid] = Path(tempfile.mkdtemp(prefix="kiri_v11_"))
    return _V11_TEMP_DIRS[wid]


def _get_token_optimizer(wctx: WorkbenchContext) -> Any:
    if wctx.token_optimizer is not None:
        return wctx.token_optimizer
    if wctx.state is not None and getattr(wctx.state, "token_optimizer", None) is not None:
        return getattr(wctx.state, "token_optimizer")
    try:
        from core.token_optimizer import TokenOptimizer

        gov = _resolve_compute_governor(wctx)
        inst = TokenOptimizer(
            state_path=_v11_data_dir(wctx) / "token_optimizer.json",
            event_bus=wctx.bus,
            governor=gov,
        )
        wctx.token_optimizer = inst
        if wctx.state is not None:
            try:
                setattr(wctx.state, "token_optimizer", inst)
            except Exception:
                pass
        return inst
    except Exception:
        logger.debug("TokenOptimizer unavailable", exc_info=True)
        return None


def _get_heavenly_principles(wctx: WorkbenchContext) -> Any:
    if wctx.heavenly_principles is not None:
        return wctx.heavenly_principles
    if wctx.state is not None and getattr(wctx.state, "heavenly_principles", None) is not None:
        return getattr(wctx.state, "heavenly_principles")
    try:
        from core.shades import HeavenlyPrinciples

        opt = _get_token_optimizer(wctx)
        inst = HeavenlyPrinciples(
            state_path=_v11_data_dir(wctx) / "heavenly_principles.json",
            event_bus=wctx.bus,
            token_optimizer=opt,
        )
        wctx.heavenly_principles = inst
        if wctx.state is not None:
            try:
                setattr(wctx.state, "heavenly_principles", inst)
            except Exception:
                pass
        return inst
    except Exception:
        logger.debug("HeavenlyPrinciples unavailable", exc_info=True)
        return None


def _get_shade_conclave(wctx: WorkbenchContext) -> Any:
    if wctx.shade_conclave is not None:
        return wctx.shade_conclave
    if wctx.state is not None and getattr(wctx.state, "shade_conclave", None) is not None:
        return getattr(wctx.state, "shade_conclave")
    hp = _get_heavenly_principles(wctx)
    if hp is None:
        return None
    try:
        from core.shade_conclave import ShadeConclaveManager

        opt = _get_token_optimizer(wctx)
        inst = ShadeConclaveManager(
            hp,
            archive_path=_v11_data_dir(wctx) / "shade_conclaves.jsonl",
            event_bus=wctx.bus,
            token_optimizer=opt,
        )
        wctx.shade_conclave = inst
        if wctx.state is not None:
            try:
                setattr(wctx.state, "shade_conclave", inst)
            except Exception:
                pass
        return inst
    except Exception:
        logger.debug("ShadeConclaveManager unavailable", exc_info=True)
        return None


def _get_celestia_autonomy(wctx: WorkbenchContext) -> Any:
    if wctx.celestia_autonomy is not None:
        return wctx.celestia_autonomy
    if wctx.state is not None and getattr(wctx.state, "celestia_autonomy", None) is not None:
        return getattr(wctx.state, "celestia_autonomy")
    hp = _get_heavenly_principles(wctx)
    conclave = _get_shade_conclave(wctx)
    if hp is None or conclave is None:
        return None
    _get_celestia_parliament(wctx)
    try:
        from core.celestia_autonomy import CelestiaAutonomyEngine

        rsi_dep = (
            getattr(wctx.rsi_orchestrator, "deployer", None)
            if wctx.rsi_orchestrator is not None
            else (getattr(wctx.state, "rsi_deployer", None) if wctx.state is not None else None)
        )
        ws_mgr = getattr(wctx.state, "workspace_manager", None) if wctx.state is not None else None
        inst = CelestiaAutonomyEngine(
            hp,
            conclave,
            state_dir=_v11_data_dir(wctx),
            brain=wctx.brain,
            tool_registry=wctx.tools,
            bus=wctx.bus,
            state=wctx.state,
            checkpoint_manager=wctx.checkpoint_manager,
            immune_system=wctx.immune_system,
            sentinel=wctx.capability_sentinel,
            compute_governor=wctx.compute_governor,
            foresight_engine=wctx.foresight_engine,
            experience_engine=wctx.experience_engine,
            recall_engine=wctx.recall_engine,
            ouroboros_engine=wctx.ouroboros_engine,
            memory=wctx.memory,
            rsi_orchestrator=wctx.rsi_orchestrator,
            rsi_deployer=rsi_dep,
            project_orchestrator=wctx.project_orchestrator,
            skill_manager=wctx.skill_manager,
            subagent_manager=wctx.subagent_manager,
            automation_engine=wctx.automation_engine,
            workspace_manager=ws_mgr,
            indexer=_resolve_indexer(wctx),
            simulation_arena=_resolve_simulation_arena(wctx),
            telemetry_engine=_resolve_telemetry_engine(wctx),
            steward_engine=_get_steward_engine(wctx),
            user_twin=_get_user_twin(wctx),
            repo_root=_get_repo_root(wctx),
        )
        wctx.celestia_autonomy = inst
        if wctx.state is not None:
            try:
                setattr(wctx.state, "celestia_autonomy", inst)
            except Exception:
                pass
        return inst
    except Exception:
        logger.debug("CelestiaAutonomyEngine unavailable", exc_info=True)
        return None


def _get_celestia_parliament(wctx: WorkbenchContext) -> Any:
    if wctx.celestia_parliament is not None:
        return wctx.celestia_parliament
    if wctx.state is not None and getattr(wctx.state, "celestia_parliament", None) is not None:
        inst = getattr(wctx.state, "celestia_parliament")
        wctx.celestia_parliament = inst
        return inst
    hp = _get_heavenly_principles(wctx)
    if hp is None:
        return None
    if getattr(hp, "_parliament", None) is not None:
        wctx.celestia_parliament = hp._parliament
        return hp._parliament
    try:
        from core.celestia_parliament import CelestiaParliamentEngine

        inst = CelestiaParliamentEngine(
            hp,
            state_path=_v11_data_dir(wctx) / "celestia_parliament.json",
            event_bus=wctx.bus,
        )
        wctx.celestia_parliament = inst
        if wctx.state is not None:
            try:
                setattr(wctx.state, "celestia_parliament", inst)
            except Exception:
                pass
        return inst
    except Exception:
        logger.debug("CelestiaParliamentEngine unavailable", exc_info=True)
        return None


def _get_user_twin(wctx: WorkbenchContext) -> Any:
    if wctx.user_twin is not None:
        return wctx.user_twin
    if wctx.state is not None and getattr(wctx.state, "user_twin", None) is not None:
        inst = getattr(wctx.state, "user_twin")
        wctx.user_twin = inst
        return inst
    try:
        from core.user_twin import UserTwinEngine

        data_dir = _v11_data_dir(wctx)
        inst = UserTwinEngine(
            state_path=data_dir / "user_twin.json",
            bus=wctx.bus,
            state=wctx.state,
            brain=wctx.brain,
            prompt_evolver=wctx.prompt_evolver,
        )
        wctx.user_twin = inst
        if wctx.state is not None:
            try:
                setattr(wctx.state, "user_twin", inst)
            except Exception:
                pass
        return inst
    except Exception:
        logger.debug("UserTwinEngine unavailable", exc_info=True)
        return None


def _get_steward_engine(wctx: WorkbenchContext) -> Any:
    if wctx.steward_engine is not None:
        return wctx.steward_engine
    if wctx.state is not None and getattr(wctx.state, "steward_engine", None) is not None:
        inst = getattr(wctx.state, "steward_engine")
        wctx.steward_engine = inst
        return inst
    try:
        from core.steward import StewardEngine

        data_dir = _v11_data_dir(wctx)
        inst = StewardEngine(
            state_path=data_dir / "steward_state.json",
            quarantine_dir=data_dir / "steward_quarantine",
            bus=wctx.bus,
            state=wctx.state,
            brain=wctx.brain,
            memory_store=wctx.memory,
            recall_engine=wctx.recall_engine,
            experience_engine=wctx.experience_engine,
            checkpoint_manager=wctx.checkpoint_manager,
            indexer=wctx.indexer,
            foresight_engine=wctx.foresight_engine,
            compute_governor=wctx.compute_governor,
            user_twin=_get_user_twin(wctx),
        )
        wctx.steward_engine = inst
        if wctx.state is not None:
            try:
                setattr(wctx.state, "steward_engine", inst)
            except Exception:
                pass
        return inst
    except Exception:
        logger.debug("StewardEngine unavailable", exc_info=True)
        return None


def _get_celestia_jobs(wctx: WorkbenchContext) -> Any:
    if wctx.celestia_jobs is not None:
        if wctx.bus is not None and hasattr(wctx.celestia_jobs, "bind_bus"):
            wctx.celestia_jobs.bind_bus(wctx.bus)
        return wctx.celestia_jobs
    if wctx.state is not None and getattr(wctx.state, "celestia_jobs", None) is not None:
        inst = getattr(wctx.state, "celestia_jobs")
        wctx.celestia_jobs = inst
        if wctx.bus is not None and hasattr(inst, "bind_bus"):
            inst.bind_bus(wctx.bus)
        return inst
    from core.celestia_jobs import CelestiaJobRegistry

    inst = CelestiaJobRegistry(bus=wctx.bus)
    wctx.celestia_jobs = inst
    if wctx.state is not None:
        try:
            setattr(wctx.state, "celestia_jobs", inst)
        except Exception:
            pass
    return inst


def _resolve_experience_engine(wctx: WorkbenchContext) -> Any:
    if wctx.experience_engine is not None:
        return wctx.experience_engine
    if wctx.state is not None and getattr(wctx.state, "experience_engine", None) is not None:
        return getattr(wctx.state, "experience_engine")
    try:
        from core.learning import ExperienceEngine

        sig = inspect.signature(ExperienceEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "db_path" in sig.parameters:
            kwargs["db_path"] = _v7_data_dir(wctx) / "experience_graph.db"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = ExperienceEngine(**kwargs)
        if hasattr(inst, "initialize"):
            inst.initialize()
        wctx.experience_engine = inst
        return inst
    except Exception:
        logger.debug("ExperienceEngine unavailable", exc_info=True)
        return None


def _resolve_tool_forge(wctx: WorkbenchContext) -> Any:
    if wctx.tool_forge is not None:
        return wctx.tool_forge
    if wctx.state is not None and getattr(wctx.state, "tool_forge", None) is not None:
        return getattr(wctx.state, "tool_forge")
    try:
        from core.tool_forge import ToolForge

        sig = inspect.signature(ToolForge.__init__)
        kwargs: dict[str, Any] = {}
        if "registry" in sig.parameters:
            kwargs["registry"] = wctx.tools
        if "forged_dir" in sig.parameters:
            kwargs["forged_dir"] = _v7_data_dir(wctx) / "forged_tools"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = ToolForge(**kwargs)
        if hasattr(inst, "load_all"):
            inst.load_all()
        wctx.tool_forge = inst
        return inst
    except Exception:
        logger.debug("ToolForge unavailable", exc_info=True)
        return None


def _resolve_checkpoint_manager(wctx: WorkbenchContext) -> Any:
    if wctx.checkpoint_manager is not None:
        return wctx.checkpoint_manager
    if wctx.state is not None and getattr(wctx.state, "checkpoint_manager", None) is not None:
        return getattr(wctx.state, "checkpoint_manager")
    try:
        from core.snapshots import CheckpointManager

        sig = inspect.signature(CheckpointManager.__init__)
        kwargs: dict[str, Any] = {}
        if "store_dir" in sig.parameters:
            kwargs["store_dir"] = _v7_data_dir(wctx) / "checkpoints"
        elif "base_dir" in sig.parameters:
            kwargs["base_dir"] = _v7_data_dir(wctx) / "checkpoints"
        elif "root_dir" in sig.parameters:
            kwargs["root_dir"] = _v7_data_dir(wctx) / "checkpoints"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = CheckpointManager(**kwargs)
        wctx.checkpoint_manager = inst
        return inst
    except Exception:
        logger.debug("CheckpointManager unavailable", exc_info=True)
        return None


def _resolve_mission_engine(wctx: WorkbenchContext) -> Any:
    if wctx.mission_engine is not None:
        return wctx.mission_engine
    if wctx.state is not None and getattr(wctx.state, "mission_engine", None) is not None:
        return getattr(wctx.state, "mission_engine")
    try:
        from core.missions import MissionEngine

        sig = inspect.signature(MissionEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "db_path" in sig.parameters:
            kwargs["db_path"] = _v7_data_dir(wctx) / "missions.db"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        if "tools" in sig.parameters:
            kwargs["tools"] = wctx.tools
        if "memory" in sig.parameters:
            kwargs["memory"] = wctx.memory
        inst = MissionEngine(**kwargs)
        if hasattr(inst, "initialize"):
            inst.initialize()
        wctx.mission_engine = inst
        return inst
    except Exception:
        logger.debug("MissionEngine unavailable", exc_info=True)
        return None


def _resolve_council_engine(wctx: WorkbenchContext) -> Any:
    if wctx.council_engine is not None:
        return wctx.council_engine
    if wctx.state is not None and getattr(wctx.state, "council_engine", None) is not None:
        return getattr(wctx.state, "council_engine")
    try:
        from core.council import CouncilEngine

        sig = inspect.signature(CouncilEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = CouncilEngine(**kwargs)
        wctx.council_engine = inst
        return inst
    except Exception:
        logger.debug("CouncilEngine unavailable", exc_info=True)
        return None


def _resolve_recall_engine(wctx: WorkbenchContext) -> Any:
    if wctx.recall_engine is not None:
        return wctx.recall_engine
    if wctx.state is not None and getattr(wctx.state, "recall_engine", None) is not None:
        return getattr(wctx.state, "recall_engine")
    try:
        from core.recall import TemporalRecallEngine

        sig = inspect.signature(TemporalRecallEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "db_path" in sig.parameters:
            kwargs["db_path"] = _v7_data_dir(wctx) / "temporal_recall.db"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = TemporalRecallEngine(**kwargs)
        if hasattr(inst, "initialize"):
            inst.initialize()
        wctx.recall_engine = inst
        return inst
    except Exception:
        logger.debug("TemporalRecallEngine unavailable", exc_info=True)
        return None


def _resolve_app_studio(wctx: WorkbenchContext) -> Any:
    if wctx.app_studio is not None:
        return wctx.app_studio
    if wctx.state is not None and getattr(wctx.state, "app_studio", None) is not None:
        return getattr(wctx.state, "app_studio")
    try:
        from core.miniapps import AppStudioEngine

        sig = inspect.signature(AppStudioEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "apps_dir" in sig.parameters:
            kwargs["apps_dir"] = _v7_data_dir(wctx) / "miniapps"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = AppStudioEngine(**kwargs)
        wctx.app_studio = inst
        return inst
    except Exception:
        logger.debug("AppStudioEngine unavailable", exc_info=True)
        return None


def _resolve_goal_planner(wctx: WorkbenchContext) -> Any:
    if wctx.goal_planner is not None:
        return wctx.goal_planner
    if wctx.state is not None and getattr(wctx.state, "goal_planner", None) is not None:
        return getattr(wctx.state, "goal_planner")
    try:
        from core.planner import GoalPlannerEngine

        sig = inspect.signature(GoalPlannerEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "plans_path" in sig.parameters:
            kwargs["plans_path"] = _v7_data_dir(wctx) / "goal_plans.json"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        inst = GoalPlannerEngine(**kwargs)
        wctx.goal_planner = inst
        return inst
    except Exception:
        logger.debug("GoalPlannerEngine unavailable", exc_info=True)
        return None


def _resolve_telemetry_engine(wctx: WorkbenchContext) -> Any:
    if wctx.telemetry_engine is not None:
        return wctx.telemetry_engine
    if wctx.state is not None and getattr(wctx.state, "telemetry_engine", None) is not None:
        return getattr(wctx.state, "telemetry_engine")
    try:
        from core.router_intel import RoutingTelemetryEngine

        sig = inspect.signature(RoutingTelemetryEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "db_path" in sig.parameters:
            kwargs["db_path"] = _v7_data_dir(wctx) / "telemetry.db"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = RoutingTelemetryEngine(**kwargs)
        if hasattr(inst, "initialize"):
            inst.initialize()
        wctx.telemetry_engine = inst
        return inst
    except Exception:
        logger.debug("RoutingTelemetryEngine unavailable", exc_info=True)
        return None


def _resolve_remote_bridge(wctx: WorkbenchContext) -> Any:
    if wctx.remote_bridge is not None:
        return wctx.remote_bridge
    if wctx.state is not None and getattr(wctx.state, "remote_bridge", None) is not None:
        return getattr(wctx.state, "remote_bridge")
    try:
        from core.remote_bridge import RemoteBridgeEngine

        sig = inspect.signature(RemoteBridgeEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "config_path" in sig.parameters:
            kwargs["config_path"] = _v7_data_dir(wctx) / "remote_bridge.json"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = RemoteBridgeEngine(**kwargs)
        wctx.remote_bridge = inst
        return inst
    except Exception:
        logger.debug("RemoteBridgeEngine unavailable", exc_info=True)
        return None


def _resolve_celestia_reasoner(wctx: WorkbenchContext) -> Any:
    if wctx.celestia_reasoner is not None:
        return wctx.celestia_reasoner
    if wctx.state is not None and getattr(wctx.state, "celestia_reasoner", None) is not None:
        return getattr(wctx.state, "celestia_reasoner")
    try:
        from core.celestia_reasoner import CelestiaReasoner

        sig = inspect.signature(CelestiaReasoner.__init__)
        kwargs: dict[str, Any] = {}
        if "trees_path" in sig.parameters:
            kwargs["trees_path"] = _v7_data_dir(wctx) / "celestia_trees.json"
        elif "store_path" in sig.parameters:
            kwargs["store_path"] = _v7_data_dir(wctx) / "celestia_trees.json"
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = CelestiaReasoner(**kwargs)
        wctx.celestia_reasoner = inst
        return inst
    except Exception:
        logger.debug("CelestiaReasoner unavailable", exc_info=True)
        return None


def _resolve_simulation_arena(wctx: WorkbenchContext) -> Any:
    if wctx.simulation_arena is not None:
        return wctx.simulation_arena
    if wctx.state is not None and getattr(wctx.state, "simulation_arena", None) is not None:
        return getattr(wctx.state, "simulation_arena")
    try:
        from core.celestia_arena import SimulationArena

        sig = inspect.signature(SimulationArena.__init__)
        kwargs: dict[str, Any] = {}
        if "arena_path" in sig.parameters:
            kwargs["arena_path"] = _v7_data_dir(wctx) / "celestia_arena.json"
        elif "store_path" in sig.parameters:
            kwargs["store_path"] = _v7_data_dir(wctx) / "celestia_arena.json"
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = SimulationArena(**kwargs)
        wctx.simulation_arena = inst
        return inst
    except Exception:
        logger.debug("SimulationArena unavailable", exc_info=True)
        return None


def _resolve_foresight_engine(wctx: WorkbenchContext) -> Any:
    if wctx.foresight_engine is not None:
        return wctx.foresight_engine
    if wctx.state is not None and getattr(wctx.state, "foresight_engine", None) is not None:
        return getattr(wctx.state, "foresight_engine")
    try:
        from core.foresight import ForesightEngine

        sig = inspect.signature(ForesightEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "db_path" in sig.parameters:
            kwargs["db_path"] = _v7_data_dir(wctx) / "foresight.db"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = ForesightEngine(**kwargs)
        if hasattr(inst, "initialize"):
            inst.initialize()
        wctx.foresight_engine = inst
        return inst
    except Exception:
        logger.debug("ForesightEngine unavailable", exc_info=True)
        return None


def _resolve_prompt_evolver(wctx: WorkbenchContext) -> Any:
    if wctx.prompt_evolver is not None:
        return wctx.prompt_evolver
    if wctx.state is not None and getattr(wctx.state, "prompt_evolver", None) is not None:
        return getattr(wctx.state, "prompt_evolver")
    try:
        from core.prompt_evolver import PromptEvolverEngine

        sig = inspect.signature(PromptEvolverEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "db_path" in sig.parameters:
            kwargs["db_path"] = _v7_data_dir(wctx) / "prompt_evolution.db"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = PromptEvolverEngine(**kwargs)
        if hasattr(inst, "initialize"):
            inst.initialize()
        wctx.prompt_evolver = inst
        return inst
    except Exception:
        logger.debug("PromptEvolverEngine unavailable", exc_info=True)
        return None


def _resolve_immune_system(wctx: WorkbenchContext) -> Any:
    if wctx.immune_system is not None:
        return wctx.immune_system
    if wctx.state is not None and getattr(wctx.state, "immune_system", None) is not None:
        return getattr(wctx.state, "immune_system")
    try:
        from core.immune_system import ImmuneSystem

        sig = inspect.signature(ImmuneSystem.__init__)
        kwargs: dict[str, Any] = {}
        if "ledger_path" in sig.parameters:
            kwargs["ledger_path"] = _v7_data_dir(wctx) / "immune_ledger.json"
        if "data_dir" in sig.parameters:
            kwargs["data_dir"] = _v7_data_dir(wctx)
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        if "tool_forge" in sig.parameters:
            kwargs["tool_forge"] = wctx.tool_forge
        if "brain" in sig.parameters:
            kwargs["brain"] = wctx.brain
        inst = ImmuneSystem(**kwargs)
        wctx.immune_system = inst
        return inst
    except Exception:
        logger.debug("ImmuneSystem unavailable", exc_info=True)
        return None


def _resolve_compute_governor(wctx: WorkbenchContext) -> Any:
    if wctx.compute_governor is not None:
        return wctx.compute_governor
    if wctx.state is not None and getattr(wctx.state, "compute_governor", None) is not None:
        return getattr(wctx.state, "compute_governor")
    try:
        from core.governor import ComputeGovernor

        sig = inspect.signature(ComputeGovernor.__init__)
        kwargs: dict[str, Any] = {}
        if "state_path" in sig.parameters:
            kwargs["state_path"] = _v7_data_dir(wctx) / "governor_state.json"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = ComputeGovernor(**kwargs)
        wctx.compute_governor = inst
        return inst
    except Exception:
        logger.debug("ComputeGovernor unavailable", exc_info=True)
        return None


def _resolve_capability_sentinel(wctx: WorkbenchContext) -> Any:
    if wctx.capability_sentinel is not None:
        return wctx.capability_sentinel
    if wctx.state is not None and getattr(wctx.state, "capability_sentinel", None) is not None:
        return getattr(wctx.state, "capability_sentinel")
    try:
        from core.sentinel import CapabilitySentinel

        sig = inspect.signature(CapabilitySentinel.__init__)
        kwargs: dict[str, Any] = {}
        if "history_path" in sig.parameters:
            kwargs["history_path"] = _v7_data_dir(wctx) / "sentinel_history.json"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        inst = CapabilitySentinel(**kwargs)
        wctx.capability_sentinel = inst
        return inst
    except Exception:
        logger.debug("CapabilitySentinel unavailable", exc_info=True)
        return None


def _resolve_ouroboros_engine(wctx: WorkbenchContext) -> Any:
    if wctx.ouroboros_engine is not None:
        return wctx.ouroboros_engine
    if wctx.state is not None and getattr(wctx.state, "ouroboros_engine", None) is not None:
        return getattr(wctx.state, "ouroboros_engine")
    try:
        from core.ouroboros import OuroborosEngine

        sig = inspect.signature(OuroborosEngine.__init__)
        kwargs: dict[str, Any] = {}
        if "cycles_path" in sig.parameters:
            kwargs["cycles_path"] = _v7_data_dir(wctx) / "ouroboros_cycles.json"
        if "bus" in sig.parameters:
            kwargs["bus"] = wctx.bus
        if "recall_engine" in sig.parameters:
            kwargs["recall_engine"] = _resolve_recall_engine(wctx)
        if "experience_engine" in sig.parameters:
            kwargs["experience_engine"] = _resolve_experience_engine(wctx)
        if "indexer" in sig.parameters:
            kwargs["indexer"] = _resolve_indexer(wctx)
        if "prompt_evolver" in sig.parameters:
            kwargs["prompt_evolver"] = _resolve_prompt_evolver(wctx)
        if "telemetry_engine" in sig.parameters:
            kwargs["telemetry_engine"] = _resolve_telemetry_engine(wctx)
        if "skill_manager" in sig.parameters:
            kwargs["skill_manager"] = wctx.skill_manager
        if "immune_system" in sig.parameters:
            kwargs["immune_system"] = _resolve_immune_system(wctx)
        if "sentinel" in sig.parameters:
            kwargs["sentinel"] = _resolve_capability_sentinel(wctx)
        if "memory_store" in sig.parameters:
            kwargs["memory_store"] = wctx.memory
        if "simulation_arena" in sig.parameters:
            kwargs["simulation_arena"] = _resolve_simulation_arena(wctx)
        if "repo_root" in sig.parameters:
            kwargs["repo_root"] = _get_repo_root(wctx)
        inst = OuroborosEngine(**kwargs)
        wctx.ouroboros_engine = inst
        return inst
    except Exception:
        logger.debug("OuroborosEngine unavailable", exc_info=True)
        return None


_MOBILE_REMOTE_PWA_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover" />
<meta name="theme-color" content="#090a0f" />
<title>Kiri Mobile Remote</title>
<style>
  :root{--bg:#090a0f;--panel:#131622;--border:rgba(255,255,255,.1);--text:#f3f5fa;--muted:#9aa4ba;--accent:#7c6cff;--ok:#34d399;--warn:#fbbf24;}
  *{box-sizing:border-box;}
  body{margin:0;background:var(--bg);color:var(--text);font-family:Inter,-apple-system,BlinkMacSystemFont,sans-serif;min-height:100dvh;display:flex;flex-direction:column;}
  header{padding:14px 16px;background:var(--panel);border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;position:sticky;top:0;z-index:10;}
  h1{margin:0;font-size:15px;font-weight:700;letter-spacing:-.02em;display:flex;align-items:center;gap:8px;}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--ok);}
  main{flex:1;padding:14px;display:flex;flex-direction:column;gap:12px;max-width:640px;width:100%;margin:0 auto;}
  .card{background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:12px 14px;}
  .row{display:flex;gap:8px;flex-wrap:wrap;}
  button{border:1px solid var(--border);background:rgba(124,108,255,.18);color:var(--text);padding:8px 12px;border-radius:10px;font-size:12px;font-weight:600;cursor:pointer;}
  button.primary{background:var(--accent);border-color:var(--accent);color:#fff;}
  input,textarea{width:100%;background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:10px;padding:10px 12px;font-size:13px;outline:none;}
  input:focus,textarea:focus{border-color:var(--accent);}
  .msgs{display:flex;flex-direction:column;gap:8px;max-height:42dvh;overflow-y:auto;}
  .msg{padding:9px 11px;border-radius:12px;font-size:13px;line-height:1.45;white-space:pre-wrap;}
  .msg.user{background:rgba(124,108,255,.2);align-self:flex-end;max-width:86%;}
  .msg.assistant{background:var(--bg);border:1px solid var(--border);align-self:flex-start;max-width:92%;}
  .muted{font-size:11.5px;color:var(--muted);}
  pre{margin:0;font-size:11px;color:var(--muted);white-space:pre-wrap;font-family:ui-monospace,Consolas,monospace;}
</style>
</head>
<body>
  <header>
    <h1><span class="dot"></span>Kiri Mobile Remote</h1>
    <span id="status" class="muted">Ready</span>
  </header>
  <main>
    <div id="pairCard" class="card">
      <div class="muted" style="margin-bottom:8px;">Pairing Token (auto-filled from QR code)</div>
      <div class="row">
        <input id="tok" placeholder="Enter pairing token" style="flex:1;" />
        <button class="primary" onclick="saveToken()">Connect</button>
      </div>
    </div>
    <div class="card">
      <div class="row" style="margin-bottom:8px;">
        <button onclick="loadPanel('missions')">Active Missions</button>
        <button onclick="loadPanel('recall')">Recall Summary</button>
        <button onclick="loadPanel('vitals')">System Vitals</button>
      </div>
      <pre id="panelOut">Tap a Quick Action to inspect Kiri live from your phone.</pre>
    </div>
    <div class="card" style="flex:1;display:flex;flex-direction:column;gap:10px;">
      <div class="muted">Live Chat (Default Thread)</div>
      <div id="msgs" class="msgs"></div>
      <div class="row">
        <input id="chatIn" placeholder="Ask Kiri anything..." style="flex:1;" onkeydown="if(event.key==='Enter')sendChat()" />
        <button class="primary" onclick="sendChat()">Send</button>
      </div>
    </div>
  </main>
<script>
const qs = new URLSearchParams(location.search);
let token = qs.get('token') || localStorage.getItem('kiri_mobile_token') || '';
document.getElementById('tok').value = token;
if (token) { localStorage.setItem('kiri_mobile_token', token); document.getElementById('status').textContent = 'Paired'; }
function saveToken(){
  token = document.getElementById('tok').value.trim();
  localStorage.setItem('kiri_mobile_token', token);
  document.getElementById('status').textContent = token ? 'Paired' : 'Unpaired';
  loadMessages();
}
function hdrs(){ const h={'Content-Type':'application/json'}; if(token) h['X-Kiri-Token']=token; return h; }
async function loadMessages(){
  try{
    const r = await fetch('/api/threads/default/messages', {headers: hdrs()});
    const d = await r.json();
    const box = document.getElementById('msgs');
    box.innerHTML = '';
    (d.messages || []).slice(-12).forEach(m => {
      const div = document.createElement('div');
      div.className = 'msg ' + (m.role === 'user' ? 'user' : 'assistant');
      div.textContent = m.content || m.text || '';
      box.appendChild(div);
    });
    box.scrollTop = box.scrollHeight;
  }catch(e){}
}
async function sendChat(){
  const inp = document.getElementById('chatIn');
  const txt = inp.value.trim();
  if(!txt) return;
  inp.value = '';
  document.getElementById('status').textContent = 'Sending...';
  try{
    await fetch('/api/chat/send', {method:'POST', headers:hdrs(), body:JSON.stringify({text:txt, thread_id:'default'})});
    document.getElementById('status').textContent = 'Sent';
    setTimeout(loadMessages, 600);
  }catch(e){ document.getElementById('status').textContent = 'Error'; }
}
async function loadPanel(kind){
  const out = document.getElementById('panelOut');
  out.textContent = 'Loading...';
  try{
    if(kind === 'missions'){
      const d = await (await fetch('/api/missions', {headers:hdrs()})).json();
      out.textContent = (d.missions||[]).map(m => '• ['+m.status+'] '+m.name+': '+m.goal).join('\\n') || 'No missions yet.';
    } else if(kind === 'recall'){
      const d = await (await fetch('/api/recall/summary', {headers:hdrs()})).json();
      out.textContent = JSON.stringify(d.summary || d, null, 2);
    } else {
      const d = await (await fetch('/api/command-center/overview', {headers:hdrs()})).json();
      out.textContent = JSON.stringify({vitals: d.vitals, missions: (d.missions||[]).length, forged_tools: (d.forged_tools||[]).length, checkpoints: (d.checkpoints||[]).length}, null, 2);
    }
  }catch(e){ out.textContent = String(e); }
}
loadMessages();
</script>
</body>
</html>"""


def _get_repo_root(wctx: WorkbenchContext) -> Path:
    if wctx.repo_root is not None:
        return Path(wctx.repo_root).resolve(strict=False)
    rsi_orch = wctx.rsi_orchestrator
    if rsi_orch is not None:
        orch_root = getattr(rsi_orch, "repo_root", None)
        if orch_root is not None:
            return Path(orch_root).resolve(strict=False)
    return Path(__file__).resolve().parent.parent.resolve(strict=False)


def _resolve_workspace_root(wctx: WorkbenchContext, explicit_ws: str | None = None) -> Path:
    raw = str(
        explicit_ws
        or (getattr(wctx.state, "active_workspace_path", "") if wctx.state else "")
        or ""
    ).strip()
    if raw:
        cand = Path(os.path.expandvars(os.path.expanduser(raw))).resolve(strict=False)
        if cand.is_dir():
            return cand
    return _get_repo_root(wctx)


def _resolve_workspace_file_path(ws_root: Path, raw_rel_or_abs: str) -> tuple[Path, str] | None:
    cleaned = str(raw_rel_or_abs or "").strip()
    if not cleaned or _CTRL_CHARS_RE.search(cleaned):
        return None
    root_resolved = ws_root.resolve(strict=False)
    cand = Path(cleaned)
    target = cand.resolve(strict=False) if cand.is_absolute() else (root_resolved / cand).resolve(strict=False)
    try:
        rel = target.relative_to(root_resolved)
    except ValueError:
        return None
    rel_posix = rel.as_posix()
    if not rel_posix or rel_posix == "." or rel_posix.startswith(".git/"):
        return None
    return target, rel_posix


def _get_git_target_branch(wctx: WorkbenchContext) -> str:
    cfg = wctx.config or {}
    rsi_cfg = cfg.get("rsi", {}) if isinstance(cfg.get("rsi"), Mapping) else {}
    branch = str(rsi_cfg.get("target_branch") or "main").strip()
    return branch or "main"


def _is_safe_git_stage_path(rel_path: str) -> bool:
    """Return True if `rel_path` is safe to auto-stage (excludes .git, data/, and secrets)."""
    raw = str(rel_path or "").strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.rstrip("/")
    if not raw:
        return False
    low = raw.lower()
    if low == ".git" or low.startswith(".git/"):
        return False
    if low == "data" or low.startswith("data/"):
        return False
    if is_forbidden_secret_path(raw):
        return False
    return True


def _parse_git_porcelain_z(raw_output: str) -> list[str]:
    """Parse `git status --porcelain=v1 -z` output into a deduplicated list of relative paths."""
    tokens = str(raw_output or "").split("\x00")
    paths: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        entry = tokens[i]
        i += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        if path:
            paths.append(path)
        if ("R" in xy or "C" in xy) and i < n:
            orig_path = tokens[i]
            i += 1
            if orig_path:
                paths.append(orig_path)
    return list(dict.fromkeys(paths))


def _git_run_sync(repo_root: Path, args: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        **hidden_window_creationflags(),
    )


def _resolve_git_repo_and_target_sync(
    wctx: WorkbenchContext,
    explicit_workspace: str | None = None,
) -> tuple[Path, str, bool]:
    """Resolve `(git_root, target_branch, is_external_workspace)`."""
    kiri_root = _get_repo_root(wctx)
    default_target = _get_git_target_branch(wctx)
    ws_raw = str(explicit_workspace or "").strip()
    if ws_raw:
        cand = Path(os.path.expandvars(os.path.expanduser(ws_raw))).resolve(strict=False)
        if cand.is_dir():
            top_proc = _git_run_sync(cand, ["rev-parse", "--show-toplevel"], timeout=5.0)
            if top_proc.returncode == 0 and (top_proc.stdout or "").strip():
                git_top = Path((top_proc.stdout or "").strip()).resolve(strict=False)
                if git_top != kiri_root.resolve(strict=False):
                    br_proc = _git_run_sync(git_top, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0)
                    cur_br = (br_proc.stdout or "").strip() if br_proc.returncode == 0 else "main"
                    return git_top, (cur_br or "main"), True
    return kiri_root, default_target, False


def _inspect_main_git_status_sync(
    repo_root: Path,
    target_branch: str,
    *,
    allow_any_branch: bool = False,
) -> dict[str, Any]:
    root = assert_git_repo_root(repo_root)
    branch_proc = _git_run_sync(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10.0)
    branch = (branch_proc.stdout or "").strip() if branch_proc.returncode == 0 else ""

    head_proc = _git_run_sync(root, ["rev-parse", "--short", "HEAD"], timeout=10.0)
    head_sha = (head_proc.stdout or "").strip() if head_proc.returncode == 0 else ""

    origin_proc = _git_run_sync(root, ["remote", "get-url", "origin"], timeout=10.0)
    has_origin = origin_proc.returncode == 0

    eff_target = branch if (allow_any_branch and branch and branch != "HEAD") else target_branch

    ahead_count = 0
    behind_count = 0
    if has_origin and head_sha:
        ref_proc = _git_run_sync(root, ["rev-parse", "--verify", f"origin/{eff_target}"], timeout=10.0)
        if ref_proc.returncode == 0:
            lr_proc = _git_run_sync(
                root,
                ["rev-list", "--left-right", "--count", f"HEAD...origin/{eff_target}"],
                timeout=10.0,
            )
            if lr_proc.returncode == 0:
                parts = (lr_proc.stdout or "").strip().split()
                if len(parts) >= 2:
                    try:
                        ahead_count = int(parts[0])
                        behind_count = int(parts[1])
                    except ValueError:
                        ahead_count = 0
                        behind_count = 0
        else:
            cnt_proc = _git_run_sync(root, ["rev-list", "--count", "HEAD"], timeout=10.0)
            if cnt_proc.returncode == 0:
                try:
                    ahead_count = int((cnt_proc.stdout or "").strip() or "0")
                except ValueError:
                    ahead_count = 0

    st_proc = _git_run_sync(root, ["status", "--porcelain=v1", "-z", "-uall"], timeout=15.0)
    all_paths = _parse_git_porcelain_z(st_proc.stdout or "") if st_proc.returncode == 0 else []
    safe_paths: list[str] = []
    skipped_sensitive: list[str] = []
    for p in all_paths:
        if _is_safe_git_stage_path(p):
            safe_paths.append(p)
        else:
            skipped_sensitive.append(p)

    on_target = (branch != "" and branch != "HEAD") if allow_any_branch else (branch == target_branch)
    return {
        "ok": True,
        "workspace": str(root),
        "branch": branch,
        "target_branch": eff_target,
        "on_target_branch": on_target,
        "has_origin": has_origin,
        "head_sha": head_sha,
        "dirty_count": len(safe_paths),
        "dirty_files": safe_paths[:80],
        "skipped_sensitive": skipped_sensitive[:50],
        "ahead_count": ahead_count,
        "behind_count": behind_count,
        "can_push": on_target and has_origin and (len(safe_paths) > 0 or ahead_count > 0),
    }


def _inspect_git_diff_sync(repo_root: Path, file_path: str | None = None) -> dict[str, Any]:
    root = assert_git_repo_root(repo_root)
    branch_proc = _git_run_sync(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10.0)
    branch = (branch_proc.stdout or "").strip() if branch_proc.returncode == 0 else ""

    clean_file = str(file_path or "").strip().replace("\\", "/").lstrip("./")
    if clean_file and (".." in clean_file.split("/") or not _is_safe_git_stage_path(clean_file)):
        return {
            "ok": False,
            "workspace": str(root),
            "branch": branch,
            "file": clean_file,
            "diff": "",
            "error": "Path is restricted or outside safe repository scope.",
        }

    args = ["diff", "HEAD"]
    if clean_file:
        args.extend(["--", clean_file])
    diff_proc = _git_run_sync(root, args, timeout=15.0)
    diff_text = diff_proc.stdout or ""

    # If file is untracked, build a synthetic unified diff so CanvasPane renders green additions
    if clean_file and not diff_text.strip():
        cand = (root / clean_file).resolve(strict=False)
        try:
            cand.relative_to(root.resolve(strict=False))
            if cand.is_file() and cand.stat().st_size <= 256 * 1024:
                raw_txt = cand.read_text(encoding="utf-8", errors="replace")
                lines = raw_txt.splitlines()
                plus_lines = "\n".join(f"+{ln}" for ln in lines[:800])
                diff_text = (
                    f"diff --git a/{clean_file} b/{clean_file}\n"
                    f"new file mode 100644\n"
                    f"--- /dev/null\n"
                    f"+++ b/{clean_file}\n"
                    f"@@ -0,0 +1,{min(len(lines), 800)} @@\n"
                    f"{plus_lines}\n"
                )
        except (OSError, ValueError):
            pass

    if len(diff_text) > 200_000:
        diff_text = diff_text[:200_000] + "\n... [diff truncated at 200 KB]\n"

    return {
        "ok": True,
        "workspace": str(root),
        "branch": branch,
        "file": clean_file,
        "diff": diff_text,
    }


def _commit_and_push_main_sync(
    repo_root: Path,
    target_branch: str,
    commit_message: str | None = None,
    *,
    allow_any_branch: bool = False,
    selected_files: list[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    root = assert_git_repo_root(repo_root)
    status = _inspect_main_git_status_sync(root, target_branch, allow_any_branch=allow_any_branch)
    eff_branch = str(status["target_branch"] or target_branch)

    if not status["on_target_branch"]:
        return 409, {
            "ok": False,
            "error": (
                f"Current branch is '{status['branch']}', expected '{target_branch}'. "
                f"Switch to '{target_branch}' before pushing."
            ),
            "branch": status["branch"],
            "target_branch": target_branch,
            "committed": False,
            "pushed": False,
        }

    if not status["has_origin"]:
        return 400, {
            "ok": False,
            "error": "Git remote 'origin' is not configured.",
            "branch": status["branch"],
            "target_branch": eff_branch,
            "committed": False,
            "pushed": False,
        }

    st_proc = _git_run_sync(root, ["status", "--porcelain=v1", "-z", "-uall"], timeout=15.0)
    if st_proc.returncode != 0:
        err = sanitize_rsi_text(st_proc.stderr or st_proc.stdout, max_len=400, single_line=True)
        return 500, {
            "ok": False,
            "error": f"git status failed: {err}",
            "committed": False,
            "pushed": False,
        }

    all_paths = _parse_git_porcelain_z(st_proc.stdout or "")
    selected_set = {
        str(x).strip().replace("\\", "/").lstrip("./")
        for x in (selected_files or [])
        if str(x).strip()
    }
    safe_paths: list[str] = []
    skipped_sensitive: list[str] = []
    for p in all_paths:
        norm_p = p.replace("\\", "/").lstrip("./")
        if not _is_safe_git_stage_path(p):
            skipped_sensitive.append(p)
        elif not selected_set or norm_p in selected_set:
            safe_paths.append(p)

    chunk_size = 100
    for idx in range(0, len(safe_paths), chunk_size):
        chunk = safe_paths[idx : idx + chunk_size]
        add_proc = _git_run_sync(root, ["add", "-A", "--", *chunk], timeout=30.0)
        if add_proc.returncode != 0:
            err = sanitize_rsi_text(add_proc.stderr or add_proc.stdout, max_len=400, single_line=True)
            return 500, {
                "ok": False,
                "error": f"git add failed: {err}",
                "committed": False,
                "pushed": False,
                "skipped_sensitive": skipped_sensitive[:50],
            }

    cached_proc = _git_run_sync(root, ["diff", "--cached", "--name-only", "-z"], timeout=15.0)
    cached_paths = [p for p in (cached_proc.stdout or "").split("\x00") if p] if cached_proc.returncode == 0 else []
    unsafe_cached = [p for p in cached_paths if not _is_safe_git_stage_path(p)]
    if unsafe_cached:
        for idx in range(0, len(unsafe_cached), chunk_size):
            _git_run_sync(root, ["reset", "-q", "HEAD", "--", *unsafe_cached[idx : idx + chunk_size]], timeout=15.0)
        for p in unsafe_cached:
            if p not in skipped_sensitive:
                skipped_sensitive.append(p)
        cached_proc = _git_run_sync(root, ["diff", "--cached", "--name-only", "-z"], timeout=15.0)
        cached_paths = [p for p in (cached_proc.stdout or "").split("\x00") if p] if cached_proc.returncode == 0 else []

    committed = False
    commit_sha = str(status.get("head_sha") or "")
    commit_msg_used = ""
    if cached_paths:
        cleaned_msg = sanitize_rsi_text(commit_message or "", max_len=120, single_line=True).strip()
        commit_msg_used = cleaned_msg or f"chore: sync {len(cached_paths)} local change(s) from Kiri Workbench"
        identity_args: list[str] = []
        if _git_run_sync(root, ["config", "user.name"], timeout=5.0).returncode != 0:
            identity_args.extend(["-c", "user.name=Kiri Workbench"])
        if _git_run_sync(root, ["config", "user.email"], timeout=5.0).returncode != 0:
            identity_args.extend(["-c", "user.email=kiri@local"])
        commit_proc = _git_run_sync(root, [*identity_args, "commit", "-m", commit_msg_used], timeout=30.0)
        if commit_proc.returncode != 0:
            err = sanitize_rsi_text(commit_proc.stderr or commit_proc.stdout, max_len=500, single_line=True)
            return 500, {
                "ok": False,
                "error": f"git commit failed: {err}",
                "committed": False,
                "pushed": False,
                "staged_files": cached_paths[:50],
                "skipped_sensitive": skipped_sensitive[:50],
            }
        committed = True
        head_proc = _git_run_sync(root, ["rev-parse", "--short", "HEAD"], timeout=10.0)
        if head_proc.returncode == 0:
            commit_sha = (head_proc.stdout or "").strip()

    ahead_before = int(status.get("ahead_count") or 0)
    if not committed and ahead_before <= 0:
        return 200, {
            "ok": True,
            "branch": eff_branch,
            "committed": False,
            "commit_sha": commit_sha,
            "commit_message": "",
            "pushed": False,
            "already_up_to_date": True,
            "staged_count": 0,
            "staged_files": [],
            "skipped_sensitive": skipped_sensitive[:50],
            "ahead_before": 0,
            "message": f"Branch '{eff_branch}' is already up to date with origin/{eff_branch}.",
        }

    push_proc = _git_run_sync(root, ["push", "origin", eff_branch], timeout=60.0)
    if push_proc.returncode != 0:
        err = sanitize_rsi_text(push_proc.stderr or push_proc.stdout, max_len=500, single_line=True)
        return 500, {
            "ok": False,
            "error": f"git push failed: {err}",
            "branch": eff_branch,
            "committed": committed,
            "commit_sha": commit_sha,
            "commit_message": commit_msg_used,
            "pushed": False,
            "already_up_to_date": False,
            "staged_count": len(cached_paths),
            "staged_files": cached_paths[:50],
            "skipped_sensitive": skipped_sensitive[:50],
            "ahead_before": ahead_before,
        }

    summary_parts: list[str] = []
    if committed:
        summary_parts.append(f"committed {len(cached_paths)} file(s)")
    if ahead_before > 0:
        summary_parts.append(f"pushed {ahead_before + (1 if committed else 0)} commit(s)")
    else:
        summary_parts.append("pushed to origin/" + eff_branch)
    return 200, {
        "ok": True,
        "branch": eff_branch,
        "committed": committed,
        "commit_sha": commit_sha,
        "commit_message": commit_msg_used,
        "pushed": True,
        "already_up_to_date": False,
        "staged_count": len(cached_paths),
        "staged_files": cached_paths[:50],
        "skipped_sensitive": skipped_sensitive[:50],
        "ahead_before": ahead_before,
        "message": f"Synced {eff_branch} ({', '.join(summary_parts)}) @ {commit_sha}.",
    }


def _fuzzy_score_path(rel_lower: str, base_lower: str, query: str) -> int | None:
    if not query:
        return 100 - min(len(rel_lower), 80)
    if base_lower == query:
        return 1000
    if base_lower.startswith(query):
        return 850 - min(len(rel_lower), 80)
    if query in base_lower:
        return 700 - min(len(rel_lower), 80)
    if query in rel_lower:
        return 550 - min(len(rel_lower), 80)
    # Subsequence match on relative path
    qi = 0
    qlen = len(query)
    for ch in rel_lower:
        if ch == query[qi]:
            qi += 1
            if qi == qlen:
                return 300 - min(len(rel_lower), 120)
    return None


def _list_workspace_files_sync(base: Path, query: str, limit: int = 50) -> list[dict[str, Any]]:
    if not base.is_dir():
        return []
    q = query.strip().lower().replace("\\", "/")
    candidates: list[tuple[int, str, str, bool]] = []
    used_git = False

    if (base / ".git").exists():
        proc = _git_run_sync(base, ["ls-files", "-co", "--exclude-standard", "-z"], timeout=3.0)
        if proc.returncode == 0 and proc.stdout:
            used_git = True
            seen_dirs: set[str] = set()
            for rel_raw in proc.stdout.split("\x00"):
                rel = rel_raw.strip().replace("\\", "/")
                if not rel:
                    continue
                parts = rel.split("/")
                if any(seg in _IGNORED_WALK_DIRS for seg in parts[:-1]):
                    continue
                if not q:
                    # Without query, surface top-level directories + files cleanly first
                    if len(parts) > 1:
                        top_d = parts[0]
                        if top_d not in seen_dirs:
                            seen_dirs.add(top_d)
                            candidates.append((950, top_d, str(base / top_d), True))
                        continue
                score = _fuzzy_score_path(rel.lower(), parts[-1].lower(), q)
                if score is not None:
                    candidates.append((score, rel, str(base / Path(rel)), False))

    if not used_git:
        visited = 0
        try:
            for root_str, dirs, files in os.walk(base):
                dirs[:] = [
                    d
                    for d in sorted(dirs, key=str.lower)
                    if d not in _IGNORED_WALK_DIRS and not (d.startswith(".") and d != ".github")
                ]
                root_p = Path(root_str)
                try:
                    rel_dir = root_p.relative_to(base).as_posix()
                except ValueError:
                    continue
                if rel_dir == ".":
                    rel_dir = ""
                if not q and rel_dir:
                    continue
                for d in dirs:
                    rel_p = f"{rel_dir}/{d}" if rel_dir else d
                    sc = _fuzzy_score_path(rel_p.lower(), d.lower(), q)
                    if sc is not None:
                        candidates.append((sc + 15, rel_p, str(root_p / d), True))
                for f in sorted(files, key=str.lower):
                    if f.startswith(".") and f not in (".env.example", ".gitignore"):
                        continue
                    visited += 1
                    rel_p = f"{rel_dir}/{f}" if rel_dir else f
                    sc = _fuzzy_score_path(rel_p.lower(), f.lower(), q)
                    if sc is not None:
                        candidates.append((sc, rel_p, str(root_p / f), False))
                    if visited >= 6000:
                        break
                if visited >= 6000:
                    break
        except OSError:
            pass

    candidates.sort(key=lambda item: (-item[0], not item[3], item[1].lower()))
    return [
        {
            "name": rel,
            "rel_path": rel,
            "path": full_p,
            "is_dir": is_dir,
        }
        for _, rel, full_p, is_dir in candidates[:limit]
    ]


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        raw = await request.json()
        return dict(raw) if isinstance(raw, Mapping) else {}
    except Exception:
        return {}


def _safe_int_param(
    raw: Any,
    *,
    default: int,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if raw is None or isinstance(raw, bool) or isinstance(raw, float):
        val = default
    elif isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            val = default
        else:
            try:
                val = int(s)
            except ValueError:
                val = default
    else:
        val = default
    if min_value is not None:
        val = max(min_value, val)
    if max_value is not None:
        val = min(max_value, val)
    return val


def _safe_float_param(
    raw: Any,
    *,
    default: float,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        val = default
    elif isinstance(raw, str) and not raw.strip():
        val = default
    else:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            val = default
        if not math.isfinite(val):
            val = default
    if min_value is not None:
        val = max(min_value, val)
    if max_value is not None:
        val = min(max_value, val)
    return val


def _parse_strict_int(
    raw: Any,
    *,
    field: str,
    default: int | None = None,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if default is not None:
            val = default
        else:
            raise ValueError(f"Invalid {field}: expected integer")
    elif isinstance(raw, bool) or isinstance(raw, float):
        raise ValueError(f"Invalid {field}: expected integer")
    elif isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        try:
            val = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid {field}: expected integer") from exc
    else:
        raise ValueError(f"Invalid {field}: expected integer")
    if min_value is not None:
        val = max(min_value, val)
    if max_value is not None:
        val = min(max_value, val)
    return val


def _parse_strict_float(
    raw: Any,
    *,
    field: str,
    default: float | None = None,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if default is not None:
            val = default
        else:
            raise ValueError(f"Invalid {field}: expected finite number")
    elif isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"Invalid {field}: expected finite number")
    else:
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid {field}: expected finite number") from exc
        if not math.isfinite(val):
            raise ValueError(f"Invalid {field}: expected finite number")
    if min_value is not None:
        val = max(min_value, val)
    if max_value is not None:
        val = min(max_value, val)
    return val


_REPLAY_WORD_RE = re.compile(r"[a-z0-9_]{3,}")
_REPLAY_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
        "was", "were", "are", "but", "not", "you", "your", "our", "their", "they",
        "them", "she", "his", "her", "its", "can", "could", "would", "should",
        "will", "into", "about", "what", "when", "where", "which", "who", "how",
        "why", "just", "like", "know", "some", "more", "than", "then", "there",
        "here", "very", "also", "been", "being", "does", "did", "done", "use",
        "used", "using", "make", "made", "want", "need", "let", "one", "two",
    }
)


def _extract_replay_keywords(text: str) -> set[str]:
    return {
        tok
        for tok in _REPLAY_WORD_RE.findall(str(text or "").lower())
        if tok not in _REPLAY_STOPWORDS and not tok.isdigit()
    }


def _build_memory_replay_payload(
    wctx: WorkbenchContext,
    memory_id: int,
    *,
    window_minutes: int = 120,
    chunk_limit: int = 6,
) -> dict[str, Any] | None:
    mem = wctx.memory
    if mem is None:
        return None

    rec: Any = None
    if hasattr(mem, "get_memory"):
        try:
            rec = mem.get_memory(memory_id)
        except Exception:
            rec = None
    if rec is None and hasattr(mem, "list_active_memories"):
        try:
            for item in mem.list_active_memories(limit=500) or []:
                d = item.to_dict() if hasattr(item, "to_dict") else (dict(item) if isinstance(item, Mapping) else {})
                if int(d.get("id") or -1) == memory_id:
                    rec = d
                    break
        except Exception:
            rec = None
    if rec is None:
        return None

    mem_dict = rec.to_dict() if hasattr(rec, "to_dict") else (dict(rec) if isinstance(rec, Mapping) else {})
    if not mem_dict:
        return None

    raw_meta = mem_dict.get("metadata")
    meta_dict: dict[str, Any] = {}
    if isinstance(raw_meta, Mapping):
        meta_dict = dict(raw_meta)
    elif isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed_meta = json.loads(raw_meta)
            if isinstance(parsed_meta, Mapping):
                meta_dict = dict(parsed_meta)
        except (ValueError, TypeError):
            meta_dict = {}
    mem_dict["metadata"] = meta_dict

    raw_mem_ts = mem_dict.get("created_at")
    if raw_mem_ts is None:
        raw_mem_ts = mem_dict.get("valid_from") or mem_dict.get("updated_at")
    mem_epoch, mem_iso = _parse_activity_ts(raw_mem_ts)
    date_key = mem_iso[:10]
    mem_dict["iso_ts"] = mem_iso
    mem_dict["date_key"] = date_key

    mem_content = str(mem_dict.get("content") or "")
    mem_keywords = _extract_replay_keywords(mem_content)
    hint_thread_id = str(meta_dict.get("thread_id") or "").strip()
    hint_workspace = str(meta_dict.get("workspace_path") or meta_dict.get("workspace") or "").strip()
    scope_val = str(mem_dict.get("scope") or "global").strip()
    if not hint_workspace and scope_val.lower().startswith("workspace:"):
        hint_workspace = scope_val[len("workspace:"):].strip()

    window_s = float(max(5, int(window_minutes))) * 60.0
    id_markers = (f'"id": {memory_id}', f'"id":{memory_id}', f"#{memory_id}")

    # 1. Score threads and extract turn-by-turn conversation window
    best_thread: dict[str, Any] | None = None
    best_messages: list[dict[str, Any]] = []
    best_anchor_msg_id: Any = None
    best_score = 0.0

    if hasattr(mem, "list_threads") and hasattr(mem, "list_thread_messages"):
        try:
            threads = list(mem.list_threads(limit=30) or [])
        except Exception:
            threads = []
        for th in threads:
            if not isinstance(th, Mapping):
                continue
            tid = str(th.get("id") or "").strip()
            if not tid:
                continue
            try:
                msgs = list(mem.list_thread_messages(tid, limit=120) or [])
            except Exception:
                continue
            score = 0.0
            if hint_thread_id and tid == hint_thread_id:
                score += 1000.0
            min_delta: float | None = None
            direct_anchor_id: Any = None
            overlap_tokens: set[str] = set()
            for m in msgs:
                if not isinstance(m, Mapping):
                    continue
                m_epoch, _ = _parse_activity_ts(m.get("created_at") or m.get("ts"))
                delta = abs(m_epoch - mem_epoch)
                if delta <= window_s and (min_delta is None or delta < min_delta):
                    min_delta = delta
                traces = m.get("tool_traces") if isinstance(m.get("tool_traces"), list) else []
                trace_text_parts: list[str] = []
                for tr in traces:
                    if not isinstance(tr, Mapping):
                        continue
                    tname = str(tr.get("tool_name") or "").strip()
                    args_p = str(tr.get("args_preview") or "")
                    sum_p = str(tr.get("summary") or "")
                    out_p = str(tr.get("output_preview") or "")
                    trace_text_parts.append(f"{args_p} {sum_p} {out_p}")
                    if tname in _MEMORY_TOOL_NAMES:
                        matched_id = any(marker in out_p or marker in sum_p for marker in id_markers)
                        tr_kw = _extract_replay_keywords(f"{args_p} {out_p}")
                        if matched_id or len(mem_keywords & tr_kw) >= 2:
                            score += 400.0
                            direct_anchor_id = m.get("id")
                msg_kw = _extract_replay_keywords(f"{m.get('content') or ''} {' '.join(trace_text_parts)}")
                overlap_tokens.update(mem_keywords & msg_kw)
            if min_delta is not None:
                score += 200.0 * (1.0 - min_delta / max(window_s, 1.0))
            if overlap_tokens:
                score += min(160.0, len(overlap_tokens) * 20.0)
            if score > best_score:
                best_score = score
                best_thread = {
                    "id": tid,
                    "title": str(th.get("title") or tid),
                    "workspace_path": str(th.get("workspace_path") or ""),
                }
                best_messages = [dict(m) for m in msgs if isinstance(m, Mapping)]
                best_anchor_msg_id = direct_anchor_id

    raw_turns: list[dict[str, Any]] = []
    if best_thread is not None and best_messages:
        in_window = [
            m
            for m in best_messages
            if abs(_parse_activity_ts(m.get("created_at") or m.get("ts"))[0] - mem_epoch) <= window_s
        ]
        if in_window:
            raw_turns = in_window
        else:
            center_idx = 0
            if best_anchor_msg_id is not None:
                for i, m in enumerate(best_messages):
                    if m.get("id") == best_anchor_msg_id:
                        center_idx = i
                        break
            else:
                center_idx = min(
                    range(len(best_messages)),
                    key=lambda i: abs(_parse_activity_ts(best_messages[i].get("created_at") or best_messages[i].get("ts"))[0] - mem_epoch),
                )
            start_i = max(0, center_idx - 12)
            end_i = min(len(best_messages), start_i + 24)
            raw_turns = best_messages[start_i:end_i]
        if len(raw_turns) > 40:
            center_idx = 0
            if best_anchor_msg_id is not None:
                for i, m in enumerate(raw_turns):
                    if m.get("id") == best_anchor_msg_id:
                        center_idx = i
                        break
            else:
                center_idx = min(
                    range(len(raw_turns)),
                    key=lambda i: abs(_parse_activity_ts(raw_turns[i].get("created_at") or raw_turns[i].get("ts"))[0] - mem_epoch),
                )
            start_i = max(0, center_idx - 20)
            raw_turns = raw_turns[start_i : start_i + 40]
    elif hasattr(mem, "get_recent_chat_turns"):
        try:
            fallback_turns = list(mem.get_recent_chat_turns(limit=40, max_age_hours=None) or [])
        except Exception:
            fallback_turns = []
        raw_turns = [
            dict(t)
            for t in fallback_turns
            if isinstance(t, Mapping)
            and abs(_parse_activity_ts(t.get("created_at") or t.get("ts"))[0] - mem_epoch) <= window_s
        ]

    turns: list[dict[str, Any]] = []
    closest_idx: int | None = None
    closest_delta: float | None = None
    anchor_idx: int | None = None
    for idx, m in enumerate(raw_turns):
        t_epoch, t_iso = _parse_activity_ts(m.get("created_at") or m.get("ts"))
        delta = abs(t_epoch - mem_epoch)
        if closest_delta is None or delta < closest_delta:
            closest_delta = delta
            closest_idx = idx
        if best_anchor_msg_id is not None and m.get("id") == best_anchor_msg_id:
            anchor_idx = idx
        traces = m.get("tool_traces") if isinstance(m.get("tool_traces"), list) else []
        atts = m.get("attachments") if isinstance(m.get("attachments"), list) else []
        turns.append(
            {
                "id": m.get("id"),
                "thread_id": str(m.get("thread_id") or (best_thread["id"] if best_thread else "default")),
                "role": str(m.get("role") or "user"),
                "content": str(m.get("content") or m.get("text") or ""),
                "created_at": m.get("created_at") or t_iso,
                "iso_ts": t_iso,
                "ts": t_epoch,
                "provider": str(m.get("provider") or ""),
                "model": str(m.get("model") or ""),
                "pose": str(m.get("pose") or "") or None,
                "mood": str(m.get("mood") or "") or None,
                "subvocal": str(m.get("subvocal") or ""),
                "thinking": str(m.get("thinking") or ""),
                "source": str(m.get("source") or "chat"),
                "tool_traces": [dict(tr) for tr in traces if isinstance(tr, Mapping)],
                "attachments": [dict(a) for a in atts if isinstance(a, Mapping)],
                "is_anchor": False,
            }
        )
    if turns:
        chosen_anchor = anchor_idx if anchor_idx is not None else closest_idx
        if chosen_anchor is not None and 0 <= chosen_anchor < len(turns):
            turns[chosen_anchor]["is_anchor"] = True

    # 2. Collect deduplicated tool calls from matched turns
    tool_calls: list[dict[str, Any]] = []
    seen_trace_ids: set[str] = set()
    for t_idx, turn in enumerate(turns):
        for tr in turn["tool_traces"]:
            trace_id = str(tr.get("trace_id") or "").strip()
            if trace_id:
                if trace_id in seen_trace_ids:
                    continue
                seen_trace_ids.add(trace_id)
            raw_dur = tr.get("duration_ms", 0)
            try:
                dur = max(0, int(raw_dur or 0))
            except (TypeError, ValueError):
                dur = 0
            tool_calls.append(
                {
                    "turn_index": t_idx,
                    "turn_id": turn["id"],
                    "turn_role": turn["role"],
                    "created_at": turn["iso_ts"],
                    "trace_id": trace_id,
                    "tool_name": str(tr.get("tool_name") or ""),
                    "status": str(tr.get("status") or ""),
                    "args_preview": str(tr.get("args_preview") or ""),
                    "summary": str(tr.get("summary") or ""),
                    "output_preview": str(tr.get("output_preview") or ""),
                    "duration_ms": dur,
                }
            )

    # 3. Activity log events linked to this memory or window
    activity_events: list[dict[str, Any]] = []
    raw_activity: list[Any] = []
    if hasattr(mem, "get_activity_log"):
        try:
            raw_activity = list(mem.get_activity_log(days=None, limit=120) or [])
        except Exception:
            raw_activity = []
    elif hasattr(mem, "list_activity_log"):
        try:
            raw_activity = list(mem.list_activity_log(days=None, limit=120) or [])
        except Exception:
            raw_activity = []
    for ev in raw_activity:
        if not isinstance(ev, Mapping):
            continue
        target_ids = ev.get("target_ids") if isinstance(ev.get("target_ids"), list) else []
        action_type = str(ev.get("action_type") or "").strip()
        ev_epoch, ev_iso = _parse_activity_ts(ev.get("created_at"))
        in_targets = any(int(tid) == memory_id for tid in target_ids if isinstance(tid, (int, str)) and str(tid).isdigit())
        in_time_ctx = abs(ev_epoch - mem_epoch) <= window_s and (
            action_type.startswith("memory_") or action_type in ("tool_call", "tool_denied")
        )
        if in_targets or in_time_ctx:
            activity_events.append(
                {
                    "id": ev.get("id"),
                    "action_type": action_type,
                    "summary": str(ev.get("summary") or ""),
                    "target_ids": list(target_ids),
                    "trigger_source": str(ev.get("trigger_source") or ""),
                    "created_at": ev.get("created_at") or ev_iso,
                    "iso_ts": ev_iso,
                    "ts": ev_epoch,
                }
            )

    # 4. Retrieved chunks from RAG tool traces and existing KnowledgeIndexer
    retrieved_chunks: list[dict[str, Any]] = []
    seen_chunks: set[tuple[str, int, str]] = set()

    def _add_chunk(raw_hit: Mapping[str, Any], source: str) -> None:
        if len(retrieved_chunks) >= chunk_limit:
            return
        fp = str(raw_hit.get("file_path") or "").strip()
        sym = str(raw_hit.get("symbol") or "").strip()
        try:
            s_line = int(raw_hit.get("start_line") or 0)
        except (TypeError, ValueError):
            s_line = 0
        try:
            e_line = int(raw_hit.get("end_line") or s_line)
        except (TypeError, ValueError):
            e_line = s_line
        dedup_key = (fp, s_line, sym)
        if dedup_key in seen_chunks:
            return
        seen_chunks.add(dedup_key)
        score_val = raw_hit.get("score")
        parsed_score: float | None = None
        if isinstance(score_val, (int, float)) and not isinstance(score_val, bool) and math.isfinite(float(score_val)):
            parsed_score = round(float(score_val), 4)
        retrieved_chunks.append(
            {
                "file_path": fp,
                "symbol": sym,
                "start_line": s_line,
                "end_line": e_line,
                "content": str(raw_hit.get("content") or "")[:1200],
                "score": parsed_score,
                "source": source,
            }
        )

    for tc in tool_calls:
        if tc["tool_name"] in _RAG_TOOL_NAMES:
            preview = tc["output_preview"].strip()
            if preview.startswith("{"):
                try:
                    parsed_out = json.loads(preview)
                except (ValueError, TypeError):
                    parsed_out = None
                if isinstance(parsed_out, Mapping) and isinstance(parsed_out.get("results"), list):
                    for hit in parsed_out["results"]:
                        if isinstance(hit, Mapping):
                            _add_chunk(hit, "turn_trace")

    if len(retrieved_chunks) < chunk_limit and mem_content.strip():
        idx = wctx.indexer
        if idx is None and wctx.state is not None:
            idx = getattr(wctx.state, "indexer", None)
        if idx is None:
            mem_db = getattr(mem, "db_path", None)
            if mem_db is not None and str(mem_db) != ":memory:":
                expected_idx_db = Path(mem_db).resolve(strict=False).parent / "knowledge_index.db"
            else:
                expected_idx_db = _get_repo_root(wctx) / "data" / "knowledge_index.db"
            if expected_idx_db.is_file():
                idx = _resolve_indexer(wctx)
        if idx is not None and hasattr(idx, "search"):
            try:
                sig = inspect.signature(idx.search)
                kw: dict[str, Any] = {}
                if "top_k" in sig.parameters:
                    kw["top_k"] = chunk_limit
                if "scope" in sig.parameters:
                    kw["scope"] = "all"
                hits: list[Any] = []
                if hint_workspace and "workspace_path" in sig.parameters:
                    hits = list(idx.search(mem_content, workspace_path=hint_workspace, **kw) or [])
                if not hits:
                    hits = list(idx.search(mem_content, **kw) or [])
                for hit in hits:
                    if isinstance(hit, Mapping):
                        _add_chunk(hit, "knowledge_indexer")
            except Exception:
                logger.debug("Replay knowledge_indexer search failed", exc_info=True)

    # 5. Reasoning trace synthesis
    trace_entries: list[tuple[float, int, dict[str, Any]]] = []
    seq = 0

    def _push_step(epoch: float, kind: str, label: str, detail: str, ts_iso: str, turn_index: int | None = None) -> None:
        nonlocal seq
        entry: dict[str, Any] = {
            "kind": kind,
            "label": label,
            "detail": detail,
            "ts": ts_iso,
        }
        if turn_index is not None:
            entry["turn_index"] = turn_index
        trace_entries.append((epoch, seq, entry))
        seq += 1

    provenance = str(mem_dict.get("provenance") or "user_explicit")
    category = str(mem_dict.get("category") or "facts")
    importance = mem_dict.get("importance", 5)
    _push_step(
        mem_epoch,
        "provenance",
        f"Memory captured ({provenance})",
        f"Category: {category} • Importance: {importance}/10 • Scope: {scope_val}",
        mem_iso,
    )
    for t_idx, turn in enumerate(turns):
        thought = turn["subvocal"].strip() or turn["thinking"].strip()
        if thought:
            _push_step(
                float(turn["ts"]),
                "subvocal",
                f"Assistant reasoning (Turn #{t_idx + 1})",
                thought[:500],
                turn["iso_ts"],
                turn_index=t_idx,
            )
    for tc in tool_calls:
        tc_epoch, tc_iso = _parse_activity_ts(tc["created_at"])
        _push_step(
            tc_epoch,
            "tool_reasoning",
            f"Tool: {tc['tool_name']} ({tc['status'] or 'ok'})",
            (tc["summary"] or tc["args_preview"])[:400],
            tc_iso,
            turn_index=tc["turn_index"],
        )
    for ev in activity_events:
        _push_step(
            float(ev["ts"]),
            "memory_event",
            f"Activity: {ev['action_type']}",
            ev["summary"][:400],
            ev["iso_ts"],
        )
    if hasattr(mem, "list_diary_entries"):
        try:
            diary_rows = list(mem.list_diary_entries(limit=30) or [])
        except Exception:
            diary_rows = []
        for dr in diary_rows:
            if not isinstance(dr, Mapping):
                continue
            d_key = str(dr.get("diary_date") or dr.get("day_key") or "").strip()
            d_created = str(dr.get("created_at") or "").strip()
            if d_key == date_key or d_created.startswith(date_key):
                d_epoch, d_iso = _parse_activity_ts(d_created or date_key)
                _push_step(
                    d_epoch,
                    "diary_context",
                    f"Episodic diary ({date_key})",
                    str(dr.get("entry_text") or dr.get("summary") or dr.get("content") or "")[:400],
                    d_iso,
                )
                break
    if retrieved_chunks:
        chunk_names = ", ".join(Path(c["file_path"]).name for c in retrieved_chunks[:4] if c["file_path"])
        _push_step(
            mem_epoch,
            "rag_retrieval",
            f"Knowledge context ({len(retrieved_chunks)} chunk{'s' if len(retrieved_chunks) != 1 else ''})",
            chunk_names or f"{len(retrieved_chunks)} retrieved chunk(s)",
            mem_iso,
        )

    trace_entries.sort(key=lambda item: (item[0], item[1]))
    reasoning_trace: list[dict[str, Any]] = []
    for step_num, (_ep, _sq, entry) in enumerate(trace_entries, start=1):
        reasoning_trace.append({"step": step_num, **entry})

    # 6. Same-day related memories
    related_memories: list[dict[str, Any]] = []
    if hasattr(mem, "list_active_memories"):
        try:
            all_active = list(mem.list_active_memories(limit=100) or [])
        except Exception:
            all_active = []
        candidates: list[tuple[float, dict[str, Any]]] = []
        for other in all_active:
            od = other.to_dict() if hasattr(other, "to_dict") else (dict(other) if isinstance(other, Mapping) else {})
            if not od:
                continue
            try:
                oid = int(od.get("id"))
            except (TypeError, ValueError):
                continue
            if oid == memory_id:
                continue
            o_epoch, o_iso = _parse_activity_ts(od.get("created_at") or od.get("valid_from"))
            o_date_key = o_iso[:10]
            if o_date_key == date_key:
                candidates.append(
                    (
                        abs(o_epoch - mem_epoch),
                        {
                            "id": oid,
                            "category": str(od.get("category") or "facts"),
                            "content": str(od.get("content") or ""),
                            "created_at": od.get("created_at"),
                            "iso_ts": o_iso,
                            "date_key": o_date_key,
                        },
                    )
                )
        candidates.sort(key=lambda pair: pair[0])
        related_memories = [c for _d, c in candidates[:5]]

    return {
        "memory": mem_dict,
        "thread": best_thread,
        "turns": turns,
        "retrieved_chunks": retrieved_chunks,
        "tool_calls": tool_calls,
        "reasoning_trace": reasoning_trace,
        "activity_events": activity_events,
        "related_memories": related_memories,
        "stats": {
            "turn_count": len(turns),
            "chunk_count": len(retrieved_chunks),
            "tool_call_count": len(tool_calls),
            "reasoning_step_count": len(reasoning_trace),
        },
    }


def _collect_brain_warmup_inputs(wctx: WorkbenchContext) -> tuple[list[Any], list[Any], Any, str | None]:
    """Gather existing User Twin rules and recent episodic context without creating disk state."""
    rules: list[Any] = []
    twin = wctx.user_twin or (getattr(wctx.state, "user_twin", None) if wctx.state is not None else None)
    if twin is not None and callable(getattr(twin, "get_status", None)):
        try:
            st = twin.get_status()
            if isinstance(st, Mapping) and isinstance(st.get("rules"), list):
                rules = list(st["rules"])
        except Exception:
            logger.debug("Warmup input UserTwin read failed", exc_info=True)

    episodic: list[Any] = []
    mem = wctx.memory
    if mem is not None:
        if callable(getattr(mem, "list_episodic_diary", None)):
            try:
                episodic.extend(list(mem.list_episodic_diary(limit=8) or ()))
            except Exception:
                logger.debug("Warmup input episodic diary read failed", exc_info=True)
        if callable(getattr(mem, "list_open_loops", None)):
            try:
                episodic.extend(list(mem.list_open_loops(statuses=("open", "surfaced"), limit=6) or ()))
            except Exception:
                logger.debug("Warmup input open loops read failed", exc_info=True)
        if callable(getattr(mem, "list_activity_log", None)):
            try:
                episodic.extend(list(mem.list_activity_log(days=7, limit=8) or ()))
            except Exception:
                logger.debug("Warmup input activity log read failed", exc_info=True)

    indexer = wctx.indexer or (getattr(wctx.state, "indexer", None) if wctx.state is not None else None)
    ws = str(getattr(wctx.state, "active_workspace_path", "") or "").strip() if wctx.state is not None else ""
    if not ws and wctx.repo_root is not None:
        ws = str(wctx.repo_root)
    return rules, episodic, indexer, (ws or None)


async def _run_workbench_brain_warmup(
    wctx: WorkbenchContext,
    *,
    force: bool = False,
    max_intents: int | None = None,
) -> dict[str, Any] | None:
    brain = wctx.brain or (getattr(wctx.state, "brain", None) if wctx.state is not None else None)
    if brain is None or not callable(getattr(brain, "prefetch_warmup", None)):
        return None
    rules, episodic, indexer, ws_path = await asyncio.to_thread(_collect_brain_warmup_inputs, wctx)
    return await brain.prefetch_warmup(
        rules,
        episodic,
        indexer=indexer,
        workspace_path=ws_path,
        max_intents=max_intents,
        bus=wctx.bus,
        force=force,
    )


def build_workbench_app(wctx: WorkbenchContext) -> Starlette:
    """Create the Starlette ASGI application for Kiri Workbench REST API + static React SPA."""
    cfg = wctx.config or {}
    wb_cfg = cfg.get("workbench", {}) if isinstance(cfg.get("workbench"), Mapping) else {}
    default_dist = Path(__file__).resolve().parent.parent / "web" / "dist"
    dist_dir = Path(wctx.web_dist_dir) if wctx.web_dist_dir is not None else default_dist
    git_push_lock = asyncio.Lock()
    bg_tasks: set[asyncio.Task[Any]] = set()

    def _spawn_bg_task(coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        bg_tasks.add(task)

        def _on_done(t: asyncio.Task[Any]) -> None:
            bg_tasks.discard(t)
            if t.cancelled():
                return
            try:
                exc = t.exception()
            except Exception:
                return
            if exc is not None:
                logger.warning("Background task %s failed: %s", name, exc)

        task.add_done_callback(_on_done)
        return task

    async def _collect_runs() -> dict[str, Any]:
        from core.tools.shell_tools import get_background_process_manager

        mem = wctx.memory
        st = wctx.state
        sub_mgr = wctx.subagent_manager or (getattr(st, "subagent_manager", None) if st else None)
        raw_subs = sub_mgr.list_runs(limit=30) if (sub_mgr and hasattr(sub_mgr, "list_runs")) else []
        subagents = [
            {
                **dict(s),
                "thread_id": str(s.get("thread_id") or "default"),
                "cancellable": str(s.get("status", "")).lower() == "running",
            }
            for s in raw_subs
            if isinstance(s, Mapping)
        ]

        raw_projs = (
            await asyncio.to_thread(mem.list_project_runs, limit=30)
            if (mem and hasattr(mem, "list_project_runs"))
            else []
        )
        proj_orch = wctx.project_orchestrator
        proj_threads = getattr(proj_orch, "_run_threads", {}) if proj_orch is not None else {}
        proj_cache: dict[int, str] = {}
        project_runs: list[dict[str, Any]] = []
        for r in raw_projs:
            rid_i = int(r["id"])
            pid = int(r["project_id"])
            if pid not in proj_cache and mem and hasattr(mem, "get_project"):
                p_row = await asyncio.to_thread(mem.get_project, pid)
                proj_cache[pid] = str(p_row.get("slug") or "") if isinstance(p_row, Mapping) else ""
            st_str = str(r.get("status") or "").lower()
            project_runs.append(
                {
                    **dict(r),
                    "run_id": rid_i,
                    "slug": proj_cache.get(pid, ""),
                    "thread_id": str(proj_threads.get(rid_i, "default") or "default"),
                    "cancellable": st_str in ("queued", "starting", "running"),
                }
            )

        raw_shells = get_background_process_manager().list_all()
        shell_jobs = [
            {
                **dict(sh),
                "thread_id": str(sh.get("thread_id") or "default"),
                "cancellable": str(sh.get("status", "")).lower() == "running",
            }
            for sh in raw_shells
        ]

        raw_jobs = (
            await asyncio.to_thread(mem.list_jobs, limit=30)
            if (mem and hasattr(mem, "list_jobs"))
            else []
        )
        worker_jobs: list[dict[str, Any]] = []
        for j in raw_jobs:
            p_j = j.get("payload") if isinstance(j.get("payload"), Mapping) else {}
            j_status = str(j.get("status") or "").lower()
            j_title = str(
                p_j.get("title") or p_j.get("name") or p_j.get("prompt") or p_j.get("task") or j.get("job_type") or ""
            ).strip()[:120]
            worker_jobs.append(
                {
                    "id": int(j["id"]),
                    "job_id": int(j["id"]),
                    "job_type": str(j.get("job_type") or ""),
                    "title": j_title,
                    "status": str(j.get("status") or ""),
                    "summary": str(j.get("result_summary") or ""),
                    "result_summary": str(j.get("result_summary") or ""),
                    "error": str(j.get("error") or ""),
                    "thread_id": str(p_j.get("thread_id") or "default"),
                    "created_at": j.get("created_at"),
                    "updated_at": j.get("updated_at"),
                    "cancellable": j_status in _ACTIVE_WORKER_STATUSES,
                }
            )

        raw_rsi = (
            await asyncio.to_thread(mem.list_rsi_runs, limit=30)
            if (mem and hasattr(mem, "list_rsi_runs"))
            else []
        )
        rsi_orch = wctx.rsi_orchestrator
        active_rsi_map = getattr(rsi_orch, "_active_runs", None) if rsi_orch is not None else None
        active_rsi_ids: set[int] = set()
        if rsi_orch is not None and callable(getattr(rsi_orch, "active_run_ids", None)):
            active_rsi_ids = {int(rid) for rid in rsi_orch.active_run_ids()}
        else:
            legacy_id = getattr(rsi_orch, "_active_run_id", None) if rsi_orch is not None else None
            if legacy_id is not None:
                active_rsi_ids = {int(legacy_id)}
        rsi_backlog_all = (
            await asyncio.to_thread(mem.list_rsi_backlog, limit=120)
            if (mem and hasattr(mem, "list_rsi_backlog"))
            else []
        )
        bl_by_id = {int(b["id"]): b for b in rsi_backlog_all if isinstance(b, Mapping) and b.get("id") is not None}
        bl_by_title = {
            str(b.get("title") or "").strip().lower(): b
            for b in rsi_backlog_all
            if isinstance(b, Mapping) and str(b.get("title") or "").strip()
        }
        pm_inst = getattr(st, "athena_chancellery", None) if st is not None else None
        pr_reviews_by_run: dict[int, Mapping[str, Any]] = {}
        if pm_inst is not None:
            for rv in (getattr(pm_inst, "pr_reviews", None) or ()):
                if isinstance(rv, Mapping) and rv.get("run_id") is not None:
                    pr_reviews_by_run.setdefault(int(rv["run_id"]), rv)
        from core.rsi.athena.failure_diagnosis import diagnose_rsi_failure

        rsi_runs: list[dict[str, Any]] = []
        for rr in raw_rsi:
            rr_id = int(rr["id"])
            rr_status = str(rr.get("status") or "").lower()
            is_active_rr = rr_id in active_rsi_ids
            ctx_obj = active_rsi_map.get(rr_id) if isinstance(active_rsi_map, Mapping) else None
            live_stage = (
                getattr(ctx_obj, "stage", None)
                if ctx_obj is not None
                else (getattr(rsi_orch, "_active_stage", None) if is_active_rr else None)
            )
            live_tid = (
                getattr(ctx_obj, "thread_id", None)
                if ctx_obj is not None
                else (
                    (getattr(rsi_orch, "_active_run_thread_id", None) or rr.get("thread_id") or "default")
                    if is_active_rr
                    else (rr.get("thread_id") or "default")
                )
            )
            failure_diag = (
                diagnose_rsi_failure(
                    rr,
                    backlog_by_id=bl_by_id,
                    backlog_by_title=bl_by_title,
                    pr_review=pr_reviews_by_run.get(rr_id),
                )
                if not is_active_rr
                else None
            )
            rsi_runs.append(
                {
                    "id": rr_id,
                    "run_id": rr_id,
                    "slug": str(rr.get("slug") or ""),
                    "status": str(rr.get("status") or ""),
                    "phase": str(live_stage or rr.get("status") or "") if is_active_rr else str(rr.get("status") or ""),
                    "summary": str(rr.get("title") or rr.get("slug") or ""),
                    "diff_stat": str(rr.get("diff_stat") or ""),
                    "error": str(rr.get("error") or ""),
                    "failure_analysis": failure_diag,
                    "builder_backend": str(rr.get("builder_backend") or ""),
                    "campaign_id": rr.get("campaign_id"),
                    "thread_id": str(live_tid or "default"),
                    "created_at": rr.get("created_at"),
                    "updated_at": rr.get("updated_at"),
                    "cancellable": rr_status in _ACTIVE_RSI_STATUSES,
                }
            )

        rsi_campaigns = (
            await asyncio.to_thread(mem.list_rsi_campaigns, limit=15)
            if (mem and hasattr(mem, "list_rsi_campaigns"))
            else []
        )
        rsi_backlog = (
            await asyncio.to_thread(mem.list_rsi_backlog, limit=30)
            if (mem and hasattr(mem, "list_rsi_backlog"))
            else []
        )
        mq_obj = (
            (getattr(rsi_orch, "merge_queue", None) or getattr(rsi_orch, "_merge_queue", None))
            if rsi_orch is not None
            else None
        )
        if mq_obj is None and st is not None:
            mq_obj = getattr(st, "rsi_merge_queue", None)
        merge_queue = (
            mq_obj.snapshot()
            if (mq_obj is not None and callable(getattr(mq_obj, "snapshot", None)))
            else {"queued_run_ids": [], "merging_run_id": None, "merged_run_ids": [], "pending_restart": False}
        )

        return {
            "subagents": subagents,
            "project_runs": project_runs,
            "shell_jobs": shell_jobs,
            "worker_jobs": worker_jobs,
            "rsi_runs": rsi_runs,
            "rsi_campaigns": rsi_campaigns,
            "rsi_backlog": rsi_backlog,
            "merge_queue": merge_queue,
        }

    async def api_health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "service": "kiri_workbench", "ws_url": wctx.ws_url})

    # Bounded passive live ring buffer for Command Center activity feed (0% idle CPU)
    live_activity_buf: deque[dict[str, Any]] = deque(maxlen=120)
    if wctx.bus is not None and hasattr(wctx.bus, "subscribe"):
        def _record_live_activity(evt: Any) -> None:
            try:
                live_activity_buf.append(
                    format_command_center_activity_event(
                        str(getattr(evt, "topic", "") or ""),
                        getattr(evt, "payload", {}) if isinstance(getattr(evt, "payload", None), Mapping) else {},
                        ts=getattr(evt, "ts", None),
                        source=str(getattr(evt, "source", "") or ""),
                    )
                )
            except Exception:
                pass

        for _act_topic in _COMMAND_CENTER_ACTIVITY_TOPICS:
            try:
                wctx.bus.subscribe(_act_topic, _record_live_activity, priority=Priority.LOW)
            except Exception:
                pass

    async def api_bootstrap(_request: Request) -> JSONResponse:
        st = wctx.state
        mem = wctx.memory
        brain = wctx.brain
        if mem and hasattr(mem, "ensure_default_thread"):
            await asyncio.to_thread(mem.ensure_default_thread)
        threads = await asyncio.to_thread(mem.list_threads, limit=100) if (mem and hasattr(mem, "list_threads")) else []
        if not any(str(t.get("id")) == "default" for t in threads):
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            threads.insert(
                0,
                {
                    "id": "default",
                    "title": "Main Chat",
                    "workspace_path": "",
                    "trust_mode": "full_auto",
                    "pinned": True,
                    "message_count": 0,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                },
            )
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
        runs = await _collect_runs()

        active_approvals: list[dict[str, Any]] = []
        if st is not None:
            now_mono = time.monotonic()
            candidates: list[tuple[str, Any]] = []
            by_thread = getattr(st, "pending_approvals_by_thread", None)
            if isinstance(by_thread, Mapping):
                for k, v in list(by_thread.items()):
                    if v is not None:
                        candidates.append((str(k), v))
            single_p = getattr(st, "pending_approval", None)
            if single_p is not None:
                s_tid = str(getattr(single_p, "thread_id", "default") or "default").strip() or "default"
                if not any(cand is single_p for _, cand in candidates):
                    candidates.append((s_tid, single_p))
            seen_ids: set[str] = set()
            for p_tid, pending in candidates:
                aid = str(getattr(pending, "tool_call_id", "") or "").strip()
                if aid and aid in seen_ids:
                    continue
                is_exp_fn = getattr(pending, "is_expired", None)
                expired = bool(is_exp_fn(now_mono)) if callable(is_exp_fn) else (
                    now_mono >= float(getattr(pending, "expires_at", 0.0) or 0.0)
                )
                if expired:
                    if hasattr(st, "clear_pending_approval"):
                        st.clear_pending_approval(thread_id=p_tid)
                    continue
                if aid:
                    seen_ids.add(aid)
                card = build_approval_card(pending, global_config=wctx.config, memory=mem)
                eff_p_tid = str(getattr(pending, "thread_id", p_tid) or p_tid).strip() or "default"
                card["thread_id"] = eff_p_tid
                try:
                    rem_s = max(1.0, round(float(pending.expires_at) - now_mono, 2))
                    card["expires_in_s"] = rem_s
                except (TypeError, ValueError):
                    pass
                active_approvals.append(card)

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
                "subagents": runs["subagents"],
                "runs": runs,
                "rsi_campaigns": runs.get("rsi_campaigns", []),
                "rsi_backlog": runs.get("rsi_backlog", []),
                "merge_queue": runs.get("merge_queue", {}),
                "active_approvals": active_approvals,
                "active_approval": active_approvals[0] if active_approvals else None,
            }
        )

    async def api_list_threads(_request: Request) -> JSONResponse:
        mem = wctx.memory
        if not mem or not hasattr(mem, "list_threads"):
            return JSONResponse({"ok": True, "threads": []})
        threads = await asyncio.to_thread(mem.list_threads, limit=200)
        return JSONResponse({"ok": True, "threads": threads})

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

            # Fast direct SQLite search on thread_messages if connection is accessible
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

            # Fallback scan via list_thread_messages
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

    async def api_activate_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = _validate_thread_id(request.path_params.get("thread_id") or "")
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
        tid = _validate_thread_id(request.path_params.get("thread_id") or "")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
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
        tid = _validate_thread_id(request.path_params.get("thread_id") or "")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "delete_thread"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        deleted = await asyncio.to_thread(mem.delete_thread, tid)
        if wctx.state is not None and getattr(wctx.state, "active_thread_id", "") == tid:
            wctx.state.active_thread_id = "default"
        return JSONResponse({"ok": deleted, "thread_id": tid})

    async def api_thread_messages(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = _validate_thread_id(request.path_params.get("thread_id") or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "list_thread_messages"):
            return JSONResponse({"ok": True, "thread_id": tid, "messages": []})
        msgs = await asyncio.to_thread(mem.list_thread_messages, tid, limit=300)
        return JSONResponse({"ok": True, "thread_id": tid, "messages": msgs})

    async def api_thread_artifacts(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = _validate_thread_id(request.path_params.get("thread_id") or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "list_thread_artifacts"):
            return JSONResponse({"ok": True, "thread_id": tid, "artifacts": []})
        arts = await asyncio.to_thread(mem.list_thread_artifacts, tid, limit=100)
        return JSONResponse({"ok": True, "thread_id": tid, "artifacts": arts})

    async def api_truncate_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        tid = _validate_thread_id(request.path_params.get("thread_id") or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "list_thread_messages"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await _json_body(request)
        try:
            keep_count = _parse_strict_int(body.get("keep_count"), field="keep_count", default=0, min_value=0)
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
                _supports_sm = "shade_meta" in inspect.signature(mem.append_thread_message).parameters
                for m in kept:
                    t_kw: dict[str, Any] = {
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
                    if _supports_sm and isinstance(m.get("shade_meta"), dict):
                        t_kw["shade_meta"] = m.get("shade_meta")
                    mem.append_thread_message(tid, **t_kw)
            return mem.list_thread_messages(tid, limit=1000)

        kept_msgs = await asyncio.to_thread(_truncate_sync)
        if wctx.brain is not None and hasattr(wctx.brain, "clear_history"):
            try:
                wctx.brain.clear_history(tid)
            except TypeError:
                if tid == "default":
                    wctx.brain.clear_history()
        return JSONResponse({"ok": True, "thread_id": tid, "kept": len(kept_msgs), "messages": kept_msgs})

    async def api_branch_thread(request: Request) -> JSONResponse:
        mem = wctx.memory
        src_tid = _validate_thread_id(request.path_params.get("thread_id") or "default")
        if src_tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        if not mem or not hasattr(mem, "create_thread") or not hasattr(mem, "list_thread_messages"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await _json_body(request)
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
                _supports_sm_b = "shade_meta" in inspect.signature(mem.append_thread_message).parameters
                for m in src_msgs:
                    b_kw: dict[str, Any] = {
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
                    if _supports_sm_b and isinstance(m.get("shade_meta"), dict):
                        b_kw["shade_meta"] = m.get("shade_meta")
                    copied.append(mem.append_thread_message(new_tid, **b_kw))
            return new_thread, copied

        new_thread, copied_msgs = await asyncio.to_thread(_branch_sync)
        if wctx.state is not None:
            wctx.state.active_thread_id = str(new_thread["id"])
        return JSONResponse({"ok": True, "thread": new_thread, "messages": copied_msgs})

    async def api_clear_thread(request: Request) -> JSONResponse:
        tid = _validate_thread_id(request.path_params.get("thread_id") or "default")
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

    async def api_chat_send(request: Request) -> JSONResponse:
        body = await _json_body(request)
        text = str(body.get("text") or "").strip()
        include_vision = bool(body.get("include_vision", False))
        raw_attachments = body.get("attachments") if isinstance(body.get("attachments"), list) else []
        if not text and not raw_attachments and not include_vision:
            return JSONResponse({"ok": False, "error": "Empty message"}, status_code=400)
        tid = _validate_thread_id(body.get("thread_id") or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)

        uploads_root = _get_uploads_root(wctx)
        thread_upload_dir = (uploads_root / tid).resolve(strict=False)
        sanitized_attachments: list[dict[str, Any]] = []
        for raw_att in raw_attachments:
            if not isinstance(raw_att, Mapping):
                continue
            att = dict(raw_att)
            raw_path = str(att.get("path") or "").strip()
            if raw_path:
                jailed = _jail_attachment_path(raw_path, thread_upload_dir)
                if jailed is None:
                    return JSONResponse(
                        {"ok": False, "error": "Attachment path outside thread uploads directory"},
                        status_code=400,
                    )
                att["path"] = str(jailed)
                att["source"] = "web_upload"
            elif att.get("data_url"):
                att["source"] = "web_upload"
            sanitized_attachments.append(att)

        ws_path = str(body.get("workspace_path") or "").strip()
        if wctx.state is not None:
            wctx.state.active_thread_id = tid
            if ws_path:
                wctx.state.active_workspace_path = ws_path
        default_prompt = "Please inspect the attached file(s)." if sanitized_attachments else "Please inspect my screen."
        payload: dict[str, Any] = {
            "text": text or default_prompt,
            "include_vision": include_vision,
            "provenance": "user_explicit",
            "surface": "web_workbench",
            "requested_mode": str(body.get("mode") or "auto"),
            "thread_id": tid,
            "workspace_path": ws_path,
            "stream_mode": bool(body.get("stream_mode", True)),
        }
        for key in ("provider_override", "model_override", "effort_override", "context_refs"):
            if body.get(key):
                payload[key] = body[key]
        if sanitized_attachments:
            payload["attachments"] = sanitized_attachments
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(topic="user.quick_reply", payload=payload, source="web_server", priority=Priority.HIGH)
            )
        return JSONResponse({"ok": True, "thread_id": tid})

    async def api_chat_cancel(request: Request) -> JSONResponse:
        body = await _json_body(request)
        fallback_tid = getattr(wctx.state, "active_thread_id", "default") if wctx.state else "default"
        tid = _validate_thread_id(body.get("thread_id") or fallback_tid or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        active_map = getattr(wctx.state, "active_chat_threads", None) if wctx.state is not None else None
        was_active = bool(isinstance(active_map, Mapping) and tid in active_map)
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(
                    topic="chat.cancel",
                    payload={"thread_id": tid, "provenance": "user_explicit"},
                    source="web_server",
                    priority=Priority.HIGH,
                )
            )
        return JSONResponse({"ok": True, "thread_id": tid, "cancelled": was_active})

    async def api_chat_upload(request: Request) -> JSONResponse:
        raw_cl = request.headers.get("content-length")
        if raw_cl is not None:
            try:
                if int(raw_cl) > _MAX_UPLOAD_REQUEST_BYTES:
                    return JSONResponse(
                        {"ok": False, "error": "Upload exceeds 25 MB request limit"},
                        status_code=413,
                    )
            except ValueError:
                return JSONResponse({"ok": False, "error": "Invalid Content-Length"}, status_code=400)

        content_type = request.headers.get("content-type", "")
        ctype, params = parse_options_header(content_type.encode("latin-1"))
        boundary = params.get(b"boundary")
        if ctype != b"multipart/form-data" or not boundary:
            return JSONResponse({"ok": False, "error": "Expected multipart/form-data"}, status_code=400)

        uploads_root = _get_uploads_root(wctx)
        uploads_root.mkdir(parents=True, exist_ok=True)
        staging_dir = uploads_root / f"_staging_{uuid.uuid4().hex[:12]}"
        staging_dir.mkdir(parents=True, exist_ok=True)

        header_name = bytearray()
        header_value = bytearray()
        part_headers: dict[bytes, bytes] = {}
        cur_field_name = ""
        cur_filename = ""
        cur_is_file = False
        cur_file_handle: Any = None
        cur_file_bytes = 0
        cur_file_ext = ""
        cur_file_mime = ""
        cur_staging_path: Path | None = None
        cur_field_buf = bytearray()
        thread_id_parts: list[str] = []
        staged_files: list[dict[str, Any]] = []
        file_count = 0

        def _close_cur_file() -> None:
            nonlocal cur_file_handle
            if cur_file_handle is not None:
                try:
                    cur_file_handle.close()
                except Exception:
                    pass
                cur_file_handle = None

        def _cleanup_cur_file() -> None:
            nonlocal cur_is_file, cur_filename, cur_file_ext, cur_file_mime, cur_file_bytes, cur_staging_path
            _close_cur_file()
            if cur_staging_path is not None:
                try:
                    cur_staging_path.unlink(missing_ok=True)
                except OSError:
                    pass
                cur_staging_path = None
            cur_is_file = False
            cur_filename = ""
            cur_file_ext = ""
            cur_file_mime = ""
            cur_file_bytes = 0

        def _on_part_begin() -> None:
            part_headers.clear()
            header_name.clear()
            header_value.clear()

        def _on_header_field(data: bytes, start: int, end: int) -> None:
            header_name.extend(data[start:end])

        def _on_header_value(data: bytes, start: int, end: int) -> None:
            header_value.extend(data[start:end])

        def _on_header_end() -> None:
            if header_name:
                part_headers[bytes(header_name).strip().lower()] = bytes(header_value).strip()
            header_name.clear()
            header_value.clear()

        def _on_headers_finished() -> None:
            nonlocal cur_field_name, cur_filename, cur_is_file, cur_file_handle
            nonlocal cur_file_bytes, cur_file_ext, cur_file_mime, cur_staging_path, file_count
            _cleanup_cur_file()
            cur_field_buf.clear()
            disp_raw = part_headers.get(b"content-disposition", b"")
            _, disp_params = parse_options_header(disp_raw)
            cur_field_name = disp_params.get(b"name", b"").decode("utf-8", errors="replace")
            raw_fname_b = disp_params.get(b"filename")
            if raw_fname_b is not None:
                file_count += 1
                if file_count > _MAX_UPLOAD_FILES:
                    raise _UploadAbort(400, f"Maximum {_MAX_UPLOAD_FILES} files per upload")
                orig_name = _sanitize_upload_filename(raw_fname_b.decode("utf-8", errors="replace"))
                ext = Path(orig_name).suffix.lower()
                if ext == ".svg" or ext not in _ALLOWED_UPLOAD_EXTS:
                    raise _UploadAbort(400, f"Unsupported or disallowed file extension: {ext or '(none)'}")
                part_ct = part_headers.get(b"content-type", b"").decode("latin-1").strip().lower()
                if "svg" in part_ct:
                    raise _UploadAbort(400, "SVG uploads are disallowed")
                eff_mime = _RASTER_EXT_MIMES.get(ext) or part_ct or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
                staging_path = staging_dir / f"{uuid.uuid4().hex[:8]}_{orig_name}"
                cur_staging_path = staging_path
                try:
                    handle = open(staging_path, "wb")
                except OSError as exc:
                    _cleanup_cur_file()
                    raise _UploadAbort(500, f"Failed to open upload staging file: {exc}") from exc
                cur_file_handle = handle
                cur_is_file = True
                cur_filename = orig_name
                cur_file_ext = ext
                cur_file_mime = eff_mime
                cur_file_bytes = 0

        def _on_part_data(data: bytes, start: int, end: int) -> None:
            nonlocal cur_file_bytes
            chunk_len = end - start
            if chunk_len <= 0:
                return
            if cur_is_file:
                cur_file_bytes += chunk_len
                if cur_file_bytes > _MAX_UPLOAD_FILE_BYTES:
                    _cleanup_cur_file()
                    raise _UploadAbort(413, "File exceeds 20 MB limit")
                if cur_file_handle is not None:
                    try:
                        cur_file_handle.write(data[start:end])
                    except OSError as exc:
                        _cleanup_cur_file()
                        raise _UploadAbort(500, f"Failed to write upload staging file: {exc}") from exc
            else:
                if len(cur_field_buf) + chunk_len <= 4096:
                    cur_field_buf.extend(data[start:end])

        def _on_part_end() -> None:
            nonlocal cur_is_file, cur_staging_path
            if cur_is_file:
                _close_cur_file()
                if cur_staging_path is not None:
                    staged_files.append(
                        {
                            "staging_path": cur_staging_path,
                            "name": cur_filename,
                            "ext": cur_file_ext,
                            "mime": cur_file_mime,
                            "size": cur_file_bytes,
                        }
                    )
            else:
                if cur_field_name == "thread_id":
                    thread_id_parts.append(bytes(cur_field_buf).decode("utf-8", errors="replace"))
            cur_is_file = False
            cur_staging_path = None
            cur_field_buf.clear()

        parser = MultipartParser(
            boundary,
            callbacks={
                "on_part_begin": _on_part_begin,
                "on_header_field": _on_header_field,
                "on_header_value": _on_header_value,
                "on_header_end": _on_header_end,
                "on_headers_finished": _on_headers_finished,
                "on_part_data": _on_part_data,
                "on_part_end": _on_part_end,
            },
            max_size=_MAX_UPLOAD_REQUEST_BYTES,
        )

        total_bytes = 0
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > _MAX_UPLOAD_REQUEST_BYTES:
                    raise _UploadAbort(413, "Upload exceeds 25 MB total request limit")
                parser.write(chunk)
            parser.finalize()
        except _UploadAbort as abort_exc:
            _cleanup_cur_file()
            shutil.rmtree(staging_dir, ignore_errors=True)
            return JSONResponse({"ok": False, "error": abort_exc.message}, status_code=abort_exc.status_code)
        except Exception as exc:
            _cleanup_cur_file()
            shutil.rmtree(staging_dir, ignore_errors=True)
            msg = str(exc)
            if "size" in msg.lower() or "max_size" in msg.lower():
                return JSONResponse({"ok": False, "error": "Upload exceeds 25 MB total request limit"}, status_code=413)
            return JSONResponse({"ok": False, "error": f"Invalid multipart upload: {msg}"}, status_code=400)

        try:
            raw_tid = thread_id_parts[0] if thread_id_parts else (request.query_params.get("thread_id") or "default")
            tid = _validate_thread_id(raw_tid)
            if tid is None:
                return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
            if not staged_files:
                return JSONResponse({"ok": False, "error": "No files uploaded"}, status_code=400)

            thread_dir = (uploads_root / tid).resolve(strict=False)
            thread_dir.mkdir(parents=True, exist_ok=True)
            if is_reparse_or_junction(thread_dir):
                return JSONResponse({"ok": False, "error": "Invalid upload target directory"}, status_code=403)

            attachments_out: list[dict[str, Any]] = []
            for item in staged_files:
                att_id = uuid.uuid4().hex[:8]
                dest_name = f"{att_id}_{item['name']}"
                dest_path = (thread_dir / dest_name).resolve(strict=False)
                if dest_path.parent != thread_dir:
                    return JSONResponse({"ok": False, "error": "Invalid filename"}, status_code=400)
                os.replace(item["staging_path"], dest_path)
                is_img = item["ext"] in _RASTER_EXT_MIMES
                url = f"/api/uploads/{tid}/{dest_name}"
                attachments_out.append(
                    {
                        "id": att_id,
                        "kind": "image" if is_img else "file",
                        "name": item["name"],
                        "mime": item["mime"],
                        "size": int(item["size"]),
                        "path": str(dest_path),
                        "url": url,
                        "preview_url": url if is_img else "",
                        "source": "web_upload",
                    }
                )
            return JSONResponse({"ok": True, "thread_id": tid, "attachments": attachments_out})
        finally:
            _cleanup_cur_file()
            shutil.rmtree(staging_dir, ignore_errors=True)

    async def api_get_upload(request: Request) -> Response:
        tid = _validate_thread_id(request.path_params.get("thread_id") or "")
        raw_fname = str(request.path_params.get("filename") or "")
        if tid is None or not raw_fname or "/" in raw_fname or "\\" in raw_fname or ".." in raw_fname or _CTRL_CHARS_RE.search(raw_fname):
            return JSONResponse({"ok": False, "error": "Invalid upload path"}, status_code=400)

        uploads_root = _get_uploads_root(wctx)
        if is_reparse_or_junction(uploads_root):
            return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)
        thread_dir = uploads_root / tid
        if not thread_dir.exists():
            return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
        if is_reparse_or_junction(thread_dir) or not thread_dir.is_dir():
            return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)

        target_raw = thread_dir / raw_fname
        if target_raw.is_symlink() or is_reparse_or_junction(target_raw):
            return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)
        resolved_dir = thread_dir.resolve(strict=True)
        resolved_target = target_raw.resolve(strict=False)
        if resolved_target.parent != resolved_dir:
            return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)
        if not resolved_target.is_file():
            return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)

        ext = resolved_target.suffix.lower()
        if ext in _RASTER_EXT_MIMES:
            return FileResponse(
                resolved_target,
                media_type=_RASTER_EXT_MIMES[ext],
                headers={"X-Content-Type-Options": "nosniff"},
            )

        safe_dl = _sanitize_upload_filename(resolved_target.name)
        media_type = "text/plain; charset=utf-8" if ext in _TEXT_CODE_EXTS else "application/octet-stream"
        return FileResponse(
            resolved_target,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{safe_dl}"',
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
            },
        )

    async def api_vision_capture(request: Request) -> JSONResponse:
        body = await _json_body(request)
        fallback_tid = getattr(wctx.state, "active_thread_id", "default") if wctx.state else "default"
        tid = _validate_thread_id(body.get("thread_id") or fallback_tid or "default")
        if tid is None:
            return JSONResponse({"ok": False, "error": "Invalid thread_id"}, status_code=400)
        scope = str(body.get("scope") or "screen").strip().lower()

        def _capture_sync() -> dict[str, Any]:
            from core import vision

            target_hwnd: int | None = None
            target_title = ""
            if scope == "window" and wctx.state is not None:
                hist = list(getattr(wctx.state, "window_history", []) or [])
                for item in reversed(hist):
                    t_str = str(getattr(item, "title", "") or "")
                    h_val = int(getattr(item, "hwnd", 0) or 0)
                    if t_str and "kiri workbench" not in t_str.lower():
                        target_hwnd = h_val or None
                        target_title = t_str
                        break

            cap_fn = getattr(vision, "capture_screen_on_demand", None)
            if not callable(cap_fn):
                raise RuntimeError("Screen capture engine unavailable")

            sig = inspect.signature(cap_fn)
            kwargs: dict[str, Any] = {}
            if "target_hwnd" in sig.parameters and target_hwnd:
                kwargs["target_hwnd"] = target_hwnd
            if "target_title" in sig.parameters and target_title:
                kwargs["target_title"] = target_title
            if "max_dimension" in sig.parameters:
                kwargs["max_dimension"] = 1920
            if "quality" in sig.parameters:
                kwargs["quality"] = 85

            captured = cap_fn(**kwargs)
            raw_b64 = str(getattr(captured, "b64_jpeg", "") or "")
            raw_bytes = getattr(captured, "raw_bytes", b"") or (base64.b64decode(raw_b64) if raw_b64 else b"")
            if not raw_bytes:
                raise RuntimeError("Screen capture returned empty image")

            uploads_root = _get_uploads_root(wctx)
            thread_dir = (uploads_root / tid).resolve(strict=False)
            thread_dir.mkdir(parents=True, exist_ok=True)
            att_id = uuid.uuid4().hex[:8]
            stamp = datetime.now(timezone.utc).strftime("%H%M%S")
            label = "window" if scope == "window" else "screen"
            fname = f"{label}_{stamp}.jpg"
            dest_name = f"{att_id}_{fname}"
            dest_path = (thread_dir / dest_name).resolve(strict=False)
            dest_path.write_bytes(raw_bytes)
            url = f"/api/uploads/{tid}/{dest_name}"
            win_title = str(
                getattr(captured, "window_title", "")
                or getattr(captured, "target_title", "")
                or target_title
                or ""
            )
            return {
                "id": att_id,
                "kind": "image",
                "name": fname,
                "mime": "image/jpeg",
                "size": len(raw_bytes),
                "width": int(getattr(captured, "width", 0) or 0),
                "height": int(getattr(captured, "height", 0) or 0),
                "window_title": win_title,
                "path": str(dest_path),
                "url": url,
                "preview_url": url,
                "source": "web_upload",
            }

        try:
            att = await asyncio.to_thread(_capture_sync)
            return JSONResponse({"ok": True, "thread_id": tid, "attachment": att})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_workspace_file(request: Request) -> JSONResponse:
        raw_path = str(request.query_params.get("path") or "").strip()
        raw_ws = str(request.query_params.get("workspace") or "").strip() or None
        ws_root = _resolve_workspace_root(wctx, raw_ws)
        resolved = _resolve_workspace_file_path(ws_root, raw_path)
        if resolved is None:
            return JSONResponse(
                {"ok": False, "error": "Invalid path or path outside active workspace"},
                status_code=400,
            )
        target, rel_posix = resolved
        if not target.exists() or not target.is_file():
            return JSONResponse(
                {"ok": True, "exists": False, "workspace": str(ws_root), "path": str(target), "rel_path": rel_posix, "content": ""}
            )
        try:
            if target.stat().st_size > 512 * 1024:
                return JSONResponse({"ok": False, "error": "File exceeds 512 KB preview limit"}, status_code=413)
            content = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
            return JSONResponse(
                {
                    "ok": True,
                    "exists": True,
                    "workspace": str(ws_root),
                    "path": str(target),
                    "rel_path": rel_posix,
                    "content": content,
                }
            )
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_workspace_apply(request: Request) -> JSONResponse:
        body = await _json_body(request)
        raw_path = str(body.get("path") or "").strip()
        new_content = str(body.get("content") if body.get("content") is not None else "")
        raw_ws = str(body.get("workspace") or "").strip() or None
        ws_root = _resolve_workspace_root(wctx, raw_ws)
        resolved = _resolve_workspace_file_path(ws_root, raw_path)
        if resolved is None:
            return JSONResponse(
                {"ok": False, "error": "Invalid target path or path outside active workspace"},
                status_code=400,
            )
        target, rel_posix = resolved

        def _write_sync() -> int:
            use_crlf = False
            if target.is_file():
                try:
                    raw_existing = target.read_bytes()
                    use_crlf = b"\r\n" in raw_existing
                except OSError:
                    use_crlf = False
            normalized = new_content.replace("\r\n", "\n")
            out_bytes = (normalized.replace("\n", "\r\n") if use_crlf else normalized).encode("utf-8")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(out_bytes)
            return len(out_bytes)

        try:
            written = await asyncio.to_thread(_write_sync)
            return JSONResponse(
                {
                    "ok": True,
                    "workspace": str(ws_root),
                    "path": str(target),
                    "rel_path": rel_posix,
                    "bytes_written": written,
                }
            )
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_chat_approval(request: Request) -> JSONResponse:
        body = await _json_body(request)
        approval_id = str(body.get("approval_id") or "").strip()
        decision = str(body.get("decision") or "deny").strip().lower()
        if decision not in ("approve", "deny"):
            decision = "deny"
        thread_id = str(body.get("thread_id") or "").strip()
        payload: dict[str, Any] = {
            "approval_id": approval_id,
            "decision": decision,
            "provenance": "user_explicit",
            "surface": "web_workbench",
        }
        if thread_id:
            payload["thread_id"] = thread_id
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(
                    topic="chat.approval_response",
                    payload=payload,
                    source="web_server",
                    priority=Priority.HIGH,
                )
            )
        return JSONResponse({"ok": True, "decision": decision, "approval_id": approval_id})

    async def api_trust(request: Request) -> JSONResponse:
        if request.method == "GET":
            tm = str(getattr(wctx.state, "trust_mode", "full_auto") or "full_auto") if wctx.state else "full_auto"
            return JSONResponse({"ok": True, "trust_mode": tm})
        body = await _json_body(request)
        tm = normalize_trust_mode(body.get("trust_mode", "full_auto"))
        tid = _validate_thread_id(body.get("thread_id") or "") if body.get("thread_id") else None
        if wctx.state is not None:
            wctx.state.trust_mode = tm
        if tid and wctx.memory and hasattr(wctx.memory, "update_thread"):
            try:
                await asyncio.to_thread(wctx.memory.update_thread, tid, trust_mode=tm)
            except Exception:
                pass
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
                    "privacy_mode": bool(getattr(st, "privacy_mode", False)) if st else False,
                    "dnd_mode": bool(getattr(st, "dnd_mode", False)) if st else False,
                    "compact_overlay_mode": bool(getattr(st, "compact_overlay_mode", False)) if st else False,
                    "persona_settings": p_set.to_dict() if (p_set and hasattr(p_set, "to_dict")) else {},
                }
            )
        body = await _json_body(request)
        if st is not None:
            if "personality" in body and hasattr(st, "set_personality"):
                st.set_personality(str(body["personality"]))
            if "outfit" in body and hasattr(st, "set_outfit"):
                st.set_outfit(str(body["outfit"]))
            if "privacy_mode" in body:
                st.privacy_mode = bool(body["privacy_mode"])
                if wctx.bus is not None:
                    await wctx.bus.publish(
                        Event(
                            topic="state.privacy_mode.set",
                            payload={"enabled": bool(body["privacy_mode"])},
                            source="web_server",
                            priority=Priority.HIGH,
                        )
                    )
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
                "privacy_mode": bool(getattr(st, "privacy_mode", False)) if st else False,
                "persona_settings": p_set.to_dict() if (p_set and hasattr(p_set, "to_dict")) else {},
            }
        )

    async def api_memory(request: Request) -> JSONResponse:
        mem = wctx.memory
        if request.method == "POST":
            if not mem or not hasattr(mem, "add_memory"):
                return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
            body = await _json_body(request)
            content = str(body.get("content") or "").strip()
            if not content:
                return JSONResponse({"ok": False, "error": "Memory content required"}, status_code=400)
            category = str(body.get("category") or "facts").strip()
            try:
                importance = _parse_strict_int(
                    body.get("importance"),
                    field="importance",
                    default=6,
                    min_value=1,
                    max_value=10,
                )
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
            pinned = bool(body.get("pinned", False))

            def _create_mem_sync() -> dict[str, Any]:
                sig = inspect.signature(mem.add_memory)
                kw: dict[str, Any] = {"provenance": "user_explicit", "importance": importance}
                if "pinned" in sig.parameters:
                    kw["pinned"] = pinned
                if "scope" in sig.parameters and body.get("scope"):
                    kw["scope"] = str(body["scope"])
                rec = mem.add_memory(category, content, **kw)
                rec_dict = rec.to_dict() if hasattr(rec, "to_dict") else (dict(rec) if isinstance(rec, Mapping) else {"id": getattr(rec, "id", None), "category": category, "content": content, "importance": importance})
                mid = rec_dict.get("id")
                if pinned and "pinned" not in sig.parameters and mid is not None and hasattr(mem, "pin_memory"):
                    mem.pin_memory(int(mid), True)
                    rec_dict["pinned"] = True
                return rec_dict

            try:
                created = await asyncio.to_thread(_create_mem_sync)
                if wctx.bus is not None:
                    mem_ev = Event(topic="memory.written", payload=dict(created), source="web_server", priority=Priority.LOW)
                    try:
                        if hasattr(wctx.bus, "publish"):
                            await wctx.bus.publish(mem_ev)
                        elif hasattr(wctx.bus, "emit_nowait"):
                            wctx.bus.emit_nowait(mem_ev)
                    except Exception:
                        pass
                return JSONResponse({"ok": True, "memory": created})
            except Exception as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        if not mem:
            return JSONResponse({"ok": True, "memories": [], "diary": [], "open_loops": [], "activity": []})
        query = str(request.query_params.get("q") or "").strip()
        if query and hasattr(mem, "search_memories"):
            memories = await asyncio.to_thread(mem.search_memories, query, limit=60)
        elif hasattr(mem, "list_active_memories"):
            memories = await asyncio.to_thread(mem.list_active_memories, limit=100)
        else:
            memories = []
        diary = (
            await asyncio.to_thread(mem.list_diary_entries, limit=30)
            if hasattr(mem, "list_diary_entries")
            else []
        )
        open_loops = (
            await asyncio.to_thread(mem.list_open_loops, statuses=("open", "surfaced"), limit=30)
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

    async def api_memory_item(request: Request) -> JSONResponse:
        mem = wctx.memory
        raw_id = request.path_params.get("mem_id", "")
        try:
            mid = int(raw_id)
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid memory ID"}, status_code=400)
        if not mem:
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)

        if request.method == "DELETE":
            if not hasattr(mem, "forget_memory"):
                return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
            ok = await asyncio.to_thread(mem.forget_memory, mid)
            return JSONResponse({"ok": bool(ok), "id": mid})

        body = await _json_body(request)
        parsed_importance: int | None = None
        if "importance" in body:
            try:
                parsed_importance = _parse_strict_int(
                    body["importance"],
                    field="importance",
                    min_value=1,
                    max_value=10,
                )
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _update_mem_sync() -> dict[str, Any] | None:
            if "pinned" in body and hasattr(mem, "pin_memory"):
                mem.pin_memory(mid, bool(body["pinned"]))
            if hasattr(mem, "update_memory") and any(k in body for k in ("content", "category", "importance", "pinned")):
                sig = inspect.signature(mem.update_memory)
                kw: dict[str, Any] = {}
                for k in ("content", "category", "importance", "pinned"):
                    if k in body and k in sig.parameters:
                        kw[k] = parsed_importance if (k == "importance" and parsed_importance is not None) else body[k]
                res = mem.update_memory(mid, **kw)
                if isinstance(res, Mapping):
                    return dict(res)
                if hasattr(res, "to_dict"):
                    return res.to_dict()
            # Direct SQLite fallback so editing/pinning works even before memory.py exposes update_memory
            write_tx = getattr(mem, "_write_tx", None)
            if callable(write_tx):
                with write_tx() as conn:
                    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
                    sets: list[str] = []
                    vals: list[Any] = []
                    if "content" in body and str(body["content"]).strip():
                        sets.append("content = ?")
                        vals.append(str(body["content"]).strip())
                    if "category" in body and str(body["category"]).strip():
                        sets.append("category = ?")
                        vals.append(str(body["category"]).strip())
                    if parsed_importance is not None:
                        sets.append("importance = ?")
                        vals.append(parsed_importance)
                    if "pinned" in body:
                        if "pinned" in cols:
                            sets.append("pinned = ?")
                            vals.append(1 if bool(body["pinned"]) else 0)
                        elif "metadata" in cols:
                            row_m = conn.execute("SELECT metadata FROM memories WHERE id = ?", (mid,)).fetchone()
                            meta_obj: dict[str, Any] = {}
                            if row_m and row_m[0]:
                                try:
                                    meta_obj = dict(json.loads(str(row_m[0])))
                                except Exception:
                                    meta_obj = {}
                            meta_obj["pinned"] = bool(body["pinned"])
                            sets.append("metadata = ?")
                            vals.append(json.dumps(meta_obj))
                    if sets:
                        vals.append(mid)
                        conn.execute(f"UPDATE memories SET {', '.join(sets)} WHERE id = ?", tuple(vals))
                    row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
                    return dict(row) if row is not None else None
            return {"id": mid, **body}

        try:
            updated = await asyncio.to_thread(_update_mem_sync)
            if updated is None:
                return JSONResponse({"ok": False, "error": "Memory not found"}, status_code=404)
            return JSONResponse({"ok": True, "memory": updated})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_restore_memory(request: Request) -> JSONResponse:
        mem = wctx.memory
        try:
            mid = int(request.path_params.get("mem_id", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid memory ID"}, status_code=400)
        if not mem or not hasattr(mem, "restore_memory"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        ok = await asyncio.to_thread(mem.restore_memory, mid)
        return JSONResponse({"ok": bool(ok), "id": mid})

    async def api_memory_replay(request: Request) -> JSONResponse:
        raw_id = str(request.path_params.get("memory_id", "") or "").strip()
        try:
            mid = _parse_strict_int(raw_id, field="memory_id")
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid memory ID"}, status_code=400)
        if mid <= 0:
            return JSONResponse({"ok": False, "error": "Invalid memory ID"}, status_code=400)
        try:
            window_minutes = _parse_strict_int(
                request.query_params.get("window_minutes"),
                field="window_minutes",
                default=120,
                min_value=5,
                max_value=10080,
            )
            chunk_limit = _parse_strict_int(
                request.query_params.get("chunk_limit"),
                field="chunk_limit",
                default=6,
                min_value=1,
                max_value=15,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if wctx.memory is None:
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        payload = await asyncio.to_thread(
            _build_memory_replay_payload,
            wctx,
            mid,
            window_minutes=window_minutes,
            chunk_limit=chunk_limit,
        )
        if payload is None:
            return JSONResponse({"ok": False, "error": "Memory not found"}, status_code=404)
        return JSONResponse({"ok": True, **_to_jsonable(payload)})

    async def api_resolve_open_loop(request: Request) -> JSONResponse:
        mem = wctx.memory
        try:
            lid = int(request.path_params.get("loop_id", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid open loop ID"}, status_code=400)
        if not mem or not hasattr(mem, "resolve_open_loop"):
            return JSONResponse({"ok": False, "error": "Memory unavailable"}, status_code=503)
        body = await _json_body(request)
        status_val = str(body.get("status") or "resolved").strip().lower()
        if status_val not in ("resolved", "dismissed"):
            status_val = "resolved"
        ok = await asyncio.to_thread(mem.resolve_open_loop, lid, status=status_val)
        return JSONResponse({"ok": bool(ok), "id": lid, "status": status_val})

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
        raw_triggers = body.get("triggers")
        if raw_triggers is not None and not isinstance(raw_triggers, list):
            return JSONResponse({"ok": False, "error": "triggers must be a list of strings"}, status_code=400)
        try:
            skill = mgr.create_skill(
                name=str(body.get("name") or "Custom Skill"),
                description=str(body.get("description") or ""),
                instructions=str(body.get("instructions") or ""),
                triggers=raw_triggers if isinstance(raw_triggers, list) else [],
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "skill": skill})

    async def api_skill_item(request: Request) -> JSONResponse:
        mgr = wctx.skill_manager or (getattr(wctx.state, "skill_manager", None) if wctx.state else None)
        slug = str(request.path_params.get("slug") or "").strip()
        if not mgr:
            return JSONResponse({"ok": False, "error": "Skill manager unavailable"}, status_code=503)
        if request.method == "DELETE":
            if not hasattr(mgr, "delete_skill"):
                return JSONResponse({"ok": False, "error": "Skill manager unavailable"}, status_code=503)
            ok = mgr.delete_skill(slug)
            return JSONResponse({"ok": bool(ok), "slug": slug})

        body = await _json_body(request)
        raw_triggers = body.get("triggers")
        if raw_triggers is not None and not isinstance(raw_triggers, list):
            return JSONResponse({"ok": False, "error": "triggers must be a list of strings"}, status_code=400)
        if hasattr(mgr, "edit_skill"):
            try:
                updated = mgr.edit_skill(
                    slug,
                    name=body.get("name"),
                    description=body.get("description"),
                    instructions=body.get("instructions"),
                    triggers=raw_triggers if isinstance(raw_triggers, list) else None,
                )
            except KeyError:
                return JSONResponse({"ok": False, "error": f"Skill not found: {slug}"}, status_code=404)
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
            if updated is None:
                return JSONResponse({"ok": False, "error": f"Skill not found: {slug}"}, status_code=404)
            return JSONResponse({"ok": True, "skill": updated})

        existing = mgr.read_skill(slug) if hasattr(mgr, "read_skill") else None
        if existing is None and not body.get("name"):
            return JSONResponse({"ok": False, "error": f"Skill not found: {slug}"}, status_code=404)
        base = existing or {}
        next_name = str(body.get("name") if body.get("name") is not None else base.get("name") or slug)
        next_desc = str(body.get("description") if body.get("description") is not None else base.get("description") or "")
        next_inst = str(body.get("instructions") if body.get("instructions") is not None else base.get("instructions") or "")
        next_trig = (
            [str(t) for t in raw_triggers if str(t).strip()]
            if isinstance(raw_triggers, list)
            else list(base.get("triggers") or [])
        )
        try:
            saved = mgr.create_skill(
                name=next_name,
                description=next_desc,
                instructions=next_inst,
                triggers=next_trig,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if saved.get("slug") != slug and hasattr(mgr, "delete_skill"):
            mgr.delete_skill(slug)
        return JSONResponse({"ok": True, "skill": saved})

    async def api_mcp(_request: Request) -> JSONResponse:
        mcp = wctx.mcp_manager
        from core.tools.mcp_client import MCP_PRESET_CATALOG

        servers: list[dict[str, Any]] = []
        if mcp is not None and hasattr(mcp, "list_servers"):
            servers = mcp.list_servers()
            # Enrich tool_count from tool registry if not already populated
            if wctx.tools is not None and hasattr(wctx.tools, "list_tools"):
                try:
                    all_tool_names = [
                        str(getattr(t, "name", "") or (t.get("name") if isinstance(t, Mapping) else ""))
                        for t in wctx.tools.list_tools()
                    ]
                    for s in servers:
                        if "tool_count" not in s or s["tool_count"] is None:
                            prefix = f"mcp_{s.get('name')}_"
                            s["tool_count"] = sum(1 for n in all_tool_names if n.startswith(prefix))
                except Exception:
                    pass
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
            if wctx.tools is not None and hasattr(mcp, "refresh_tools"):
                _spawn_bg_task(mcp.refresh_tools(wctx.tools), name=f"mcp_refresh:{preset_id}")
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "server": entry})

    async def api_mcp_add_server(request: Request) -> JSONResponse:
        mcp = wctx.mcp_manager
        if not mcp:
            return JSONResponse({"ok": False, "error": "MCP manager unavailable"}, status_code=503)
        body = await _json_body(request)
        raw_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(body.get("name") or "").strip().lower()).strip("_")
        command = str(body.get("command") or "").strip()
        if not raw_name or not command:
            return JSONResponse({"ok": False, "error": "Server name and command are required"}, status_code=400)
        args_list = [str(a) for a in body.get("args", [])] if isinstance(body.get("args"), list) else []
        env_map = (
            {str(k): str(v) for k, v in body["env"].items() if str(k).strip()}
            if isinstance(body.get("env"), Mapping)
            else {}
        )
        try:
            if hasattr(mcp, "add_server"):
                entry = mcp.add_server(raw_name, command=command, args=args_list, env=env_map)
            else:
                from core.tools.mcp_client import MCPServerConfig
                from core.tools.registry import ToolTier

                srv_cfg = MCPServerConfig(
                    name=raw_name,
                    command=command,
                    args=tuple(args_list),
                    env=env_map,
                    default_tier=ToolTier.SAFE_WRITE,
                )
                mcp._servers[raw_name] = srv_cfg
                if hasattr(mcp, "_persist_servers_json"):
                    mcp._persist_servers_json()
                entry = {"name": raw_name, "command": command, "args": args_list, "enabled": True}
            if wctx.tools is not None and hasattr(mcp, "refresh_tools"):
                _spawn_bg_task(mcp.refresh_tools(wctx.tools), name=f"mcp_refresh:{raw_name}")
            return JSONResponse({"ok": True, "server": entry})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_mcp_delete(request: Request) -> JSONResponse:
        mcp = wctx.mcp_manager
        name = str(request.path_params.get("name") or "").strip()
        if not mcp or not hasattr(mcp, "remove_server"):
            return JSONResponse({"ok": False, "error": "MCP manager unavailable"}, status_code=503)
        ok = mcp.remove_server(name, registry=wctx.tools)
        return JSONResponse({"ok": bool(ok), "name": name})

    async def api_events_ingress(request: Request) -> JSONResponse:
        body = await _json_body(request)
        event_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(body.get("event_type") or body.get("topic") or "webhook").strip())
        topic = event_name if event_name.startswith("external.") else f"external.{event_name}"
        payload = dict(body.get("payload")) if isinstance(body.get("payload"), Mapping) else dict(body)
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(topic=topic, payload=payload, source="web_events", priority=Priority.NORMAL)
            )
        return JSONResponse({"ok": True, "topic": topic})

    async def api_runs(_request: Request) -> JSONResponse:
        runs = await _collect_runs()
        return JSONResponse({"ok": True, **runs})

    async def api_rsi_overview(_request: Request) -> JSONResponse:
        runs = await _collect_runs()
        rsi_orch = wctx.rsi_orchestrator
        active_ids = (
            list(rsi_orch.active_run_ids())
            if (rsi_orch is not None and callable(getattr(rsi_orch, "active_run_ids", None)))
            else []
        )
        return JSONResponse(
            {
                "ok": True,
                "active_run_ids": active_ids,
                "rsi_runs": runs.get("rsi_runs", []),
                "rsi_campaigns": runs.get("rsi_campaigns", []),
                "rsi_backlog": runs.get("rsi_backlog", []),
                "merge_queue": runs.get("merge_queue", {}),
            }
        )

    async def api_project_run_logs(request: Request) -> JSONResponse:
        try:
            rid = int(request.path_params.get("run_id", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid project run ID"}, status_code=400)
        proj_orch = wctx.project_orchestrator
        if proj_orch is not None and hasattr(proj_orch, "inspect_run"):
            info = await proj_orch.inspect_run(rid, include_steps=True)
            if info is not None:
                return JSONResponse({"ok": True, **info})
        if wctx.memory and hasattr(wctx.memory, "get_project_run"):
            row = await asyncio.to_thread(wctx.memory.get_project_run, rid)
            if row is not None:
                return JSONResponse({"ok": True, "run_id": rid, **dict(row)})
        return JSONResponse({"ok": False, "error": f"Unknown project run: {rid}"}, status_code=404)

    async def api_project_run_diff(request: Request) -> JSONResponse:
        try:
            rid = int(request.path_params.get("run_id", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid project run ID"}, status_code=400)
        proj_orch = wctx.project_orchestrator
        if proj_orch is not None and hasattr(proj_orch, "read_run_diff"):
            diff_res = await proj_orch.read_run_diff(rid)
            return JSONResponse({"ok": True, "run_id": rid, **(diff_res if isinstance(diff_res, Mapping) else {"diff": str(diff_res)})})

        row = (
            await asyncio.to_thread(wctx.memory.get_project_run, rid)
            if (wctx.memory and hasattr(wctx.memory, "get_project_run"))
            else None
        )
        if row is None:
            return JSONResponse({"ok": False, "error": f"Unknown project run: {rid}"}, status_code=404)
        proj = (
            await asyncio.to_thread(wctx.memory.get_project, int(row["project_id"]))
            if (wctx.memory and hasattr(wctx.memory, "get_project") and row.get("project_id"))
            else None
        )
        diff_text = str(row.get("diff") or "")
        if not diff_text and proj and proj.get("root_alias"):
            root_p = Path(str(proj["root_alias"])).resolve(strict=False)
            if (root_p / ".git").exists():
                diff_info = await asyncio.to_thread(_inspect_git_diff_sync, root_p, None)
                diff_text = str(diff_info.get("diff") or "")
        return JSONResponse(
            {
                "ok": True,
                "run_id": rid,
                "status": row.get("status"),
                "changed_files": row.get("changed_files") or [],
                "diff": diff_text,
            }
        )

    async def api_rsi_run_diff(request: Request) -> JSONResponse:
        try:
            rid = int(request.path_params.get("run_id", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid RSI run ID"}, status_code=400)
        rsi_orch = wctx.rsi_orchestrator
        deployer = getattr(rsi_orch, "deployer", None) if rsi_orch is not None else None
        if deployer is not None and hasattr(deployer, "read_run_diff"):
            try:
                sig = inspect.signature(deployer.read_run_diff)
                kw: dict[str, Any] = {}
                if "record_review" in sig.parameters:
                    kw["record_review"] = True
                if "trigger_source" in sig.parameters:
                    kw["trigger_source"] = "user_chat"
                res = await deployer.read_run_diff(rid, **kw)
                if isinstance(res, Mapping):
                    return JSONResponse({"ok": True, "run_id": rid, **dict(res)})
                return JSONResponse({"ok": True, "run_id": rid, "diff": str(res or "")})
            except Exception as exc:
                logger.debug("deployer.read_run_diff(%s) fallback: %s", rid, exc)

        row = (
            await asyncio.to_thread(wctx.memory.get_rsi_run, rid)
            if (wctx.memory and hasattr(wctx.memory, "get_rsi_run"))
            else None
        )
        if row is None:
            return JSONResponse({"ok": False, "error": f"Unknown RSI run: {rid}"}, status_code=404)
        return JSONResponse(
            {
                "ok": True,
                "run_id": rid,
                "status": row.get("status"),
                "diff_stat": row.get("diff_stat") or "",
                "diff": str(row.get("diff") or row.get("diff_stat") or ""),
                "transcript": row.get("transcript") or [],
            }
        )

    async def api_rsi_run_merge(request: Request) -> JSONResponse:
        try:
            rid = int(request.path_params.get("run_id", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid RSI run ID"}, status_code=400)
        rsi_orch = wctx.rsi_orchestrator
        deployer = getattr(rsi_orch, "deployer", None) if rsi_orch is not None else None
        if deployer is None or not hasattr(deployer, "merge_and_activate"):
            return JSONResponse({"ok": False, "error": "RSI deployer unavailable"}, status_code=503)
        try:
            if hasattr(deployer, "read_run_diff"):
                sig = inspect.signature(deployer.read_run_diff)
                kw: dict[str, Any] = {}
                if "record_review" in sig.parameters:
                    kw["record_review"] = True
                if "trigger_source" in sig.parameters:
                    kw["trigger_source"] = "user_chat"
                await deployer.read_run_diff(rid, **kw)
            res = await deployer.merge_and_activate(rid)
            return JSONResponse({"ok": True, "run_id": rid, **(dict(res) if isinstance(res, Mapping) else {})})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)

    async def api_rsi_run_reject(request: Request) -> JSONResponse:
        try:
            rid = int(request.path_params.get("run_id", ""))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid RSI run ID"}, status_code=400)
        body = await _json_body(request)
        reason = str(body.get("reason") or "Rejected from Workbench").strip()
        rsi_orch = wctx.rsi_orchestrator
        deployer = getattr(rsi_orch, "deployer", None) if rsi_orch is not None else None
        if deployer is not None and hasattr(deployer, "reject_run"):
            try:
                res = await deployer.reject_run(rid, reason=reason)
                return JSONResponse({"ok": True, "run_id": rid, **(dict(res) if isinstance(res, Mapping) else {})})
            except Exception as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        if wctx.memory and hasattr(wctx.memory, "update_rsi_run"):
            updated = await asyncio.to_thread(wctx.memory.update_rsi_run, rid, status="rejected", error=reason)
            if updated is not None:
                return JSONResponse({"ok": True, "run_id": rid, "status": "rejected"})
        return JSONResponse({"ok": False, "error": f"Unknown RSI run: {rid}"}, status_code=404)

    async def api_shell_logs(request: Request) -> JSONResponse:
        from core.tools.shell_tools import get_background_process_manager

        task_id = str(request.path_params.get("task_id") or "").strip()
        logs = get_background_process_manager().get_logs(task_id, max_bytes=65536)
        if logs is None:
            return JSONResponse({"ok": False, "error": f"Unknown shell job: {task_id}"}, status_code=404)
        return JSONResponse({"ok": True, **logs})

    async def api_cancel_run(request: Request) -> JSONResponse:
        from core.tools.shell_tools import get_background_process_manager

        rid = str(request.path_params.get("run_id") or "").strip()
        sub_mgr = wctx.subagent_manager or (getattr(wctx.state, "subagent_manager", None) if wctx.state else None)

        if rid.startswith("sub_"):
            if not sub_mgr or not hasattr(sub_mgr, "get_run"):
                return JSONResponse({"ok": False, "error": f"Unknown run: {rid}"}, status_code=404)
            run = sub_mgr.get_run(rid)
            if run is None:
                return JSONResponse({"ok": False, "error": f"Unknown run: {rid}"}, status_code=404)
            if str(run.get("status", "")).lower() != "running":
                return JSONResponse(
                    {"ok": False, "run_id": rid, "status": run.get("status"), "error": "Subagent already finished"},
                    status_code=409,
                )
            ok = bool(sub_mgr.cancel(rid))
            return JSONResponse({"ok": ok, "run_id": rid, "cancelled": ok, "status": "cancelled"})

        if rid.startswith("proj:") or rid.isdigit():
            raw_num = rid[5:] if rid.startswith("proj:") else rid
            if not raw_num.isdigit():
                return JSONResponse({"ok": False, "error": f"Invalid project run id: {rid}"}, status_code=404)
            proj_rid = int(raw_num)
            row = (
                await asyncio.to_thread(wctx.memory.get_project_run, proj_rid)
                if (wctx.memory and hasattr(wctx.memory, "get_project_run"))
                else None
            )
            if row is None and not (
                wctx.project_orchestrator and proj_rid in wctx.project_orchestrator.active_run_ids()
            ):
                return JSONResponse({"ok": False, "error": f"Unknown project run: {rid}"}, status_code=404)
            if row is not None and str(row.get("status", "")).lower() in _TERMINAL_PROJECT_STATUSES:
                return JSONResponse(
                    {"ok": False, "run_id": rid, "status": row.get("status"), "error": "Project run already finished"},
                    status_code=409,
                )
            if wctx.project_orchestrator is None:
                return JSONResponse({"ok": False, "error": "Project orchestrator unavailable"}, status_code=503)
            cancelled = bool(await wctx.project_orchestrator.cancel_run(proj_rid, reason="workbench_cancel"))
            if not cancelled:
                return JSONResponse(
                    {"ok": False, "run_id": rid, "status": row.get("status") if row else "finished", "error": "Project run already finished"},
                    status_code=409,
                )
            return JSONResponse({"ok": True, "run_id": rid, "cancelled": True, "status": "cancelled"})

        if rid.startswith("shell:"):
            task_id = rid[6:].strip()
            mgr = get_background_process_manager()
            entry = mgr.get(task_id) if task_id else None
            if entry is None:
                return JSONResponse({"ok": False, "error": f"Unknown shell job: {rid}"}, status_code=404)
            if entry.proc.returncode is not None:
                return JSONResponse(
                    {"ok": False, "run_id": rid, "status": entry.status_str(), "error": "Shell job already finished"},
                    status_code=409,
                )
            ok, msg_kill = await mgr.kill(task_id)
            if not ok:
                return JSONResponse(
                    {"ok": False, "run_id": rid, "status": entry.status_str(), "error": msg_kill or "Shell job already finished"},
                    status_code=409,
                )
            return JSONResponse({"ok": True, "run_id": rid, "cancelled": True, "status": "killed"})

        if rid.startswith("job:"):
            raw_jid = rid[4:].strip()
            if not raw_jid.isdigit() or not wctx.memory or not hasattr(wctx.memory, "get_job"):
                return JSONResponse({"ok": False, "error": f"Unknown worker job: {rid}"}, status_code=404)
            jid = int(raw_jid)
            job = await asyncio.to_thread(wctx.memory.get_job, jid)
            if job is None:
                return JSONResponse({"ok": False, "error": f"Unknown worker job: {rid}"}, status_code=404)
            if str(job.get("status", "")).lower() not in _ACTIVE_WORKER_STATUSES:
                return JSONResponse(
                    {"ok": False, "run_id": rid, "status": job.get("status"), "error": "Worker job already finished"},
                    status_code=409,
                )
            if wctx.worker is not None and hasattr(wctx.worker, "cancel_active_job"):
                wctx.worker.cancel_active_job(jid)
            cancelled = await asyncio.to_thread(wctx.memory.cancel_job, jid)
            if not cancelled:
                job_after = await asyncio.to_thread(wctx.memory.get_job, jid)
                if job_after is not None and str(job_after.get("status", "")).lower() == "cancelled":
                    cancelled = True
                else:
                    return JSONResponse(
                        {
                            "ok": False,
                            "run_id": rid,
                            "status": job_after.get("status") if job_after else "finished",
                            "error": "Worker job already finished",
                        },
                        status_code=409,
                    )
            if str(job.get("status", "")).lower() == "queued" and wctx.bus is not None:
                p_j = job.get("payload") if isinstance(job.get("payload"), Mapping) else {}
                wctx.bus.emit_nowait(
                    Event(
                        topic="worker.job.finished",
                        payload={
                            "job_id": jid,
                            "job_type": str(job.get("job_type") or ""),
                            "title": str(
                                p_j.get("title") or p_j.get("name") or p_j.get("prompt") or job.get("job_type") or ""
                            )[:120],
                            "status": "cancelled",
                            "error": "Cancelled by user",
                            "thread_id": str(p_j.get("thread_id") or "default"),
                        },
                        source="web_server",
                        priority=Priority.NORMAL,
                    )
                )
            return JSONResponse({"ok": True, "run_id": rid, "cancelled": True, "status": "cancelled"})

        if rid.startswith("rsi:"):
            raw_rsi = rid[4:].strip()
            if not raw_rsi.isdigit() or not wctx.memory or not hasattr(wctx.memory, "get_rsi_run"):
                return JSONResponse({"ok": False, "error": f"Unknown RSI run: {rid}"}, status_code=404)
            rsi_id = int(raw_rsi)
            row = await asyncio.to_thread(wctx.memory.get_rsi_run, rsi_id)
            if row is None:
                return JSONResponse({"ok": False, "error": f"Unknown RSI run: {rid}"}, status_code=404)
            if str(row.get("status", "")).lower() not in _ACTIVE_RSI_STATUSES:
                return JSONResponse(
                    {"ok": False, "run_id": rid, "status": row.get("status"), "error": "RSI run already finished"},
                    status_code=409,
                )
            cancelled = False
            if wctx.rsi_orchestrator is not None and hasattr(wctx.rsi_orchestrator, "cancel_active_run"):
                cancelled = bool(await wctx.rsi_orchestrator.cancel_active_run(rsi_id))
            if not cancelled:
                updated = await asyncio.to_thread(
                    wctx.memory.update_rsi_run,
                    rsi_id,
                    status="cancelled",
                    error="Cancelled by user",
                )
                cancelled = updated is not None
                if cancelled and wctx.bus is not None:
                    wctx.bus.emit_nowait(
                        Event(
                            topic="rsi.run.finished",
                            payload={
                                "run_id": rsi_id,
                                "slug": str(row.get("slug") or ""),
                                "status": "cancelled",
                                "summary": "Cancelled by user",
                                "thread_id": "default",
                            },
                            source="web_server",
                            priority=Priority.NORMAL,
                        )
                    )
            return JSONResponse({"ok": bool(cancelled), "run_id": rid, "cancelled": bool(cancelled), "status": "cancelled"})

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
        q = str(request.query_params.get("q") or "").strip()
        base = Path(os.path.expandvars(os.path.expanduser(base_raw))).resolve(strict=False)
        items = await asyncio.to_thread(_list_workspace_files_sync, base, q, 50)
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

    async def api_git_status(request: Request) -> JSONResponse:
        ws_param = str(request.query_params.get("workspace") or "").strip() or None
        try:
            repo_root, target_br, is_ext = await asyncio.to_thread(
                _resolve_git_repo_and_target_sync,
                wctx,
                ws_param,
            )
            payload = await asyncio.to_thread(
                _inspect_main_git_status_sync,
                repo_root,
                target_br,
                allow_any_branch=is_ext,
            )
            return JSONResponse(payload)
        except Exception as exc:
            err_msg = sanitize_rsi_text(exc, max_len=400, single_line=True)
            return JSONResponse(
                {
                    "ok": False,
                    "is_git_repo": False,
                    "branch": "",
                    "target_branch": "main",
                    "on_target_branch": False,
                    "has_origin": False,
                    "head_sha": "",
                    "dirty_count": 0,
                    "dirty_files": [],
                    "skipped_sensitive": [],
                    "ahead_count": 0,
                    "behind_count": 0,
                    "can_push": False,
                    "error": err_msg,
                },
                status_code=200,
            )

    async def api_git_diff(request: Request) -> JSONResponse:
        ws_param = str(request.query_params.get("workspace") or "").strip() or None
        file_param = str(request.query_params.get("file") or "").strip() or None
        try:
            repo_root, _, _ = await asyncio.to_thread(
                _resolve_git_repo_and_target_sync,
                wctx,
                ws_param,
            )
            payload = await asyncio.to_thread(_inspect_git_diff_sync, repo_root, file_param)
            return JSONResponse(payload, status_code=200 if payload.get("ok") else 400)
        except Exception as exc:
            err_msg = sanitize_rsi_text(exc, max_len=400, single_line=True)
            return JSONResponse({"ok": False, "diff": "", "error": err_msg}, status_code=200)

    async def api_git_push(request: Request) -> JSONResponse:
        if git_push_lock.locked():
            return JSONResponse(
                {"ok": False, "error": "A git push is already in progress."},
                status_code=409,
            )
        body = await _json_body(request)
        ws_param = str(body.get("workspace") or "").strip() or None
        custom_msg = str(body.get("message") or "").strip() or None
        sel_files = [str(f) for f in body["files"]] if isinstance(body.get("files"), list) else None

        rsi_orch = wctx.rsi_orchestrator
        mq = (
            (getattr(rsi_orch, "merge_queue", None) or getattr(rsi_orch, "_merge_queue", None))
            if rsi_orch is not None
            else None
        )
        merging_id = (
            getattr(mq, "merging_run_id", None)
            if getattr(mq, "merging_run_id", None) is not None
            else getattr(mq, "_merging_run_id", None)
        ) if mq is not None else None
        if merging_id is not None and not ws_param:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"RSI merge queue is currently merging run #{merging_id}. Wait for merge to finish.",
                },
                status_code=409,
            )

        async with git_push_lock:
            try:
                repo_root, target_br, is_ext = await asyncio.to_thread(
                    _resolve_git_repo_and_target_sync,
                    wctx,
                    ws_param,
                )
                if merging_id is not None and not is_ext:
                    return JSONResponse(
                        {
                            "ok": False,
                            "error": f"RSI merge queue is currently merging run #{merging_id}. Wait for merge to finish.",
                        },
                        status_code=409,
                    )
                status_code, payload = await asyncio.to_thread(
                    _commit_and_push_main_sync,
                    repo_root,
                    target_br,
                    custom_msg,
                    allow_any_branch=is_ext,
                    selected_files=sel_files,
                )
            except Exception as exc:
                return JSONResponse(
                    {"ok": False, "error": sanitize_rsi_text(exc, max_len=400, single_line=True)},
                    status_code=500,
                )

            if (
                status_code == 200
                and payload.get("pushed")
                and wctx.memory is not None
                and hasattr(wctx.memory, "log_activity")
            ):
                try:
                    await asyncio.to_thread(
                        wctx.memory.log_activity,
                        "git_push_main",
                        str(payload.get("message") or "Pushed branch to origin"),
                    )
                except Exception:
                    logger.debug("Failed to log git_push_main activity", exc_info=True)

            return JSONResponse(payload, status_code=status_code)

    async def api_workspace_tree(request: Request) -> JSONResponse:
        raw_ws = str(request.query_params.get("workspace") or "").strip() or None
        raw_sub = str(request.query_params.get("path") or "").strip()
        depth = _safe_int_param(request.query_params.get("depth"), default=2, min_value=1, max_value=4)
        ws_root = _resolve_workspace_root(wctx, raw_ws)
        if raw_sub:
            resolved = _resolve_workspace_file_path(ws_root, raw_sub)
            if resolved is None:
                return JSONResponse(
                    {"ok": False, "error": "Invalid path or path outside active workspace"},
                    status_code=400,
                )
            base_dir, rel_base = resolved
        else:
            base_dir, rel_base = ws_root, ""

        if not base_dir.exists() or not base_dir.is_dir():
            return JSONResponse(
                {"ok": False, "error": "Directory not found"},
                status_code=404,
            )

        def _scan_dir(cur: Path, cur_depth: int, budget: list[int]) -> list[dict[str, Any]]:
            if cur_depth <= 0 or budget[0] <= 0:
                return []
            try:
                raw_entries = list(os.scandir(cur))
            except OSError:
                return []

            dirs: list[os.DirEntry[str]] = []
            files: list[os.DirEntry[str]] = []
            for ent in raw_entries:
                name = ent.name
                if not name:
                    continue
                try:
                    is_dir = ent.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if name in _TREE_SKIP_DIRS:
                        continue
                    dirs.append(ent)
                else:
                    files.append(ent)

            dirs.sort(key=lambda e: e.name.lower())
            files.sort(key=lambda e: e.name.lower())
            out: list[dict[str, Any]] = []
            for ent in dirs + files:
                if budget[0] <= 0:
                    break
                budget[0] -= 1
                p = Path(ent.path)
                try:
                    rel_p = p.relative_to(ws_root).as_posix()
                except ValueError:
                    continue
                is_dir = ent.is_dir(follow_symlinks=False)
                size = 0
                if not is_dir:
                    try:
                        size = int(ent.stat(follow_symlinks=False).st_size)
                    except OSError:
                        size = 0
                node: dict[str, Any] = {
                    "name": ent.name,
                    "path": rel_p,
                    "is_dir": is_dir,
                    "size": size,
                }
                if is_dir and cur_depth > 1:
                    node["children"] = _scan_dir(p, cur_depth - 1, budget)
                out.append(node)
            return out

        entries = await asyncio.to_thread(_scan_dir, base_dir, depth, [1200])
        return JSONResponse(
            {
                "ok": True,
                "root": str(ws_root),
                "path": rel_base,
                "entries": entries,
            }
        )

    async def api_workspace_create(request: Request) -> JSONResponse:
        body = await _json_body(request)
        raw_path = str(body.get("path") or "").strip()
        raw_ws = str(body.get("workspace") or "").strip() or None
        is_dir = bool(body.get("is_dir", False))
        content = str(body.get("content") or "")
        if not raw_path:
            return JSONResponse({"ok": False, "error": "Missing path"}, status_code=400)
        ws_root = _resolve_workspace_root(wctx, raw_ws)
        resolved = _resolve_workspace_file_path(ws_root, raw_path)
        if resolved is None:
            return JSONResponse(
                {"ok": False, "error": "Invalid path or path outside active workspace"},
                status_code=400,
            )
        target, rel_posix = resolved
        if target.exists():
            return JSONResponse({"ok": False, "error": f"Path already exists: {rel_posix}"}, status_code=409)

        def _create_sync() -> None:
            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

        try:
            await asyncio.to_thread(_create_sync)
            return JSONResponse(
                {
                    "ok": True,
                    "workspace": str(ws_root),
                    "path": str(target),
                    "rel_path": rel_posix,
                    "is_dir": is_dir,
                }
            )
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_terminal_exec(request: Request) -> JSONResponse:
        body = await _json_body(request)
        cmd = str(body.get("command") or "").strip()
        if not cmd:
            return JSONResponse({"ok": False, "error": "Missing command"}, status_code=400)
        raw_ws = str(body.get("workspace") or "").strip() or None
        ws_root = _resolve_workspace_root(wctx, raw_ws)
        try:
            timeout_s = _parse_strict_float(
                body.get("timeout"),
                field="timeout",
                default=30.0,
                min_value=1.0,
                max_value=120.0,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _run_sync() -> dict[str, Any]:
            if sys.platform == "win32":
                shell_bin = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
                args = [shell_bin, "-NoLogo", "-NoProfile", "-Command", cmd]
            else:
                args = ["/bin/bash", "-lc", cmd]
            cp = subprocess.run(
                args,
                cwd=str(ws_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                **hidden_window_creationflags(),
            )
            return {
                "ok": cp.returncode == 0,
                "returncode": int(cp.returncode),
                "stdout": cp.stdout or "",
                "stderr": cp.stderr or "",
                "cwd": str(ws_root),
            }

        try:
            res = await asyncio.to_thread(_run_sync)
            return JSONResponse(res)
        except subprocess.TimeoutExpired:
            return JSONResponse({"ok": False, "error": f"Command timed out after {timeout_s:.0f}s"}, status_code=408)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def ws_terminal(websocket: WebSocket) -> None:
        await websocket.accept()
        raw_ws = str(websocket.query_params.get("workspace") or "").strip() or None
        pref_shell = str(websocket.query_params.get("shell") or "").strip().lower()
        ws_root = _resolve_workspace_root(wctx, raw_ws)

        if sys.platform == "win32":
            if pref_shell == "cmd":
                shell_name = "cmd"
                shell_argv = ["cmd.exe", "/Q"]
            else:
                pwsh_bin = shutil.which("pwsh") if pref_shell == "pwsh" else None
                ps_bin = pwsh_bin or shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
                shell_name = Path(ps_bin).stem.lower()
                shell_argv = [ps_bin, "-NoLogo", "-NoProfile", "-NoExit", "-Command", "-"]
        else:
            shell_name = "bash"
            shell_argv = ["/bin/bash"]

        try:
            proc = await asyncio.create_subprocess_exec(
                *shell_argv,
                cwd=str(ws_root),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **hidden_window_creationflags(),
            )
        except Exception as exc:
            await websocket.send_json({"type": "output", "data": f"Failed to spawn shell: {exc}\r\n"})
            await websocket.send_json({"type": "exit", "code": -1})
            await websocket.close()
            return

        await websocket.send_json({"type": "ready", "cwd": str(ws_root), "shell": shell_name})

        async def _pump_stdout() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    chunk = await proc.stdout.read(4096)
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", errors="replace")
                    await websocket.send_json({"type": "output", "data": text})
            except Exception:
                pass
            finally:
                rc = await proc.wait()
                try:
                    await websocket.send_json({"type": "exit", "code": int(rc)})
                except Exception:
                    pass

        pump_task = asyncio.create_task(_pump_stdout(), name="kiri_terminal_pump")
        try:
            while True:
                raw_msg = await websocket.receive_text()
                try:
                    msg = json.loads(raw_msg)
                except json.JSONDecodeError:
                    msg = {"type": "input", "data": raw_msg}
                if not isinstance(msg, Mapping):
                    continue
                mtype = str(msg.get("type") or "").lower()
                if mtype == "input":
                    data = str(msg.get("data") or "")
                    if proc.stdin is not None and not proc.stdin.is_closing():
                        proc.stdin.write(data.encode("utf-8"))
                        await proc.stdin.drain()
                elif mtype == "cwd":
                    next_path = str(msg.get("path") or "").strip()
                    cand = Path(os.path.expandvars(os.path.expanduser(next_path))).resolve(strict=False)
                    if next_path and cand.is_dir() and proc.stdin is not None and not proc.stdin.is_closing():
                        if shell_name == "cmd":
                            cd_cmd = f'cd /d "{cand}"\r\n'
                        elif sys.platform == "win32":
                            escaped = str(cand).replace("'", "''")
                            cd_cmd = f"Set-Location -LiteralPath '{escaped}'\r\n"
                        else:
                            escaped = str(cand).replace("'", "'\"'\"'")
                            cd_cmd = f"cd '{escaped}'\n"
                        proc.stdin.write(cd_cmd.encode("utf-8"))
                        await proc.stdin.drain()
                        await websocket.send_json({"type": "cwd", "cwd": str(cand)})
                elif mtype == "resize":
                    continue
                elif mtype == "kill":
                    if proc.returncode is None:
                        proc.terminate()
                    break
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.debug("Terminal websocket closed with error", exc_info=True)
        finally:
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if not pump_task.done():
                pump_task.cancel()
                try:
                    await pump_task
                except BaseException:
                    pass

    async def ws_avatar_proxy(websocket: WebSocket) -> None:
        target_url = str(wctx.ws_url or "ws://127.0.0.1:8765").strip()
        await websocket.accept()
        try:
            from websockets.asyncio.client import connect as ws_connect
        except Exception:
            await websocket.close(code=1011)
            return

        try:
            async with ws_connect(
                target_url,
                open_timeout=5.0,
                max_size=16 * 1024 * 1024,
                ping_interval=20.0,
                ping_timeout=20.0,
            ) as upstream:
                async def _client_to_upstream() -> None:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        text_data = msg.get("text")
                        bytes_data = msg.get("bytes")
                        if text_data is not None:
                            await upstream.send(text_data)
                        elif bytes_data is not None:
                            await upstream.send(bytes_data)

                async def _upstream_to_client() -> None:
                    async for frame in upstream:
                        if isinstance(frame, bytes):
                            await websocket.send_bytes(frame)
                        else:
                            await websocket.send_text(str(frame))

                t_in = asyncio.create_task(_client_to_upstream())
                t_out = asyncio.create_task(_upstream_to_client())
                done, pending = await asyncio.wait(
                    {t_in, t_out},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*done, *pending, return_exceptions=True)
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.debug("Avatar WebSocket proxy closed", exc_info=True)
        finally:
            try:
                await websocket.close()
            except Exception:
                pass

    async def ws_v6_events(websocket: WebSocket) -> None:
        await websocket.accept()
        topics = (
            "indexer.progress",
            "team.run.started",
            "team.member.update",
            "team.board.post",
            "team.run.finished",
            "workflow.run.progress",
            "workflow.run.finished",
            "research.progress",
            "computer_use.step",
            "mission.run.started",
            "mission.finding",
            "mission.run.finished",
            "forge.tool.updated",
            "council.progress",
            "council.finished",
            "experience.updated",
            "experience.fix.recorded",
            "experience.playbook.recorded",
            "experience.graph.updated",
            "checkpoint.created",
            "checkpoint.restored",
            "recall.snapshot.recorded",
            "miniapp.published",
            "planner.plan.updated",
            "telemetry.turn.recorded",
            "remote.notification.sent",
            "celestia.tree.update",
            "celestia.tree.branch_done",
            "celestia.tree.finished",
            "arena.round.update",
            "arena.role.done",
            "arena.finished",
            "foresight.predictions.updated",
            "evolver.domain.evolved",
            "immune.heartbeat",
            "immune.healed",
            "ouroboros.cycle.progress",
            "ouroboros.cycle.finished",
            "governor.mode.changed",
            "sentinel.run.finished",
            "celestia.shade.*",
            "celestia.edict.*",
            "celestia.meeting.*",
            "celestia.parliament.*",
            "celestia.economy.*",
            "celestia.autonomy.*",
            "celestia.oversight.*",
            "celestia.blackboard.*",
            "celestia.stream.*",
            "celestia.job.*",
            "token_optimizer.*",
            "steward.*",
            "user_twin.*",
            "self_rag.*",
            "rag.*",
        )
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1024)
        unsubs: list[Any] = []
        bus = wctx.bus
        if bus is not None and hasattr(bus, "subscribe"):
            def _is_delta_topic(tp: str) -> bool:
                return tp.endswith((".delta", ".thinking", ".turn_delta"))

            def _on_evt(evt: Any) -> None:
                topic_str = str(getattr(evt, "topic", "") or "")
                raw_payload = getattr(evt, "payload", {}) or {}
                safe_payload = (
                    _sanitize_activity_details(raw_payload)
                    if topic_str.startswith(("self_rag.", "rag."))
                    else _to_jsonable(raw_payload)
                )
                item = {
                    "type": topic_str,
                    "payload": safe_payload,
                }
                try:
                    queue.put_nowait(item)
                except asyncio.QueueFull:
                    if _is_delta_topic(topic_str):
                        return
                    try:
                        raw_dq = getattr(queue, "_queue", None)
                        dropped = False
                        if raw_dq is not None:
                            for idx, queued in enumerate(raw_dq):
                                if _is_delta_topic(str(queued.get("type") or "")):
                                    del raw_dq[idx]
                                    dropped = True
                                    break
                        if not dropped:
                            queue.get_nowait()
                        queue.put_nowait(item)
                    except Exception:
                        pass

            for topic in topics:
                try:
                    u = bus.subscribe(topic, _on_evt)
                    if callable(u):
                        unsubs.append(u)
                except Exception:
                    pass

        async def _sender() -> None:
            while True:
                item = await queue.get()
                await websocket.send_json(item)

        send_task = asyncio.create_task(_sender(), name="kiri_v6_events_ws")
        try:
            await websocket.send_json({"type": "hello", "topics": list(topics)})
            while True:
                raw_msg = await websocket.receive_text()
                txt = str(raw_msg or "").strip()
                if txt == "ping":
                    await websocket.send_json({"type": "pong", "ts": time.time()})
                elif txt.startswith("{"):
                    try:
                        parsed = json.loads(txt)
                        if isinstance(parsed, dict) and parsed.get("type") == "ping":
                            await websocket.send_json({"type": "pong", "ts": time.time()})
                    except Exception:
                        pass
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            send_task.cancel()
            for u in unsubs:
                try:
                    u()
                except Exception:
                    pass

    # --- v6 Knowledge RAG Endpoints ---
    async def api_knowledge_status(_request: Request) -> JSONResponse:
        idx = _resolve_indexer(wctx)
        if idx is None:
            return JSONResponse(
                {
                    "ok": True,
                    "available": False,
                    "status": {"files": 0, "chunks": 0, "folders": [], "indexing": False},
                }
            )
        try:
            st = await asyncio.to_thread(idx.get_status) if hasattr(idx, "get_status") else {}
            folders = await asyncio.to_thread(idx.list_folders) if hasattr(idx, "list_folders") else []
            st_dict = _to_jsonable(st) if isinstance(st, Mapping) else {}
            if isinstance(st_dict, dict) and "folders" not in st_dict:
                st_dict["folders"] = _to_jsonable(folders)
            return JSONResponse({"ok": True, "available": True, "status": st_dict, "folders": _to_jsonable(folders)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_knowledge_index(request: Request) -> JSONResponse:
        idx = _resolve_indexer(wctx)
        if idx is None:
            return JSONResponse({"ok": False, "error": "KnowledgeIndexer unavailable"}, status_code=503)
        body = await _json_body(request)
        raw_ws = str(body.get("workspace") or body.get("path") or "").strip() or None
        kind = str(body.get("kind") or "workspace").strip() or "workspace"
        ws_root = _resolve_workspace_root(wctx, raw_ws)
        try:
            if hasattr(idx, "index_root_async"):
                sig = inspect.signature(idx.index_root_async)
                kw: dict[str, Any] = {}
                if "kind" in sig.parameters:
                    kw["kind"] = kind
                if "bus" in sig.parameters:
                    kw["bus"] = wctx.bus
                stats = await idx.index_root_async(ws_root, **kw)
            else:
                sig = inspect.signature(idx.index_root)
                kw = {}
                if "kind" in sig.parameters:
                    kw["kind"] = kind
                if "bus" in sig.parameters:
                    kw["bus"] = wctx.bus
                stats = await asyncio.to_thread(idx.index_root, ws_root, **kw)
            status_after = await asyncio.to_thread(idx.get_status) if hasattr(idx, "get_status") else {}
            return JSONResponse(
                {
                    "ok": True,
                    "workspace": str(ws_root),
                    "stats": _to_jsonable(stats),
                    "status": _to_jsonable(status_after),
                }
            )
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_knowledge_search(request: Request) -> JSONResponse:
        idx = _resolve_indexer(wctx)
        if idx is None:
            return JSONResponse({"ok": False, "error": "KnowledgeIndexer unavailable"}, status_code=503)
        body = await _json_body(request)
        query = str(body.get("query") or "").strip()
        if not query:
            return JSONResponse({"ok": True, "results": []})
        scope = str(body.get("scope") or "all").strip() or "all"
        raw_ws = str(body.get("workspace") or "").strip() or None
        try:
            top_k = _parse_strict_int(body.get("top_k"), field="top_k", default=10, min_value=1, max_value=30)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        ws_path = str(_resolve_workspace_root(wctx, raw_ws)) if raw_ws else None
        try:
            sig = inspect.signature(idx.search)
            kw: dict[str, Any] = {}
            if "scope" in sig.parameters:
                kw["scope"] = scope
            if "workspace_path" in sig.parameters:
                kw["workspace_path"] = ws_path
            if "top_k" in sig.parameters:
                kw["top_k"] = top_k
            results = await asyncio.to_thread(idx.search, query, **kw)
            if wctx.bus is not None and hasattr(wctx.bus, "emit_nowait"):
                try:
                    wctx.bus.emit_nowait(
                        Event(
                            topic="self_rag.retrieval",
                            payload={
                                "query": query,
                                "scope": scope,
                                "hit_count": len(results or []),
                                "chunks": _to_jsonable((results or [])[:6]),
                            },
                            source="indexer",
                            priority=Priority.LOW,
                        )
                    )
                except Exception:
                    pass
            return JSONResponse({"ok": True, "query": query, "results": _to_jsonable(results)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_knowledge_folders(request: Request) -> JSONResponse:
        idx = _resolve_indexer(wctx)
        if idx is None:
            if request.method == "GET":
                return JSONResponse({"ok": True, "folders": []})
            return JSONResponse({"ok": False, "error": "KnowledgeIndexer unavailable"}, status_code=503)
        if request.method == "GET":
            folders = await asyncio.to_thread(idx.list_folders) if hasattr(idx, "list_folders") else []
            return JSONResponse({"ok": True, "folders": _to_jsonable(folders)})
        body = await _json_body(request)
        folder_path = str(body.get("path") or "").strip()
        label = str(body.get("label") or "").strip()
        kind = str(body.get("kind") or "docs").strip() or "docs"
        if not folder_path:
            return JSONResponse({"ok": False, "error": "Missing folder path"}, status_code=400)
        cand = Path(os.path.expandvars(os.path.expanduser(folder_path))).resolve(strict=False)
        if not cand.is_dir():
            return JSONResponse({"ok": False, "error": f"Folder not found: {cand}"}, status_code=400)
        try:
            added = await asyncio.to_thread(idx.add_folder, str(cand), label=label or cand.name, kind=kind)
            if body.get("index_now", True):
                if hasattr(idx, "index_root_async"):
                    await idx.index_root_async(cand, kind=kind, bus=wctx.bus)
                elif hasattr(idx, "index_root"):
                    await asyncio.to_thread(idx.index_root, cand, kind=kind, bus=wctx.bus)
            folders = await asyncio.to_thread(idx.list_folders)
            return JSONResponse({"ok": True, "folder": _to_jsonable(added), "folders": _to_jsonable(folders)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_knowledge_folder_delete(request: Request) -> JSONResponse:
        idx = _resolve_indexer(wctx)
        if idx is None:
            return JSONResponse({"ok": False, "error": "KnowledgeIndexer unavailable"}, status_code=503)
        fid_raw = str(request.path_params.get("folder_id") or "").strip()
        fid: Any = int(fid_raw) if fid_raw.isdigit() else fid_raw
        try:
            removed = await asyncio.to_thread(idx.remove_folder, fid)
            folders = await asyncio.to_thread(idx.list_folders) if hasattr(idx, "list_folders") else []
            return JSONResponse({"ok": bool(removed), "folders": _to_jsonable(folders)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    # --- v6 Multi-Agent Team Coordinator Endpoints ---
    async def api_teams_list(_request: Request) -> JSONResponse:
        coord = _resolve_team_coordinator(wctx)
        if coord is None:
            return JSONResponse({"ok": True, "available": False, "runs": [], "presets": {}})
        try:
            runs = coord.list_runs(limit=30) if hasattr(coord, "list_runs") else []
            presets: Any = {}
            try:
                from core.team import TEAM_ROLE_PRESETS

                presets = _to_jsonable(TEAM_ROLE_PRESETS)
            except Exception:
                presets = {}
            return JSONResponse({"ok": True, "available": True, "runs": _to_jsonable(runs), "presets": presets})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_teams_run(request: Request) -> JSONResponse:
        coord = _resolve_team_coordinator(wctx)
        if coord is None:
            return JSONResponse({"ok": False, "error": "TeamCoordinator unavailable"}, status_code=503)
        body = await _json_body(request)
        goal = str(body.get("goal") or "").strip()
        if not goal:
            return JSONResponse({"ok": False, "error": "Missing team goal"}, status_code=400)
        mode = str(body.get("mode") or "parallel_swarm").strip()
        roles = body.get("roles") if isinstance(body.get("roles"), list) else None
        raw_ws = str(body.get("workspace") or body.get("workspace_path") or "").strip() or None
        ws_root = str(_resolve_workspace_root(wctx, raw_ws))
        tid = str(body.get("thread_id") or (getattr(wctx.state, "active_thread_id", "default") if wctx.state else "default"))
        wait = bool(body.get("wait", False))
        try:
            res = coord.start_team(
                goal,
                mode=mode,
                roles=roles,
                workspace_path=ws_root,
                thread_id=tid,
                wait=wait,
            )
            if inspect.isawaitable(res):
                res = await res
            return JSONResponse({"ok": True, "run": _to_jsonable(res)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_team_detail(request: Request) -> JSONResponse:
        coord = _resolve_team_coordinator(wctx)
        if coord is None:
            return JSONResponse({"ok": False, "error": "TeamCoordinator unavailable"}, status_code=503)
        run_id = str(request.path_params.get("run_id") or "").strip()
        run = coord.get_run(run_id) if hasattr(coord, "get_run") else None
        if run is None:
            return JSONResponse({"ok": False, "error": f"Team run not found: {run_id}"}, status_code=404)
        board = coord.get_board(run_id) if hasattr(coord, "get_board") else []
        return JSONResponse({"ok": True, "run": _to_jsonable(run), "board": _to_jsonable(board)})

    async def api_team_cancel(request: Request) -> JSONResponse:
        coord = _resolve_team_coordinator(wctx)
        if coord is None:
            return JSONResponse({"ok": False, "error": "TeamCoordinator unavailable"}, status_code=503)
        run_id = str(request.path_params.get("run_id") or "").strip()
        res = coord.cancel_run(run_id)
        if inspect.isawaitable(res):
            res = await res
        return JSONResponse({"ok": bool(res), "run_id": run_id})

    # --- v6 Visual Workflows Endpoints ---
    async def api_workflows(request: Request) -> JSONResponse:
        eng = _resolve_workflow_engine(wctx)
        if eng is None:
            if request.method == "GET":
                return JSONResponse({"ok": True, "available": False, "workflows": [], "runs": []})
            return JSONResponse({"ok": False, "error": "WorkflowEngine unavailable"}, status_code=503)
        if request.method == "GET":
            wfs = eng.list_workflows() if hasattr(eng, "list_workflows") else []
            runs = eng.list_runs(limit=30) if hasattr(eng, "list_runs") else []
            return JSONResponse({"ok": True, "available": True, "workflows": _to_jsonable(wfs), "runs": _to_jsonable(runs)})
        body = await _json_body(request)
        if not str(body.get("name") or "").strip():
            return JSONResponse({"ok": False, "error": "Missing workflow name"}, status_code=400)
        try:
            saved = eng.save_workflow(body)
            return JSONResponse({"ok": True, "workflow": _to_jsonable(saved)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_workflows_runs(_request: Request) -> JSONResponse:
        eng = _resolve_workflow_engine(wctx)
        if eng is None:
            return JSONResponse({"ok": True, "runs": []})
        runs = eng.list_runs(limit=30) if hasattr(eng, "list_runs") else []
        return JSONResponse({"ok": True, "runs": _to_jsonable(runs)})

    async def api_workflow_delete(request: Request) -> JSONResponse:
        eng = _resolve_workflow_engine(wctx)
        if eng is None:
            return JSONResponse({"ok": False, "error": "WorkflowEngine unavailable"}, status_code=503)
        wf_id = str(request.path_params.get("wf_id") or "").strip()
        deleted = eng.delete_workflow(wf_id)
        return JSONResponse({"ok": bool(deleted), "id": wf_id})

    async def api_workflow_run(request: Request) -> JSONResponse:
        eng = _resolve_workflow_engine(wctx)
        if eng is None:
            return JSONResponse({"ok": False, "error": "WorkflowEngine unavailable"}, status_code=503)
        wf_id = str(request.path_params.get("wf_id") or "").strip()
        body = await _json_body(request)
        initial_input = str(body.get("input") or body.get("initial_input") or "")
        raw_ws = str(body.get("workspace") or "").strip() or None
        ws_root = str(_resolve_workspace_root(wctx, raw_ws))
        tid = str(body.get("thread_id") or (getattr(wctx.state, "active_thread_id", "default") if wctx.state else "default"))
        try:
            res = eng.run_workflow(
                wf_id,
                initial_input=initial_input,
                workspace_path=ws_root,
                thread_id=tid,
            )
            if inspect.isawaitable(res):
                res = await res
            return JSONResponse({"ok": True, "run": _to_jsonable(res)})
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Workflow not found: {wf_id}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    # --- v6 Deep Research Endpoint ---
    async def api_research_run(request: Request) -> JSONResponse:
        eng = _resolve_research_engine(wctx)
        if eng is None:
            return JSONResponse({"ok": False, "error": "DeepResearchEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        query = str(body.get("query") or "").strip()
        if not query:
            return JSONResponse({"ok": False, "error": "Missing research query"}, status_code=400)
        depth = str(body.get("depth") or "standard").strip().lower()
        if depth not in ("standard", "deep"):
            depth = "standard"
        try:
            max_sources = _parse_strict_int(
                body.get("max_sources"),
                field="max_sources",
                default=10,
                min_value=2,
                max_value=20,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        tid = str(body.get("thread_id") or (getattr(wctx.state, "active_thread_id", "default") if wctx.state else "default"))

        async def _on_artifact(art: Mapping[str, Any]) -> None:
            if wctx.memory is not None and hasattr(wctx.memory, "add_thread_artifact"):
                try:
                    await asyncio.to_thread(
                        wctx.memory.add_thread_artifact,
                        tid,
                        kind=str(art.get("kind") or "html"),
                        title=str(art.get("title") or f"Research: {query[:48]}"),
                        content=str(art.get("content") or ""),
                        language=str(art.get("language") or "html"),
                        file_path=str(art.get("file_path") or ""),
                    )
                except Exception:
                    pass
            if wctx.bus is not None and hasattr(wctx.bus, "publish"):
                await wctx.bus.publish(
                    Event(
                        topic="chat.artifact",
                        payload={"thread_id": tid, **dict(art)},
                        source="web_server.research",
                        priority=Priority.NORMAL,
                    )
                )

        try:
            sig = inspect.signature(eng.run_research)
            kw: dict[str, Any] = {}
            if "depth" in sig.parameters:
                kw["depth"] = depth
            if "max_sources" in sig.parameters:
                kw["max_sources"] = max_sources
            if "brain" in sig.parameters and wctx.brain is not None:
                kw["brain"] = wctx.brain
            if "bus" in sig.parameters and wctx.bus is not None:
                kw["bus"] = wctx.bus
            if "on_artifact" in sig.parameters:
                kw["on_artifact"] = _on_artifact
            res = await eng.run_research(query, **kw)
            return JSONResponse({"ok": True, "result": _to_jsonable(res)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    # --- v6 Voice Presets Endpoint ---
    async def api_voice_presets(_request: Request) -> JSONResponse:
        presets: dict[str, Any] = dict(_DEFAULT_VOICE_PRESETS)
        try:
            from core import voice as voice_mod

            raw_presets = getattr(voice_mod, "VOICE_PRESETS", None)
            if isinstance(raw_presets, Mapping) and raw_presets:
                presets = {
                    str(k): (
                        {"id": str(k), **dict(v)}
                        if isinstance(v, Mapping)
                        else {"id": str(k), "label": str(v)}
                    )
                    for k, v in raw_presets.items()
                }
        except Exception:
            pass
        return JSONResponse({"ok": True, "presets": list(presets.values()), "presets_map": presets})

    # --- v7 APEX Command Center, Missions, Tool Forge, Experience Graph, Council & Checkpoints ---
    async def api_command_center_overview(_request: Request) -> JSONResponse:
        me = _resolve_mission_engine(wctx)
        tf = _resolve_tool_forge(wctx)
        cm = _resolve_checkpoint_manager(wctx)
        ee = _resolve_experience_engine(wctx)
        idx = _resolve_indexer(wctx)
        tc = _resolve_team_coordinator(wctx)
        we = _resolve_workflow_engine(wctx)

        missions = await asyncio.to_thread(me.list_missions) if (me and hasattr(me, "list_missions")) else []
        findings = await asyncio.to_thread(me.list_findings, None, limit=20) if (me and hasattr(me, "list_findings")) else []
        forged = await asyncio.to_thread(tf.list_tools) if (tf and hasattr(tf, "list_tools")) else []
        ckpts = await asyncio.to_thread(cm.list_checkpoints, None, limit=15) if (cm and hasattr(cm, "list_checkpoints")) else []
        graph_snap = await asyncio.to_thread(ee.get_graph_snapshot, limit_nodes=40) if (ee and hasattr(ee, "get_graph_snapshot")) else {}
        recent_fixes = await asyncio.to_thread(ee.list_fixes, limit=8) if (ee and hasattr(ee, "list_fixes")) else []
        rag_status = _normalize_rag_status(
            await asyncio.to_thread(idx.get_status) if (idx and hasattr(idx, "get_status")) else {"files": 0, "chunks": 0}
        )
        teams = tc.list_runs(limit=15) if (tc and hasattr(tc, "list_runs")) else []
        workflows = we.list_workflows() if (we and hasattr(we, "list_workflows")) else []

        active_teams = [t for t in _to_jsonable(teams) if str(t.get("status", "")).lower() in ("running", "queued")]
        exp_stats = (
            graph_snap.get("stats", {})
            if isinstance(graph_snap, Mapping)
            else {"total_fixes": 0, "total_playbooks": 0, "total_nodes": 0, "total_edges": 0}
        )
        st = wctx.state
        vitals = {
            "mood": str(getattr(st, "mood", "chill") or "chill") if st else "chill",
            "trust_mode": str(getattr(st, "trust_mode", "full_auto") or "full_auto") if st else "full_auto",
            "workspace": str(getattr(st, "active_workspace_path", "") or "") if st else "",
            "cpu_percent": float(getattr(st, "cpu_percent", 0.0) or 0.0) if st else 0.0,
            "ram_percent": float(getattr(st, "ram_percent", 0.0) or 0.0) if st else 0.0,
        }
        return JSONResponse(
            {
                "ok": True,
                "missions": _to_jsonable(missions),
                "findings": _to_jsonable(findings),
                "forged_tools": _to_jsonable(forged),
                "checkpoints": _to_jsonable(ckpts),
                "experience_stats": _to_jsonable(exp_stats),
                "recent_fixes": _to_jsonable(recent_fixes),
                "knowledge_status": _to_jsonable(rag_status),
                "active_teams": active_teams,
                "workflows": _to_jsonable(workflows),
                "vitals": vitals,
            }
        )

    async def _collect_activity_snapshot(*, limit: int = 40, category: str = "all") -> dict[str, Any]:
        eff_cat = str(category or "all").strip().lower() or "all"
        if eff_cat not in ("all", "self_rag", "steward", "memory", "tool"):
            eff_cat = "all"

        def _gather_sync() -> dict[str, Any]:
            by_id: dict[str, dict[str, Any]] = {}

            def _put(item: dict[str, Any]) -> None:
                by_id[str(item["id"])] = item

            st_eng = wctx.steward_engine or (getattr(wctx.state, "steward_engine", None) if wctx.state is not None else None)
            if st_eng is not None and hasattr(st_eng, "get_status"):
                try:
                    st_data = st_eng.get_status() or {}
                    for act in (st_data.get("recent_ledger") or [])[:15]:
                        if isinstance(act, Mapping):
                            _put(format_command_center_activity_event("steward.action.handled", act, ts=act.get("ts"), source="steward", event_id=f"steward:{act.get('id')}"))
                    for prop in (st_data.get("pending_proposals") or [])[:10]:
                        if isinstance(prop, Mapping):
                            _put(format_command_center_activity_event("steward.proposal.created", prop, ts=prop.get("ts"), source="steward", event_id=f"steward:prop:{prop.get('id')}"))
                except Exception:
                    logger.debug("Activity snapshot steward read failed", exc_info=True)

            idx = wctx.indexer or (getattr(wctx.state, "indexer", None) if wctx.state is not None else None)
            rag_status = _normalize_rag_status({"files": 0, "chunks": 0})
            if idx is not None:
                try:
                    if hasattr(idx, "get_status"):
                        rag_status = _normalize_rag_status(idx.get_status())
                    if hasattr(idx, "get_recent_changes"):
                        for ch in idx.get_recent_changes(limit=20) or []:
                            if isinstance(ch, Mapping):
                                _put(format_command_center_activity_event("indexer.progress", ch, ts=ch.get("ts"), source="indexer", event_id=f"rag:chg:{ch.get('seq')}"))
                except Exception:
                    logger.debug("Activity snapshot indexer read failed", exc_info=True)

            mem = wctx.memory
            if mem is not None:
                try:
                    if hasattr(mem, "list_activity_log"):
                        for a in mem.list_activity_log(days=14, limit=20) or []:
                            if isinstance(a, Mapping):
                                _put(format_command_center_activity_event("memory.activity", a, ts=a.get("created_at"), source="memory", event_id=f"mem:act:{a.get('id')}"))
                    if hasattr(mem, "list_active_memories"):
                        for m in mem.list_active_memories(limit=12) or []:
                            if isinstance(m, Mapping):
                                _put(format_command_center_activity_event("memory.written", m, ts=m.get("updated_at") or m.get("created_at"), source="memory", event_id=f"mem:rec:{m.get('id')}"))
                    if hasattr(mem, "list_thread_messages"):
                        active_tid = str(getattr(wctx.state, "active_thread_id", "default") or "default") if wctx.state is not None else "default"
                        for msg in mem.list_thread_messages(active_tid, limit=10) or []:
                            if isinstance(msg, Mapping):
                                m_ts = msg.get("created_at")
                                for tr in msg.get("tool_traces") or []:
                                    if isinstance(tr, Mapping):
                                        _put(format_command_center_activity_event("chat.tool_trace", tr, ts=tr.get("ts") or m_ts, source="brain"))
                except Exception:
                    logger.debug("Activity snapshot memory read failed", exc_info=True)

            tel = wctx.telemetry_engine or (getattr(wctx.state, "telemetry_engine", None) if wctx.state is not None else None)
            if tel is not None and hasattr(tel, "get_analytics"):
                try:
                    analytics = tel.get_analytics(hours=24.0) or {}
                    for turn in (analytics.get("recent_turns") or [])[:10]:
                        if isinstance(turn, Mapping):
                            _put(format_command_center_activity_event("telemetry.turn.recorded", turn, ts=turn.get("ts") or turn.get("created_at"), source="router_intel"))
                except Exception:
                    logger.debug("Activity snapshot telemetry read failed", exc_info=True)

            brain_stats: dict[str, int | float] = {}
            raw_stats = getattr(wctx.brain, "stats", None) if wctx.brain is not None else None
            if isinstance(raw_stats, Mapping):
                for k, v in raw_stats.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                        brain_stats[str(k)] = v

            # Live events take precedence over historical records with matching ID
            for live_item in list(live_activity_buf):
                _put(live_item)

            all_items = sorted(by_id.values(), key=lambda x: (float(x.get("ts") or 0.0), str(x.get("id") or "")), reverse=True)
            counts = {"all": len(all_items), "self_rag": 0, "steward": 0, "memory": 0, "tool": 0}
            for it in all_items:
                cat = str(it.get("category") or "tool")
                if cat in counts:
                    counts[cat] += 1
            filtered = all_items if eff_cat == "all" else [it for it in all_items if it.get("category") == eff_cat]
            return {
                "ok": True,
                "events": filtered[:limit],
                "counts": counts,
                "self_rag": rag_status,
                "brain_stats": brain_stats,
                "rag_traces": aggregate_rag_traces(all_items, limit=min(limit, 25)),
            }

        return await asyncio.to_thread(_gather_sync)

    async def api_brain_warmup_status(_request: Request) -> JSONResponse:
        brain = wctx.brain or (getattr(wctx.state, "brain", None) if wctx.state is not None else None)
        if brain is not None and callable(getattr(brain, "get_warmup_status", None)):
            return JSONResponse(_to_jsonable({"ok": True, **dict(brain.get_warmup_status())}))
        cache = getattr(brain, "context_cache", None) if brain is not None else None
        cached_count = int(getattr(cache, "size", 0) or 0) if cache is not None else 0
        return JSONResponse(
            {
                "ok": True,
                "status": "idle",
                "ready": False,
                "warming": False,
                "enabled": False,
                "cached_count": cached_count,
                "max_entries": 0,
                "populated_count": 0,
                "total_intents": 0,
                "processed_intents": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "duration_ms": 0,
                "hit_rate": 0.0,
                "exact_hits": 0,
                "semantic_hits": 0,
                "hits": 0,
                "misses": 0,
                "last_error": "",
                "intents": [],
            }
        )

    async def api_brain_warmup_trigger(request: Request) -> JSONResponse:
        brain = wctx.brain or (getattr(wctx.state, "brain", None) if wctx.state is not None else None)
        if brain is None or not callable(getattr(brain, "prefetch_warmup", None)):
            return JSONResponse(
                {"ok": False, "error": "Brain warmup unavailable", "ready": False, "cached_count": 0},
                status_code=503,
            )
        body = await _json_body(request)
        force = bool(body.get("force", False))
        raw_max = body.get("max_intents")
        max_intents = _safe_int_param(raw_max, default=0, min_value=1, max_value=64) if raw_max is not None else None
        wait = bool(body.get("wait", False)) or str(request.query_params.get("wait") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if wait:
            res = await _run_workbench_brain_warmup(wctx, force=force, max_intents=max_intents)
            return JSONResponse(_to_jsonable({"ok": True, **(res or {})}))
        _spawn_bg_task(
            _run_workbench_brain_warmup(wctx, force=force, max_intents=max_intents),
            name="kiri_brain_warmup",
        )
        cur = dict(brain.get_warmup_status()) if callable(getattr(brain, "get_warmup_status", None)) else {}
        if cur and not cur.get("ready") and cur.get("enabled", True):
            cur["warming"] = True
            cur["status"] = "warming"
        return JSONResponse(_to_jsonable({"ok": True, **cur}))

    async def api_command_center_activity(request: Request) -> JSONResponse:
        limit = _safe_int_param(request.query_params.get("limit"), default=40, min_value=1, max_value=100)
        category = str(request.query_params.get("category") or "all").strip().lower()
        return JSONResponse(await _collect_activity_snapshot(limit=limit, category=category))

    async def api_command_center_activity_stream(request: Request) -> StreamingResponse:
        limit = _safe_int_param(request.query_params.get("limit"), default=30, min_value=1, max_value=100)
        category = str(request.query_params.get("category") or "all").strip().lower() or "all"
        once = str(request.query_params.get("once") or "").strip().lower() in ("1", "true", "yes")
        max_events = _safe_int_param(request.query_params.get("max_events"), default=0, min_value=0, max_value=500)
        try:
            heartbeat_s = max(1.0, min(60.0, float(request.query_params.get("heartbeat_s") or 25.0)))
        except (TypeError, ValueError):
            heartbeat_s = 25.0

        async def _event_stream():
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
            unsubs: list[Any] = []
            loop = asyncio.get_running_loop()

            def _enqueue(item: dict[str, Any]) -> None:
                try:
                    queue.put_nowait(item)
                except asyncio.QueueFull:
                    try:
                        queue.get_nowait()
                        queue.put_nowait(item)
                    except Exception:
                        pass

            if wctx.bus is not None and hasattr(wctx.bus, "subscribe"):
                def _on_evt(evt: Any) -> None:
                    try:
                        item = format_command_center_activity_event(
                            str(getattr(evt, "topic", "") or ""),
                            getattr(evt, "payload", {}) if isinstance(getattr(evt, "payload", None), Mapping) else {},
                            ts=getattr(evt, "ts", None),
                            source=str(getattr(evt, "source", "") or ""),
                        )
                        if category != "all" and item.get("category") != category:
                            return
                        try:
                            curr_loop = asyncio.get_running_loop()
                        except RuntimeError:
                            curr_loop = None
                        if curr_loop is loop:
                            _enqueue(item)
                        else:
                            loop.call_soon_threadsafe(_enqueue, item)
                    except Exception:
                        pass

                for topic in _COMMAND_CENTER_ACTIVITY_TOPICS:
                    try:
                        u = wctx.bus.subscribe(topic, _on_evt, priority=Priority.LOW)
                        if callable(u):
                            unsubs.append(u)
                    except Exception:
                        pass

            try:
                snap = await _collect_activity_snapshot(limit=limit, category=category)
                seen_sig: set[tuple[str, str, float]] = {
                    (str(e.get("id")), str(e.get("status")), float(e.get("ts") or 0.0))
                    for e in snap.get("events", [])
                }
                yield format_sse_event(snap, event="snapshot")
                if once:
                    return
                emitted = 0
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=heartbeat_s)
                    except TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield ": keepalive\n\n"
                        continue
                    sig = (str(item.get("id")), str(item.get("status")), float(item.get("ts") or 0.0))
                    if sig in seen_sig:
                        continue
                    seen_sig.add(sig)
                    yield format_sse_event(item, event="activity", event_id=str(item.get("id") or ""))
                    emitted += 1
                    if max_events > 0 and emitted >= max_events:
                        break
            finally:
                for u in unsubs:
                    try:
                        u()
                    except Exception:
                        pass

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # --- Autonomous Missions ---
    async def api_missions(request: Request) -> JSONResponse:
        me = _resolve_mission_engine(wctx)
        if me is None:
            if request.method == "GET":
                return JSONResponse({"ok": True, "available": False, "missions": [], "findings": []})
            return JSONResponse({"ok": False, "error": "MissionEngine unavailable"}, status_code=503)
        if request.method == "GET":
            status_f = str(request.query_params.get("status") or "").strip() or None
            missions = await asyncio.to_thread(me.list_missions, status=status_f)
            findings = await asyncio.to_thread(me.list_findings, None, limit=40) if hasattr(me, "list_findings") else []
            return JSONResponse({"ok": True, "available": True, "missions": _to_jsonable(missions), "findings": _to_jsonable(findings)})
        body = await _json_body(request)
        name = str(body.get("name") or "").strip()
        goal = str(body.get("goal") or "").strip()
        if not name or not goal:
            return JSONResponse({"ok": False, "error": "Missing mission name or goal"}, status_code=400)
        ws_raw = str(body.get("workspace_path") or body.get("workspace") or "").strip()
        if not ws_raw and wctx.state is not None:
            ws_raw = str(getattr(wctx.state, "active_workspace_path", "") or "")
        try:
            cadence_s = _parse_strict_int(body.get("cadence_s"), field="cadence_s", default=1800, min_value=30)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        created = await asyncio.to_thread(
            me.create_mission,
            name,
            goal,
            objective_criteria=str(body.get("objective_criteria") or ""),
            workspace_path=ws_raw,
            cadence_s=cadence_s,
            status=str(body.get("status") or "active"),
        )
        return JSONResponse({"ok": True, "mission": _to_jsonable(created)})

    async def api_mission_item(request: Request) -> JSONResponse:
        me = _resolve_mission_engine(wctx)
        if me is None:
            return JSONResponse({"ok": False, "error": "MissionEngine unavailable"}, status_code=503)
        raw_id = str(request.path_params.get("mission_id") or "").strip()
        mid: Any = int(raw_id) if raw_id.isdigit() else raw_id
        if request.method == "DELETE":
            deleted = await asyncio.to_thread(me.delete_mission, mid)
            return JSONResponse({"ok": bool(deleted), "id": mid})
        body = await _json_body(request)
        allowed = {k: v for k, v in body.items() if k in ("name", "goal", "objective_criteria", "workspace_path", "cadence_s", "status", "scratchpad_md")}
        if "cadence_s" in allowed and allowed["cadence_s"] is not None:
            try:
                allowed["cadence_s"] = _parse_strict_int(allowed["cadence_s"], field="cadence_s", min_value=30)
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        updated = await asyncio.to_thread(me.update_mission, mid, **allowed)
        if updated is None:
            return JSONResponse({"ok": False, "error": f"Mission not found: {mid}"}, status_code=404)
        return JSONResponse({"ok": True, "mission": _to_jsonable(updated)})

    async def api_mission_run_now(request: Request) -> JSONResponse:
        me = _resolve_mission_engine(wctx)
        if me is None:
            return JSONResponse({"ok": False, "error": "MissionEngine unavailable"}, status_code=503)
        raw_id = str(request.path_params.get("mission_id") or "").strip()
        mid: Any = int(raw_id) if raw_id.isdigit() else raw_id
        try:
            res = me.run_mission_now(mid)
            if inspect.isawaitable(res):
                res = await res
            return JSONResponse({"ok": True, "result": _to_jsonable(res)})
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Mission not found: {mid}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_mission_findings(request: Request) -> JSONResponse:
        me = _resolve_mission_engine(wctx)
        if me is None:
            return JSONResponse({"ok": True, "findings": []})
        raw_mid = str(request.query_params.get("mission_id") or "").strip()
        mid: Any = int(raw_mid) if raw_mid.isdigit() else (raw_mid or None)
        limit = _safe_int_param(request.query_params.get("limit"), default=40, min_value=1, max_value=100)
        findings = await asyncio.to_thread(me.list_findings, mid, limit=limit)
        return JSONResponse({"ok": True, "findings": _to_jsonable(findings)})

    async def api_mission_finding_ack(request: Request) -> JSONResponse:
        me = _resolve_mission_engine(wctx)
        if me is None:
            return JSONResponse({"ok": False, "error": "MissionEngine unavailable"}, status_code=503)
        raw_fid = str(request.path_params.get("finding_id") or "").strip()
        fid: Any = int(raw_fid) if raw_fid.isdigit() else raw_fid
        acked = await asyncio.to_thread(me.acknowledge_finding, fid)
        return JSONResponse({"ok": bool(acked), "id": fid})

    # --- Runtime Tool Forge ---
    async def api_forge_tools(request: Request) -> JSONResponse:
        tf = _resolve_tool_forge(wctx)
        if tf is None:
            if request.method == "GET":
                return JSONResponse({"ok": True, "available": False, "tools": []})
            return JSONResponse({"ok": False, "error": "ToolForge unavailable"}, status_code=503)
        if request.method == "GET":
            tools = await asyncio.to_thread(tf.list_tools)
            return JSONResponse({"ok": True, "available": True, "tools": _to_jsonable(tools)})
        body = await _json_body(request)
        name = str(body.get("name") or "").strip()
        desc = str(body.get("description") or "").strip()
        code = str(body.get("code") or "")
        params = body.get("parameters") if isinstance(body.get("parameters"), Mapping) else {"type": "object", "properties": {}}
        if not name or not code.strip():
            return JSONResponse({"ok": False, "error": "Missing tool name or Python code"}, status_code=400)
        try:
            res = tf.forge_tool(
                name,
                desc or f"Forged tool {name}",
                dict(params),
                code,
                test_code=str(body.get("test_code") or ""),
                tier=str(body.get("tier") or "SAFE_WRITE"),
                overwrite=bool(body.get("overwrite", True)),
            )
            if inspect.isawaitable(res):
                res = await res
            ok_val = bool(res.get("ok", True)) if isinstance(res, Mapping) else True
            return JSONResponse({"ok": ok_val, "result": _to_jsonable(res), "tool": _to_jsonable(res)}, status_code=200 if ok_val else 400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_forge_tool_item(request: Request) -> JSONResponse:
        tf = _resolve_tool_forge(wctx)
        if tf is None:
            return JSONResponse({"ok": False, "error": "ToolForge unavailable"}, status_code=503)
        name = str(request.path_params.get("name") or "").strip()
        if request.method == "GET":
            tool = await asyncio.to_thread(tf.get_tool, name)
            if tool is None:
                return JSONResponse({"ok": False, "error": f"Forged tool not found: {name}"}, status_code=404)
            return JSONResponse({"ok": True, "tool": _to_jsonable(tool)})
        if request.method == "DELETE":
            deleted = await asyncio.to_thread(tf.delete_tool, name)
            return JSONResponse({"ok": bool(deleted), "name": name})
        body = await _json_body(request)
        enabled = bool(body.get("enabled", True))
        toggled = await asyncio.to_thread(tf.toggle_tool, name, enabled)
        if toggled is None or toggled is False:
            return JSONResponse({"ok": False, "error": f"Forged tool not found: {name}"}, status_code=404)
        return JSONResponse({"ok": True, "name": name, "enabled": enabled, "tool": _to_jsonable(toggled)})

    async def api_forge_tool_test(request: Request) -> JSONResponse:
        tf = _resolve_tool_forge(wctx)
        if tf is None:
            return JSONResponse({"ok": False, "error": "ToolForge unavailable"}, status_code=503)
        name = str(request.path_params.get("name") or "").strip()
        res = tf.test_tool(name)
        if inspect.isawaitable(res):
            res = await res
        ok_val = bool(res.get("ok", True)) if isinstance(res, Mapping) else bool(res)
        return JSONResponse({"ok": ok_val, "name": name, "result": _to_jsonable(res)})

    # --- Experience Graph & Playbooks ---
    async def api_experience_graph(request: Request) -> JSONResponse:
        ee = _resolve_experience_engine(wctx)
        if ee is None:
            return JSONResponse(
                {
                    "ok": True,
                    "available": False,
                    "nodes": [],
                    "edges": [],
                    "stats": {"total_fixes": 0, "total_playbooks": 0, "total_nodes": 0, "total_edges": 0},
                }
            )
        limit_nodes = _safe_int_param(request.query_params.get("limit"), default=60, min_value=10, max_value=150)
        snap = await asyncio.to_thread(ee.get_graph_snapshot, limit_nodes=limit_nodes)
        snap_d = _to_jsonable(snap) if isinstance(snap, Mapping) else {}
        return JSONResponse({"ok": True, "available": True, **snap_d})

    async def api_experience_playbooks(_request: Request) -> JSONResponse:
        ee = _resolve_experience_engine(wctx)
        if ee is None:
            return JSONResponse({"ok": True, "playbooks": []})
        items = await asyncio.to_thread(ee.list_playbooks, 40)
        return JSONResponse({"ok": True, "playbooks": _to_jsonable(items)})

    async def api_experience_fixes(_request: Request) -> JSONResponse:
        ee = _resolve_experience_engine(wctx)
        if ee is None:
            return JSONResponse({"ok": True, "fixes": []})
        items = await asyncio.to_thread(ee.list_fixes, 40)
        return JSONResponse({"ok": True, "fixes": _to_jsonable(items)})

    async def api_experience_search(request: Request) -> JSONResponse:
        ee = _resolve_experience_engine(wctx)
        if ee is None:
            return JSONResponse({"ok": True, "fixes": [], "playbooks": [], "graph": {"nodes": [], "edges": []}})
        body = await _json_body(request)
        query = str(body.get("query") or "").strip()
        ws = str(body.get("workspace") or "").strip() or None
        try:
            limit = _parse_strict_int(body.get("limit"), field="limit", default=8, min_value=1, max_value=30)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        res = await asyncio.to_thread(ee.query_experience, query, workspace_scope=ws, limit=limit)
        res_d = _to_jsonable(res) if isinstance(res, Mapping) else {}
        return JSONResponse({"ok": True, "query": query, **res_d})

    # --- Multi-Model Cognitive Council ---
    async def api_council_deliberate(request: Request) -> JSONResponse:
        ce = _resolve_council_engine(wctx)
        if ce is None:
            return JSONResponse({"ok": False, "error": "CouncilEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        question = str(body.get("question") or body.get("prompt") or "").strip()
        if not question:
            return JSONResponse({"ok": False, "error": "Missing council question"}, status_code=400)
        mode = str(body.get("mode") or "consensus").strip().lower()
        if mode not in ("consensus", "adversarial", "code_audit"):
            mode = "consensus"
        seats = body.get("seats") if isinstance(body.get("seats"), list) else None
        raw_ws = str(body.get("workspace") or "").strip() or None
        ws_root = str(_resolve_workspace_root(wctx, raw_ws))
        tid = str(body.get("thread_id") or (getattr(wctx.state, "active_thread_id", "default") if wctx.state else "default"))

        published_artifact: dict[str, Any] = {}

        persist_chat = bool(body.get("persist_chat", False))

        async def _on_artifact(art: Mapping[str, Any]) -> None:
            nonlocal published_artifact
            published_artifact = dict(art)
            if wctx.memory is not None and hasattr(wctx.memory, "add_thread_artifact"):
                try:
                    saved_art = await asyncio.to_thread(
                        wctx.memory.add_thread_artifact,
                        tid,
                        kind=str(art.get("kind") or "html"),
                        title=str(art.get("title") or f"Council Matrix: {question[:42]}"),
                        content=str(art.get("content") or ""),
                        language=str(art.get("language") or "html"),
                        file_path=str(art.get("file_path") or ""),
                    )
                    if isinstance(saved_art, Mapping) and saved_art.get("id") is not None:
                        published_artifact["id"] = saved_art["id"]
                except Exception:
                    pass
            if wctx.bus is not None and hasattr(wctx.bus, "publish"):
                await wctx.bus.publish(
                    Event(
                        topic="chat.artifact",
                        payload={"thread_id": tid, **published_artifact},
                        source="web_server.council",
                        priority=Priority.NORMAL,
                    )
                )

        try:
            sig = inspect.signature(ce.deliberate)
            kw: dict[str, Any] = {}
            if "mode" in sig.parameters:
                kw["mode"] = mode
            if "seats" in sig.parameters and seats is not None:
                kw["seats"] = seats
            if "workspace_path" in sig.parameters:
                kw["workspace_path"] = ws_root
            if "brain" in sig.parameters and wctx.brain is not None:
                kw["brain"] = wctx.brain
            if "bus" in sig.parameters and wctx.bus is not None:
                kw["bus"] = wctx.bus
            if "on_artifact" in sig.parameters:
                kw["on_artifact"] = _on_artifact
            res = ce.deliberate(question, **kw)
            if inspect.isawaitable(res):
                res = await res
            res_json = _to_jsonable(res)
            if not published_artifact and isinstance(res_json, Mapping) and res_json.get("html_report"):
                published_artifact = {
                    "kind": "html",
                    "title": f"Council Decision Matrix: {question[:42]}",
                    "language": "html",
                    "file_path": "",
                    "content": str(res_json.get("html_report") or ""),
                }
            if persist_chat and wctx.memory is not None and hasattr(wctx.memory, "append_thread_message"):
                try:
                    score_v = res_json.get("agreement_score") if isinstance(res_json, Mapping) else None
                    score_s = f" (**Agreement: {score_v}%**)" if isinstance(score_v, (int, float)) else ""
                    md_s = str((res_json.get("consensus_md") if isinstance(res_json, Mapping) else "") or "Council deliberation completed.")
                    await asyncio.to_thread(wctx.memory.append_thread_message, tid, role="user", content=f"[Council] {question}")
                    await asyncio.to_thread(
                        wctx.memory.append_thread_message,
                        tid,
                        role="assistant",
                        content=f"### Cognitive Council Verdict{score_s}\n\n{md_s}",
                        provider="council",
                        model="multi-seat",
                    )
                except Exception:
                    logger.debug("Failed persisting council chat messages", exc_info=True)
            return JSONResponse({"ok": True, "result": res_json, "artifact": published_artifact or None})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    # --- Workspace Time-Travel Checkpoints ---
    async def api_checkpoints(request: Request) -> JSONResponse:
        cm = _resolve_checkpoint_manager(wctx)
        if cm is None:
            if request.method == "GET":
                return JSONResponse({"ok": True, "available": False, "checkpoints": []})
            return JSONResponse({"ok": False, "error": "CheckpointManager unavailable"}, status_code=503)
        if request.method == "GET":
            raw_ws = str(request.query_params.get("workspace") or "").strip() or None
            ws_f = str(_resolve_workspace_root(wctx, raw_ws)) if raw_ws else None
            limit = _safe_int_param(request.query_params.get("limit"), default=30, min_value=1, max_value=100)
            items = await asyncio.to_thread(cm.list_checkpoints, ws_f, limit=limit)
            return JSONResponse({"ok": True, "available": True, "checkpoints": _to_jsonable(items)})
        body = await _json_body(request)
        raw_ws = str(body.get("workspace") or body.get("workspace_path") or "").strip() or None
        ws_root = _resolve_workspace_root(wctx, raw_ws)
        label = str(body.get("label") or "").strip()
        files = body.get("files") if isinstance(body.get("files"), list) else None
        source = str(body.get("source") or "manual")
        created = await asyncio.to_thread(
            cm.create_checkpoint,
            str(ws_root),
            label=label,
            files=files,
            source=source,
        )
        return JSONResponse({"ok": True, "checkpoint": _to_jsonable(created)})

    async def api_checkpoint_diff(request: Request) -> JSONResponse:
        cm = _resolve_checkpoint_manager(wctx)
        if cm is None:
            return JSONResponse({"ok": False, "error": "CheckpointManager unavailable"}, status_code=503)
        ckpt_id = str(request.path_params.get("ckpt_id") or "").strip()
        try:
            res = await asyncio.to_thread(cm.diff_checkpoint, ckpt_id)
            return JSONResponse({"ok": True, "checkpoint_id": ckpt_id, **_to_jsonable(res)})
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Checkpoint not found: {ckpt_id}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_checkpoint_restore(request: Request) -> JSONResponse:
        cm = _resolve_checkpoint_manager(wctx)
        if cm is None:
            return JSONResponse({"ok": False, "error": "CheckpointManager unavailable"}, status_code=503)
        ckpt_id = str(request.path_params.get("ckpt_id") or "").strip()
        body = await _json_body(request)
        backup = bool(body.get("create_safety_backup", True))
        try:
            res = await asyncio.to_thread(cm.restore_checkpoint, ckpt_id, create_safety_backup=backup)
            return JSONResponse({"ok": True, "checkpoint_id": ckpt_id, "result": _to_jsonable(res)})
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Checkpoint not found: {ckpt_id}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_checkpoint_delete(request: Request) -> JSONResponse:
        cm = _resolve_checkpoint_manager(wctx)
        if cm is None:
            return JSONResponse({"ok": False, "error": "CheckpointManager unavailable"}, status_code=503)
        ckpt_id = str(request.path_params.get("ckpt_id") or "").strip()
        deleted = await asyncio.to_thread(cm.delete_checkpoint, ckpt_id)
        return JSONResponse({"ok": bool(deleted), "checkpoint_id": ckpt_id})

    # --- v8 SINGULARITY: Photographic Recall, App Studio, Goal Planner, Telemetry & Remote Mobile PWA ---
    async def api_recall_timeline(request: Request) -> JSONResponse:
        re_eng = _resolve_recall_engine(wctx)
        if re_eng is None:
            return JSONResponse({"ok": True, "available": False, "snapshots": []})
        kind = str(request.query_params.get("kind") or "").strip() or None
        since_hours = _safe_float_param(
            request.query_params.get("since_hours"),
            default=24.0,
            min_value=0.5,
            max_value=24.0 * 365,
        )
        limit = _safe_int_param(request.query_params.get("limit"), default=60, min_value=1, max_value=200)
        items = await asyncio.to_thread(re_eng.get_timeline, kind=kind, since_hours=since_hours, limit=limit)
        return JSONResponse({"ok": True, "available": True, "snapshots": _to_jsonable(items)})

    async def api_recall_search(request: Request) -> JSONResponse:
        re_eng = _resolve_recall_engine(wctx)
        if re_eng is None:
            return JSONResponse({"ok": True, "results": []})
        q = str(request.query_params.get("q") or request.query_params.get("query") or "").strip()
        kind = str(request.query_params.get("kind") or "").strip() or None
        since_hours = _safe_float_param(
            request.query_params.get("since_hours"),
            default=168.0,
            min_value=0.5,
            max_value=24.0 * 365,
        )
        limit = _safe_int_param(request.query_params.get("limit"), default=20, min_value=1, max_value=100)
        if not q:
            items = await asyncio.to_thread(re_eng.get_timeline, kind=kind, since_hours=since_hours, limit=limit)
            return JSONResponse({"ok": True, "query": "", "results": _to_jsonable(items)})
        items = await asyncio.to_thread(re_eng.search, q, kind=kind, since_hours=since_hours, limit=limit)
        return JSONResponse({"ok": True, "query": q, "results": _to_jsonable(items)})

    async def api_recall_clipboard(request: Request) -> JSONResponse:
        re_eng = _resolve_recall_engine(wctx)
        if re_eng is None:
            return JSONResponse({"ok": True, "items": []})
        limit = _safe_int_param(request.query_params.get("limit"), default=30, min_value=1, max_value=100)
        items = await asyncio.to_thread(re_eng.get_clipboard_history, limit=limit)
        return JSONResponse({"ok": True, "items": _to_jsonable(items)})

    async def api_recall_summary(request: Request) -> JSONResponse:
        re_eng = _resolve_recall_engine(wctx)
        if re_eng is None:
            return JSONResponse({"ok": True, "summary": {"total_snapshots": 0, "by_kind": {}, "top_apps": [], "top_domains": [], "recent_highlights": []}})
        hours = _safe_float_param(
            request.query_params.get("hours"),
            default=24.0,
            min_value=0.5,
            max_value=24.0 * 365,
        )
        summary = await asyncio.to_thread(re_eng.summarize_activity, hours=hours)
        return JSONResponse({"ok": True, "summary": _to_jsonable(summary)})

    async def api_recall_snapshot(request: Request) -> JSONResponse:
        re_eng = _resolve_recall_engine(wctx)
        if re_eng is None:
            return JSONResponse({"ok": False, "error": "TemporalRecallEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        kind = str(body.get("kind") or "note").strip()
        content = str(body.get("content") or "").strip()
        if not content:
            return JSONResponse({"ok": False, "error": "Missing snapshot content"}, status_code=400)
        try:
            row = await asyncio.to_thread(
                re_eng.record_snapshot,
                kind,
                content,
                app_name=str(body.get("app_name") or ""),
                window_title=str(body.get("window_title") or ""),
                url=str(body.get("url") or ""),
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "snapshot": _to_jsonable(row)})

    # --- App Studio ---
    async def api_apps(request: Request) -> JSONResponse:
        studio = _resolve_app_studio(wctx)
        if studio is None:
            if request.method == "GET":
                return JSONResponse({"ok": True, "available": False, "apps": []})
            return JSONResponse({"ok": False, "error": "AppStudioEngine unavailable"}, status_code=503)
        if request.method == "GET":
            apps = await asyncio.to_thread(studio.list_apps)
            return JSONResponse({"ok": True, "available": True, "apps": _to_jsonable(apps)})
        body = await _json_body(request)
        slug = str(body.get("slug") or "").strip()
        title = str(body.get("title") or "").strip()
        html_code = str(body.get("html") or body.get("html_code") or "")
        if not slug or not title or not html_code.strip():
            return JSONResponse({"ok": False, "error": "Missing slug, title, or html_code"}, status_code=400)
        try:
            pub = await asyncio.to_thread(
                studio.publish_app,
                slug,
                title,
                html_code,
                description=str(body.get("description") or ""),
                icon=str(body.get("icon") or "sparkles"),
                category=str(body.get("category") or "Utility"),
                initial_state=body.get("initial_state") if isinstance(body.get("initial_state"), Mapping) else None,
            )
            return JSONResponse({"ok": True, "app": _to_jsonable(pub)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_app_item(request: Request) -> JSONResponse:
        studio = _resolve_app_studio(wctx)
        if studio is None:
            return JSONResponse({"ok": False, "error": "AppStudioEngine unavailable"}, status_code=503)
        slug = str(request.path_params.get("slug") or "").strip()
        if request.method == "DELETE":
            deleted = await asyncio.to_thread(studio.delete_app, slug)
            return JSONResponse({"ok": bool(deleted), "slug": slug})
        app_obj = await asyncio.to_thread(studio.get_app, slug)
        if app_obj is None:
            return JSONResponse({"ok": False, "error": f"App not found: {slug}"}, status_code=404)
        return JSONResponse({"ok": True, "app": _to_jsonable(app_obj)})

    async def api_app_state(request: Request) -> JSONResponse:
        studio = _resolve_app_studio(wctx)
        if studio is None:
            return JSONResponse({"ok": False, "error": "AppStudioEngine unavailable"}, status_code=503)
        slug = str(request.path_params.get("slug") or "").strip()
        if request.method == "GET":
            st_data = await asyncio.to_thread(studio.get_state, slug)
            return JSONResponse({"ok": True, "slug": slug, "state": _to_jsonable(st_data)})
        body = await _json_body(request)
        next_state = body.get("state") if isinstance(body.get("state"), Mapping) else body
        saved = await asyncio.to_thread(studio.set_state, slug, dict(next_state))
        return JSONResponse({"ok": True, "slug": slug, "state": _to_jsonable(saved)})

    # --- Goal Planner ---
    async def api_plans(request: Request) -> JSONResponse:
        planner = _resolve_goal_planner(wctx)
        if planner is None:
            if request.method == "GET":
                return JSONResponse({"ok": True, "available": False, "plans": []})
            return JSONResponse({"ok": False, "error": "GoalPlannerEngine unavailable"}, status_code=503)
        if request.method == "GET":
            plans = planner.list_plans()
            return JSONResponse({"ok": True, "available": True, "plans": _to_jsonable(plans)})
        body = await _json_body(request)
        goal = str(body.get("goal") or "").strip()
        if not goal:
            return JSONResponse({"ok": False, "error": "Missing plan goal"}, status_code=400)
        ws_raw = str(body.get("workspace_path") or body.get("workspace") or "").strip()
        if not ws_raw and wctx.state is not None:
            ws_raw = str(getattr(wctx.state, "active_workspace_path", "") or "")
        created = planner.create_plan(
            goal,
            title=str(body.get("title") or ""),
            workspace_path=ws_raw,
            milestones=body.get("milestones") if isinstance(body.get("milestones"), list) else None,
            brain=wctx.brain,
        )
        if inspect.isawaitable(created):
            created = await created
        return JSONResponse({"ok": True, "plan": _to_jsonable(created)})

    async def api_plan_item(request: Request) -> JSONResponse:
        planner = _resolve_goal_planner(wctx)
        if planner is None:
            return JSONResponse({"ok": False, "error": "GoalPlannerEngine unavailable"}, status_code=503)
        pid = str(request.path_params.get("plan_id") or "").strip()
        if request.method == "DELETE":
            deleted = planner.delete_plan(pid)
            return JSONResponse({"ok": bool(deleted), "id": pid})
        plan = planner.get_plan(pid)
        if plan is None:
            return JSONResponse({"ok": False, "error": f"Plan not found: {pid}"}, status_code=404)
        return JSONResponse({"ok": True, "plan": _to_jsonable(plan)})

    async def api_plan_execute(request: Request) -> JSONResponse:
        planner = _resolve_goal_planner(wctx)
        if planner is None:
            return JSONResponse({"ok": False, "error": "GoalPlannerEngine unavailable"}, status_code=503)
        pid = str(request.path_params.get("plan_id") or "").strip()
        body = await _json_body(request)
        try:
            max_parallel = _parse_strict_int(
                body.get("max_parallel"),
                field="max_parallel",
                default=3,
                min_value=1,
                max_value=6,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        try:
            res = planner.execute_plan(pid, max_parallel=max_parallel)
            if inspect.isawaitable(res):
                res = await res
            return JSONResponse({"ok": True, "plan": _to_jsonable(res)})
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Plan not found: {pid}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_plan_task_action(request: Request) -> JSONResponse:
        planner = _resolve_goal_planner(wctx)
        if planner is None:
            return JSONResponse({"ok": False, "error": "GoalPlannerEngine unavailable"}, status_code=503)
        pid = str(request.path_params.get("plan_id") or "").strip()
        tid = str(request.path_params.get("task_id") or "").strip()
        body = await _json_body(request)
        action = str(body.get("action") or "complete").strip().lower()
        try:
            res = planner.task_action(pid, tid, action=action)
            return JSONResponse({"ok": True, "plan": _to_jsonable(res)})
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Plan or task not found: {pid}/{tid}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    # --- Routing & Cost Telemetry ---
    async def api_telemetry_analytics(request: Request) -> JSONResponse:
        tel = _resolve_telemetry_engine(wctx)
        if tel is None:
            return JSONResponse(
                {
                    "ok": True,
                    "available": False,
                    "analytics": {
                        "total_turns": 0,
                        "total_cost_usd": 0.0,
                        "total_input_tokens": 0,
                        "total_cached_tokens": 0,
                        "total_output_tokens": 0,
                        "cache_hit_rate": 0.0,
                        "avg_ttft_ms": 0.0,
                        "avg_total_ms": 0.0,
                        "success_rate": 1.0,
                        "by_provider": [],
                        "by_task_kind": [],
                        "recent_turns": [],
                    },
                }
            )
        hours = _safe_float_param(
            request.query_params.get("hours"),
            default=168.0,
            min_value=1.0,
            max_value=24.0 * 365,
        )
        analytics = await asyncio.to_thread(tel.get_analytics, hours=hours)
        return JSONResponse({"ok": True, "available": True, "analytics": _to_jsonable(analytics)})

    async def api_telemetry_recommend(request: Request) -> JSONResponse:
        tel = _resolve_telemetry_engine(wctx)
        if tel is None:
            return JSONResponse({"ok": False, "error": "RoutingTelemetryEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        text = str(body.get("text") or body.get("prompt") or "").strip()
        avail = body.get("available_providers") if isinstance(body.get("available_providers"), list) else None
        rec = await asyncio.to_thread(tel.recommend_route, text, available_providers=avail)
        return JSONResponse({"ok": True, "recommendation": _to_jsonable(rec)})

    # --- Remote Bridge & Mobile Companion PWA ---
    async def api_remote_info(request: Request) -> JSONResponse:
        rb = _resolve_remote_bridge(wctx)
        if rb is None:
            return JSONResponse({"ok": True, "available": False, "info": {}})
        port = _safe_int_param(request.url.port, default=8768, min_value=1, max_value=65535)
        info = await asyncio.to_thread(rb.get_remote_info, port=port)
        return JSONResponse({"ok": True, "available": True, "info": _to_jsonable(info)})

    async def api_remote_config(request: Request) -> JSONResponse:
        rb = _resolve_remote_bridge(wctx)
        if rb is None:
            return JSONResponse({"ok": False, "error": "RemoteBridgeEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        sig = inspect.signature(rb.configure)
        kw = {k: v for k, v in body.items() if k in sig.parameters}
        try:
            await asyncio.to_thread(rb.configure, **kw)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        port = _safe_int_param(request.url.port, default=8768, min_value=1, max_value=65535)
        info = await asyncio.to_thread(rb.get_remote_info, port=port)
        return JSONResponse({"ok": True, "info": _to_jsonable(info)})

    async def api_remote_notify(request: Request) -> JSONResponse:
        rb = _resolve_remote_bridge(wctx)
        if rb is None:
            return JSONResponse({"ok": False, "error": "RemoteBridgeEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        title = str(body.get("title") or "Kiri Alert").strip()
        message = str(body.get("message") or "Test notification from Kiri Workbench.").strip()
        level = str(body.get("level") or "info").strip()
        res = rb.notify_all(title, message, level=level)
        if inspect.isawaitable(res):
            res = await res
        return JSONResponse({"ok": True, "result": _to_jsonable(res)})

    # --- v9 CELESTIA: Tree-of-Thought Reasoner, Red/Blue Arena, Neural Foresight & Prompt Evolver ---
    async def api_celestia_reason(request: Request) -> JSONResponse:
        eng = _resolve_celestia_reasoner(wctx)
        if eng is None:
            return JSONResponse({"ok": False, "error": "CelestiaReasoner unavailable"}, status_code=503)
        body = await _json_body(request)
        problem = str(body.get("problem") or body.get("question") or body.get("prompt") or "").strip()
        if not problem:
            return JSONResponse({"ok": False, "error": "Missing reasoning problem"}, status_code=400)
        try:
            branches = _parse_strict_int(body.get("branches"), field="branches", default=3, min_value=2, max_value=5)
            depth = _parse_strict_int(body.get("depth"), field="depth", default=2, min_value=1, max_value=3)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        verify_code = bool(body.get("verify_code", True))
        raw_ws = str(body.get("workspace") or "").strip() or None
        ws_root = str(_resolve_workspace_root(wctx, raw_ws))
        tid = str(body.get("thread_id") or (getattr(wctx.state, "active_thread_id", "default") if wctx.state else "default"))

        published_art: dict[str, Any] = {}

        persist_chat = bool(body.get("persist_chat", False))

        async def _on_art(art: Mapping[str, Any]) -> None:
            nonlocal published_art
            published_art = dict(art)
            if wctx.memory is not None and hasattr(wctx.memory, "add_thread_artifact"):
                try:
                    saved_art = await asyncio.to_thread(
                        wctx.memory.add_thread_artifact,
                        tid,
                        kind=str(art.get("kind") or "html"),
                        title=str(art.get("title") or f"Celestia Tree: {problem[:36]}"),
                        content=str(art.get("content") or ""),
                        language=str(art.get("language") or "html"),
                        file_path=str(art.get("file_path") or ""),
                    )
                    if isinstance(saved_art, Mapping) and saved_art.get("id") is not None:
                        published_art["id"] = saved_art["id"]
                except Exception:
                    pass
            if wctx.bus is not None and hasattr(wctx.bus, "publish"):
                await wctx.bus.publish(
                    Event(
                        topic="chat.artifact",
                        payload={"thread_id": tid, **published_art},
                        source="web_server.celestia",
                        priority=Priority.NORMAL,
                    )
                )

        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None
        jobs = _get_celestia_jobs(wctx)

        async def _execute_reason(job_obj: Any = None) -> dict[str, Any]:
            sig = inspect.signature(eng.reason)
            kw: dict[str, Any] = {}
            if "branches" in sig.parameters:
                kw["branches"] = branches
            if "depth" in sig.parameters:
                kw["depth"] = depth
            if "verify_code" in sig.parameters:
                kw["verify_code"] = verify_code
            if "workspace_path" in sig.parameters:
                kw["workspace_path"] = ws_root
            if "brain" in sig.parameters and wctx.brain is not None:
                kw["brain"] = wctx.brain
            if "bus" in sig.parameters and wctx.bus is not None:
                kw["bus"] = wctx.bus
            if "on_artifact" in sig.parameters:
                kw["on_artifact"] = _on_art
            if job_obj is not None:
                if "run_id" in sig.parameters:
                    kw["run_id"] = job_obj.run_id
                if "cancel_event" in sig.parameters:
                    kw["cancel_event"] = job_obj.cancel_event
            elif req_run_id and "run_id" in sig.parameters:
                kw["run_id"] = req_run_id
            res = eng.reason(problem, **kw)
            if inspect.isawaitable(res):
                res = await res
            res_json = _to_jsonable(res)
            art_out = published_art
            if not art_out and isinstance(res_json, Mapping) and res_json.get("html_report"):
                art_out = {
                    "kind": "html",
                    "title": f"Celestia Reasoning Tree: {problem[:36]}",
                    "language": "html",
                    "file_path": "",
                    "content": str(res_json.get("html_report") or ""),
                }
            if persist_chat and wctx.memory is not None and hasattr(wctx.memory, "append_thread_message"):
                try:
                    conf_v = res_json.get("confidence") if isinstance(res_json, Mapping) else None
                    conf_s = f" (**Confidence: {conf_v}%**)" if isinstance(conf_v, (int, float)) else ""
                    md_s = str((res_json.get("synthesis_md") if isinstance(res_json, Mapping) else "") or "Celestia Tree-of-Thought completed.")
                    hp_c = _get_heavenly_principles(wctx)
                    logos_meta = hp_c.build_shade_meta("reason", tier="deep", mode="solo") if hp_c is not None else None
                    await asyncio.to_thread(wctx.memory.append_thread_message, tid, role="user", content=f"[Celestia] {problem}")
                    atm_kw: dict[str, Any] = {
                        "role": "assistant",
                        "content": f"### Logos · Tree-of-Thought Synthesis{conf_s}\n\n{md_s}",
                        "provider": "celestia",
                        "model": "tree-of-thought",
                    }
                    if logos_meta and "shade_meta" in inspect.signature(wctx.memory.append_thread_message).parameters:
                        atm_kw["shade_meta"] = logos_meta
                    await asyncio.to_thread(wctx.memory.append_thread_message, tid, **atm_kw)
                except Exception:
                    logger.debug("Failed persisting celestia chat messages", exc_info=True)
            return {"ok": True, "result": res_json, "artifact": art_out or None}

        if async_mode:
            job = jobs.create_job(
                "tot",
                run_id=req_run_id,
                label=f"Tree of Thought · {problem[:48]}",
                entity_id="reason",
                status_detail=f"Expanding {branches} branches (depth {depth})...",
                partial_data={"problem": problem, "branches": branches, "depth": depth, "nodes": []},
            )
            jobs.spawn(job, _execute_reason)
            return JSONResponse({"ok": True, "accepted": True, "run_id": job.run_id, "kind": "tot", "status": "running"}, status_code=202)

        try:
            out = await _execute_reason()
            return JSONResponse(out)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_celestia_history(request: Request) -> JSONResponse:
        eng = _resolve_celestia_reasoner(wctx)
        if eng is None:
            return JSONResponse({"ok": True, "available": False, "runs": []})
        limit = _safe_int_param(request.query_params.get("limit"), default=20, min_value=1, max_value=50)
        runs = eng.list_runs(limit=limit) if hasattr(eng, "list_runs") else []
        return JSONResponse({"ok": True, "available": True, "runs": _to_jsonable(runs)})

    async def api_celestia_arena_run(request: Request) -> JSONResponse:
        arena = _resolve_simulation_arena(wctx)
        if arena is None:
            return JSONResponse({"ok": False, "error": "SimulationArena unavailable"}, status_code=503)
        body = await _json_body(request)
        target = str(body.get("target") or body.get("claim") or "").strip()
        if not target:
            return JSONResponse({"ok": False, "error": "Missing arena target"}, status_code=400)
        kind = str(body.get("kind") or "architecture").strip().lower()
        if kind not in ("code", "architecture", "claim"):
            kind = "architecture"
        test_code = str(body.get("test_code") or "")
        tid = str(body.get("thread_id") or (getattr(wctx.state, "active_thread_id", "default") if wctx.state else "default"))

        published_art: dict[str, Any] = {}

        async def _on_art(art: Mapping[str, Any]) -> None:
            nonlocal published_art
            published_art = dict(art)
            if wctx.bus is not None and hasattr(wctx.bus, "publish"):
                await wctx.bus.publish(
                    Event(
                        topic="chat.artifact",
                        payload={"thread_id": tid, **dict(art)},
                        source="web_server.arena",
                        priority=Priority.NORMAL,
                    )
                )

        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None
        jobs = _get_celestia_jobs(wctx)

        async def _execute_arena(job_obj: Any = None) -> dict[str, Any]:
            sig = inspect.signature(arena.stress_test)
            kw: dict[str, Any] = {}
            if "kind" in sig.parameters:
                kw["kind"] = kind
            if "test_code" in sig.parameters:
                kw["test_code"] = test_code
            if "brain" in sig.parameters and wctx.brain is not None:
                kw["brain"] = wctx.brain
            if "bus" in sig.parameters and wctx.bus is not None:
                kw["bus"] = wctx.bus
            if "on_artifact" in sig.parameters:
                kw["on_artifact"] = _on_art
            if job_obj is not None:
                if "run_id" in sig.parameters:
                    kw["run_id"] = job_obj.run_id
                if "cancel_event" in sig.parameters:
                    kw["cancel_event"] = job_obj.cancel_event
            elif req_run_id and "run_id" in sig.parameters:
                kw["run_id"] = req_run_id
            res = arena.stress_test(target, **kw)
            if inspect.isawaitable(res):
                res = await res
            res_json = _to_jsonable(res)
            art_out = published_art
            if not art_out and isinstance(res_json, Mapping) and res_json.get("html_report"):
                art_out = {
                    "kind": "html",
                    "title": f"Arena Proof: {target[:36]}",
                    "language": "html",
                    "file_path": "",
                    "content": str(res_json.get("html_report") or ""),
                }
            return {"ok": True, "result": res_json, "artifact": art_out or None}

        if async_mode:
            job = jobs.create_job(
                "arena",
                run_id=req_run_id,
                label=f"Red/Blue Arena · {target[:48]}",
                entity_id="death",
                status_detail="Launching Blue-Team Advocate & Red-Team Stress-Tester...",
                partial_data={"target": target, "kind": kind},
            )
            jobs.spawn(job, _execute_arena)
            return JSONResponse({"ok": True, "accepted": True, "run_id": job.run_id, "kind": "arena", "status": "running"}, status_code=202)

        try:
            out = await _execute_arena()
            return JSONResponse(out)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_celestia_arena_history(request: Request) -> JSONResponse:
        arena = _resolve_simulation_arena(wctx)
        if arena is None:
            return JSONResponse({"ok": True, "available": False, "runs": []})
        limit = _safe_int_param(request.query_params.get("limit"), default=20, min_value=1, max_value=50)
        runs = arena.list_runs(limit=limit) if hasattr(arena, "list_runs") else []
        return JSONResponse({"ok": True, "available": True, "runs": _to_jsonable(runs)})

    async def api_celestia_foresight(request: Request) -> JSONResponse:
        fe = _resolve_foresight_engine(wctx)
        if fe is None:
            return JSONResponse({"ok": True, "available": False, "predictions": [], "weights": []})
        raw_ws = str(request.query_params.get("workspace") or "").strip() or None
        ws_root = str(_resolve_workspace_root(wctx, raw_ws))
        limit = _safe_int_param(request.query_params.get("limit"), default=6, min_value=1, max_value=12)
        try:
            sig = inspect.signature(fe.predict)
            kw: dict[str, Any] = {}
            if "recall_engine" in sig.parameters:
                kw["recall_engine"] = _resolve_recall_engine(wctx)
            if "experience_engine" in sig.parameters:
                kw["experience_engine"] = _resolve_experience_engine(wctx)
            if "mission_engine" in sig.parameters:
                kw["mission_engine"] = _resolve_mission_engine(wctx)
            if "memory_store" in sig.parameters:
                kw["memory_store"] = wctx.memory
            if "indexer" in sig.parameters:
                kw["indexer"] = _resolve_indexer(wctx)
            if "state" in sig.parameters:
                kw["state"] = wctx.state
            if "limit" in sig.parameters:
                kw["limit"] = limit
            res = await asyncio.to_thread(fe.predict, ws_root, **kw)
            weights = await asyncio.to_thread(fe.get_weights) if hasattr(fe, "get_weights") else []
            res_d = _to_jsonable(res) if isinstance(res, Mapping) else {"predictions": _to_jsonable(res)}
            return JSONResponse({"ok": True, "available": True, **res_d, "weights": _to_jsonable(weights)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_celestia_foresight_feedback(request: Request) -> JSONResponse:
        fe = _resolve_foresight_engine(wctx)
        if fe is None:
            return JSONResponse({"ok": False, "error": "ForesightEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        pred_id = str(body.get("prediction_id") or "")
        action_kind = str(body.get("action_kind") or "").strip()
        accepted = bool(body.get("accepted", True))
        if not action_kind:
            return JSONResponse({"ok": False, "error": "Missing action_kind"}, status_code=400)
        res = await asyncio.to_thread(fe.record_feedback, pred_id, action_kind, accepted)
        weights = await asyncio.to_thread(fe.get_weights) if hasattr(fe, "get_weights") else []
        return JSONResponse({"ok": True, "result": _to_jsonable(res), "weights": _to_jsonable(weights)})

    async def api_celestia_evolver_status(_request: Request) -> JSONResponse:
        ev = _resolve_prompt_evolver(wctx)
        if ev is None:
            return JSONResponse({"ok": True, "available": False, "champions": [], "lineage_by_domain": {}, "recent_runs": [], "total_generations": 0})
        st = await asyncio.to_thread(ev.get_status)
        st_d = _to_jsonable(st) if isinstance(st, Mapping) else {}
        return JSONResponse({"ok": True, "available": True, **st_d})

    async def api_celestia_evolver_evolve(request: Request) -> JSONResponse:
        ev = _resolve_prompt_evolver(wctx)
        if ev is None:
            return JSONResponse({"ok": False, "error": "PromptEvolverEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        domain = str(body.get("domain") or "coding").strip().lower()
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None
        jobs = _get_celestia_jobs(wctx)

        async def _execute_evolve(_job_obj: Any = None) -> dict[str, Any]:
            sig = inspect.signature(ev.evolve_domain)
            kw: dict[str, Any] = {}
            if "experience_engine" in sig.parameters:
                kw["experience_engine"] = _resolve_experience_engine(wctx)
            if "telemetry_engine" in sig.parameters:
                kw["telemetry_engine"] = _resolve_telemetry_engine(wctx)
            if "brain" in sig.parameters and wctx.brain is not None:
                kw["brain"] = wctx.brain
            if "bus" in sig.parameters and wctx.bus is not None:
                kw["bus"] = wctx.bus
            res = ev.evolve_domain(domain, **kw)
            if inspect.isawaitable(res):
                res = await res
            st = await asyncio.to_thread(ev.get_status)
            return {"ok": True, "evolution": _to_jsonable(res), "status": _to_jsonable(st)}

        if async_mode:
            job = jobs.create_job(
                "evolver",
                run_id=req_run_id,
                label=f"Evolve Domain · {domain}",
                entity_id="life",
                domain=domain,
                status_detail=f"Mutating & benchmarking {domain} prompt champion...",
            )
            jobs.spawn(job, _execute_evolve)
            return JSONResponse({"ok": True, "accepted": True, "run_id": job.run_id, "kind": "evolver", "domain": domain, "status": "running"}, status_code=202)

        try:
            out = await _execute_evolve()
            return JSONResponse(out)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_celestia_evolver_rollback(request: Request) -> JSONResponse:
        ev = _resolve_prompt_evolver(wctx)
        if ev is None:
            return JSONResponse({"ok": False, "error": "PromptEvolverEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        domain = str(body.get("domain") or "coding").strip().lower()
        target_gid = body.get("target_genome_id")
        try:
            res = await asyncio.to_thread(ev.rollback_domain, domain, target_genome_id=target_gid)
            st = await asyncio.to_thread(ev.get_status)
            return JSONResponse({"ok": True, "rollback": _to_jsonable(res), "status": _to_jsonable(st)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    # --- v10 OUROBOROS: Self-Sustaining Metabolism, Immune System, Compute Governor & Capability Sentinel ---
    async def api_ouroboros_overview(_request: Request) -> JSONResponse:
        ob = _resolve_ouroboros_engine(wctx)
        im = _resolve_immune_system(wctx)
        gov = _resolve_compute_governor(wctx)
        sen = _resolve_capability_sentinel(wctx)
        tel = _resolve_telemetry_engine(wctx)

        ob_st = ob.get_status() if (ob and hasattr(ob, "get_status")) else {"enabled": True, "running": False, "total_cycles": 0, "recent_cycles": [], "cumulative": {}}
        im_st = im.get_status() if (im and hasattr(im, "get_status")) else {"health_score": 100, "status": "healthy", "total_healed": 0, "recent_incidents": [], "error_clusters": []}
        if gov and hasattr(gov, "get_status"):
            gsig = inspect.signature(gov.get_status)
            gov_st = gov.get_status(telemetry_engine=tel) if "telemetry_engine" in gsig.parameters else gov.get_status()
        else:
            gov_st = {"mode": "balanced", "daily_budget_usd": 5.0, "daily_spend_usd": 0.0, "cache_hits": 0, "est_usd_saved": 0.0, "survival_active": False}
        sen_st = sen.get_history(limit=25) if (sen and hasattr(sen, "get_history")) else {"latest": None, "trend": [], "runs": []}

        # Ouroboros-Prime: live Darwinian RSI backlog, worktree runs, Arena probes & pulse ratio
        open_backlog_rows: list[dict[str, Any]] = []
        open_backlog_count = 0
        recent_rsi_runs: list[dict[str, Any]] = []
        if wctx.memory is not None:
            try:
                if hasattr(wctx.memory, "list_rsi_backlog"):
                    raw_bl = await asyncio.to_thread(wctx.memory.list_rsi_backlog, status="open", limit=20)
                    open_backlog_count = len(raw_bl or [])
                    for b in (raw_bl or [])[:5]:
                        open_backlog_rows.append(
                            {
                                "id": b.get("id"),
                                "title": b.get("title"),
                                "priority": b.get("priority"),
                                "source": b.get("source"),
                                "status": b.get("status"),
                                "occurrence_count": b.get("occurrence_count"),
                            }
                        )
            except Exception:
                pass
            try:
                if hasattr(wctx.memory, "list_rsi_runs"):
                    raw_runs = await asyncio.to_thread(wctx.memory.list_rsi_runs, limit=8)
                    all_bl_ov = (
                        await asyncio.to_thread(wctx.memory.list_rsi_backlog, limit=120)
                        if hasattr(wctx.memory, "list_rsi_backlog")
                        else []
                    )
                    ov_bl_by_id = {int(b["id"]): b for b in (all_bl_ov or []) if isinstance(b, Mapping) and b.get("id") is not None}
                    ov_bl_by_title = {
                        str(b.get("title") or "").strip().lower(): b
                        for b in (all_bl_ov or [])
                        if isinstance(b, Mapping) and str(b.get("title") or "").strip()
                    }
                    pm_ov = getattr(wctx.state, "athena_chancellery", None) if wctx.state is not None else None
                    ov_pr_map = {
                        int(rv["run_id"]): rv
                        for rv in (getattr(pm_ov, "pr_reviews", None) or ())
                        if isinstance(rv, Mapping) and rv.get("run_id") is not None
                    }
                    from core.rsi.athena.failure_diagnosis import diagnose_rsi_failure

                    for r in (raw_runs or [])[:6]:
                        rid_ov = int(r["id"]) if r.get("id") is not None else None
                        fdiag = diagnose_rsi_failure(
                            r,
                            backlog_by_id=ov_bl_by_id,
                            backlog_by_title=ov_bl_by_title,
                            pr_review=ov_pr_map.get(rid_ov) if rid_ov is not None else None,
                        )
                        recent_rsi_runs.append(
                            {
                                "id": r.get("id"),
                                "title": r.get("title"),
                                "slug": r.get("slug"),
                                "status": r.get("status"),
                                "error": r.get("error"),
                                "failure_analysis": fdiag,
                                "builder_backend": r.get("builder_backend"),
                                "ts": r.get("updated_at") or r.get("created_at"),
                            }
                        )
            except Exception:
                pass

        recent_arena: list[dict[str, Any]] = []
        try:
            ar_inst = _resolve_simulation_arena(wctx)
            if ar_inst is not None and hasattr(ar_inst, "list_runs"):
                for ar in (ar_inst.list_runs(limit=3) or [])[:3]:
                    recent_arena.append(
                        {
                            "id": ar.get("id"),
                            "target": ar.get("target"),
                            "verdict": ar.get("verdict"),
                            "probe_passed": ar.get("probe_passed"),
                            "confidence": ar.get("confidence"),
                        }
                    )
        except Exception:
            pass

        auto_inst = _get_celestia_autonomy(wctx)
        auto_st = auto_inst.get_status() if (auto_inst is not None and hasattr(auto_inst, "get_status")) else {}
        rag_chunks = 0
        rag_files = 0
        try:
            idx_inst = _resolve_indexer(wctx)
            if idx_inst is not None and hasattr(idx_inst, "get_status"):
                idx_st = idx_inst.get_status() or {}
                rag_chunks = int(idx_st.get("total_chunks") or 0)
                rag_files = int(idx_st.get("total_files") or 0)
        except Exception:
            pass

        conveyor_inst = (
            getattr(wctx.state, "athena_chancellery", None) or getattr(wctx.state, "architect_conveyor", None)
            if wctx.state is not None
            else None
        )
        conveyor_st = (
            await asyncio.to_thread(conveyor_inst.get_status)
            if (conveyor_inst is not None and hasattr(conveyor_inst, "get_status"))
            else None
        )

        darwinian = {
            "open_backlog_count": open_backlog_count,
            "open_backlog": open_backlog_rows,
            "recent_rsi_runs": recent_rsi_runs,
            "recent_arena": recent_arena,
            "work_pulses_count": int(auto_st.get("work_pulses_count") or 0),
            "political_pulses_count": int(auto_st.get("political_pulses_count") or 0),
            "auto_merge_verified_rsi": bool(auto_st.get("auto_merge_verified_rsi", True)),
            "last_royal_tribunal": list(auto_st.get("last_royal_tribunal") or []),
            "rag_chunks": rag_chunks,
            "rag_files": rag_files,
            "conveyor": conveyor_st,
            "athena": conveyor_st,
        }

        return JSONResponse(
            {
                "ok": True,
                "ouroboros": _to_jsonable(ob_st),
                "immune": _to_jsonable(im_st),
                "governor": _to_jsonable(gov_st),
                "sentinel": _to_jsonable(sen_st),
                "darwinian": _to_jsonable(darwinian),
            }
        )

    async def api_ouroboros_cycle(request: Request) -> JSONResponse:
        ob = _resolve_ouroboros_engine(wctx)
        if ob is None:
            return JSONResponse({"ok": False, "error": "OuroborosEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        trigger = str(body.get("trigger") or "manual").strip()
        raw_ws = str(body.get("workspace_path") or body.get("workspace") or "").strip() or None
        ws_root = str(_resolve_workspace_root(wctx, raw_ws))
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None
        jobs = _get_celestia_jobs(wctx)

        async def _execute_cycle(_job_obj: Any = None) -> dict[str, Any]:
            res = ob.run_cycle(trigger=trigger, workspace_path=ws_root)
            if inspect.isawaitable(res):
                res = await res
            st = ob.get_status() if hasattr(ob, "get_status") else {}
            return {"ok": True, "cycle": _to_jsonable(res), "status": _to_jsonable(st)}

        if async_mode:
            job = jobs.create_job(
                "ouroboros",
                run_id=req_run_id,
                label="Ouroboros Metabolism Cycle",
                entity_id="heavenly_principles",
                status_detail="Running 4-phase self-sustaining metabolism...",
            )
            jobs.spawn(job, _execute_cycle)
            return JSONResponse({"ok": True, "accepted": True, "run_id": job.run_id, "kind": "ouroboros", "status": "running"}, status_code=202)

        try:
            out = await _execute_cycle()
            return JSONResponse(out)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_ouroboros_config(request: Request) -> JSONResponse:
        ob = _resolve_ouroboros_engine(wctx)
        if ob is None:
            return JSONResponse({"ok": False, "error": "OuroborosEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        kw: dict[str, Any] = {}
        if "enabled" in body:
            kw["enabled"] = bool(body["enabled"])
        if "cadence_s" in body and body["cadence_s"] is not None:
            try:
                kw["cadence_s"] = _parse_strict_float(body["cadence_s"], field="cadence_s", min_value=60.0)
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        res = ob.configure(**kw) if hasattr(ob, "configure") else {}
        return JSONResponse({"ok": True, "status": _to_jsonable(res)})

    # --- Autonomous Steward (Phase 1: Unprompted System & Human Stewardship on Key-2) ---
    async def api_steward_status(_request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        return JSONResponse({"ok": True, "status": _to_jsonable(st_eng.get_status())})

    async def api_steward_config(request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        cfg_payload = dict(body)
        try:
            for fk in (
                "visual_cooldown_s",
                "cadence_s",
                "dirty_checkpoint_idle_s",
                "handover_min_idle_s",
                "stale_temp_age_hours",
            ):
                if fk in cfg_payload and cfg_payload[fk] is not None:
                    cfg_payload[fk] = _parse_strict_float(cfg_payload[fk], field=fk)
            for ik in ("max_rpm", "daily_call_cap"):
                if ik in cfg_payload and cfg_payload[ik] is not None:
                    cfg_payload[ik] = _parse_strict_int(cfg_payload[ik], field=ik)
            status = st_eng.configure(**cfg_payload)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "status": _to_jsonable(status)})

    async def api_steward_sweep(request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        kind = str(body.get("kind") or "all").strip().lower()
        force = bool(body.get("force", True))
        raw_ws = str(body.get("workspace_path") or body.get("workspace") or "").strip() or None
        ws_root = str(_resolve_workspace_root(wctx, raw_ws)) if raw_ws else None
        res = await st_eng.run_sweep(kind=kind, workspace_path=ws_root, force=force)
        return JSONResponse(_to_jsonable(res))

    async def api_steward_proposal_approve(request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        pid = str(request.path_params.get("proposal_id") or "")
        res = await st_eng.approve_proposal(pid)
        code = 200 if res.get("ok") else 400
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_steward_proposal_dismiss(request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        pid = str(request.path_params.get("proposal_id") or "")
        res = st_eng.dismiss_proposal(pid)
        code = 200 if res.get("ok") else 400
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_steward_action_undo(request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        aid = str(request.path_params.get("action_id") or "")
        res = await st_eng.undo_action(aid)
        code = 200 if res.get("ok") else 400
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_steward_pending_actions(_request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        pending = st_eng.list_pending_actions()
        recent = st_eng.list_recent_undoable_actions(limit=8)
        return JSONResponse(
            {
                "ok": True,
                "actions": _to_jsonable(pending),
                "pending_actions": _to_jsonable(pending),
                "recent_actions": _to_jsonable(recent),
                "count": len(pending),
            }
        )

    async def api_steward_execute_action(request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        action_id = str(body.get("action_id") or body.get("id") or "").strip()
        if not action_id:
            return JSONResponse({"ok": False, "error": "action_id is required"}, status_code=400)
        res = await st_eng.execute_action(action_id)
        code = 200 if res.get("ok") else 400
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_steward_undo_action(request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        action_id = str(body.get("action_id") or body.get("id") or "").strip()
        if not action_id:
            return JSONResponse({"ok": False, "error": "action_id is required"}, status_code=400)
        res = await st_eng.undo_action(action_id)
        code = 200 if res.get("ok") else 400
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_steward_handover_ack(_request: Request) -> JSONResponse:
        st_eng = _get_steward_engine(wctx)
        if st_eng is None:
            return JSONResponse({"ok": False, "error": "StewardEngine unavailable"}, status_code=503)
        res = st_eng.ack_handover()
        return JSONResponse(_to_jsonable(res))

    async def api_steward_user_twin_get(_request: Request) -> JSONResponse:
        twin = _get_user_twin(wctx)
        if twin is None:
            return JSONResponse({"ok": False, "error": "UserTwinEngine unavailable"}, status_code=503)
        return JSONResponse({"ok": True, "status": _to_jsonable(twin.get_status())})

    async def api_steward_user_twin_rules(request: Request) -> JSONResponse:
        twin = _get_user_twin(wctx)
        if twin is None:
            return JSONResponse({"ok": False, "error": "UserTwinEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        action = str(body.get("action") or "").strip().lower()
        if action == "add":
            res = twin.upsert_rule(
                str(body.get("text") or ""),
                domain=str(body.get("domain") or "general"),
                source="workbench_ui",
                pinned=bool(body.get("pinned", False)),
            )
        elif action in ("pin", "unpin"):
            res = twin.pin_rule(str(body.get("id") or ""), pinned=(action == "pin"))
        elif action == "forget":
            res = twin.forget_rule(str(body.get("id") or ""))
        elif action == "reset":
            res = twin.reset()
        else:
            res = {"ok": False, "error": f"Unknown action: {action}"}
        code = 200 if res.get("ok") else 400
        return JSONResponse({"ok": bool(res.get("ok")), "result": _to_jsonable(res), "status": _to_jsonable(twin.get_status())}, status_code=code)

    async def api_immune_status(_request: Request) -> JSONResponse:
        im = _resolve_immune_system(wctx)
        if im is None:
            return JSONResponse({"ok": True, "available": False, "status": {"health_score": 100, "status": "healthy"}})
        st = await asyncio.to_thread(im.get_status) if hasattr(im, "get_status") else {}
        return JSONResponse({"ok": True, "available": True, "status": _to_jsonable(st)})

    async def api_immune_heal(request: Request) -> JSONResponse:
        im = _resolve_immune_system(wctx)
        if im is None:
            return JSONResponse({"ok": False, "error": "ImmuneSystem unavailable"}, status_code=503)
        body = await _json_body(request)
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None
        jobs = _get_celestia_jobs(wctx)

        async def _execute_heal(_job_obj: Any = None) -> dict[str, Any]:
            sig = inspect.signature(im.auto_heal)
            kw: dict[str, Any] = {}
            if "data_dir" in sig.parameters:
                kw["data_dir"] = _v7_data_dir(wctx)
            if "tool_forge" in sig.parameters:
                kw["tool_forge"] = _resolve_tool_forge(wctx)
            if "brain" in sig.parameters:
                kw["brain"] = wctx.brain
            res = im.auto_heal(**kw)
            if inspect.isawaitable(res):
                res = await res
            st = im.get_status() if hasattr(im, "get_status") else {}
            return {"ok": True, "result": _to_jsonable(res), "status": _to_jsonable(st)}

        if async_mode:
            job = jobs.create_job(
                "immune",
                run_id=req_run_id,
                label="Immune Auto-Heal",
                entity_id="death",
                status_detail="Scanning error clusters & applying immune remediation...",
            )
            jobs.spawn(job, _execute_heal)
            return JSONResponse({"ok": True, "accepted": True, "run_id": job.run_id, "kind": "immune", "status": "running"}, status_code=202)

        try:
            out = await _execute_heal()
            return JSONResponse(out)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_governor_status(_request: Request) -> JSONResponse:
        gov = _resolve_compute_governor(wctx)
        if gov is None:
            return JSONResponse({"ok": True, "available": False, "status": {"mode": "balanced", "daily_budget_usd": 5.0}})
        tel = _resolve_telemetry_engine(wctx)
        sig = inspect.signature(gov.get_status)
        st = gov.get_status(telemetry_engine=tel) if "telemetry_engine" in sig.parameters else gov.get_status()
        return JSONResponse({"ok": True, "available": True, "status": _to_jsonable(st)})

    async def api_governor_config(request: Request) -> JSONResponse:
        gov = _resolve_compute_governor(wctx)
        if gov is None:
            return JSONResponse({"ok": False, "error": "ComputeGovernor unavailable"}, status_code=503)
        body = await _json_body(request)
        kw: dict[str, Any] = {}
        if "mode" in body and body["mode"] is not None:
            raw_mode = body["mode"]
            if not isinstance(raw_mode, str) or not raw_mode.strip():
                return JSONResponse({"ok": False, "error": "Invalid mode: expected non-empty string"}, status_code=400)
            kw["mode"] = raw_mode.strip().lower()
        try:
            if "daily_budget_usd" in body and body["daily_budget_usd"] is not None:
                kw["daily_budget_usd"] = _parse_strict_float(
                    body["daily_budget_usd"],
                    field="daily_budget_usd",
                    min_value=0.0,
                )
            res = gov.configure(**kw)
            if isinstance(res, Mapping) and res.get("ok") is False:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": str(res.get("error") or "Invalid governor configuration"),
                        "status": _to_jsonable(res),
                    },
                    status_code=400,
                )
            return JSONResponse({"ok": True, "status": _to_jsonable(res)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_sentinel_run(request: Request) -> JSONResponse:
        sen = _resolve_capability_sentinel(wctx)
        if sen is None:
            return JSONResponse({"ok": False, "error": "CapabilitySentinel unavailable"}, status_code=503)
        body = await _json_body(request)
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None
        jobs = _get_celestia_jobs(wctx)

        async def _execute_sentinel(_job_obj: Any = None) -> dict[str, Any]:
            sig = inspect.signature(sen.run_suite)
            kw: dict[str, Any] = {}
            if "memory_store" in sig.parameters:
                kw["memory_store"] = wctx.memory
            if "indexer" in sig.parameters:
                kw["indexer"] = _resolve_indexer(wctx)
            if "experience_engine" in sig.parameters:
                kw["experience_engine"] = _resolve_experience_engine(wctx)
            if "foresight_engine" in sig.parameters:
                kw["foresight_engine"] = _resolve_foresight_engine(wctx)
            if "prompt_evolver" in sig.parameters:
                kw["prompt_evolver"] = _resolve_prompt_evolver(wctx)
            if "tool_registry" in sig.parameters:
                kw["tool_registry"] = wctx.tools
            if "immune_system" in sig.parameters:
                kw["immune_system"] = _resolve_immune_system(wctx)
            if "bus" in sig.parameters:
                kw["bus"] = wctx.bus
            res = sen.run_suite(**kw)
            if inspect.isawaitable(res):
                res = await res
            hist = sen.get_history(limit=25) if hasattr(sen, "get_history") else {}
            return {"ok": True, "run": _to_jsonable(res), "history": _to_jsonable(hist)}

        if async_mode:
            job = jobs.create_job(
                "sentinel",
                run_id=req_run_id,
                label="Capability Sentinel Benchmark",
                entity_id="death",
                status_detail="Running 6-subsystem Sentinel verification probes...",
            )
            jobs.spawn(job, _execute_sentinel)
            return JSONResponse({"ok": True, "accepted": True, "run_id": job.run_id, "kind": "sentinel", "status": "running"}, status_code=202)

        try:
            out = await _execute_sentinel()
            return JSONResponse(out)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_sentinel_history(request: Request) -> JSONResponse:
        sen = _resolve_capability_sentinel(wctx)
        if sen is None:
            return JSONResponse({"ok": True, "available": False, "latest": None, "trend": [], "runs": []})
        limit = _safe_int_param(request.query_params.get("limit"), default=25, min_value=1, max_value=50)
        hist = sen.get_history(limit=limit)
        hist_d = _to_jsonable(hist) if isinstance(hist, Mapping) else {}
        return JSONResponse({"ok": True, "available": True, **hist_d})

    async def mobile_pwa(_request: Request) -> HTMLResponse:
        return HTMLResponse(_MOBILE_REMOTE_PWA_HTML)

    async def spa_fallback(request: Request) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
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

    # --- v11 The Heavenly Principles, Five Living Shades, Conclave Chronicle & Token Optimizer ---
    def _build_v11_tool_ctx(thread_id: str = "default", workspace_path: str = "") -> Any:
        from core.tools.registry import ToolContext

        eff_trust = normalize_trust_mode(getattr(wctx.state, "trust_mode", "full_auto") if wctx.state is not None else "full_auto")
        eff_ws = str(
            workspace_path
            or (getattr(wctx.state, "active_workspace_path", "") if wctx.state is not None else "")
            or _get_repo_root(wctx)
        ).strip()
        rsi_dep = (
            getattr(wctx.rsi_orchestrator, "deployer", None)
            if wctx.rsi_orchestrator is not None
            else (getattr(wctx.state, "rsi_deployer", None) if wctx.state is not None else None)
        )
        ws_mgr = getattr(wctx.state, "workspace_manager", None) if wctx.state is not None else None
        return ToolContext(
            bus=wctx.bus,
            state=wctx.state,
            memory=wctx.memory,
            brain=wctx.brain,
            global_config=wctx.config or {},
            registry=wctx.tools,
            workspace_manager=ws_mgr,
            rsi_orchestrator=wctx.rsi_orchestrator,
            rsi_deployer=rsi_dep,
            project_orchestrator=wctx.project_orchestrator,
            skill_manager=wctx.skill_manager,
            subagent_manager=wctx.subagent_manager,
            automation_engine=wctx.automation_engine,
            trust_mode=eff_trust,
            active_workspace_path=eff_ws,
            thread_id=thread_id,
        )

    async def api_shades_status(_request: Request) -> JSONResponse:
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        st = hp.get_status()
        opt = _get_token_optimizer(wctx)
        st["token_optimizer"] = opt.get_stats() if opt is not None else None
        auto = _get_celestia_autonomy(wctx)
        st["autonomy"] = auto.get_status() if auto is not None else None
        parl = _get_celestia_parliament(wctx)
        st["parliament"] = parl.get_status() if parl is not None else None
        return JSONResponse(_to_jsonable(st))

    async def api_shades_parliament(_request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        return JSONResponse(_to_jsonable(parl.get_status()))

    async def api_shades_parliament_calculus(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        shade_id = str(request.query_params.get("shade_id") or "").strip()
        if shade_id and shade_id.lower() != "all":
            target_action = str(request.query_params.get("target_action") or "").strip() or None
            target_effect_kind = str(request.query_params.get("target_effect_kind") or "").strip() or None
            target_shade_id = str(request.query_params.get("target_shade_id") or "").strip() or None
            res = parl.evaluate_political_calculus(
                shade_id,
                target_action=target_action,
                target_effect_kind=target_effect_kind,
                target_shade_id=target_shade_id,
            )
            if not res.get("ok"):
                return JSONResponse(_to_jsonable(res), status_code=400)
            return JSONResponse(_to_jsonable({"ok": True, "shade_id": res["shade_id"], "calculus": res}))
        all_calc = parl.get_all_political_calculus()
        return JSONResponse(_to_jsonable({"ok": True, "calculus": all_calc}))

    async def api_shades_parliament_propose(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        sponsor_id = str(body.get("sponsor_id") or "reason").strip()
        title = str(body.get("title") or "").strip()
        clause = str(body.get("clause") or "").strip()
        if not title or not clause:
            return JSONResponse({"ok": False, "error": "title and clause are required"}, status_code=400)
        res = await parl.propose_bill(
            sponsor_id,
            title=title,
            clause=clause,
            rationale=str(body.get("rationale") or "").strip(),
            effect_kind=str(body.get("effect_kind") or "general_statute").strip(),
            effect_params=body.get("effect_params") if isinstance(body.get("effect_params"), Mapping) else {},
            auto_vote=bool(body.get("auto_vote", True)),
            auto_throne_review=bool(body.get("auto_throne_review", False)),
            brain=wctx.brain,
        )
        code = 200 if res.get("ok") else (429 if res.get("cooldown_blocked") else (403 if res.get("denied") else 400))
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_shades_parliament_vote(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        bill_id = str(request.path_params.get("bill_id") or "").strip()
        body = await _json_body(request)
        voter = str(body.get("voter_shade_id") or body.get("shade_id") or "").strip()
        vote = str(body.get("vote") or "aye").strip()
        if not bill_id or not voter:
            return JSONResponse({"ok": False, "error": "bill_id and voter_shade_id are required"}, status_code=400)
        res = await parl.cast_vote(
            bill_id,
            voter,
            vote=vote,
            reason=str(body.get("reason") or "").strip(),
            auto_throne_review=bool(body.get("auto_throne_review", False)),
            brain=wctx.brain,
        )
        code = 200 if res.get("ok") else (404 if res.get("not_found") else (403 if res.get("denied") else 400))
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_shades_parliament_stamp(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        bill_id = str(request.path_params.get("bill_id") or "").strip()
        body = await _json_body(request)
        decision_raw = str(body.get("decision") or "").strip().lower()
        decision = decision_raw if decision_raw in ("approve", "veto") else None
        actor = str(body.get("actor") or "heavenly_principles").strip()
        res = await parl.throne_stamp_bill(
            bill_id,
            decision=decision,
            rationale=str(body.get("rationale") or "").strip(),
            actor=actor,
            brain=wctx.brain,
        )
        code = 200 if res.get("ok") else (404 if res.get("not_found") else (403 if res.get("denied") else 400))
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_shades_parliament_complaint(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        comp_id = str(body.get("complainant_id") or "").strip()
        acc_id = str(body.get("accused_shade_id") or body.get("target_shade_id") or "").strip()
        grievance = str(body.get("grievance") or "").strip()
        if not comp_id or not acc_id or not grievance:
            return JSONResponse({"ok": False, "error": "complainant_id, accused_shade_id, and grievance are required"}, status_code=400)
        res = await parl.file_complaint(
            comp_id,
            acc_id,
            grievance=grievance,
            evidence=str(body.get("evidence") or "").strip(),
            requested_remedy=str(body.get("requested_remedy") or "warn").strip(),
            auto_adjudicate=bool(body.get("auto_adjudicate", True)),
            brain=wctx.brain,
        )
        code = 200 if res.get("ok") else (429 if res.get("cooldown_blocked") else (403 if res.get("denied") else 400))
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_shades_parliament_ruling(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        complaint_id = str(request.path_params.get("complaint_id") or "").strip()
        body = await _json_body(request)
        dec_raw = str(body.get("decision") or "").strip().lower()
        decision = dec_raw if dec_raw else None
        res = await parl.adjudicate_complaint(
            complaint_id,
            decision=decision,
            action_taken=str(body.get("action") or "").strip(),
            rationale=str(body.get("rationale") or "").strip(),
            actor=str(body.get("actor") or "heavenly_principles").strip(),
            brain=wctx.brain,
        )
        code = 200 if res.get("ok") else (404 if res.get("not_found") else (403 if res.get("denied") else 400))
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_shades_parliament_charter(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        sponsor_id = str(body.get("sponsor_id") or "life").strip()
        title = str(body.get("title") or "").strip()
        clause = str(body.get("clause") or "").strip()
        if not title or not clause:
            return JSONResponse({"ok": False, "error": "title and clause are required"}, status_code=400)
        res = await parl.propose_crown_charter(
            sponsor_id,
            title=title,
            clause=clause,
            effect_kind=str(body.get("effect_kind") or "custom_crown_demand").strip(),
            effect_params=body.get("effect_params") if isinstance(body.get("effect_params"), Mapping) else {},
            rationale=str(body.get("rationale") or "").strip(),
            auto_override_if_vetoed=bool(body.get("auto_override_if_vetoed", False)),
            allow_throne_counterplay=bool(body.get("allow_throne_counterplay", True)),
            brain=wctx.brain,
        )
        code = 200 if res.get("ok") else (429 if res.get("cooldown_blocked") else (403 if res.get("denied") else 400))
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_shades_parliament_override(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        bill_id = str(request.path_params.get("bill_id") or "").strip()
        body = await _json_body(request)
        res = await parl.override_throne_veto(
            bill_id,
            caller_id=str(body.get("caller_id") or "user").strip(),
            allow_throne_counterplay=bool(body.get("allow_throne_counterplay", True)),
            counterplay_strategy=str(body.get("counterplay_strategy") or "").strip() or None,
            brain=wctx.brain,
        )
        code = (
            200
            if res.get("ok")
            else (
                429
                if res.get("cooldown_blocked")
                else (404 if res.get("not_found") else (403 if res.get("denied") else 400))
            )
        )
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_shades_parliament_counterplay(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        res = await parl.execute_throne_counterplay(
            strategy=str(body.get("strategy") or "").strip() or None,
            target_shade_id=str(body.get("target_shade_id") or "").strip() or None,
            brain=wctx.brain,
        )
        code = 200 if res.get("ok") else 400
        return JSONResponse(_to_jsonable(res), status_code=code)

    async def api_shades_parliament_sovereign_threat(_request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        return JSONResponse(_to_jsonable(parl.evaluate_sovereign_threat()))

    async def api_shades_parliament_sovereign_baseline(request: Request) -> JSONResponse:
        parl = _get_celestia_parliament(wctx)
        if parl is None:
            return JSONResponse({"ok": False, "error": "CelestiaParliamentEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        run_cap = body.get("per_run_soft_cap_tokens")
        day_cap = body.get("daily_soft_cap_tokens")
        if run_cap is None and day_cap is None:
            return JSONResponse({"ok": False, "error": "Provide per_run_soft_cap_tokens and/or daily_soft_cap_tokens"}, status_code=400)
        try:
            parsed_run_cap = (
                _parse_strict_int(run_cap, field="per_run_soft_cap_tokens")
                if run_cap is not None
                else None
            )
            if parsed_run_cap is not None and parsed_run_cap < 0:
                raise ValueError("Invalid per_run_soft_cap_tokens: must be >= 0")
            parsed_day_cap = (
                _parse_strict_int(day_cap, field="daily_soft_cap_tokens")
                if day_cap is not None
                else None
            )
            if parsed_day_cap is not None and parsed_day_cap < 0:
                raise ValueError("Invalid daily_soft_cap_tokens: must be >= 0")
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        res = parl.configure_sovereign_baseline(
            per_run_soft_cap_tokens=parsed_run_cap,
            daily_soft_cap_tokens=parsed_day_cap,
        )
        return JSONResponse(_to_jsonable({**res, "sovereign_threat": parl.evaluate_sovereign_threat()}))

    async def api_celestia_parliament_bills(request: Request) -> JSONResponse:
        _get_celestia_parliament(wctx)
        auto = _get_celestia_autonomy(wctx)
        if auto is None:
            return JSONResponse({"ok": False, "error": "CelestiaAutonomyEngine unavailable"}, status_code=503)
        stage_param = str(request.query_params.get("stage") or "").strip().lower() or None
        active_only = str(request.query_params.get("active_only") or "").strip().lower() in ("1", "true", "yes")
        raw_limit = request.query_params.get("limit")
        try:
            limit_val = _parse_strict_int(raw_limit, field="limit") if raw_limit is not None and raw_limit != "" else 40
            if limit_val < 1 or limit_val > 80:
                raise ValueError("Invalid limit: must be between 1 and 80")
            res = auto.get_parliament_bills(stage=stage_param, active_only=active_only, limit=limit_val)
            return JSONResponse(_to_jsonable(res))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    async def api_celestia_parliament_amendments(request: Request) -> JSONResponse:
        _get_celestia_parliament(wctx)
        auto = _get_celestia_autonomy(wctx)
        if auto is None:
            return JSONResponse({"ok": False, "error": "CelestiaAutonomyEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        bill_id = str(body.get("bill_id") or "").strip()
        faction = str(body.get("faction") or "").strip().lower()
        clause = str(body.get("clause") or body.get("text") or body.get("proposal") or "").strip()
        title = str(body.get("title") or "").strip()
        proposer_id = str(body.get("proposer_id") or body.get("sponsor_id") or body.get("shade_id") or "user").strip()
        stance = str(body.get("stance") or "compromise").strip().lower()
        if not bill_id or not faction or not clause:
            return JSONResponse({"ok": False, "error": "bill_id, faction, and clause are required"}, status_code=400)
        try:
            res = auto.propose_amendment(
                bill_id,
                faction=faction,
                clause=clause,
                title=title,
                proposer_id=proposer_id,
                stance=stance,
            )
            return JSONResponse(_to_jsonable(res))
        except LookupError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except ValueError as exc:
            msg = str(exc)
            low = msg.lower()
            code = 409 if ("enacted" in low or "exiled" in low) else 400
            return JSONResponse({"ok": False, "error": msg}, status_code=code)
        except RuntimeError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    async def api_shades_economy(request: Request) -> JSONResponse:
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        if request.method == "PATCH":
            body = await _json_body(request)
            try:
                per_run_cap = (
                    _parse_strict_int(body["per_run_soft_cap_tokens"], field="per_run_soft_cap_tokens")
                    if body.get("per_run_soft_cap_tokens") is not None
                    else None
                )
                daily_cap = (
                    _parse_strict_int(body["daily_soft_cap_tokens"], field="daily_soft_cap_tokens")
                    if body.get("daily_soft_cap_tokens") is not None
                    else None
                )
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
            st = hp.configure_soft_caps(
                per_run_soft_cap_tokens=per_run_cap,
                daily_soft_cap_tokens=daily_cap,
            )
            return JSONResponse(_to_jsonable(st))
        return JSONResponse(_to_jsonable(hp.get_economy_status()))

    async def api_shades_economy_bypass(request: Request) -> JSONResponse:
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        body = await _json_body(request)
        shade_id = str(body.get("shade_id") or body.get("requester_shade_id") or "").strip()
        reason = str(body.get("reason") or body.get("rationale") or "").strip()
        if not shade_id or not reason:
            return JSONResponse({"ok": False, "error": "shade_id and reason are required"}, status_code=400)
        try:
            requested_extra = _parse_strict_int(
                body.get("requested_extra_tokens"),
                field="requested_extra_tokens",
                default=180_000,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        res = await hp.request_token_bypass(
            shade_id,
            reason=reason,
            requested_extra_tokens=requested_extra,
            is_essential=bool(body.get("is_essential", False)),
            brain=wctx.brain,
        )
        status_code = 200 if res.get("ok") else 400
        return JSONResponse(_to_jsonable(res), status_code=status_code)

    async def api_shades_invoke(request: Request) -> JSONResponse:
        shade_id = str(request.path_params.get("shade_id") or "").strip()
        from core.rsi.athena.routes import handle_athena_chamber_invoke, is_athena_entity_id

        if is_athena_entity_id(shade_id):
            return await handle_athena_chamber_invoke(
                wctx,
                request,
                jobs=_get_celestia_jobs(wctx),
                to_jsonable=_to_jsonable,
            )
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        body = await _json_body(request)
        task = str(body.get("task") or "").strip()
        if not task:
            return JSONResponse({"ok": False, "error": "task is required"}, status_code=400)
        ws = str(body.get("workspace_path") or "").strip()
        canon_ent = hp.resolve_entity_id(shade_id) if hasattr(hp, "resolve_entity_id") else shade_id.lower()
        if not canon_ent:
            return JSONResponse({"ok": False, "error": f"Unknown shade_id: {shade_id!r}"}, status_code=400)
        default_tid = f"pantheon_chamber_{canon_ent}"
        tid = str(body.get("thread_id") or default_tid).strip() or default_tid
        if tid == "default":
            tid = default_tid
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None
        jobs = _get_celestia_jobs(wctx)
        allow_exiled = bool(body.get("allow_exiled_dialogue", True))
        rec_chamber = bool(body.get("record_chamber", True if canon_ent == "heavenly_principles" else False))
        sov_auth = bool(body.get("sovereign_authorized", False))

        async def _execute_invoke(job_obj: Any) -> dict[str, Any]:
            from core.brain import BrainContext

            tctx = _build_v11_tool_ctx(thread_id=tid, workspace_path=ws)
            bctx = BrainContext(
                surface="chat_window",
                thread_id=tid,
                workspace_path=ws,
                trust_mode=getattr(tctx, "trust_mode", "full_auto"),
                stream_mode=True,
                cancel_event=job_obj.cancel_event,
            )
            jobs._emit(
                "celestia.stream.start",
                {"run_id": job_obj.run_id, "entity_id": canon_ent, "thread_id": tid},
                priority=Priority.HIGH,
            )

            def _on_delta(delta: str) -> None:
                jobs.append_delta(job_obj.run_id, text_delta=delta, entity_id=canon_ent)

            def _on_thinking(delta: str) -> None:
                jobs.append_delta(job_obj.run_id, thinking_delta=delta, entity_id=canon_ent)

            def _on_tool(tool_name: str) -> None:
                jobs.record_tool(job_obj.run_id, tool_name, status="running", entity_id=canon_ent)

            if canon_ent == "heavenly_principles":
                res = await hp.invoke_sovereign(
                    task,
                    brain=wctx.brain,
                    registry=wctx.tools,
                    tool_ctx=tctx,
                    context=bctx,
                    on_text_delta=_on_delta,
                    on_reasoning_delta=_on_thinking,
                    on_tool_start=_on_tool,
                    record_chamber=rec_chamber,
                    cancel_event=job_obj.cancel_event,
                )
            else:
                res = await hp.invoke_shade(
                    shade_id,
                    task,
                    brain=wctx.brain,
                    registry=wctx.tools,
                    tool_ctx=tctx,
                    context=bctx,
                    sovereign_authorized=sov_auth,
                    allow_exiled_dialogue=allow_exiled,
                    record_chamber=rec_chamber,
                    on_text_delta=_on_delta,
                    on_reasoning_delta=_on_thinking,
                    on_tool_start=_on_tool,
                    cancel_event=job_obj.cancel_event,
                )
            out = _to_jsonable(res)
            jobs._emit(
                "celestia.stream.end",
                {
                    "run_id": job_obj.run_id,
                    "entity_id": canon_ent,
                    "reply": out.get("reply", "") if isinstance(out, Mapping) else "",
                    "stance": out.get("stance") if isinstance(out, Mapping) else None,
                    "mood_state": out.get("mood_state") if isinstance(out, Mapping) else None,
                    "model": out.get("model") if isinstance(out, Mapping) else None,
                },
                priority=Priority.HIGH,
            )
            return out if isinstance(out, dict) else {"ok": True, "result": out}

        if async_mode:
            job = jobs.create_job(
                "chamber",
                run_id=req_run_id,
                label=f"{canon_ent} · Chamber",
                entity_id=canon_ent,
                status_detail="Considering your words...",
                partial_data={"entity_id": canon_ent, "task": task[:160]},
            )
            jobs.spawn(job, _execute_invoke)
            return JSONResponse(
                {"ok": True, "accepted": True, "run_id": job.run_id, "kind": "chamber", "entity_id": canon_ent, "status": "running"},
                status_code=202,
            )

        sync_job = jobs.create_job(
            "chamber",
            run_id=req_run_id,
            label=f"{canon_ent} · Chamber",
            entity_id=canon_ent,
            status_detail="Considering your words...",
            emit_started=bool(req_run_id),
        )
        try:
            out = await _execute_invoke(sync_job)
            jobs.finish(sync_job.run_id, out)
            return JSONResponse(out)
        except ValueError as exc:
            jobs.fail(sync_job.run_id, str(exc))
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            jobs.fail(sync_job.run_id, str(exc))
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_shades_conversation(request: Request) -> JSONResponse:
        entity_id = str(request.path_params.get("shade_id") or "").strip()
        from core.rsi.athena.routes import handle_athena_chamber_conversation, is_athena_entity_id

        if is_athena_entity_id(entity_id):
            return await handle_athena_chamber_conversation(wctx, request)
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        try:
            if request.method == "DELETE":
                hp.clear_chamber_conversation(entity_id)
                canon = hp.resolve_entity_id(entity_id) or entity_id
                if wctx.brain is not None and hasattr(wctx.brain, "clear_history"):
                    wctx.brain.clear_history(f"pantheon_chamber_{canon}")
                return JSONResponse({"ok": True, "entity_id": canon, "messages": []})
            msgs = hp.get_chamber_conversation(entity_id)
            canon = hp.resolve_entity_id(entity_id) or entity_id
            return JSONResponse({"ok": True, "entity_id": canon, "messages": _to_jsonable(msgs)})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_shades_dossier(request: Request) -> JSONResponse:
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        shade_id = str(request.path_params.get("shade_id") or "").strip()
        raw_limit = request.query_params.get("limit_interactions")
        limit = 12
        if raw_limit is not None:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                limit = 12
        parl = _get_celestia_parliament(wctx)
        conclave = _get_shade_conclave(wctx)
        auto = _get_celestia_autonomy(wctx)
        try:
            from core.shade_dossier import build_shade_dossier

            dossier = build_shade_dossier(
                shade_id,
                hp=hp,
                parliament=parl,
                conclave=conclave,
                autonomy=auto,
                limit_interactions=limit,
            )
            return JSONResponse(_to_jsonable(dossier))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_celestia_shade_conclaves(request: Request) -> JSONResponse:
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        shade_id = str(request.path_params.get("shade_id") or "").strip()
        raw_limit = request.query_params.get("limit")
        limit = 25
        if raw_limit is not None:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                limit = 25
        conclave = _get_shade_conclave(wctx)
        try:
            from core.shade_dossier import get_shade_conclave_membership

            data = get_shade_conclave_membership(
                shade_id,
                hp=hp,
                conclave=conclave,
                limit=limit,
            )
            return JSONResponse(_to_jsonable(data))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_celestia_shade_influence(request: Request) -> JSONResponse:
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        shade_id = str(request.path_params.get("shade_id") or "").strip()
        conclave_id = str(request.query_params.get("conclave_id") or "").strip() or None
        raw_limit = request.query_params.get("limit")
        limit = 25
        if raw_limit is not None:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                limit = 25
        conclave = _get_shade_conclave(wctx)
        try:
            from core.shade_dossier import get_shade_conclave_membership

            data = get_shade_conclave_membership(
                shade_id,
                hp=hp,
                conclave=conclave,
                limit=limit,
            )
            scores = data["influence_scores"]
            if conclave_id:
                scores = [s for s in scores if s.get("conclave_id") == conclave_id]
            return JSONResponse(
                _to_jsonable(
                    {
                        "ok": True,
                        "shade_id": data["shade_id"],
                        "alias": data["alias"],
                        "name": data["name"],
                        "total_conclaves": data["total_conclaves"],
                        "filtered_conclave_id": conclave_id,
                        "average_influence": data["average_influence"],
                        "latest_influence": data["latest_influence"],
                        "peak_influence": data["peak_influence"],
                        "peak_conclave_id": data["peak_conclave_id"],
                        "influence_trend": data["influence_trend"],
                        "scores": scores,
                    }
                )
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_celestia_throne_summonable_shades(request: Request) -> JSONResponse:
        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        conclave_id = str(request.query_params.get("conclave_id") or "").strip() or None
        return JSONResponse(_to_jsonable(conclave.list_summonable_shades(conclave_id=conclave_id)))

    async def api_celestia_throne_summon_ritual(request: Request) -> JSONResponse:
        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        body = await _json_body(request)
        shade_id = str(body.get("shade_id") or "").strip()
        if not shade_id:
            return JSONResponse({"ok": False, "error": "shade_id is required"}, status_code=400)
        conclave_id = str(body.get("conclave_id") or "").strip() or None
        reason = str(body.get("reason") or "").strip()
        try:
            res = conclave.summon_shade(shade_id, conclave_id=conclave_id, reason=reason)
            res["roster"] = conclave.list_summonable_shades(conclave_id=res["conclave_id"])
            return JSONResponse(_to_jsonable(res))
        except LookupError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except ValueError as exc:
            msg = str(exc)
            low = msg.lower()
            code = 409 if any(k in low for k in ("cooldown", "insufficient", "exiled", "already attending")) else 400
            return JSONResponse({"ok": False, "error": msg}, status_code=code)

    async def api_shades_decree(request: Request) -> JSONResponse:
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        body = await _json_body(request)
        goal = str(body.get("goal") or "").strip()
        if not goal:
            return JSONResponse({"ok": False, "error": "goal is required"}, status_code=400)
        raw_sids = body.get("shade_ids")
        ws = str(body.get("workspace_path") or "").strip()
        tid = str(body.get("thread_id") or "default").strip() or "default"
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None
        eff_decree_id = f"dec_{uuid.uuid4().hex[:8]}"
        from core.shades import DECREE_PIPELINE

        eff_pipeline: list[str] = []
        if isinstance(raw_sids, list) and raw_sids:
            for raw_s in raw_sids:
                c = hp.resolve_shade_alias(str(raw_s)) if hasattr(hp, "resolve_shade_alias") else str(raw_s)
                if c and c not in eff_pipeline:
                    eff_pipeline.append(c)
        if not eff_pipeline:
            eff_pipeline = list(DECREE_PIPELINE)
        jobs = _get_celestia_jobs(wctx)

        async def _execute_decree(job_obj: Any) -> dict[str, Any]:
            tctx = _build_v11_tool_ctx(thread_id=tid, workspace_path=ws)

            def _on_stage_delta(stage_idx: int, shade_id: str, delta: str) -> None:
                jobs.append_delta(job_obj.run_id, text_delta=delta, stage_index=stage_idx, entity_id=shade_id)

            def _on_stage_thinking(stage_idx: int, shade_id: str, delta: str) -> None:
                jobs.append_delta(job_obj.run_id, thinking_delta=delta, stage_index=stage_idx, entity_id=shade_id)

            def _on_stage_tool(stage_idx: int, shade_id: str, tool_name: str) -> None:
                jobs.record_tool(job_obj.run_id, tool_name, status="running", entity_id=shade_id, stage_index=stage_idx)

            if isinstance(raw_sids, list) and raw_sids:
                res = await hp.issue_targeted_decree(
                    [str(s) for s in raw_sids],
                    goal,
                    brain=wctx.brain,
                    registry=wctx.tools,
                    tool_ctx=tctx,
                    sovereign_authorized=True,
                    decree_id=eff_decree_id,
                    run_id=job_obj.run_id,
                    on_stage_delta=_on_stage_delta,
                    on_stage_thinking=_on_stage_thinking,
                    on_stage_tool=_on_stage_tool,
                    cancel_event=job_obj.cancel_event,
                )
            else:
                res = await hp.issue_sovereign_decree(
                    goal,
                    brain=wctx.brain,
                    registry=wctx.tools,
                    tool_ctx=tctx,
                    sovereign_authorized=True,
                    decree_id=eff_decree_id,
                    run_id=job_obj.run_id,
                    on_stage_delta=_on_stage_delta,
                    on_stage_thinking=_on_stage_thinking,
                    on_stage_tool=_on_stage_tool,
                    cancel_event=job_obj.cancel_event,
                )
            return _to_jsonable(res)

        if async_mode:
            steps = [
                {"id": f"stage_{i}_{sid}", "label": sid.capitalize(), "entity_id": sid, "status": "running" if i == 0 else "pending"}
                for i, sid in enumerate(eff_pipeline)
            ]
            job = jobs.create_job(
                "decree",
                run_id=req_run_id,
                label=f"Sovereign Decree · {goal[:42]}",
                entity_id="heavenly_principles",
                steps=steps,
                status_detail=f"Stage 1/{len(eff_pipeline)} · {eff_pipeline[0]}",
                partial_data={
                    "decree_id": eff_decree_id,
                    "goal": goal,
                    "pipeline": eff_pipeline,
                    "stages": [],
                    "active_stage_index": 0,
                    "active_stage_stream_text": "",
                },
            )
            jobs.spawn(job, _execute_decree)
            return JSONResponse(
                {
                    "ok": True,
                    "accepted": True,
                    "run_id": job.run_id,
                    "decree_id": eff_decree_id,
                    "pipeline": eff_pipeline,
                    "kind": "decree",
                    "status": "running",
                },
                status_code=202,
            )

        sync_job = jobs.create_job(
            "decree",
            run_id=req_run_id,
            label=f"Sovereign Decree · {goal[:42]}",
            entity_id="heavenly_principles",
            emit_started=bool(req_run_id),
        )
        try:
            out = await _execute_decree(sync_job)
            jobs.finish(sync_job.run_id, out)
            return JSONResponse(out)
        except Exception as exc:
            jobs.fail(sync_job.run_id, str(exc))
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def api_shades_tribunal(request: Request) -> JSONResponse:
        hp = _get_heavenly_principles(wctx)
        if hp is None:
            return JSONResponse({"ok": False, "error": "HeavenlyPrinciples unavailable"}, status_code=503)
        body = await _json_body(request)
        action = str(body.get("action") or "").strip().lower()
        shade_id = str(body.get("shade_id") or "").strip()
        authority = str(body.get("authority") or "").strip()
        transfer_to = str(body.get("transfer_to") or "").strip() or None
        reason = str(body.get("reason") or "")
        user_override = bool(body.get("user_override", False))
        try:
            edict = None
            trial_result = None
            if action == "commend":
                r = hp.commend_shade(shade_id, reason=reason)
                edict = r.get("edict")
            elif action == "censure":
                r = hp.censure_shade(shade_id, reason=reason, user_override=user_override)
                edict = r.get("edict")
            elif action in ("strip", "transfer"):
                r = hp.strip_authority(shade_id, authority, transfer_to=transfer_to, reason=reason, user_override=user_override)
                edict = r.get("edict")
            elif action == "grant":
                r = hp.grant_authority(shade_id, authority, reason=reason)
                edict = r.get("edict")
            elif action == "exile":
                r = hp.exile_shade(shade_id, reason=reason, user_override=user_override)
                edict = r.get("edict")
            elif action == "pardon":
                r = hp.pardon_shade(shade_id, reason=reason)
                edict = r.get("edict")
            elif action == "redemption_trial":
                async_mode = bool(body.get("async_mode", False))
                req_run_id = str(body.get("run_id") or "").strip() or None
                canon_trial = hp.resolve_shade_alias(shade_id) if hasattr(hp, "resolve_shade_alias") else shade_id
                if not canon_trial:
                    raise ValueError(f"Unknown shade_id: {shade_id!r}")
                if async_mode:
                    jobs = _get_celestia_jobs(wctx)

                    async def _execute_trial(job_obj: Any) -> dict[str, Any]:
                        tr = await hp.run_redemption_trial(
                            shade_id,
                            custom_challenge=body.get("custom_challenge"),
                            reclaim_transferred=bool(body.get("reclaim_transferred", True)),
                            brain=wctx.brain,
                            cancel_event=job_obj.cancel_event,
                        )
                        out_t: dict[str, Any] = {
                            "ok": True,
                            "action": action,
                            "shade_id": canon_trial,
                            "trial_result": _to_jsonable(tr),
                            "status": _to_jsonable(hp.get_status()),
                        }
                        if tr.get("edict") is not None:
                            out_t["edict"] = _to_jsonable(tr.get("edict"))
                        return out_t

                    job = jobs.create_job(
                        "trial",
                        run_id=req_run_id,
                        label=f"Redemption Trial · {canon_trial}",
                        entity_id=canon_trial,
                        status_detail=f"Evaluating Redemption Trial for {canon_trial}...",
                    )
                    jobs.spawn(job, _execute_trial)
                    return JSONResponse(
                        {"ok": True, "accepted": True, "run_id": job.run_id, "kind": "trial", "entity_id": canon_trial, "status": "running"},
                        status_code=202,
                    )
                trial_result = await hp.run_redemption_trial(
                    shade_id,
                    custom_challenge=body.get("custom_challenge"),
                    reclaim_transferred=bool(body.get("reclaim_transferred", True)),
                    brain=wctx.brain,
                )
                edict = trial_result.get("edict")
            elif action == "reset_shade":
                hp.reset_shade(shade_id)
            elif action == "reset_throne":
                hp.reset_throne()
            elif action == "toggle_auto":
                hp.set_auto_tribunal(bool(body.get("enabled", True)))
            else:
                return JSONResponse({"ok": False, "error": f"Unknown tribunal action: {action}"}, status_code=400)
            out: dict[str, Any] = {"ok": True, "action": action, "status": hp.get_status()}
            if edict is not None:
                out["edict"] = edict
            if trial_result is not None:
                out["trial_result"] = trial_result
            return JSONResponse(_to_jsonable(out))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_shades_meetings_list(request: Request) -> JSONResponse:
        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        qp = request.query_params
        sup_raw = qp.get("supervised")
        sup = True if sup_raw in ("1", "true", "yes") else (False if sup_raw in ("0", "false", "no") else None)
        hr = True if qp.get("has_rejections") in ("1", "true", "yes") else None
        hi = True if qp.get("has_interventions") in ("1", "true", "yes") else None
        res = conclave.query_meetings(
            mode=(qp.get("mode") or None),
            shade_id=(qp.get("shade_id") or None),
            supervised=sup,
            has_rejections=hr,
            has_interventions=hi,
            search=str(qp.get("search") or ""),
            limit=_safe_int_param(qp.get("limit"), default=50, min_value=1, max_value=200),
            offset=_safe_int_param(qp.get("offset"), default=0, min_value=0),
        )
        return JSONResponse(_to_jsonable(res))

    async def api_shades_meetings_call(request: Request) -> JSONResponse:
        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        body = await _json_body(request)
        caller_id = str(body.get("caller_id") or "reason")
        raw_invitees = body.get("invitee_ids")
        if raw_invitees is not None and not isinstance(raw_invitees, list):
            return JSONResponse({"ok": False, "error": "invitee_ids must be a list"}, status_code=400)
        invitee_ids = raw_invitees if raw_invitees is not None else ["space", "time"]
        topic = str(body.get("topic") or "Architecture alignment")
        supervised = bool(body.get("supervised", False))
        try:
            max_rounds = _parse_strict_int(
                body.get("max_rounds"),
                field="max_rounds",
                default=3,
                min_value=1,
                max_value=20,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        auto_approve = bool(body.get("auto_approve", False))
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None

        try:
            if async_mode:
                jobs = _get_celestia_jobs(wctx)
                # Synchronously register ActiveMeetingHandle BEFORE returning HTTP 202 so live interventions never 404 (S2)
                handle = conclave.prepare_meeting(
                    caller_id,
                    invitee_ids,
                    topic,
                    supervised=supervised,
                    max_rounds=max_rounds,
                    run_id=req_run_id,
                )
                job = jobs.create_job(
                    "conclave",
                    run_id=req_run_id,
                    label=f"Conclave · {topic[:42]}",
                    entity_id=str(handle.record.get("caller_id") or caller_id),
                    meeting_id=handle.meeting_id,
                    status_detail="Sending invitations & gathering RSVPs...",
                    partial_data={"meeting_id": handle.meeting_id, "topic": topic, "max_rounds": max_rounds},
                )
                handle.run_id = job.run_id

                async def _execute_conclave(job_obj: Any) -> dict[str, Any]:
                    tctx = _build_v11_tool_ctx()
                    mtg = await conclave.call_meeting(
                        caller_id,
                        invitee_ids,
                        topic,
                        supervised=supervised,
                        max_rounds=max_rounds,
                        brain=wctx.brain,
                        registry=wctx.tools,
                        tool_ctx=tctx,
                        auto_approve=auto_approve,
                        prepared_handle=handle,
                        run_id=job_obj.run_id,
                        cancel_event=job_obj.cancel_event,
                    )
                    return {"ok": True, "meeting": _to_jsonable(mtg)}

                jobs.spawn(job, _execute_conclave)
                return JSONResponse(
                    {
                        "ok": True,
                        "accepted": True,
                        "run_id": job.run_id,
                        "meeting_id": handle.meeting_id,
                        "meeting": _to_jsonable(handle.record),
                        "kind": "conclave",
                        "status": "running",
                    },
                    status_code=202,
                )

            tctx = _build_v11_tool_ctx()
            mtg = await conclave.call_meeting(
                caller_id,
                invitee_ids,
                topic,
                supervised=supervised,
                max_rounds=max_rounds,
                brain=wctx.brain,
                registry=wctx.tools,
                tool_ctx=tctx,
                auto_approve=auto_approve,
                run_id=req_run_id,
            )
            return JSONResponse({"ok": True, "meeting": _to_jsonable(mtg)})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_shades_meetings_audience(request: Request) -> JSONResponse:
        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        body = await _json_body(request)
        targets = body.get("target_shade_ids") or ["reason"]
        purpose = str(body.get("purpose") or "counsel")
        agenda = str(body.get("agenda") or "Sovereign review")
        reward_or_disc = body.get("reward_or_discipline")
        auto_approve = bool(body.get("auto_approve", False))
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None

        try:
            if async_mode:
                jobs = _get_celestia_jobs(wctx)
                handle = conclave.prepare_meeting(
                    "heavenly_principles",
                    targets,
                    agenda,
                    supervised=True,
                    max_rounds=2,
                    trigger="audience",
                    purpose=purpose,
                    run_id=req_run_id,
                )
                job = jobs.create_job(
                    "audience",
                    run_id=req_run_id,
                    label=f"Sovereign Audience · {agenda[:38]}",
                    entity_id="heavenly_principles",
                    meeting_id=handle.meeting_id,
                    status_detail="Summoning Shades before The Heavenly Principles...",
                    partial_data={"meeting_id": handle.meeting_id, "topic": agenda, "purpose": purpose, "max_rounds": 2},
                )
                handle.run_id = job.run_id

                async def _execute_audience(job_obj: Any) -> dict[str, Any]:
                    tctx = _build_v11_tool_ctx()
                    mtg = await conclave.convene_sovereign_audience(
                        targets,
                        purpose=purpose,
                        agenda=agenda,
                        reward_or_discipline=reward_or_disc,
                        brain=wctx.brain,
                        registry=wctx.tools,
                        tool_ctx=tctx,
                        auto_approve=auto_approve,
                        prepared_handle=handle,
                        run_id=job_obj.run_id,
                        cancel_event=job_obj.cancel_event,
                    )
                    return {"ok": True, "meeting": _to_jsonable(mtg)}

                jobs.spawn(job, _execute_audience)
                return JSONResponse(
                    {
                        "ok": True,
                        "accepted": True,
                        "run_id": job.run_id,
                        "meeting_id": handle.meeting_id,
                        "meeting": _to_jsonable(handle.record),
                        "kind": "audience",
                        "status": "running",
                    },
                    status_code=202,
                )

            tctx = _build_v11_tool_ctx()
            mtg = await conclave.convene_sovereign_audience(
                targets,
                purpose=purpose,
                agenda=agenda,
                reward_or_discipline=reward_or_disc,
                brain=wctx.brain,
                registry=wctx.tools,
                tool_ctx=tctx,
                auto_approve=auto_approve,
                run_id=req_run_id,
            )
            return JSONResponse({"ok": True, "meeting": _to_jsonable(mtg)})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_shades_meeting_get(request: Request) -> JSONResponse:
        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        mid = str(request.path_params.get("meeting_id") or "").strip()
        mtg = conclave.get_meeting(mid)
        if mtg is None:
            return JSONResponse({"ok": False, "error": f"Meeting '{mid}' not found"}, status_code=404)
        return JSONResponse({"ok": True, "meeting": _to_jsonable(mtg)})

    async def api_shades_meeting_export(request: Request) -> Any:
        from starlette.responses import PlainTextResponse

        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        mid = str(request.path_params.get("meeting_id") or "").strip()
        try:
            md = conclave.export_meeting_markdown(mid)
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Meeting '{mid}' not found"}, status_code=404)
        if request.query_params.get("raw") == "1":
            return PlainTextResponse(md, media_type="text/markdown")
        return JSONResponse({"ok": True, "meeting_id": mid, "filename": f"{mid}.md", "markdown": md})

    async def api_shades_meeting_intervene(request: Request) -> JSONResponse:
        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        mid = str(request.path_params.get("meeting_id") or "").strip()
        body = await _json_body(request)
        act = str(body.get("action") or "statement")
        actor = str(body.get("actor") or "heavenly_principles")
        async_mode = bool(body.get("async_mode", False))
        enforce_now = bool(body.get("enforce_now", False))
        req_run_id = str(body.get("run_id") or "").strip() or None

        is_live_active = mid in getattr(conclave, "_active_meetings", {})
        is_instant_live = is_live_active and act.strip().lower() not in ("approve_accord", "veto_accord", "auto_review_accord")

        if async_mode and not is_instant_live:
            if conclave.get_meeting(mid) is None:
                return JSONResponse({"ok": False, "not_found": True, "error": f"Meeting '{mid}' not found"}, status_code=404)
            jobs = _get_celestia_jobs(wctx)

            async def _execute_intervene(_job_obj: Any) -> dict[str, Any]:
                tctx = _build_v11_tool_ctx()
                res = await conclave.intervene_in_meeting(
                    mid,
                    action=act,
                    actor=actor,
                    target_shade_id=(str(body["target_shade_id"]) if body.get("target_shade_id") else None),
                    authority=(str(body["authority"]) if body.get("authority") else None),
                    transfer_to=(str(body["transfer_to"]) if body.get("transfer_to") else None),
                    statement=str(body.get("statement") or ""),
                    reason=str(body.get("reason") or ""),
                    enforce_now=enforce_now,
                    brain=wctx.brain,
                    registry=wctx.tools,
                    tool_ctx=tctx,
                )
                return _to_jsonable(res)

            job = jobs.create_job(
                "conclave_action",
                run_id=req_run_id,
                label=f"Conclave Action · {act.replace('_', ' ')}",
                entity_id=actor if actor != "user" else None,
                meeting_id=mid,
                status_detail=f"Processing {act.replace('_', ' ')}...",
            )
            jobs.spawn(job, _execute_intervene)
            return JSONResponse(
                {"ok": True, "accepted": True, "run_id": job.run_id, "meeting_id": mid, "kind": "conclave_action", "status": "running"},
                status_code=202,
            )

        tctx = _build_v11_tool_ctx()
        res = await conclave.intervene_in_meeting(
            mid,
            action=act,
            actor=actor,
            target_shade_id=(str(body["target_shade_id"]) if body.get("target_shade_id") else None),
            authority=(str(body["authority"]) if body.get("authority") else None),
            transfer_to=(str(body["transfer_to"]) if body.get("transfer_to") else None),
            statement=str(body.get("statement") or ""),
            reason=str(body.get("reason") or ""),
            enforce_now=enforce_now,
            brain=wctx.brain,
            registry=wctx.tools,
            tool_ctx=tctx,
        )
        if res.get("not_found"):
            return JSONResponse(_to_jsonable(res), status_code=404)
        return JSONResponse(_to_jsonable(res))

    async def api_shades_chronicle(request: Request) -> JSONResponse:
        conclave = _get_shade_conclave(wctx)
        if conclave is None:
            return JSONResponse({"ok": False, "error": "ShadeConclaveManager unavailable"}, status_code=503)
        qp = request.query_params
        events = conclave.get_event_chronicle(
            limit=_safe_int_param(qp.get("limit"), default=100, min_value=1, max_value=500),
            kind=(qp.get("kind") or None),
            shade_id=(qp.get("shade_id") or None),
        )
        return JSONResponse({"ok": True, "events": _to_jsonable(events)})

    async def api_celestia_autonomy_status(_request: Request) -> JSONResponse:
        auto = _get_celestia_autonomy(wctx)
        if auto is None:
            return JSONResponse({"ok": False, "error": "CelestiaAutonomyEngine unavailable"}, status_code=503)
        return JSONResponse({"ok": True, "status": _to_jsonable(auto.get_status())})

    async def api_celestia_autonomy_config(request: Request) -> JSONResponse:
        auto = _get_celestia_autonomy(wctx)
        if auto is None:
            return JSONResponse({"ok": False, "error": "CelestiaAutonomyEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        try:
            oversight_cadence_s = (
                _parse_strict_float(body.get("oversight_cadence_s"), field="oversight_cadence_s", min_value=30.0)
                if "oversight_cadence_s" in body and body.get("oversight_cadence_s") is not None
                else None
            )
            shade_pulse_cadence_s = (
                _parse_strict_float(body.get("shade_pulse_cadence_s"), field="shade_pulse_cadence_s", min_value=30.0)
                if "shade_pulse_cadence_s" in body and body.get("shade_pulse_cadence_s") is not None
                else None
            )
            conclave_cadence_s = (
                _parse_strict_float(body.get("conclave_cadence_s"), field="conclave_cadence_s", min_value=30.0)
                if "conclave_cadence_s" in body and body.get("conclave_cadence_s") is not None
                else None
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        st = auto.configure(
            enabled=body.get("enabled") if "enabled" in body else None,
            tempo_mode=body.get("tempo_mode") if "tempo_mode" in body else None,
            oversight_cadence_s=oversight_cadence_s,
            shade_pulse_cadence_s=shade_pulse_cadence_s,
            conclave_cadence_s=conclave_cadence_s,
            auto_approve_accords=body.get("auto_approve_accords") if "auto_approve_accords" in body else None,
            auto_remediate=body.get("auto_remediate") if "auto_remediate" in body else None,
        )
        return JSONResponse({"ok": True, "status": _to_jsonable(st)})

    async def api_celestia_autonomy_oversight(request: Request) -> JSONResponse:
        auto = _get_celestia_autonomy(wctx)
        if auto is None:
            return JSONResponse({"ok": False, "error": "CelestiaAutonomyEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None

        async def _execute_oversight(_job_obj: Any = None) -> dict[str, Any]:
            rep = await auto.run_sovereign_oversight_cycle(
                trigger=str(body.get("trigger") or "manual"),
                brain=wctx.brain,
                registry=wctx.tools,
                workspace_path=str(body.get("workspace_path") or ""),
            )
            return {"ok": bool(rep.get("ok", True)), "report": _to_jsonable(rep), "status": _to_jsonable(auto.get_status())}

        if async_mode:
            jobs = _get_celestia_jobs(wctx)
            job = jobs.create_job(
                "oversight",
                run_id=req_run_id,
                label="Sovereign Oversight Audit",
                entity_id="heavenly_principles",
                status_detail="Auditing Shade actions, accords & remediation ledger...",
            )
            jobs.spawn(job, _execute_oversight)
            return JSONResponse({"ok": True, "accepted": True, "run_id": job.run_id, "kind": "oversight", "status": "running"}, status_code=202)

        out = await _execute_oversight()
        return JSONResponse(out)

    async def api_celestia_autonomy_pulse(request: Request) -> JSONResponse:
        auto = _get_celestia_autonomy(wctx)
        if auto is None:
            return JSONResponse({"ok": False, "error": "CelestiaAutonomyEngine unavailable"}, status_code=503)
        body = await _json_body(request)
        kind = str(body.get("kind") or "shade").strip().lower()
        async_mode = bool(body.get("async_mode", False))
        req_run_id = str(body.get("run_id") or "").strip() or None

        async def _execute_pulse(_job_obj: Any = None) -> dict[str, Any]:
            if kind == "conclave":
                res = await auto.run_autonomous_conclave_tick(
                    force=True,
                    trigger="manual",
                    event_kind=str(body.get("event_kind") or ""),
                    summary=str(body.get("summary") or ""),
                    caller_id=(str(body["caller_id"]) if body.get("caller_id") else None),
                    invitee_ids=(body.get("invitee_ids") if isinstance(body.get("invitee_ids"), list) else None),
                    brain=wctx.brain,
                    registry=wctx.tools,
                )
            else:
                res = await auto.run_shade_autonomy_tick(
                    force=True,
                    shade_id=(str(body["shade_id"]) if body.get("shade_id") else None),
                    trigger="manual",
                    brain=wctx.brain,
                    registry=wctx.tools,
                )
            return {"ok": bool(res.get("ok", True)), "result": _to_jsonable(res), "status": _to_jsonable(auto.get_status())}

        if async_mode:
            jobs = _get_celestia_jobs(wctx)
            job = jobs.create_job(
                "pulse",
                run_id=req_run_id,
                label="Autonomous Conclave Pulse" if kind == "conclave" else "Shade Autonomy Pulse",
                entity_id=(str(body["shade_id"]) if body.get("shade_id") else "heavenly_principles"),
                status_detail="Triggering autonomous Pantheon pulse...",
            )
            jobs.spawn(job, _execute_pulse)
            return JSONResponse({"ok": True, "accepted": True, "run_id": job.run_id, "kind": "pulse", "status": "running"}, status_code=202)

        out = await _execute_pulse()
        return JSONResponse(out)

    async def api_celestia_blackboard(request: Request) -> JSONResponse:
        auto = _get_celestia_autonomy(wctx)
        if auto is None:
            return JSONResponse({"ok": False, "error": "CelestiaAutonomyEngine unavailable"}, status_code=503)
        if request.method == "POST":
            body = await _json_body(request)
            action = str(body.get("action") or "post").strip().lower()
            actor = str(body.get("author_id") or body.get("actor") or "heavenly_principles").strip()
            if action == "claim":
                it = auto.blackboard.claim(str(body.get("item_id") or ""), actor)
                if it is None:
                    return JSONResponse({"ok": False, "error": "Blackboard item not found"}, status_code=404)
                return JSONResponse({"ok": True, "item": _to_jsonable(it)})
            if action == "resolve":
                it = auto.blackboard.resolve(str(body.get("item_id") or ""), actor, str(body.get("resolution") or ""))
                if it is None:
                    return JSONResponse({"ok": False, "error": "Blackboard item not found"}, status_code=404)
                return JSONResponse({"ok": True, "item": _to_jsonable(it)})
            it = auto.blackboard.post(
                actor,
                str(body.get("title") or "Untitled note"),
                str(body.get("body") or ""),
                kind=str(body.get("kind") or "finding"),
                target_shade_id=(str(body["target_shade_id"]) if body.get("target_shade_id") else None),
                priority=str(body.get("priority") or "normal"),
                workspace_path=str(body.get("workspace_path") or ""),
            )
            return JSONResponse({"ok": True, "item": _to_jsonable(it)})
        qp = request.query_params
        items = auto.blackboard.list_items(
            status=(qp.get("status") or None),
            target_shade_id=(qp.get("target_shade_id") or None),
            kind=(qp.get("kind") or None),
            limit=_safe_int_param(qp.get("limit"), default=40, min_value=1, max_value=200),
        )
        return JSONResponse({"ok": True, "items": _to_jsonable(items)})

    async def api_celestia_audit(request: Request) -> JSONResponse:
        auto = _get_celestia_autonomy(wctx)
        if auto is None:
            return JSONResponse({"ok": False, "error": "CelestiaAutonomyEngine unavailable"}, status_code=503)
        qp = request.query_params
        entries = auto.audit_ledger.list_entries(
            shade_id=(qp.get("shade_id") or None),
            unaudited_only=qp.get("unaudited_only") in ("1", "true", "yes"),
            flagged_only=qp.get("flagged_only") in ("1", "true", "yes"),
            limit=_safe_int_param(qp.get("limit"), default=60, min_value=1, max_value=200),
        )
        reports = auto.audit_ledger.list_oversight_reports(
            limit=_safe_int_param(qp.get("reports_limit"), default=20, min_value=1, max_value=100),
        )
        return JSONResponse({"ok": True, "entries": _to_jsonable(entries), "reports": _to_jsonable(reports)})

    async def api_celestia_jobs(request: Request) -> JSONResponse:
        jobs = _get_celestia_jobs(wctx)
        limit = _safe_int_param(request.query_params.get("limit"), default=40, min_value=1, max_value=100)
        snaps = jobs.snapshot_all(limit=limit)
        conclave = _get_shade_conclave(wctx)
        if conclave is not None:
            for snap in snaps:
                mid = snap.get("meeting_id")
                if mid and snap.get("kind") in ("conclave", "audience") and snap.get("phase") not in ("completed", "cancelled", "errored", "timed_out"):
                    live_mtg = conclave.get_meeting(str(mid))
                    if live_mtg is not None:
                        snap.setdefault("partial_data", {})["meeting"] = _to_jsonable(live_mtg)
        return JSONResponse({"ok": True, "jobs": _to_jsonable(snaps)})

    async def api_celestia_job_cancel(request: Request) -> JSONResponse:
        jobs = _get_celestia_jobs(wctx)
        run_id = str(request.path_params.get("run_id") or "").strip()
        res = jobs.cancel(run_id)
        if res.get("not_found"):
            return JSONResponse(res, status_code=404)
        return JSONResponse(res)

    async def api_token_savings_get(_request: Request) -> JSONResponse:
        opt = _get_token_optimizer(wctx)
        if opt is None:
            return JSONResponse({"ok": False, "error": "TokenOptimizer unavailable"}, status_code=503)
        return JSONResponse({"ok": True, "stats": _to_jsonable(opt.get_stats())})

    async def api_token_savings_patch(request: Request) -> JSONResponse:
        opt = _get_token_optimizer(wctx)
        if opt is None:
            return JSONResponse({"ok": False, "error": "TokenOptimizer unavailable"}, status_code=503)
        body = await _json_body(request)
        stats = opt.configure(
            enabled=body.get("enabled") if "enabled" in body else None,
            prefer_cheapest_for_easy=body.get("prefer_cheapest_for_easy") if "prefer_cheapest_for_easy" in body else None,
            dynamic_schema_pruning=body.get("dynamic_schema_pruning") if "dynamic_schema_pruning" in body else None,
            tool_output_compression=body.get("tool_output_compression") if "tool_output_compression" in body else None,
        )
        return JSONResponse({"ok": True, "stats": _to_jsonable(stats)})

    async def api_rsi_conveyor_get(_request: Request) -> JSONResponse:
        conv = getattr(wctx.state, "architect_conveyor", None) if wctx.state is not None else None
        if conv is None or not hasattr(conv, "get_status"):
            return JSONResponse({"ok": False, "error": "Grand Architect conveyor unavailable"}, status_code=503)
        st = await asyncio.to_thread(conv.get_status)
        return JSONResponse({"ok": True, "conveyor": _to_jsonable(st)})

    async def api_rsi_conveyor_config(request: Request) -> JSONResponse:
        conv = getattr(wctx.state, "architect_conveyor", None) if wctx.state is not None else None
        if conv is None or not hasattr(conv, "update_config"):
            return JSONResponse({"ok": False, "error": "Grand Architect conveyor unavailable"}, status_code=503)
        body = await _json_body(request)
        kw: dict[str, Any] = {}
        for k in (
            "enabled",
            "auto_refill",
            "auto_drain",
            "architect_shade_id",
            "scope_mode",
            "low_watermark",
            "high_watermark",
            "max_parallel_per_wave",
            "reset_circuit_breaker",
        ):
            if k in body and body[k] is not None:
                kw[k] = body[k]
        try:
            st = await asyncio.to_thread(conv.update_config, **kw)
            return JSONResponse({"ok": True, "conveyor": _to_jsonable(st)})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_rsi_conveyor_refill(request: Request) -> JSONResponse:
        conv = getattr(wctx.state, "architect_conveyor", None) if wctx.state is not None else None
        if conv is None or not hasattr(conv, "run_architect_refill"):
            return JSONResponse({"ok": False, "error": "Grand Architect conveyor unavailable"}, status_code=503)
        body = await _json_body(request)
        async_mode = bool(body.get("async_mode", True))
        if async_mode and hasattr(conv, "_spawn_bg"):
            conv._spawn_bg(conv.run_architect_refill(force=True), name="api.conveyor_refill")
            st = await asyncio.to_thread(conv.get_status)
            return JSONResponse({"ok": True, "accepted": True, "conveyor": _to_jsonable(st)}, status_code=202)
        res = await conv.run_architect_refill(force=True)
        st = await asyncio.to_thread(conv.get_status)
        return JSONResponse({"ok": bool(res.get("ok", True)), "result": _to_jsonable(res), "conveyor": _to_jsonable(st)})

    async def api_rsi_conveyor_drain(_request: Request) -> JSONResponse:
        conv = getattr(wctx.state, "architect_conveyor", None) if wctx.state is not None else None
        if conv is None or not hasattr(conv, "drain_next_wave"):
            return JSONResponse({"ok": False, "error": "Grand Architect conveyor unavailable"}, status_code=503)
        res = await conv.drain_next_wave(force=True)
        st = await asyncio.to_thread(conv.get_status)
        return JSONResponse({"ok": bool(res.get("ok", True)), "result": _to_jsonable(res), "conveyor": _to_jsonable(st)})

    async def api_rsi_conveyor_item(request: Request) -> JSONResponse:
        conv = getattr(wctx.state, "architect_conveyor", None) if wctx.state is not None else None
        if conv is None or not hasattr(conv, "manage_item"):
            return JSONResponse({"ok": False, "error": "Grand Architect conveyor unavailable"}, status_code=503)
        try:
            item_id = int(request.path_params.get("item_id", "0"))
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid item_id"}, status_code=400)
        body = await _json_body(request)
        action = str(body.get("action") or "").strip().lower()
        prio = body.get("priority")
        res = await conv.manage_item(item_id, action, priority=int(prio) if prio is not None else None)
        st = await asyncio.to_thread(conv.get_status)
        code = 200 if res.get("ok") else 400
        return JSONResponse({"ok": bool(res.get("ok")), "result": _to_jsonable(res), "conveyor": _to_jsonable(st)}, status_code=code)

    routes: list[Any] = [
        Route("/api/health", api_health, methods=["GET"]),
        Route("/api/bootstrap", api_bootstrap, methods=["GET"]),
        Route("/api/threads", api_list_threads, methods=["GET"]),
        Route("/api/threads", api_create_thread, methods=["POST"]),
        Route("/api/threads/search", api_search_threads, methods=["GET"]),
        Route("/api/threads/{thread_id}", api_update_thread, methods=["PATCH"]),
        Route("/api/threads/{thread_id}", api_delete_thread, methods=["DELETE"]),
        Route("/api/threads/{thread_id}/activate", api_activate_thread, methods=["POST"]),
        Route("/api/threads/{thread_id}/messages", api_thread_messages, methods=["GET"]),
        Route("/api/threads/{thread_id}/artifacts", api_thread_artifacts, methods=["GET"]),
        Route("/api/threads/{thread_id}/truncate", api_truncate_thread, methods=["POST"]),
        Route("/api/threads/{thread_id}/branch", api_branch_thread, methods=["POST"]),
        Route("/api/threads/{thread_id}/clear", api_clear_thread, methods=["POST"]),
        Route("/api/chat/send", api_chat_send, methods=["POST"]),
        Route("/api/chat/cancel", api_chat_cancel, methods=["POST"]),
        Route("/api/chat/upload", api_chat_upload, methods=["POST"]),
        Route("/api/uploads/{thread_id}/{filename}", api_get_upload, methods=["GET"]),
        Route("/api/vision/capture", api_vision_capture, methods=["POST"]),
        Route("/api/workspace/file", api_workspace_file, methods=["GET"]),
        Route("/api/workspace/apply", api_workspace_apply, methods=["POST"]),
        Route("/api/workspace/tree", api_workspace_tree, methods=["GET"]),
        Route("/api/workspace/create", api_workspace_create, methods=["POST"]),
        Route("/api/terminal/exec", api_terminal_exec, methods=["POST"]),
        WebSocketRoute("/ws/terminal", ws_terminal),
        WebSocketRoute("/ws/events", ws_v6_events),
        WebSocketRoute("/ws", ws_avatar_proxy),
        Route("/api/knowledge/status", api_knowledge_status, methods=["GET"]),
        Route("/api/knowledge/index", api_knowledge_index, methods=["POST"]),
        Route("/api/knowledge/search", api_knowledge_search, methods=["POST"]),
        Route("/api/knowledge/folders", api_knowledge_folders, methods=["GET", "POST"]),
        Route("/api/knowledge/folders/{folder_id}", api_knowledge_folder_delete, methods=["DELETE"]),
        Route("/api/teams", api_teams_list, methods=["GET"]),
        Route("/api/teams/run", api_teams_run, methods=["POST"]),
        Route("/api/teams/{run_id}", api_team_detail, methods=["GET"]),
        Route("/api/teams/{run_id}/cancel", api_team_cancel, methods=["POST"]),
        Route("/api/workflows", api_workflows, methods=["GET", "POST"]),
        Route("/api/workflows/runs", api_workflows_runs, methods=["GET"]),
        Route("/api/workflows/{wf_id}", api_workflow_delete, methods=["DELETE"]),
        Route("/api/workflows/{wf_id}/run", api_workflow_run, methods=["POST"]),
        Route("/api/research/run", api_research_run, methods=["POST"]),
        Route("/api/voice/presets", api_voice_presets, methods=["GET"]),
        Route("/api/command-center/overview", api_command_center_overview, methods=["GET"]),
        Route("/api/command-center/activity", api_command_center_activity, methods=["GET"]),
        Route("/api/command-center/activity/stream", api_command_center_activity_stream, methods=["GET"]),
        Route("/brain/warmup-status", api_brain_warmup_status, methods=["GET"]),
        Route("/api/brain/warmup-status", api_brain_warmup_status, methods=["GET"]),
        Route("/brain/warmup", api_brain_warmup_trigger, methods=["POST"]),
        Route("/api/brain/warmup", api_brain_warmup_trigger, methods=["POST"]),
        Route("/api/missions", api_missions, methods=["GET", "POST"]),
        Route("/api/missions/findings", api_mission_findings, methods=["GET"]),
        Route("/api/missions/findings/{finding_id}/ack", api_mission_finding_ack, methods=["POST"]),
        Route("/api/missions/{mission_id}", api_mission_item, methods=["PATCH", "DELETE"]),
        Route("/api/missions/{mission_id}/run", api_mission_run_now, methods=["POST"]),
        Route("/api/forge/tools", api_forge_tools, methods=["GET", "POST"]),
        Route("/api/forge/tools/{name}", api_forge_tool_item, methods=["GET", "PATCH", "DELETE"]),
        Route("/api/forge/tools/{name}/test", api_forge_tool_test, methods=["POST"]),
        Route("/api/experience/graph", api_experience_graph, methods=["GET"]),
        Route("/api/experience/playbooks", api_experience_playbooks, methods=["GET"]),
        Route("/api/experience/fixes", api_experience_fixes, methods=["GET"]),
        Route("/api/experience/search", api_experience_search, methods=["POST"]),
        Route("/api/council/deliberate", api_council_deliberate, methods=["POST"]),
        Route("/api/checkpoints", api_checkpoints, methods=["GET", "POST"]),
        Route("/api/checkpoints/{ckpt_id}/diff", api_checkpoint_diff, methods=["GET"]),
        Route("/api/checkpoints/{ckpt_id}/restore", api_checkpoint_restore, methods=["POST"]),
        Route("/api/checkpoints/{ckpt_id}", api_checkpoint_delete, methods=["DELETE"]),
        Route("/api/recall/timeline", api_recall_timeline, methods=["GET"]),
        Route("/api/recall/search", api_recall_search, methods=["GET"]),
        Route("/api/recall/clipboard", api_recall_clipboard, methods=["GET"]),
        Route("/api/recall/summary", api_recall_summary, methods=["GET"]),
        Route("/api/recall/snapshot", api_recall_snapshot, methods=["POST"]),
        Route("/api/apps", api_apps, methods=["GET", "POST"]),
        Route("/api/apps/{slug}", api_app_item, methods=["GET", "DELETE"]),
        Route("/api/apps/{slug}/state", api_app_state, methods=["GET", "PUT"]),
        Route("/api/plans", api_plans, methods=["GET", "POST"]),
        Route("/api/plans/{plan_id}", api_plan_item, methods=["GET", "DELETE"]),
        Route("/api/plans/{plan_id}/execute", api_plan_execute, methods=["POST"]),
        Route("/api/plans/{plan_id}/tasks/{task_id}/action", api_plan_task_action, methods=["POST"]),
        Route("/api/telemetry/analytics", api_telemetry_analytics, methods=["GET"]),
        Route("/api/telemetry/recommend", api_telemetry_recommend, methods=["POST"]),
        Route("/api/remote/info", api_remote_info, methods=["GET"]),
        Route("/api/remote/config", api_remote_config, methods=["POST"]),
        Route("/api/remote/notify", api_remote_notify, methods=["POST"]),
        Route("/api/celestia/reason", api_celestia_reason, methods=["POST"]),
        Route("/api/celestia/history", api_celestia_history, methods=["GET"]),
        Route("/api/celestia/arena/run", api_celestia_arena_run, methods=["POST"]),
        Route("/api/celestia/arena/history", api_celestia_arena_history, methods=["GET"]),
        Route("/api/celestia/foresight", api_celestia_foresight, methods=["GET"]),
        Route("/api/celestia/foresight/feedback", api_celestia_foresight_feedback, methods=["POST"]),
        Route("/api/celestia/evolver/status", api_celestia_evolver_status, methods=["GET"]),
        Route("/api/celestia/evolver/evolve", api_celestia_evolver_evolve, methods=["POST"]),
        Route("/api/celestia/evolver/rollback", api_celestia_evolver_rollback, methods=["POST"]),
        Route("/api/ouroboros/overview", api_ouroboros_overview, methods=["GET"]),
        Route("/api/ouroboros/cycle", api_ouroboros_cycle, methods=["POST"]),
        Route("/api/ouroboros/config", api_ouroboros_config, methods=["PATCH"]),
        Route("/api/immune/status", api_immune_status, methods=["GET"]),
        Route("/api/immune/heal", api_immune_heal, methods=["POST"]),
        Route("/api/governor/status", api_governor_status, methods=["GET"]),
        Route("/api/governor/config", api_governor_config, methods=["PATCH"]),
        Route("/api/sentinel/run", api_sentinel_run, methods=["POST"]),
        Route("/api/sentinel/history", api_sentinel_history, methods=["GET"]),
        Route("/api/shades/status", api_shades_status, methods=["GET"]),
        Route("/api/shades/economy", api_shades_economy, methods=["GET", "PATCH"]),
        Route("/api/shades/economy/bypass", api_shades_economy_bypass, methods=["POST"]),
        Route("/api/shades/parliament", api_shades_parliament, methods=["GET"]),
        Route("/api/shades/parliament/calculus", api_shades_parliament_calculus, methods=["GET"]),
        Route("/api/shades/parliament/sovereign-threat", api_shades_parliament_sovereign_threat, methods=["GET"]),
        Route("/api/shades/parliament/sovereign-baseline", api_shades_parliament_sovereign_baseline, methods=["PATCH"]),
        Route("/api/shades/parliament/bills", api_shades_parliament_propose, methods=["POST"]),
        Route("/api/shades/parliament/bills/{bill_id}/vote", api_shades_parliament_vote, methods=["POST"]),
        Route("/api/shades/parliament/bills/{bill_id}/stamp", api_shades_parliament_stamp, methods=["POST"]),
        Route("/api/shades/parliament/bills/{bill_id}/override", api_shades_parliament_override, methods=["POST"]),
        Route("/api/shades/parliament/charters", api_shades_parliament_charter, methods=["POST"]),
        Route("/api/shades/parliament/counterplay", api_shades_parliament_counterplay, methods=["POST"]),
        Route("/api/shades/parliament/complaints", api_shades_parliament_complaint, methods=["POST"]),
        Route("/api/shades/parliament/complaints/{complaint_id}/ruling", api_shades_parliament_ruling, methods=["POST"]),
        Route("/api/shades/decree", api_shades_decree, methods=["POST"]),
        Route("/api/shades/tribunal", api_shades_tribunal, methods=["POST"]),
        Route("/api/shades/chronicle", api_shades_chronicle, methods=["GET"]),
        Route("/api/shades/meetings", api_shades_meetings_list, methods=["GET"]),
        Route("/api/shades/meetings/call", api_shades_meetings_call, methods=["POST"]),
        Route("/api/shades/meetings/audience", api_shades_meetings_audience, methods=["POST"]),
        Route("/api/shades/meetings/{meeting_id}", api_shades_meeting_get, methods=["GET"]),
        Route("/api/shades/meetings/{meeting_id}/export", api_shades_meeting_export, methods=["GET"]),
        Route("/api/shades/meetings/{meeting_id}/intervene", api_shades_meeting_intervene, methods=["POST"]),
        Route("/api/shades/{shade_id}/conversation", api_shades_conversation, methods=["GET", "DELETE"]),
        Route("/api/shades/{shade_id}/dossier", api_shades_dossier, methods=["GET"]),
        Route("/api/shades/{shade_id}/invoke", api_shades_invoke, methods=["POST"]),
        Route("/api/celestia/shade/{shade_id}/conclaves", api_celestia_shade_conclaves, methods=["GET"]),
        Route("/api/celestia/shade/{shade_id}/influence", api_celestia_shade_influence, methods=["GET"]),
        Route("/celestia/throne/summonable-shades", api_celestia_throne_summonable_shades, methods=["GET"]),
        Route("/celestia/throne/summon-ritual", api_celestia_throne_summon_ritual, methods=["POST"]),
        Route("/api/celestia/throne/summonable-shades", api_celestia_throne_summonable_shades, methods=["GET"]),
        Route("/api/celestia/throne/summon-ritual", api_celestia_throne_summon_ritual, methods=["POST"]),
        Route("/celestia/parliament/bills", api_celestia_parliament_bills, methods=["GET"]),
        Route("/celestia/parliament/amendments", api_celestia_parliament_amendments, methods=["POST"]),
        Route("/api/celestia/parliament/bills", api_celestia_parliament_bills, methods=["GET"]),
        Route("/api/celestia/parliament/amendments", api_celestia_parliament_amendments, methods=["POST"]),
        Route("/api/celestia/autonomy/status", api_celestia_autonomy_status, methods=["GET"]),
        Route("/api/celestia/autonomy/config", api_celestia_autonomy_config, methods=["PATCH"]),
        Route("/api/celestia/autonomy/oversight", api_celestia_autonomy_oversight, methods=["POST"]),
        Route("/api/celestia/autonomy/pulse", api_celestia_autonomy_pulse, methods=["POST"]),
        Route("/api/celestia/blackboard", api_celestia_blackboard, methods=["GET", "POST"]),
        Route("/api/celestia/audit", api_celestia_audit, methods=["GET"]),
        Route("/api/celestia/jobs", api_celestia_jobs, methods=["GET"]),
        Route("/api/celestia/jobs/{run_id}/cancel", api_celestia_job_cancel, methods=["POST"]),
        Route("/api/telemetry/token-savings", api_token_savings_get, methods=["GET"]),
        Route("/api/telemetry/token-savings", api_token_savings_patch, methods=["PATCH"]),
        Route("/api/steward/status", api_steward_status, methods=["GET"]),
        Route("/api/steward/config", api_steward_config, methods=["PATCH"]),
        Route("/api/steward/sweep", api_steward_sweep, methods=["POST"]),
        Route("/api/steward/proposals/{proposal_id}/approve", api_steward_proposal_approve, methods=["POST"]),
        Route("/api/steward/proposals/{proposal_id}/dismiss", api_steward_proposal_dismiss, methods=["POST"]),
        Route("/api/steward/actions/{action_id}/undo", api_steward_action_undo, methods=["POST"]),
        Route("/api/steward/pending_actions", api_steward_pending_actions, methods=["GET"]),
        Route("/api/steward/execute_action", api_steward_execute_action, methods=["POST"]),
        Route("/api/steward/undo_action", api_steward_undo_action, methods=["POST"]),
        Route("/steward/pending_actions", api_steward_pending_actions, methods=["GET"]),
        Route("/steward/execute_action", api_steward_execute_action, methods=["POST"]),
        Route("/steward/undo_action", api_steward_undo_action, methods=["POST"]),
        Route("/api/steward/handover/ack", api_steward_handover_ack, methods=["POST"]),
        Route("/api/steward/user-twin", api_steward_user_twin_get, methods=["GET"]),
        Route("/api/steward/user-twin/rules", api_steward_user_twin_rules, methods=["POST"]),
        Route("/mobile", mobile_pwa, methods=["GET"]),
        Route("/api/chat/approval", api_chat_approval, methods=["POST"]),
        Route("/api/trust", api_trust, methods=["GET", "POST"]),
        Route("/api/dnd", api_dnd, methods=["GET", "POST"]),
        Route("/api/overlay/compact", api_overlay_compact, methods=["POST"]),
        Route("/api/voice/ptt", api_voice_ptt, methods=["POST"]),
        Route("/api/voice/live", api_voice_live, methods=["POST"]),
        Route("/api/voice/barge_in", api_voice_barge_in, methods=["POST"]),
        Route("/api/models", api_models, methods=["GET"]),
        Route("/api/settings", api_settings, methods=["GET", "POST"]),
        Route("/api/memory", api_memory, methods=["GET", "POST"]),
        Route("/api/memory/replay/{memory_id}", api_memory_replay, methods=["GET"]),
        Route("/api/memory/{mem_id}", api_memory_item, methods=["PATCH", "DELETE"]),
        Route("/api/memory/{mem_id}/restore", api_restore_memory, methods=["POST"]),
        Route("/api/open-loops/{loop_id}/resolve", api_resolve_open_loop, methods=["POST"]),
        Route("/api/automations", api_automations, methods=["GET", "POST"]),
        Route("/api/automations/{aid}", api_automation_item, methods=["PATCH", "DELETE"]),
        Route("/api/automations/{aid}/run", api_automation_run, methods=["POST"]),
        Route("/api/skills", api_skills, methods=["GET", "POST"]),
        Route("/api/skills/{slug}", api_skill_item, methods=["PATCH", "DELETE"]),
        Route("/api/mcp", api_mcp, methods=["GET"]),
        Route("/api/mcp/install", api_mcp_install, methods=["POST"]),
        Route("/api/mcp/servers", api_mcp_add_server, methods=["POST"]),
        Route("/api/mcp/{name}", api_mcp_delete, methods=["DELETE"]),
        Route("/api/events", api_events_ingress, methods=["POST"]),
        Route("/api/runs", api_runs, methods=["GET"]),
        Route("/api/rsi/overview", api_rsi_overview, methods=["GET"]),
        Route("/api/rsi/conveyor", api_rsi_conveyor_get, methods=["GET"]),
        Route("/api/rsi/conveyor/config", api_rsi_conveyor_config, methods=["PATCH"]),
        Route("/api/rsi/conveyor/refill", api_rsi_conveyor_refill, methods=["POST"]),
        Route("/api/rsi/conveyor/drain", api_rsi_conveyor_drain, methods=["POST"]),
        Route("/api/rsi/conveyor/items/{item_id}", api_rsi_conveyor_item, methods=["POST"]),
        *__import__("core.rsi.athena.routes", fromlist=["build_athena_routes"]).build_athena_routes(
            wctx, to_jsonable=_to_jsonable
        ),
        Route("/api/projects/runs/{run_id}/logs", api_project_run_logs, methods=["GET"]),
        Route("/api/projects/runs/{run_id}/diff", api_project_run_diff, methods=["GET"]),
        Route("/api/rsi/runs/{run_id}/diff", api_rsi_run_diff, methods=["GET"]),
        Route("/api/rsi/runs/{run_id}/merge", api_rsi_run_merge, methods=["POST"]),
        Route("/api/rsi/runs/{run_id}/reject", api_rsi_run_reject, methods=["POST"]),
        Route("/api/runs/shell/{task_id}/logs", api_shell_logs, methods=["GET"]),
        Route("/api/runs/{run_id}/cancel", api_cancel_run, methods=["POST"]),
        Route("/api/context/windows", api_context_windows, methods=["GET"]),
        Route("/api/context/tabs", api_context_tabs, methods=["GET"]),
        Route("/api/context/files", api_context_files, methods=["GET"]),
        Route("/api/git/status", api_git_status, methods=["GET"]),
        Route("/api/git/diff", api_git_diff, methods=["GET"]),
        Route("/api/git/push", api_git_push, methods=["POST"]),
    ]

    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        routes.append(Mount("/assets", app=StaticFiles(directory=str(assets_dir)), name="assets"))
    _pkg_entities = Path(__file__).resolve().parent.parent / "web" / "public" / "entities"
    _repo_entities = _get_repo_root(wctx) / "web" / "public" / "entities"
    _dist_entities = dist_dir / "entities"
    entities_dir = next(
        (d for d in (_dist_entities, _repo_entities, _pkg_entities) if d.is_dir()),
        None,
    )
    if entities_dir is not None:
        routes.append(Mount("/entities", app=StaticFiles(directory=str(entities_dir)), name="entities"))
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
        self._warmup_task: asyncio.Task[Any] | None = None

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
            timeout_graceful_shutdown=1,
        )
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._task = asyncio.create_task(self._server.serve(), name="kiri_workbench_http")
        for _ in range(30):
            if getattr(self._server, "started", False) or self._task.done():
                break
            await asyncio.sleep(0.05)
        logger.info("Kiri Workbench HTTP gateway listening on %s", self.url)
        brain = self.wctx.brain or (getattr(self.wctx.state, "brain", None) if self.wctx.state is not None else None)
        if brain is not None and callable(getattr(brain, "prefetch_warmup", None)):
            self._warmup_task = asyncio.create_task(
                _run_workbench_brain_warmup(self.wctx),
                name="kiri_brain_startup_warmup",
            )

    async def stop(self) -> None:
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
            try:
                await self._warmup_task
            except (asyncio.CancelledError, Exception):
                pass
        self._warmup_task = None
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=1.5)
            except TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception):
                    pass
        self._server = None
        self._task = None
