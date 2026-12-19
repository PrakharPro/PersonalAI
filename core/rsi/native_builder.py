from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
import json
import logging
import os
from pathlib import Path
import sys
import time
import uuid
from typing import Any

from core.rsi.agy_session import AgyStepEvent, AgyTurnResult, build_agy_subprocess_env
from core.rsi.config import (
    is_forbidden_secret_path,
    is_protected_safety_path,
    sanitize_rsi_text,
)
from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.fs_tools import (
    _handle_fs_apply_patch,
    _handle_fs_edit,
    _handle_fs_list,
    _handle_fs_multi_edit,
    _handle_fs_read,
    _handle_fs_write,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import WorkspaceManager, hidden_window_creationflags

logger = logging.getLogger(__name__)

_ALLOWED_CHECK_BINARIES: frozenset[str] = frozenset(
    {"pytest", "python", "python.exe", "npm", "npm.cmd", "npx", "npx.cmd", "cargo", "go", "ruff"}
)


class NativeWorktreeBuilder:
    """Jailed native Kiri coding-agent session matching `AgyStreamSession` for worktree builds & fallback."""

    def __init__(
        self,
        *,
        cwd: Path,
        brain: Any,
        repo_root: Path | None = None,
        extra_dirs: Sequence[Path | str] = (),
        conversation_id: str | None = None,
        turn_timeout_s: float = 420.0,
        rsi_mode: bool = True,
        mode: str = "accept-edits",
    ) -> None:
        self.cwd = Path(cwd).resolve()
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else self.cwd
        self.brain = brain
        self.extra_dirs: tuple[Path, ...] = tuple(Path(d).resolve() for d in extra_dirs)
        self.conversation_id: str = str(conversation_id or f"native_{uuid.uuid4().hex[:10]}")
        self.turn_timeout_s = max(5.0, float(turn_timeout_s))
        self.rsi_mode = bool(rsi_mode)
        self.mode = str(mode or "accept-edits").strip().lower()
        self.last_exit_code: int | None = 0
        self._turn_history: list[tuple[str, str]] = []
        self._closed = False
        self._registry = self._build_jailed_registry()

    def _resolve_jailed_path(self, raw_path: Any, *, allow_write: bool) -> Path:
        raw_str = str(raw_path or "").strip()
        if not raw_str or "\x00" in raw_str:
            raise ValueError("Path must be a non-empty string.")
        cand = Path(raw_str)
        if not cand.is_absolute():
            cand = self.cwd / cand
        resolved = cand.resolve(strict=False)

        allowed_roots = [self.cwd, *self.extra_dirs]
        matched_root: Path | None = None
        for root in allowed_roots:
            try:
                resolved.relative_to(root)
                matched_root = root
                break
            except ValueError:
                continue
        if matched_root is None:
            raise PermissionError(f"Path escapes jailed worktree: {resolved}")
        if allow_write and matched_root != self.cwd:
            raise PermissionError(f"Writes are restricted strictly to primary worktree {self.cwd}")

        rel_posix = resolved.relative_to(matched_root).as_posix()
        if rel_posix and rel_posix != ".":
            if is_forbidden_secret_path(rel_posix):
                raise PermissionError(f"Access to secret/git path blocked: {rel_posix}")
            if allow_write and self.rsi_mode and is_protected_safety_path(rel_posix):
                raise PermissionError(f"Immutable Root-of-Trust safety path blocked: {rel_posix}")
        return resolved

    def _build_jailed_registry(self) -> ToolRegistry:
        reg = ToolRegistry()

        async def _jailed_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            try:
                p = self._resolve_jailed_path(args.get("path"), allow_write=False)
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))
            return await _handle_fs_read({**args, "path": str(p)}, ctx)

        async def _jailed_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            try:
                p = self._resolve_jailed_path(args.get("path") or ".", allow_write=False)
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))
            return await _handle_fs_list({**args, "path": str(p)}, ctx)

        async def _jailed_write(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            if self.mode == "plan":
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Writes disabled in plan mode."}), summary="plan mode")
            try:
                p = self._resolve_jailed_path(args.get("path"), allow_write=True)
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))
            return await _handle_fs_write({**args, "path": str(p)}, ctx)

        async def _jailed_edit(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            if self.mode == "plan":
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Writes disabled in plan mode."}), summary="plan mode")
            try:
                p = self._resolve_jailed_path(args.get("path"), allow_write=True)
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))
            return await _handle_fs_edit({**args, "path": str(p)}, ctx)

        async def _jailed_multi_edit(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            if self.mode == "plan":
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Writes disabled in plan mode."}), summary="plan mode")
            try:
                p = self._resolve_jailed_path(args.get("path"), allow_write=True)
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))
            return await _handle_fs_multi_edit({**args, "path": str(p)}, ctx)

        async def _jailed_patch(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            if self.mode == "plan":
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Writes disabled in plan mode."}), summary="plan mode")
            try:
                p = self._resolve_jailed_path(args.get("path"), allow_write=True)
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))
            return await _handle_fs_apply_patch({**args, "path": str(p)}, ctx)

        async def _run_worktree_check(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            argv = args.get("argv")
            if not isinstance(argv, list) or not argv:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "argv must be a non-empty list."}), summary="empty argv")
            clean_argv = [str(a) for a in argv if str(a).strip()]
            head = Path(clean_argv[0]).name.lower()
            if head not in _ALLOWED_CHECK_BINARIES:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Command {head!r} not in allowlisted check runners."}), summary="command blocked")
            if head in ("python", "python.exe"):
                venv_py = self.repo_root / ".venv" / "Scripts" / "python.exe"
                clean_argv[0] = str(venv_py) if venv_py.is_file() else sys.executable
            elif head == "pytest":
                venv_py = self.repo_root / ".venv" / "Scripts" / "python.exe"
                clean_argv = [str(venv_py) if venv_py.is_file() else sys.executable, "-m", "pytest", *clean_argv[1:]]
            elif sys.platform == "win32" and head in ("npm", "npx"):
                clean_argv = ["cmd.exe", "/c", *clean_argv]

            env = build_agy_subprocess_env(self.cwd, repo_root=self.repo_root)
            proc = await asyncio.create_subprocess_exec(
                *clean_argv,
                cwd=str(self.cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **hidden_window_creationflags(),
            )
            try:
                out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=120.0)
            except TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Check timed out after 120s."}), summary="check timeout")
            out_s = sanitize_rsi_text((out_b or b"").decode("utf-8", errors="replace")[-8000:], max_len=8000)
            rc = int(proc.returncode if proc.returncode is not None else -1)
            return ToolResult(
                ok=rc == 0,
                output=json.dumps({"ok": rc == 0, "exit_code": rc, "output": out_s}, ensure_ascii=False),
                summary=f"check exit={rc}",
                is_dev_tool=True,
            )

        reg.register(ToolSpec(name="fs_read", description="Read a file inside the worktree.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": ["integer", "null"]}, "end_line": {"type": ["integer", "null"]}, "max_chars": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_jailed_read, mutating=False, worker_allowed=True, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_list", description="List files inside the worktree.", parameters={"type": "object", "properties": {"path": {"type": ["string", "null"]}, "recursive": {"type": ["boolean", "null"]}, "max_entries": {"type": ["integer", "null"]}, "include_hidden": {"type": ["boolean", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_jailed_list, mutating=False, worker_allowed=True, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_write", description="Create or overwrite a file inside the worktree.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "append": {"type": ["boolean", "null"]}, "create_parents": {"type": ["boolean", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_jailed_write, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_edit", description="Replace exact target text in a worktree file.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "target": {"type": "string"}, "replacement": {"type": "string"}, "replace_all": {"type": ["boolean", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_jailed_edit, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_multi_edit", description="Apply multiple non-overlapping edits atomically to a worktree file.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "edits": {"type": "array", "items": {"type": "object", "properties": {"target": {"type": "string"}, "replacement": {"type": "string"}, "replace_all": {"type": ["boolean", "null"]}}}}}}, tier=ToolTier.SAFE_WRITE, handler=_jailed_multi_edit, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_apply_patch", description="Apply a unified diff patch to a worktree file.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "patch": {"type": "string"}}}, tier=ToolTier.SAFE_WRITE, handler=_jailed_patch, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="run_worktree_check", description="Run an allowlisted test/lint/build command (pytest, python, npm, cargo, go, ruff) inside the worktree.", parameters={"type": "object", "properties": {"argv": {"type": "array", "items": {"type": "string"}}}}, tier=ToolTier.SAFE_WRITE, handler=_run_worktree_check, mutating=False, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        register_code_intel_tools(reg)
        return reg

    async def start(self) -> None:
        if not self.cwd.is_dir():
            raise ValueError(f"NativeWorktreeBuilder cwd does not exist: {self.cwd}")
        self._closed = False

    async def send_turn(
        self,
        content: str,
        *,
        timeout_s: float | None = None,
        on_step: Callable[[AgyStepEvent], None] | None = None,
    ) -> AgyTurnResult:
        from core.brain import BrainContext

        if self.brain is None or not hasattr(self.brain, "respond_with_tools"):
            return AgyTurnResult(
                conversation_id=self.conversation_id,
                status="error",
                response="",
                error="HybridBrain unavailable for NativeWorktreeBuilder.",
            )

        t0 = time.monotonic()
        eff_timeout = max(5.0, float(self.turn_timeout_s if timeout_s is None else timeout_s))
        step_updates: list[str] = []
        tool_errors: list[str] = []
        step_idx = 0

        def _on_trace(ev: dict[str, Any]) -> None:
            nonlocal step_idx
            st = str(ev.get("status") or "")
            tname = str(ev.get("tool_name") or "")
            summary = sanitize_rsi_text(f"tool:{tname} ({st}) {ev.get('summary', '')}", max_len=200, single_line=True)
            if st == "running":
                return
            step_idx += 1
            if len(step_updates) < 40:
                step_updates.append(summary)
            if st == "err" and len(tool_errors) < 20:
                tool_errors.append(summary)
            if on_step is not None:
                try:
                    on_step(
                        AgyStepEvent(
                            index=step_idx,
                            summary=summary,
                            step_type="tool",
                            tool_name=tname,
                            state="ERROR" if st == "err" else "COMPLETED",
                            conversation_id=self.conversation_id,
                            error_message=str(ev.get("summary") or "") if st == "err" else "",
                        )
                    )
                except Exception:
                    pass

        history_block = ""
        if self._turn_history:
            recent = self._turn_history[-4:]
            history_block = "\n\n[PRIOR TURNS IN THIS WORKTREE]\n" + "\n".join(
                f"User: {u[:1200]}\nAssistant: {a[:1600]}" for u, a in recent
            )

        prompt = (
            f"[NATIVE WORKTREE CODING AGENT | cwd={self.cwd}]\n"
            "You are executing directly inside an isolated git worktree using your native file/search/symbol/check tools.\n"
            "Use relative paths inside the worktree. Do NOT touch .git or .env/secrets. "
            "Respond concisely in plain Markdown summarizing your plan or concrete changes and test results."
            f"{history_block}\n\n[CURRENT INSTRUCTION]\n{str(content or '').strip()}"
        )

        ws_mgr = WorkspaceManager({"worktree": self.cwd}, default_workspace="worktree", project_root=self.cwd)
        tool_ctx = ToolContext(
            brain=self.brain,
            workspace_manager=ws_mgr,
            registry=self._registry,
            trigger_source="rsi" if self.rsi_mode else "worker",
            trust_mode="full_auto",
            active_workspace_path=str(self.cwd),
            on_tool_event=_on_trace,
        )
        bctx = BrainContext(
            surface="chat_window",
            workspace_path=str(self.cwd),
            trust_mode="full_auto",
            actions_allowed=False,
            lookup_allowed=False,
            screen_peek_allowed=False,
            thread_id=self.conversation_id,
        )
        try:
            resp = await asyncio.wait_for(
                self.brain.respond_with_tools(
                    prompt,
                    context=bctx,
                    registry=self._registry,
                    tool_ctx=tool_ctx,
                    mode="tutor",
                    allow_tools=True,
                    is_user_reply=False,
                    is_worker=True,
                    scope="agent",
                    max_steps=24,
                    max_calls=60,
                ),
                timeout=eff_timeout,
            )
        except TimeoutError:
            return AgyTurnResult(
                conversation_id=self.conversation_id,
                status="error",
                response="",
                error=f"NativeWorktreeBuilder turn timed out after {eff_timeout:.1f}s",
                duration_seconds=time.monotonic() - t0,
                step_updates=tuple(step_updates),
                tool_error_steps=tuple(tool_errors),
            )
        except Exception as exc:
            return AgyTurnResult(
                conversation_id=self.conversation_id,
                status="error",
                response="",
                error=f"{type(exc).__name__}: {exc}",
                duration_seconds=time.monotonic() - t0,
                step_updates=tuple(step_updates),
                tool_error_steps=tuple(tool_errors),
            )

        out_text = str(resp.bubble or resp.raw_text or "").strip()
        if resp.error:
            return AgyTurnResult(
                conversation_id=self.conversation_id,
                status="error",
                response=out_text,
                error=str(resp.error),
                duration_seconds=time.monotonic() - t0,
                num_turns=1,
                step_updates=tuple(step_updates),
                tool_error_steps=tuple(tool_errors),
            )

        self._turn_history.append((str(content or "").strip(), out_text))
        return AgyTurnResult(
            conversation_id=self.conversation_id,
            status="success",
            response=out_text or "Completed worktree turn.",
            error=None,
            duration_seconds=time.monotonic() - t0,
            num_turns=1,
            step_updates=tuple(step_updates),
            tool_error_steps=tuple(tool_errors),
        )

    async def close(self, *, force: bool = False) -> int | None:
        _ = force
        self._closed = True
        return self.last_exit_code

    async def __aenter__(self) -> NativeWorktreeBuilder:
        await self.start()
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        await self.close()
