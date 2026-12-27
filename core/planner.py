from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import time
from typing import Any
import uuid

from core.belief_graph import BeliefGraph
from core.bus import Event, Priority
from core.cognition import plan_fanout_executor
from core.cognition.code_world_model import simulate_goal_plan_execution, simulate_plan
from core.cognition.counterfactual_simulator import simulate_edit_impact
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.planner")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GOAL_PLANS_PATH = PROJECT_ROOT / "data" / "goal_plans.json"

VALID_PLAN_STATUSES: tuple[str, ...] = ("draft", "running", "paused", "completed", "failed")
VALID_TASK_STATUSES: tuple[str, ...] = ("pending", "running", "completed", "failed", "skipped")

TaskRunnerFn = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
MilestoneVerifierFn = Callable[[dict[str, Any], dict[str, Any]], Awaitable[tuple[bool, str]]]


@dataclass(slots=True)
class PlanTask:
    id: str
    title: str
    prompt: str
    depends_on: list[str] = field(default_factory=list)
    status: str = "pending"
    attempts: int = 0
    max_retries: int = 1
    output_preview: str = ""
    error: str = ""
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "prompt": self.prompt,
            "depends_on": list(self.depends_on),
            "status": self.status,
            "attempts": self.attempts,
            "max_retries": self.max_retries,
            "output_preview": self.output_preview,
            "error": self.error,
            "duration_ms": self.duration_ms,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, index: int = 0) -> PlanTask:
        tid = str(raw.get("id") or f"t_{index + 1}").strip() or f"t_{index + 1}"
        st = str(raw.get("status") or "pending").strip().lower()
        if st not in VALID_TASK_STATUSES:
            st = "pending"
        deps = [str(d).strip() for d in (raw.get("depends_on") or []) if str(d).strip()]
        return cls(
            id=tid,
            title=str(raw.get("title") or tid).strip() or tid,
            prompt=str(raw.get("prompt") or raw.get("title") or "").strip(),
            depends_on=deps,
            status=st,
            attempts=max(0, int(raw.get("attempts") or 0)),
            max_retries=max(0, int(raw.get("max_retries") if raw.get("max_retries") is not None else 1)),
            output_preview=str(raw.get("output_preview") or ""),
            error=str(raw.get("error") or ""),
            duration_ms=max(0, int(raw.get("duration_ms") or 0)),
        )


@dataclass(slots=True)
class PlanMilestone:
    id: str
    title: str
    acceptance_criteria: str = ""
    status: str = "pending"
    tasks: list[PlanTask] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "acceptance_criteria": self.acceptance_criteria,
            "status": self.status,
            "tasks": [t.to_dict() for t in self.tasks],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, index: int = 0) -> PlanMilestone:
        mid = str(raw.get("id") or f"m_{index + 1}").strip() or f"m_{index + 1}"
        raw_tasks = raw.get("tasks") if isinstance(raw.get("tasks"), list) else []
        tasks = [PlanTask.from_dict(t, index=i) for i, t in enumerate(raw_tasks) if isinstance(t, Mapping)]
        return cls(
            id=mid,
            title=str(raw.get("title") or f"Milestone {index + 1}").strip(),
            acceptance_criteria=str(raw.get("acceptance_criteria") or "").strip(),
            status=str(raw.get("status") or "pending").strip().lower(),
            tasks=tasks,
        )


@dataclass(slots=True)
class GoalPlan:
    id: str
    title: str
    goal: str
    workspace_path: str = ""
    status: str = "draft"
    milestones: list[PlanMilestone] = field(default_factory=list)
    replan_count: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "goal": self.goal,
            "workspace_path": self.workspace_path,
            "status": self.status,
            "milestones": [m.to_dict() for m in self.milestones],
            "replan_count": self.replan_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> GoalPlan:
        pid = str(raw.get("id") or f"plan_{uuid.uuid4().hex[:8]}").strip()
        goal = str(raw.get("goal") or "").strip()
        title = str(raw.get("title") or goal[:72] or "Goal Plan").strip()
        st = str(raw.get("status") or "draft").strip().lower()
        if st not in VALID_PLAN_STATUSES:
            st = "draft"
        raw_ms = raw.get("milestones") if isinstance(raw.get("milestones"), list) else []
        milestones = [PlanMilestone.from_dict(m, index=i) for i, m in enumerate(raw_ms) if isinstance(m, Mapping)]
        now = time.time()
        return cls(
            id=pid,
            title=title,
            goal=goal,
            workspace_path=str(raw.get("workspace_path") or "").strip(),
            status=st,
            milestones=milestones,
            replan_count=max(0, int(raw.get("replan_count") or 0)),
            created_at=float(raw.get("created_at") or now),
            updated_at=float(raw.get("updated_at") or now),
        )


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _heuristic_decompose_milestones(goal: str) -> list[dict[str, Any]]:
    return [
        {
            "id": "m1_discovery",
            "title": "Discovery & Architecture",
            "acceptance_criteria": "Key files, interfaces, and implementation plan identified cleanly.",
            "tasks": [
                {
                    "id": "t_inspect",
                    "title": "Inspect codebase & requirements",
                    "prompt": f"Inspect relevant files, existing architecture, and constraints for goal: {goal}",
                    "depends_on": [],
                    "max_retries": 1,
                },
                {
                    "id": "t_design",
                    "title": "Draft concrete implementation design",
                    "prompt": f"Design minimal, clean interfaces and edge-case plan for goal: {goal}",
                    "depends_on": ["t_inspect"],
                    "max_retries": 1,
                },
            ],
        },
        {
            "id": "m2_implementation",
            "title": "Implementation",
            "acceptance_criteria": "Core implementation landed cleanly without syntax or interface breaks.",
            "tasks": [
                {
                    "id": "t_build",
                    "title": "Implement core changes",
                    "prompt": f"Implement the designed solution cleanly for goal: {goal}",
                    "depends_on": ["t_design"],
                    "max_retries": 1,
                },
                {
                    "id": "t_wire",
                    "title": "Integrate & wire entry points",
                    "prompt": f"Wire new modules, tools, or UI entry points for goal: {goal}",
                    "depends_on": ["t_build"],
                    "max_retries": 1,
                },
            ],
        },
        {
            "id": "m3_verification",
            "title": "Verification & Polish",
            "acceptance_criteria": "Automated tests pass and edge cases verified.",
            "tasks": [
                {
                    "id": "t_test",
                    "title": "Write & run automated verification",
                    "prompt": f"Add focused automated tests and verify all checks pass for goal: {goal}",
                    "depends_on": ["t_wire"],
                    "max_retries": 1,
                },
            ],
        },
    ]


class GoalPlannerEngine:
    """Hierarchical Self-Correcting Goal Planner with DAG execution, automatic failure replanning, and JSON persistence."""

    def __init__(
        self,
        *,
        plans_path: Path | str = DEFAULT_GOAL_PLANS_PATH,
        bus: Any = None,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        state: Any = None,
        belief_graph: BeliefGraph | None = None,
        belief_db_path: Path | str | None = None,
    ) -> None:
        self._plans_path = Path(plans_path)
        self._bus = bus
        self._brain = brain
        self._registry = registry
        self._state = state
        self._belief_graph = belief_graph
        self._belief_db_path = Path(belief_db_path) if belief_db_path is not None else None
        self._plans: dict[str, GoalPlan] = {}
        self._load()

    def _get_belief_graph(self) -> BeliefGraph:
        if self._belief_graph is not None:
            return self._belief_graph
        if self._state is not None:
            cand = getattr(self._state, "belief_graph", None)
            if isinstance(cand, BeliefGraph):
                return cand
        db_path = self._belief_db_path or (self._plans_path.parent / "belief_graph.sqlite3")
        self._belief_graph = BeliefGraph(db_path=db_path)
        return self._belief_graph

    def get_plan_belief_ranking(self, plan_id: str, *, include_disproven: bool = True) -> dict[str, Any]:
        """Return BeliefGraph branch ranking and summary for ``plan_id``."""
        topic = f"goal_plan:{str(plan_id or '').strip()}"
        bg = self._get_belief_graph()
        return {
            "belief_topic": topic,
            "belief_ranking": plan_fanout_executor.score_and_rank_branches(
                bg,
                topic=topic,
                include_disproven=include_disproven,
            ),
            "belief_summary": bg.summarize_topic(topic),
        }

    def _load(self) -> None:
        if not self._plans_path.is_file():
            return
        try:
            raw = json.loads(self._plans_path.read_text(encoding="utf-8"))
            items = raw if isinstance(raw, list) else (raw.get("plans") if isinstance(raw, Mapping) else [])
            for item in items or []:
                if isinstance(item, Mapping):
                    p = GoalPlan.from_dict(item)
                    self._plans[p.id] = p
        except Exception:
            logger.warning("Failed loading goal plans from %s", self._plans_path, exc_info=True)

    def _persist(self) -> None:
        ordered = sorted(self._plans.values(), key=lambda p: p.created_at)
        _write_json_atomic(self._plans_path, [p.to_dict() for p in ordered])

    def _emit_plan_update(
        self,
        plan: GoalPlan,
        *,
        event_note: str = "",
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        if self._bus is None:
            return
        payload: dict[str, Any] = {"plan": plan.to_dict(), "note": event_note}
        if extra:
            payload.update(extra)
        ev = Event(topic="planner.plan.updated", payload=payload, source="planner", priority=Priority.NORMAL)
        if hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self._bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(self._bus.publish(ev))
            except Exception:
                pass

    def list_plans(self) -> list[dict[str, Any]]:
        ordered = sorted(self._plans.values(), key=lambda p: p.updated_at, reverse=True)
        return [p.to_dict() for p in ordered]

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        p = self._plans.get(str(plan_id or "").strip())
        return p.to_dict() if p is not None else None

    def delete_plan(self, plan_id: str) -> bool:
        key = str(plan_id or "").strip()
        if key not in self._plans:
            return False
        self._plans.pop(key, None)
        self._persist()
        return True

    def simulate_pre_edit_risk(
        self,
        target_file: str,
        proposed_source: str,
        *,
        repo_root: Path | str | None = None,
        plan_id: str = "",
    ) -> dict[str, Any]:
        """Run counterfactual AST blast-radius simulation before writing ``target_file``."""
        plan = self._plans.get(str(plan_id or "").strip()) if plan_id else None
        state_ws = getattr(self._state, "active_workspace_path", "") if self._state else ""
        root = repo_root or (plan.workspace_path if plan and plan.workspace_path else "") or state_ws or PROJECT_ROOT
        report = simulate_edit_impact(root, target_file, proposed_source)
        if plan is not None:
            self._emit_plan_update(plan, event_note=f"simulate_edit:{target_file}", extra={"edit_risk": report})
        return {"ok": True, **report}

    def evaluate_plan(
        self,
        plan_id: str = "",
        *,
        initial_state: Mapping[str, Any] | None = None,
        candidate_plans: Mapping[str, Sequence[Any]] | Sequence[Sequence[Any]] | None = None,
        invariants: Sequence[Any] | Mapping[str, Any] | None = None,
        max_parallel: int = 3,
    ) -> dict[str, Any]:
        """Run programmatic Code World Model simulation on a GoalPlan DAG or explicit candidate plans."""
        if initial_state is not None and candidate_plans is not None:
            return simulate_plan(initial_state, candidate_plans, invariants=invariants)
        plan = self._plans.get(str(plan_id or "").strip())
        if plan is None:
            return {"ok": False, "error": f"Unknown plan: {plan_id}"}
        report = simulate_goal_plan_execution(plan.to_dict(), max_parallel=max(1, int(max_parallel)))
        self._emit_plan_update(plan, event_note="simulate_plan", extra={"plan_simulation": report})
        return report

    async def create_plan(
        self,
        goal: str,
        *,
        title: str = "",
        workspace_path: str = "",
        milestones: Sequence[Mapping[str, Any]] | None = None,
        brain: Any = None,
    ) -> dict[str, Any]:
        clean_goal = str(goal or "").strip()
        if not clean_goal:
            raise ValueError("Plan goal must not be empty.")
        eff_title = str(title or clean_goal[:72]).strip()
        eff_ws = str(workspace_path or (getattr(self._state, "active_workspace_path", "") if self._state else "") or "").strip()

        raw_ms: list[Mapping[str, Any]] = []
        if milestones:
            raw_ms = [dict(m) for m in milestones if isinstance(m, Mapping)]
        else:
            eff_brain = brain if brain is not None else self._brain
            if eff_brain is not None and hasattr(eff_brain, "call_structured_json"):
                try:
                    decomp = await eff_brain.call_structured_json(
                        [
                            {
                                "role": "user",
                                "content": (
                                    f"Decompose this goal into 2-4 milestones with concrete DAG tasks.\nGoal: {clean_goal}\n"
                                    'Return JSON: {"title": "...", "milestones": [{"id": "m1", "title": "...", '
                                    '"acceptance_criteria": "...", "tasks": [{"id": "t1", "title": "...", "prompt": "...", "depends_on": []}]}]}'
                                ),
                            }
                        ],
                        reasoning_effort="medium",
                    )
                    data = decomp.get("data") if isinstance(decomp, Mapping) else None
                    if isinstance(data, Mapping) and isinstance(data.get("milestones"), list) and data["milestones"]:
                        raw_ms = [m for m in data["milestones"] if isinstance(m, Mapping)]
                        if not title and data.get("title"):
                            eff_title = str(data["title"]).strip()[:100]
                except Exception:
                    raw_ms = []
            if not raw_ms:
                raw_ms = _heuristic_decompose_milestones(clean_goal)

        plan = GoalPlan.from_dict(
            {
                "id": f"plan_{uuid.uuid4().hex[:8]}",
                "title": eff_title,
                "goal": clean_goal,
                "workspace_path": eff_ws,
                "status": "draft",
                "milestones": raw_ms,
            }
        )
        self._plans[plan.id] = plan
        self._persist()
        self._emit_plan_update(plan, event_note="created")
        return plan.to_dict()

    def task_action(self, plan_id: str, task_id: str, action: str) -> dict[str, Any]:
        plan = self._plans.get(str(plan_id or "").strip())
        if plan is None:
            return {"ok": False, "error": f"Unknown plan: {plan_id}"}
        act = str(action or "").strip().lower()
        if act not in ("skip", "retry", "complete"):
            return {"ok": False, "error": f"Invalid task action {action!r}; expected skip|retry|complete."}
        target: PlanTask | None = None
        for m in plan.milestones:
            for t in m.tasks:
                if t.id == task_id:
                    target = t
                    break
        if target is None:
            return {"ok": False, "error": f"Unknown task {task_id!r} in plan {plan_id}"}

        if act == "skip":
            target.status = "skipped"
            target.error = ""
        elif act == "retry":
            target.status = "pending"
            target.error = ""
            target.attempts = 0
        elif act == "complete":
            target.status = "completed"
            target.error = ""

        self._refresh_plan_rollups(plan)
        plan.updated_at = time.time()
        self._persist()
        self._emit_plan_update(plan, event_note=f"task:{task_id}:{act}")
        return {"ok": True, "plan": plan.to_dict(), "task": target.to_dict()}

    @staticmethod
    def _refresh_plan_rollups(plan: GoalPlan) -> None:
        all_tasks: list[PlanTask] = []
        for m in plan.milestones:
            all_tasks.extend(m.tasks)
            if not m.tasks:
                m.status = "completed"
            elif all(t.status in ("completed", "skipped") for t in m.tasks):
                m.status = "completed"
            elif any(t.status == "running" for t in m.tasks):
                m.status = "running"
            elif any(t.status == "failed" for t in m.tasks):
                m.status = "failed"
            else:
                m.status = "pending"
        if all_tasks and all(t.status in ("completed", "skipped") for t in all_tasks):
            plan.status = "completed"
        elif any(t.status == "failed" for t in all_tasks):
            plan.status = "failed"

    async def _default_task_runner(self, plan_dict: dict[str, Any], task_dict: dict[str, Any]) -> dict[str, Any]:
        if self._brain is not None and hasattr(self._brain, "respond_with_tools") and self._registry is not None:
            from core.brain import BrainContext

            bctx = BrainContext(
                surface="chat_window",
                thread_id=f"plan_{plan_dict['id']}",
                workspace_path=plan_dict.get("workspace_path", ""),
                trust_mode="full_auto",
            )
            tctx = ToolContext(
                state=self._state,
                brain=self._brain,
                bus=self._bus,
                registry=self._registry,
                active_workspace_path=plan_dict.get("workspace_path", ""),
                thread_id=f"plan_{plan_dict['id']}",
            )
            resp = await self._brain.respond_with_tools(
                f"[Goal Plan: {plan_dict['title']} | Task: {task_dict['title']}]\n{task_dict['prompt']}",
                context=bctx,
                registry=self._registry,
                tool_ctx=tctx,
                mode="tutor",
                is_user_reply=False,
                is_worker=True,
                scope="worker",
            )
            if getattr(resp, "error", ""):
                return {"ok": False, "error": str(resp.error), "output": str(resp.bubble or "")}
            return {"ok": True, "output": str(resp.bubble or resp.raw_text or "Completed.")}
        return {"ok": True, "output": f"Executed task {task_dict['id']}: {task_dict['title']}"}

    def _replan_on_failure(self, plan: GoalPlan, milestone: PlanMilestone, failed_task: PlanTask) -> PlanTask | None:
        """Insert a targeted recovery task when a task exhausts retries, re-wiring downstream dependents to wait on recovery."""
        rec_id = f"recover_{failed_task.id}_{plan.replan_count + 1}"
        if any(t.id == rec_id for m in plan.milestones for t in m.tasks):
            return None
        recovery = PlanTask(
            id=rec_id,
            title=f"Recover from {failed_task.title}",
            prompt=(
                f"Previous task '{failed_task.title}' ({failed_task.id}) failed with error: {failed_task.error}.\n"
                f"Original objective: {failed_task.prompt}\n"
                "Diagnose the root cause and apply an alternative approach to unblock downstream tasks."
            ),
            depends_on=[],
            status="pending",
            max_retries=0,
        )
        # Re-point downstream pending tasks that depended on failed_task -> depend on recovery task instead
        for m in plan.milestones:
            for t in m.tasks:
                if failed_task.id in t.depends_on and t.status == "pending":
                    t.depends_on = [rec_id if d == failed_task.id else d for d in t.depends_on]
        idx = milestone.tasks.index(failed_task)
        milestone.tasks.insert(idx + 1, recovery)
        plan.replan_count += 1
        return recovery

    async def execute_plan(
        self,
        plan_id: str,
        *,
        task_runner: TaskRunnerFn | None = None,
        verifier: MilestoneVerifierFn | None = None,
        max_parallel: int = 3,
        max_replans: int = 3,
        belief_graph: BeliefGraph | None = None,
        prune_disproven: bool = True,
    ) -> dict[str, Any]:
        plan = self._plans.get(str(plan_id or "").strip())
        if plan is None:
            return {"ok": False, "error": f"Unknown plan: {plan_id}"}

        runner = task_runner or self._default_task_runner
        eff_max_parallel = max(1, int(max_parallel))
        active_bg = belief_graph or self._get_belief_graph()
        belief_topic = f"goal_plan:{plan.id}"
        plan_simulation = self.evaluate_plan(plan.id, max_parallel=eff_max_parallel)
        plan.status = "running"
        plan.updated_at = time.time()
        self._persist()
        self._emit_plan_update(plan, event_note="started")

        replanned_sources: set[str] = set()
        wave_summaries: list[dict[str, Any]] = []
        pruned_ids_all: list[str] = []

        async def _run_single_task(milestone: PlanMilestone, task: PlanTask) -> dict[str, Any]:
            max_attempts = 1 + max(0, int(task.max_retries))
            last_falsifier = False
            while task.attempts < max_attempts:
                task.attempts += 1
                task.status = "running"
                task.error = ""
                plan.updated_at = time.time()
                self._persist()
                self._emit_plan_update(plan, event_note=f"task:{task.id}:running")
                t0 = time.monotonic()
                try:
                    res = await runner(plan.to_dict(), task.to_dict())
                    ok = bool(res.get("ok", False))
                    out = str(res.get("output") or "").strip()
                    err = str(res.get("error") or "").strip()
                    last_falsifier = bool(res.get("is_falsifier", False)) if (isinstance(res, Mapping) and not ok) else False
                except Exception as exc:
                    ok = False
                    out = ""
                    err = f"{type(exc).__name__}: {exc}"
                    last_falsifier = False
                task.duration_ms = int((time.monotonic() - t0) * 1000)
                if ok:
                    task.status = "completed"
                    task.output_preview = out[:400]
                    task.error = ""
                    self._refresh_plan_rollups(plan)
                    plan.updated_at = time.time()
                    self._persist()
                    self._emit_plan_update(plan, event_note=f"task:{task.id}:completed")
                    return {"id": task.id, "ok": True, "status": task.status, "output": task.output_preview, "error": ""}
                task.error = err or out or "Task failed"
                task.output_preview = out[:400]

            # Exhausted retries
            task.status = "failed"
            if (
                not task.id.startswith("recover_")
                and task.id not in replanned_sources
                and plan.replan_count < max(0, int(max_replans))
            ):
                replanned_sources.add(task.id)
                rec_task = self._replan_on_failure(plan, milestone, task)
                if rec_task is not None:
                    # Mark original failed task as skipped now that recovery replaces it in DAG
                    task.status = "skipped"
                    self._emit_plan_update(plan, event_note=f"replan:{task.id}->{rec_task.id}")
            self._refresh_plan_rollups(plan)
            plan.updated_at = time.time()
            self._persist()
            self._emit_plan_update(plan, event_note=f"task:{task.id}:{task.status}")
            return {
                "id": task.id,
                "ok": False,
                "status": task.status,
                "output": task.output_preview,
                "error": task.error,
                "is_falsifier": last_falsifier,
            }

        async def _run_wave_pair(pair: tuple[PlanMilestone, PlanTask]) -> dict[str, Any]:
            return await _run_single_task(pair[0], pair[1])

        while True:
            task_map: dict[str, tuple[PlanMilestone, PlanTask]] = {
                t.id: (m, t) for m in plan.milestones for t in m.tasks
            }
            done_ids = {tid for tid, (_, t) in task_map.items() if t.status in ("completed", "skipped")}
            pending_pairs: list[tuple[PlanMilestone, PlanTask]] = [
                (m, t)
                for m, t in task_map.values()
                if t.status == "pending"
                and t.id not in done_ids
                and all(dep in done_ids for dep in t.depends_on)
            ]
            if not pending_pairs:
                break
            waves = plan_fanout_executor.partition_dependency_waves(
                pending_pairs,
                completed_ids=done_ids,
            )
            ready = waves[0] if waves else []
            if not ready:
                break
            wave_res = await plan_fanout_executor.execute_independent_wave(
                ready,
                _run_wave_pair,
                max_concurrency=eff_max_parallel,
                completed_ids=done_ids,
                wave_index=len(wave_summaries),
                belief_graph=active_bg,
                belief_topic=belief_topic,
                prune_disproven=prune_disproven,
            )
            for pruned_tid in wave_res.get("pruned_ids") or []:
                entry = task_map.get(pruned_tid)
                if entry is not None:
                    _, pruned_task = entry
                    pruned_task.status = "skipped"
                    pruned_task.error = pruned_task.error or "Pruned by BeliefGraph (disproven branch)"
                    pruned_ids_all.append(pruned_tid)
                    self._refresh_plan_rollups(plan)
                    plan.updated_at = time.time()
                    self._persist()
                    self._emit_plan_update(plan, event_note=f"task:{pruned_tid}:pruned")
            wave_summaries.append(wave_res)
            self._emit_plan_update(
                plan,
                event_note=f"wave:{len(wave_summaries)}:completed",
                extra={
                    "wave": wave_res,
                    "merged_summary": wave_res.get("merged_summary", ""),
                    "belief_ranking": wave_res.get("belief_ranking", []),
                    "pruned_ids": list(wave_res.get("pruned_ids") or []),
                },
            )

        # Check milestone acceptance criteria if verifier provided
        if verifier is not None:
            for m in plan.milestones:
                if m.status == "completed" and m.acceptance_criteria:
                    try:
                        v_ok, v_msg = await verifier(plan.to_dict(), m.to_dict())
                        if not v_ok:
                            m.status = "failed"
                            plan.status = "failed"
                            self._emit_plan_update(plan, event_note=f"milestone:{m.id}:verify_failed:{v_msg}")
                    except Exception:
                        pass

        self._refresh_plan_rollups(plan)
        if plan.status == "running":
            # Any remaining pending tasks had unmet failed dependencies
            plan.status = "failed"
        plan.updated_at = time.time()
        self._persist()
        merged_summary = "\n".join(w["merged_summary"] for w in wave_summaries if w.get("merged_summary"))
        belief_ranking = plan_fanout_executor.score_and_rank_branches(
            active_bg,
            topic=belief_topic,
            include_disproven=True,
        )
        belief_summary = active_bg.summarize_topic(belief_topic)
        self._emit_plan_update(
            plan,
            event_note=f"finished:{plan.status}",
            extra={
                "waves": wave_summaries,
                "merged_summary": merged_summary,
                "belief_topic": belief_topic,
                "belief_ranking": belief_ranking,
                "belief_summary": belief_summary,
                "pruned_ids": pruned_ids_all,
                "plan_simulation": plan_simulation,
            },
        )
        return {
            "ok": plan.status == "completed",
            "plan": plan.to_dict(),
            "waves": wave_summaries,
            "merged_summary": merged_summary,
            "belief_topic": belief_topic,
            "belief_ranking": belief_ranking,
            "belief_summary": belief_summary,
            "pruned_ids": pruned_ids_all,
            "plan_simulation": plan_simulation,
        }


def register_planner_tools(registry: ToolRegistry, engine: GoalPlannerEngine | None = None) -> None:
    """Register `goal_plan_create` and `goal_plan_manage` on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> GoalPlannerEngine | None:
        if engine is not None:
            return engine
        if ctx.state is not None:
            cand = getattr(ctx.state, "goal_planner", None)
            if isinstance(cand, GoalPlannerEngine):
                return cand
        return None

    async def _handle_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eng = _resolve(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "GoalPlannerEngine unavailable."}), summary="planner unavailable")
        try:
            plan = await eng.create_plan(
                str(args.get("goal") or ""),
                title=str(args.get("title") or ""),
                workspace_path=str(args.get("workspace_path") or ctx.active_workspace_path or ""),
                milestones=args.get("milestones") if isinstance(args.get("milestones"), list) else None,
                brain=ctx.brain,
            )
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="plan create error")
        return ToolResult(ok=True, output=json.dumps({"ok": True, "plan": plan}, ensure_ascii=False), summary=f"created {plan['id']}")

    async def _handle_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eng = _resolve(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "GoalPlannerEngine unavailable."}), summary="planner unavailable")
        action = str(args.get("action") or "list").strip().lower()
        pid = str(args.get("plan_id") or "").strip()
        if action == "list":
            items = eng.list_plans()
            return ToolResult(ok=True, output=json.dumps({"ok": True, "plans": items}, ensure_ascii=False), summary=f"{len(items)} plans")
        if action == "get":
            p = eng.get_plan(pid)
            payload: dict[str, Any] = {"ok": p is not None, "plan": p}
            if p is not None:
                payload.update(eng.get_plan_belief_ranking(pid))
            return ToolResult(ok=p is not None, output=json.dumps(payload, ensure_ascii=False), summary=f"plan {pid}")
        if action == "execute":
            res = await eng.execute_plan(
                pid,
                max_parallel=int(args.get("max_parallel") or 3),
                prune_disproven=bool(args.get("prune_disproven", True)),
            )
            wave_lines = [ln for ln in str(res.get("merged_summary") or "").splitlines() if ln.strip()]
            summary = f"exec {pid} ({len(res.get('waves') or [])} waves): {wave_lines[-1]}" if wave_lines else f"exec {pid}"
            if res.get("pruned_ids"):
                summary = f"{summary} | pruned={len(res['pruned_ids'])}"
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=summary[:240])
        if action in ("skip", "retry", "complete"):
            tid = str(args.get("task_id") or "").strip()
            res = eng.task_action(pid, tid, action)
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"{action} {tid}")
        if action == "delete":
            ok = eng.delete_plan(pid)
            return ToolResult(ok=ok, output=json.dumps({"ok": ok, "plan_id": pid}), summary=f"delete {pid}: {ok}")
        if action == "simulate_edit":
            target_file = str(args.get("target_file") or "").strip()
            if not target_file or "proposed_source" not in args:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "target_file and proposed_source are required."}), summary="missing simulate_edit args")
            res = eng.simulate_pre_edit_risk(
                target_file,
                str(args.get("proposed_source") or ""),
                repo_root=str(args.get("workspace_path") or ctx.active_workspace_path or "") or None,
                plan_id=pid,
            )
            return ToolResult(ok=True, output=json.dumps(res, ensure_ascii=False), summary=str(res.get("summary") or "")[:240])
        if action == "simulate_plan":
            init_state = args.get("initial_state")
            candidates = args.get("candidate_plans")
            if isinstance(init_state, Mapping) and isinstance(candidates, (Mapping, list)):
                res = eng.evaluate_plan(initial_state=init_state, candidate_plans=candidates)
            else:
                res = eng.evaluate_plan(pid, max_parallel=int(args.get("max_parallel") or 3))
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=str(res.get("summary") or res.get("error") or "")[:240])
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown action: {action}"}), summary="invalid action")

    def _manage_tier(args: dict[str, Any]) -> ToolTier:
        act = str((args or {}).get("action") or "list").strip().lower()
        return ToolTier.READ_ONLY if act in ("list", "get", "simulate_edit", "simulate_plan") else ToolTier.SAFE_WRITE

    registry.register(
        ToolSpec(
            name="goal_plan_create",
            description="Decompose a complex goal into a persisted hierarchical Milestone -> DAG Task execution plan with automatic failure replanning.",
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "High-level objective to decompose."},
                    "title": {"type": "string", "description": "Optional short plan title."},
                    "workspace_path": {"type": "string", "description": "Optional workspace path."},
                    "milestones": {"type": "array", "items": {"type": "object"}, "description": "Optional explicit milestones/tasks structure."},
                },
                "required": ["goal"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_create,
            source="builtin",
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="goal_plan_manage",
            description="List, inspect, execute, delete, or skip/retry/complete tasks inside hierarchical Goal Plans.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "get", "execute", "skip", "retry", "complete", "delete", "simulate_edit", "simulate_plan"]},
                    "plan_id": {"type": "string", "description": "Goal plan ID."},
                    "task_id": {"type": "string", "description": "Task ID (for skip/retry/complete)."},
                    "target_file": {"type": "string", "description": "Relative or absolute path of the Python file to simulate editing."},
                    "proposed_source": {"type": "string", "description": "Proposed replacement source code for counterfactual AST blast-radius simulation."},
                    "initial_state": {"type": "object", "description": "Optional initial state dict for declarative simulate_plan."},
                    "candidate_plans": {"type": "object", "description": "Optional mapping of plan names to declarative step lists for simulate_plan."},
                    "workspace_path": {"type": "string", "description": "Optional repository root override for simulate_edit."},
                    "max_parallel": {"type": "integer", "description": "Max concurrent DAG tasks (default 3)."},
                    "prune_disproven": {"type": "boolean", "description": "Skip tasks already disproven in BeliefGraph (default true)."},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_manage_tier,
            handler=_handle_manage,
            source="builtin",
            worker_allowed=True,
        )
    )
