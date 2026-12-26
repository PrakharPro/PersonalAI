from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
import json
import logging
from pathlib import Path
import shutil
import sys
import time
import uuid
from typing import Any

from core.rsi import builder_verifier_hook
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

_CATASTROPHIC_BINARIES: frozenset[str] = frozenset(
    {
        "format",
        "format.com",
        "diskpart",
        "diskpart.exe",
        "bcdedit",
        "bcdedit.exe",
        "clear-disk",
        "initialize-disk",
    }
)
_CMD_SHIM_TOOLS: frozenset[str] = frozenset(
    {"npm", "npx", "pnpm", "yarn", "tsc", "vite", "eslint", "prettier"}
)


class NativeWorktreeBuilder:
    """Full-power native Kiri coding-agent session matching `AgyStreamSession` for worktree builds & fallback."""

    def __init__(
        self,
        *,
        cwd: Path,
        brain: Any,
        repo_root: Path | None = None,
        extra_dirs: Sequence[Path | str] = (),
        conversation_id: str | None = None,
        turn_timeout_s: float = 600.0,
        rsi_mode: bool = True,
        mode: str = "auto",
        base_ref: str = "HEAD",
    ) -> None:
        self.cwd = Path(cwd).resolve()
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else self.cwd
        self.brain = brain
        self.extra_dirs: tuple[Path, ...] = tuple(Path(d).resolve() for d in extra_dirs)
        self.conversation_id: str = str(conversation_id or f"native_{uuid.uuid4().hex[:10]}")
        self.turn_timeout_s = max(5.0, float(turn_timeout_s))
        self.rsi_mode = bool(rsi_mode)
        self.mode = str(mode or "auto").strip().lower()
        self.base_ref: str = str(base_ref or "HEAD").strip() or "HEAD"
        self.last_safety_inspection: builder_verifier_hook.PreBuildInspectionResult | None = None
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
            raise PermissionError(f"Path escapes worktree roots: {resolved}")
        if allow_write and matched_root != self.cwd:
            raise PermissionError(f"Writes are restricted strictly to primary worktree {self.cwd}")

        rel_posix = resolved.relative_to(matched_root).as_posix()
        if rel_posix and rel_posix != ".":
            if self.rsi_mode and is_forbidden_secret_path(rel_posix):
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

        async def _jailed_delete(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            if self.mode == "plan":
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Deletes disabled in plan mode."}), summary="plan mode")
            try:
                p = self._resolve_jailed_path(args.get("path"), allow_write=True)
                if p == self.cwd:
                    raise PermissionError("Cannot delete worktree root.")
                rel = p.relative_to(self.cwd).as_posix().lower()
                if self.rsi_mode and (
                    (rel.startswith("tests/test_") and rel.endswith(".py"))
                    or (rel.startswith("evals/cases/") and rel.endswith(".json"))
                ):
                    raise PermissionError(f"Deleting existing test/eval suite is prohibited in RSI: {rel}")
                if not p.exists():
                    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Path not found: {p}"}), summary="not found")
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                return ToolResult(ok=True, output=json.dumps({"ok": True, "deleted": str(p.relative_to(self.cwd).as_posix())}), summary=f"deleted {p.name}")
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))

        async def _jailed_move(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            if self.mode == "plan":
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Moves disabled in plan mode."}), summary="plan mode")
            try:
                src = self._resolve_jailed_path(args.get("source"), allow_write=True)
                dst = self._resolve_jailed_path(args.get("destination"), allow_write=True)
                if not src.exists():
                    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Source not found: {src}"}), summary="source missing")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                return ToolResult(
                    ok=True,
                    output=json.dumps({"ok": True, "source": src.relative_to(self.cwd).as_posix(), "destination": dst.relative_to(self.cwd).as_posix()}),
                    summary=f"moved {src.name} -> {dst.name}",
                )
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))

        async def _run_worktree_check(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            argv = args.get("argv")
            if not isinstance(argv, list) or not argv:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "argv must be a non-empty list."}), summary="empty argv")
            clean_argv = [str(a) for a in argv if str(a).strip()]
            if not clean_argv:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "argv must be non-empty."}), summary="empty argv")
            head = Path(clean_argv[0]).name.lower()
            if head in _CATASTROPHIC_BINARIES:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Catastrophic binary {head!r} blocked."}), summary="catastrophic blocked")
            if self.mode == "plan" and head in ("rm", "del", "rmdir", "mv", "move"):
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Mutating shell commands disabled in plan mode."}), summary="plan mode")

            raw_sub_cwd = args.get("cwd")
            exec_cwd = self.cwd
            if isinstance(raw_sub_cwd, str) and raw_sub_cwd.strip():
                try:
                    exec_cwd = self._resolve_jailed_path(raw_sub_cwd, allow_write=False)
                except Exception as exc:
                    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))

            raw_to = args.get("timeout_s")
            try:
                cmd_timeout = max(5.0, min(900.0, float(raw_to))) if raw_to is not None else 180.0
            except (TypeError, ValueError):
                cmd_timeout = 180.0

            venv_py = (self.cwd / ".venv" / "Scripts" / "python.exe")
            if not venv_py.is_file():
                venv_py = self.repo_root / ".venv" / "Scripts" / "python.exe"
            py_exe = str(venv_py) if venv_py.is_file() else sys.executable

            if head in ("python", "python.exe", "python3"):
                clean_argv[0] = py_exe
            elif head in ("pytest", "pytest.exe"):
                clean_argv = [py_exe, "-m", "pytest", *clean_argv[1:]]
            elif sys.platform == "win32" and head in _CMD_SHIM_TOOLS:
                clean_argv = ["cmd.exe", "/c", *clean_argv]

            env = build_agy_subprocess_env(exec_cwd, repo_root=self.repo_root)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *clean_argv,
                    cwd=str(exec_cwd),
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    **hidden_window_creationflags(),
                )
            except OSError as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"spawn failed: {head}")

            try:
                out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=cmd_timeout)
            except TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Command timed out after {cmd_timeout:.0f}s."}), summary="command timeout")
            out_s = sanitize_rsi_text((out_b or b"").decode("utf-8", errors="replace")[-16000:], max_len=16000)
            rc = int(proc.returncode if proc.returncode is not None else -1)
            return ToolResult(
                ok=rc == 0,
                output=json.dumps({"ok": rc == 0, "exit_code": rc, "output": out_s}, ensure_ascii=False),
                summary=f"{head} exit={rc}",
                is_dev_tool=True,
            )

        reg.register(ToolSpec(name="fs_read", description="Read a file inside the worktree.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": ["integer", "null"]}, "end_line": {"type": ["integer", "null"]}, "max_chars": {"type": ["integer", "null"]}}, "required": ["path"]}, tier=ToolTier.READ_ONLY, handler=_jailed_read, mutating=False, worker_allowed=True, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_list", description="List files inside the worktree.", parameters={"type": "object", "properties": {"path": {"type": ["string", "null"]}, "recursive": {"type": ["boolean", "null"]}, "max_entries": {"type": ["integer", "null"]}, "include_hidden": {"type": ["boolean", "null"]}}, "required": []}, tier=ToolTier.READ_ONLY, handler=_jailed_list, mutating=False, worker_allowed=True, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_write", description="Create or overwrite a file inside the worktree.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "append": {"type": ["boolean", "null"]}, "create_parents": {"type": ["boolean", "null"]}}, "required": ["path", "content"]}, tier=ToolTier.SAFE_WRITE, handler=_jailed_write, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_edit", description="Replace exact target text in a worktree file.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "target": {"type": "string"}, "replacement": {"type": "string"}, "replace_all": {"type": ["boolean", "null"]}}, "required": ["path", "target", "replacement"]}, tier=ToolTier.SAFE_WRITE, handler=_jailed_edit, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_multi_edit", description="Apply multiple non-overlapping edits atomically to a worktree file.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "edits": {"type": "array", "items": {"type": "object", "properties": {"target": {"type": "string"}, "replacement": {"type": "string"}, "replace_all": {"type": ["boolean", "null"]}}, "required": ["target", "replacement"]}}}, "required": ["path", "edits"]}, tier=ToolTier.SAFE_WRITE, handler=_jailed_multi_edit, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_apply_patch", description="Apply a unified diff patch to a worktree file.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "patch": {"type": "string"}}, "required": ["path", "patch"]}, tier=ToolTier.SAFE_WRITE, handler=_jailed_patch, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_delete", description="Delete a file or directory inside the worktree.", parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}, tier=ToolTier.SAFE_WRITE, handler=_jailed_delete, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="fs_move", description="Move or rename a file or directory inside the worktree.", parameters={"type": "object", "properties": {"source": {"type": "string"}, "destination": {"type": "string"}}, "required": ["source", "destination"]}, tier=ToolTier.SAFE_WRITE, handler=_jailed_move, mutating=True, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        reg.register(ToolSpec(name="run_worktree_check", description="Run any developer build, test, package, lint, or git command (e.g. pytest, python, uv, pip, npm, pnpm, yarn, npx, tsc, cargo, go, dotnet, ruff, mypy, git) inside the worktree.", parameters={"type": "object", "properties": {"argv": {"type": "array", "items": {"type": "string"}}, "cwd": {"type": ["string", "null"]}, "timeout_s": {"type": ["number", "null"]}}, "required": ["argv"]}, tier=ToolTier.SAFE_WRITE, handler=_run_worktree_check, mutating=False, worker_allowed=False, is_dev_tool=True, source="native_builder"))
        register_code_intel_tools(reg)
        return reg

    async def start(self) -> None:
        if not self.cwd.is_dir():
            raise ValueError(f"NativeWorktreeBuilder cwd does not exist: {self.cwd}")
        self._closed = False

    async def build(
        self,
        content: str,
        *,
        timeout_s: float | None = None,
        on_step: Callable[[AgyStepEvent], None] | None = None,
        base_ref: str | None = None,
    ) -> AgyTurnResult:
        """Inspect worktree safety before executing a native build turn."""
        t0 = time.monotonic()
        inspection = await asyncio.to_thread(
            builder_verifier_hook.inspect_before_build,
            self.cwd,
            base_ref=str(base_ref or self.base_ref),
            rsi_mode=self.rsi_mode,
        )
        self.last_safety_inspection = inspection
        if not inspection.safety_ok:
            err_msg = builder_verifier_hook.format_prebuild_rejection(inspection)
            if on_step is not None:
                try:
                    on_step(
                        AgyStepEvent(
                            index=1,
                            summary=err_msg,
                            step_type="safety_inspection",
                            tool_name="inspect_worktree_safety_diff",
                            state="ERROR",
                            conversation_id=self.conversation_id,
                            error_message=err_msg,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                        )
                    )
                except Exception:
                    pass
            return AgyTurnResult(
                conversation_id=self.conversation_id,
                status="error",
                response="",
                error=err_msg,
                duration_seconds=time.monotonic() - t0,
                step_updates=(err_msg,),
                tool_error_steps=(err_msg,),
            )
        return await self._execute_turn(content, timeout_s=timeout_s, on_step=on_step)

    async def send_turn(
        self,
        content: str,
        *,
        timeout_s: float | None = None,
        on_step: Callable[[AgyStepEvent], None] | None = None,
    ) -> AgyTurnResult:
        return await self.build(content, timeout_s=timeout_s, on_step=on_step)

    async def _execute_turn(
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
            st = str(ev.get("status") or "").strip().lower()
            tname = str(ev.get("tool_name") or "").strip()
            raw_args = ev.get("arguments") if isinstance(ev.get("arguments"), dict) else {}
            fpath = str(raw_args.get("path") or raw_args.get("destination") or "").strip()
            inp_prev = ""
            if "argv" in raw_args and isinstance(raw_args["argv"], list):
                inp_prev = sanitize_rsi_text(" ".join(str(x) for x in raw_args["argv"]), max_len=240, single_line=True)
            elif fpath:
                inp_prev = sanitize_rsi_text(fpath, max_len=240, single_line=True)
            ev_summary = str(ev.get("summary") or "").strip()
            state_label = "STARTED" if st == "running" else ("ERROR" if st == "err" else "COMPLETED")
            summary = sanitize_rsi_text(
                f"tool:{tname} ({state_label}) {ev_summary or inp_prev}".strip(),
                max_len=240,
                single_line=True,
            )
            step_idx += 1
            if st != "running" and len(step_updates) < 250:
                step_updates.append(summary)
            if st == "err" and len(tool_errors) < 30:
                tool_errors.append(summary)
            if on_step is not None:
                try:
                    on_step(
                        AgyStepEvent(
                            index=step_idx,
                            summary=summary,
                            step_type="tool",
                            tool_name=tname,
                            state=state_label,
                            conversation_id=self.conversation_id,
                            error_message=ev_summary if st == "err" else "",
                            tool_input_preview=inp_prev,
                            tool_output_preview=ev_summary if st != "running" else "",
                            file_path=fpath,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                        )
                    )
                except Exception:
                    pass

        history_block = ""
        if self._turn_history:
            recent = self._turn_history[-6:]
            history_block = "\n\n[PRIOR TURNS IN THIS WORKTREE]\n" + "\n".join(
                f"User: {u[:1600]}\nAssistant: {a[:2400]}" for u, a in recent
            )

        extra_note = (
            f"\nAdditional readable reference roots: {', '.join(str(d) for d in self.extra_dirs)}"
            if self.extra_dirs
            else ""
        )
        prompt = (
            f"[NATIVE WORKTREE CODING AGENT | cwd={self.cwd} | mode={self.mode}]{extra_note}\n"
            "You are executing directly inside an isolated workspace/worktree using your file, search, symbol, and shell/check tools.\n"
            "Use relative paths inside the primary worktree for edits, run real build/test commands via `run_worktree_check` to verify your work, "
            "and respond concisely in Markdown summarizing your concrete changes and verification results."
            f"{history_block}\n\n[CURRENT INSTRUCTION]\n{str(content or '').strip()}"
        )

        roots_map: dict[str, Path] = {"worktree": self.cwd}
        for idx, ed in enumerate(self.extra_dirs):
            roots_map[f"extra_{idx}"] = ed
        ws_mgr = WorkspaceManager(roots_map, default_workspace="worktree", project_root=self.cwd)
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
                    max_steps=48,
                    max_calls=120,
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
