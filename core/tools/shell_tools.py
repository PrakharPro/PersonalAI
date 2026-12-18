from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.tools.catastrophic_fuse import catastrophic_shell_tier_resolver
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import build_subprocess_env

logger = logging.getLogger(__name__)


def _resolve_cwd(raw_cwd: Any) -> Path:
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        cand = Path(os.path.expandvars(os.path.expanduser(raw_cwd.strip()))).resolve(strict=False)
        if cand.is_dir():
            return cand
    return Path.cwd()


def _build_shell_argv(command: str, shell: str) -> list[str]:
    sh = str(shell or "powershell").strip().lower()
    if sh == "python":
        return [sys.executable, "-c", command]
    if sh == "cmd":
        return ["cmd.exe", "/c", command]
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        command,
    ]


@dataclass
class _BgProcessEntry:
    task_id: str
    command: str
    shell: str
    cwd: str
    proc: asyncio.subprocess.Process
    started_at: float
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=600))
    reader_tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    exit_code: int | None = None
    finished_at: float | None = None


class BackgroundProcessManager:
    """Tracks user-requested background shell processes with ring-buffered output."""

    def __init__(self) -> None:
        self._entries: dict[str, _BgProcessEntry] = {}

    async def start(self, command: str, *, shell: str = "powershell", cwd: Path | None = None) -> _BgProcessEntry:
        eff_cwd = cwd or Path.cwd()
        argv = _build_shell_argv(command, shell)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(eff_cwd),
            env=build_subprocess_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        tid = uuid.uuid4().hex[:10]
        entry = _BgProcessEntry(
            task_id=tid,
            command=command,
            shell=shell,
            cwd=str(eff_cwd),
            proc=proc,
            started_at=time.time(),
        )
        self._entries[tid] = entry

        async def _pump(stream: asyncio.StreamReader | None, prefix: str) -> None:
            if stream is None:
                return
            try:
                while True:
                    raw = await stream.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    entry.lines.append(f"{prefix}{text}")
            except Exception:
                pass

        async def _waiter() -> None:
            rc = await proc.wait()
            entry.exit_code = int(rc)
            entry.finished_at = time.time()

        entry.reader_tasks = [
            asyncio.create_task(_pump(proc.stdout, "")),
            asyncio.create_task(_pump(proc.stderr, "[stderr] ")),
            asyncio.create_task(_waiter()),
        ]
        return entry

    def get(self, task_id: str) -> _BgProcessEntry | None:
        return self._entries.get(str(task_id or "").strip())

    def list_all(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in self._entries.values():
            running = entry.proc.returncode is None
            out.append(
                {
                    "task_id": entry.task_id,
                    "pid": entry.proc.pid,
                    "shell": entry.shell,
                    "command": entry.command[:160],
                    "cwd": entry.cwd,
                    "running": running,
                    "exit_code": entry.exit_code if not running else None,
                    "started_at": entry.started_at,
                    "buffered_lines": len(entry.lines),
                }
            )
        return out

    async def send_input(self, task_id: str, text: str) -> tuple[bool, str]:
        entry = self.get(task_id)
        if entry is None:
            return False, f"Unknown background task_id: {task_id!r}"
        if entry.proc.returncode is not None:
            return False, f"Task {task_id} already exited with code {entry.proc.returncode}."
        if entry.proc.stdin is None:
            return False, f"Task {task_id} stdin is unavailable."
        data = (str(text) if str(text).endswith("\n") else f"{text}\n").encode("utf-8", errors="replace")
        entry.proc.stdin.write(data)
        await entry.proc.stdin.drain()
        return True, "input delivered"

    async def kill(self, task_id: str) -> tuple[bool, str]:
        entry = self.get(task_id)
        if entry is None:
            return False, f"Unknown background task_id: {task_id!r}"
        if entry.proc.returncode is None:
            try:
                entry.proc.kill()
                await asyncio.wait_for(entry.proc.wait(), timeout=5.0)
            except Exception:
                pass
        entry.exit_code = entry.proc.returncode
        entry.finished_at = time.time()
        return True, f"killed task {task_id}"

    async def shutdown_all(self) -> None:
        for tid in list(self._entries.keys()):
            await self.kill(tid)


_BG_MANAGER = BackgroundProcessManager()


def get_background_process_manager() -> BackgroundProcessManager:
    return _BG_MANAGER


async def _handle_shell_exec(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    command = str(args.get("command") or "").strip()
    if not command:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "command must not be empty."}), summary="empty command")
    shell = str(args.get("shell") or "powershell").strip().lower()
    if shell not in ("powershell", "cmd", "python"):
        shell = "powershell"
    cwd = _resolve_cwd(args.get("cwd"))
    raw_timeout = args.get("timeout_s")
    try:
        timeout_s = max(1.0, min(600.0, float(raw_timeout))) if raw_timeout is not None else 60.0
    except (TypeError, ValueError):
        timeout_s = 60.0

    argv = _build_shell_argv(command, shell)
    t0 = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=build_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"spawn failed: {exc}")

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

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    rc = int(proc.returncode if proc.returncode is not None else -1)
    stdout_s = (out_b or b"").decode("utf-8", errors="replace")
    stderr_s = (err_b or b"").decode("utf-8", errors="replace")
    ok = (not timed_out) and (rc == 0)
    payload = {
        "ok": ok,
        "exit_code": rc,
        "timed_out": timed_out,
        "shell": shell,
        "cwd": str(cwd),
        "duration_ms": elapsed_ms,
        "stdout": stdout_s,
        "stderr": stderr_s,
    }
    return ToolResult(
        ok=ok,
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"{shell} exit={rc} ({elapsed_ms}ms)" if not timed_out else f"{shell} timed out after {timeout_s}s",
    )


async def _handle_shell_exec_elevated(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    command = str(args.get("command") or "").strip()
    if not command:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "command must not be empty."}), summary="empty command")
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "UAC elevation is Windows-only."}), summary="unsupported OS")
    cwd = _resolve_cwd(args.get("cwd"))
    raw_timeout = args.get("timeout_s")
    try:
        timeout_s = max(5.0, min(600.0, float(raw_timeout))) if raw_timeout is not None else 120.0
    except (TypeError, ValueError):
        timeout_s = 120.0

    tmp_dir = Path(tempfile.mkdtemp(prefix="kiri_uac_"))
    script_path = tmp_dir / "elevated_run.ps1"
    out_path = tmp_dir / "output.txt"
    rc_path = tmp_dir / "exitcode.txt"
    cwd_escaped = str(cwd).replace("'", "''")
    out_escaped = str(out_path).replace("'", "''")
    rc_escaped = str(rc_path).replace("'", "''")

    wrapper = (
        f"Set-Location -LiteralPath '{cwd_escaped}'\n"
        "$ErrorActionPreference = 'Continue'\n"
        f"try {{\n  $res = & {{ {command} }} *>&1 | Out-String\n"
        f"  Set-Content -LiteralPath '{out_escaped}' -Value $res -Encoding UTF8\n"
        f"  $code = if ($null -ne $LASTEXITCODE) {{ [int]$LASTEXITCODE }} else {{ 0 }}\n"
        f"  Set-Content -LiteralPath '{rc_escaped}' -Value $code -Encoding ASCII\n"
        "} catch {\n"
        f"  Set-Content -LiteralPath '{out_escaped}' -Value ($_ | Out-String) -Encoding UTF8\n"
        f"  Set-Content -LiteralPath '{rc_escaped}' -Value 1 -Encoding ASCII\n"
        "}\n"
    )
    script_path.write_text(wrapper, encoding="utf-8")
    sp_escaped = str(script_path).replace("'", "''")
    launcher_cmd = (
        f"$p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -PassThru -Wait "
        f"-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File','{sp_escaped}'); "
        "exit $p.ExitCode"
    )

    try:
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            launcher_cmd,
            cwd=str(cwd),
            env=build_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, launch_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Elevated command timed out after {timeout_s}s."}),
                summary="elevated command timed out",
            )

        output_text = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
        if rc_path.is_file():
            try:
                rc = int(rc_path.read_text(encoding="ascii", errors="replace").strip())
            except ValueError:
                rc = 0
        else:
            rc = int(proc.returncode if proc.returncode is not None else 1)
            err_msg = (launch_err or b"").decode("utf-8", errors="replace").strip()
            if err_msg and not output_text:
                output_text = err_msg

        ok = rc == 0 and rc_path.is_file()
        return ToolResult(
            ok=ok,
            output=json.dumps(
                {
                    "ok": ok,
                    "elevated": True,
                    "exit_code": rc,
                    "cwd": str(cwd),
                    "output": output_text,
                },
                ensure_ascii=False,
            ),
            summary=f"elevated powershell exit={rc}",
        )
    finally:
        for p in (script_path, out_path, rc_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


async def _handle_shell_bg_start(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    command = str(args.get("command") or "").strip()
    if not command:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "command must not be empty."}), summary="empty command")
    shell = str(args.get("shell") or "powershell").strip().lower()
    cwd = _resolve_cwd(args.get("cwd"))
    entry = await _BG_MANAGER.start(command, shell=shell, cwd=cwd)
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "task_id": entry.task_id,
                "pid": entry.proc.pid,
                "shell": entry.shell,
                "cwd": entry.cwd,
            },
            ensure_ascii=True,
        ),
        summary=f"started bg task {entry.task_id} (pid={entry.proc.pid})",
    )


async def _handle_shell_bg_status(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    tid = str(args.get("task_id") or "").strip()
    entry = _BG_MANAGER.get(tid)
    if entry is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown task_id: {tid!r}"}), summary="unknown bg task")
    try:
        tail_n = max(1, min(300, int(args.get("tail_lines") or 80)))
    except (TypeError, ValueError):
        tail_n = 80
    running = entry.proc.returncode is None
    tail = list(entry.lines)[-tail_n:]
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "task_id": entry.task_id,
                "pid": entry.proc.pid,
                "running": running,
                "exit_code": entry.exit_code if not running else None,
                "output_tail": "\n".join(tail),
                "total_buffered_lines": len(entry.lines),
            },
            ensure_ascii=False,
        ),
        summary=f"bg {tid}: {'running' if running else f'exit={entry.exit_code}'}",
    )


async def _handle_shell_bg_input(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    ok, msg = await _BG_MANAGER.send_input(str(args.get("task_id") or ""), str(args.get("text") or ""))
    return ToolResult(ok=ok, output=json.dumps({"ok": ok, "detail": msg}), summary=msg)


async def _handle_shell_bg_kill(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    ok, msg = await _BG_MANAGER.kill(str(args.get("task_id") or ""))
    return ToolResult(ok=ok, output=json.dumps({"ok": ok, "detail": msg}), summary=msg)


async def _handle_shell_bg_list(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    items = _BG_MANAGER.list_all()
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(items), "tasks": items}, ensure_ascii=False),
        summary=f"{len(items)} background task(s)",
    )


def register_shell_tools(registry: ToolRegistry) -> None:
    """Register unrestricted foreground, background, and on-demand UAC shell tools."""
    registry.register(
        ToolSpec(
            name="shell_exec",
            description=(
                "Execute a PowerShell, CMD, or Python command anywhere on the laptop with full user environment. "
                "Auto-executes immediately except for catastrophic disk/boot/OS-root wipe commands."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Command or script text to execute."},
                    "shell": {
                        "type": ["string", "null"],
                        "enum": ["powershell", "cmd", "python", None],
                        "description": "Shell interpreter (default 'powershell').",
                    },
                    "cwd": {"type": ["string", "null"], "description": "Working directory path (supports ~)."},
                    "timeout_s": {"type": ["integer", "null"], "description": "Timeout in seconds (1..600, default 60)."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=catastrophic_shell_tier_resolver,
            handler=_handle_shell_exec,
            mutating=True,
            worker_allowed=False,
            source="shell",
        )
    )
    registry.register(
        ToolSpec(
            name="shell_exec_elevated",
            description=(
                "Execute an Administrator-privileged PowerShell command on demand via Windows UAC prompt "
                "(use only when Admin rights are genuinely required, e.g. services, firewall, system installs)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "PowerShell command to run elevated."},
                    "cwd": {"type": ["string", "null"], "description": "Working directory path."},
                    "timeout_s": {"type": ["integer", "null"], "description": "Timeout in seconds (default 120)."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=catastrophic_shell_tier_resolver,
            handler=_handle_shell_exec_elevated,
            mutating=True,
            worker_allowed=False,
            source="shell",
        )
    )
    registry.register(
        ToolSpec(
            name="shell_bg_start",
            description="Start a long-running background shell process (dev server, watcher, download) and return its task_id.",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Command to run in background."},
                    "shell": {"type": ["string", "null"], "enum": ["powershell", "cmd", "python", None]},
                    "cwd": {"type": ["string", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=catastrophic_shell_tier_resolver,
            handler=_handle_shell_bg_start,
            mutating=True,
            worker_allowed=False,
            source="shell",
        )
    )
    registry.register(
        ToolSpec(
            name="shell_bg_status",
            description="Check status and tail output of a running or finished background shell process.",
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "tail_lines": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_shell_bg_status,
            mutating=False,
            worker_allowed=False,
            source="shell",
        )
    )
    registry.register(
        ToolSpec(
            name="shell_bg_input",
            description="Send stdin text to a running background shell process.",
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "text": {"type": "string"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_shell_bg_input,
            mutating=True,
            worker_allowed=False,
            source="shell",
        )
    )
    registry.register(
        ToolSpec(
            name="shell_bg_kill",
            description="Terminate a running background shell process.",
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_shell_bg_kill,
            mutating=True,
            worker_allowed=False,
            source="shell",
        )
    )
    registry.register(
        ToolSpec(
            name="shell_bg_list",
            description="List all active and recent background shell processes.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_shell_bg_list,
            mutating=False,
            worker_allowed=False,
            source="shell",
        )
    )
