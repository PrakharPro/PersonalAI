from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from core.bus import Event, Priority
from core.personalities import save_persona_settings_file
from core.providers import list_provider_catalog
from core.rsi.config import assert_git_repo_root, is_forbidden_secret_path, sanitize_rsi_text
from core.tools.approval_cards import build_approval_card
from core.tools.policy import normalize_trust_mode
from core.tools.workspace import hidden_window_creationflags, is_reparse_or_junction

logger = logging.getLogger(__name__)

_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MAX_UPLOAD_FILE_BYTES = 20 * 1024 * 1024
_MAX_UPLOAD_REQUEST_BYTES = 25 * 1024 * 1024
_MAX_UPLOAD_FILES = 5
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
        ".sql",
        ".sh",
        ".ps1",
        ".log",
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
    ws_url: str = "ws://127.0.0.1:8765"
    web_dist_dir: Path | None = None
    repo_root: Path | None = None


def _get_repo_root(wctx: WorkbenchContext) -> Path:
    if wctx.repo_root is not None:
        return Path(wctx.repo_root).resolve(strict=False)
    rsi_orch = wctx.rsi_orchestrator
    if rsi_orch is not None:
        orch_root = getattr(rsi_orch, "repo_root", None)
        if orch_root is not None:
            return Path(orch_root).resolve(strict=False)
    return Path(__file__).resolve().parent.parent.resolve(strict=False)


def _get_git_target_branch(wctx: WorkbenchContext) -> str:
    cfg = wctx.config or {}
    rsi_cfg = cfg.get("rsi", {}) if isinstance(cfg.get("rsi"), Mapping) else {}
    branch = str(rsi_cfg.get("target_branch") or "main").strip()
    return branch or "main"


def _is_safe_git_stage_path(rel_path: str) -> bool:
    """Return True if `rel_path` is safe to auto-stage on main (excludes .git, data/, and secrets)."""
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


def _inspect_main_git_status_sync(repo_root: Path, target_branch: str) -> dict[str, Any]:
    root = assert_git_repo_root(repo_root)
    branch_proc = _git_run_sync(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=10.0)
    branch = (branch_proc.stdout or "").strip() if branch_proc.returncode == 0 else ""

    head_proc = _git_run_sync(root, ["rev-parse", "--short", "HEAD"], timeout=10.0)
    head_sha = (head_proc.stdout or "").strip() if head_proc.returncode == 0 else ""

    origin_proc = _git_run_sync(root, ["remote", "get-url", "origin"], timeout=10.0)
    has_origin = origin_proc.returncode == 0

    ahead_count = 0
    behind_count = 0
    if has_origin and head_sha:
        ref_proc = _git_run_sync(root, ["rev-parse", "--verify", f"origin/{target_branch}"], timeout=10.0)
        if ref_proc.returncode == 0:
            lr_proc = _git_run_sync(
                root,
                ["rev-list", "--left-right", "--count", f"HEAD...origin/{target_branch}"],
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

    on_target = branch == target_branch
    return {
        "ok": True,
        "branch": branch,
        "target_branch": target_branch,
        "on_target_branch": on_target,
        "has_origin": has_origin,
        "head_sha": head_sha,
        "dirty_count": len(safe_paths),
        "dirty_files": safe_paths[:50],
        "skipped_sensitive": skipped_sensitive[:50],
        "ahead_count": ahead_count,
        "behind_count": behind_count,
        "can_push": on_target and has_origin and (len(safe_paths) > 0 or ahead_count > 0),
    }


def _commit_and_push_main_sync(
    repo_root: Path,
    target_branch: str,
    commit_message: str | None = None,
) -> tuple[int, dict[str, Any]]:
    root = assert_git_repo_root(repo_root)
    status = _inspect_main_git_status_sync(root, target_branch)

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
            "target_branch": target_branch,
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
    safe_paths: list[str] = []
    skipped_sensitive: list[str] = []
    for p in all_paths:
        if _is_safe_git_stage_path(p):
            safe_paths.append(p)
        else:
            skipped_sensitive.append(p)

    # Stage safe changes in chunks of 100 to avoid Windows command-line length limits.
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

    # Safety belt: ensure no forbidden/sensitive path was pre-staged in the index.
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
            "branch": target_branch,
            "committed": False,
            "commit_sha": commit_sha,
            "commit_message": "",
            "pushed": False,
            "already_up_to_date": True,
            "staged_count": 0,
            "staged_files": [],
            "skipped_sensitive": skipped_sensitive[:50],
            "ahead_before": 0,
            "message": f"Branch '{target_branch}' is already up to date with origin/{target_branch}.",
        }

    push_proc = _git_run_sync(root, ["push", "origin", target_branch], timeout=60.0)
    if push_proc.returncode != 0:
        err = sanitize_rsi_text(push_proc.stderr or push_proc.stdout, max_len=500, single_line=True)
        return 500, {
            "ok": False,
            "error": f"git push failed: {err}",
            "branch": target_branch,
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
        summary_parts.append("pushed to origin/" + target_branch)
    return 200, {
        "ok": True,
        "branch": target_branch,
        "committed": committed,
        "commit_sha": commit_sha,
        "commit_message": commit_msg_used,
        "pushed": True,
        "already_up_to_date": False,
        "staged_count": len(cached_paths),
        "staged_files": cached_paths[:50],
        "skipped_sensitive": skipped_sensitive[:50],
        "ahead_before": ahead_before,
        "message": f"Synced {target_branch} ({', '.join(summary_parts)}) @ {commit_sha}.",
    }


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
    git_push_lock = asyncio.Lock()

    async def _collect_runs() -> dict[str, list[dict[str, Any]]]:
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
            rsi_runs.append(
                {
                    "id": rr_id,
                    "run_id": rr_id,
                    "slug": str(rr.get("slug") or ""),
                    "status": str(rr.get("status") or ""),
                    "phase": str(live_stage or rr.get("status") or "") if is_active_rr else str(rr.get("status") or ""),
                    "summary": str(rr.get("title") or rr.get("slug") or ""),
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
        mq_obj = getattr(rsi_orch, "_merge_queue", None) if rsi_orch is not None else None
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
        if wctx.bus is not None:
            await wctx.bus.publish(
                Event(
                    topic="thread.updated",
                    payload={
                        "thread_id": str(updated["id"]),
                        "title": str(updated.get("title") or ""),
                        "pinned": bool(updated.get("pinned", False)),
                        "workspace_path": str(updated.get("workspace_path") or ""),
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
        if wctx.state is not None:
            wctx.state.active_thread_id = tid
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

    async def api_shell_logs(request: Request) -> JSONResponse:
        from core.tools.shell_tools import get_background_process_manager

        task_id = str(request.path_params.get("task_id") or "").strip()
        logs = get_background_process_manager().get_logs(task_id, max_bytes=32768)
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

    async def api_git_status(_request: Request) -> JSONResponse:
        try:
            payload = await asyncio.to_thread(
                _inspect_main_git_status_sync,
                _get_repo_root(wctx),
                _get_git_target_branch(wctx),
            )
            return JSONResponse(payload)
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": sanitize_rsi_text(exc, max_len=400, single_line=True)},
                status_code=500,
            )

    async def api_git_push(request: Request) -> JSONResponse:
        if git_push_lock.locked():
            return JSONResponse(
                {"ok": False, "error": "A git push is already in progress."},
                status_code=409,
            )
        rsi_orch = wctx.rsi_orchestrator
        mq = getattr(rsi_orch, "merge_queue", None) if rsi_orch is not None else None
        merging_id = getattr(mq, "_merging_run_id", None) if mq is not None else None
        if merging_id is not None:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"RSI merge queue is currently merging run #{merging_id}. Wait for merge to finish.",
                },
                status_code=409,
            )

        body = await _json_body(request)
        custom_msg = str(body.get("message") or "").strip() or None
        async with git_push_lock:
            try:
                status_code, payload = await asyncio.to_thread(
                    _commit_and_push_main_sync,
                    _get_repo_root(wctx),
                    _get_git_target_branch(wctx),
                    custom_msg,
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
                        str(payload.get("message") or "Pushed main branch to origin"),
                    )
                except Exception:
                    logger.debug("Failed to log git_push_main activity", exc_info=True)

            return JSONResponse(payload, status_code=status_code)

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

    routes: list[Any] = [
        Route("/api/health", api_health, methods=["GET"]),
        Route("/api/bootstrap", api_bootstrap, methods=["GET"]),
        Route("/api/threads", api_list_threads, methods=["GET"]),
        Route("/api/threads", api_create_thread, methods=["POST"]),
        Route("/api/threads/{thread_id}", api_update_thread, methods=["PATCH"]),
        Route("/api/threads/{thread_id}", api_delete_thread, methods=["DELETE"]),
        Route("/api/threads/{thread_id}/messages", api_thread_messages, methods=["GET"]),
        Route("/api/threads/{thread_id}/artifacts", api_thread_artifacts, methods=["GET"]),
        Route("/api/threads/{thread_id}/clear", api_clear_thread, methods=["POST"]),
        Route("/api/chat/send", api_chat_send, methods=["POST"]),
        Route("/api/chat/cancel", api_chat_cancel, methods=["POST"]),
        Route("/api/chat/upload", api_chat_upload, methods=["POST"]),
        Route("/api/uploads/{thread_id}/{filename}", api_get_upload, methods=["GET"]),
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
        Route("/api/rsi/overview", api_rsi_overview, methods=["GET"]),
        Route("/api/runs/shell/{task_id}/logs", api_shell_logs, methods=["GET"]),
        Route("/api/runs/{run_id}/cancel", api_cancel_run, methods=["POST"]),
        Route("/api/context/windows", api_context_windows, methods=["GET"]),
        Route("/api/context/tabs", api_context_tabs, methods=["GET"]),
        Route("/api/context/files", api_context_files, methods=["GET"]),
        Route("/api/git/status", api_git_status, methods=["GET"]),
        Route("/api/git/push", api_git_push, methods=["POST"]),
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
