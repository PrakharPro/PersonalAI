from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any
import uuid

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.team")

VALID_TEAM_MODES: tuple[str, ...] = ("parallel_swarm", "pipeline", "debate_review")


@dataclass(frozen=True, slots=True)
class TeamRoleSpec:
    role: str
    title: str
    model_tier: str = "agent"  # "fast" | "agent" | "deep"
    effort: str = "medium"
    isolate_worktree: bool = False
    system_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "title": self.title,
            "model_tier": self.model_tier,
            "effort": self.effort,
            "isolate_worktree": self.isolate_worktree,
            "system_hint": self.system_hint,
        }


TEAM_ROLE_PRESETS: dict[str, TeamRoleSpec] = {
    "researcher": TeamRoleSpec(
        role="researcher",
        title="Research Specialist",
        model_tier="fast",
        effort="low",
        isolate_worktree=False,
        system_hint="Gather verified facts, file locations, docs, and technical context quickly and concisely.",
    ),
    "architect": TeamRoleSpec(
        role="architect",
        title="Principal Architect",
        model_tier="deep",
        effort="high",
        isolate_worktree=False,
        system_hint="Design clean, minimal, high-leverage system architectures, interfaces, and concrete execution plans.",
    ),
    "coder": TeamRoleSpec(
        role="coder",
        title="Implementation Engineer",
        model_tier="agent",
        effort="medium",
        isolate_worktree=True,
        system_hint="Implement production-ready code cleanly with minimal churn and run targeted verification.",
    ),
    "reviewer": TeamRoleSpec(
        role="reviewer",
        title="Staff Code Reviewer",
        model_tier="deep",
        effort="high",
        isolate_worktree=False,
        system_hint="Critique bugs, edge cases, regressions, and architectural gaps directly with concrete fixes.",
    ),
    "tester": TeamRoleSpec(
        role="tester",
        title="QA & Verification Engineer",
        model_tier="agent",
        effort="medium",
        isolate_worktree=False,
        system_hint="Write and run rigorous automated tests covering happy paths, regressions, and edge cases.",
    ),
    "designer": TeamRoleSpec(
        role="designer",
        title="Product & UI Designer",
        model_tier="agent",
        effort="medium",
        isolate_worktree=False,
        system_hint="Craft high-contrast, modern, polished user experiences and crisp visual/interaction specs.",
    ),
}


@dataclass(slots=True)
class TeamBoardMessage:
    seq: int
    author: str
    role: str
    content: str
    created_at: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "author": self.author,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


@dataclass(slots=True)
class TeamMember:
    name: str
    role: str
    title: str
    model_tier: str = "agent"
    effort: str = "medium"
    isolate_worktree: bool = False
    status: str = "pending"  # pending | running | completed | failed | cancelled
    subagent_id: str = ""
    summary: str = ""
    output: str = ""
    error: str = ""
    worktree_path: str = ""
    branch_name: str = ""
    worktree_preserved: bool = False
    changed_files: list[str] = field(default_factory=list)
    diff_stat: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "title": self.title,
            "model_tier": self.model_tier,
            "effort": self.effort,
            "isolate_worktree": self.isolate_worktree,
            "status": self.status,
            "subagent_id": self.subagent_id,
            "summary": self.summary,
            "output": self.output,
            "error": self.error,
            "worktree_path": self.worktree_path,
            "branch_name": self.branch_name,
            "worktree_preserved": self.worktree_preserved,
            "changed_files": list(self.changed_files),
            "diff_stat": self.diff_stat,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass(slots=True)
class TeamRun:
    id: str
    goal: str
    mode: str
    workspace_path: str = ""
    thread_id: str = "default"
    status: str = "running"  # running | completed | failed | cancelled
    members: list[TeamMember] = field(default_factory=list)
    board: list[TeamBoardMessage] = field(default_factory=list)
    final_output: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "goal": self.goal,
            "mode": self.mode,
            "workspace_path": self.workspace_path,
            "thread_id": self.thread_id,
            "status": self.status,
            "members": [m.to_dict() for m in self.members],
            "board": [b.to_dict() for b in self.board],
            "final_output": self.final_output,
            "error": self.error,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


MemberRunnerFn = Callable[[TeamRun, TeamMember, str], Awaitable[dict[str, Any]]]


def _resolve_role_spec(raw: Any) -> TeamRoleSpec:
    if isinstance(raw, TeamRoleSpec):
        return raw
    if isinstance(raw, Mapping):
        base_name = str(raw.get("role") or raw.get("name") or "coder").strip().lower()
        base = TEAM_ROLE_PRESETS.get(base_name)
        return TeamRoleSpec(
            role=base_name or "specialist",
            title=str(raw.get("title") or (base.title if base else base_name.title())),
            model_tier=str(raw.get("model_tier") or (base.model_tier if base else "agent")).strip().lower(),
            effort=str(raw.get("effort") or (base.effort if base else "medium")).strip().lower(),
            isolate_worktree=bool(raw.get("isolate_worktree", base.isolate_worktree if base else False)),
            system_hint=str(raw.get("system_hint") or (base.system_hint if base else "")),
        )
    key = str(raw or "").strip().lower()
    if key in TEAM_ROLE_PRESETS:
        return TEAM_ROLE_PRESETS[key]
    clean = key or "specialist"
    return TeamRoleSpec(role=clean, title=clean.replace("_", " ").title())


def _default_roles_for_mode(mode: str) -> list[TeamRoleSpec]:
    if mode == "pipeline":
        return [TEAM_ROLE_PRESETS["architect"], TEAM_ROLE_PRESETS["coder"], TEAM_ROLE_PRESETS["tester"]]
    if mode == "debate_review":
        return [TEAM_ROLE_PRESETS["coder"], TEAM_ROLE_PRESETS["reviewer"]]
    return [TEAM_ROLE_PRESETS["researcher"], TEAM_ROLE_PRESETS["architect"], TEAM_ROLE_PRESETS["coder"]]


def _compact_summary(text: str, max_len: int = 200) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 3].rstrip() + "..."


class TeamCoordinator:
    """Native multi-specialist team/swarm orchestrator with shared board and live EventBus telemetry."""

    def __init__(
        self,
        *,
        bus: Any = None,
        subagent_manager: Any = None,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        state: Any = None,
        memory: Any = None,
        member_runner: MemberRunnerFn | None = None,
        max_history: int = 60,
    ) -> None:
        self._bus = bus
        self._subagent_manager = subagent_manager
        self._brain = brain
        self._registry = registry
        self._state = state
        self._memory = memory
        self._member_runner = member_runner
        self._max_history = max(10, int(max_history))
        self._runs: dict[str, TeamRun] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._done_events: dict[str, asyncio.Event] = {}

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="team", priority=priority)
        if hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self._bus, "publish"):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._bus.publish(ev))
            except Exception:
                pass

    def _prune_old(self) -> None:
        if len(self._runs) <= self._max_history:
            return
        finished = sorted(
            (r for r in self._runs.values() if r.status != "running"),
            key=lambda r: r.created_at,
        )
        for r in finished[: max(0, len(self._runs) - self._max_history)]:
            self._runs.pop(r.id, None)
            self._done_events.pop(r.id, None)

    def _post_board(
        self,
        run: TeamRun,
        *,
        author: str,
        role: str,
        content: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> TeamBoardMessage:
        msg = TeamBoardMessage(
            seq=len(run.board) + 1,
            author=author,
            role=role,
            content=str(content or "").strip(),
            metadata=dict(metadata or {}),
        )
        run.board.append(msg)
        self._emit(
            "team.board.post",
            {
                "run_id": run.id,
                "thread_id": run.thread_id,
                **msg.to_dict(),
            },
        )
        return msg

    def _emit_member_update(self, run: TeamRun, member: TeamMember) -> None:
        self._emit(
            "team.member.update",
            {
                "run_id": run.id,
                "thread_id": run.thread_id,
                "member_name": member.name,
                "role": member.role,
                "title": member.title,
                "status": member.status,
                "subagent_id": member.subagent_id,
                "summary": member.summary,
                "worktree_path": member.worktree_path,
                "changed_files": list(member.changed_files),
                "diff_stat": member.diff_stat,
                "error": member.error,
            },
        )

    def _resolve_tier_model(self, model_tier: str) -> str:
        brain = self._brain
        if brain is None or not hasattr(brain, "config"):
            return ""
        try:
            from core.providers import resolve_provider_tier_model

            primary = str(getattr(brain.config, "primary_provider", "deepseek") or "deepseek").strip().lower()
            tier_map = {"fast": "fast", "agent": "agent", "deep": "deep"}
            return resolve_provider_tier_model(
                primary,
                tier=tier_map.get(model_tier, "agent"),
                brain_config=brain.config,
            )
        except Exception:
            return ""

    async def _run_member_via_subagent(
        self,
        run: TeamRun,
        member: TeamMember,
        prompt: str,
        tool_ctx: ToolContext | None,
    ) -> dict[str, Any]:
        if self._member_runner is not None:
            return await self._member_runner(run, member, prompt)

        mgr = self._subagent_manager or (getattr(self._state, "subagent_manager", None) if self._state is not None else None)
        if mgr is not None and (tool_ctx is not None or (self._brain is not None and self._registry is not None)):
            eff_ctx = tool_ctx or ToolContext(
                state=self._state,
                memory=self._memory,
                brain=self._brain,
                bus=self._bus,
                registry=self._registry,
                subagent_manager=mgr,
                active_workspace_path=run.workspace_path,
                thread_id=run.thread_id,
            )
            model_ov = self._resolve_tier_model(member.model_tier)
            sub_run = mgr.spawn(
                role=f"{member.title} ({member.name})",
                task=prompt,
                ctx=eff_ctx,
                workspace_path=run.workspace_path,
                mode="tutor",
                thread_id=run.thread_id,
                isolate_worktree=bool(member.isolate_worktree and run.workspace_path),
                model_override=model_ov,
                effort_override=member.effort,
            )
            member.subagent_id = sub_run.id
            self._emit_member_update(run, member)
            wait_res = await mgr.wait_many([sub_run.id], timeout_s=600.0)
            info = (wait_res.get("subagents") or [None])[0] or mgr.get_run(sub_run.id) or {}
            return {
                "ok": info.get("status") == "completed",
                "output": str(info.get("output") or ""),
                "error": str(info.get("error") or ""),
                "worktree_path": str(info.get("worktree_path") or ""),
                "branch_name": str(info.get("branch_name") or ""),
                "worktree_preserved": bool(info.get("worktree_preserved", False)),
                "changed_files": list(info.get("changed_files") or []),
                "diff_stat": str(info.get("diff_stat") or ""),
            }

        if self._brain is not None and hasattr(self._brain, "respond"):
            from core.brain import BrainContext

            resp = await self._brain.respond(
                prompt,
                context=BrainContext(
                    surface="chat_window",
                    thread_id=f"team_{run.id}_{member.name}",
                    workspace_path=run.workspace_path,
                    effort_override=member.effort,
                ),
                mode="tutor",
                is_user_reply=False,
            )
            return {
                "ok": not bool(getattr(resp, "error", "")),
                "output": str(getattr(resp, "bubble", "") or getattr(resp, "raw_text", "")),
                "error": str(getattr(resp, "error", "") or ""),
            }

        raise RuntimeError("No SubagentManager, HybridBrain, or member_runner configured for TeamCoordinator.")

    async def _execute_member(
        self,
        run: TeamRun,
        member: TeamMember,
        prompt: str,
        tool_ctx: ToolContext | None,
    ) -> TeamMember:
        member.status = "running"
        member.started_at = time.time()
        member.summary = f"Working on {member.role} slice..."
        self._emit_member_update(run, member)
        try:
            res = await self._run_member_via_subagent(run, member, prompt, tool_ctx)
            member.output = str(res.get("output") or "").strip()
            member.error = str(res.get("error") or "").strip()
            member.worktree_path = str(res.get("worktree_path") or "")
            member.branch_name = str(res.get("branch_name") or "")
            member.worktree_preserved = bool(res.get("worktree_preserved", False))
            member.changed_files = [str(f) for f in (res.get("changed_files") or [])]
            member.diff_stat = str(res.get("diff_stat") or "")
            ok = bool(res.get("ok", not bool(member.error)))
            member.status = "completed" if ok else "failed"
            member.summary = _compact_summary(member.output or member.error or "Done.")
        except asyncio.CancelledError:
            member.status = "cancelled"
            member.error = "Cancelled"
            member.summary = "Cancelled"
            self._emit_member_update(run, member)
            raise
        except Exception as exc:
            member.status = "failed"
            member.error = f"{type(exc).__name__}: {exc}"
            member.summary = _compact_summary(member.error)
        finally:
            member.finished_at = time.time()
            self._emit_member_update(run, member)

        self._post_board(
            run,
            author=member.name,
            role=member.role,
            content=member.output if member.status == "completed" else f"[FAILED] {member.error}",
            metadata={
                "status": member.status,
                "changed_files": list(member.changed_files),
                "worktree_path": member.worktree_path,
            },
        )
        return member

    def _format_board_context(self, run: TeamRun) -> str:
        if not run.board:
            return "(empty)"
        lines: list[str] = []
        for msg in run.board:
            files = msg.metadata.get("changed_files") if isinstance(msg.metadata, Mapping) else None
            file_note = f" [files: {', '.join(files)}]" if files else ""
            lines.append(f"#{msg.seq} @{msg.author} ({msg.role}){file_note}:\n{msg.content}")
        return "\n\n---\n\n".join(lines)

    async def start_team(
        self,
        goal: str,
        *,
        mode: str = "parallel_swarm",
        roles: Sequence[Any] | None = None,
        workspace_path: str | None = None,
        thread_id: str = "default",
        wait: bool = False,
        tool_ctx: ToolContext | None = None,
    ) -> TeamRun:
        clean_goal = str(goal or "").strip()
        if not clean_goal:
            raise ValueError("Team goal must not be empty.")
        clean_mode = str(mode or "parallel_swarm").strip().lower()
        if clean_mode not in VALID_TEAM_MODES:
            raise ValueError(f"Invalid team mode {mode!r}; expected one of: {', '.join(VALID_TEAM_MODES)}")

        specs = [_resolve_role_spec(r) for r in roles] if roles else _default_roles_for_mode(clean_mode)
        if clean_mode == "debate_review" and len(specs) < 2:
            specs = _default_roles_for_mode("debate_review")

        counts: dict[str, int] = {}
        members: list[TeamMember] = []
        for sp in specs:
            counts[sp.role] = counts.get(sp.role, 0) + 1
            suffix = f"-{counts[sp.role]}" if sum(1 for x in specs if x.role == sp.role) > 1 else ""
            members.append(
                TeamMember(
                    name=f"{sp.role}{suffix}",
                    role=sp.role,
                    title=sp.title,
                    model_tier=sp.model_tier,
                    effort=sp.effort,
                    isolate_worktree=sp.isolate_worktree,
                )
            )

        run_id = f"team_{uuid.uuid4().hex[:8]}"
        eff_ws = str(workspace_path or (getattr(tool_ctx, "active_workspace_path", "") if tool_ctx else "") or "").strip()
        eff_tid = str(thread_id or (getattr(tool_ctx, "thread_id", "default") if tool_ctx else "default") or "default").strip() or "default"

        run = TeamRun(
            id=run_id,
            goal=clean_goal,
            mode=clean_mode,
            workspace_path=eff_ws,
            thread_id=eff_tid,
            members=members,
        )
        self._runs[run_id] = run
        done_ev = asyncio.Event()
        self._done_events[run_id] = done_ev
        self._prune_old()

        self._emit("team.run.started", run.to_dict(), priority=Priority.HIGH)
        self._post_board(run, author="coordinator", role="coordinator", content=f"Goal ({clean_mode}): {clean_goal}")

        async def _orchestrate() -> None:
            try:
                if clean_mode == "parallel_swarm":
                    await self._run_parallel_swarm(run, specs, tool_ctx)
                elif clean_mode == "pipeline":
                    await self._run_pipeline(run, specs, tool_ctx)
                else:
                    await self._run_debate_review(run, specs, tool_ctx)
                if run.status == "running":
                    any_ok = any(m.status == "completed" for m in run.members)
                    run.status = "completed" if any_ok else "failed"
                    if not run.final_output:
                        completed_outputs = [f"### {m.title} (`{m.name}`)\n{m.output}" for m in run.members if m.output]
                        run.final_output = "\n\n".join(completed_outputs) or run.error or "Team completed."
            except asyncio.CancelledError:
                run.status = "cancelled"
                run.error = "Team run cancelled."
                for m in run.members:
                    if m.status in ("pending", "running"):
                        m.status = "cancelled"
                        self._emit_member_update(run, m)
                raise
            except Exception as exc:
                logger.warning("Team run %s failed: %s", run.id, exc, exc_info=True)
                run.status = "failed"
                run.error = f"{type(exc).__name__}: {exc}"
            finally:
                run.finished_at = time.time()
                self._tasks.pop(run.id, None)
                done_ev.set()
                self._emit("team.run.finished", run.to_dict(), priority=Priority.HIGH)

        task = asyncio.create_task(_orchestrate(), name=f"team:{run_id}")
        self._tasks[run_id] = task
        if wait:
            try:
                await task
            except asyncio.CancelledError:
                pass
        return run

    async def _run_parallel_swarm(
        self,
        run: TeamRun,
        specs: Sequence[TeamRoleSpec],
        tool_ctx: ToolContext | None,
    ) -> None:
        spec_by_name = {m.name: sp for m, sp in zip(run.members, specs)}
        coros = []
        for member in run.members:
            sp = spec_by_name[member.name]
            brief = (
                f"[Team Swarm Run {run.id} — Role: {member.title} (@{member.name})]\n"
                f"Goal: {run.goal}\n"
                f"Role Guidance: {sp.system_hint or 'Deliver your specialist contribution clearly.'}\n"
                "Produce concise, concrete, directly actionable findings or code changes."
            )
            coros.append(self._execute_member(run, member, brief, tool_ctx))
        await asyncio.gather(*coros)

        # Final synthesizer/reviewer pass reading all board posts
        synth_spec = TEAM_ROLE_PRESETS["reviewer"]
        synth_member = TeamMember(
            name="synthesizer",
            role="reviewer",
            title="Team Synthesizer & Reviewer",
            model_tier=synth_spec.model_tier,
            effort=synth_spec.effort,
            isolate_worktree=False,
        )
        run.members.append(synth_member)
        synth_prompt = (
            f"[Team Swarm Final Synthesis — Run {run.id}]\n"
            f"Original Goal: {run.goal}\n\n"
            f"Shared Team Board Deliverables:\n{self._format_board_context(run)}\n\n"
            "Synthesize the specialists' work into one unified, authoritative final answer. "
            "Highlight any conflicts, preserved worktrees/changed files, and next actions."
        )
        await self._execute_member(run, synth_member, synth_prompt, tool_ctx)
        if synth_member.status == "completed" and synth_member.output:
            run.final_output = synth_member.output

    async def _run_pipeline(
        self,
        run: TeamRun,
        specs: Sequence[TeamRoleSpec],
        tool_ctx: ToolContext | None,
    ) -> None:
        prev_output = ""
        accumulated_files: list[str] = []
        for idx, (member, sp) in enumerate(zip(run.members, specs), start=1):
            handoff = ""
            if prev_output:
                files_line = f"\nChanged files so far: {', '.join(accumulated_files)}" if accumulated_files else ""
                handoff = f"\n\nPrevious Stage Output:{files_line}\n{prev_output}\n"
            brief = (
                f"[Team Pipeline Run {run.id} — Stage {idx}/{len(run.members)}: {member.title} (@{member.name})]\n"
                f"Overall Goal: {run.goal}\n"
                f"Stage Guidance: {sp.system_hint or 'Complete this stage and hand off clean artifacts.'}"
                f"{handoff}"
            )
            await self._execute_member(run, member, brief, tool_ctx)
            if member.changed_files:
                for cf in member.changed_files:
                    if cf not in accumulated_files:
                        accumulated_files.append(cf)
            if member.status != "completed":
                run.status = "failed"
                run.error = f"Pipeline stage {member.name} failed: {member.error}"
                return
            prev_output = member.output
        run.final_output = prev_output

    async def _run_debate_review(
        self,
        run: TeamRun,
        specs: Sequence[TeamRoleSpec],
        tool_ctx: ToolContext | None,
    ) -> None:
        builder = run.members[0]
        reviewer = run.members[1]
        builder_spec = specs[0]
        reviewer_spec = specs[1]

        # Round 1: Builder proposes/implements solution
        r1_prompt = (
            f"[Debate-Review Run {run.id} — Round 1 Builder (@{builder.name})]\n"
            f"Goal: {run.goal}\n"
            f"Guidance: {builder_spec.system_hint}"
        )
        await self._execute_member(run, builder, r1_prompt, tool_ctx)
        if builder.status != "completed":
            run.status = "failed"
            run.error = f"Builder round 1 failed: {builder.error}"
            return

        # Round 1: Reviewer critiques builder output
        critique_prompt = (
            f"[Debate-Review Run {run.id} — Round 1 Critique (@{reviewer.name})]\n"
            f"Goal: {run.goal}\n"
            f"Guidance: {reviewer_spec.system_hint}\n\n"
            f"Builder Proposal / Changes (files={builder.changed_files}):\n{builder.output}\n\n"
            "Identify concrete bugs, edge cases, missing tests, or improvements."
        )
        await self._execute_member(run, reviewer, critique_prompt, tool_ctx)

        # Round 2: Builder applies fixes based on reviewer critique
        builder_r2 = TeamMember(
            name=f"{builder.name}-r2",
            role=builder.role,
            title=f"{builder.title} (Round 2 Revision)",
            model_tier=builder.model_tier,
            effort=builder.effort,
            isolate_worktree=builder.isolate_worktree,
        )
        run.members.append(builder_r2)
        r2_prompt = (
            f"[Debate-Review Run {run.id} — Round 2 Revision (@{builder_r2.name})]\n"
            f"Goal: {run.goal}\n\n"
            f"Your Round 1 Deliverable:\n{builder.output}\n\n"
            f"Reviewer Critique:\n{reviewer.output or reviewer.error}\n\n"
            "Address every valid critique and produce the final refined solution."
        )
        await self._execute_member(run, builder_r2, r2_prompt, tool_ctx)
        run.final_output = builder_r2.output or builder.output

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        run = self._runs.get(str(run_id or "").strip())
        return run.to_dict() if run is not None else None

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        ordered = sorted(self._runs.values(), key=lambda r: r.created_at, reverse=True)
        return [r.to_dict() for r in ordered[: max(1, int(limit))]]

    def get_board(self, run_id: str) -> list[dict[str, Any]]:
        run = self._runs.get(str(run_id or "").strip())
        if run is None:
            return []
        return [m.to_dict() for m in run.board]

    def cancel_run(self, run_id: str) -> bool:
        rid = str(run_id or "").strip()
        run = self._runs.get(rid)
        if run is None:
            return False
        mgr = self._subagent_manager or (getattr(self._state, "subagent_manager", None) if self._state is not None else None)
        if mgr is not None and hasattr(mgr, "cancel"):
            for m in run.members:
                if m.subagent_id and m.status == "running":
                    try:
                        mgr.cancel(m.subagent_id)
                    except Exception:
                        pass
        task = self._tasks.get(rid)
        if task is not None and not task.done():
            task.cancel()
            return True
        if run.status == "running":
            run.status = "cancelled"
            run.finished_at = time.time()
            ev = self._done_events.get(rid)
            if ev is not None:
                ev.set()
            return True
        return False

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


def register_team_tools(registry: ToolRegistry, coordinator: TeamCoordinator | None = None) -> None:
    """Register `team_run` and `team_inspect` on `ToolRegistry`."""

    def _resolve_coord(ctx: ToolContext) -> TeamCoordinator | None:
        if coordinator is not None:
            return coordinator
        if ctx.state is not None:
            cand = getattr(ctx.state, "team_coordinator", None)
            if isinstance(cand, TeamCoordinator):
                return cand
        return None

    async def _handle_team_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        coord = _resolve_coord(ctx)
        if coord is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "TeamCoordinator unavailable."}), summary="team unavailable")
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "goal is required."}), summary="empty goal")
        mode = str(args.get("mode") or "parallel_swarm").strip().lower()
        roles = args.get("roles")
        wait = bool(args.get("wait", False))
        ws = str(args.get("workspace_path") or ctx.active_workspace_path or "").strip()
        try:
            run = await coord.start_team(
                goal,
                mode=mode,
                roles=roles if isinstance(roles, list) else None,
                workspace_path=ws,
                thread_id=ctx.thread_id,
                wait=wait,
                tool_ctx=ctx,
            )
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="team_run error")
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "run": run.to_dict()}, ensure_ascii=False),
            summary=f"team {run.id} ({run.mode}, {run.status})",
        )

    async def _handle_team_inspect(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        coord = _resolve_coord(ctx)
        if coord is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "TeamCoordinator unavailable."}), summary="team unavailable")
        action = str(args.get("action") or "list").strip().lower()
        run_id = str(args.get("run_id") or "").strip()
        if action == "list":
            limit = int(args.get("limit") or 20)
            runs = coord.list_runs(limit=limit)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "runs": runs}, ensure_ascii=False), summary=f"{len(runs)} team runs")
        if action == "status":
            run = coord.get_run(run_id)
            if run is None:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown team run: {run_id}"}), summary="not found")
            return ToolResult(ok=True, output=json.dumps({"ok": True, "run": run}, ensure_ascii=False), summary=f"{run_id}: {run['status']}")
        if action == "board":
            run = coord.get_run(run_id)
            if run is None:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown team run: {run_id}"}), summary="not found")
            board = coord.get_board(run_id)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "run_id": run_id, "board": board}, ensure_ascii=False), summary=f"{len(board)} board posts")
        if action == "cancel":
            cancelled = coord.cancel_run(run_id)
            return ToolResult(ok=cancelled, output=json.dumps({"ok": cancelled, "run_id": run_id}), summary=f"cancel {run_id}: {cancelled}")
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown action: {action}"}), summary="invalid action")

    registry.register(
        ToolSpec(
            name="team_run",
            description=(
                "Launch a multi-specialist AI team with shared message board and live progress. "
                "Modes: parallel_swarm (concurrent specialists + final synthesis), pipeline (staged handoff), "
                "debate_review (builder -> reviewer critique -> builder revision). "
                "Built-in roles: researcher, architect, coder, reviewer, tester, designer."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "Objective for the specialist team."},
                    "mode": {"type": "string", "enum": list(VALID_TEAM_MODES), "description": "Orchestration mode."},
                    "roles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional specialist role list (e.g. ['researcher','architect','coder']).",
                    },
                    "workspace_path": {"type": "string", "description": "Optional workspace path."},
                    "wait": {"type": "boolean", "description": "Wait for team completion before returning (default false)."},
                },
                "required": ["goal"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_team_run,
            source="builtin",
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="team_inspect",
            description="Inspect, read the shared message board, list, or cancel multi-agent team runs.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["status", "list", "board", "cancel"]},
                    "run_id": {"type": "string", "description": "Team run ID (required for status/board/cancel)."},
                    "limit": {"type": "integer", "description": "Max runs for list action."},
                },
                "required": ["action"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_team_inspect,
            source="builtin",
            worker_allowed=True,
        )
    )
