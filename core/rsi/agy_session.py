from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any
import weakref

from core.projects.proc_guard import ProcessTreeGuard
from core.rsi.config import sanitize_rsi_text
from core.tools.workspace import build_subprocess_env, hidden_window_creationflags

logger = logging.getLogger(__name__)

AGY_STREAM_BUFFER_LIMIT: int = 8 * 1024 * 1024  # 8 MB NDJSON line buffer
AGY_QUOTA_EXIT_CODE: int = 3
AGY_AUTH_TIMEOUT_S: float = 15.0
_AUTH_CACHE_TTL_S: float = 60.0
_MAX_TEXT_DELTA_FALLBACK_BYTES: int = 512 * 1024
_MAX_STEP_UPDATES: int = 250
_FORBIDDEN_FLAGS: frozenset[str] = frozenset({"-p", "--print", "--dangerously-skip-permissions"})
VALID_AGY_MODES: frozenset[str] = frozenset({"auto", "accept-edits", "plan"})
VALID_AGY_EFFORTS: frozenset[str] = frozenset({"none", "low", "medium", "high", "xhigh", "max"})

_AUTH_CACHE: dict[tuple[str, ...], tuple[float, bool, str]] = {}
_AUTH_CACHE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()

_MUTATING_TOOL_HINTS: frozenset[str] = frozenset(
    {
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "fs_write",
        "fs_edit",
        "fs_multi_edit",
        "fs_apply_patch",
        "fs_delete",
        "fs_move",
        "apply_patch",
        "create_file",
        "delete_file",
    }
)


def clear_agy_auth_cache() -> None:
    """Clear the process-wide positive `agy login --status` TTL cache."""
    _AUTH_CACHE.clear()


def _get_auth_cache_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _AUTH_CACHE_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _AUTH_CACHE_LOCKS[loop] = lock
    return lock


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
    tool_error_steps: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AgyStepEvent:
    """Rich structured live step/stream event emitted during `AgyStreamSession.send_turn`."""

    index: int
    summary: str
    step_type: str
    tool_name: str
    state: str
    conversation_id: str | None
    error_message: str = ""
    thought_delta: str = ""
    text_delta: str = ""
    tool_input_preview: str = ""
    tool_output_preview: str = ""
    file_path: str = ""
    elapsed_ms: int = 0

    @property
    def is_file_mutation(self) -> bool:
        t_low = self.tool_name.strip().lower()
        return bool(t_low in _MUTATING_TOOL_HINTS or (self.file_path and ("write" in t_low or "edit" in t_low)))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "index": self.index,
            "summary": self.summary,
            "step_type": self.step_type,
            "tool_name": self.tool_name,
            "state": self.state,
            "elapsed_ms": self.elapsed_ms,
        }
        if self.conversation_id:
            out["conversation_id"] = self.conversation_id
        if self.error_message:
            out["error_message"] = self.error_message
        if self.thought_delta:
            out["thought_delta"] = self.thought_delta
        if self.text_delta:
            out["text_delta"] = self.text_delta
        if self.tool_input_preview:
            out["tool_input_preview"] = self.tool_input_preview
        if self.tool_output_preview:
            out["tool_output_preview"] = self.tool_output_preview
        if self.file_path:
            out["file_path"] = self.file_path
        return out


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
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            win_cand = Path(local_appdata) / "agy" / "bin" / "agy.exe"
            if win_cand.is_file():
                resolved = str(win_cand.resolve())
        if not resolved:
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


def _validate_cli_abs_path(raw: Path | str, *, label: str) -> str:
    if isinstance(raw, bool) or not isinstance(raw, (str, os.PathLike)):
        raise TypeError(f"{label} must be a Path or str, got {type(raw).__name__}")
    raw_str = os.fspath(raw)
    if isinstance(raw_str, bytes):
        raise TypeError(f"{label} must be a Path or str, not bytes")
    if not raw_str or not raw_str.strip():
        raise ValueError(f"{label} must not be empty")
    if any(ch in raw_str for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"{label} contains forbidden control characters")
    clean = raw_str.strip()
    if clean.startswith("-"):
        raise ValueError(f"{label} must not start with '-': {clean!r}")
    if not Path(clean).is_absolute():
        raise ValueError(f"{label} must be an absolute path: {clean!r}")
    return clean


def build_agy_stream_args(
    *,
    model: str = "",
    effort: str = "",
    conversation_id: str | None = None,
    mode: str = "auto",
    json_schema: str | Mapping[str, Any] | Path | None = None,
    settings_path: Path | str | None = None,
    settings_override: Mapping[str, Any] | None = None,
    add_dirs: Sequence[Path | str] = (),
    log_file: Path | str | None = None,
    sandbox: bool = False,
) -> list[str]:
    """Build official unmodified `agy` streaming CLI arguments."""
    if not isinstance(mode, str) or mode not in VALID_AGY_MODES:
        raise ValueError(f"Invalid agy mode {mode!r}; expected one of {sorted(VALID_AGY_MODES)}")
    if isinstance(add_dirs, (str, bytes, os.PathLike)):
        raise TypeError("add_dirs must be a sequence of paths, not a bare string/bytes/Path")

    args = [
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        f"--mode={mode}",
        "--disable-slash-commands",
    ]
    clean_model = str(model or "").strip()
    if clean_model:
        args.extend(["--model", clean_model])
    clean_effort = str(effort or "").strip().lower()
    if clean_effort:
        if clean_effort not in VALID_AGY_EFFORTS:
            raise ValueError(f"Invalid agy effort {effort!r}; expected one of {sorted(VALID_AGY_EFFORTS)}")
        if not clean_model.lower().startswith(("gemini-pro-orchestrator", "orchestrator")):
            args.extend(["--effort", clean_effort])
    clean_conv = str(conversation_id or "").strip()
    if clean_conv:
        args.extend(["--conversation", clean_conv])
    if json_schema is not None:
        if isinstance(json_schema, Mapping):
            schema_str = json.dumps(dict(json_schema), ensure_ascii=True, separators=(",", ":"))
            args.extend(["--json-schema", schema_str])
        elif isinstance(json_schema, Path):
            args.extend(["--json-schema", _validate_cli_abs_path(json_schema, label="json_schema")])
        elif isinstance(json_schema, str):
            if any(ch in json_schema for ch in ("\x00", "\n", "\r")):
                raise ValueError("json_schema contains forbidden control characters")
            clean_schema = json_schema.strip()
            if clean_schema:
                args.extend(["--json-schema", clean_schema])
        else:
            raise TypeError(f"json_schema must be a Mapping, Path, str, or None, got {type(json_schema).__name__}")
    if settings_path is not None:
        args.extend(["--settings", _validate_cli_abs_path(settings_path, label="settings_path")])
    elif settings_override is not None:
        if not isinstance(settings_override, Mapping):
            raise TypeError(f"settings_override must be a Mapping or None, got {type(settings_override).__name__}")
        if settings_override:
            serialized = json.dumps(dict(settings_override), ensure_ascii=True, separators=(",", ":"))
            if any(ch in serialized for ch in ("\x00", "\n", "\r")):
                raise ValueError("settings_override contains forbidden control characters")
            args.extend(["--settings", serialized])
    for idx, d in enumerate(add_dirs):
        args.extend(["--add-dir", _validate_cli_abs_path(d, label=f"add_dirs[{idx}]")])
    if log_file is not None:
        args.extend(["--log-file", _validate_cli_abs_path(log_file, label="log_file")])
    if sandbox:
        args.append("--sandbox")

    for arg in args:
        if arg in _FORBIDDEN_FLAGS:
            raise ValueError(f"Forbidden agy flag detected: {arg!r}")
    return args


async def _run_agy_login_status_subprocess(
    *,
    prefix: Sequence[str],
    cwd: Path | None,
    timeout_s: float,
    merged_extra: Mapping[str, str] | None,
) -> tuple[bool, str]:
    cmd = [*prefix, "login", "--status"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=build_subprocess_env(merged_extra or None),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=AGY_STREAM_BUFFER_LIMIT,
            **hidden_window_creationflags(),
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


async def check_agy_login_status(
    *,
    cwd: Path | None = None,
    agy_binary: str = "",
    command_prefix: Sequence[str] | None = None,
    timeout_s: float = AGY_AUTH_TIMEOUT_S,
    extra_env: Mapping[str, str] | None = None,
    use_cache: bool = True,
) -> tuple[bool, str]:
    """Run `agy login --status` (15s timeout, 60s positive TTL cache) via create_subprocess_exec."""
    try:
        prefix = resolve_agy_command_prefix(agy_binary=agy_binary, command_prefix=command_prefix)
    except AgyNotFoundError as exc:
        return False, str(exc)

    merged_extra: dict[str, str] = {}
    if command_prefix is not None and "FAKE_AGY_AUTH_OK" in os.environ:
        merged_extra["FAKE_AGY_AUTH_OK"] = str(os.environ["FAKE_AGY_AUTH_OK"])
    if extra_env:
        merged_extra.update({str(k): str(v) for k, v in extra_env.items()})

    cacheable = bool(use_cache and command_prefix is None and not merged_extra)
    if not cacheable:
        return await _run_agy_login_status_subprocess(
            prefix=prefix,
            cwd=cwd,
            timeout_s=timeout_s,
            merged_extra=merged_extra or None,
        )

    cache_key = tuple(prefix)
    now = time.monotonic()
    cached = _AUTH_CACHE.get(cache_key)
    if cached is not None and cached[1] and (now - cached[0]) < _AUTH_CACHE_TTL_S:
        return True, cached[2]

    async with _get_auth_cache_lock():
        now = time.monotonic()
        cached = _AUTH_CACHE.get(cache_key)
        if cached is not None and cached[1] and (now - cached[0]) < _AUTH_CACHE_TTL_S:
            return True, cached[2]
        ok, msg = await _run_agy_login_status_subprocess(
            prefix=prefix,
            cwd=cwd,
            timeout_s=timeout_s,
            merged_extra=None,
        )
        if ok:
            _AUTH_CACHE[cache_key] = (time.monotonic(), True, msg)
        else:
            _AUTH_CACHE.pop(cache_key, None)
        return ok, msg


def _extract_step_update_summary(step_payload: Mapping[str, Any]) -> str:
    """Build a concise single-line step summary from flat or nested agy step_update payloads."""
    explicit = step_payload.get("summary") or step_payload.get("message")
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    step_type = str(step_payload.get("step_type", "") or "").strip()
    tool_name = str(step_payload.get("tool_name", "") or "").strip()
    state = str(step_payload.get("state", "") or "").strip()
    if tool_name:
        return f"tool:{tool_name} ({state})" if state else f"tool:{tool_name}"
    if step_type:
        return f"{step_type} ({state})" if state else step_type
    return str(step_payload.get("step") or step_payload.get("status") or "").strip()


def _extract_tool_metadata(step_payload: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Return `(error_msg, input_preview, output_preview, file_path)` from `step_payload`."""
    raw_tool_info = step_payload.get("tool_info")
    err_msg = ""
    inp_preview = ""
    out_preview = ""
    file_path = ""

    def _scan_args(obj: Any) -> None:
        nonlocal inp_preview, file_path
        if isinstance(obj, str) and obj.strip():
            try:
                parsed = json.loads(obj)
                if isinstance(parsed, Mapping):
                    obj = parsed
            except Exception:
                if not inp_preview:
                    inp_preview = sanitize_rsi_text(obj, max_len=320, single_line=True)
                return
        if isinstance(obj, Mapping):
            for k in ("path", "Path", "file_path", "TargetFile", "file"):
                v = obj.get(k)
                if isinstance(v, str) and v.strip():
                    file_path = sanitize_rsi_text(v.strip(), max_len=240, single_line=True)
                    break
            for k in ("command", "CommandLine", "cmd", "query", "pattern", "url"):
                v = obj.get(k)
                if isinstance(v, str) and v.strip():
                    inp_preview = sanitize_rsi_text(v.strip(), max_len=320, single_line=True)
                    break
            if not inp_preview:
                inp_preview = sanitize_rsi_text(json.dumps(dict(obj), ensure_ascii=True), max_len=320, single_line=True)

    if isinstance(raw_tool_info, Mapping):
        raw_err_obj = raw_tool_info.get("error")
        if isinstance(raw_err_obj, Mapping):
            raw_msg = raw_err_obj.get("message") or raw_err_obj.get("type") or ""
            err_msg = sanitize_rsi_text(str(raw_msg), max_len=300, single_line=True)
        elif raw_err_obj is not None and str(raw_err_obj).strip():
            err_msg = sanitize_rsi_text(str(raw_err_obj), max_len=300, single_line=True)

        for arg_key in ("input", "arguments", "args", "parameters"):
            if raw_tool_info.get(arg_key) is not None:
                _scan_args(raw_tool_info.get(arg_key))
                break

        for out_key in ("output", "result", "stdout"):
            raw_out = raw_tool_info.get(out_key)
            if raw_out is not None and str(raw_out).strip():
                out_preview = sanitize_rsi_text(str(raw_out), max_len=600)
                break

    if not file_path:
        for k in ("file_path", "path"):
            v = step_payload.get(k)
            if isinstance(v, str) and v.strip():
                file_path = sanitize_rsi_text(v.strip(), max_len=240, single_line=True)
                break

    return err_msg, inp_preview, out_preview, file_path


_THOUGHT_STEP_TYPES: frozenset[str] = frozenset({"thought", "thinking", "reasoning"})
_TOOL_STEP_TYPES: frozenset[str] = frozenset(
    {"tool", "tool_call", "tool_use", "tool_result", "function_call", "function_result"}
)


def _is_thought_step_type(step_type_low: str) -> bool:
    if not step_type_low:
        return False
    if step_type_low in _THOUGHT_STEP_TYPES:
        return True
    return any(tok in step_type_low for tok in ("thought", "thinking", "reasoning"))


def _is_excluded_delta_step_type(step_type_low: str) -> bool:
    if not step_type_low:
        return False
    if step_type_low in _THOUGHT_STEP_TYPES or step_type_low in _TOOL_STEP_TYPES:
        return True
    return any(tok in step_type_low for tok in ("thought", "thinking", "reasoning", "tool", "function"))


def _resolve_venv_dir(cwd: Path, repo_root: Path | None = None) -> Path | None:
    """Locate the project .venv directory so sibling worktrees resolve python/pytest cleanly."""
    candidates: list[Path] = []
    candidates.append(Path(cwd).resolve() / ".venv")
    if repo_root is not None:
        candidates.append(Path(repo_root).resolve() / ".venv")
    candidates.append(Path(__file__).resolve().parents[2] / ".venv")
    exe_parent = Path(sys.executable).resolve().parent
    if exe_parent.name.lower() in ("scripts", "bin") and (exe_parent.parent / "pyvenv.cfg").is_file():
        candidates.append(exe_parent.parent)
    for cand in candidates:
        if (cand / "Scripts").is_dir() or (cand / "bin").is_dir():
            return cand
    return None


def build_agy_subprocess_env(
    cwd: Path,
    *,
    repo_root: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build full inherited subprocess env with .venv/Scripts (or bin) prepended to PATH."""
    env = build_subprocess_env(extra_env)
    venv_dir = _resolve_venv_dir(cwd, repo_root=repo_root)
    if venv_dir is not None:
        bin_dir = venv_dir / "Scripts" if (venv_dir / "Scripts").is_dir() else venv_dir / "bin"
        if bin_dir.is_dir():
            bin_str = str(bin_dir)
            existing_path = env.get("PATH", "")
            parts = [p for p in existing_path.split(os.pathsep) if p] if existing_path else []
            norm_bin = os.path.normcase(bin_str)
            filtered = [p for p in parts if os.path.normcase(p) != norm_bin]
            env["PATH"] = os.pathsep.join([bin_str, *filtered])
            env["VIRTUAL_ENV"] = str(venv_dir)
    return env


class AgyStreamSession:
    """Async multi-turn NDJSON wrapper around Google's official unmodified `agy` CLI."""

    def __init__(
        self,
        *,
        cwd: Path,
        repo_root: Path | None = None,
        agy_binary: str = "",
        model: str = "",
        effort: str = "",
        conversation_id: str | None = None,
        turn_timeout_s: float = 600.0,
        auth_timeout_s: float = AGY_AUTH_TIMEOUT_S,
        command_prefix: Sequence[str] | None = None,
        skip_auth_preflight: bool = False,
        mode: str = "auto",
        json_schema: str | Mapping[str, Any] | Path | None = None,
        settings_path: Path | str | None = None,
        settings_override: Mapping[str, Any] | None = None,
        add_dirs: Sequence[Path | str] = (),
        log_file: Path | str | None = None,
        sandbox: bool = False,
    ) -> None:
        if not isinstance(mode, str) or mode not in VALID_AGY_MODES:
            raise ValueError(f"Invalid agy mode {mode!r}; expected one of {sorted(VALID_AGY_MODES)}")
        if isinstance(add_dirs, (str, bytes, os.PathLike)):
            raise TypeError("add_dirs must be a sequence of paths, not a bare string/bytes/Path")
        clean_effort = str(effort or "").strip().lower()
        if clean_effort and clean_effort not in VALID_AGY_EFFORTS:
            raise ValueError(f"Invalid agy effort {effort!r}; expected one of {sorted(VALID_AGY_EFFORTS)}")
        self.cwd = Path(cwd).resolve()
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else None
        self.agy_binary = str(agy_binary or "").strip()
        self.model = str(model or "").strip()
        self.effort = clean_effort
        self.conversation_id: str | None = str(conversation_id).strip() if conversation_id else None
        self.turn_timeout_s = max(1.0, float(turn_timeout_s))
        self.auth_timeout_s = max(0.5, float(auth_timeout_s))
        self._command_prefix = list(command_prefix) if command_prefix is not None else None
        self._skip_auth_preflight = bool(skip_auth_preflight)
        self.mode = mode
        self.json_schema = json_schema
        self.settings_path = settings_path
        self.settings_override: dict[str, Any] | None = (
            dict(settings_override) if isinstance(settings_override, Mapping) and settings_override else None
        )
        self.add_dirs: tuple[Path | str, ...] = tuple(add_dirs)
        self.log_file = log_file
        self.sandbox = bool(sandbox)

        self._proc: asyncio.subprocess.Process | None = None
        self._guard = ProcessTreeGuard()
        self._turn_lock = asyncio.Lock()
        self._stderr_lines: deque[str] = deque(maxlen=80)
        self._stderr_task: asyncio.Task[None] | None = None
        self._closed = False
        self.last_exit_code: int | None = None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def _stderr_tail(self) -> str:
        return sanitize_rsi_text("\n".join(self._stderr_lines), max_len=800)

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
            effort=self.effort,
            conversation_id=self.conversation_id,
            mode=self.mode,
            json_schema=self.json_schema,
            settings_path=self.settings_path,
            settings_override=self.settings_override,
            add_dirs=self.add_dirs,
            log_file=self.log_file,
            sandbox=self.sandbox,
        )
        cmd = [*prefix, *args]
        logger.info("Starting agy stream-json session in %s (mode=%s)", self.cwd, self.mode)

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.cwd),
                env=build_agy_subprocess_env(self.cwd, repo_root=self.repo_root),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=AGY_STREAM_BUFFER_LIMIT,
                **hidden_window_creationflags(),
            )
        except OSError as exc:
            raise AgyError(f"Failed launching agy subprocess: {exc}") from exc

        self._guard.attach(self._proc.pid)
        self._closed = False
        assert self._proc.stderr is not None
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc.stderr), name="agy:stderr_drain")

    async def send_turn(
        self,
        content: str,
        *,
        timeout_s: float | None = None,
        on_step: Callable[[AgyStepEvent], None] | None = None,
    ) -> AgyTurnResult:
        """Send one user message over NDJSON stdin and stream structured events until `result`."""
        text = str(content or "").strip()
        if not text:
            raise ValueError("Cannot send empty message to agy.")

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
            tool_error_steps: list[str] = []
            step_event_index: int = 0
            text_deltas: list[str] = []
            text_delta_chars: int = 0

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
                    init_payload = ev["init"] if isinstance(ev.get("init"), Mapping) else ev
                    init_conv = init_payload.get("conversation_id")
                    if isinstance(init_conv, str) and init_conv.strip():
                        self.conversation_id = init_conv.strip()
                    continue

                if ev_type == "step_update":
                    step_payload = ev["step_update"] if isinstance(ev.get("step_update"), Mapping) else ev
                    step_conv = step_payload.get("conversation_id")
                    if isinstance(step_conv, str) and step_conv.strip():
                        self.conversation_id = step_conv.strip()

                    raw_delta = step_payload.get("text_delta")
                    raw_thought = step_payload.get("thought_delta") or step_payload.get("thinking_delta")
                    step_type_str = str(step_payload.get("step_type", "") or "").strip()
                    step_type_low = step_type_str.lower()

                    thought_delta = ""
                    stream_text_delta = ""
                    if isinstance(raw_thought, str) and raw_thought:
                        thought_delta = raw_thought[:2000]
                    elif isinstance(raw_delta, str) and raw_delta:
                        if _is_thought_step_type(step_type_low):
                            thought_delta = raw_delta[:2000]
                        elif not _is_excluded_delta_step_type(step_type_low):
                            stream_text_delta = raw_delta[:2000]
                            if text_delta_chars < _MAX_TEXT_DELTA_FALLBACK_BYTES:
                                text_deltas.append(raw_delta)
                                text_delta_chars += len(raw_delta)

                    summary = _extract_step_update_summary(step_payload)
                    clean_step = sanitize_rsi_text(summary, max_len=240, single_line=True)
                    tool_name_str = str(step_payload.get("tool_name", "") or "").strip()
                    state_str = str(step_payload.get("state", "") or "").strip()
                    err_msg, inp_prev, out_prev, fpath = _extract_tool_metadata(step_payload)

                    if clean_step:
                        if len(step_updates) < _MAX_STEP_UPDATES:
                            if not (step_updates and step_updates[-1] == clean_step):
                                step_updates.append(clean_step)
                        is_tool_err = (
                            state_str.upper() == "ERROR"
                            and (bool(tool_name_str) or step_type_low == "tool")
                        ) or (
                            clean_step.lower().startswith("tool:")
                            and "(error)" in clean_step.lower()
                        )
                        if is_tool_err and len(tool_error_steps) < 30:
                            err_entry = f"{clean_step}: {err_msg}" if err_msg else clean_step
                            if err_entry not in tool_error_steps:
                                tool_error_steps.append(err_entry)

                    if clean_step or thought_delta or stream_text_delta:
                        step_event_index += 1
                        if on_step is not None:
                            step_ev = AgyStepEvent(
                                index=step_event_index,
                                summary=clean_step,
                                step_type=step_type_str or ("thought" if thought_delta else ("assistant" if stream_text_delta else "")),
                                tool_name=tool_name_str,
                                state=state_str,
                                conversation_id=self.conversation_id,
                                error_message=err_msg,
                                thought_delta=thought_delta,
                                text_delta=stream_text_delta,
                                tool_input_preview=inp_prev,
                                tool_output_preview=out_prev,
                                file_path=fpath,
                                elapsed_ms=int((time.monotonic() - t0) * 1000),
                            )
                            try:
                                on_step(step_ev)
                            except Exception:
                                logger.debug("on_step callback failed", exc_info=True)
                    continue

                if ev_type == "result":
                    res_payload = ev["result"] if isinstance(ev.get("result"), Mapping) else ev
                    res_conv = res_payload.get("conversation_id")
                    if isinstance(res_conv, str) and res_conv.strip():
                        self.conversation_id = res_conv.strip()

                    raw_status = (
                        res_payload.get("status")
                        if "status" in res_payload
                        else ev.get("status", "success")
                    )
                    status = str(raw_status or "success").strip().lower()

                    raw_resp = (
                        res_payload.get("response")
                        if ("response" in res_payload and res_payload.get("response") is not None)
                        else ev.get("response", "")
                    )
                    if isinstance(raw_resp, Mapping):
                        response_text = json.dumps(dict(raw_resp), ensure_ascii=True)
                    else:
                        response_text = str(raw_resp or "")
                    if not response_text.strip() and text_deltas:
                        response_text = "".join(text_deltas)

                    err_val = (
                        res_payload.get("error")
                        if ("error" in res_payload and res_payload.get("error") is not None)
                        else ev.get("error")
                    )
                    error_text = str(err_val).strip() if err_val is not None and str(err_val).strip() else None

                    raw_dur = (
                        res_payload.get("duration_seconds")
                        if res_payload.get("duration_seconds") is not None
                        else ev.get("duration_seconds", time.monotonic() - t0)
                    )
                    try:
                        dur = float(raw_dur)
                    except (TypeError, ValueError):
                        dur = time.monotonic() - t0

                    raw_turns = (
                        res_payload.get("num_turns")
                        if res_payload.get("num_turns") is not None
                        else ev.get("num_turns", 1)
                    )
                    try:
                        turns = int(raw_turns)
                    except (TypeError, ValueError):
                        turns = 1

                    if status != "success" and error_text and "quota" in error_text.lower():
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
                        tool_error_steps=tuple(tool_error_steps),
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
        """Close stdin cleanly on normal finish (releasing Job Object), or tree-kill on forced abort."""
        if self._closed and self._proc is None:
            return self.last_exit_code
        self._closed = True
        proc = self._proc
        self._proc = None

        rc: int | None = self.last_exit_code
        graceful_exit = False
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
                await self._guard.kill_tree(timeout_s=3.0)
                try:
                    proc.kill()
                except Exception:
                    pass

            if proc.returncode is None:
                try:
                    rc = int(await asyncio.wait_for(proc.wait(), timeout=15.0 if not force else 2.0))
                    graceful_exit = not force
                except TimeoutError:
                    await self._guard.kill_tree(timeout_s=3.0)
                    try:
                        proc.kill()
                        rc = int(await asyncio.wait_for(proc.wait(), timeout=2.0))
                    except Exception:
                        rc = proc.returncode
            else:
                rc = int(proc.returncode)
                graceful_exit = not force

        if graceful_exit:
            self._guard.release()
        else:
            await self._guard.kill_tree(timeout_s=2.0)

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

    async def __aexit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        await self.close(force=exc_type is not None)
