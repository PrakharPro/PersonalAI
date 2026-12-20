from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.council import CouncilEngine, CouncilSeat, register_council_tools
from core.missions import MissionEngine, register_mission_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


# ---------------------------------------------------------------------------
# 1. MissionEngine: CRUD, incremental scratchpad, findings, pause/resume, events, tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mission_engine_crud_incremental_scratchpad_findings_and_events(tmp_path: Path) -> None:
    now = [1000.0]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    seen_events: list[tuple[str, dict[str, Any]]] = []
    for topic in ("mission.run.started", "mission.finding", "mission.run.finished"):
        bus.subscribe(topic, lambda ev, t=topic: seen_events.append((t, dict(ev.payload))))

    seen_scratchpads: list[str] = []

    async def _cycle_runner(mission: dict[str, Any]) -> dict[str, Any]:
        seen_scratchpads.append(mission["scratchpad_md"])
        cycle_no = mission["run_count"] + 1
        updated_pad = (mission["scratchpad_md"] + f"\n- Cycle {cycle_no}: checked dependencies").strip()
        if cycle_no == 1:
            return {
                "summary": "Initial baseline scan done.",
                "scratchpad_md": updated_pad,
                "findings": [
                    {
                        "urgency": "important",
                        "title": "Outdated package detected",
                        "summary": "httpx 0.27 available",
                    }
                ],
                "completed": False,
            }
        return {
            "summary": "Follow-up cycle verified patch.",
            "scratchpad_md": updated_pad + "\n- Verified clean.",
            "findings": [
                {
                    "urgency": "actionable",
                    "title": "PR ready to merge",
                    "summary": "All tests green after bump",
                }
            ],
            "completed": False,
        }

    db_path = tmp_path / "missions.db"
    eng = MissionEngine(db_path=db_path, bus=bus, cycle_runner=_cycle_runner, clock=lambda: now[0])
    try:
        m = eng.create_mission(
            "Dependency Watchdog",
            "Monitor repo dependencies and test health",
            objective_criteria="Zero known CVEs",
            workspace_path=str(tmp_path),
            cadence_s=600,
        )
        assert m["id"] > 0
        assert m["status"] == "active"
        assert m["run_count"] == 0

        # Cycle 1
        r1 = await eng.run_mission_now(m["id"])
        assert r1["ok"] is True
        assert r1["mission"]["run_count"] == 1
        assert "Cycle 1: checked dependencies" in r1["mission"]["scratchpad_md"]
        assert len(r1["findings"]) == 1
        assert r1["findings"][0]["urgency"] == "important"

        # Cycle 2 receives Cycle 1's persistent scratchpad incrementally!
        now[0] += 600.0
        r2 = await eng.run_mission_now(m["id"])
        assert r2["ok"] is True
        assert r2["mission"]["run_count"] == 2
        assert seen_scratchpads[0] == ""
        assert "Cycle 1: checked dependencies" in seen_scratchpads[1]
        assert "Cycle 2: checked dependencies" in r2["mission"]["scratchpad_md"]
        assert "Verified clean." in r2["mission"]["scratchpad_md"]

        await bus.drain()
        assert [t for t, _ in seen_events].count("mission.run.started") == 2
        assert [t for t, _ in seen_events].count("mission.finding") == 2
        assert [t for t, _ in seen_events].count("mission.run.finished") == 2

        # Findings list & acknowledgement
        findings = eng.list_findings(m["id"])
        assert len(findings) == 2
        assert findings[0]["acknowledged"] is False
        assert eng.acknowledge_finding(findings[0]["id"]) is True
        assert eng.list_findings(m["id"])[0]["acknowledged"] is True

        # Pause & resume via tool
        reg = ToolRegistry()
        register_mission_tools(reg, eng)
        assert reg.resolve_tier("mission_manage", {"action": "list"}) == ToolTier.READ_ONLY
        assert reg.resolve_tier("mission_manage", {"action": "findings"}) == ToolTier.READ_ONLY
        assert reg.resolve_tier("mission_manage", {"action": "create"}) == ToolTier.SAFE_WRITE

        tctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))
        r_pause = await reg.execute("mission_manage", {"action": "pause", "mission_id": m["id"]}, tctx)
        assert r_pause.ok
        assert json.loads(r_pause.output)["mission"]["status"] == "paused"

        r_resume = await reg.execute("mission_manage", {"action": "resume", "mission_id": m["id"]}, tctx)
        assert r_resume.ok
        assert json.loads(r_resume.output)["mission"]["status"] == "active"

        r_get = await reg.execute("mission_manage", {"action": "get", "mission_id": m["id"]}, tctx)
        assert r_get.ok
        get_data = json.loads(r_get.output)
        assert get_data["mission"]["run_count"] == 2
        assert len(get_data["findings"]) == 2

        r_create = await reg.execute(
            "mission_manage",
            {"action": "create", "name": "CI Sentinel", "goal": "Watch CI status", "cadence_s": 900},
            tctx,
        )
        assert r_create.ok
        new_mid = json.loads(r_create.output)["mission"]["id"]

        r_del = await reg.execute("mission_manage", {"action": "delete", "mission_id": new_mid}, tctx)
        assert r_del.ok
        assert eng.get_mission(new_mid) is None
    finally:
        await eng.stop()
        eng.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. CouncilEngine: 3-seat parallel deliberation, cross-critique, consensus, HTML canvas, tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_council_engine_three_rounds_canvas_artifact_and_tool() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    progress: list[dict[str, Any]] = []
    finished: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    bus.subscribe("council.progress", lambda ev: progress.append(dict(ev.payload)))
    bus.subscribe("council.finished", lambda ev: finished.append(dict(ev.payload)))

    active_proposals = [0]
    max_concurrent = [0]
    seen_phases: list[tuple[str, str]] = []

    async def _seat_runner(seat: CouncilSeat, phase: str, prompt: str) -> str:
        seen_phases.append((phase, seat.seat_id))
        if phase == "proposals":
            active_proposals[0] += 1
            max_concurrent[0] = max(max_concurrent[0], active_proposals[0])
            await asyncio.sleep(0.05)
            active_proposals[0] -= 1
            return f"Proposal from {seat.name}: use WAL SQLite + async queue."
        if phase == "critique":
            assert "Proposal from Architect" in prompt
            assert "Proposal from Pragmatist" in prompt
            assert "Proposal from Skeptic" in prompt
            return "Critique: watch out for write contention under burst load."
        if phase == "synthesis":
            assert "watch out for write contention" in prompt
            return json.dumps(
                {
                    "agreement_score": 88,
                    "consensus_md": "Adopt SQLite WAL with serialized writer and thread-local readers.",
                    "key_agreements": ["SQLite WAL keeps deployment zero-dependency", "Async queue decouples bursts"],
                    "dissent_and_risks": ["Skeptic warns about heavy concurrent writers; add busy_timeout"],
                }
            )
        return ""

    eng = CouncilEngine(bus=bus)
    try:
        res = await eng.deliberate(
            "Should we use SQLite WAL or Postgres for local desktop persistence?",
            mode="consensus",
            seat_runner=_seat_runner,
            bus=bus,
            on_artifact=artifacts.append,
            thread_id="thr_council",
        )
        await bus.drain()

        assert res["ok"] is True
        assert max_concurrent[0] == 3  # All 3 seats ran concurrently in Round 1!
        assert res["agreement_score"] == 88
        assert "SQLite WAL" in res["consensus_md"]
        assert len(res["key_agreements"]) == 2
        assert len(res["dissent_and_risks"]) == 1
        assert len(res["seat_outputs"]) == 3
        assert "Council Decision Matrix" in res["html_report"]
        assert "88%" in res["html_report"]

        # Interactive HTML artifact published via on_artifact
        assert len(artifacts) == 1
        assert artifacts[0]["kind"] == "html"
        assert "Council Decision Matrix" in artifacts[0]["title"]

        # Progress phases emitted in order: proposals -> critique -> synthesis + finished
        assert [p["phase"] for p in progress] == ["proposals", "critique", "synthesis"]
        assert len(finished) == 1
        assert len(eng.list_deliberations()) == 1

        # council_deliberate tool execution
        reg = ToolRegistry()
        register_council_tools(reg, eng)
        assert reg.resolve_tier("council_deliberate", {"question": "test"}) == ToolTier.READ_ONLY
        tool_artifacts: list[dict[str, Any]] = []
        tctx = ToolContext(registry=reg, bus=bus, on_artifact=tool_artifacts.append)
        r_tool = await reg.execute(
            "council_deliberate",
            {"question": "Compare REST vs WebSocket for telemetry", "mode": "adversarial"},
            tctx,
        )
        assert r_tool.ok
        out = json.loads(r_tool.output)
        assert out["ok"] is True
        assert out["html_published"] is True
        assert 0 <= out["agreement_score"] <= 100
        assert len(tool_artifacts) == 1
    finally:
        await bus.shutdown()
