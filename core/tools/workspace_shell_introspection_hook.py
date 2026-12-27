"""Workspace shell introspection hook and command-history ring buffer.

Provides live visibility into persistent PowerShell sessions, active
background shell jobs, and recent executed commands without bloating
``core/tools/shell_tools.py`` or ``core/tools/project_tools.py``.
"""

from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

from core.tools.lab_bench import redact_secrets
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

_RECENT_COMMANDS: deque[dict[str, Any]] = deque(maxlen=64)
_HISTORY_LOCK = threading.Lock()


def _norm_prefix(path_val: Path | str | None) -> str:
    if path_val is None or not str(path_val).strip():
        return ""
    resolved = str(Path(str(path_val)).resolve(strict=False))
    return os.path.normcase(resolved).rstrip("\\/")


def _matches_workspace(candidate_cwd: str, ws_prefix: str) -> bool:
    if not ws_prefix:
        return True
    if not candidate_cwd:
        return False
    norm_cwd = os.path.normcase(str(Path(candidate_cwd).resolve(strict=False))).rstrip("\\/")
    if norm_cwd == ws_prefix:
        return True
    return norm_cwd.startswith(ws_prefix + os.sep)


def record_shell_command(
    *,
    command: str,
    shell: str,
    cwd: str,
    thread_id: str = "default",
    exit_code: int | None = None,
    duration_ms: int = 0,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Record a redacted shell command invocation into the bounded ring buffer."""
    redacted_cmd = str(redact_secrets(str(command or "")))[:240]
    entry: dict[str, Any] = {
        "command": redacted_cmd,
        "shell": str(shell or "powershell").strip().lower(),
        "cwd": str(cwd or ""),
        "thread_id": str(thread_id or "default").strip() or "default",
        "exit_code": exit_code,
        "duration_ms": max(0, int(duration_ms or 0)),
        "timed_out": bool(timed_out),
        "timestamp": time.time(),
    }
    with _HISTORY_LOCK:
        _RECENT_COMMANDS.append(entry)
    return dict(entry)


def shell_session_snapshot(
    *,
    workspace_root: Path | str | None = None,
    thread_id: str | None = None,
    include_bg_jobs: bool = True,
    include_recent_commands: bool = True,
    limit: int = 20,
) -> dict[str, Any]:
    """Return a live, secret-redacted snapshot of shell sessions, bg jobs, and recent commands."""
    from core.tools.shell_tools import _PERSISTENT_SHELLS, get_background_process_manager

    eff_limit = max(1, min(100, int(limit or 20)))
    ws_prefix = _norm_prefix(workspace_root)
    eff_tid = str(thread_id).strip() if thread_id is not None and str(thread_id).strip() else None

    sessions: list[dict[str, Any]] = []
    raw_sessions = getattr(_PERSISTENT_SHELLS, "_sessions", {})
    for tid, sess in list(raw_sessions.items()):
        if eff_tid is not None and str(tid) != eff_tid:
            continue
        sess_cwd = str(getattr(sess, "cwd", "") or "")
        if not _matches_workspace(sess_cwd, ws_prefix):
            continue
        proc = getattr(sess, "proc", None)
        alive = bool(getattr(sess, "alive", proc is not None and getattr(proc, "returncode", None) is None))
        sessions.append(
            {
                "thread_id": str(tid),
                "pid": getattr(proc, "pid", None),
                "exe": str(getattr(sess, "exe", "") or ""),
                "cwd": sess_cwd,
                "alive": alive,
                "returncode": getattr(proc, "returncode", None),
                "busy": bool(getattr(sess, "_active_token", None)),
            }
        )
        if len(sessions) >= eff_limit:
            break

    bg_jobs: list[dict[str, Any]] = []
    if include_bg_jobs:
        bg_mgr = get_background_process_manager()
        for item in bg_mgr.list_all():
            item_tid = str(item.get("thread_id") or "")
            item_cwd = str(item.get("cwd") or "")
            if eff_tid is not None and item_tid != eff_tid:
                continue
            if not _matches_workspace(item_cwd, ws_prefix):
                continue
            bg_jobs.append(
                {
                    "task_id": item.get("task_id"),
                    "pid": item.get("pid"),
                    "shell": item.get("shell"),
                    "command": str(redact_secrets(str(item.get("command") or "")))[:160],
                    "cwd": item_cwd,
                    "thread_id": item_tid,
                    "running": bool(item.get("running")),
                    "status": item.get("status"),
                    "exit_code": item.get("exit_code"),
                    "stdout_tail": str(item.get("stdout_tail") or "")[-400:],
                    "stderr_tail": str(item.get("stderr_tail") or "")[-400:],
                }
            )
            if len(bg_jobs) >= eff_limit:
                break

    recent_commands: list[dict[str, Any]] = []
    if include_recent_commands:
        with _HISTORY_LOCK:
            snapshot_hist = list(reversed(_RECENT_COMMANDS))
        for rec in snapshot_hist:
            if eff_tid is not None and rec.get("thread_id") != eff_tid:
                continue
            if not _matches_workspace(str(rec.get("cwd") or ""), ws_prefix):
                continue
            recent_commands.append(dict(rec))
            if len(recent_commands) >= eff_limit:
                break

    alive_sessions = sum(1 for s in sessions if s.get("alive"))
    running_bg = sum(1 for j in bg_jobs if j.get("running"))
    payload: dict[str, Any] = {
        "ok": True,
        "timestamp": time.time(),
        "host_pid": os.getpid(),
        "host_cwd": str(Path.cwd().resolve(strict=False)),
        "platform": sys.platform,
        "python_executable": sys.executable,
        "workspace_filter": str(workspace_root) if workspace_root else None,
        "thread_filter": eff_tid,
        "sessions": sessions,
        "background_jobs": bg_jobs,
        "recent_commands": recent_commands,
        "summary": {
            "persistent_session_count": len(sessions),
            "alive_session_count": alive_sessions,
            "bg_job_count": len(bg_jobs),
            "running_bg_job_count": running_bg,
            "recent_command_count": len(recent_commands),
        },
    }
    return redact_secrets(payload)


def register_shell_introspection_tool(registry: ToolRegistry) -> None:
    """Idempotently register ``shell_session_snapshot`` as a READ_ONLY introspection tool."""
    if registry.get("shell_session_snapshot") is not None:
        return

    async def _handle_snapshot(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_ws = args.get("workspace_root") or getattr(ctx, "active_workspace_path", None) or None
        raw_tid = args.get("thread_id")
        try:
            limit = max(1, min(100, int(args.get("limit") or 20)))
        except (TypeError, ValueError):
            limit = 20
        snap = shell_session_snapshot(
            workspace_root=raw_ws,
            thread_id=str(raw_tid) if raw_tid is not None else None,
            include_bg_jobs=bool(args.get("include_bg_jobs", True)),
            include_recent_commands=bool(args.get("include_recent_commands", True)),
            limit=limit,
        )
        summary = snap.get("summary") or {}
        return ToolResult(
            ok=True,
            output=json.dumps(snap, ensure_ascii=False),
            summary=(
                f"shell snapshot: {summary.get('alive_session_count', 0)} session(s), "
                f"{summary.get('running_bg_job_count', 0)} bg job(s), "
                f"{summary.get('recent_command_count', 0)} recent cmd(s)"
            ),
            is_dev_tool=True,
        )

    registry.register(
        ToolSpec(
            name="shell_session_snapshot",
            description=(
                "Inspect live workspace shell sessions, running background jobs, "
                "and recent redacted command executions."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "workspace_root": {"type": ["string", "null"], "description": "Optional workspace path prefix filter."},
                    "thread_id": {"type": ["string", "null"], "description": "Optional thread_id filter."},
                    "include_bg_jobs": {"type": ["boolean", "null"], "description": "Include background job metadata (default true)."},
                    "include_recent_commands": {"type": ["boolean", "null"], "description": "Include recent redacted commands (default true)."},
                    "limit": {"type": ["integer", "null"], "description": "Max entries per section (1..100, default 20)."},
                },
                "required": [],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_snapshot,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="shell",
        )
    )
