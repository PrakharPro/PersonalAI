from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.cognition.plan_fanout_executor import (
    execute_independent_wave,
    partition_dependency_waves,
)
from core.planner import GoalPlannerEngine
from core.rsi.athena.darwin_ladder import _l2_planner_parallel_fanout, run_darwin_ladder


def test_three_independent_steps_execute_concurrently_and_merge_deterministically() -> None:
    steps = [
        {"id": "s1", "title": "First", "depends_on": [], "delay": 0.06},
        {"id": "s2", "title": "Second", "depends_on": [], "delay": 0.03},
        {"id": "s3", "title": "Third", "depends_on": [], "delay": 0.01},
    ]
    in_flight = 0
    peak = 0
    finish_order: list[str] = []

    async def _run_step(step: dict[str, Any]) -> dict[str, Any]:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            await asyncio.sleep(step["delay"])
            finish_order.append(step["id"])
            return {"id": step["id"], "ok": True, "output": f"completed {step['id']}"}
        finally:
            in_flight -= 1

    res = asyncio.run(execute_independent_wave(steps, _run_step, max_concurrency=3))
    assert res["ok"] is True
    assert res["wave_size"] == 3
    assert res["peak_concurrency"] == 3
    assert peak == 3
    assert finish_order[0] == "s3"
    assert [r["id"] for r in res["results"]] == ["s1", "s2", "s3"]
    assert res["succeeded_ids"] == ["s1", "s2", "s3"]
    assert res["failed_ids"] == []
    assert res["deferred_ids"] == []
    for sid in ("s1", "s2", "s3"):
        assert sid in res["merged_summary"]


def test_max_concurrency_bounds_parallelism_and_isolates_failures() -> None:
    steps = [{"id": f"s{i}", "depends_on": []} for i in range(1, 5)]

    async def _run_step(step: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.02)
        if step["id"] == "s2":
            raise RuntimeError("boom on s2")
        return {"id": step["id"], "ok": True, "output": f"ok {step['id']}"}

    res = asyncio.run(execute_independent_wave(steps, _run_step, max_concurrency=2))
    assert res["ok"] is False
    assert res["peak_concurrency"] <= 2
    assert res["succeeded_ids"] == ["s1", "s3", "s4"]
    assert res["failed_ids"] == ["s2"]
    s2 = next(r for r in res["results"] if r["id"] == "s2")
    assert "RuntimeError: boom on s2" in s2["error"]


def test_partition_dependency_waves_and_cycle_detection() -> None:
    dag = [
        {"id": "s1", "depends_on": []},
        {"id": "s2", "depends_on": []},
        {"id": "s3", "depends_on": ["s1", "s2"]},
        {"id": "s4", "depends_on": ["s3"]},
    ]
    waves = partition_dependency_waves(dag)
    assert [[s["id"] for s in w] for w in waves] == [["s1", "s2"], ["s3"], ["s4"]]

    async def _run_step(step: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.01)
        return {"id": step["id"], "ok": True, "output": f"ran {step['id']}"}

    deferred_res = asyncio.run(execute_independent_wave(dag, _run_step, max_concurrency=3))
    assert deferred_res["ok"] is True
    assert deferred_res["succeeded_ids"] == ["s1", "s2"]
    assert deferred_res["deferred_ids"] == ["s3", "s4"]

    cyclic = [
        {"id": "a", "depends_on": ["b"]},
        {"id": "b", "depends_on": ["a"]},
    ]
    with pytest.raises(ValueError, match="Cyclic or unsatisfiable"):
        partition_dependency_waves(cyclic)


def test_goal_planner_execute_plan_uses_fanout_waves(tmp_path: Path) -> None:
    async def _scenario() -> dict[str, Any]:
        eng = GoalPlannerEngine(plans_path=tmp_path / "goal_plans.json")
        plan = await eng.create_plan(
            "Parallel fan-out smoke test",
            title="Fan-Out DAG",
            workspace_path=str(tmp_path),
            milestones=[
                {
                    "id": "m1",
                    "title": "Build",
                    "tasks": [
                        {"id": "t1", "title": "Task 1", "prompt": "p1", "depends_on": [], "max_retries": 0},
                        {"id": "t2", "title": "Task 2", "prompt": "p2", "depends_on": [], "max_retries": 0},
                        {"id": "t3", "title": "Task 3", "prompt": "p3", "depends_on": [], "max_retries": 0},
                        {"id": "t4", "title": "Merge", "prompt": "p4", "depends_on": ["t1", "t2", "t3"], "max_retries": 0},
                    ],
                }
            ],
        )
        seen_wave_order: list[str] = []

        async def _runner(_plan: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
            seen_wave_order.append(task["id"])
            await asyncio.sleep(0.03 if task["id"] != "t4" else 0.01)
            return {"ok": True, "output": f"done {task['id']}"}

        res = await eng.execute_plan(plan["id"], task_runner=_runner, max_parallel=3)
        assert seen_wave_order[-1] == "t4"
        return res

    res = asyncio.run(_scenario())
    assert res["ok"] is True
    assert len(res["waves"]) == 2
    assert res["waves"][0]["peak_concurrency"] == 3
    assert res["waves"][0]["succeeded_ids"] == ["t1", "t2", "t3"]
    assert res["waves"][1]["succeeded_ids"] == ["t4"]
    assert "Wave 1 (3/3 ok)" in res["merged_summary"]
    assert "Wave 2 (1/1 ok)" in res["merged_summary"]


def test_darwin_ladder_l2_planner_parallel_fanout_passes() -> None:
    root = Path(__file__).resolve().parent.parent
    passed, detail = _l2_planner_parallel_fanout(root)
    assert passed is True, detail

    ladder = run_darwin_ladder(root)
    entry = next(r for r in ladder["challenges"] if r["id"] == "l2_planner_parallel_fanout")
    assert entry["passed"] is True, entry["detail"]


def test_planner_skips_precompleted_and_surfaces_wave_summary(tmp_path: Path) -> None:
    import json
    from core.bus import EventBus
    from core.planner import register_planner_tools
    from core.tools.registry import ToolContext, ToolRegistry

    async def _scenario() -> tuple[list[dict[str, Any]], dict[str, Any], str, list[str]]:
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        events: list[dict[str, Any]] = []
        bus.subscribe("planner.plan.updated", lambda ev: events.append(dict(ev.payload)))
        eng = GoalPlannerEngine(plans_path=tmp_path / "goal_plans.json", bus=bus)
        try:
            plan = await eng.create_plan(
                "Resume DAG safely",
                title="Resume DAG",
                workspace_path=str(tmp_path),
                milestones=[
                    {
                        "id": "m1",
                        "title": "Build",
                        "tasks": [
                            {"id": "t_done", "title": "Already done", "prompt": "p0", "depends_on": [], "status": "completed"},
                            {"id": "t_next", "title": "Next", "prompt": "p1", "depends_on": ["t_done"], "max_retries": 0},
                        ],
                    }
                ],
            )
            executed: list[str] = []

            async def _runner(_plan: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
                executed.append(task["id"])
                return {"ok": True, "output": f"ran {task['id']}"}

            res = await eng.execute_plan(plan["id"], task_runner=_runner, max_parallel=2)
            await bus.drain()

            # Also verify goal_plan_manage(action="execute") returns waves & merged_summary
            plan2 = await eng.create_plan(
                "Tool exec summary",
                title="Tool DAG",
                workspace_path=str(tmp_path),
                milestones=[
                    {
                        "id": "m1",
                        "title": "Run",
                        "tasks": [
                            {"id": "a", "title": "A", "prompt": "pa", "depends_on": [], "max_retries": 0},
                            {"id": "b", "title": "B", "prompt": "pb", "depends_on": [], "max_retries": 0},
                        ],
                    }
                ],
            )
            reg = ToolRegistry()
            register_planner_tools(reg, eng)
            tctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))
            tool_res = await reg.execute("goal_plan_manage", {"action": "execute", "plan_id": plan2["id"]}, tctx)
            assert tool_res.ok
            await bus.drain()
            assert res["ok"] is True
            return events, json.loads(tool_res.output), tool_res.summary, executed
        finally:
            await bus.shutdown()

    events, tool_payload, tool_summary, executed = asyncio.run(_scenario())
    assert executed == ["t_next"]
    assert any("wave" in ev and "merged_summary" in ev for ev in events)
    assert any("waves" in ev and "merged_summary" in ev and str(ev.get("note", "")).startswith("finished:") for ev in events)
    assert len(tool_payload["waves"]) == 1
    assert "Wave 1 (2/2 ok)" in tool_payload["merged_summary"]
    assert "Wave 1 (2/2 ok)" in tool_summary
