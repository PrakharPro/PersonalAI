from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.cognition.code_world_model import simulate_plan
from core.planner import GoalPlannerEngine, register_planner_tools
from core.rsi.athena.darwin_l5_mcts import _l5_programmatic_code_world_model
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


def test_l5_darwin_exam_passes() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    ok, detail = _l5_programmatic_code_world_model(repo_root)
    assert ok is True, detail


def test_simulate_plan_isolates_state_and_rejects_violations() -> None:
    initial = {"credits": 10, "locks": 0, "tags": ["start"], "done": False}

    def _mutate_bad(s: dict[str, Any]) -> dict[str, Any]:
        s["tags"].append("bad")
        s["credits"] -= 12
        return s

    def _raise_step(_s: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")

    res = simulate_plan(
        initial,
        {
            "greedy": [
                lambda s: {**s, "credits": s["credits"] - 6},
                lambda s: {**s, "locks": 2},
                lambda s: {**s, "done": True},
            ],
            "mutator": [_mutate_bad],
            "crasher": [_raise_step],
            "safe": [
                ("spend_1", lambda s: {**s, "credits": s["credits"] - 3}),
                ("lock", lambda s: {**s, "locks": 1}),
                ("spend_2", lambda s: {**s, "credits": s["credits"] - 3}),
                ("unlock", lambda s: {**s, "locks": 0}),
                ("finish", lambda s: {**s, "done": True}),
            ],
        },
        invariants={
            "non_negative_credits": lambda s: s["credits"] >= 0,
            "single_lock": lambda s: s["locks"] <= 1,
        },
    )

    assert res["ok"] is True
    assert res["selected_plan"] == "safe"
    assert set(res["rejected_plans"]) == {"greedy", "mutator", "crasher"}
    assert "single_lock" in res["rejected_plans"]["greedy"]["violated_invariants"]
    assert "non_negative_credits" in res["rejected_plans"]["mutator"]["violated_invariants"]
    assert "step_error" in res["rejected_plans"]["crasher"]["failure_reason"]
    # Initial state must remain untouched
    assert initial == {"credits": 10, "locks": 0, "tags": ["start"], "done": False}

    # Raising invariant also rejects cleanly
    def _exploding_inv(_s: dict[str, Any]) -> bool:
        raise KeyError("missing_field")

    inv_res = simulate_plan({"x": 1}, {"p": [lambda s: {**s, "x": 2}]}, invariants=[_exploding_inv])
    assert inv_res["ok"] is False
    assert inv_res["selected_plan"] is None
    assert "raised KeyError" in inv_res["rejected_plans"]["p"]["failure_reason"]


def test_simulate_plan_declarative_actions_goal_and_score() -> None:
    res = simulate_plan(
        {"credits": 10, "temp": "drop_me", "ready": False, "done": False},
        {
            "incomplete": [
                {"name": "spend", "add": {"credits": -2}},
            ],
            "blocked": [
                {"name": "needs_ready", "require": {"ready": True}, "set": {"done": True}},
            ],
            "good": [
                {"name": "prepare", "require": {"credits": {"min": 5}}, "set": {"ready": True}, "del": ["temp"]},
                {"name": "execute", "add": {"credits": -4}, "set": {"done": True}},
            ],
            "expensive": [
                {"name": "prepare", "set": {"ready": True}},
                {"name": "execute", "add": {"credits": -9}, "set": {"done": True}},
            ],
        },
        goal_predicate=lambda s: bool(s.get("done")),
        score_fn=lambda s: float(s.get("credits", 0)),
    )

    assert res["ok"] is True
    assert res["selected_plan"] == "good"
    assert set(res["rejected_plans"]) == {"incomplete", "blocked"}
    assert res["rejected_plans"]["incomplete"]["failure_reason"] == "goal_not_met"
    assert "require failed" in res["rejected_plans"]["blocked"]["failure_reason"]
    assert "temp" not in res["selected_result"]["final_state"]
    assert res["selected_result"]["score"] == 6.0


@pytest.mark.asyncio
async def test_planner_evaluate_plan_dag_and_execute_integration(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[dict[str, Any]] = []
    bus.subscribe("planner.plan.updated", lambda ev: events.append(dict(ev.payload)))
    eng = GoalPlannerEngine(plans_path=tmp_path / "plans.json", bus=bus)

    try:
        # 1. Valid acyclic DAG where declaration order is reversed (serial_order deadlocks, topological_wave succeeds)
        dag = await eng.create_plan(
            "Build module",
            workspace_path=str(tmp_path),
            milestones=[
                {
                    "id": "m1",
                    "title": "DAG",
                    "tasks": [
                        {"id": "t_test", "title": "Test", "prompt": "test", "depends_on": ["t_build"], "max_retries": 0},
                        {"id": "t_build", "title": "Build", "prompt": "build", "depends_on": [], "max_retries": 0},
                    ],
                }
            ],
        )
        sim_ok = eng.evaluate_plan(dag["id"], max_parallel=2)
        assert sim_ok["ok"] is True
        assert sim_ok["selected_plan"] == "topological_wave"
        assert "serial_order" in sim_ok["rejected_plans"]

        # 2. Cyclic DAG fails simulation due to deadlock invariant
        cyclic = await eng.create_plan(
            "Cyclic plan",
            workspace_path=str(tmp_path),
            milestones=[
                {
                    "id": "m1",
                    "title": "Cycle",
                    "tasks": [
                        {"id": "a", "title": "A", "prompt": "a", "depends_on": ["b"], "max_retries": 0},
                        {"id": "b", "title": "B", "prompt": "b", "depends_on": ["a"], "max_retries": 0},
                    ],
                }
            ],
        )
        sim_cyc = eng.evaluate_plan(cyclic["id"], max_parallel=2)
        assert sim_cyc["ok"] is False
        assert sim_cyc["selected_plan"] is None
        assert "no_deadlock" in sim_cyc["rejected_plans"]["topological_wave"]["violated_invariants"]

        # 3. Explicit state/candidates passthrough
        direct = eng.evaluate_plan(
            initial_state={"credits": 5, "done": False},
            candidate_plans={"bad": [{"add": {"credits": -8}}], "ok": [{"add": {"credits": -2}, "set": {"done": True}}]},
            invariants=[lambda s: s["credits"] >= 0],
        )
        assert direct["ok"] is True
        assert direct["selected_plan"] == "ok"

        # 4. Tool registration & READ_ONLY tier for simulate_plan (before execute_plan)
        reg = ToolRegistry()
        register_planner_tools(reg, eng)
        assert reg.resolve_tier("goal_plan_manage", {"action": "simulate_plan"}) == ToolTier.READ_ONLY
        tctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))

        r_dag_pre = await reg.execute("goal_plan_manage", {"action": "simulate_plan", "plan_id": dag["id"]}, tctx)
        assert r_dag_pre.ok is True
        pre_out = json.loads(r_dag_pre.output)
        assert pre_out["selected_plan"] == "topological_wave"
        assert "serial_order" in pre_out["rejected_plans"]

        # 5. execute_plan includes plan_simulation and emits simulate_plan event note
        async def _runner(_plan: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "output": f"ran {task['id']}"}

        exec_res = await eng.execute_plan(dag["id"], task_runner=_runner, max_parallel=2)
        await bus.drain()
        assert exec_res["ok"] is True
        assert exec_res["plan_simulation"]["selected_plan"] == "topological_wave"
        assert any(ev.get("note") == "simulate_plan" for ev in events)

        # 6. Post-execution simulate_plan preserves insertion order on tie (topological_wave)
        r_dag = await reg.execute("goal_plan_manage", {"action": "simulate_plan", "plan_id": dag["id"]}, tctx)
        assert r_dag.ok is True
        assert json.loads(r_dag.output)["selected_plan"] == "topological_wave"

        r_decl = await reg.execute(
            "goal_plan_manage",
            {
                "action": "simulate_plan",
                "initial_state": {"credits": 10, "done": False},
                "candidate_plans": {"a": [{"add": {"credits": -3}, "set": {"done": True}}]},
            },
            tctx,
        )
        assert r_decl.ok is True
        assert json.loads(r_decl.output)["selected_plan"] == "a"
    finally:
        await bus.shutdown()
