from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from core.bus import Event
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)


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
        }


class SubagentManager:
    """Spawns and tracks bounded parallel background subagents with live bus events."""

    def __init__(self, *, max_concurrent: int = 4, max_history: int = 50) -> None:
        self._max_concurrent = max(1, int(max_concurrent))
        self._max_history = max(10, int(max_history))
        self._runs: dict[str, SubagentRun] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        ordered = sorted(self._runs.values(), key=lambda r: r.created_at, reverse=True)
        return [r.to_dict() for r in ordered[: max(1, int(limit))]]

    def get_run(self, subagent_id: str) -> dict[str, Any] | None:
        run = self._runs.get(str(subagent_id or "").strip())
        return run.to_dict() if run is not None else None

    def active_count(self) -> int:
        return sum(1 for r in self._runs.values() if r.status == "running")

    def spawn(
        self,
        *,
        role: str,
        task: str,
        ctx: ToolContext,
        workspace_path: str = "",
        mode: str = "tutor",
        thread_id: str | None = None,
    ) -> SubagentRun:
        if self.active_count() >= self._max_concurrent:
            raise RuntimeError(f"Maximum concurrent subagents ({self._max_concurrent}) already running.")
        if ctx.brain is None or ctx.registry is None:
            raise RuntimeError("Brain or ToolRegistry unavailable for subagent execution.")

        sub_id = f"sub_{uuid.uuid4().hex[:8]}"
        clean_role = str(role or "Assistant Worker").strip()[:60] or "Assistant Worker"
        clean_task = str(task or "").strip()
        if not clean_task:
            raise ValueError("Subagent task must not be empty.")
        eff_tid = str(thread_id or getattr(ctx, "thread_id", "default") or "default").strip() or "default"

        run = SubagentRun(
            id=sub_id,
            role=clean_role,
            task=clean_task,
            workspace_path=str(workspace_path or getattr(ctx, "active_workspace_path", "") or "").strip(),
            thread_id=eff_tid,
        )
        self._runs[sub_id] = run
        self._prune_old()

        async def _runner() -> None:
            from core.brain import BrainContext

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

            sub_tool_ctx = ToolContext(
                bus=ctx.bus,
                state=ctx.state,
                memory=ctx.memory,
                brain=ctx.brain,
                config=dict(ctx.config),
                global_config=dict(ctx.global_config),
                workspace_manager=ctx.workspace_manager,
                worker=ctx.worker,
                mcp_manager=ctx.mcp_manager,
                registry=ctx.registry,
                rsi_orchestrator=ctx.rsi_orchestrator,
                rsi_deployer=ctx.rsi_deployer,
                project_orchestrator=ctx.project_orchestrator,
                trigger_source="worker",
                allow_screen_peek=False,
                browser_bridge=ctx.browser_bridge,
                scheduler=ctx.scheduler,
                voice_engine=None,
                trust_mode=getattr(ctx, "trust_mode", "full_auto"),
                subagent_manager=self,
                automation_engine=getattr(ctx, "automation_engine", None),
                skill_manager=getattr(ctx, "skill_manager", None),
                active_workspace_path=run.workspace_path,
                thread_id=eff_tid,
            )
            prompt = (
                f"[SUBAGENT ROLE: {clean_role}]\n"
                "Complete the delegated task thoroughly and return a concise, factual summary of findings and actions.\n\n"
                f"Task:\n{clean_task}"
            )
            bctx = BrainContext(
                surface="chat_window",
                workspace_path=run.workspace_path,
                trust_mode=sub_tool_ctx.trust_mode,
                actions_allowed=False,
                lookup_allowed=False,
                screen_peek_allowed=False,
                thread_id=eff_tid,
            )
            try:
                resp = await ctx.brain.respond_with_tools(
                    prompt,
                    context=bctx,
                    registry=ctx.registry,
                    tool_ctx=sub_tool_ctx,
                    mode="tutor" if str(mode).strip().lower() != "banter" else "banter",
                    allow_tools=True,
                    is_user_reply=False,
                    is_worker=True,
                    scope="agent",
                    max_steps=12,
                    max_calls=24,
                )
                run.output = str(resp.bubble or resp.raw_text or "").strip()
                run.tool_calls = int(resp.tool_calls_executed or 0)
                run.provider = str(resp.provider or "")
                run.model = str(resp.model or "")
                if resp.error:
                    run.status = "failed"
                    run.error = str(resp.error)
                else:
                    run.status = "completed"
            except asyncio.CancelledError:
                run.status = "cancelled"
                run.error = "Cancelled by user or coordinator."
                raise
            except Exception as exc:
                logger.warning("Subagent %s (%s) failed: %s", sub_id, clean_role, exc, exc_info=True)
                run.status = "failed"
                run.error = f"{type(exc).__name__}: {exc}"
            finally:
                run.finished_at = time.time()
                self._tasks.pop(sub_id, None)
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
            (r for r in self._runs.values() if r.status != "running"),
            key=lambda r: r.created_at,
        )
        while len(self._runs) > self._max_history and finished:
            old = finished.pop(0)
            self._runs.pop(old.id, None)


def _get_manager(ctx: ToolContext) -> SubagentManager:
    mgr = getattr(ctx, "subagent_manager", None)
    if isinstance(mgr, SubagentManager):
        return mgr
    mgr = SubagentManager()
    ctx.subagent_manager = mgr
    return mgr


async def _handle_subagent_spawn(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_manager(ctx)
    role = str(args.get("role") or "Helper").strip()
    task = str(args.get("task") or "").strip()
    ws_path = str(args.get("workspace_path") or "").strip()
    mode = str(args.get("mode") or "tutor").strip().lower()
    if not task:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "task must not be empty."}), summary="empty task")
    try:
        run = mgr.spawn(role=role, task=task, ctx=ctx, workspace_path=ws_path, mode=mode)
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


def register_subagent_tools(registry: ToolRegistry) -> None:
    """Register parallel background subagent orchestration tools."""
    registry.register(
        ToolSpec(
            name="subagent_spawn",
            description=(
                "Spawn a parallel background subagent to research, inspect logs/files, or run checks concurrently. "
                "Returns subagent_id immediately; inspect with subagent_read."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "role": {"type": "string", "description": "Short role name (e.g. 'Code Researcher', 'Log Analyst')."},
                    "task": {"type": "string", "description": "Clear instructions for the subagent."},
                    "workspace_path": {"type": ["string", "null"], "description": "Optional working directory path."},
                    "mode": {"type": ["string", "null"], "enum": ["tutor", "banter", None]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_subagent_spawn,
            mutating=False,
            worker_allowed=False,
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
            worker_allowed=False,
            source="subagents",
        )
    )
    registry.register(
        ToolSpec(
            name="subagent_read",
            description="Read the current status and final output of a spawned subagent.",
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string", "description": "ID returned by subagent_spawn."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_subagent_read,
            mutating=False,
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
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_subagent_cancel,
            mutating=False,
            worker_allowed=False,
            source="subagents",
        )
    )
