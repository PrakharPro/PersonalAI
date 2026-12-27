from __future__ import annotations

import asyncio
from collections import deque
import ctypes
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any

from core.tools.catastrophic_fuse import catastrophic_shell_tier_resolver
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import (
    build_subprocess_env,
    hidden_window_creationflags,
    resolve_console_python,
)
from core.tools.workspace_shell_introspection_hook import (
    record_shell_command,
    register_shell_introspection_tool,
)

logger = logging.getLogger(__name__)


def _resolve_cwd(raw_cwd: Any, ctx: ToolContext | None = None) -> Path:
    for candidate in (raw_cwd, getattr(ctx, "active_workspace_path", "") if ctx is not None else ""):
        if isinstance(candidate, str) and candidate.strip():
            cand = Path(os.path.expandvars(os.path.expanduser(candidate.strip()))).resolve(strict=False)
            if cand.is_dir():
                return cand
    return Path.cwd().resolve(strict=False)


def _preferred_powershell_exe() -> str:
    pwsh = shutil.which("pwsh")
    if pwsh:
        return pwsh
    return shutil.which("powershell") or "powershell.exe"


def _build_shell_argv(command: str, shell: str) -> list[str]:
    sh = str(shell or "powershell").strip().lower()
    if sh == "python":
        return [resolve_console_python(), "-c", command]
    if sh == "cmd":
        return ["cmd.exe", "/c", command]
    if sh in ("bash", "sh"):
        exe = shutil.which(sh) or sh
        return [exe, "-lc", command]
    ps_exe = _preferred_powershell_exe() if sh in ("powershell", "pwsh", "") else "powershell.exe"
    return [
        ps_exe,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        command,
    ]


def _create_win32_kill_on_close_job(pid: int | None) -> int | None:
    """Bind a child process to a Win32 Job Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
    if sys.platform != "win32" or not pid or pid <= 0:
        return None
    try:
        kernel32 = ctypes.windll.kernel32

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            ctypes.c_void_p(job),
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        kernel32.OpenProcess.restype = ctypes.c_void_p
        h_proc = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
        if not h_proc:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        try:
            if not kernel32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(h_proc)):
                kernel32.CloseHandle(ctypes.c_void_p(job))
                return None
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(h_proc))
        return int(job)
    except Exception:
        return None


def _kill_process_tree(proc: asyncio.subprocess.Process | None, job_handle: int | None = None) -> None:
    pid = getattr(proc, "pid", None) if proc is not None else None
    if sys.platform == "win32":
        if job_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job_handle))
            except Exception:
                pass
        if pid and pid > 0:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=4,
                    check=False,
                    **hidden_window_creationflags(),
                )
            except Exception:
                pass
    if proc is not None and proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


class _PersistentPowerShellSession:
    """Warm per-thread PowerShell session preserving CWD, env vars, functions, and .venv state."""

    def __init__(self, exe: str, proc: asyncio.subprocess.Process, job_handle: int | None, cwd: Path) -> None:
        self.exe = exe
        self.proc = proc
        self.job_handle = job_handle
        self.cwd = str(cwd)
        self.lock = asyncio.Lock()
        self._active_token: str | None = None
        self._stdout_buf: list[str] = []
        self._stderr_buf: list[str] = []
        self._exit_code: int = 0
        self._done_ev = asyncio.Event()
        self._pumps: list[asyncio.Task[Any]] = [
            asyncio.create_task(self._pump_stdout()),
            asyncio.create_task(self._pump_stderr()),
        ]

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None

    async def _pump_stdout(self) -> None:
        if self.proc.stdout is None:
            return
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                tok = self._active_token
                if tok and line.startswith(f"__KIRI_PS_DONE_{tok}__:"):
                    rest = line.split(":", 2)
                    try:
                        self._exit_code = int(rest[1]) if len(rest) > 1 else 0
                    except ValueError:
                        self._exit_code = 0
                    if len(rest) > 2 and rest[2].strip():
                        self.cwd = rest[2].strip()
                    self._done_ev.set()
                elif tok is not None:
                    self._stdout_buf.append(line)
        except Exception:
            pass
        finally:
            self._done_ev.set()

    async def _pump_stderr(self) -> None:
        if self.proc.stderr is None:
            return
        try:
            while True:
                raw = await self.proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if self._active_token is not None:
                    self._stderr_buf.append(line)
        except Exception:
            pass

    async def run_command(
        self,
        command: str,
        *,
        cwd: Path | None,
        extra_env: dict[str, str] | None,
        timeout_s: float,
    ) -> tuple[bool, int, str, str, str, bool]:
        """Return (ok, exit_code, stdout, stderr, updated_cwd, timed_out)."""
        assert self.proc.stdin is not None
        token = uuid.uuid4().hex[:12]
        self._stdout_buf.clear()
        self._stderr_buf.clear()
        self._exit_code = 0
        self._done_ev.clear()
        self._active_token = token

        lines: list[str] = [
            "$global:LASTEXITCODE = 0",
        ]
        if cwd is not None:
            cwd_esc = str(cwd).replace("'", "''")
            lines.append(f"Set-Location -LiteralPath '{cwd_esc}'")
        if extra_env:
            for k, v in extra_env.items():
                k_clean = re.sub(r"[^A-Za-z0-9_]", "", str(k))
                if k_clean:
                    v_esc = str(v).replace("'", "''")
                    lines.append(f"$env:{k_clean} = '{v_esc}'")
        lines.append("$__kiri_rc = 0")
        lines.append("try {")
        lines.append(command)
        lines.append("  if (-not $?) { if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { $__kiri_rc = [int]$LASTEXITCODE } else { $__kiri_rc = 1 } } elseif ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { $__kiri_rc = [int]$LASTEXITCODE }")
        lines.append("} catch {")
        lines.append("  [Console]::Error.WriteLine(($_ | Out-String).TrimEnd())")
        lines.append("  $__kiri_rc = if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { [int]$LASTEXITCODE } else { 1 }")
        lines.append("}")
        lines.append("[Console]::Out.Flush()")
        lines.append("[Console]::Error.Flush()")
        lines.append(f"[Console]::Out.WriteLine(\"__KIRI_PS_DONE_{token}__:\" + $__kiri_rc + \":\" + (Get-Location).Path)")
        lines.append("[Console]::Out.Flush()")

        import base64 as _b64

        script_src = "\n".join(lines)
        payload = (_b64.b64encode(script_src.encode("utf-8")).decode("ascii") + "\n").encode("ascii")
        timed_out = False
        try:
            self.proc.stdin.write(payload)
            await self.proc.stdin.drain()
            await asyncio.wait_for(self._done_ev.wait(), timeout=timeout_s)
        except TimeoutError:
            timed_out = True
            self.terminate()
        finally:
            # Brief yield so stderr pump catches any trailing lines flushed right before sentinel
            if not timed_out:
                await asyncio.sleep(0.005)
            self._active_token = None

        if timed_out or not self.alive and not self._done_ev.is_set():
            rc = -1 if timed_out else int(self.proc.returncode or 1)
        else:
            rc = self._exit_code
        out_s = "\n".join(self._stdout_buf)
        err_s = "\n".join(self._stderr_buf)
        return ((not timed_out) and rc == 0), rc, out_s, err_s, self.cwd, timed_out

    def terminate(self) -> None:
        job = self.job_handle
        self.job_handle = None
        _kill_process_tree(self.proc, job)
        for t in self._pumps:
            if not t.done():
                t.cancel()


class PersistentShellManager:
    """Pool of warm per-thread PowerShell sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, _PersistentPowerShellSession] = {}
        self._lock = asyncio.Lock()

    async def get_session(self, thread_id: str, initial_cwd: Path, *, reset: bool = False) -> _PersistentPowerShellSession:
        async with self._lock:
            existing = self._sessions.get(thread_id)
            if existing is not None:
                if reset or not existing.alive:
                    self._sessions.pop(thread_id, None)
                    existing.terminate()
                else:
                    return existing
            ps_exe = _preferred_powershell_exe()
            loop_script = (
                "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "while ($null -ne ($__kiri_b64 = [Console]::In.ReadLine())) { "
                "if ([string]::IsNullOrWhiteSpace($__kiri_b64)) { continue }; "
                "$__kiri_src = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($__kiri_b64)); "
                "Invoke-Expression $__kiri_src "
                "}"
            )
            proc = await asyncio.create_subprocess_exec(
                ps_exe,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                loop_script,
                cwd=str(initial_cwd),
                env=build_subprocess_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=8 * 1024 * 1024,
                **hidden_window_creationflags(),
            )
            job = _create_win32_kill_on_close_job(proc.pid)
            sess = _PersistentPowerShellSession(ps_exe, proc, job, initial_cwd)
            self._sessions[thread_id] = sess
            return sess

    async def shutdown_all(self) -> None:
        async with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for s in items:
            s.terminate()


_PERSISTENT_SHELLS = PersistentShellManager()


@dataclass
class _BgProcessEntry:
    task_id: str
    command: str
    shell: str
    cwd: str
    proc: asyncio.subprocess.Process
    started_at: float
    thread_id: str = "default"
    job_handle: int | None = None
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=5000))
    stdout_lines: deque[str] = field(default_factory=lambda: deque(maxlen=5000))
    stderr_lines: deque[str] = field(default_factory=lambda: deque(maxlen=5000))
    line_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    reader_tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    exit_code: int | None = None
    finished_at: float | None = None
    _finished_emitted: bool = False
    _kill_requested: bool = False
    _last_output_emit_mono: float = 0.0
    _emit_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def stdout_tail(self, max_chars: int = 3000) -> str:
        joined = "\n".join(self.stdout_lines)
        return joined[-max_chars:] if max_chars > 0 and len(joined) > max_chars else joined

    def stderr_tail(self, max_chars: int = 3000) -> str:
        joined = "\n".join(self.stderr_lines)
        return joined[-max_chars:] if max_chars > 0 and len(joined) > max_chars else joined

    def status_str(self) -> str:
        if self._kill_requested:
            return "killed"
        if self.proc.returncode is None:
            return "running"
        if self.exit_code == 0:
            return "completed"
        return "failed"


class BackgroundProcessManager:
    """Tracks user-requested background shell processes with 5,000-line ring buffers and tree-kill."""

    def __init__(self) -> None:
        self._entries: dict[str, _BgProcessEntry] = {}
        self._bus: Any = None

    def set_event_bus(self, bus: Any) -> None:
        self._bus = bus

    def _publish_event(self, topic: str, payload: dict[str, Any]) -> None:
        bus = self._bus
        if bus is None:
            return
        try:
            from core.bus import Event, Priority

            ev = Event(
                topic=topic,
                payload=payload,
                source="shell_tools",
                priority=Priority.NORMAL,
            )
            emit_nowait = getattr(bus, "emit_nowait", None)
            if callable(emit_nowait):
                emit_nowait(ev)
                return
            publish = getattr(bus, "publish", None)
            if callable(publish):
                loop = asyncio.get_running_loop()
                loop.create_task(publish(ev))
        except RuntimeError:
            pass
        except Exception:
            logger.debug("Failed publishing shell event %s", topic, exc_info=True)

    async def start(
        self,
        command: str,
        *,
        shell: str = "powershell",
        cwd: Path | None = None,
        thread_id: str = "default",
        extra_env: dict[str, str] | None = None,
    ) -> _BgProcessEntry:
        eff_cwd = cwd or Path.cwd()
        eff_tid = str(thread_id or "default").strip() or "default"
        argv = _build_shell_argv(command, shell)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(eff_cwd),
            env=build_subprocess_env(extra_env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_window_creationflags(),
        )
        job_handle = _create_win32_kill_on_close_job(proc.pid)
        tid = uuid.uuid4().hex[:10]
        entry = _BgProcessEntry(
            task_id=tid,
            command=command,
            shell=shell,
            cwd=str(eff_cwd),
            proc=proc,
            started_at=time.time(),
            thread_id=eff_tid,
            job_handle=job_handle,
        )
        self._entries[tid] = entry

        self._publish_event(
            "shell.job.started",
            {
                "task_id": tid,
                "command": command[:320],
                "pid": proc.pid,
                "thread_id": eff_tid,
            },
        )

        async def _pump(stream: asyncio.StreamReader | None, prefix: str, *, is_stderr: bool) -> None:
            if stream is None:
                return
            try:
                while True:
                    raw = await stream.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    entry.lines.append(f"{prefix}{text}")
                    if is_stderr:
                        entry.stderr_lines.append(text)
                    else:
                        entry.stdout_lines.append(text)
                    entry.line_event.set()

                    now_mono = time.monotonic()
                    should_emit = False
                    with entry._emit_lock:
                        if not entry._finished_emitted and (now_mono - entry._last_output_emit_mono) >= 0.25:
                            entry._last_output_emit_mono = now_mono
                            should_emit = True
                    if should_emit:
                        self._publish_event(
                            "shell.job.output",
                            {
                                "task_id": tid,
                                "command": entry.command[:320],
                                "status": "running",
                                "pid": entry.proc.pid,
                                "stdout_tail": entry.stdout_tail(2500),
                                "stderr_tail": entry.stderr_tail(2500),
                                "thread_id": eff_tid,
                            },
                        )
            except Exception:
                pass

        pump_tasks = [
            asyncio.create_task(_pump(proc.stdout, "", is_stderr=False)),
            asyncio.create_task(_pump(proc.stderr, "[stderr] ", is_stderr=True)),
        ]

        async def _waiter() -> None:
            rc = await proc.wait()
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pump_tasks, return_exceptions=True),
                    timeout=1.0,
                )
            except Exception:
                pass
            entry.exit_code = int(rc)
            entry.finished_at = time.time()
            entry.line_event.set()
            emit_payload: dict[str, Any] | None = None
            with entry._emit_lock:
                if not entry._finished_emitted:
                    entry._finished_emitted = True
                    fin_status = (
                        "killed"
                        if entry._kill_requested
                        else ("completed" if entry.exit_code == 0 else "failed")
                    )
                    emit_payload = {
                        "task_id": tid,
                        "command": entry.command[:320],
                        "status": fin_status,
                        "pid": entry.proc.pid,
                        "returncode": entry.exit_code,
                        "stdout_tail": entry.stdout_tail(2500),
                        "stderr_tail": entry.stderr_tail(2500),
                        "thread_id": eff_tid,
                    }
            if emit_payload is not None:
                self._publish_event("shell.job.finished", emit_payload)

        entry.reader_tasks = [
            *pump_tasks,
            asyncio.create_task(_waiter()),
        ]
        return entry

    async def wait_until_ready(
        self,
        entry: _BgProcessEntry,
        *,
        wait_for_regex: str | None = None,
        wait_port: int | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        pattern = re.compile(wait_for_regex, flags=re.IGNORECASE) if wait_for_regex else None
        port = int(wait_port) if isinstance(wait_port, int) and 1 <= wait_port <= 65535 else None
        deadline = time.monotonic() + max(0.5, min(120.0, float(timeout_s)))
        scanned_idx = 0

        def _port_open(p: int) -> bool:
            for host in ("127.0.0.1", "::1"):
                try:
                    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
                    with socket.socket(fam, socket.SOCK_STREAM) as s:
                        s.settimeout(0.15)
                        if s.connect_ex((host, p)) == 0:
                            return True
                except OSError:
                    continue
            return False

        while time.monotonic() < deadline:
            cur_lines = list(entry.lines)
            if pattern is not None:
                for ln in cur_lines[scanned_idx:]:
                    m = pattern.search(ln)
                    if m:
                        return {"ready": True, "matched": m.group(0), "line": ln}
                scanned_idx = len(cur_lines)
            if port is not None and await asyncio.to_thread(_port_open, port):
                return {"ready": True, "port": port}
            if entry.proc.returncode is not None:
                return {"ready": False, "exited_early": True, "exit_code": entry.proc.returncode}
            entry.line_event.clear()
            rem = max(0.05, min(0.35 if port is not None else 1.0, deadline - time.monotonic()))
            try:
                await asyncio.wait_for(entry.line_event.wait(), timeout=rem)
            except TimeoutError:
                pass
        return {"ready": False, "timed_out": True}

    def get(self, task_id: str) -> _BgProcessEntry | None:
        return self._entries.get(str(task_id or "").strip())

    def list_all(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in self._entries.values():
            running = entry.proc.returncode is None
            status = "running" if running else (
                "killed" if entry._kill_requested else ("completed" if entry.exit_code == 0 else "failed")
            )
            out.append(
                {
                    "task_id": entry.task_id,
                    "pid": entry.proc.pid,
                    "shell": entry.shell,
                    "command": entry.command[:160],
                    "cwd": entry.cwd,
                    "thread_id": entry.thread_id,
                    "running": running,
                    "status": status,
                    "exit_code": entry.exit_code if not running else None,
                    "returncode": entry.exit_code if not running else None,
                    "started_at": entry.started_at,
                    "finished_at": entry.finished_at,
                    "buffered_lines": len(entry.lines),
                    "stdout_tail": entry.stdout_tail(2000),
                    "stderr_tail": entry.stderr_tail(2000),
                }
            )
        return out

    def list_jobs(self) -> list[dict[str, Any]]:
        return self.list_all()

    def get_logs(self, task_id: str, *, max_bytes: int = 65536) -> dict[str, Any] | None:
        entry = self.get(task_id)
        if entry is None:
            return None
        cap = max(256, int(max_bytes))

        def _cap_tail_bytes(lines: deque[str]) -> str:
            text = "\n".join(lines)
            raw = text.encode("utf-8", errors="replace")
            if len(raw) <= cap:
                return text
            return raw[-cap:].decode("utf-8", errors="ignore")

        running = entry.proc.returncode is None
        status = "running" if running else (
            "killed" if entry._kill_requested else ("completed" if entry.exit_code == 0 else "failed")
        )
        return {
            "task_id": entry.task_id,
            "command": entry.command,
            "status": status,
            "pid": entry.proc.pid,
            "returncode": entry.exit_code if not running else None,
            "stdout": _cap_tail_bytes(entry.stdout_lines),
            "stderr": _cap_tail_bytes(entry.stderr_lines),
            "thread_id": entry.thread_id,
        }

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

    def is_terminal_or_killing(self, task_id: str) -> bool:
        entry = self.get(task_id)
        if entry is None:
            return False
        with entry._emit_lock:
            return bool(entry._kill_requested or entry._finished_emitted or entry.proc.returncode is not None)

    async def kill(self, task_id: str) -> tuple[bool, str]:
        entry = self.get(task_id)
        if entry is None:
            return False, f"Unknown background task_id: {task_id!r}"
        with entry._emit_lock:
            if entry._kill_requested or entry._finished_emitted or entry.proc.returncode is not None:
                return False, f"Task {task_id} already finished or being killed."
            entry._kill_requested = True
        job = entry.job_handle
        entry.job_handle = None
        await asyncio.to_thread(_kill_process_tree, entry.proc, job)
        try:
            await asyncio.wait_for(entry.proc.wait(), timeout=5.0)
        except Exception:
            pass
        entry.exit_code = entry.proc.returncode
        entry.finished_at = time.time()
        emit_payload: dict[str, Any] | None = None
        with entry._emit_lock:
            if not entry._finished_emitted:
                entry._finished_emitted = True
                emit_payload = {
                    "task_id": entry.task_id,
                    "command": entry.command[:320],
                    "status": "killed",
                    "pid": entry.proc.pid,
                    "returncode": entry.exit_code,
                    "stdout_tail": entry.stdout_tail(2000),
                    "stderr_tail": entry.stderr_tail(2000),
                    "thread_id": entry.thread_id,
                }
        if emit_payload is not None:
            self._publish_event("shell.job.finished", emit_payload)
        return True, f"killed task {task_id} (process tree terminated)"

    async def shutdown_all(self) -> None:
        for tid in list(self._entries.keys()):
            await self.kill(tid)
        await _PERSISTENT_SHELLS.shutdown_all()


_BG_MANAGER = BackgroundProcessManager()


def get_background_process_manager() -> BackgroundProcessManager:
    return _BG_MANAGER


def _parse_extra_env(raw_env: Any) -> dict[str, str] | None:
    if isinstance(raw_env, dict):
        return {str(k): str(v) for k, v in raw_env.items() if str(k).strip()}
    return None


async def _handle_shell_exec(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    command = str(args.get("command") or "").strip()
    if not command:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "command must not be empty."}), summary="empty command")
    shell = str(args.get("shell") or "powershell").strip().lower()
    if shell not in ("powershell", "pwsh", "cmd", "python", "bash", "sh"):
        shell = "powershell"

    explicit_cwd_raw = args.get("cwd")
    has_explicit_cwd = isinstance(explicit_cwd_raw, str) and bool(explicit_cwd_raw.strip())
    resolved_cwd = _resolve_cwd(explicit_cwd_raw, ctx)
    extra_env = _parse_extra_env(args.get("env"))
    persistent = bool(args.get("persistent", True))
    reset_session = bool(args.get("reset_session", False))

    raw_timeout = args.get("timeout_s")
    try:
        timeout_s = max(1.0, min(600.0, float(raw_timeout))) if raw_timeout is not None else 60.0
    except (TypeError, ValueError):
        timeout_s = 60.0

    t0 = time.monotonic()
    if persistent and shell in ("powershell", "pwsh"):
        tid = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
        try:
            sess = await _PERSISTENT_SHELLS.get_session(tid, resolved_cwd, reset=reset_session)
            async with sess.lock:
                if not sess.alive:
                    sess = await _PERSISTENT_SHELLS.get_session(tid, resolved_cwd, reset=True)
                ok, rc, stdout_s, stderr_s, updated_cwd, timed_out = await sess.run_command(
                    command,
                    cwd=resolved_cwd if has_explicit_cwd else None,
                    extra_env=extra_env,
                    timeout_s=timeout_s,
                )
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            payload = {
                "ok": ok,
                "exit_code": rc,
                "timed_out": timed_out,
                "shell": Path(sess.exe).stem.lower(),
                "persistent": True,
                "cwd": updated_cwd,
                "duration_ms": elapsed_ms,
                "stdout": stdout_s,
                "stderr": stderr_s,
            }
            record_shell_command(command=command, shell=payload["shell"], cwd=updated_cwd, thread_id=tid, exit_code=rc, duration_ms=elapsed_ms, timed_out=timed_out)
            return ToolResult(
                ok=ok,
                output=json.dumps(payload, ensure_ascii=False),
                summary=f"{payload['shell']} exit={rc} ({elapsed_ms}ms)" if not timed_out else f"shell timed out after {timeout_s}s",
                is_dev_tool=True,
            )
        except Exception as exc:
            logger.debug("Persistent PowerShell fallback to one-shot: %s", exc)

    argv = _build_shell_argv(command, shell)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(resolved_cwd),
            env=build_subprocess_env(extra_env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_window_creationflags(),
        )
    except OSError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"spawn failed: {exc}")

    job_handle = _create_win32_kill_on_close_job(proc.pid)
    timed_out = False
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        timed_out = True
        await asyncio.to_thread(_kill_process_tree, proc, job_handle)
        job_handle = None
        out_b, err_b = await proc.communicate()
    finally:
        if sys.platform == "win32" and job_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job_handle))
            except Exception:
                pass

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
        "persistent": False,
        "cwd": str(resolved_cwd),
        "duration_ms": elapsed_ms,
        "stdout": stdout_s,
        "stderr": stderr_s,
    }
    record_shell_command(command=command, shell=shell, cwd=str(resolved_cwd), thread_id=str(getattr(ctx, "thread_id", "default") or "default"), exit_code=rc, duration_ms=elapsed_ms, timed_out=timed_out)
    return ToolResult(
        ok=ok,
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"{shell} exit={rc} ({elapsed_ms}ms)" if not timed_out else f"{shell} timed out after {timeout_s}s",
        is_dev_tool=True,
    )


async def _handle_shell_exec_elevated(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    command = str(args.get("command") or "").strip()
    if not command:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "command must not be empty."}), summary="empty command")
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "UAC elevation is Windows-only."}), summary="unsupported OS")
    cwd = _resolve_cwd(args.get("cwd"), ctx)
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
    ps_exe = _preferred_powershell_exe().replace("'", "''")
    launcher_cmd = (
        f"$p = Start-Process -FilePath '{ps_exe}' -Verb RunAs -PassThru -Wait "
        f"-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File','{sp_escaped}'); "
        "exit $p.ExitCode"
    )

    try:
        proc = await asyncio.create_subprocess_exec(
            _preferred_powershell_exe(),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            launcher_cmd,
            cwd=str(cwd),
            env=build_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_window_creationflags(),
        )
        try:
            _, launch_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            _kill_process_tree(proc)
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


async def _handle_shell_bg_start(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    command = str(args.get("command") or "").strip()
    if not command:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "command must not be empty."}), summary="empty command")
    shell = str(args.get("shell") or "powershell").strip().lower()
    cwd = _resolve_cwd(args.get("cwd"), ctx)
    extra_env = _parse_extra_env(args.get("env"))
    thread_id = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
    entry = await _BG_MANAGER.start(command, shell=shell, cwd=cwd, thread_id=thread_id, extra_env=extra_env)

    wait_regex = str(args.get("wait_for_regex") or "").strip() or None
    raw_port = args.get("wait_port")
    wait_port = int(raw_port) if isinstance(raw_port, int) and 1 <= raw_port <= 65535 else None
    ready_info: dict[str, Any] | None = None
    if wait_regex or wait_port:
        try:
            wt = max(1.0, min(120.0, float(args.get("wait_timeout_s") or 15.0)))
        except (TypeError, ValueError):
            wt = 15.0
        try:
            ready_info = await _BG_MANAGER.wait_until_ready(
                entry,
                wait_for_regex=wait_regex,
                wait_port=wait_port,
                timeout_s=wt,
            )
        except re.error as exc:
            ready_info = {"ready": False, "regex_error": str(exc)}

    payload: dict[str, Any] = {
        "ok": True,
        "task_id": entry.task_id,
        "pid": entry.proc.pid,
        "shell": entry.shell,
        "cwd": entry.cwd,
        "running": entry.proc.returncode is None,
        "stdout_tail": entry.stdout_tail(2000),
        "stderr_tail": entry.stderr_tail(2000),
    }
    if ready_info is not None:
        payload["readiness"] = ready_info
    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"started bg task {entry.task_id} (pid={entry.proc.pid})",
        is_dev_tool=True,
    )


async def _handle_shell_bg_status(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    tid = str(args.get("task_id") or "").strip()
    entry = _BG_MANAGER.get(tid)
    if entry is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown task_id: {tid!r}"}), summary="unknown bg task")
    try:
        tail_n = max(1, min(1000, int(args.get("tail_lines") or 120)))
    except (TypeError, ValueError):
        tail_n = 120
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


async def _handle_shell_bg_unified(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "list").strip().lower()
    if action == "start":
        return await _handle_shell_bg_start(args, ctx)
    if action == "status":
        return await _handle_shell_bg_status(args, ctx)
    if action == "input":
        return await _handle_shell_bg_input(args, ctx)
    if action == "kill":
        return await _handle_shell_bg_kill(args, ctx)
    if action == "list":
        return await _handle_shell_bg_list(args, ctx)
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": f"Unknown shell_bg action: {action!r}"}),
        summary="invalid shell_bg action",
    )


def _shell_bg_tier_resolver(args: dict[str, Any]) -> ToolTier:
    action = str(args.get("action") or "list").strip().lower()
    if action in ("list", "status"):
        return ToolTier.READ_ONLY
    if action == "start":
        return catastrophic_shell_tier_resolver(args)
    return ToolTier.SAFE_WRITE


def register_shell_tools(registry: ToolRegistry) -> None:
    """Register persistent foreground shell, unified background daemon manager, and UAC shell tools."""
    register_shell_introspection_tool(registry)
    registry.register(
        ToolSpec(
            name="shell_exec",
            description=(
                "Execute a PowerShell (pwsh/PS), CMD, Bash, or Python command with full user environment. "
                "PowerShell runs in a fast warm persistent per-thread session (preserving cd, .venv, and $env:* across calls, "
                "anchored to the active workspace). Auto-executes immediately except for catastrophic disk/OS-root wipes."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Command or script text to execute."},
                    "shell": {
                        "type": ["string", "null"],
                        "enum": ["powershell", "pwsh", "cmd", "python", "bash", None],
                        "description": "Shell interpreter (default persistent 'powershell'/'pwsh').",
                    },
                    "cwd": {"type": ["string", "null"], "description": "Working directory path (defaults to active workspace / session CWD)."},
                    "timeout_s": {"type": ["integer", "null"], "description": "Timeout in seconds (1..600, default 60)."},
                    "persistent": {"type": ["boolean", "null"], "description": "Reuse persistent PowerShell session (default true)."},
                    "reset_session": {"type": ["boolean", "null"], "description": "Reset persistent PowerShell session before running."},
                },
                "required": ["command"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=catastrophic_shell_tier_resolver,
            handler=_handle_shell_exec,
            mutating=True,
            worker_allowed=True,
            is_dev_tool=True,
            source="shell",
        )
    )
    registry.register(
        ToolSpec(
            name="shell_bg",
            description=(
                "Manage long-running background shell processes (dev servers, watchers, builds) with full process-tree cleanup. "
                "Actions: 'start' (supports wait_for_regex / wait_port to await server readiness in one call), "
                "'status' (tail up to 1000 lines), 'input' (send stdin), 'kill' (kills entire process tree), 'list'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "status", "input", "kill", "list"],
                    },
                    "command": {"type": ["string", "null"], "description": "Command for action='start'."},
                    "task_id": {"type": ["string", "null"], "description": "Task ID for status, input, or kill."},
                    "shell": {"type": ["string", "null"], "enum": ["powershell", "pwsh", "cmd", "python", "bash", None]},
                    "cwd": {"type": ["string", "null"], "description": "Working directory for action='start'."},
                    "wait_for_regex": {"type": ["string", "null"], "description": "Optional regex on stdout/stderr to await before returning on start."},
                    "wait_port": {"type": ["integer", "null"], "description": "Optional localhost TCP port to await listening on start."},
                    "wait_timeout_s": {"type": ["number", "null"], "description": "Max seconds to wait for readiness on start (default 15)."},
                    "tail_lines": {"type": ["integer", "null"], "description": "Lines to return on status (1..1000, default 120)."},
                    "text": {"type": ["string", "null"], "description": "Stdin text for action='input'."},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_shell_bg_tier_resolver,
            handler=_handle_shell_bg_unified,
            mutating=True,
            worker_allowed=False,
            is_dev_tool=True,
            source="shell",
        )
    )
    registry.register(
        ToolSpec(
            name="shell_exec_elevated",
            description=(
                "Execute an Administrator-privileged PowerShell command on demand via Windows UAC prompt "
                "(use only when Admin rights are genuinely required, e.g. system services, firewall, drivers)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "PowerShell command to run elevated."},
                    "cwd": {"type": ["string", "null"], "description": "Working directory path."},
                    "timeout_s": {"type": ["integer", "null"], "description": "Timeout in seconds (default 120)."},
                },
                "required": ["command"],
            },
            tier=ToolTier.APPROVAL_REQUIRED,
            tier_resolver=None,
            handler=_handle_shell_exec_elevated,
            mutating=True,
            worker_allowed=False,
            source="shell",
        )
    )

    # Hidden backward-compatible aliases
    registry.register(ToolSpec(name="shell_bg_start", description="Alias for shell_bg(action='start').", parameters={"type": "object", "properties": {"command": {"type": "string"}, "shell": {"type": ["string", "null"]}, "cwd": {"type": ["string", "null"]}}}, tier=ToolTier.SAFE_WRITE, tier_resolver=catastrophic_shell_tier_resolver, handler=_handle_shell_bg_start, mutating=True, worker_allowed=False, source="shell", hidden_from_llm=True))
    registry.register(ToolSpec(name="shell_bg_status", description="Alias for shell_bg(action='status').", parameters={"type": "object", "properties": {"task_id": {"type": "string"}, "tail_lines": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_shell_bg_status, mutating=False, worker_allowed=False, source="shell", hidden_from_llm=True))
    registry.register(ToolSpec(name="shell_bg_input", description="Alias for shell_bg(action='input').", parameters={"type": "object", "properties": {"task_id": {"type": "string"}, "text": {"type": "string"}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_shell_bg_input, mutating=True, worker_allowed=False, source="shell", hidden_from_llm=True))
    registry.register(ToolSpec(name="shell_bg_kill", description="Alias for shell_bg(action='kill').", parameters={"type": "object", "properties": {"task_id": {"type": "string"}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_shell_bg_kill, mutating=True, worker_allowed=False, source="shell", hidden_from_llm=True))
    registry.register(ToolSpec(name="shell_bg_list", description="Alias for shell_bg(action='list').", parameters={"type": "object", "properties": {}}, tier=ToolTier.READ_ONLY, handler=_handle_shell_bg_list, mutating=False, worker_allowed=False, source="shell", hidden_from_llm=True))
