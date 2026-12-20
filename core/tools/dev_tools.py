from __future__ import annotations

import asyncio
from collections.abc import Sequence
import json
import os
from pathlib import Path
import re
from typing import Any

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import (
    WorkspaceAmbiguityError,
    WorkspaceManager,
    WorkspaceSecurityError,
    build_subprocess_env,
    hidden_window_creationflags,
)

_ERROR_LINE_RE = re.compile(
    r"(Traceback \(most recent call last\)|SCRIPT ERROR:|ERROR:|Exception in thread|Caused by:|^\s*File \".*\", line \d+|^\s*\w*(?:Error|Exception):)",
    flags=re.IGNORECASE,
)
_RSI_WORKSPACE_ALIAS_RE = re.compile(r"^rsi(?:_run_|:)(\d+)$", flags=re.IGNORECASE)
_PROJECT_WORKSPACE_ALIAS_RE = re.compile(r"project_(\d{1,9})", flags=re.IGNORECASE)


def _clamp_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _get_workspace_manager(ctx: ToolContext) -> WorkspaceManager:
    mgr = getattr(ctx, "workspace_manager", None)
    if isinstance(mgr, WorkspaceManager):
        return mgr
    return WorkspaceManager.from_global_config(ctx.global_config)


async def _resolve_workspace_and_manager(
    ws_arg: Any,
    ctx: ToolContext,
) -> tuple[WorkspaceManager, str | None]:
    """Resolve workspace manager and alias, supporting direct paths, active workspace, `rsi_run_<id>`, and `project_<id>`."""
    ws_str = str(ws_arg).strip() if ws_arg is not None else ""
    if not ws_str:
        active_ws = str(getattr(ctx, "active_workspace_path", "") or "").strip()
        if active_ws:
            cand_active = Path(os.path.expandvars(os.path.expanduser(active_ws))).resolve(strict=False)
            if cand_active.is_dir():
                base_mgr = _get_workspace_manager(ctx)
                return (
                    WorkspaceManager(
                        {"active": cand_active},
                        default_workspace="active",
                        log_globs=base_mgr.log_globs,
                        project_root=cand_active,
                    ),
                    "active",
                )
    if ws_str and (ws_str.startswith("~") or Path(os.path.expandvars(os.path.expanduser(ws_str))).is_absolute()):
        direct_dir = Path(os.path.expandvars(os.path.expanduser(ws_str))).resolve(strict=False)
        if direct_dir.is_dir():
            base_mgr = _get_workspace_manager(ctx)
            return (
                WorkspaceManager(
                    {"direct": direct_dir},
                    default_workspace="direct",
                    log_globs=base_mgr.log_globs,
                    project_root=direct_dir,
                ),
                "direct",
            )

    m = _RSI_WORKSPACE_ALIAS_RE.fullmatch(ws_str) if ws_str else None
    if not m:
        pm = _PROJECT_WORKSPACE_ALIAS_RE.fullmatch(ws_str) if ws_str else None
        if not pm:
            return _get_workspace_manager(ctx), (ws_str or None)

        pid = int(pm.group(1))
        mem = getattr(ctx, "memory", None)
        if mem is None or not hasattr(mem, "get_project"):
            raise WorkspaceSecurityError(f"Projects ledger unavailable to resolve workspace {ws_str!r}.")
        proj = await asyncio.to_thread(mem.get_project, pid)
        if proj is None:
            raise WorkspaceSecurityError(f"Unknown project #{pid} for workspace {ws_str!r}.")
        proj_path = Path(str(proj["abs_path"])).resolve(strict=False)
        if not proj_path.is_dir():
            raise FileNotFoundError(f"Project #{pid} directory not found: {proj_path}")
        alias = f"project_{pid}"
        base_mgr = _get_workspace_manager(ctx)
        proj_mgr = WorkspaceManager(
            {alias: proj_path},
            default_workspace=alias,
            log_globs=base_mgr.log_globs,
            project_root=proj_path,
        )
        return proj_mgr, alias

    rid = int(m.group(1))
    mem = getattr(ctx, "memory", None)
    if mem is None or not hasattr(mem, "get_rsi_run"):
        raise WorkspaceSecurityError(f"RSI ledger unavailable to resolve workspace {ws_str!r}.")
    run = await asyncio.to_thread(mem.get_rsi_run, rid)
    if run is None:
        raise WorkspaceSecurityError(f"Unknown RSI run #{rid} for workspace {ws_str!r}.")

    raw_wt = str(run.get("worktree_path") or "").strip()
    if not raw_wt:
        raise WorkspaceSecurityError(f"RSI run #{rid} has no active worktree path.")
    wt_path = Path(raw_wt).resolve(strict=False)
    if not wt_path.is_dir():
        raise WorkspaceSecurityError(f"RSI run #{rid} worktree path is missing.")

    alias = f"rsi_run_{rid}"
    base_mgr = _get_workspace_manager(ctx)
    wt_mgr = WorkspaceManager(
        {alias: wt_path},
        default_workspace=alias,
        log_globs=base_mgr.log_globs,
        project_root=wt_path,
    )
    return wt_mgr, alias


async def _run_exec(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float = 15.0,
) -> tuple[int, str, str, bool]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=build_subprocess_env(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **hidden_window_creationflags(),
    )
    timed_out = False
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        timed_out = True
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        out_b, err_b = await proc.communicate()
    rc = int(proc.returncode if proc.returncode is not None else -1)
    return (
        rc,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
        timed_out,
    )


async def _handle_dev_git_status_diff(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace") or args.get("cwd")
    path_arg = args.get("path")
    staged = bool(args.get("staged", False))
    max_lines = _clamp_int(args.get("max_lines"), default=250, minimum=10, maximum=1000)

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        if path_arg is not None and str(path_arg).strip():
            alias, root, target = mgr.resolve_safe_path(
                eff_ws,
                str(path_arg),
                state=ctx.state,
                must_exist=False,
            )
            try:
                rel_posix = target.relative_to(root).as_posix()
            except ValueError:
                rel_posix = str(target)
            path_args = ["--", rel_posix]
        else:
            alias, root = mgr.resolve_workspace(eff_ws, state=ctx.state)
            path_args = []
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"blocked: {exc}")

    rc_s, status_out, status_err, to_s = await _run_exec(
        ["git", "status", "--short", "--branch", *path_args],
        cwd=root,
    )
    if to_s:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "git status timed out"}), summary="git status timeout")
    if rc_s != 0:
        err_msg = (status_err or status_out).strip() or f"git status failed ({rc_s})"
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": err_msg}), summary="git status failed")

    diff_cmd = ["git", "diff", "--no-color"]
    if staged:
        diff_cmd.append("--cached")
    diff_cmd.extend(path_args)

    rc_d, diff_out, diff_err, to_d = await _run_exec(diff_cmd, cwd=root)
    if to_d:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "git diff timed out"}), summary="git diff timeout")
    if rc_d != 0:
        err_msg = (diff_err or diff_out).strip() or f"git diff failed ({rc_d})"
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": err_msg}), summary="git diff failed")

    status_lines = status_out.splitlines()
    diff_lines = diff_out.splitlines()
    truncated = len(diff_lines) > max_lines
    if truncated:
        diff_lines = diff_lines[:max_lines]

    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "workspace": alias,
                "staged": staged,
                "status": "\n".join(status_lines),
                "diff": "\n".join(diff_lines),
                "diff_truncated": truncated,
            },
            ensure_ascii=False,
        ),
        summary=f"git status/diff ({alias}, {len(status_lines)} status lines)",
        is_dev_tool=True,
    )


async def _handle_dev_git_log(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace") or args.get("cwd")
    path_arg = args.get("path")
    limit = _clamp_int(args.get("limit"), default=15, minimum=1, maximum=100)

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        if path_arg is not None and str(path_arg).strip():
            alias, root, target = mgr.resolve_safe_path(
                eff_ws,
                str(path_arg),
                state=ctx.state,
                must_exist=False,
            )
            try:
                rel_p = target.relative_to(root).as_posix()
            except ValueError:
                rel_p = str(target)
            path_args = ["--", rel_p]
        else:
            alias, root = mgr.resolve_workspace(eff_ws, state=ctx.state)
            path_args = []
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"blocked: {exc}")

    rc, out, err, timed_out = await _run_exec(
        ["git", "log", "--oneline", "--no-color", "-n", str(limit), *path_args],
        cwd=root,
    )
    if timed_out:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "git log timed out"}), summary="git log timeout")
    if rc != 0:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": (err or out).strip()}), summary="git log failed")

    commits = [line for line in out.splitlines() if line.strip()]
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "workspace": alias, "commits": commits}, ensure_ascii=False),
        summary=f"git log ({alias}, {len(commits)} commits)",
        is_dev_tool=True,
    )


async def _handle_git_inspect(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mode = str(args.get("mode") or "status_diff").strip().lower()
    if mode == "status_diff":
        return await _handle_dev_git_status_diff(args, ctx)
    if mode == "log":
        return await _handle_dev_git_log(args, ctx)

    ws_arg = args.get("workspace") or args.get("cwd")
    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        alias, root = mgr.resolve_workspace(eff_ws, state=ctx.state)
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"blocked: {exc}")

    if mode == "branches":
        rc, out, err, _ = await _run_exec(["git", "branch", "-vv", "--no-color"], cwd=root)
        return ToolResult(
            ok=rc == 0,
            output=json.dumps({"ok": rc == 0, "workspace": alias, "branches": out if rc == 0 else err}, ensure_ascii=False),
            summary=f"git branches ({alias})",
            is_dev_tool=True,
        )
    if mode == "show":
        ref = str(args.get("ref") or "HEAD").strip() or "HEAD"
        max_lines = _clamp_int(args.get("max_lines"), default=250, minimum=10, maximum=1000)
        rc, out, err, _ = await _run_exec(["git", "show", "--stat", "--patch", "--no-color", ref], cwd=root)
        lines = out.splitlines()
        return ToolResult(
            ok=rc == 0,
            output=json.dumps(
                {
                    "ok": rc == 0,
                    "workspace": alias,
                    "ref": ref,
                    "output": "\n".join(lines[:max_lines]) if rc == 0 else err,
                    "truncated": len(lines) > max_lines,
                },
                ensure_ascii=False,
            ),
            summary=f"git show {ref} ({alias})",
            is_dev_tool=True,
        )
    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unsupported git_inspect mode: {mode!r}"}), summary="invalid git mode")


async def _handle_dev_read_file_slice(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace")
    rel_path = str(args.get("rel_path") or "")
    start_line = _clamp_int(args.get("start_line"), default=1, minimum=1, maximum=1_000_000)
    end_line = _clamp_int(args.get("end_line"), default=start_line + 199, minimum=start_line, maximum=start_line + 399)
    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        alias, root, target = mgr.resolve_safe_path(eff_ws, rel_path, state=ctx.state, must_exist=True)
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"blocked: {exc}")

    if not target.is_file():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Target is not a regular file."}), summary="not a file")

    def _read_slice() -> tuple[bool, dict[str, Any]]:
        raw = target.read_bytes()
        if b"\x00" in raw[:4096]:
            return False, {"ok": False, "error": "Binary file cannot be displayed as text slice."}
        all_lines = raw.decode("utf-8", errors="replace").splitlines()
        total = len(all_lines)
        eff_start = min(start_line, max(1, total))
        eff_end = min(end_line, total)
        numbered = (
            [f"{lineno:4d} | {all_lines[lineno - 1]}" for lineno in range(eff_start, eff_end + 1)]
            if total > 0
            else []
        )
        try:
            rel_out = target.relative_to(root).as_posix()
        except ValueError:
            rel_out = str(target)
        return True, {
            "ok": True,
            "workspace": alias,
            "rel_path": rel_out,
            "start_line": eff_start if total else 0,
            "end_line": eff_end,
            "total_lines": total,
            "content": "\n".join(numbered),
        }

    ok, payload = await asyncio.to_thread(_read_slice)
    return ToolResult(
        ok=ok,
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"read {rel_path} L{start_line}-{end_line}" if ok else "read failed",
        is_dev_tool=True,
    )


async def _handle_dev_search_code(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    from core.tools.code_intel_tools import _handle_code_search

    return await _handle_code_search(
        {
            "pattern": args.get("query") or "",
            "workspace": args.get("workspace"),
            "file_glob": args.get("glob"),
            "fixed_strings": True,
            "max_hits": args.get("max_hits") or 50,
        },
        ctx,
    )


async def _handle_dev_tail_logs(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace")
    rel_arg = args.get("rel_path")
    lines_limit = _clamp_int(args.get("lines"), default=100, minimum=1, maximum=500)

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        if rel_arg is not None and str(rel_arg).strip():
            alias, root, target = mgr.resolve_safe_path(eff_ws, str(rel_arg), state=ctx.state, must_exist=True)
        else:
            alias, root = mgr.resolve_workspace(eff_ws, state=ctx.state)
            candidates = [p.resolve(strict=False) for pattern in mgr.log_globs for p in root.glob(pattern) if p.is_file()]
            if not candidates:
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": f"No log files found matching {list(mgr.log_globs)} in '{alias}'."}),
                    summary="no logs found",
                )
            candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            target = candidates[0]
    except (WorkspaceSecurityError, WorkspaceAmbiguityError, FileNotFoundError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"blocked: {exc}")

    def _read_tail() -> dict[str, Any]:
        all_lines = target.read_bytes().decode("utf-8", errors="replace").splitlines()
        tail = all_lines[-lines_limit:] if all_lines else []
        highlights = [ln[:240] for ln in tail if _ERROR_LINE_RE.search(ln)][:20]
        try:
            rel_out = target.relative_to(root).as_posix()
        except ValueError:
            rel_out = str(target)
        return {
            "ok": True,
            "workspace": alias,
            "rel_path": rel_out,
            "line_count": len(tail),
            "error_highlights": highlights,
            "tail": "\n".join(tail),
        }

    payload = await asyncio.to_thread(_read_tail)
    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"tailed {payload['rel_path']} ({payload['line_count']} lines)",
        is_dev_tool=True,
    )


def register_dev_tools(registry: ToolRegistry) -> None:
    """Register unified git inspection tool plus hidden backward-compatible dev_* aliases."""
    registry.register(
        ToolSpec(
            name="git_inspect",
            description=(
                "Inspect git status + full uncensored unified diff ('status_diff'), commit history ('log'), "
                "commit patch details ('show'), or branches ('branches') in any workspace or directory."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": ["string", "null"], "enum": ["status_diff", "log", "show", "branches", None]},
                    "workspace": {"type": ["string", "null"], "description": "Workspace alias, absolute directory path, or null for active workspace."},
                    "cwd": {"type": ["string", "null"], "description": "Optional directory path (alias for workspace)."},
                    "path": {"type": ["string", "null"], "description": "Optional relative file/dir filter."},
                    "staged": {"type": ["boolean", "null"], "description": "Show staged (--cached) diff when mode='status_diff'."},
                    "ref": {"type": ["string", "null"], "description": "Commit/branch ref when mode='show' (default 'HEAD')."},
                    "limit": {"type": ["integer", "null"], "description": "Commit count when mode='log' (default 15)."},
                    "max_lines": {"type": ["integer", "null"], "description": "Max diff lines (default 250)."},
                },
                "required": [],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_git_inspect,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="dev",
        )
    )

    # Hidden backward-compatible aliases for RSIScout & legacy callers
    registry.register(ToolSpec(name="dev_git_status_diff", description="Alias for git_inspect(mode='status_diff').", parameters={"type": "object", "properties": {"workspace": {"type": ["string", "null"]}, "cwd": {"type": ["string", "null"]}, "path": {"type": ["string", "null"]}, "staged": {"type": ["boolean", "null"]}, "max_lines": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_dev_git_status_diff, mutating=False, worker_allowed=True, is_dev_tool=True, source="dev", hidden_from_llm=True))
    registry.register(ToolSpec(name="dev_git_log", description="Alias for git_inspect(mode='log').", parameters={"type": "object", "properties": {"workspace": {"type": ["string", "null"]}, "cwd": {"type": ["string", "null"]}, "limit": {"type": ["integer", "null"]}, "path": {"type": ["string", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_dev_git_log, mutating=False, worker_allowed=True, is_dev_tool=True, source="dev", hidden_from_llm=True))
    registry.register(ToolSpec(name="dev_read_file_slice", description="Alias for fs_read.", parameters={"type": "object", "properties": {"workspace": {"type": ["string", "null"]}, "rel_path": {"type": "string"}, "start_line": {"type": ["integer", "null"]}, "end_line": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_dev_read_file_slice, mutating=False, worker_allowed=True, is_dev_tool=True, source="dev", hidden_from_llm=True))
    registry.register(ToolSpec(name="dev_search_code", description="Alias for code_search.", parameters={"type": "object", "properties": {"workspace": {"type": ["string", "null"]}, "query": {"type": "string"}, "glob": {"type": ["string", "null"]}, "max_hits": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_dev_search_code, mutating=False, worker_allowed=True, is_dev_tool=True, source="dev", hidden_from_llm=True))
    registry.register(ToolSpec(name="dev_tail_logs", description="Alias for fs_read(tail_lines=...).", parameters={"type": "object", "properties": {"workspace": {"type": ["string", "null"]}, "rel_path": {"type": ["string", "null"]}, "lines": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_dev_tail_logs, mutating=False, worker_allowed=True, is_dev_tool=True, source="dev", hidden_from_llm=True))
