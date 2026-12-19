from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Final

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import (
    WorkspaceAmbiguityError,
    WorkspaceManager,
    WorkspaceSecurityError,
    build_sanitized_subprocess_env,
    hidden_window_creationflags,
    resolve_console_python,
)

logger = logging.getLogger(__name__)

MAX_CHECK_OUTPUT_BYTES: Final[int] = 16_384
DEFAULT_CHECK_TIMEOUT_S: Final[float] = 25.0

ALLOWED_EXECUTABLES: Final[frozenset[str]] = frozenset(
    {
        "python",
        "python.exe",
        "pythonw",
        "pythonw.exe",
        "python3",
        "python3.exe",
        "pythonw3",
        "pythonw3.exe",
        "pytest",
        "pytest.exe",
        "git",
        "git.exe",
        "ruff",
        "ruff.exe",
        "mypy",
        "mypy.exe",
        "godot",
        "godot.exe",
        "javac",
        "javac.exe",
        "java",
        "java.exe",
        "mvn",
        "mvn.cmd",
        "gradle",
        "gradle.bat",
    }
)
_FORBIDDEN_SHELL_EXECS: Final[frozenset[str]] = frozenset(
    {"cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "bash", "sh", "zsh", "wsl", "wsl.exe"}
)
_META_CHAR_RE = re.compile(r"[;&|`$><\n\r\0]")


@dataclass(frozen=True, slots=True)
class DevCheckPreset:
    """Allowlisted non-shell verification preset."""

    name: str
    argv: tuple[str, ...]
    supports_target: bool = True
    read_only_check: bool = False
    auto_approve: bool = False
    timeout_s: float = DEFAULT_CHECK_TIMEOUT_S


def _validate_executable(exe: str) -> None:
    base = Path(str(exe or "").strip()).name.lower()
    if not base or base in _FORBIDDEN_SHELL_EXECS or base not in ALLOWED_EXECUTABLES:
        raise ValueError(f"Executable {exe!r} is not in the non-shell dev_checks allowlist.")


def _normalize_preset_argv(argv: Sequence[str]) -> tuple[str, ...]:
    tokens = tuple(str(tok) for tok in argv if str(tok))
    if not tokens:
        return ()
    head_low = Path(tokens[0].strip()).name.lower()
    if head_low in ("pythonw", "pythonw.exe", "pythonw3", "pythonw3.exe"):
        return (resolve_console_python(tokens[0]), *tokens[1:])
    return tokens


def default_dev_presets() -> dict[str, DevCheckPreset]:
    py_exe = resolve_console_python()
    return {
        "pytest": DevCheckPreset(
            name="pytest",
            argv=(py_exe, "-m", "pytest", "-q"),
            supports_target=True,
            read_only_check=False,
            auto_approve=False,
        ),
        "python_syntax": DevCheckPreset(
            name="python_syntax",
            argv=(py_exe, "-m", "py_compile"),
            supports_target=True,
            read_only_check=True,
            auto_approve=True,
        ),
        "git_diff_stat": DevCheckPreset(
            name="git_diff_stat",
            argv=("git", "diff", "--stat"),
            supports_target=False,
            read_only_check=True,
            auto_approve=True,
        ),
    }


def load_dev_presets(global_config: Mapping[str, Any] | None) -> dict[str, DevCheckPreset]:
    presets = default_dev_presets()
    if not isinstance(global_config, Mapping):
        return presets
    agent_cfg = global_config.get("agent", {})
    if not isinstance(agent_cfg, Mapping):
        return presets
    checks_cfg = agent_cfg.get("dev_checks", {})
    if not isinstance(checks_cfg, Mapping):
        return presets

    for raw_name, raw_entry in checks_cfg.items():
        name = str(raw_name).strip().lower()
        if not name or not isinstance(raw_entry, Mapping):
            continue
        raw_cmd = raw_entry.get("command")
        if isinstance(raw_cmd, Sequence) and not isinstance(raw_cmd, (str, bytes)):
            argv = _normalize_preset_argv([str(tok) for tok in raw_cmd if str(tok)])
        elif name in presets:
            argv = _normalize_preset_argv(presets[name].argv)
        else:
            continue
        if not argv:
            continue
        try:
            _validate_executable(argv[0])
        except ValueError as exc:
            logger.warning("Ignoring disallowed dev_check preset %r: %s", name, exc)
            continue
        read_only = bool(raw_entry.get("read_only", presets[name].read_only_check if name in presets else False))
        auto_approve = bool(raw_entry.get("auto_approve", False)) and read_only
        supports_target = bool(raw_entry.get("supports_target", presets[name].supports_target if name in presets else True))
        timeout_s = max(1.0, min(60.0, float(raw_entry.get("timeout_s", DEFAULT_CHECK_TIMEOUT_S))))
        presets[name] = DevCheckPreset(
            name=name,
            argv=argv,
            supports_target=supports_target,
            read_only_check=read_only,
            auto_approve=auto_approve,
            timeout_s=timeout_s,
        )
    return presets


def _summarize_check_failure(stdout: str, stderr: str, exit_code: int) -> str:
    combined_lines = [ln.strip() for ln in (stderr + "\n" + stdout).splitlines() if ln.strip()]
    for ln in reversed(combined_lines):
        if any(tok in ln for tok in ("FAILED ", "ERROR:", "SCRIPT ERROR:", "Exception", "Error:", "SyntaxError")):
            return ln[:220]
    if combined_lines:
        return combined_lines[-1][:220]
    return f"exit_code={exit_code}"


def _tail_capped_text(raw_bytes: bytes, *, max_bytes: int = MAX_CHECK_OUTPUT_BYTES) -> str:
    if len(raw_bytes) <= max_bytes:
        return raw_bytes.decode("utf-8", errors="replace")
    tail = raw_bytes[-max_bytes:]
    return "... [output truncated to 16 KB] ...\n" + tail.decode("utf-8", errors="replace")


def _validate_target_arg(
    mgr: WorkspaceManager,
    alias: str,
    target: str,
    *,
    preset_name: str,
) -> str:
    raw = str(target or "").strip()
    if not raw:
        raise ValueError("Target must not be empty.")
    if _META_CHAR_RE.search(raw):
        raise WorkspaceSecurityError(f"Shell metacharacters are forbidden in target: {raw!r}")
    if raw.startswith("-"):
        raise WorkspaceSecurityError(f"Option-flag targets are forbidden: {raw!r}")

    # Allow pytest nodeid syntax `path/to/test.py::test_name` while still jailing the path part.
    file_part = raw.split("::", 1)[0] if preset_name == "pytest" else raw
    _, root, resolved = mgr.resolve_safe_path(alias, file_part, must_exist=True)
    rel_posix = resolved.relative_to(root).as_posix()
    if preset_name == "pytest" and "::" in raw:
        node_part = raw.split("::", 1)[1]
        if _META_CHAR_RE.search(node_part):
            raise WorkspaceSecurityError(f"Forbidden characters in pytest nodeid: {raw!r}")
        return f"{rel_posix}::{node_part}"
    return rel_posix


async def _handle_dev_run_check(
    args: dict[str, Any],
    ctx: ToolContext,
    *,
    presets: Mapping[str, DevCheckPreset],
) -> ToolResult:
    preset_name = str(args.get("preset") or "").strip().lower()
    preset = presets.get(preset_name)
    if preset is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Unknown dev check preset: {preset_name!r}. Allowed: {sorted(presets)}"}),
            summary=f"unknown preset {preset_name}",
            is_dev_tool=True,
        )

    mgr = ctx.workspace_manager if isinstance(ctx.workspace_manager, WorkspaceManager) else WorkspaceManager.from_global_config(ctx.global_config)
    ws_arg = args.get("workspace")
    try:
        alias, root = mgr.resolve_workspace(
            str(ws_arg) if ws_arg is not None else None,
            state=ctx.state,
        )
    except (WorkspaceSecurityError, WorkspaceAmbiguityError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"blocked: {exc}", is_dev_tool=True)

    argv = list(_normalize_preset_argv(preset.argv))
    if not argv:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Preset '{preset.name}' has an empty command."}),
            summary=f"empty command for {preset.name}",
            is_dev_tool=True,
        )
    try:
        _validate_executable(argv[0])
    except ValueError as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}),
            summary=f"blocked: {exc}",
            is_dev_tool=True,
        )

    raw_target = args.get("target")
    if raw_target is not None and str(raw_target).strip():
        if not preset.supports_target:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Preset '{preset.name}' does not accept a target argument."}),
                summary=f"target unsupported for {preset.name}",
                is_dev_tool=True,
            )
        try:
            safe_target = _validate_target_arg(mgr, alias, str(raw_target), preset_name=preset.name)
        except (WorkspaceSecurityError, FileNotFoundError, ValueError) as exc:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": str(exc)}),
                summary=f"invalid target: {exc}",
                is_dev_tool=True,
            )
        argv.append(safe_target)
    elif preset.name == "python_syntax":
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "python_syntax requires a relative Python file target."}),
            summary="missing target",
            is_dev_tool=True,
        )

    t0 = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(root),
            env=build_sanitized_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_window_creationflags(),
        )
    except OSError as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}),
            summary=f"spawn failed: {exc}",
            is_dev_tool=True,
        )
    timed_out = False
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=preset.timeout_s)
    except TimeoutError:
        timed_out = True
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except (TimeoutError, ProcessLookupError):
            out_b, err_b = b"", b""

    duration_ms = int(round((time.monotonic() - t0) * 1000.0))
    exit_code = int(proc.returncode if proc.returncode is not None else -1)
    stdout_text = _tail_capped_text(out_b, max_bytes=MAX_CHECK_OUTPUT_BYTES // 2)
    stderr_text = _tail_capped_text(err_b, max_bytes=MAX_CHECK_OUTPUT_BYTES // 2)
    ok = (not timed_out) and exit_code == 0
    failed_summary = "" if ok else ("timed out" if timed_out else _summarize_check_failure(stdout_text, stderr_text, exit_code))

    payload = {
        "ok": ok,
        "workspace": alias,
        "preset": preset.name,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "timed_out": timed_out,
        "failed_summary": failed_summary,
        "stdout_tail": "\n".join(stdout_text.splitlines()[-40:]),
        "stderr_tail": "\n".join(stderr_text.splitlines()[-40:]),
    }
    return ToolResult(
        ok=ok,
        output=json.dumps(payload, ensure_ascii=True),
        summary=f"{preset.name} ({alias}) exit={exit_code} in {duration_ms}ms",
        is_dev_tool=True,
    )


def register_dev_runner_tools(
    registry: ToolRegistry,
    global_config: Mapping[str, Any] | None = None,
) -> dict[str, DevCheckPreset]:
    """Register guarded allowlisted `dev_run_check` runner tool."""
    presets = load_dev_presets(global_config)

    def _resolve_tier(args: Mapping[str, Any]) -> ToolTier:
        pname = str(args.get("preset") or "").strip().lower()
        p = presets.get(pname)
        if p is not None and p.auto_approve and p.read_only_check:
            return ToolTier.READ_ONLY
        return ToolTier.APPROVAL_REQUIRED

    async def _handler(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _handle_dev_run_check(args, ctx, presets=presets)

    registry.register(
        ToolSpec(
            name="dev_run_check",
            description=(
                "Run an allowlisted verification preset inside a workspace (shell=False). "
                f"Available presets: {', '.join(sorted(presets.keys()))}."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "workspace": {"type": ["string", "null"], "description": "Workspace alias or null."},
                    "preset": {
                        "type": "string",
                        "enum": sorted(presets.keys()),
                        "description": "Allowlisted check preset name.",
                    },
                    "target": {"type": ["string", "null"], "description": "Optional relative file/test target inside workspace."},
                },
            },
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=_handler,
            mutating=False,
            worker_allowed=False,
            is_dev_tool=True,
            source="dev_runner",
            tier_resolver=_resolve_tier,
        )
    )
    return presets
