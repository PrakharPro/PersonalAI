from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import shutil
import sys
import time
from typing import Any

from core.rsi.config import sanitize_rsi_text

logger = logging.getLogger(__name__)

AGY_STREAM_BUFFER_LIMIT: int = 4 * 1024 * 1024  # 4 MB NDJSON line buffer
AGY_QUOTA_EXIT_CODE: int = 3
AGY_AUTH_TIMEOUT_S: float = 5.0
_FORBIDDEN_FLAGS: frozenset[str] = frozenset({"-p", "--print", "--dangerously-skip-permissions"})


class AgyError(RuntimeError):
    """Base error for official agy CLI execution failures."""


class AgyNotFoundError(AgyError):
    """Raised when the official agy executable cannot be resolved."""


class AgyAuthError(AgyError):
    """Raised when `agy login --status` reports unauthenticated state."""


class AgyQuotaExhaustedError(AgyError):
    """Raised when `agy` exits with code 3 (quota exhausted)."""


class AgyTimeoutError(AgyError):
    """Raised when an `agy` turn exceeds `agy_turn_timeout_s`."""


@dataclass(frozen=True, slots=True)
class AgyTurnResult:
    """Structured result for one turn of an `agy --output-format stream-json` session."""

    conversation_id: str | None
    status: str
    response: str
    error: str | None = None
    duration_seconds: float = 0.0
    num_turns: int = 0
    step_updates: tuple[str, ...] = ()


def resolve_agy_command_prefix(
    *,
    agy_binary: str = "",
    command_prefix: Sequence[str] | None = None,
    platform: str | None = None,
) -> list[str]:
    """Resolve unmodified `agy` invocation prefix without ever using shell=True."""
    if command_prefix is not None:
        prefix = [str(part) for part in command_prefix if str(part)]
        if not prefix:
            raise AgyNotFoundError("Explicit command_prefix must not be empty.")
        return prefix

    eff_platform = sys.platform if platform is None else platform
    candidate = str(agy_binary or "").strip()
    resolved: str | None = None

    if candidate:
        cand_path = Path(candidate)
        if cand_path.is_file():
            resolved = str(cand_path.resolve())
        else:
            resolved = shutil.which(candidate)
        if not resolved:
            raise AgyNotFoundError(f"Configured agy_binary not found: {candidate!r}")
    else:
        for name in ("agy", "agy.exe", "agy.cmd"):
            found = shutil.which(name)
            if found:
                resolved = found
                break
        if not resolved:
            raise AgyNotFoundError("agy CLI not found on PATH (set [rsi] agy_binary in plugins.toml).")

    if eff_platform == "win32" and resolved.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", resolved]
    return [resolved]


def build_agy_stream_args(
    *,
    model: str = "",
    conversation_id: str | None = None,
) -> list[str]:
    """Build official unmodified `agy` streaming CLI arguments."""
    args = [
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode=auto",
        "--disable-slash-commands",
    ]
    clean_model = str(model or "").strip()
    if clean_model:
        args.extend(["--model", clean_model])
    clean_conv = str(conversation_id or "").strip()
    if clean_conv:
        args.extend(["--conversation", clean_conv])

    for arg in args:
        if arg in _FORBIDDEN_FLAGS:
            raise ValueError(f"Forbidden agy flag detected: {arg!r}")
    return args


async def check_agy_login_status(
    *,
    cwd: Path | None = None,
    agy_binary: str = "",
    command_prefix: Sequence[str] | None = None,
    timeout_s: float = AGY_AUTH_TIMEOUT_S,
) -> tuple[bool, str]:
    """Run `agy login --status` (5s timeout) via create_subprocess_exec."""
    try:
        prefix = resolve_agy_command_prefix(agy_binary=agy_binary, command_prefix=command_prefix)
    except AgyNotFoundError as exc:
        return False, str(exc)

    cmd = [*prefix, "login", "--status"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=AGY_STREAM_BUFFER_LIMIT,
        )
    except OSError as exc:
        return False, f"Failed launching agy CLI: {exc}"

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=max(0.5, float(timeout_s)))
    except TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return False, "agy login --status timed out"

    if proc.returncode == 0:
        msg = (stdout_b or b"").decode("utf-8", errors="replace").strip()
        return True, sanitize_rsi_text(msg or "authenticated", max_len=200, single_line=True)

    detail = ((stderr_b or b"") + b"\n" + (stdout_b or b"")).decode("utf-8", errors="replace").strip()
    if detail:
        return False, f"agy CLI is not logged in ({sanitize_rsi_text(detail, max_len=160, single_line=True)})"
    return False, "agy CLI is not logged in"


class AgyStreamSession:
    """Async multi-turn NDJSON wrapper around Google's official unmodified `agy` CLI."""

    def __init__(
        self,
        *,
        cwd: Path,
        agy_binary: str = "",
        model: str = "",
        conversation_id: str | None = None,
        turn_timeout_s: float = 420.0,
        auth_timeout_s: float = AGY_AUTH_TIMEOUT_S,
        command_prefix: Sequence[str] | None = None,
        skip_auth_preflight: bool = False,
    ) -> None:
        self.cwd = Path(cwd).resolve()
        self.agy_binary = str(agy_binary or "").strip()
        self.model = str(model or "").strip()
        self.conversation_id: str | None = str(conversation_id).strip() if conversation_id else None
        self.turn_timeout_s = max(1.0, float(turn_timeout_s))
        self.auth_timeout_s = max(0.5, float(auth_timeout_s))
        self._command_prefix = list(command_prefix) if command_prefix is not None else None
        self._skip_auth_preflight = bool(skip_auth_preflight)

        self._proc: asyncio.subprocess.Process | None = None
        self._turn_lock = asyncio.Lock()
        self._stderr_lines: deque[str] = deque(maxlen=60)
        self._stderr_task: asyncio.Task[None] | None = None
        self._closed = False
        self.last_exit_code: int | None = None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def _stderr_tail(self) -> str:
        return sanitize_rsi_text("\n".join(self._stderr_lines), max_len=600)

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if text:
                    self._stderr_lines.append(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def start(self) -> None:
        if self._proc is not None:
            return
        if not self.cwd.is_dir():
            raise ValueError(f"agy worktree cwd does not exist: {self.cwd}")

        if not self._skip_auth_preflight:
            auth_ok, auth_msg = await check_agy_login_status(
                cwd=self.cwd,
                agy_binary=self.agy_binary,
                command_prefix=self._command_prefix,
                timeout_s=self.auth_timeout_s,
            )
            if not auth_ok:
                raise AgyAuthError(auth_msg)

        prefix = resolve_agy_command_prefix(
            agy_binary=self.agy_binary,
            command_prefix=self._command_prefix,
        )
        args = build_agy_stream_args(
            model=self.model,
            conversation_id=self.conversation_id,
        )
        cmd = [*prefix, *args]
        logger.info("Starting agy stream-json session in %s", self.cwd)

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.cwd),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=AGY_STREAM_BUFFER_LIMIT,
            )
        except OSError as exc:
            raise AgyError(f"Failed launching agy subprocess: {exc}") from exc

        self._closed = False
        assert self._proc.stderr is not None
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc.stderr), name="agy:stderr_drain")

    async def send_turn(
        self,
        content: str,
        *,
        timeout_s: float | None = None,
    ) -> AgyTurnResult:
        """Send one user message over NDJSON stdin and wait strictly for its `result` event."""
        text = str(content or "").strip()
        if not text:
            raise ValueError("Cannot send empty message to agy.")
        if text.startswith("/"):
            raise ValueError("Slash commands (e.g. /model, /usage) are forbidden in agy stdin.")

        if self._proc is None:
            await self.start()
        assert self._proc is not None
        assert self._proc.stdin is not None
        assert self._proc.stdout is not None

        eff_timeout = max(1.0, float(self.turn_timeout_s if timeout_s is None else timeout_s))

        async with self._turn_lock:
            if self._proc.returncode is not None:
                rc = int(self._proc.returncode)
                self.last_exit_code = rc
                if rc == AGY_QUOTA_EXIT_CODE:
                    raise AgyQuotaExhaustedError("agy CLI quota exhausted (exit code 3).")
                raise AgyError(f"agy session already exited with code {rc}: {self._stderr_tail()}")

            payload = {"event": "user", "message": {"content": text}}
            encoded = (json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8")
            try:
                self._proc.stdin.write(encoded)
                await self._proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                rc = await self._wait_exit_code(timeout_s=3.0)
                if rc == AGY_QUOTA_EXIT_CODE:
                    raise AgyQuotaExhaustedError("agy CLI quota exhausted (exit code 3).") from exc
                raise AgyError(f"Failed writing turn to agy stdin (rc={rc}): {exc}") from exc

            t0 = time.monotonic()
            deadline = t0 + eff_timeout
            step_updates: list[str] = []

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    await self.close(force=True)
                    raise AgyTimeoutError(f"agy turn timed out after {eff_timeout:.1f}s")

                try:
                    raw_line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=remaining)
                except TimeoutError as exc:
                    await self.close(force=True)
                    raise AgyTimeoutError(f"agy turn timed out after {eff_timeout:.1f}s") from exc

                if not raw_line:
                    rc = await self._wait_exit_code(timeout_s=5.0)
                    if rc == AGY_QUOTA_EXIT_CODE:
                        raise AgyQuotaExhaustedError("agy CLI quota exhausted (exit code 3).")
                    raise AgyError(
                        f"agy stdout closed before emitting result (rc={rc}): {self._stderr_tail()}"
                    )

                line_str = raw_line.decode("utf-8", errors="replace").strip()
                if not line_str:
                    continue
                try:
                    ev = json.loads(line_str)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON line from agy stdout: %s", line_str[:160])
                    continue
                if not isinstance(ev, Mapping):
                    continue

                conv_id = ev.get("conversation_id")
                if isinstance(conv_id, str) and conv_id.strip():
                    self.conversation_id = conv_id.strip()

                ev_type = str(ev.get("event", "") or "").strip().lower()
                if ev_type == "init":
                    continue
                if ev_type == "step_update":
                    summary = ev.get("summary") or ev.get("message") or ev.get("step") or ev.get("status") or ""
                    clean_step = sanitize_rsi_text(summary, max_len=200, single_line=True)
                    if clean_step and len(step_updates) < 40:
                        step_updates.append(clean_step)
                    continue
                if ev_type == "result":
                    status = str(ev.get("status", "success") or "success").strip().lower()
                    raw_resp = ev.get("response", "")
                    if isinstance(raw_resp, Mapping):
                        response_text = json.dumps(dict(raw_resp), ensure_ascii=True)
                    else:
                        response_text = str(raw_resp or "")
                    err_val = ev.get("error")
                    error_text = str(err_val).strip() if err_val is not None and str(err_val).strip() else None
                    try:
                        dur = float(ev.get("duration_seconds", time.monotonic() - t0))
                    except (TypeError, ValueError):
                        dur = time.monotonic() - t0
                    try:
                        turns = int(ev.get("num_turns", 1))
                    except (TypeError, ValueError):
                        turns = 1

                    # Check if process immediately exits with code 3 on quota error
                    if status == "error" and error_text and "quota" in error_text.lower():
                        rc = await self._wait_exit_code(timeout_s=2.0)
                        if rc == AGY_QUOTA_EXIT_CODE:
                            raise AgyQuotaExhaustedError(f"agy quota exhausted (exit code 3): {error_text}")

                    return AgyTurnResult(
                        conversation_id=self.conversation_id,
                        status=status,
                        response=response_text,
                        error=error_text,
                        duration_seconds=max(0.0, dur),
                        num_turns=max(0, turns),
                        step_updates=tuple(step_updates),
                    )

    async def _wait_exit_code(self, *, timeout_s: float = 5.0) -> int | None:
        if self._proc is None:
            return self.last_exit_code
        if self._proc.returncode is not None:
            self.last_exit_code = int(self._proc.returncode)
            return self.last_exit_code
        try:
            rc = await asyncio.wait_for(self._proc.wait(), timeout=max(0.1, float(timeout_s)))
            self.last_exit_code = int(rc)
            return self.last_exit_code
        except TimeoutError:
            return None

    async def close(self, *, force: bool = False) -> int | None:
        """Close stdin cleanly and await graceful agy exit (with kill fallback)."""
        if self._closed and self._proc is None:
            return self.last_exit_code
        self._closed = True
        proc = self._proc
        self._proc = None

        rc: int | None = self.last_exit_code
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                try:
                    await proc.stdin.wait_closed()
                except Exception:
                    pass

            if force and proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass

            if proc.returncode is None:
                try:
                    rc = int(await asyncio.wait_for(proc.wait(), timeout=15.0 if not force else 2.0))
                except TimeoutError:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    try:
                        rc = int(await asyncio.wait_for(proc.wait(), timeout=3.0))
                    except TimeoutError:
                        try:
                            proc.kill()
                            rc = int(await asyncio.wait_for(proc.wait(), timeout=2.0))
                        except Exception:
                            rc = proc.returncode
            else:
                rc = int(proc.returncode)

        if self._stderr_task is not None:
            if not self._stderr_task.done():
                try:
                    await asyncio.wait_for(self._stderr_task, timeout=1.0)
                except TimeoutError:
                    self._stderr_task.cancel()
                    await asyncio.gather(self._stderr_task, return_exceptions=True)
            self._stderr_task = None

        self.last_exit_code = rc
        return rc

    async def __aenter__(self) -> AgyStreamSession:
        await self.start()
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        await self.close()
