from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.team import (
    TEAM_ROLE_PRESETS,
    TeamCoordinator,
    TeamMember,
    TeamRun,
    register_team_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.workflows import (
    WorkflowEngine,
    register_workflow_tools,
)


# ---------------------------------------------------------------------------
# 1. TeamCoordinator: parallel_swarm, pipeline, debate_review, cancel, tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_team_coordinator_parallel_swarm_shared_board_and_events() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[tuple[str, dict[str, Any]]] = []
    for topic in ("team.run.started", "team.member.update", "team.board.post", "team.run.finished"):
        bus.subscribe(topic, lambda ev, t=topic: events.append((t, dict(ev.payload))))

    active = [0]
    max_concurrent = [0]
    seen_prompts: dict[str, str] = {}

    async def _runner(run: TeamRun, member: TeamMember, prompt: str) -> dict[str, Any]:
        seen_prompts[member.name] = prompt
        if member.name != "synthesizer":
            active[0] += 1
            max_concurrent[0] = max(max_concurrent[0], active[0])
            await asyncio.sleep(0.05)
            active[0] -= 1
            return {
                "ok": True,
                "output": f"Deliverable from {member.name}",
                "changed_files": [f"{member.name}.py"] if member.role == "coder" else [],
                "worktree_path": "/tmp/wt_coder" if member.role == "coder" else "",
                "diff_stat": "1 file changed" if member.role == "coder" else "",
            }
        return {
            "ok": True,
            "output": "Unified synthesis of all specialist deliverables.",
        }

    coord = TeamCoordinator(bus=bus, member_runner=_runner)
    try:
        run = await coord.start_team(
            "Design and implement caching layer",
            mode="parallel_swarm",
            roles=["researcher", "architect", "coder"],
            workspace_path="C:/repo",
            thread_id="thr_team_1",
            wait=True,
        )
        await bus.drain()

        assert run.status == "completed"
        assert max_concurrent[0] == 3  # All 3 specialists ran concurrently!
        assert "Unified synthesis" in run.final_output
        # Synthesizer received shared TeamBoard posts from all 3 specialists
        synth_prompt = seen_prompts["synthesizer"]
        assert "Deliverable from researcher" in synth_prompt
        assert "Deliverable from architect" in synth_prompt
        assert "Deliverable from coder" in synth_prompt
        assert "coder.py" in synth_prompt

        board = coord.get_board(run.id)
        assert len(board) == 5  # coordinator + 3 specialists + synthesizer
        assert [t for t, _ in events].count("team.run.started") == 1
        assert [t for t, _ in events].count("team.run.finished") == 1
        assert any(t == "team.member.update" and p.get("changed_files") == ["coder.py"] for t, p in events)
        assert any(t == "team.board.post" and p.get("author") == "synthesizer" for t, p in events)

        assert coord.get_run(run.id) is not None
        assert len(coord.list_runs()) == 1
        assert {"researcher", "architect", "coder", "reviewer", "tester", "designer"} <= set(TEAM_ROLE_PRESETS.keys())
    finally:
        await coord.shutdown()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_team_coordinator_pipeline_and_debate_review() -> None:
    order: list[str] = []
    prompts: dict[str, str] = {}

    async def _runner(_run: TeamRun, member: TeamMember, prompt: str) -> dict[str, Any]:
        order.append(member.name)
        prompts[member.name] = prompt
        if member.role == "architect":
            return {"ok": True, "output": "ARCH_BLUEPRINT_V1"}
        if member.role == "coder" and not member.name.endswith("-r2"):
            return {"ok": True, "output": "CODE_V1", "changed_files": ["src/cache.py"]}
        if member.role == "tester":
            return {"ok": True, "output": "TESTS_ALL_GREEN"}
        if member.role == "reviewer":
            return {"ok": True, "output": "CRITIQUE: add TTL expiry check"}
        return {"ok": True, "output": "CODE_V2_WITH_TTL", "changed_files": ["src/cache.py"]}

    coord = TeamCoordinator(member_runner=_runner)
    try:
        # 1. Pipeline mode: sequential handoff with previous output + changed files
        pipe_run = await coord.start_team(
            "Build cache",
            mode="pipeline",
            roles=["architect", "coder", "tester"],
            wait=True,
        )
        assert pipe_run.status == "completed"
        assert order == ["architect", "coder", "tester"]
        assert "ARCH_BLUEPRINT_V1" in prompts["coder"]
        assert "CODE_V1" in prompts["tester"]
        assert "src/cache.py" in prompts["tester"]
        assert pipe_run.final_output == "TESTS_ALL_GREEN"

        # 2. Debate-Review mode: builder -> reviewer critique -> builder-r2 revision
        order.clear()
        prompts.clear()
        debate_run = await coord.start_team(
            "Harden cache eviction",
            mode="debate_review",
            roles=["coder", "reviewer"],
            wait=True,
        )
        assert debate_run.status == "completed"
        assert order == ["coder", "reviewer", "coder-r2"]
        assert "CODE_V1" in prompts["reviewer"]
        assert "CRITIQUE: add TTL expiry check" in prompts["coder-r2"]
        assert debate_run.final_output == "CODE_V2_WITH_TTL"
    finally:
        await coord.shutdown()


@pytest.mark.asyncio
async def test_team_coordinator_cancel_and_tools() -> None:
    gate = asyncio.Event()

    async def _slow_runner(_run: TeamRun, member: TeamMember, _prompt: str) -> dict[str, Any]:
        if member.role == "researcher":
            await gate.wait()
        return {"ok": True, "output": f"ok:{member.name}"}

    coord = TeamCoordinator(member_runner=_slow_runner)
    reg = ToolRegistry()
    register_team_tools(reg, coord)
    ctx = ToolContext(registry=reg)

    try:
        # Start non-blocking team via team_run tool, inspect, then cancel via team_inspect
        r_start = await reg.execute(
            "team_run",
            {"goal": "Slow analysis", "mode": "parallel_swarm", "roles": ["researcher"], "wait": False},
            ctx,
        )
        assert r_start.ok
        rid = json.loads(r_start.output)["run"]["id"]

        await asyncio.sleep(0.03)
        r_stat = await reg.execute("team_inspect", {"action": "status", "run_id": rid}, ctx)
        assert r_stat.ok
        assert json.loads(r_stat.output)["run"]["status"] == "running"

        r_cancel = await reg.execute("team_inspect", {"action": "cancel", "run_id": rid}, ctx)
        assert r_cancel.ok
        await asyncio.sleep(0.03)
        assert coord.get_run(rid)["status"] == "cancelled"

        r_board = await reg.execute("team_inspect", {"action": "board", "run_id": rid}, ctx)
        assert r_board.ok
        assert len(json.loads(r_board.output)["board"]) >= 1

        r_list = await reg.execute("team_inspect", {"action": "list"}, ctx)
        assert r_list.ok
        assert any(item["id"] == rid for item in json.loads(r_list.output)["runs"])
    finally:
        await coord.shutdown()


# ---------------------------------------------------------------------------
# 2. WorkflowEngine: starter templates, CRUD, interpolation, if_contains, on_error, events, tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workflow_engine_templates_crud_interpolation_conditionals_and_events(tmp_path: Path) -> None:
    wf_path = tmp_path / "workflows.json"
    runs_path = tmp_path / "workflow_runs.json"
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    progress_events: list[dict[str, Any]] = []
    finished_events: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    notifies: list[dict[str, Any]] = []
    bus.subscribe("workflow.run.progress", lambda ev: progress_events.append(dict(ev.payload)))
    bus.subscribe("workflow.run.finished", lambda ev: finished_events.append(dict(ev.payload)))
    bus.subscribe("chat.artifact", lambda ev: artifacts.append(dict(ev.payload)))
    bus.subscribe("workflow.notify", lambda ev: notifies.append(dict(ev.payload)))

    seen_prompts: list[str] = []

    async def _prompt_runner(prompt: str, _cfg: dict[str, Any]) -> str:
        seen_prompts.append(prompt)
        return f"PROMPT_OUT({prompt})"

    async def _tool_runner(tool_name: str, args: dict[str, Any]) -> str:
        return f"TOOL:{tool_name}:{args.get('query', '')}"

    eng = WorkflowEngine(
        workflows_path=wf_path,
        runs_path=runs_path,
        bus=bus,
        prompt_runner=_prompt_runner,
        tool_runner=_tool_runner,
    )
    try:
        # 1. Pre-seeded with 4 starter templates persisted on disk
        templates = eng.list_workflows()
        assert len(templates) == 4
        assert wf_path.is_file()
        tpl_names = {t["name"] for t in templates}
        assert "PR & Diff Reviewer" in tpl_names
        assert "Test-Fix Verification Pipeline" in tpl_names

        # 2. Create custom workflow testing python -> on_error=continue -> if_contains skip -> prompt interpolation -> canvas -> notify
        saved = eng.save_workflow(
            {
                "id": "wf_custom_1",
                "name": "Interpolated Pipeline",
                "description": "End-to-end test workflow",
                "nodes": [
                    {
                        "id": "py1",
                        "label": "Compute Base",
                        "kind": "python",
                        "config": {"code": "print(r'BASE={{input}}|WS={{workspace}}')"},
                    },
                    {
                        "id": "fail_soft",
                        "label": "Soft Failing Python",
                        "kind": "python",
                        "config": {"code": "import sys; print('SOFT_ERR_MARKER'); sys.exit(1)"},
                        "on_error": "continue",
                    },
                    {
                        "id": "skipped_step",
                        "label": "Only On Magic Token",
                        "kind": "prompt",
                        "config": {"prompt": "Should not run"},
                        "if_contains": "NONEXISTENT_TOKEN_XYZ",
                    },
                    {
                        "id": "summarize",
                        "label": "Summarize Step",
                        "kind": "prompt",
                        "config": {"prompt": "Prev={{prev.output}} | Py1={{steps.py1.output}}"},
                    },
                    {
                        "id": "render",
                        "label": "Canvas Output",
                        "kind": "canvas",
                        "config": {"kind": "markdown", "title": "Result {{input}}", "content": "{{prev.output}}"},
                    },
                    {
                        "id": "alert",
                        "label": "Notify Done",
                        "kind": "notify",
                        "config": {"title": "Pipeline Done", "message": "{{steps.py1.output}}"},
                    },
                ],
            }
        )
        assert saved["id"] == "wf_custom_1"

        run = await eng.run_workflow(
            "wf_custom_1",
            initial_input="alpha",
            workspace_path=str(tmp_path),
            thread_id="thr_wf",
        )
        await bus.drain()

        assert run["ok"] is True
        assert run["status"] == "completed"
        by_id = {s["node_id"]: s for s in run["steps"]}
        assert by_id["py1"]["status"] == "completed"
        assert f"BASE=alpha|WS={tmp_path}" in by_id["py1"]["output"]
        assert by_id["fail_soft"]["status"] == "failed"
        assert by_id["skipped_step"]["status"] == "skipped"
        assert by_id["summarize"]["status"] == "completed"
        assert "Prev=SOFT_ERR_MARKER" in seen_prompts[0]
        assert f"Py1=BASE=alpha|WS={tmp_path}" in seen_prompts[0]
        assert len(artifacts) == 1
        assert artifacts[0]["title"] == "Result alpha"
        assert len(notifies) == 1
        assert len(finished_events) == 1
        assert any(p["node_id"] == "skipped_step" and p["status"] == "skipped" for p in progress_events)

        # 3. Reload from disk confirms persistence of workflows + runs
        eng2 = WorkflowEngine(workflows_path=wf_path, runs_path=runs_path)
        assert eng2.get_workflow("wf_custom_1") is not None
        assert len(eng2.list_runs()) == 1

        # 4. workflow_manage tool CRUD & run + tier_resolver
        reg = ToolRegistry()
        register_workflow_tools(reg, eng)
        assert reg.resolve_tier("workflow_manage", {"action": "list"}) == ToolTier.READ_ONLY
        assert reg.resolve_tier("workflow_manage", {"action": "runs"}) == ToolTier.READ_ONLY
        assert reg.resolve_tier("workflow_manage", {"action": "create"}) == ToolTier.SAFE_WRITE

        tctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path), thread_id="thr_wf")
        r_create = await reg.execute(
            "workflow_manage",
            {
                "action": "create",
                "name": "Research Quick",
                "nodes": [
                    {"id": "res", "label": "Search", "kind": "research", "config": {"query": "{{input}}"}},
                ],
            },
            tctx,
        )
        assert r_create.ok
        new_id = json.loads(r_create.output)["workflow"]["id"]

        r_run = await reg.execute("workflow_manage", {"action": "run", "workflow_id": new_id, "input": "sqlite fts5"}, tctx)
        assert r_run.ok
        assert json.loads(r_run.output)["final_output"] == "TOOL:web_search:sqlite fts5"

        r_runs = await reg.execute("workflow_manage", {"action": "runs"}, tctx)
        assert r_runs.ok
        assert len(json.loads(r_runs.output)["runs"]) == 2

        r_del = await reg.execute("workflow_manage", {"action": "delete", "workflow_id": new_id}, tctx)
        assert r_del.ok
        assert eng.get_workflow(new_id) is None
    finally:
        await bus.shutdown()
