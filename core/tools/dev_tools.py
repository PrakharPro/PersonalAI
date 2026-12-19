from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import (
    _SENSITIVE_NAME_PATTERNS,
    WorkspaceAmbiguityError,
    WorkspaceManager,
    WorkspaceSecurityError,
    build_sanitized_subprocess_env,
    hidden_window_creationflags,
    is_reparse_or_junction,
    is_sensitive_path,
)

_IGNORED_DIRS: Final[frozenset[str]] = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache"}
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
    """Resolve workspace manager and alias, supporting `rsi_run_<id>` and `project_<id>` aliases."""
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
        if str(proj.get("status", "")) != "active":
            raise WorkspaceSecurityError(f"Project #{pid} is not active (status={proj.get('status')}).")

        from core.projects.config import ProjectsConfig
        from core.projects.jail import ProjectJail

        repo_root_obj = getattr(getattr(ctx, "rsi_orchestrator", None), "repo_root", None)
        eff_repo_root = (
            Path(repo_root_obj).resolve()
            if repo_root_obj is not None
            else Path(__file__).resolve().parents[2]
        )
        proj_cfg = ProjectsConfig.from_global_config(ctx.global_config, project_root=eff_repo_root)
        jail = ProjectJail(proj_cfg, project_root=eff_repo_root)
        proj_path = jail.revalidate(Path(str(proj["abs_path"])), str(proj["root_alias"]))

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
    wt_path = Path(raw_wt).resolve()
    if is_reparse_or_junction(wt_path) or not wt_path.is_dir() or not (wt_path / ".git").exists():
        raise WorkspaceSecurityError(f"RSI run #{rid} worktree path is invalid or missing.")

    repo_root: Path | None = None
    for attr_name in ("rsi_deployer", "rsi_orchestrator"):
        obj = getattr(ctx, attr_name, None)
        rr = getattr(obj, "repo_root", None) if obj is not None else None
        if rr is not None:
            repo_root = Path(rr).resolve()
            break
    if repo_root is not None:
        rc, wt_out, _err, timed_out = await _run_exec(["git", "worktree", "list", "--porcelain"], cwd=repo_root)
        if timed_out or rc != 0:
            raise WorkspaceSecurityError(f"Failed verifying registered worktrees for RSI #{rid}.")
        registered_roots: set[Path] = set()
        for line in wt_out.splitlines():
            if line.startswith("worktree "):
                wt_raw = line[len("worktree "):].strip()
                if wt_raw:
                    try:
                        registered_roots.add(Path(wt_raw).resolve())
                    except OSError:
                        pass
        if wt_path not in registered_roots:
            raise WorkspaceSecurityError(
                f"RSI run #{rid} worktree {str(wt_path)!r} is not registered in repository worktree list."
            )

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
    timeout_s: float = 10.0,
) -> tuple[int, str, str, bool]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=build_sanitized_subprocess_env(),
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


def _filter_git_diff_sensitive(diff_text: str) -> str:
    """Strip any diff hunk whose file header references a sensitive path."""
    if not diff_text:
        return ""
    lines = diff_text.splitlines()
    kept: list[str] = []
    skip_section = False
    for line in lines:
        if line.startswith("diff --git "):
            skip_section = False
            parts = line.split()
            for tok in parts[2:]:
                clean_tok = tok[2:] if tok.startswith(("a/", "b/")) else tok
                if is_sensitive_path(clean_tok):
                    skip_section = True
                    break
        if not skip_section:
            kept.append(line)
    return "\n".join(kept)


async def _handle_dev_git_status_diff(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace") or args.get("cwd")
    path_arg = args.get("path")
    staged = bool(args.get("staged", False))
    max_lines = _clamp_int(args.get("max_lines"), default=200, minimum=10, maximum=400)

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        if path_arg is not None and str(path_arg).strip():
            alias, root, target = mgr.resolve_safe_path(
                eff_ws,
                str(path_arg),
                state=ctx.state,
                must_exist=False,
            )
            rel_posix = target.relative_to(root).as_posix()
            path_args = ["--", rel_posix]
        else:
            alias, root = mgr.resolve_workspace(
                eff_ws,
                state=ctx.state,
            )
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

    # Filter sensitive paths from status & diff lines
    safe_status_lines = [
        ln for ln in status_out.splitlines()
        if not (len(ln) > 3 and not ln.startswith("##") and is_sensitive_path(ln[3:].strip().split(" -> ")[-1]))
    ]
    safe_diff = _filter_git_diff_sensitive(diff_out)
    diff_lines = safe_diff.splitlines()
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
                "status": "\n".join(safe_status_lines),
                "diff": "\n".join(diff_lines),
                "diff_truncated": truncated,
            },
            ensure_ascii=True,
        ),
        summary=f"git status/diff ({alias}, {len(safe_status_lines)} status lines)",
        is_dev_tool=True,
    )


async def _handle_dev_git_log(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace") or args.get("cwd")
    path_arg = args.get("path")
    limit = _clamp_int(args.get("limit"), default=10, minimum=1, maximum=50)

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        if path_arg is not None and str(path_arg).strip():
            alias, root, target = mgr.resolve_safe_path(
                eff_ws,
                str(path_arg),
                state=ctx.state,
                must_exist=False,
            )
            path_args = ["--", target.relative_to(root).as_posix()]
        else:
            alias, root = mgr.resolve_workspace(
                eff_ws,
                state=ctx.state,
            )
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
        output=json.dumps({"ok": True, "workspace": alias, "commits": commits}, ensure_ascii=True),
        summary=f"git log ({alias}, {len(commits)} commits)",
        is_dev_tool=True,
    )


async def _handle_dev_read_file_slice(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace")
    rel_path = str(args.get("rel_path") or "")
    start_line = _clamp_int(args.get("start_line"), default=1, minimum=1, maximum=1_000_000)
    end_line = _clamp_int(args.get("end_line"), default=start_line + 119, minimum=start_line, maximum=start_line + 199)
    # Strictly enforce max 200 lines per call
    if end_line - start_line + 1 > 200:
        end_line = start_line + 199

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        alias, root, target = mgr.resolve_safe_path(
            eff_ws,
            rel_path,
            state=ctx.state,
            must_exist=True,
        )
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
        if total == 0:
            numbered = []
        else:
            numbered = [
                f"{lineno:4d} | {all_lines[lineno - 1]}"
                for lineno in range(eff_start, eff_end + 1)
            ]
        return True, {
            "ok": True,
            "workspace": alias,
            "rel_path": target.relative_to(root).as_posix(),
            "start_line": eff_start if total else 0,
            "end_line": eff_end,
            "total_lines": total,
            "content": "\n".join(numbered),
        }

    ok, payload = await asyncio.to_thread(_read_slice)
    return ToolResult(
        ok=ok,
        output=json.dumps(payload, ensure_ascii=True),
        summary=f"read {rel_path} L{start_line}-{end_line}" if ok else "read blocked",
        is_dev_tool=True,
    )


def _python_search_code(
    root: Path,
    query: str,
    *,
    glob_pat: str | None,
    max_hits: int,
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    q_low = query.lower()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _IGNORED_DIRS
            and not is_sensitive_path(Path(dirpath) / d)
            and not is_reparse_or_junction(Path(dirpath) / d)
        )
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if is_reparse_or_junction(fpath):
                resolved = fpath.resolve(strict=False)
                if not resolved.is_relative_to(root) or is_sensitive_path(resolved):
                    continue
            if is_sensitive_path(fpath):
                continue
            rel_posix = fpath.relative_to(root).as_posix()
            if glob_pat and not (fnmatch.fnmatchcase(fname, glob_pat) or fnmatch.fnmatchcase(rel_posix, glob_pat)):
                continue
            try:
                raw = fpath.read_bytes()
            except OSError:
                continue
            if len(raw) > 2_000_000 or b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="replace")
            for idx, line in enumerate(text.splitlines(), start=1):
                if q_low in line.lower():
                    hits.append(
                        {
                            "path": rel_posix,
                            "line": idx,
                            "text": line[:240],
                        }
                    )
                    if len(hits) >= max_hits:
                        return hits
    return hits


async def _handle_dev_search_code(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace")
    query = str(args.get("query") or "").strip()
    if not query:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Search query must not be empty."}), summary="empty query")
    glob_raw = args.get("glob")
    glob_pat = str(glob_raw).strip() if isinstance(glob_raw, str) and glob_raw.strip() else None
    max_hits = _clamp_int(args.get("max_hits"), default=30, minimum=1, maximum=100)

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        alias, root = mgr.resolve_workspace(
            eff_ws,
            state=ctx.state,
        )
    except (WorkspaceSecurityError, WorkspaceAmbiguityError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"blocked: {exc}")

    rg_bin = shutil.which("rg")
    hits: list[dict[str, Any]] = []
    used_backend = "python"

    if rg_bin:
        cmd = [
            rg_bin,
            "--line-number",
            "--no-heading",
            "--color=never",
            "--ignore-case",
            "--fixed-strings",
        ]
        for ig in sorted(_IGNORED_DIRS):
            cmd.extend(["--glob", f"!{ig}/**"])
        for pat in _SENSITIVE_NAME_PATTERNS:
            cmd.extend(["--glob", f"!{pat}"])
        if glob_pat:
            cmd.extend(["--glob", glob_pat])
        cmd.extend(["--", query, "."])

        rc, out, _err, timed_out = await _run_exec(cmd, cwd=root, timeout_s=10.0)
        if not timed_out and rc in (0, 1):
            used_backend = "rg"
            for raw_line in out.splitlines():
                parts = raw_line.split(":", 2)
                if len(parts) < 3:
                    continue
                rel_s, lineno_s, match_text = parts[0], parts[1], parts[2]
                clean_rel = rel_s[2:] if rel_s.startswith(("./", ".\\")) else rel_s
                try:
                    mgr.resolve_safe_path(alias, clean_rel, must_exist=False)
                except WorkspaceSecurityError:
                    continue
                try:
                    lineno = int(lineno_s)
                except ValueError:
                    continue
                hits.append({"path": clean_rel.replace("\\", "/"), "line": lineno, "text": match_text[:240]})
                if len(hits) >= max_hits:
                    break

    if used_backend == "python":
        hits = await asyncio.to_thread(
            _python_search_code,
            root,
            query,
            glob_pat=glob_pat,
            max_hits=max_hits,
        )

    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "workspace": alias,
                "backend": used_backend,
                "count": len(hits),
                "hits": hits,
            },
            ensure_ascii=True,
        ),
        summary=f"searched {alias} ({len(hits)} hits via {used_backend})",
        is_dev_tool=True,
    )


async def _handle_dev_tail_logs(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ws_arg = args.get("workspace")
    rel_arg = args.get("rel_path")
    lines_limit = _clamp_int(args.get("lines"), default=80, minimum=1, maximum=300)

    try:
        mgr, eff_ws = await _resolve_workspace_and_manager(ws_arg, ctx)
        if rel_arg is not None and str(rel_arg).strip():
            alias, root, target = mgr.resolve_safe_path(
                eff_ws,
                str(rel_arg),
                state=ctx.state,
                must_exist=True,
            )
        else:
            alias, root = mgr.resolve_workspace(
                eff_ws,
                state=ctx.state,
            )
            candidates: list[Path] = []
            for pattern in mgr.log_globs:
                for p in root.glob(pattern):
                    if not p.is_file():
                        continue
                    resolved = p.resolve(strict=False)
                    if not resolved.is_relative_to(root):
                        continue
                    if is_sensitive_path(p) or is_sensitive_path(resolved):
                        continue
                    candidates.append(resolved)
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
        raw = target.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        all_lines = text.splitlines()
        tail = all_lines[-lines_limit:] if all_lines else []
        highlights = [ln[:240] for ln in tail if _ERROR_LINE_RE.search(ln)][:20]
        return {
            "ok": True,
            "workspace": alias,
            "rel_path": target.relative_to(root).as_posix(),
            "line_count": len(tail),
            "error_highlights": highlights,
            "tail": "\n".join(tail),
        }

    payload = await asyncio.to_thread(_read_tail)
    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=True),
        summary=f"tailed {payload['rel_path']} ({payload['line_count']} lines)",
        is_dev_tool=True,
    )


def register_dev_tools(registry: ToolRegistry) -> None:
    """Register read-only dev inspection tools on `registry`."""
    registry.register(
        ToolSpec(
            name="dev_git_status_diff",
            description="Inspect git branch, status, and unified diff inside a workspace alias or any directory path.",
            parameters={
                "type": "object",
                "properties": {
                    "workspace": {"type": ["string", "null"], "description": "Workspace alias, absolute directory path, or null for active/default."},
                    "cwd": {"type": ["string", "null"], "description": "Optional absolute directory path (alias for workspace)."},
                    "path": {"type": ["string", "null"], "description": "Optional relative file/dir path inside workspace."},
                    "staged": {"type": ["boolean", "null"], "description": "Show staged (--cached) diff when true."},
                    "max_lines": {"type": ["integer", "null"], "description": "Max diff lines (10..400)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_dev_git_status_diff,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="dev",
        )
    )
    registry.register(
        ToolSpec(
            name="dev_git_log",
            description="Read recent git commit log entries inside a workspace alias or any directory path.",
            parameters={
                "type": "object",
                "properties": {
                    "workspace": {"type": ["string", "null"], "description": "Workspace alias, absolute directory path, or null for active/default."},
                    "cwd": {"type": ["string", "null"], "description": "Optional absolute directory path (alias for workspace)."},
                    "limit": {"type": ["integer", "null"], "description": "Number of commits (1..50)."},
                    "path": {"type": ["string", "null"], "description": "Optional relative path filter."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_dev_git_log,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="dev",
        )
    )
    registry.register(
        ToolSpec(
            name="dev_read_file_slice",
            description="Read up to 200 line-numbered lines from a non-sensitive file inside an allowlisted workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "workspace": {"type": ["string", "null"], "description": "Workspace alias (including 'rsi_run_<id>' for an active RSI worktree) or null for active/default."},
                    "rel_path": {"type": "string", "description": "Relative file path inside workspace."},
                    "start_line": {"type": ["integer", "null"], "description": "1-based start line."},
                    "end_line": {"type": ["integer", "null"], "description": "1-based end line (clamped to max 200 lines)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_dev_read_file_slice,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="dev",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="dev_search_code",
            description="Search code inside an allowlisted workspace (skips .git, .venv, node_modules, secrets).",
            parameters={
                "type": "object",
                "properties": {
                    "workspace": {"type": ["string", "null"], "description": "Workspace alias (including 'rsi_run_<id>' for an active RSI worktree) or null for active/default."},
                    "query": {"type": "string", "description": "Search string."},
                    "glob": {"type": ["string", "null"], "description": "Optional file glob filter (e.g. '*.py')."},
                    "max_hits": {"type": ["integer", "null"], "description": "Max hits (1..100)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_dev_search_code,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="dev",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="dev_tail_logs",
            description="Tail a log file (or newest matching *.log) inside an allowlisted workspace, highlighting tracebacks.",
            parameters={
                "type": "object",
                "properties": {
                    "workspace": {"type": ["string", "null"], "description": "Workspace alias (including 'rsi_run_<id>' for an active RSI worktree) or null for active/default."},
                    "rel_path": {"type": ["string", "null"], "description": "Optional relative log path."},
                    "lines": {"type": ["integer", "null"], "description": "Number of tail lines (1..300)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_dev_tail_logs,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="dev",
        )
    )
