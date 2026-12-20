from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.celestia_arena import SimulationArena, register_arena_tools
from core.celestia_reasoner import CelestiaReasoner, register_celestia_reasoner_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


# ---------------------------------------------------------------------------
# 1. CelestiaReasoner: parallel ToT branching, live Python verification, pruning, HTML artifact, persistence, tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_celestia_reasoner_parallel_verification_pruning_and_tool(tmp_path: Path) -> None:
    trees_path = tmp_path / "celestia_trees.json"
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    updates: list[dict[str, Any]] = []
    finished: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    bus.subscribe("celestia.tree.update", lambda ev: updates.append(dict(ev.payload)))
    bus.subscribe("celestia.tree.finished", lambda ev: finished.append(dict(ev.payload)))

    active_d1 = [0]
    max_concurrent = [0]

    async def _branch_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        if depth == 1:
            active_d1[0] += 1
            max_concurrent[0] = max(max_concurrent[0], active_d1[0])
            await asyncio.sleep(0.05)
            active_d1[0] -= 1
            if "First-Principles" in strategy:
                return {
                    "title": "Token Bucket Verified",
                    "proposal": "Use monotonic token bucket.\n```python\nassert 2 + 2 == 4\nprint('BUCKET_OK')\n```",
                    "scores": {"correctness": 84, "completeness": 82, "elegance": 85, "edge_cases": 80},
                }
            if "Minimal" in strategy:
                return {
                    "title": "Naive Sleep Limiter",
                    "proposal": "Broken naive probe.\n```python\nassert False, 'race condition'\n```",
                    "scores": {"correctness": 78, "completeness": 75, "elegance": 75, "edge_cases": 70},
                }
            return {
                "title": "Sliding Window Hardened",
                "proposal": "Sliding window counter with lock.",
                "scores": {"correctness": 79, "completeness": 78, "elegance": 74, "edge_cases": 82},
            }
        # Depth 2 refinement of winning branch
        assert "monotonic token bucket" in parent_ctx
        return {
            "title": "Token Bucket Refined",
            "proposal": "Refined monotonic token bucket with burst cap.\n```python\nassert round(1.5 + 2.5) == 4\nprint('REFINED_OK')\n```",
            "scores": {"correctness": 92, "completeness": 90, "elegance": 88, "edge_cases": 90},
        }

    reasoner = CelestiaReasoner(trees_path=trees_path, bus=bus)
    try:
        res = await reasoner.reason(
            "Design a thread-safe rate limiter",
            branches=3,
            depth=2,
            verify_code=True,
            branch_runner=_branch_runner,
            bus=bus,
            on_artifact=artifacts.append,
            thread_id="thr_tot",
        )
        await bus.drain()

        assert res["ok"] is True
        assert max_concurrent[0] == 3  # All 3 depth-1 branches expanded concurrently!
        assert len(res["nodes"]) == 4  # 3 depth-1 + 1 depth-2 refinement
        assert len(res["edges"]) == 4

        by_title = {n["title"]: n for n in res["nodes"]}
        assert by_title["Token Bucket Verified"]["verification_ok"] is True
        assert "BUCKET_OK" in by_title["Token Bucket Verified"]["verification_output"]
        assert by_title["Naive Sleep Limiter"]["verification_ok"] is False
        assert by_title["Naive Sleep Limiter"]["pruned"] is True
        assert by_title["Token Bucket Refined"]["verification_ok"] is True
        assert res["winner_id"] == by_title["Token Bucket Refined"]["id"]
        assert res["confidence"] >= 90

        assert "Celestia Reasoning Tree Visualizer" in res["html_report"]
        assert len(artifacts) == 1 and artifacts[0]["kind"] == "html"
        assert len(updates) >= 3
        assert len(finished) == 1

        # Persistence across reload
        reasoner2 = CelestiaReasoner(trees_path=trees_path)
        assert reasoner2.get_run(res["run_id"]) is not None
        assert len(reasoner2.list_runs()) == 1

        # Tool registration & execution
        reg = ToolRegistry()
        register_celestia_reasoner_tools(reg, reasoner)
        assert reg.resolve_tier("celestia_reason", {"problem": "x"}) == ToolTier.READ_ONLY
        tool_arts: list[dict[str, Any]] = []
        r_tool = await reg.execute(
            "celestia_reason",
            {"problem": "Optimize cache eviction", "branches": 2, "depth": 1, "verify_code": False},
            ToolContext(registry=reg, bus=bus, on_artifact=tool_arts.append),
        )
        assert r_tool.ok
        out = json.loads(r_tool.output)
        assert out["ok"] is True
        assert out["html_published"] is True
        assert len(tool_arts) == 1
    finally:
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. SimulationArena: Blue vs Red vs Judge, executable proof probe calibration, HTML report, persistence, tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_simulation_arena_blue_red_judge_probe_calibration_and_tool(tmp_path: Path) -> None:
    arena_path = tmp_path / "celestia_arena.json"
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    rounds: list[dict[str, Any]] = []
    finished: list[dict[str, Any]] = []
    bus.subscribe("arena.round.update", lambda ev: rounds.append(dict(ev.payload)))
    bus.subscribe("arena.finished", lambda ev: finished.append(dict(ev.payload)))

    async def _agent_runner(role: str, prompt: str) -> str:
        if role == "blue":
            return "Blue defense: atomic os.replace prevents partial file corruption."
        if role == "red":
            return "Red attack: concurrent writers can clobber updates without a lock."
        if role == "judge":
            assert "Blue defense" in prompt and "Red attack" in prompt
            return json.dumps(
                {
                    "verdict": "HARDENED",
                    "confidence": 86,
                    "vulnerabilities": ["Concurrent writers need RLock"],
                    "hardening_patches": ["Wrap write sequence in threading.RLock"],
                    "summary_md": "Solid atomic write pattern once lock is added.",
                }
            )
        return ""

    arena = SimulationArena(arena_path=arena_path, bus=bus)
    try:
        # 1. Passing proof probe -> high confidence HARDENED verdict
        arts_pass: list[dict[str, Any]] = []
        r_pass = await arena.stress_test(
            "def atomic_save(p, data): ...",
            kind="code",
            test_code="x = [1, 2, 3]\nassert sum(x) == 6\nprint('PROBE_GREEN')",
            agent_runner=_agent_runner,
            bus=bus,
            on_artifact=arts_pass.append,
        )
        assert r_pass["ok"] is True
        assert r_pass["probe_passed"] is True
        assert "PROBE_GREEN" in r_pass["probe_output"]
        assert r_pass["verdict"] == "HARDENED"
        assert r_pass["confidence"] >= 82
        assert "Celestia Adversarial Verification Arena" in r_pass["html_report"]
        assert len(arts_pass) == 1 and arts_pass[0]["kind"] == "html"

        # 2. Failing proof probe -> forces VULNERABLE verdict & lowers confidence <= 42
        r_fail = await arena.stress_test(
            "def unsafe_counter(): ...",
            kind="code",
            test_code="assert 1 == 2, 'invariant violated'",
            agent_runner=_agent_runner,
            bus=bus,
        )
        assert r_fail["probe_passed"] is False
        assert r_fail["verdict"] == "VULNERABLE"
        assert r_fail["confidence"] <= 42
        assert any("probe" in v.lower() for v in r_fail["vulnerabilities"])

        await bus.drain()
        assert len(finished) == 2
        assert any(r["round"] == "probe" for r in rounds)

        # Persistence across reload
        arena2 = SimulationArena(arena_path=arena_path)
        assert arena2.get_run(r_pass["run_id"]) is not None
        assert len(arena2.list_runs()) == 2

        # Tool registration & execution
        reg = ToolRegistry()
        register_arena_tools(reg, arena)
        assert reg.resolve_tier("arena_stress_test", {"target": "claim"}) == ToolTier.READ_ONLY
        tool_arts: list[dict[str, Any]] = []
        r_tool = await reg.execute(
            "arena_stress_test",
            {"target": "SQLite WAL handles 100 concurrent readers cleanly", "kind": "claim"},
            ToolContext(registry=reg, bus=bus, on_artifact=tool_arts.append),
        )
        assert r_tool.ok
        out = json.loads(r_tool.output)
        assert out["ok"] is True
        assert out["html_published"] is True
        assert len(tool_arts) == 1
    finally:
        await bus.shutdown()
