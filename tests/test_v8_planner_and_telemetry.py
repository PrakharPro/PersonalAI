from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.planner import GoalPlannerEngine, register_planner_tools
from core.router_intel import (
    RoutingTelemetryEngine,
    classify_task_kind,
    estimate_cost_usd,
    register_telemetry_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


# ---------------------------------------------------------------------------
# 1. GoalPlannerEngine: decomposition, parallel DAG, replan_on_failure, actions, persistence, events, tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goal_planner_parallel_dag_replan_actions_persistence_and_tools(tmp_path: Path) -> None:
    plans_path = tmp_path / "goal_plans.json"
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    plan_events: list[dict[str, Any]] = []
    bus.subscribe("planner.plan.updated", lambda ev: plan_events.append(dict(ev.payload)))

    eng = GoalPlannerEngine(plans_path=plans_path, bus=bus)
    try:
        # 1. Heuristic 3-milestone decomposition when no explicit milestones / brain provided
        auto_plan = await eng.create_plan("Add dark mode toggle with persistence", workspace_path=str(tmp_path))
        assert len(auto_plan["milestones"]) == 3
        assert auto_plan["status"] == "draft"
        assert plans_path.is_file()

        # 2. Explicit DAG plan testing parallel execution + persistent failure -> replan_on_failure -> downstream unblocked
        dag_plan = await eng.create_plan(
            "Ship telemetry service",
            title="Telemetry DAG",
            workspace_path=str(tmp_path),
            milestones=[
                {
                    "id": "m1",
                    "title": "Core Build",
                    "acceptance_criteria": "All core modules built",
                    "tasks": [
                        {"id": "t_a", "title": "Build API", "prompt": "build api", "depends_on": [], "max_retries": 0},
                        {"id": "t_b", "title": "Build DB", "prompt": "build db", "depends_on": [], "max_retries": 1},
                        {"id": "t_c", "title": "Integration Tests", "prompt": "run tests", "depends_on": ["t_a", "t_b"], "max_retries": 0},
                    ],
                }
            ],
        )

        active = [0]
        max_parallel = [0]
        executed_order: list[str] = []

        async def _task_runner(_plan: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
            tid = task["id"]
            executed_order.append(tid)
            if tid in ("t_a", "t_b"):
                active[0] += 1
                max_parallel[0] = max(max_parallel[0], active[0])
                await asyncio.sleep(0.05)
                active[0] -= 1
            if tid == "t_b":
                # Fail every attempt so replan_on_failure triggers and inserts recover_t_b_1!
                return {"ok": False, "error": "SQLite schema lock"}
            return {"ok": True, "output": f"Done {tid}"}

        res = await eng.execute_plan(dag_plan["id"], task_runner=_task_runner, max_parallel=3)
        await bus.drain()

        assert res["ok"] is True
        assert res["plan"]["status"] == "completed"
        assert res["plan"]["replan_count"] == 1
        assert max_parallel[0] == 2  # t_a and t_b ran concurrently!
        # Recovery task was inserted and ran before t_c!
        assert any(tid.startswith("recover_t_b_") for tid in executed_order)
        rec_idx = next(i for i, tid in enumerate(executed_order) if tid.startswith("recover_t_b_"))
        tc_idx = executed_order.index("t_c")
        assert rec_idx < tc_idx
        assert len(plan_events) >= 4

        # 3. Persistence across reload
        eng2 = GoalPlannerEngine(plans_path=plans_path)
        reloaded = eng2.get_plan(dag_plan["id"])
        assert reloaded is not None
        assert reloaded["status"] == "completed"
        assert reloaded["replan_count"] == 1

        # 4. task_action (skip / retry / complete)
        skip_res = eng.task_action(auto_plan["id"], "t_inspect", "skip")
        assert skip_res["ok"] is True
        assert skip_res["task"]["status"] == "skipped"

        retry_res = eng.task_action(auto_plan["id"], "t_inspect", "retry")
        assert retry_res["ok"] is True
        assert retry_res["task"]["status"] == "pending"

        comp_res = eng.task_action(auto_plan["id"], "t_inspect", "complete")
        assert comp_res["ok"] is True
        assert comp_res["task"]["status"] == "completed"

        # 5. Tools: goal_plan_create & goal_plan_manage
        reg = ToolRegistry()
        register_planner_tools(reg, eng)
        assert reg.resolve_tier("goal_plan_manage", {"action": "list"}) == ToolTier.READ_ONLY
        assert reg.resolve_tier("goal_plan_manage", {"action": "execute"}) == ToolTier.SAFE_WRITE

        tctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))
        r_cr = await reg.execute("goal_plan_create", {"goal": "Refactor auth module"}, tctx)
        assert r_cr.ok
        new_pid = json.loads(r_cr.output)["plan"]["id"]

        r_list = await reg.execute("goal_plan_manage", {"action": "list"}, tctx)
        assert r_list.ok
        assert any(p["id"] == new_pid for p in json.loads(r_list.output)["plans"])

        r_del = await reg.execute("goal_plan_manage", {"action": "delete", "plan_id": new_pid}, tctx)
        assert r_del.ok
        assert eng.get_plan(new_pid) is None
    finally:
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. RoutingTelemetryEngine: cost, cache hit rate, classify_task_kind, adaptive recommend_route, analytics, tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_routing_telemetry_cost_adaptive_routing_analytics_and_tool(tmp_path: Path) -> None:
    # Task classifier
    assert classify_task_kind("Fix this pytest traceback error in core/brain.py") == "debugging"
    assert classify_task_kind("Implement a new TypeScript React component") == "coding"
    assert classify_task_kind("Deep dive research and compare architecture trade-offs") == "research"
    assert classify_task_kind("Look at this screenshot diagram") == "vision"
    assert classify_task_kind("Brainstorm tagline ideas for a blog post") == "creative"
    assert classify_task_kind("Hey, how's your morning going?") == "chat"

    # Pricing
    assert estimate_cost_usd("ollama", "phi4-mini", input_tokens=50000, output_tokens=5000) == 0.0
    cost_cached = estimate_cost_usd("gemini", "gemini-4-helium", input_tokens=100_000, cached_tokens=80_000, output_tokens=10_000)
    cost_uncached = estimate_cost_usd("gemini", "gemini-4-helium", input_tokens=100_000, cached_tokens=0, output_tokens=10_000)
    assert 0.0 < cost_cached < cost_uncached

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    recorded_events: list[dict[str, Any]] = []
    bus.subscribe("telemetry.turn.recorded", lambda ev: recorded_events.append(dict(ev.payload)))

    eng = RoutingTelemetryEngine(db_path=tmp_path / "telemetry.db", bus=bus)
    try:
        # Record a slow/flaky provider (openai) vs fast/reliable provider (gemini) for coding
        for _ in range(4):
            eng.record_turn(
                "openai",
                "gpt-4.1",
                task_kind="coding",
                ttft_ms=1800.0,
                total_ms=11000.0,
                input_tokens=10_000,
                cached_tokens=1_000,
                output_tokens=1_500,
                ok=False,
                error_kind="timeout",
            )
        for _ in range(4):
            eng.record_turn(
                "gemini",
                "gemini-4-helium",
                task_kind="coding",
                ttft_ms=220.0,
                total_ms=1600.0,
                input_tokens=10_000,
                cached_tokens=7_500,
                output_tokens=1_200,
                ok=True,
            )
        await bus.drain()
        assert len(recorded_events) == 8

        # Adaptive route recommendation steers away from failing/slow openai toward fast/reliable gemini!
        rec = eng.recommend_route("Implement a new Python API endpoint", available_providers=["openai", "gemini"])
        assert rec["task_kind"] == "coding"
        assert rec["recommended_provider"] == "gemini"
        assert rec["recommended_tier"] == "agent"
        assert "gemini" in rec["stats_used"] and "openai" in rec["stats_used"]

        # Analytics rollup
        analytics = eng.get_analytics(hours=24.0)
        assert analytics["total_turns"] == 8
        assert analytics["total_input_tokens"] == 80_000
        assert analytics["total_cached_tokens"] == 34_000
        assert analytics["cache_hit_rate"] == pytest.approx(34_000 / 80_000, rel=1e-3)
        assert analytics["success_rate"] == pytest.approx(0.5)
        assert analytics["total_cost_usd"] > 0.0
        assert len(analytics["by_provider"]) == 2
        assert len(analytics["by_task_kind"]) == 1
        assert len(analytics["recent_turns"]) == 8

        # Tool execution
        reg = ToolRegistry()
        register_telemetry_tools(reg, eng)
        assert reg.resolve_tier("routing_analytics", {}) == ToolTier.READ_ONLY
        r_tool = await reg.execute(
            "routing_analytics",
            {"hours": 24, "recommend_for": "Refactor the Python scheduler"},
            ToolContext(registry=reg),
        )
        assert r_tool.ok
        out = json.loads(r_tool.output)
        assert out["analytics"]["total_turns"] == 8
        assert out["recommendation"]["recommended_provider"] == "gemini"
    finally:
        eng.close()
        await bus.shutdown()
