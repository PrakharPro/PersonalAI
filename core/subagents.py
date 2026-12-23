from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any
import uuid

from core.bus import Event
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

MAX_SUBAGENT_DEPTH: int = 2


def _git_flags() -> dict[str, Any]:
    import sys

    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


@dataclass(slots=True)
class SubagentRun:
    id: str
    role: str
    task: str
    workspace_path: str = ""
    status: str = "running"  # running | completed | failed | cancelled
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    output: str = ""
    error: str = ""
    tool_calls: int = 0
    provider: str = ""
    model: str = ""
    thread_id: str = "default"
    worktree_path: str = ""
    branch_name: str = ""
    repo_root: str = ""
    base_sha: str = ""
    diff_stat: str = ""
    changed_files: list[str] = field(default_factory=list)
    worktree_preserved: bool = False
    depth: int = 0
    latest_status: str = ""
    tool_traces: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "task": self.task,
            "workspace_path": self.workspace_path,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "output": self.output,
            "error": self.error,
            "tool_calls": self.tool_calls,
            "provider": self.provider,
            "model": self.model,
            "thread_id": self.thread_id,
            "worktree_path": self.worktree_path,
            "branch_name": self.branch_name,
            "repo_root": self.repo_root,
            "base_sha": self.base_sha,
            "diff_stat": self.diff_stat,
            "changed_files": list(self.changed_files),
            "worktree_preserved": self.worktree_preserved,
            "depth": self.depth,
            "latest_status": self.latest_status,
            "tool_traces": list(self.tool_traces[-25:]),
        }


def _inspect_worktree_changes_sync(wt_dir: Path, base_sha: str) -> tuple[bool, list[str], str]:
    """Check whether `wt_dir` has uncommitted edits, untracked files, or commits ahead of `base_sha`."""
    flags = _git_flags()
    changed_files: list[str] = []
    seen: set[str] = set()

    st_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(wt_dir),
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
        **flags,
    )
    for raw_ln in (st_proc.stdout or "").splitlines():
        if len(raw_ln) >= 4:
            rel = raw_ln[3:].strip().strip('"')
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            if rel and rel not in seen:
                seen.add(rel)
                changed_files.append(rel)

    has_commits_ahead = False
    if base_sha:
        diff_names = subprocess.run(
            ["git", "diff", "--name-only", base_sha, "HEAD"],
            cwd=str(wt_dir),
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            **flags,
        )
        for raw_ln in (diff_names.stdout or "").splitlines():
            rel = raw_ln.strip()
            if rel:
                has_commits_ahead = True
                if rel not in seen:
                    seen.add(rel)
                    changed_files.append(rel)

    has_changes = bool(changed_files or has_commits_ahead)
    diff_stat = ""
    if has_changes:
        target_ref = base_sha if base_sha else "HEAD"
        stat_proc = subprocess.run(
            ["git", "diff", "--stat", target_ref],
            cwd=str(wt_dir),
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            **flags,
        )
        diff_stat = (stat_proc.stdout or "").strip()
        if not diff_stat and changed_files:
            diff_stat = f"{len(changed_files)} file(s) changed: {', '.join(changed_files[:8])}"
    return has_changes, changed_files, diff_stat


def _remove_worktree_sync(repo_root: Path, wt_dir: Path, branch_name: str = "") -> None:
    flags = _git_flags()
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(wt_dir)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=20.0,
        check=False,
        **flags,
    )
    if wt_dir.exists():
        shutil.rmtree(wt_dir, ignore_errors=True)
    if branch_name:
        subprocess.run(
            ["git", "branch", "-D", branch_name],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            **flags,
        )


def _apply_worktree_sync(run: SubagentRun, *, cleanup_after: bool = True) -> dict[str, Any]:
    """Apply a preserved subagent git worktree's changes onto `run.repo_root` via patch/copy and optionally clean up."""
    if not run.worktree_path or not run.repo_root:
        return {"ok": False, "error": f"Subagent {run.id} has no preserved worktree."}
    wt_dir = Path(run.worktree_path)
    repo_dir = Path(run.repo_root)
    if not wt_dir.is_dir() or not repo_dir.is_dir():
        return {"ok": False, "error": f"Worktree directory {wt_dir} no longer exists."}

    flags = _git_flags()
    # Stage everything inside the subagent worktree so new untracked files are included in the diff/commit.
    subprocess.run(
        ["git", "add", "-A"],
        cwd=str(wt_dir),
        capture_output=True,
        text=True,
        timeout=20.0,
        check=False,
        **flags,
    )
    base_ref = run.base_sha or "HEAD"
    diff_proc = subprocess.run(
        ["git", "diff", "--binary", base_ref],
        cwd=str(wt_dir),
        capture_output=True,
        timeout=30.0,
        check=False,
        **flags,
    )
    patch_bytes = diff_proc.stdout or b""
    if not patch_bytes.strip():
        if cleanup_after:
            _remove_worktree_sync(repo_dir, wt_dir, run.branch_name)
            run.worktree_preserved = False
        return {"ok": True, "applied_files": [], "message": "No diff to apply."}

    apply_proc = subprocess.run(
        ["git", "apply", "--3way", "--whitespace=nowarn", "-"],
        cwd=str(repo_dir),
        input=patch_bytes,
        capture_output=True,
        timeout=30.0,
        check=False,
        **flags,
    )
    if apply_proc.returncode != 0:
        err_txt = (apply_proc.stderr or apply_proc.stdout or b"").decode("utf-8", errors="replace").strip()
        return {
            "ok": False,
            "error": f"git apply --3way failed (worktree preserved at {wt_dir}): {err_txt[:400]}",
            "worktree_path": str(wt_dir),
            "branch_name": run.branch_name,
        }

    applied = list(run.changed_files)
    if cleanup_after:
        _remove_worktree_sync(repo_dir, wt_dir, run.branch_name)
        run.worktree_preserved = False
    return {
        "ok": True,
        "subagent_id": run.id,
        "applied_files": applied,
        "cleaned_up": cleanup_after,
    }


class SubagentManager:
    """Spawns and tracks parallel background subagents with live `subagent.progress` streaming and persistent worktrees."""

    def __init__(self, *, max_concurrent: int = 8, max_history: int = 80) -> None:
        self._max_concurrent = max(1, int(max_concurrent))
        self._child_bonus_slots = max(4, self._max_concurrent)
        self._max_history = max(10, int(max_history))
        self._runs: dict[str, SubagentRun] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._done_events: dict[str, asyncio.Event] = {}

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        ordered = sorted(self._runs.values(), key=lambda r: r.created_at, reverse=True)
        return [r.to_dict() for r in ordered[: max(1, int(limit))]]

    def get_run(self, subagent_id: str) -> dict[str, Any] | None:
        run = self._runs.get(str(subagent_id or "").strip())
        return run.to_dict() if run is not None else None

    def active_count(self, *, depth: int | None = None) -> int:
        if depth is None:
            return sum(1 for r in self._runs.values() if r.status == "running")
        return sum(1 for r in self._runs.values() if r.status == "running" and r.depth == depth)

    def spawn(
        self,
        *,
        role: str,
        task: str,
        ctx: ToolContext,
        workspace_path: str = "",
        mode: str = "tutor",
        thread_id: str | None = None,
        isolate_worktree: bool = False,
        provider_override: str = "",
        model_override: str = "",
        effort_override: str = "",
        max_steps: int = -1,
        max_calls: int = -1,
    ) -> SubagentRun:
        parent_depth = int((ctx.config or {}).get("_subagent_depth", 0) or 0) if isinstance(getattr(ctx, "config", None), dict) else 0
        next_depth = parent_depth + 1
        if next_depth > MAX_SUBAGENT_DEPTH:
            raise RuntimeError(f"Maximum subagent nesting depth ({MAX_SUBAGENT_DEPTH}) reached; execute directly.")

        # Deadlock-safe slot check: top-level spawns respect `_max_concurrent`; nested child spawns get dedicated bonus slots
        # so N active parent subagents waiting in `fanout` can never deadlock their children.
        if parent_depth == 0:
            if self.active_count(depth=1) >= self._max_concurrent:
                raise RuntimeError(f"Maximum concurrent top-level subagents ({self._max_concurrent}) already running.")
        else:
            if self.active_count() >= (self._max_concurrent + self._child_bonus_slots):
                raise RuntimeError("Maximum total nested subagent capacity reached.")

        if ctx.brain is None or ctx.registry is None:
            raise RuntimeError("Brain or ToolRegistry unavailable for subagent execution.")

        sub_id = f"sub_{uuid.uuid4().hex[:8]}"
        clean_role = str(role or "Assistant Worker").strip()[:60] or "Assistant Worker"
        clean_task = str(task or "").strip()
        if not clean_task:
            raise ValueError("Subagent task must not be empty.")
        eff_tid = str(thread_id or getattr(ctx, "thread_id", "default") or "default").strip() or "default"
        eff_ws = str(workspace_path or getattr(ctx, "active_workspace_path", "") or "").strip()

        run = SubagentRun(
            id=sub_id,
            role=clean_role,
            task=clean_task,
            workspace_path=eff_ws,
            thread_id=eff_tid,
            depth=next_depth,
            latest_status="starting",
        )
        self._runs[sub_id] = run
        done_ev = asyncio.Event()
        self._done_events[sub_id] = done_ev
        self._prune_old()

        async def _runner() -> None:
            from core.brain import BrainContext

            temp_wt: Path | None = None
            temp_branch: str = ""
            repo_root: Path | None = None
            base_sha: str = ""
            if isolate_worktree and eff_ws:
                try:
                    cand_ws = Path(eff_ws).resolve()
                    if cand_ws.is_dir():
                        top_proc = await asyncio.to_thread(
                            subprocess.run,
                            ["git", "rev-parse", "--show-toplevel"],
                            cwd=str(cand_ws),
                            capture_output=True,
                            text=True,
                            timeout=10.0,
                            check=False,
                            **_git_flags(),
                        )
                        if top_proc.returncode == 0 and (top_proc.stdout or "").strip():
                            repo_root = Path((top_proc.stdout or "").strip()).resolve()
                            sha_proc = await asyncio.to_thread(
                                subprocess.run,
                                ["git", "rev-parse", "HEAD"],
                                cwd=str(repo_root),
                                capture_output=True,
                                text=True,
                                timeout=10.0,
                                check=False,
                                **_git_flags(),
                            )
                            base_sha = (sha_proc.stdout or "").strip()
                            wt_parent = (repo_root.parent / ".subagent_worktrees").resolve()
                            wt_parent.mkdir(parents=True, exist_ok=True)
                            wt_dir = wt_parent / sub_id
                            branch_nm = f"subagent/{sub_id}"
                            proc = await asyncio.to_thread(
                                subprocess.run,
                                ["git", "worktree", "add", "-b", branch_nm, str(wt_dir), "HEAD"],
                                cwd=str(repo_root),
                                capture_output=True,
                                text=True,
                                timeout=30.0,
                                check=False,
                                **_git_flags(),
                            )
                            if proc.returncode == 0 and wt_dir.is_dir():
                                temp_wt = wt_dir
                                temp_branch = branch_nm
                                run.workspace_path = str(wt_dir)
                                run.worktree_path = str(wt_dir)
                                run.branch_name = branch_nm
                                run.repo_root = str(repo_root)
                                run.base_sha = base_sha
                except Exception:
                    logger.debug("Subagent %s worktree isolation skipped", sub_id, exc_info=True)

            bus = getattr(ctx, "bus", None)
            if bus is not None and hasattr(bus, "publish"):
                try:
                    await bus.publish(
                        Event(
                            topic="subagent.started",
                            payload=run.to_dict(),
                            source="subagents",
                        )
                    )
                except Exception:
                    pass

            last_text_emit = [0.0]
            stream_buf: list[str] = []

            def _emit_progress(kind: str, extra: dict[str, Any] | None = None) -> None:
                if bus is None or not hasattr(bus, "emit_nowait"):
                    return
                payload: dict[str, Any] = {
                    "id": sub_id,
                    "role": clean_role,
                    "thread_id": eff_tid,
                    "status": run.status,
                    "latest_status": run.latest_status,
                    "tool_calls": run.tool_calls,
                    "kind": kind,
                }
                if extra:
                    payload.update(extra)
                try:
                    bus.emit_nowait(Event(topic="subagent.progress", payload=payload, source="subagents"))
                except Exception:
                    pass

            def _on_sub_tool_event(ev: dict[str, Any]) -> None:
                tname = str(ev.get("tool_name") or "")
                tstatus = str(ev.get("status") or "")
                if tstatus == "running":
                    run.latest_status = f"Running {tname}..."
                else:
                    run.tool_calls += 1
                    run.latest_status = f"{tname}: {ev.get('summary') or tstatus}"
                    run.tool_traces.append(dict(ev))
                _emit_progress("tool", {"tool_event": dict(ev)})

            def _on_sub_text_delta(delta: str) -> None:
                if not delta:
                    return
                stream_buf.append(delta)
                now_m = time.monotonic()
                if now_m - last_text_emit[0] >= 0.12:
                    last_text_emit[0] = now_m
                    preview = "".join(stream_buf)[-600:]
                    run.output = "".join(stream_buf)
                    run.latest_status = "Synthesizing..."
                    _emit_progress("text_delta", {"delta": delta, "output_preview": preview})

            def _on_sub_reasoning_delta(r_delta: str) -> None:
                if not r_delta:
                    return
                now_m = time.monotonic()
                if now_m - last_text_emit[0] >= 0.18:
                    last_text_emit[0] = now_m
                    run.latest_status = "Thinking..."
                    _emit_progress("reasoning_delta", {"delta": r_delta})

            child_cfg = dict(ctx.config or {})
            child_cfg["_subagent_depth"] = next_depth
            sub_tool_ctx = ToolContext(
                bus=ctx.bus,
                state=ctx.state,
                memory=ctx.memory,
                brain=ctx.brain,
                config=child_cfg,
                global_config=dict(ctx.global_config),
                workspace_manager=ctx.workspace_manager,
                worker=ctx.worker,
                mcp_manager=ctx.mcp_manager,
                registry=ctx.registry,
                rsi_orchestrator=ctx.rsi_orchestrator,
                rsi_deployer=ctx.rsi_deployer,
                project_orchestrator=ctx.project_orchestrator,
                trigger_source="worker",
                allow_screen_peek=True,
                browser_bridge=ctx.browser_bridge,
                scheduler=ctx.scheduler,
                voice_engine=None,
                trust_mode=getattr(ctx, "trust_mode", "full_auto"),
                subagent_manager=self,
                automation_engine=getattr(ctx, "automation_engine", None),
                skill_manager=getattr(ctx, "skill_manager", None),
                active_workspace_path=run.workspace_path,
                thread_id=f"{eff_tid}:{sub_id}",
                on_tool_event=_on_sub_tool_event,
            )
            wt_note = (
                f"\nIsolated Git Worktree: {run.worktree_path} (branch `{run.branch_name}`). "
                "Your file edits in this worktree will be preserved for review/apply."
                if temp_wt is not None
                else ""
            )
            prompt = (
                f"[SUBAGENT ROLE: {clean_role}]\n"
                "Complete the delegated task thoroughly using your tools and return a concise, factual Markdown summary of findings and actions."
                f"{wt_note}\n\n"
                f"Task:\n{clean_task}"
            )
            is_celestia_bg = eff_tid.startswith(("celestia_", "pantheon_"))
            eff_sub_effort = str(effort_override or "").strip() or ("low" if is_celestia_bg else "")
            eff_sub_steps = int(max_steps) if int(max_steps) >= 1 else (8 if is_celestia_bg else int(max_steps))
            eff_sub_calls = int(max_calls) if int(max_calls) >= 1 else (12 if is_celestia_bg else int(max_calls))
            bctx = BrainContext(
                surface="chat_window",
                workspace_path=run.workspace_path,
                trust_mode=sub_tool_ctx.trust_mode,
                actions_allowed=False,
                lookup_allowed=False,
                screen_peek_allowed=True,
                thread_id=f"{eff_tid}:{sub_id}",
                provider_override=str(provider_override or "").strip(),
                model_override=str(model_override or "").strip(),
                effort_override=eff_sub_effort,
                isolate_from_kiri_persona=True,
                speaker_label=f"Subagent ({clean_role})",
                system_prompt_override=(
                    f"You are a focused autonomous worker subagent (`{clean_role}`). "
                    "Execute the assigned task directly using targeted tool calls (prefer exact `fs_read` slices and `code_search`), "
                    "respect Celestia's soft token cap overseen by Gremory (@gremory), and return a concise factual Markdown summary. "
                    "Zero filler, zero asterisk roleplay."
                ),
                stream_mode=True,
            )
            cancelled = False
            try:
                call_kwargs: dict[str, Any] = {
                    "context": bctx,
                    "registry": ctx.registry,
                    "tool_ctx": sub_tool_ctx,
                    "mode": "tutor" if str(mode).strip().lower() != "banter" else "banter",
                    "allow_tools": True,
                    "is_user_reply": False,
                    "is_worker": True,
                    "scope": "agent",
                    "max_steps": eff_sub_steps,
                    "max_calls": eff_sub_calls,
                    "on_tool_start": lambda tname: _emit_progress("tool_start", {"tool_name": tname}),
                    "on_text_delta": _on_sub_text_delta,
                }
                import inspect as _inspect

                if "on_reasoning_delta" in _inspect.signature(ctx.brain.respond_with_tools).parameters:
                    call_kwargs["on_reasoning_delta"] = _on_sub_reasoning_delta
                resp = await ctx.brain.respond_with_tools(prompt, **call_kwargs)
                run.output = str(resp.bubble or resp.raw_text or "".join(stream_buf)).strip()
                run.tool_calls = int(resp.tool_calls_executed or run.tool_calls)
                run.provider = str(resp.provider or "")
                run.model = str(resp.model or "")
                if resp.error:
                    run.status = "failed"
                    run.error = str(resp.error)
                    run.latest_status = "Failed"
                else:
                    run.status = "completed"
                    run.latest_status = "Completed"
            except asyncio.CancelledError:
                cancelled = True
                run.status = "cancelled"
                run.error = "Cancelled by user or coordinator."
                run.latest_status = "Cancelled"
                raise
            except Exception as exc:
                logger.warning("Subagent %s (%s) failed: %s", sub_id, clean_role, exc, exc_info=True)
                run.status = "failed"
                run.error = f"{type(exc).__name__}: {exc}"
                run.latest_status = "Failed"
            finally:
                if temp_wt is not None and repo_root is not None:
                    try:
                        if cancelled:
                            await asyncio.to_thread(_remove_worktree_sync, repo_root, temp_wt, temp_branch)
                            run.worktree_path = ""
                            run.branch_name = ""
                            run.worktree_preserved = False
                        else:
                            has_changes, ch_files, d_stat = await asyncio.to_thread(
                                _inspect_worktree_changes_sync,
                                temp_wt,
                                base_sha,
                            )
                            if has_changes:
                                run.changed_files = ch_files
                                run.diff_stat = d_stat
                                run.worktree_preserved = True
                            else:
                                await asyncio.to_thread(_remove_worktree_sync, repo_root, temp_wt, temp_branch)
                                run.worktree_path = ""
                                run.branch_name = ""
                                run.worktree_preserved = False
                    except Exception:
                        logger.debug("Failed inspecting/cleaning subagent worktree %s", temp_wt, exc_info=True)
                run.finished_at = time.time()
                self._tasks.pop(sub_id, None)
                done_ev.set()
                if bus is not None and hasattr(bus, "publish"):
                    try:
                        await bus.publish(
                            Event(
                                topic="subagent.finished",
                                payload=run.to_dict(),
                                source="subagents",
                            )
                        )
                    except Exception:
                        pass

        self._tasks[sub_id] = asyncio.create_task(_runner(), name=f"subagent:{sub_id}")
        return run

    async def apply_worktree(self, subagent_id: str, *, cleanup_after: bool = True) -> dict[str, Any]:
        sid = str(subagent_id or "").strip()
        run = self._runs.get(sid)
        if run is None:
            return {"ok": False, "error": f"Unknown subagent: {sid}"}
        if run.status == "running":
            return {"ok": False, "error": f"Subagent {sid} is still running."}
        return await asyncio.to_thread(_apply_worktree_sync, run, cleanup_after=cleanup_after)

    async def cleanup_worktree(self, subagent_id: str) -> dict[str, Any]:
        sid = str(subagent_id or "").strip()
        run = self._runs.get(sid)
        if run is None:
            return {"ok": False, "error": f"Unknown subagent: {sid}"}
        if not run.worktree_path or not run.repo_root:
            return {"ok": True, "subagent_id": sid, "cleaned_up": False, "message": "No preserved worktree."}
        await asyncio.to_thread(
            _remove_worktree_sync,
            Path(run.repo_root),
            Path(run.worktree_path),
            run.branch_name,
        )
        run.worktree_preserved = False
        run.worktree_path = ""
        run.branch_name = ""
        return {"ok": True, "subagent_id": sid, "cleaned_up": True}

    async def wait_many(
        self,
        subagent_ids: list[str] | tuple[str, ...],
        *,
        timeout_s: float = 300.0,
    ) -> dict[str, Any]:
        """Event-driven wait for one or more subagents (zero polling)."""
        clean_ids = [str(s).strip() for s in subagent_ids if str(s).strip()]
        events = [
            self._done_events[sid]
            for sid in clean_ids
            if sid in self._done_events and not self._done_events[sid].is_set()
        ]
        timed_out = False
        if events:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(ev.wait() for ev in events)),
                    timeout=max(0.5, float(timeout_s)),
                )
            except TimeoutError:
                timed_out = True
        results = [self.get_run(sid) for sid in clean_ids]
        return {
            "ok": not timed_out,
            "timed_out": timed_out,
            "subagents": [r for r in results if r is not None],
            "missing_ids": [sid for sid, r in zip(clean_ids, results) if r is None],
        }

    async def fanout(
        self,
        tasks: list[dict[str, Any]],
        *,
        ctx: ToolContext,
        timeout_s: float = 300.0,
    ) -> dict[str, Any]:
        """Spawn N parallel subagents and await all results in a single turn."""
        spawned_ids: list[str] = []
        spawn_errors: list[dict[str, str]] = []
        for idx, item in enumerate(tasks[: self._max_concurrent]):
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or f"Worker-{idx + 1}").strip()
            task_text = str(item.get("task") or "").strip()
            if not task_text:
                continue
            ws = str(item.get("workspace_path") or "").strip()
            mode = str(item.get("mode") or "tutor").strip().lower()
            isolate = bool(item.get("isolate_worktree", False))
            prov_ov = str(item.get("provider_override") or item.get("provider") or "").strip()
            mod_ov = str(item.get("model_override") or item.get("model") or "").strip()
            eff_ov = str(item.get("effort_override") or item.get("effort") or "").strip()
            try:
                run = self.spawn(
                    role=role,
                    task=task_text,
                    ctx=ctx,
                    workspace_path=ws,
                    mode=mode,
                    isolate_worktree=isolate,
                    provider_override=prov_ov,
                    model_override=mod_ov,
                    effort_override=eff_ov,
                )
                spawned_ids.append(run.id)
            except Exception as exc:
                spawn_errors.append({"role": role, "error": str(exc)})
        waited = await self.wait_many(spawned_ids, timeout_s=timeout_s)
        waited["spawn_errors"] = spawn_errors
        waited["count"] = len(waited.get("subagents") or [])
        return waited

    def cancel(self, subagent_id: str) -> bool:
        sid = str(subagent_id or "").strip()
        task = self._tasks.get(sid)
        run = self._runs.get(sid)
        if task is not None and not task.done():
            task.cancel()
            if run is not None:
                run.status = "cancelled"
                run.finished_at = time.time()
            return True
        return False

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def _prune_old(self) -> None:
        if len(self._runs) <= self._max_history:
            return
        finished = sorted(
            (r for r in self._runs.values() if r.status != "running" and not r.worktree_preserved),
            key=lambda r: r.created_at,
        )
        while len(self._runs) > self._max_history and finished:
            old = finished.pop(0)
            self._runs.pop(old.id, None)
            self._done_events.pop(old.id, None)


def _get_manager(ctx: ToolContext) -> SubagentManager:
    mgr = getattr(ctx, "subagent_manager", None)
    if isinstance(mgr, SubagentManager):
        return mgr
    st = getattr(ctx, "state", None)
    st_mgr = getattr(st, "subagent_manager", None) if st is not None else None
    if isinstance(st_mgr, SubagentManager):
        ctx.subagent_manager = st_mgr
        return st_mgr
    mgr = SubagentManager()
    ctx.subagent_manager = mgr
    return mgr


async def _handle_subagent_spawn(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    role = str(args.get("role") or "Helper").strip()
    task = str(args.get("task") or "").strip()
    ws_path = str(args.get("workspace_path") or "").strip()
    mode = str(args.get("mode") or "tutor").strip().lower()
    isolate = bool(args.get("isolate_worktree", False))
    prov_ov = str(args.get("provider_override") or "").strip()
    mod_ov = str(args.get("model_override") or "").strip()
    eff_ov = str(args.get("effort_override") or "").strip()
    if not task:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "task must not be empty."}), summary="empty task")
    try:
        run = mgr.spawn(
            role=role,
            task=task,
            ctx=ctx,
            workspace_path=ws_path,
            mode=mode,
            isolate_worktree=isolate,
            provider_override=prov_ov,
            model_override=mod_ov,
            effort_override=eff_ov,
        )
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=str(exc))
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "subagent": run.to_dict()}, ensure_ascii=False),
        summary=f"spawned {run.id} ({run.role})",
    )


async def _handle_subagent_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    raw_limit = args.get("limit")
    limit = max(1, min(50, int(raw_limit))) if isinstance(raw_limit, int) else 20
    runs = mgr.list_runs(limit=limit)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(runs), "subagents": runs}, ensure_ascii=False),
        summary=f"{len(runs)} subagents",
    )


async def _handle_subagent_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    sid = str(args.get("subagent_id") or "").strip()
    if not sid:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "subagent_id is required."}), summary="missing id")
    run = mgr.get_run(sid)
    if run is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown subagent: {sid}"}), summary="not found")
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "subagent": run}, ensure_ascii=False),
        summary=f"{sid}: {run['status']}",
    )


async def _handle_subagent_wait(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    raw_ids = args.get("subagent_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "subagent_ids must be a non-empty list."}), summary="missing subagent_ids")
    timeout_s = max(1.0, min(900.0, float(args.get("timeout_s") or 300.0)))
    res = await mgr.wait_many([str(x) for x in raw_ids], timeout_s=timeout_s)
    return ToolResult(
        ok=bool(res.get("ok")),
        output=json.dumps(res, ensure_ascii=False),
        summary=f"waited on {len(raw_ids)} subagent(s)" + (" (timed out)" if res.get("timed_out") else ""),
    )


async def _handle_subagent_fanout(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    raw_tasks = args.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "tasks must be a non-empty list."}), summary="missing tasks")
    timeout_s = max(1.0, min(900.0, float(args.get("timeout_s") or 300.0)))
    res = await mgr.fanout([t for t in raw_tasks if isinstance(t, dict)], ctx=ctx, timeout_s=timeout_s)
    return ToolResult(
        ok=bool(res.get("ok")),
        output=json.dumps(res, ensure_ascii=False),
        summary=f"fanout completed {res.get('count', 0)} subagent(s)",
    )


async def _handle_subagent_cancel(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    sid = str(args.get("subagent_id") or "").strip()
    if not sid:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "subagent_id is required."}), summary="missing id")
    cancelled = mgr.cancel(sid)
    return ToolResult(
        ok=cancelled,
        output=json.dumps({"ok": cancelled, "subagent_id": sid}, ensure_ascii=False),
        summary=f"cancelled {sid}" if cancelled else f"{sid} not running",
    )


async def _handle_subagent_apply(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    sid = str(args.get("subagent_id") or "").strip()
    if not sid:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "subagent_id is required."}), summary="missing id")
    cleanup_after = bool(args.get("cleanup_after", True)) if args.get("cleanup_after") is not None else True
    res = await mgr.apply_worktree(sid, cleanup_after=cleanup_after)
    return ToolResult(
        ok=bool(res.get("ok")),
        output=json.dumps(res, ensure_ascii=False),
        summary=f"applied worktree from {sid}" if res.get("ok") else f"apply {sid} failed",
    )


async def _handle_subagent_cleanup(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    sid = str(args.get("subagent_id") or "").strip()
    if not sid:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "subagent_id is required."}), summary="missing id")
    res = await mgr.cleanup_worktree(sid)
    return ToolResult(
        ok=bool(res.get("ok")),
        output=json.dumps(res, ensure_ascii=False),
        summary=f"cleaned worktree for {sid}",
    )


def register_subagent_tools(registry: ToolRegistry) -> None:
    """Register parallel background subagent orchestration and worktree landing tools."""
    registry.register(
        ToolSpec(
            name="subagent_spawn",
            description=(
                "Spawn a parallel background subagent (optionally in an isolated git worktree or on a specific model/effort tier). "
                "Returns subagent_id immediately; await with subagent_wait or inspect with subagent_read."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "role": {"type": "string", "description": "Short role name (e.g. 'Code Researcher', 'Frontend Builder')."},
                    "task": {"type": "string", "description": "Clear instructions for the subagent."},
                    "workspace_path": {"type": ["string", "null"], "description": "Optional working directory path."},
                    "mode": {"type": ["string", "null"], "enum": ["tutor", "banter", None]},
                    "isolate_worktree": {"type": ["boolean", "null"], "description": "Run in an isolated git worktree whose changes persist for inspection/apply."},
                    "provider_override": {"type": ["string", "null"], "description": "Optional cloud provider override."},
                    "model_override": {"type": ["string", "null"], "description": "Optional model override (e.g. fast model for parallel research)."},
                    "effort_override": {"type": ["string", "null"], "enum": ["none", "low", "medium", "high", None]},
                },
                "required": ["role", "task"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_subagent_spawn,
            mutating=False,
            worker_allowed=True,
            source="subagents",
        )
    )
    registry.register(
        ToolSpec(
            name="subagent_list",
            description="List active and recent parallel background subagents and their statuses.",
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": ["integer", "null"], "description": "Max rows (default 20)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_subagent_list,
            mutating=False,
            worker_allowed=True,
            source="subagents",
        )
    )
    registry.register(
        ToolSpec(
            name="subagent_read",
            description="Read the current status, diff_stat, preserved worktree path, and output of a spawned subagent.",
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string", "description": "ID returned by subagent_spawn."},
                },
                "required": ["subagent_id"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_subagent_read,
            mutating=False,
            worker_allowed=True,
            source="subagents",
        )
    )
    registry.register(
        ToolSpec(
            name="subagent_wait",
            description="Await completion of one or more spawned subagents (event-driven, zero polling) and return all outputs.",
            parameters={
                "type": "object",
                "properties": {
                    "subagent_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of subagent IDs returned by subagent_spawn.",
                    },
                    "timeout_s": {"type": ["number", "null"], "description": "Max seconds to wait (default 300)."},
                },
                "required": ["subagent_ids"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_subagent_wait,
            mutating=False,
            worker_allowed=True,
            source="subagents",
        )
    )
    registry.register(
        ToolSpec(
            name="subagent_fanout",
            description=(
                "Spawn multiple parallel subagents in one shot (optionally in isolated git worktrees or custom models) "
                "and await all results within the same turn."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string"},
                                "task": {"type": "string"},
                                "workspace_path": {"type": ["string", "null"]},
                                "mode": {"type": ["string", "null"], "enum": ["tutor", "banter", None]},
                                "isolate_worktree": {"type": ["boolean", "null"]},
                                "provider_override": {"type": ["string", "null"]},
                                "model_override": {"type": ["string", "null"]},
                                "effort_override": {"type": ["string", "null"], "enum": ["none", "low", "medium", "high", None]},
                            },
                            "required": ["role", "task"],
                        },
                        "description": "Parallel subagent tasks to execute concurrently.",
                    },
                    "timeout_s": {"type": ["number", "null"], "description": "Max seconds to await all tasks (default 300)."},
                },
                "required": ["tasks"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_subagent_fanout,
            mutating=False,
            worker_allowed=True,
            source="subagents",
        )
    )
    registry.register(
        ToolSpec(
            name="subagent_apply",
            description="Apply file changes from a completed isolated-worktree subagent (`isolate_worktree=True`) onto the main workspace via 3-way git apply.",
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string", "description": "ID of the completed worktree subagent."},
                    "cleanup_after": {"type": ["boolean", "null"], "description": "Remove the temporary worktree after clean apply (default true)."},
                },
                "required": ["subagent_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_subagent_apply,
            mutating=True,
            worker_allowed=False,
            source="subagents",
        )
    )
    registry.register(
        ToolSpec(
            name="subagent_cleanup",
            description="Discard and remove a preserved temporary git worktree created by a subagent.",
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string", "description": "ID of the subagent whose worktree should be deleted."},
                },
                "required": ["subagent_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_subagent_cleanup,
            mutating=True,
            worker_allowed=False,
            source="subagents",
        )
    )
    registry.register(
        ToolSpec(
            name="subagent_cancel",
            description="Cancel a running background subagent.",
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string", "description": "ID of the running subagent to cancel."},
                },
                "required": ["subagent_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_subagent_cancel,
            mutating=False,
            worker_allowed=True,
            source="subagents",
        )
    )
