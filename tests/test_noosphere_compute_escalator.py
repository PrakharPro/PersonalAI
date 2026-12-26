from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from core.celestia_reasoner import CelestiaReasoner, register_celestia_reasoner_tools
from core.cognition.compute_escalator import ComputeEscalator, select_compute_gear
from core.router_intel import RoutingTelemetryEngine
from core.tools.registry import ToolContext, ToolRegistry


def test_trivial_queries_select_reflex_gear() -> None:
    esc = ComputeEscalator()
    for prompt in ("hi", "thanks!", "what time is it?"):
        decision = select_compute_gear(prompt, task_kind="chat", escalator=esc)
        assert decision["gear"] == "reflex"
        assert decision["entropy"] < decision["thresholds"]["verify"]
        assert decision["celestia_params"]["use_reasoner"] is False
        assert decision["celestia_params"]["branches"] == 1


def test_complexity_and_error_streak_escalate_gears() -> None:
    esc = ComputeEscalator()

    moderate = select_compute_gear(
        "Implement a helper function to parse config files and verify edge-case fallback behavior",
        task_kind="coding",
        escalator=esc,
    )
    assert moderate["gear"] == "verify"
    assert moderate["celestia_params"]["use_reasoner"] is True
    assert moderate["celestia_params"]["branches"] == 2
    assert moderate["celestia_params"]["depth"] == 1

    complex_debug = select_compute_gear(
        "Traceback exception in distributed transaction rollback with deadlock and race condition. "
        "Ensure backward-compat, zero regression, and verify edge-case invariants.",
        task_kind="debugging",
        error_streak=2,
        escalator=esc,
    )
    assert complex_debug["gear"] == "branch_and_critic"
    assert complex_debug["entropy"] >= complex_debug["thresholds"]["branch_and_critic"]
    assert complex_debug["celestia_params"]["branches"] == 3
    assert complex_debug["celestia_params"]["depth"] == 2

    streak_only = select_compute_gear("hello again", task_kind="chat", error_streak=5, escalator=esc)
    assert streak_only["gear"] == "verify"

    streak_and_fail = select_compute_gear(
        "hello again",
        task_kind="chat",
        error_streak=5,
        failure_rate=1.0,
        escalator=esc,
    )
    assert streak_and_fail["gear"] == "branch_and_critic"


def test_router_intel_escalates_from_sqlite_failure_history() -> None:
    eng = RoutingTelemetryEngine(":memory:")
    try:
        prompt = "Refactor the parser module for cleaner error handling"
        baseline = eng.recommend_route(prompt, available_providers=["deepseek", "gemini"])
        assert baseline["recommended_provider"] in ("deepseek", "gemini")
        assert baseline["task_kind"] == "debugging" or baseline["task_kind"] == "coding"
        assert baseline["compute_gear"] in ("reflex", "verify")
        assert baseline["compute_escalation"]["components"]["error_streak"] == 0.0

        # Record a streak of consecutive failures for the same task kind
        for _ in range(4):
            eng.record_turn(
                "deepseek",
                "deepseek-chat",
                task_kind=baseline["task_kind"],
                total_ms=900.0,
                ok=False,
                error_kind="timeout",
            )

        escalated = eng.recommend_route(prompt, available_providers=["deepseek", "gemini"])
        assert escalated["compute_gear"] == "branch_and_critic"
        assert escalated["compute_escalation"]["entropy"] > baseline["compute_escalation"]["entropy"]
        assert escalated["compute_escalation"]["components"]["error_streak"] == 4.0
        assert escalated["compute_escalation"]["components"]["failure_rate"] == 1.0
        assert "reason" in escalated and "stats_used" in escalated

        voi_stats = eng._escalator.record_outcome("branch_and_critic", flipped=False, task_kind=baseline["task_kind"])
        assert voi_stats["gears"]["branch_and_critic"]["samples"] == 1
        assert voi_stats["gears"]["branch_and_critic"]["flips"] == 0
    finally:
        eng.close()


def test_voi_tracker_tightens_and_relaxes_thresholds() -> None:
    esc = ComputeEscalator(min_voi_samples=4)
    base_v, base_b = esc.effective_thresholds()

    # Borderline coding prompt normally sits in "verify"
    borderline = "Implement a helper function to parse config files and verify edge-case fallback behavior"
    assert esc.select_compute_gear(borderline, task_kind="coding")["gear"] == "verify"

    # When verify repeatedly fails to flip outcomes, threshold tightens and downgrades to reflex
    for _ in range(5):
        esc.record_outcome("verify", flipped=False, task_kind="coding")
    tight_v, _ = esc.effective_thresholds()
    assert tight_v > base_v
    assert esc.select_compute_gear(borderline, task_kind="coding")["gear"] == "reflex"

    # High-entropy branch_and_critic prompt downgrades to verify when branch flips stay 0
    branch_prompt = "Debug deadlock in distributed cache invalidation"
    assert esc.select_compute_gear(branch_prompt, task_kind="debugging", error_streak=2)["gear"] == "branch_and_critic"
    for _ in range(6):
        esc.record_outcome("branch_and_critic", flipped=False, task_kind="debugging")
    _, tight_b = esc.effective_thresholds()
    assert tight_b > base_b
    assert esc.select_compute_gear(branch_prompt, task_kind="debugging", error_streak=2)["gear"] == "verify"

    # Consistent flips gently relax the threshold below base
    esc_relax = ComputeEscalator(min_voi_samples=4)
    for _ in range(5):
        esc_relax.record_outcome("verify", flipped=True, task_kind="coding")
    relaxed_v, _ = esc_relax.effective_thresholds()
    assert relaxed_v < esc_relax.base_verify_threshold


def test_celestia_reasoner_records_voi_flip_outcomes(tmp_path: Path) -> None:
    esc = ComputeEscalator(min_voi_samples=2)
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", escalator=esc)

    async def _no_flip_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict:
        score = 88 if strategy.startswith("First-Principles") else 60
        return {
            "title": strategy,
            "proposal": f"Proposal for {problem} ({strategy})",
            "scores": {"correctness": score, "completeness": score, "elegance": score, "edge_cases": score},
        }

    res_no_flip = asyncio.run(
        reasoner.reason(
            "Simple trade-off check",
            compute_gear="verify",
            verify_code=False,
            branch_runner=_no_flip_runner,
        )
    )
    assert res_no_flip["compute_gear"] == "verify"
    assert res_no_flip["voi_flipped"] is False
    assert len([n for n in res_no_flip["nodes"] if n["depth"] == 1]) == 2
    assert len([n for n in res_no_flip["nodes"] if n["depth"] == 2]) == 0
    assert esc.get_voi_stats()["gears"]["verify"] == {"samples": 1, "flips": 0, "flip_rate": 0.0}

    async def _flip_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict:
        score = 92 if depth == 2 else (60 if strategy.startswith("First-Principles") else 78)
        return {
            "title": f"{strategy} d{depth}",
            "proposal": f"Refined solution for {problem}",
            "scores": {"correctness": score, "completeness": score, "elegance": score, "edge_cases": score},
        }

    res_flip = asyncio.run(
        reasoner.reason(
            "Hard architecture synthesis",
            compute_gear="branch_and_critic",
            verify_code=False,
            branch_runner=_flip_runner,
        )
    )
    assert res_flip["compute_gear"] == "branch_and_critic"
    assert res_flip["voi_flipped"] is True
    assert esc.get_voi_stats()["gears"]["branch_and_critic"] == {"samples": 1, "flips": 1, "flip_rate": 1.0}


def test_end_to_end_router_recommend_to_celestia_reason_and_voi_adaptation(tmp_path: Path) -> None:
    esc = ComputeEscalator(min_voi_samples=3)
    tel = RoutingTelemetryEngine(":memory:", escalator=esc)
    reasoner = CelestiaReasoner(trees_path=tmp_path / "e2e_trees.json", escalator=esc)

    async def _no_flip_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict:
        score = 86 if strategy.startswith("First-Principles") else 62
        return {
            "title": strategy,
            "proposal": f"Candidate for {problem} ({strategy})",
            "scores": {"correctness": score, "completeness": score, "elegance": score, "edge_cases": score},
        }

    try:
        prompt = "Implement a helper function to parse config files and verify edge-case fallback behavior"
        rec_verify = tel.recommend_route(prompt, available_providers=["deepseek", "gemini"])
        assert rec_verify["compute_gear"] == "verify"

        res_verify = asyncio.run(
            reasoner.reason(
                prompt,
                verify_code=False,
                route_recommendation=rec_verify,
                branch_runner=_no_flip_runner,
            )
        )
        assert res_verify["compute_gear"] == "verify"
        assert len([n for n in res_verify["nodes"] if n["depth"] == 1]) == 2
        assert len([n for n in res_verify["nodes"] if n["depth"] == 2]) == 0

        # Record 4 consecutive failures so recommend_route escalates to branch_and_critic
        for _ in range(4):
            tel.record_turn(
                "deepseek",
                "deepseek-chat",
                task_kind=rec_verify["task_kind"],
                total_ms=800.0,
                ok=False,
                error_kind="timeout",
            )
        rec_branch = tel.recommend_route(prompt, available_providers=["deepseek", "gemini"])
        assert rec_branch["compute_gear"] == "branch_and_critic"

        res_branch = asyncio.run(
            reasoner.reason(
                prompt,
                verify_code=False,
                route_recommendation=rec_branch,
                branch_runner=_no_flip_runner,
            )
        )
        assert res_branch["compute_gear"] == "branch_and_critic"
        assert len([n for n in res_branch["nodes"] if n["depth"] == 1]) == 3
        assert len([n for n in res_branch["nodes"] if n["depth"] == 2]) == 1

        # Complete 3 non-flipping verify passes so VoI tightens threshold and downgrades borderline prompt
        for _ in range(2):
            asyncio.run(
                reasoner.reason(
                    prompt,
                    compute_gear="verify",
                    verify_code=False,
                    branch_runner=_no_flip_runner,
                )
            )
        tight_v, _ = esc.effective_thresholds()
        assert tight_v > esc.base_verify_threshold
        assert esc.get_voi_stats()["threshold_deltas"]["verify"] > 0.0

        fresh_tel = RoutingTelemetryEngine(":memory:", escalator=esc)
        try:
            downgraded = fresh_tel.recommend_route(prompt, available_providers=["deepseek", "gemini"])
            assert downgraded["compute_gear"] == "reflex"
            assert downgraded["compute_escalation"]["threshold_deltas"]["verify"] > 0.0
        finally:
            fresh_tel.close()
    finally:
        tel.close()


def test_celestia_reason_tool_live_wires_telemetry_recommend_route(tmp_path: Path) -> None:
    esc = ComputeEscalator(min_voi_samples=4)
    tel = RoutingTelemetryEngine(":memory:", escalator=esc)
    reasoner = CelestiaReasoner(trees_path=tmp_path / "tool_trees.json")
    registry = ToolRegistry()
    register_celestia_reasoner_tools(registry, reasoner=reasoner)

    try:
        problem = "Refactor distributed transaction rollback to prevent deadlock"
        for _ in range(4):
            tel.record_turn("deepseek", "deepseek-chat", task_kind="coding", total_ms=700.0, ok=False, error_kind="err")
            tel.record_turn("deepseek", "deepseek-chat", task_kind="debugging", total_ms=700.0, ok=False, error_kind="err")

        ctx = ToolContext(state=SimpleNamespace(telemetry_engine=tel))
        res = asyncio.run(registry.execute("celestia_reason", {"problem": problem, "verify_code": False}, ctx))
        assert res.ok is True
        payload = json.loads(res.output)
        assert payload["compute_gear"] == "branch_and_critic"
        assert len([n for n in payload["nodes"] if n["depth"] == 1]) == 3
        assert len([n for n in payload["nodes"] if n["depth"] == 2]) == 1
        assert esc.get_voi_stats()["gears"]["branch_and_critic"]["samples"] == 1
    finally:
        tel.close()
