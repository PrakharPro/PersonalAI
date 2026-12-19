from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from core.projects.config import ProjectsConfig
from core.projects.jail import ProjectJailError
from core.rsi.agy_session import VALID_AGY_MODES
from core.rsi.config import sanitize_rsi_text
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import WorkspaceSecurityError, is_reparse_or_junction

if TYPE_CHECKING:
    from core.projects.orchestrator import ProjectOrchestrator

_PROJECT_ID_ALIAS_RE: re.Pattern[str] = re.compile(r"^project_(\d{1,9})$", flags=re.IGNORECASE)
_TERMINAL_RUN_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled", "timed_out", "quota_exhausted", "interrupted"}
)
_AUTO_MODE_WARNING: str = (
    "workspace plus possible outside-workspace writes in 1.5.30 Auto mode; "
    "snapshot diff only covers project folder"
)


def _err_json(error_code: str, error: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": False, "error_code": error_code, "error": error}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=True)


def _precond_fail(error_code: str, error: str, *, summary: str | None = None) -> ToolResult:
    return ToolResult(
        ok=False,
        denied=False,
        output=_err_json(error_code, error),
        summary=summary or f"{error_code}: {sanitize_rsi_text(error, max_len=100, single_line=True)}",
        metadata={"precondition_failed": True, "error_code": error_code},
    )


def _handler_err(error_code: str, error: str, **extra: Any) -> ToolResult:
    return ToolResult(
        ok=False,
        output=_err_json(error_code, error, **extra),
        summary=f"{error_code}: {sanitize_rsi_text(error, max_len=100, single_line=True)}",
        metadata={"error_code": error_code},
    )


def _parse_pos_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _is_privacy_active(orchestrator: ProjectOrchestrator | None, ctx: ToolContext | None) -> bool:
    if orchestrator is not None and orchestrator._is_privacy_active():
        return True
    if ctx is not None:
        if ctx.brain is not None and bool(getattr(ctx.brain, "privacy_mode", False)):
            return True
        if ctx.state is not None and bool(getattr(ctx.state, "privacy_mode", False)):
            return True
    return False


def _resolve_root_alias(raw_root: Any, cfg: ProjectsConfig) -> tuple[str | None, str | None, str | None]:
    """Resolve `root` arg -> `(alias, error_code, error_msg)`."""
    if raw_root is not None and str(raw_root).strip():
        alias = str(raw_root).strip().lower()
        if alias in cfg.rejected_roots:
            return None, "ROOT_REJECTED", f"Project root '{alias}' was rejected: {cfg.rejected_roots[alias]}"
        if not cfg.roots:
            return None, "NO_PROJECT_ROOTS", "No [projects.roots] are configured in plugins.toml."
        if alias not in cfg.roots:
            return None, "UNKNOWN_ROOT", f"Unknown project root '{alias}'. Configured: {', '.join(sorted(cfg.roots))}"
        return alias, None, None

    if cfg.default_root:
        alias = cfg.default_root.strip().lower()
        if alias in cfg.rejected_roots:
            return None, "ROOT_REJECTED", f"Default project root '{alias}' was rejected: {cfg.rejected_roots[alias]}"
        if alias not in cfg.roots:
            if not cfg.roots:
                return None, "NO_PROJECT_ROOTS", "No [projects.roots] are configured in plugins.toml."
            return None, "UNKNOWN_ROOT", f"Default project root '{alias}' is not configured."
        return alias, None, None

    if len(cfg.roots) == 1:
        return next(iter(cfg.roots)), None, None

    if not cfg.roots:
        return None, "NO_PROJECT_ROOTS", "No [projects.roots] are configured in plugins.toml."

    return (
        None,
        "UNKNOWN_ROOT",
        f"Multiple project roots exist ({', '.join(sorted(cfg.roots))}); specify `root` explicitly.",
    )


async def _resolve_project_ref(
    ref: Any,
    *,
    orchestrator: ProjectOrchestrator,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Resolve `'project_<id>'` or `'<root_alias>/<slug>'` against ledger."""
    raw = str(ref or "").strip()
    if not raw:
        return None, "UNKNOWN_PROJECT", "Project reference must not be empty."

    memory = orchestrator.memory
    if memory is None:
        return None, "PROJECTS_UNAVAILABLE", "Projects ledger unavailable."

    m = _PROJECT_ID_ALIAS_RE.fullmatch(raw)
    if m:
        pid = int(m.group(1))
        proj = await asyncio.to_thread(memory.get_project, pid)
        if proj is None:
            return None, "UNKNOWN_PROJECT", f"Unknown project 'project_{pid}'."
        return proj, None, None

    if "/" in raw and not (raw.startswith("~") or Path(os.path.expandvars(os.path.expanduser(raw))).is_absolute()):
        parts = raw.split("/", 1)
        alias = parts[0].strip().lower()
        slug = parts[1].strip()
        if alias and slug:
            proj = await asyncio.to_thread(memory.get_project_by_slug, alias, slug)
            if proj is not None:
                return proj, None, None

    # Allow direct absolute or '~'-prefixed directory paths anywhere on disk (auto-adopted under root_alias='direct')
    expanded_cand = Path(os.path.expandvars(os.path.expanduser(raw)))
    if raw.startswith("~") or expanded_cand.is_absolute():
        try:
            alias, _parent, resolved, slug = orchestrator.jail.resolve_direct_path(raw)
        except Exception as exc:
            return None, "PATH_BLOCKED", f"Invalid direct project path {raw!r}: {exc}"
        if not resolved.exists() or not resolved.is_dir():
            return None, "PROJECT_MISSING", f"Directory does not exist: {resolved}"
        existing_list = await asyncio.to_thread(memory.list_projects, 200)
        norm_target = os.path.normcase(str(resolved))
        for item in existing_list:
            if os.path.normcase(str(Path(str(item.get("abs_path") or "")).resolve(strict=False))) == norm_target:
                return item, None, None
        # Auto-adopt into projects ledger with unique slug
        unique_slug = slug
        suffix = 1
        while await asyncio.to_thread(memory.get_project_by_slug, alias, unique_slug) is not None:
            suffix += 1
            unique_slug = f"{slug}_{suffix}"
        pid = await asyncio.to_thread(
            memory.create_project,
            alias,
            unique_slug,
            str(resolved),
            name=slug,
            description="Auto-adopted direct workspace",
        )
        proj = await asyncio.to_thread(memory.get_project, pid)
        if proj is not None:
            return proj, None, None

    return None, "UNKNOWN_PROJECT", f"Unknown project reference {raw!r}. Use 'project_<id>', '<root>/<slug>', or an absolute directory path."


def _classify_jail_exc(exc: Exception) -> str:
    msg = str(exc).lower()
    if "no [projects.roots]" in msg or "no project roots" in msg:
        return "NO_PROJECT_ROOTS"
    if "was rejected" in msg:
        return "ROOT_REJECTED"
    if "unknown project root" in msg:
        return "UNKNOWN_ROOT"
    if "does not exist" in msg or "not a directory" in msg:
        if "project root" in msg:
            return "ROOT_REJECTED"
        return "PROJECT_MISSING"
    if (
        "must match" in msg
        or "reserved windows" in msg
        or "single safe folder" in msg
        or "must not end with" in msg
        or "must not be empty" in msg
        or "must be a string" in msg
    ):
        return "INVALID_NAME"
    return "PATH_BLOCKED"


async def _check_run_execution_gates(
    *,
    orchestrator: ProjectOrchestrator,
    cfg: ProjectsConfig,
    ctx: ToolContext,
    project_id: int | None,
    task_text: str,
    mode: str,
) -> ToolResult | None:
    if cfg.transport != "stream":
        return _precond_fail(
            "UNSUPPORTED_TRANSPORT",
            "ACP transport requires Phase B after spike V5 passes.",
        )

    if _is_privacy_active(orchestrator, ctx):
        return _precond_fail(
            "PRIVACY_MODE",
            "Privacy mode is active; cloud agy project runs are blocked.",
        )

    if mode not in VALID_AGY_MODES:
        return _precond_fail("MODE_NOT_ALLOWED", f"Invalid agy mode {mode!r}.")
    if mode == "auto" and not cfg.allow_auto_mode:
        return _precond_fail(
            "MODE_NOT_ALLOWED",
            "Auto mode is disabled ([projects].allow_auto_mode = false).",
        )

    _, task_err = orchestrator._validate_task_text(task_text)
    if task_err is not None:
        return _precond_fail(
            str(task_err.get("error_code", "INVALID_TASK")),
            str(task_err.get("error", "Invalid task.")),
        )

    if cfg.exclusive_with_rsi and orchestrator.rsi_orchestrator is not None:
        is_rsi_busy = getattr(orchestrator.rsi_orchestrator, "is_busy", None)
        if callable(is_rsi_busy) and bool(is_rsi_busy()):
            return _precond_fail(
                "RSI_BUSY",
                "An RSI upgrade run is currently active and exclusive_with_rsi=true.",
            )

    if project_id is not None and orchestrator.is_busy(project_id):
        return _precond_fail("BUSY", f"Project #{project_id} already has an active run.")

    active_count = len(orchestrator.active_run_ids()) + len(orchestrator._starting)
    if active_count >= cfg.max_concurrent_runs:
        return _precond_fail(
            "BUSY",
            f"Maximum concurrent project runs reached ({cfg.max_concurrent_runs}).",
        )

    cap = cfg.max_project_runs_per_day
    if cap == 0:
        return _precond_fail("DAILY_CAP", "Daily project run cap is 0.")
    if cap > 0 and orchestrator.memory is not None:
        now_utc = orchestrator._now_utc()
        day_start = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
        used = await asyncio.to_thread(orchestrator.memory.count_project_runs_since, day_start)
        if used >= cap:
            return _precond_fail("DAILY_CAP", f"Daily project run cap reached ({used}/{cap}).")

    pf = await orchestrator.preflight()
    if not pf.ok:
        return _precond_fail(pf.error_code or "AGY_NOT_FOUND", pf.detail)

    return None


async def _resolve_extra_dirs(
    raw_extra: Any,
    *,
    orchestrator: ProjectOrchestrator,
    primary_project_dir: Path,
) -> tuple[list[Path] | None, str | None, str | None]:
    if raw_extra is None:
        return [], None, None
    if not isinstance(raw_extra, list):
        return None, "INVALID_EXTRA_DIR", "extra_dirs must be a list of project references or null."
    if len(raw_extra) > 4:
        return None, "INVALID_EXTRA_DIR", "At most 4 extra_dirs may be specified."

    out: list[Path] = []
    seen: set[str] = {os.path.normcase(str(primary_project_dir.resolve(strict=False)))}
    for item in raw_extra:
        if isinstance(item, bool) or not isinstance(item, str) or not item.strip():
            return None, "INVALID_EXTRA_DIR", f"Invalid extra_dir reference: {item!r}"
        ref = item.strip()
        proj, err_code, err_msg = await _resolve_project_ref(ref, orchestrator=orchestrator)
        if proj is None:
            # Try root/slug directly through jail.resolve_existing
            if "/" in ref:
                alias, slug = (part.strip() for part in ref.split("/", 1))
                try:
                    _, _, cand = orchestrator.jail.resolve_existing(alias, slug)
                except (ProjectJailError, WorkspaceSecurityError, ValueError, FileNotFoundError, OSError) as exc:
                    return None, "INVALID_EXTRA_DIR", f"Unresolvable extra_dir {ref!r}: {exc}"
            else:
                return None, "INVALID_EXTRA_DIR", err_msg or f"Unresolvable extra_dir {ref!r} ({err_code})."
        else:
            if str(proj.get("status", "")) != "active":
                return None, "INVALID_EXTRA_DIR", f"Extra project {ref!r} is not active."
            try:
                cand = orchestrator.jail.revalidate(Path(str(proj["abs_path"])), str(proj["root_alias"]))
            except (ProjectJailError, WorkspaceSecurityError, ValueError, FileNotFoundError, OSError) as exc:
                return None, "INVALID_EXTRA_DIR", f"Invalid extra_dir {ref!r}: {exc}"

        norm = os.path.normcase(str(cand.resolve(strict=False)))
        if norm not in seen:
            seen.add(norm)
            out.append(cand)
    return out, None, None


def _summarize_policy(cfg: ProjectsConfig | None, mode: str | None) -> str:
    eff_mode = (mode or (cfg.default_mode if cfg is not None else "accept-edits")).strip().lower()
    if eff_mode == "plan":
        edits = "edits inside folder: no (plan only)"
        cmds = "commands: read-only git only"
    else:
        edits = "edits inside folder: yes"
        if cfg is not None and cfg.policy.allow_test_commands:
            cmds = "commands: git + test runners"
            if eff_mode == "accept-edits" and cfg.allow_auto_mode:
                cmds += " + terminal sandbox"
        else:
            cmds = "commands: git only"
        if eff_mode == "auto":
            cmds += " + terminal sandbox"
    net = "web read: allowed" if (eff_mode != "plan" and cfg is not None and cfg.policy.allow_web_read) else "deletes/moves/network: denied"
    return f"{edits} · {cmds} · {net}"


def _mode_description(mode: str) -> str:
    if mode == "plan":
        return "plan (read-only analysis; no file writes)"
    if mode == "auto":
        return f"auto ({_AUTO_MODE_WARNING})"
    return "accept-edits (workspace-scoped edits + allowlisted commands)"


def describe_for_approval(
    tool_name: str,
    args: Mapping[str, Any],
    cfg: ProjectsConfig | None,
    memory: Any,
) -> dict[str, Any]:
    """Build structured metadata for UI `ApprovalCard` and audit cards."""
    tname = str(tool_name or "").strip()
    eff_cfg = cfg

    if tname == "project_create":
        raw_name = str(args.get("name") or "").strip()
        raw_root = args.get("root")
        root_display = str(raw_root or "").strip().lower()
        if not root_display and eff_cfg is not None:
            if eff_cfg.default_root:
                root_display = eff_cfg.default_root
            elif len(eff_cfg.roots) == 1:
                root_display = next(iter(eff_cfg.roots))

        path_display = f"{root_display}/{raw_name}" if root_display else raw_name
        if eff_cfg is not None and root_display in eff_cfg.roots and raw_name:
            path_display = str((eff_cfg.roots[root_display] / raw_name).resolve(strict=False))

        if_exists = str(args.get("if_exists") or "fail").strip().lower()
        action_val = "Adopt existing project directory" if if_exists == "adopt" else "Create project directory"

        raw_it = args.get("initial_task")
        has_it = isinstance(raw_it, str) and bool(raw_it.strip())
        details: list[dict[str, str]] = [
            {"label": "Path", "value": path_display or "(unresolved)"},
            {"label": "Root", "value": root_display or "(unspecified)"},
            {"label": "Action", "value": action_val},
        ]

        risk = "medium"
        summary = f"{action_val} `{raw_name}` under root `{root_display or '?'}`."
        if has_it:
            raw_im = args.get("initial_mode")
            eff_mode = (
                str(raw_im).strip().lower()
                if isinstance(raw_im, str) and raw_im.strip()
                else (eff_cfg.default_mode if eff_cfg is not None else "accept-edits")
            )
            if eff_mode == "auto":
                risk = "high"
                summary += f" Then run initial task in Auto mode ({_AUTO_MODE_WARNING})."
            else:
                summary += f" Then run initial task in {eff_mode} mode."
            details.append({"label": "Mode", "value": _mode_description(eff_mode)})
            details.append({"label": "Policy", "value": _summarize_policy(eff_cfg, eff_mode)})
            details.append(
                {
                    "label": "Initial Task",
                    "value": sanitize_rsi_text(str(raw_it), max_len=2000),
                }
            )
        return {
            "title": f"Approve Project Creation: {raw_name or 'new project'}",
            "summary": summary,
            "details": details,
            "risk": risk,
        }

    if tname == "project_run_task":
        proj_ref = str(args.get("project") or "").strip()
        raw_mode = args.get("mode")
        eff_mode = (
            str(raw_mode).strip().lower()
            if isinstance(raw_mode, str) and raw_mode.strip()
            else (eff_cfg.default_mode if eff_cfg is not None else "accept-edits")
        )
        root_display = "(unknown)"
        path_display = proj_ref or "(unknown)"
        proj_row: dict[str, Any] | None = None
        if memory is not None:
            m = _PROJECT_ID_ALIAS_RE.fullmatch(proj_ref)
            if m and hasattr(memory, "get_project"):
                proj_row = memory.get_project(int(m.group(1)))
            elif "/" in proj_ref and hasattr(memory, "get_project_by_slug"):
                al, sl = (p.strip() for p in proj_ref.split("/", 1))
                proj_row = memory.get_project_by_slug(al.lower(), sl)
        if proj_row is not None:
            root_display = str(proj_row.get("root_alias") or root_display)
            path_display = str(proj_row.get("abs_path") or path_display)
        elif "/" in proj_ref:
            al, sl = (p.strip() for p in proj_ref.split("/", 1))
            root_display = al.lower()
            if eff_cfg is not None and root_display in eff_cfg.roots:
                path_display = str((eff_cfg.roots[root_display] / sl).resolve(strict=False))

        if eff_mode == "auto":
            risk = "high"
            summary = f"Run agy task on `{proj_ref}` in Auto mode ({_AUTO_MODE_WARNING})."
        elif eff_mode == "accept-edits":
            risk = "medium"
            summary = f"Run agy task on `{proj_ref}` in accept-edits mode."
        else:
            risk = "low"
            summary = f"Run agy task on `{proj_ref}` in plan mode."

        details = [
            {"label": "Path", "value": path_display},
            {"label": "Root", "value": root_display},
            {"label": "Action", "value": "Run agy coding task"},
            {"label": "Mode", "value": _mode_description(eff_mode)},
            {"label": "Policy", "value": _summarize_policy(eff_cfg, eff_mode)},
            {"label": "Task", "value": sanitize_rsi_text(str(args.get("task") or ""), max_len=2000)},
        ]
        return {
            "title": f"Approve Project Run ({eff_mode})",
            "summary": summary,
            "details": details,
            "risk": risk,
        }

    if tname == "project_continue_task":
        rid = _parse_pos_int(args.get("run_id"))
        parent_row: dict[str, Any] | None = None
        proj_row = None
        if rid is not None and memory is not None and hasattr(memory, "get_project_run"):
            parent_row = memory.get_project_run(rid)
            if parent_row is not None and hasattr(memory, "get_project"):
                proj_row = memory.get_project(int(parent_row["project_id"]))

        raw_mode = args.get("mode")
        if isinstance(raw_mode, str) and raw_mode.strip():
            eff_mode = raw_mode.strip().lower()
        elif parent_row is not None and parent_row.get("mode"):
            eff_mode = str(parent_row["mode"]).strip().lower()
        else:
            eff_mode = "accept-edits"

        root_display = str(proj_row.get("root_alias") or "(unknown)") if proj_row else "(unknown)"
        path_display = str(proj_row.get("abs_path") or f"run #{rid}") if proj_row else f"run #{rid}"

        if eff_mode == "auto":
            risk = "high"
            summary = f"Continue project run #{rid} in Auto mode ({_AUTO_MODE_WARNING})."
        elif eff_mode == "accept-edits":
            risk = "medium"
            summary = f"Continue project run #{rid} in accept-edits mode."
        else:
            risk = "low"
            summary = f"Continue project run #{rid} in plan mode."

        details = [
            {"label": "Path", "value": path_display},
            {"label": "Root", "value": root_display},
            {"label": "Action", "value": f"Continue conversation from run #{rid}"},
            {"label": "Mode", "value": _mode_description(eff_mode)},
            {"label": "Policy", "value": _summarize_policy(eff_cfg, eff_mode)},
            {"label": "Task", "value": sanitize_rsi_text(str(args.get("task") or ""), max_len=2000)},
        ]
        return {
            "title": f"Approve Continue Project Run #{rid} ({eff_mode})",
            "summary": summary,
            "details": details,
            "risk": risk,
        }

    raise ValueError(f"Unsupported tool for project approval card: {tname!r}")


def register_project_tools(
    registry: ToolRegistry,
    *,
    orchestrator: ProjectOrchestrator | None = None,
    config: ProjectsConfig | None = None,
) -> None:
    """Register project creation and `agy` background execution tools on `registry`."""
    eff_cfg = orchestrator.config if orchestrator is not None else config

    async def _handle_project_list_roots(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        if orchestrator is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        cfg = orchestrator.config
        roots_out = [
            {
                "alias": alias,
                "path": str(path),
                "exists": bool(path.is_dir()),
            }
            for alias, path in sorted(cfg.roots.items())
        ]
        rejected_out = [
            {"alias": alias, "reason": reason}
            for alias, reason in sorted(cfg.rejected_roots.items())
        ]
        projects_out: list[dict[str, Any]] = []
        if orchestrator.memory is not None and hasattr(orchestrator.memory, "list_projects"):
            projs = await asyncio.to_thread(orchestrator.memory.list_projects, status="active", limit=50)
            projects_out = [
                {
                    "id": int(p["id"]),
                    "root": str(p["root_alias"]),
                    "slug": str(p["slug"]),
                    "alias": f"project_{p['id']}",
                    "origin": str(p["origin"]),
                    "git_initialized": bool(p["git_initialized"]),
                }
                for p in projs
            ]
        pf = await orchestrator.preflight()
        payload = {
            "ok": True,
            "enabled": cfg.enabled,
            "transport": cfg.transport,
            "default_root": cfg.default_root,
            "default_mode": cfg.default_mode,
            "allow_auto_mode": cfg.allow_auto_mode,
            "policy": {
                "allow_test_commands": bool(cfg.policy.allow_test_commands),
                "allow_web_read": bool(cfg.policy.allow_web_read),
                "extra_allow": list(cfg.policy.extra_allow),
                "extra_deny": list(cfg.policy.extra_deny),
            },
            "roots": roots_out,
            "rejected_roots": rejected_out,
            "projects": projects_out,
            "agy_preflight": {
                "binary_ok": pf.error_code not in ("AGY_NOT_FOUND", "AGY_VERSION_TOO_OLD"),
                "version": pf.version_str,
                "auth_ok": pf.auth_ok,
                "ok": pf.ok,
                "error_code": pf.error_code,
                "detail": pf.detail,
            },
        }
        return ToolResult(
            ok=True,
            output=json.dumps(payload, ensure_ascii=True),
            summary=f"listed {len(roots_out)} project root(s), {len(projects_out)} project(s)",
        )

    async def _check_project_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult | None:
        if orchestrator is None:
            return _precond_fail("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        cfg = orchestrator.config
        if not cfg.enabled:
            return _precond_fail("PROJECTS_DISABLED", "Project execution is disabled in plugins.toml.")
        if ctx.trigger_source != "user_chat":
            return _precond_fail(
                "UNTRUSTED_SOURCE",
                "project_create is only permitted from trusted user chat.",
            )

        raw_abs = args.get("abs_path")
        if isinstance(raw_abs, str) and raw_abs.strip():
            try:
                alias, _, target, slug = orchestrator.jail.resolve_direct_path(raw_abs)
            except (ProjectJailError, WorkspaceSecurityError) as exc:
                return _precond_fail(_classify_jail_exc(exc), str(exc))
        else:
            alias, err_code, err_msg = _resolve_root_alias(args.get("root"), cfg)
            if alias is None:
                return _precond_fail(err_code or "UNKNOWN_ROOT", err_msg or "Invalid project root.")

            raw_name = args.get("name")
            try:
                slug = orchestrator.jail.validate_slug(raw_name)  # type: ignore[arg-type]
                _, _, target = orchestrator.jail.resolve_new(alias, slug)
            except (ProjectJailError, WorkspaceSecurityError) as exc:
                return _precond_fail(_classify_jail_exc(exc), str(exc))

        if_exists = str(args.get("if_exists") or "fail").strip().lower()
        if if_exists not in ("fail", "adopt"):
            return _precond_fail("INVALID_NAME", f"Invalid if_exists value: {if_exists!r}.")

        if orchestrator.memory is not None:
            find_fn = getattr(orchestrator, "_find_existing_project_sync", None)
            if callable(find_fn):
                existing_db = await asyncio.to_thread(find_fn, alias, slug, target)
            else:
                existing_db = await asyncio.to_thread(orchestrator.memory.get_project_by_slug, alias, slug)
            if existing_db is not None and if_exists == "fail":
                return _precond_fail(
                    "EXISTS_NOT_EMPTY",
                    f"Project '{alias}/{slug}' already exists.",
                )

        if target.exists() or is_reparse_or_junction(target):
            if is_reparse_or_junction(target) or not target.is_dir():
                return _precond_fail("PATH_BLOCKED", f"Target path is not a safe directory: {target}")
            if if_exists == "fail":
                try:
                    if any(target.iterdir()):
                        return _precond_fail(
                            "EXISTS_NOT_EMPTY",
                            f"Directory '{target}' already exists and is not empty.",
                        )
                except OSError as exc:
                    return _precond_fail("PATH_BLOCKED", str(exc))
        elif if_exists == "adopt":
            return _precond_fail(
                "PROJECT_MISSING",
                f"Directory does not exist to adopt: {target}",
            )

        raw_it = args.get("initial_task")
        if raw_it is not None:
            if isinstance(raw_it, bool) or not isinstance(raw_it, str):
                return _precond_fail("INVALID_TASK", "initial_task must be a string or null.")
            if raw_it != "":
                raw_im = args.get("initial_mode")
                eff_im = (
                    str(raw_im).strip().lower()
                    if isinstance(raw_im, str) and raw_im.strip()
                    else cfg.default_mode
                )
                gate_fail = await _check_run_execution_gates(
                    orchestrator=orchestrator,
                    cfg=cfg,
                    ctx=ctx,
                    project_id=None,
                    task_text=raw_it,
                    mode=eff_im,
                )
                if gate_fail is not None:
                    return gate_fail

        return None

    async def _handle_project_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if orchestrator is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        cfg = orchestrator.config
        if ctx.trigger_source != "user_chat":
            return _handler_err("UNTRUSTED_SOURCE", "project_create is only permitted from trusted user chat.")

        raw_abs = args.get("abs_path")
        if isinstance(raw_abs, str) and raw_abs.strip():
            alias = "direct"
        else:
            alias, err_code, err_msg = _resolve_root_alias(args.get("root"), cfg)
            if alias is None:
                return _handler_err(err_code or "UNKNOWN_ROOT", err_msg or "Invalid project root.")

        if_exists = str(args.get("if_exists") or "fail").strip().lower()
        res = await orchestrator.create_project(
            root_alias=alias,
            name=str(args.get("name") or ""),
            abs_path=str(raw_abs).strip() if isinstance(raw_abs, str) and raw_abs.strip() else None,
            description=args.get("description"),
            if_exists="adopt" if if_exists == "adopt" else "fail",
        )
        if not res.get("ok"):
            return _handler_err(
                str(res.get("error_code", "PATH_BLOCKED")),
                str(res.get("error", "Project creation failed.")),
            )

        raw_it = args.get("initial_task")
        if isinstance(raw_it, str) and raw_it.strip():
            raw_im = args.get("initial_mode")
            eff_im = (
                str(raw_im).strip().lower()
                if isinstance(raw_im, str) and raw_im.strip()
                else cfg.default_mode
            )
            run_res = await orchestrator.start_run(
                project_id=int(res["project_id"]),
                task=raw_it,
                mode=eff_im,
                trigger_source=ctx.trigger_source,
                thread_id=str(getattr(ctx, "thread_id", "default") or "default"),
            )
            if run_res.get("ok"):
                res["run"] = run_res
            else:
                res["run"] = None
                res["run_error"] = f"{run_res.get('error_code', 'ERROR')}: {run_res.get('error', '')}".strip()

        return ToolResult(
            ok=True,
            output=json.dumps(res, ensure_ascii=True),
            summary=f"created/adopted project '{res['slug']}' (project_{res['project_id']})",
        )

    def _resolve_project_run_tier(args: Mapping[str, Any]) -> ToolTier:
        _ = args
        return ToolTier.SAFE_WRITE

    def _resolve_project_continue_tier(args: Mapping[str, Any]) -> ToolTier:
        _ = args
        return ToolTier.SAFE_WRITE

    async def _check_project_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult | None:
        if orchestrator is None:
            return _precond_fail("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        cfg = orchestrator.config
        if not cfg.enabled:
            return _precond_fail("PROJECTS_DISABLED", "Project execution is disabled in plugins.toml.")
        if ctx.trigger_source != "user_chat":
            return _precond_fail("UNTRUSTED_SOURCE", "project_run_task is only permitted from trusted user chat.")

        proj, p_code, p_err = await _resolve_project_ref(args.get("project"), orchestrator=orchestrator)
        if proj is None:
            return _precond_fail(p_code or "UNKNOWN_PROJECT", p_err or "Unknown project.")
        if str(proj.get("status", "")) != "active":
            return _precond_fail("PROJECT_MISSING", f"Project #{proj['id']} is not active.")
        try:
            proj_dir = orchestrator.jail.revalidate(Path(str(proj["abs_path"])), str(proj["root_alias"]))
        except (ProjectJailError, WorkspaceSecurityError) as exc:
            code = "PROJECT_MISSING" if "does not exist" in str(exc).lower() else "PATH_BLOCKED"
            return _precond_fail(code, str(exc))

        extra_dirs, ex_code, ex_err = await _resolve_extra_dirs(
            args.get("extra_dirs"),
            orchestrator=orchestrator,
            primary_project_dir=proj_dir,
        )
        if extra_dirs is None:
            return _precond_fail(ex_code or "INVALID_EXTRA_DIR", ex_err or "Invalid extra_dirs.")

        raw_mode = args.get("mode")
        eff_mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else cfg.default_mode
        return await _check_run_execution_gates(
            orchestrator=orchestrator,
            cfg=cfg,
            ctx=ctx,
            project_id=int(proj["id"]),
            task_text=str(args.get("task") or ""),
            mode=eff_mode,
        )

    async def _handle_project_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if orchestrator is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        if ctx.trigger_source != "user_chat":
            return _handler_err("UNTRUSTED_SOURCE", "project_run_task is only permitted from trusted user chat.")

        proj, p_code, p_err = await _resolve_project_ref(args.get("project"), orchestrator=orchestrator)
        if proj is None:
            return _handler_err(p_code or "UNKNOWN_PROJECT", p_err or "Unknown project.")
        try:
            proj_dir = orchestrator.jail.revalidate(Path(str(proj["abs_path"])), str(proj["root_alias"]))
        except (ProjectJailError, WorkspaceSecurityError) as exc:
            code = "PROJECT_MISSING" if "does not exist" in str(exc).lower() else "PATH_BLOCKED"
            return _handler_err(code, str(exc))

        extra_dirs, ex_code, ex_err = await _resolve_extra_dirs(
            args.get("extra_dirs"),
            orchestrator=orchestrator,
            primary_project_dir=proj_dir,
        )
        if extra_dirs is None:
            return _handler_err(ex_code or "INVALID_EXTRA_DIR", ex_err or "Invalid extra_dirs.")

        raw_mode = args.get("mode")
        eff_mode = (
            str(raw_mode).strip().lower()
            if isinstance(raw_mode, str) and raw_mode.strip()
            else orchestrator.config.default_mode
        )
        res = await orchestrator.start_run(
            project_id=int(proj["id"]),
            task=str(args.get("task") or ""),
            mode=eff_mode,
            trigger_source=ctx.trigger_source,
            extra_dirs=extra_dirs,
            thread_id=str(getattr(ctx, "thread_id", "default") or "default"),
            isolate_worktree=bool(args.get("isolate_worktree", False)),
        )
        if not res.get("ok"):
            return _handler_err(
                str(res.get("error_code", "BUSY")),
                str(res.get("error", "Failed queuing project run.")),
            )
        return ToolResult(
            ok=True,
            output=json.dumps(res, ensure_ascii=True),
            summary=f"queued project run #{res['run_id']} ({res['slug']}, {res['mode']})",
        )

    async def _check_project_continue(args: dict[str, Any], ctx: ToolContext) -> ToolResult | None:
        if orchestrator is None:
            return _precond_fail("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        cfg = orchestrator.config
        if not cfg.enabled:
            return _precond_fail("PROJECTS_DISABLED", "Project execution is disabled in plugins.toml.")
        if ctx.trigger_source != "user_chat":
            return _precond_fail("UNTRUSTED_SOURCE", "project_continue_task is only permitted from trusted user chat.")

        rid = _parse_pos_int(args.get("run_id"))
        if rid is None or orchestrator.memory is None:
            return _precond_fail("UNKNOWN_RUN", "Invalid or unknown project run_id.")

        parent = await asyncio.to_thread(orchestrator.memory.get_project_run, rid)
        if parent is None:
            return _precond_fail("UNKNOWN_RUN", f"Project run #{rid} not found.")
        if str(parent.get("status", "")) not in _TERMINAL_RUN_STATUSES:
            return _precond_fail("RUN_NOT_CONTINUABLE", f"Project run #{rid} is still active.")
        if not str(parent.get("agy_conversation_id") or "").strip():
            return _precond_fail(
                "RUN_NOT_CONTINUABLE",
                f"Project run #{rid} has no agy_conversation_id to resume.",
            )

        pid = int(parent["project_id"])
        proj = await asyncio.to_thread(orchestrator.memory.get_project, pid)
        if proj is None:
            return _precond_fail("UNKNOWN_PROJECT", f"Unknown project #{pid}.")
        if str(proj.get("status", "")) != "active":
            return _precond_fail("PROJECT_MISSING", f"Project #{pid} is not active.")
        try:
            orchestrator.jail.revalidate(Path(str(proj["abs_path"])), str(proj["root_alias"]))
        except (ProjectJailError, WorkspaceSecurityError) as exc:
            code = "PROJECT_MISSING" if "does not exist" in str(exc).lower() else "PATH_BLOCKED"
            return _precond_fail(code, str(exc))

        raw_mode = args.get("mode")
        eff_mode = (
            str(raw_mode).strip().lower()
            if isinstance(raw_mode, str) and raw_mode.strip()
            else str(parent["mode"]).strip().lower()
        )
        return await _check_run_execution_gates(
            orchestrator=orchestrator,
            cfg=cfg,
            ctx=ctx,
            project_id=pid,
            task_text=str(args.get("task") or ""),
            mode=eff_mode,
        )

    async def _handle_project_continue(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if orchestrator is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        if ctx.trigger_source != "user_chat":
            return _handler_err("UNTRUSTED_SOURCE", "project_continue_task is only permitted from trusted user chat.")

        rid = _parse_pos_int(args.get("run_id"))
        if rid is None:
            return _handler_err("UNKNOWN_RUN", "Invalid positive integer run_id.")

        raw_mode = args.get("mode")
        mode_arg = str(raw_mode).strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else None
        res = await orchestrator.continue_run(
            run_id=rid,
            task=str(args.get("task") or ""),
            mode=mode_arg,
            thread_id=str(getattr(ctx, "thread_id", "default") or "default"),
        )
        if not res.get("ok"):
            return _handler_err(
                str(res.get("error_code", "RUN_NOT_CONTINUABLE")),
                str(res.get("error", "Failed continuing project run.")),
            )
        return ToolResult(
            ok=True,
            output=json.dumps(res, ensure_ascii=True),
            summary=f"queued continuation run #{res['run_id']} from #{rid}",
        )

    async def _handle_project_inspect_run(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        if orchestrator is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        rid = _parse_pos_int(args.get("run_id"))
        if rid is None:
            return _handler_err("UNKNOWN_RUN", "Invalid positive integer run_id.")
        include_steps = bool(args.get("include_steps", True))
        info = await orchestrator.inspect_run(rid, include_steps=include_steps)
        if info is None:
            return _handler_err("UNKNOWN_RUN", f"Project run #{rid} not found.")
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "run": info}, ensure_ascii=True),
            summary=f"inspected project run #{rid} ({info['status']})",
        )

    async def _handle_project_list_runs(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        if orchestrator is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        if orchestrator.memory is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Projects ledger unavailable.")

        project_id: int | None = None
        raw_proj = args.get("project")
        if isinstance(raw_proj, str) and raw_proj.strip():
            proj, p_code, p_err = await _resolve_project_ref(raw_proj, orchestrator=orchestrator)
            if proj is None:
                return _handler_err(p_code or "UNKNOWN_PROJECT", p_err or "Unknown project.")
            project_id = int(proj["id"])

        raw_limit = args.get("limit")
        if raw_limit is not None and not isinstance(raw_limit, bool):
            try:
                limit = max(1, min(50, int(raw_limit)))
            except (TypeError, ValueError):
                limit = 20
        else:
            limit = 20

        rows = await asyncio.to_thread(orchestrator.memory.list_project_runs, project_id=project_id, limit=limit)
        active_set = set(orchestrator.active_run_ids())
        proj_cache: dict[int, dict[str, Any] | None] = {}
        compact: list[dict[str, Any]] = []
        for r in rows:
            pid = int(r["project_id"])
            if pid not in proj_cache:
                proj_cache[pid] = await asyncio.to_thread(orchestrator.memory.get_project, pid)
            p_info = proj_cache[pid]
            compact.append(
                {
                    "run_id": int(r["id"]),
                    "project_id": pid,
                    "parent_run_id": r.get("parent_run_id"),
                    "root": str(p_info["root_alias"]) if p_info is not None else None,
                    "slug": str(p_info["slug"]) if p_info is not None else None,
                    "workspace_alias": f"project_{pid}",
                    "mode": str(r["mode"]),
                    "status": str(r["status"]),
                    "is_active": int(r["id"]) in active_set,
                    "created_at": r.get("created_at"),
                    "updated_at": r.get("updated_at"),
                    "duration_s": r.get("duration_s"),
                    "exit_code": r.get("exit_code"),
                    "changed_files_count": len(r.get("changed_files") or []),
                    "soft_denials_count": len(r.get("soft_denials") or []),
                    "can_continue": bool(
                        str(r.get("status", "")) in _TERMINAL_RUN_STATUSES
                        and str(r.get("agy_conversation_id") or "").strip()
                    ),
                    "error": r.get("error"),
                }
            )
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(compact), "runs": compact}, ensure_ascii=True),
            summary=f"listed {len(compact)} project run(s)",
        )

    async def _check_project_cancel(args: dict[str, Any], ctx: ToolContext) -> ToolResult | None:
        if orchestrator is None:
            return _precond_fail("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        if not orchestrator.config.enabled:
            return _precond_fail("PROJECTS_DISABLED", "Project execution is disabled in plugins.toml.")
        if ctx.trigger_source != "user_chat":
            return _precond_fail(
                "UNTRUSTED_SOURCE",
                "project_cancel_run is only permitted from trusted user chat.",
            )
        _ = args
        return None

    async def _handle_project_run_batch(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if orchestrator is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        if ctx.trigger_source != "user_chat":
            return _handler_err("UNTRUSTED_SOURCE", "project_run_batch is only permitted from trusted user chat.")
        proj, p_code, p_err = await _resolve_project_ref(args.get("project"), orchestrator=orchestrator)
        if proj is None:
            return _handler_err(p_code or "UNKNOWN_PROJECT", p_err or "Unknown project.")
        raw_tasks = args.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return _handler_err("INVALID_TASK", "tasks must be a non-empty list of strings.")
        raw_mode = args.get("mode")
        eff_mode = (
            str(raw_mode).strip().lower()
            if isinstance(raw_mode, str) and raw_mode.strip()
            else orchestrator.config.default_mode
        )
        res = await orchestrator.start_batch(
            project_id=int(proj["id"]),
            tasks=[str(t) for t in raw_tasks],
            mode=eff_mode,
            auto_merge=bool(args.get("auto_merge", True)),
            trigger_source=ctx.trigger_source,
            thread_id=str(getattr(ctx, "thread_id", "default") or "default"),
        )
        if not res.get("ok"):
            return _handler_err("BATCH_FAILED", str(res.get("error") or "Failed starting project batch."), errors=res.get("errors"))
        return ToolResult(
            ok=True,
            output=json.dumps(res, ensure_ascii=True),
            summary=f"queued {res['queued_count']} parallel worktree task(s) on {proj['slug']}",
        )

    async def _handle_project_cancel_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if orchestrator is None:
            return _handler_err("PROJECTS_UNAVAILABLE", "Project orchestrator is unavailable.")
        if ctx.trigger_source != "user_chat":
            return _handler_err("UNTRUSTED_SOURCE", "project_cancel_run is only permitted from trusted user chat.")

        rid = _parse_pos_int(args.get("run_id"))
        if rid is None:
            return _handler_err("UNKNOWN_RUN", "Invalid positive integer run_id.")

        raw_reason = args.get("reason")
        reason = (
            sanitize_rsi_text(raw_reason, max_len=160, single_line=True)
            if isinstance(raw_reason, str) and raw_reason.strip()
            else "user"
        )
        cancelled = await orchestrator.cancel_run(rid, reason=reason)
        row = (
            await asyncio.to_thread(orchestrator.memory.get_project_run, rid)
            if orchestrator.memory is not None
            else None
        )
        if row is None and not cancelled:
            return _handler_err("UNKNOWN_RUN", f"Project run #{rid} not found.")
        status = str(row["status"]) if row is not None else ("cancelled" if cancelled else "unknown")
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "run_id": rid, "cancelled": bool(cancelled), "status": status},
                ensure_ascii=True,
            ),
            summary=f"cancel project run #{rid}: cancelled={cancelled} ({status})",
        )

    registry.register(
        ToolSpec(
            name="project_list_roots",
            description=(
                "List configured project roots, rejected roots, registered projects (with workspace aliases "
                "project_<id>), and agy CLI preflight status."
            ),
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_project_list_roots,
            mutating=False,
            worker_allowed=False,
            untrusted_output=False,
            source="projects",
        )
    )
    registry.register(
        ToolSpec(
            name="project_create",
            description=(
                "Create or adopt a project folder anywhere on disk (via abs_path) or under a configured "
                "[projects.roots] alias, optionally queuing an initial agy coding task immediately."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "root": {
                        "type": ["string", "null"],
                        "description": "Configured [projects.roots] alias, or null when abs_path or default root applies.",
                    },
                    "name": {
                        "type": ["string", "null"],
                        "description": "Folder slug (optional when abs_path is provided).",
                    },
                    "abs_path": {
                        "type": ["string", "null"],
                        "description": "Optional direct absolute or '~'-prefixed folder path anywhere on disk.",
                    },
                    "description": {
                        "type": ["string", "null"],
                        "description": "Optional short description written to bootstrap README.md.",
                    },
                    "if_exists": {
                        "type": "string",
                        "enum": ["fail", "adopt"],
                        "description": "'fail' to reject existing non-empty dirs, or 'adopt' to register an existing folder.",
                    },
                    "initial_task": {
                        "type": ["string", "null"],
                        "description": "Optional initial coding task to queue immediately after creation.",
                    },
                    "initial_mode": {
                        "type": ["string", "null"],
                        "enum": ["plan", "accept-edits", "auto", None],
                        "description": "Optional agy mode for initial_task (null uses configured default_mode).",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_project_create,
            mutating=True,
            worker_allowed=False,
            untrusted_output=False,
            source="projects",
            precondition_checker=_check_project_create,
        )
    )
    registry.register(
        ToolSpec(
            name="project_run_task",
            description=(
                "Queue an asynchronous background agy CLI task inside an existing registered project folder "
                "OR any absolute directory path on disk (auto-adopted). "
                "Returns run_id immediately; inspect progress/results via project_inspect_run."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": "Project reference ('project_<id>', '<root_alias>/<slug>', OR any absolute directory path on disk).",
                    },
                    "task": {
                        "type": "string",
                        "description": "Task instructions for agy (non-empty, <= 8000 chars, not starting with '/').",
                    },
                    "mode": {
                        "type": ["string", "null"],
                        "enum": ["plan", "accept-edits", "auto", None],
                        "description": "agy permission mode ('plan' is read-only; 'accept-edits'/'auto' require approval; null uses default_mode).",
                    },
                    "extra_dirs": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional list of up to 4 additional registered project refs ('project_<id>' or 'root/slug') for --add-dir.",
                    },
                    "isolate_worktree": {
                        "type": ["boolean", "null"],
                        "description": "When true on a git-initialized project, run in an isolated sibling git worktree and auto-merge back to the local branch.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_resolve_project_run_tier,
            handler=_handle_project_run,
            mutating=True,
            worker_allowed=False,
            untrusted_output=False,
            source="projects",
            precondition_checker=_check_project_run,
        )
    )
    registry.register(
        ToolSpec(
            name="project_run_batch",
            description=(
                "Launch multiple parallel coding tasks simultaneously on the same git-initialized user project using "
                "isolated sibling worktrees, auto-detected verification, and serialized local branch merging."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "project": {
                        "type": "string",
                        "description": "Project reference ('project_<id>', '<root_alias>/<slug>', or absolute git directory path).",
                    },
                    "tasks": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of independent tasks to execute concurrently in isolated git worktrees.",
                    },
                    "mode": {
                        "type": ["string", "null"],
                        "enum": ["plan", "accept-edits", "auto", None],
                    },
                    "auto_merge": {
                        "type": ["boolean", "null"],
                        "description": "Automatically merge verified worktree branches into the project's active local branch (default true).",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_project_run_batch,
            mutating=True,
            worker_allowed=False,
            untrusted_output=False,
            source="projects",
        )
    )
    registry.register(
        ToolSpec(
            name="project_continue_task",
            description=(
                "Queue an asynchronous follow-up turn on a completed/terminal project run's agy conversation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "integer",
                        "description": "Terminal parent project run ID with a recorded agy_conversation_id.",
                    },
                    "task": {
                        "type": "string",
                        "description": "Follow-up task instructions for agy.",
                    },
                    "mode": {
                        "type": ["string", "null"],
                        "enum": ["plan", "accept-edits", "auto", None],
                        "description": "Optional mode override (null inherits parent run's mode and requires approval).",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_resolve_project_continue_tier,
            handler=_handle_project_continue,
            mutating=True,
            worker_allowed=False,
            untrusted_output=False,
            source="projects",
            precondition_checker=_check_project_continue,
        )
    )
    registry.register(
        ToolSpec(
            name="project_inspect_run",
            description=(
                "Inspect a project run's status, timestamps, steps, response, changed files, and soft denials. "
                "Returned agy output is untrusted and taints ONLY the current turn (hiding project_create, "
                "project_run_task, and project_continue_task until the next user message). Use project_list_runs "
                "(untainted) if you need run status/can_continue metadata before launching a run in the same turn."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "integer",
                        "description": "Numeric project run ID.",
                    },
                    "include_steps": {
                        "type": "boolean",
                        "description": "Whether to include the recent step updates list (last 40).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_project_inspect_run,
            mutating=False,
            worker_allowed=False,
            untrusted_output=False,
            max_output_chars=64_000,
            source="projects",
        )
    )
    registry.register(
        ToolSpec(
            name="project_list_runs",
            description="List recent background project runs, optionally filtered by project ('project_<id>' or 'root/slug').",
            parameters={
                "type": "object",
                "properties": {
                    "project": {
                        "type": ["string", "null"],
                        "description": "Optional project reference ('project_<id>' or '<root_alias>/<slug>') or null for all.",
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": "Max rows (1..50).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_project_list_runs,
            mutating=False,
            worker_allowed=False,
            untrusted_output=False,
            source="projects",
        )
    )
    registry.register(
        ToolSpec(
            name="project_cancel_run",
            description="Cancel an active background project run and kill its agy process tree.",
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "integer",
                        "description": "Numeric active project run ID to cancel.",
                    },
                    "reason": {
                        "type": ["string", "null"],
                        "description": "Optional short cancellation reason.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_project_cancel_run,
            mutating=False,
            worker_allowed=False,
            untrusted_output=False,
            source="projects",
            precondition_checker=_check_project_cancel,
        )
    )
