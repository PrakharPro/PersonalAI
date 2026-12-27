from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.belief_graph import BeliefGraph
from core.cognition.plan_fanout_executor import (
    branch_hypothesis_id,
    execute_independent_wave,
    score_and_rank_branches,
)


def test_failing_branch_drops_below_succeeding_branch_in_belief_ranking(tmp_path: Path) -> None:
    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    topic = "plan:epic2-ranking"
    steps = [
        {"id": "b_fail", "title": "Failing Branch", "depends_on": []},
        {"id": "b_pass", "title": "Succeeding Branch", "depends_on": []},
    ]

    async def _runner(step: dict[str, Any]) -> dict[str, Any]:
        if step["id"] == "b_fail":
            return {"id": step["id"], "ok": False, "error": "assertion mismatch"}
        return {"id": step["id"], "ok": True, "output": "verified green"}

    res = asyncio.run(
        execute_independent_wave(
            steps,
            _runner,
            belief_graph=bg,
            belief_topic=topic,
        )
    )
    assert res["ok"] is False
    assert res["belief_topic"] == topic
    assert res["pruned_ids"] == []
    assert res["succeeded_ids"] == ["b_pass"]
    assert res["failed_ids"] == ["b_fail"]

    ranking = res["belief_ranking"]
    assert len(ranking) == 2
    assert ranking[0]["metadata"]["step_id"] == "b_pass"
    assert ranking[1]["metadata"]["step_id"] == "b_fail"
    assert ranking[0]["confidence"] > ranking[1]["confidence"]
    assert ranking[0]["net_evidence"] > 0.0
    assert ranking[1]["net_evidence"] < 0.0
    assert ranking[0]["status"] == "supported"

    bg_ranked = bg.rank_hypotheses(topic)
    assert [h.id for h in bg_ranked] == [
        branch_hypothesis_id(topic, "b_pass"),
        branch_hypothesis_id(topic, "b_fail"),
    ]
    assert bg_ranked[0].confidence > bg_ranked[1].confidence
    assert res["belief_summary"]["leading_hypothesis_id"] == bg_ranked[0].id


def test_repeated_failures_mark_disproven_and_prune_early(tmp_path: Path) -> None:
    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    topic = "plan:epic2-prune"
    steps = [
        {"id": "flaky", "title": "Disproven Branch", "depends_on": []},
        {"id": "solid", "title": "Healthy Branch", "depends_on": []},
    ]
    executed: list[str] = []

    async def _runner(step: dict[str, Any]) -> dict[str, Any]:
        executed.append(step["id"])
        if step["id"] == "flaky":
            return {"id": step["id"], "ok": False, "error": "still failing"}
        return {"id": step["id"], "ok": True, "output": "ok"}

    # Two failures at refute_weight=1.0 drive posterior <= 0.20 (disproven).
    asyncio.run(execute_independent_wave(steps, _runner, belief_graph=bg, belief_topic=topic, wave_index=0))
    wave2 = asyncio.run(execute_independent_wave(steps, _runner, belief_graph=bg, belief_topic=topic, wave_index=1))
    flaky_res = next(r for r in wave2["results"] if r["id"] == "flaky")
    assert flaky_res["belief_status"] == "disproven"
    assert flaky_res["belief_confidence"] <= 0.20

    # Third wave with prune_disproven=True skips the disproven branch without calling runner.
    executed.clear()
    wave3 = asyncio.run(
        execute_independent_wave(
            steps,
            _runner,
            belief_graph=bg,
            belief_topic=topic,
            wave_index=2,
            prune_disproven=True,
        )
    )
    assert wave3["pruned_ids"] == ["flaky"]
    assert wave3["wave_size"] == 1
    assert executed == ["solid"]
    assert wave3["ok"] is True

    # With prune_disproven=False, the disproven branch still executes.
    executed.clear()
    wave4 = asyncio.run(
        execute_independent_wave(
            steps,
            _runner,
            belief_graph=bg,
            belief_topic=topic,
            wave_index=3,
            prune_disproven=False,
        )
    )
    assert wave4["pruned_ids"] == []
    assert executed == ["flaky", "solid"]


def test_falsifier_failure_immediately_disproves_and_persists_to_sqlite(tmp_path: Path) -> None:
    db_path = tmp_path / "beliefs.sqlite3"
    bg = BeliefGraph(db_path=db_path)
    topic = "plan:epic2-falsifier"
    steps = [
        {"id": "bad", "title": "Broken Invariant", "depends_on": []},
        {"id": "good", "title": "Valid Path", "depends_on": []},
    ]

    async def _runner(step: dict[str, Any]) -> dict[str, Any]:
        if step["id"] == "bad":
            return {"id": step["id"], "ok": False, "error": "invariant violated", "is_falsifier": True}
        return {"id": step["id"], "ok": True, "output": "passed"}

    asyncio.run(execute_independent_wave(steps, _runner, belief_graph=bg, belief_topic=topic))

    bg_reloaded = BeliefGraph(db_path=db_path)
    ranked = score_and_rank_branches(bg_reloaded, topic=topic)
    assert len(ranked) == 2
    assert ranked[0]["metadata"]["step_id"] == "good"
    assert ranked[1]["metadata"]["step_id"] == "bad"
    assert ranked[1]["status"] == "disproven"
    assert ranked[1]["confidence"] <= 0.10
    assert "invariant violated" in ranked[1]["falsification_reason"]


def test_execute_independent_wave_without_belief_graph_is_backwards_compatible() -> None:
    steps = [
        {"id": "a", "title": "A", "depends_on": []},
        {"id": "b", "title": "B", "depends_on": []},
    ]

    async def _runner(step: dict[str, Any]) -> dict[str, Any]:
        return {"id": step["id"], "ok": True, "output": f"done {step['id']}"}

    res = asyncio.run(execute_independent_wave(steps, _runner))
    assert res["ok"] is True
    assert res["wave_size"] == 2
    assert res["succeeded_ids"] == ["a", "b"]
    assert res["failed_ids"] == []
    assert res["deferred_ids"] == []
    assert res["pruned_ids"] == []
    assert res["belief_topic"] is None
    assert res["belief_ranking"] == []
    assert res["belief_summary"] is None


def test_live_goal_planner_prunes_disproven_branch_and_exposes_belief_ranking(tmp_path: Path) -> None:
    import json
    from core.bus import EventBus
    from core.planner import GoalPlannerEngine, register_planner_tools
    from core.tools.registry import ToolContext, ToolRegistry

    async def _scenario() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]], list[str]]:
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        events: list[dict[str, Any]] = []
        bus.subscribe("planner.plan.updated", lambda ev: events.append(dict(ev.payload)))
        eng = GoalPlannerEngine(plans_path=tmp_path / "goal_plans.json", bus=bus)
        try:
            plan = await eng.create_plan(
                "Verify BeliefGraph live pruning",
                title="Live Belief Pruning",
                workspace_path=str(tmp_path),
                milestones=[
                    {
                        "id": "m1",
                        "title": "Branches",
                        "tasks": [
                            {"id": "t_good", "title": "Good Branch", "prompt": "p_good", "depends_on": [], "max_retries": 0},
                            {"id": "t_bad", "title": "Bad Branch", "prompt": "p_bad", "depends_on": [], "max_retries": 0},
                        ],
                    }
                ],
            )
            executed: list[str] = []

            async def _runner(_plan: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
                executed.append(task["id"])
                if task["id"] == "t_bad":
                    return {"ok": False, "error": "fatal invariant", "is_falsifier": True}
                return {"ok": True, "output": "verified green"}

            res1 = await eng.execute_plan(plan["id"], task_runner=_runner, max_replans=0)
            # Re-queue the disproven branch and execute again through the live goal_plan_manage tool.
            eng.task_action(plan["id"], "t_bad", "retry")
            executed.clear()

            reg = ToolRegistry()
            register_planner_tools(reg, eng)
            tctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))
            exec_tool = await reg.execute("goal_plan_manage", {"action": "execute", "plan_id": plan["id"]}, tctx)
            get_tool = await reg.execute("goal_plan_manage", {"action": "get", "plan_id": plan["id"]}, tctx)
            await bus.drain()
            assert exec_tool.ok
            assert get_tool.ok
            assert "pruned=1" in exec_tool.summary
            return res1, json.loads(exec_tool.output), json.loads(get_tool.output), events, executed
        finally:
            await bus.shutdown()

    res1, tool_exec, tool_get, events, executed = asyncio.run(_scenario())

    # Wave 1 recorded both branches and disproved t_bad below t_good.
    assert res1["belief_summary"]["disproven_count"] == 1
    assert res1["belief_ranking"][0]["metadata"]["step_id"] == "t_good"
    assert res1["belief_ranking"][1]["metadata"]["step_id"] == "t_bad"
    assert res1["belief_ranking"][1]["status"] == "disproven"

    # Wave 2 (via goal_plan_manage) pruned t_bad before executing it and marked it skipped.
    assert executed == []
    assert tool_exec["pruned_ids"] == ["t_bad"]
    assert tool_exec["belief_ranking"][0]["metadata"]["step_id"] == "t_good"
    assert tool_exec["belief_ranking"][1]["metadata"]["step_id"] == "t_bad"
    assert tool_exec["belief_ranking"][1]["status"] == "disproven"
    t_bad_state = next(t for m in tool_exec["plan"]["milestones"] for t in m["tasks"] if t["id"] == "t_bad")
    assert t_bad_state["status"] == "skipped"
    assert "BeliefGraph" in t_bad_state["error"]

    # goal_plan_manage(action="get") exposes ranking & summary to Kiri.
    assert tool_get["belief_summary"]["disproven_count"] == 1
    assert tool_get["belief_ranking"][0]["metadata"]["step_id"] == "t_good"

    # Bus events carry belief_ranking and pruned_ids.
    assert any(ev.get("pruned_ids") == ["t_bad"] and len(ev.get("belief_ranking") or []) == 2 for ev in events)

