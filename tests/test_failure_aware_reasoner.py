from __future__ import annotations

import asyncio
from pathlib import Path

from core.celestia_reasoner import CelestiaReasoner, resolve_compute_plan
from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.reasoner.failure_aware_reasoner import apply_avoidance_rules_to_compute_plan


def test_module_resolve_compute_plan_downgrades_failing_branch_and_critic_gear() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3)
    engine.record_failure(
        {
            "tool": "celestia_reasoner",
            "error": "TimeoutError: branch_and_critic exceeded latency budget",
        }
    )

    plan = resolve_compute_plan(compute_gear="branch_and_critic", autopsy_engine=engine)
    adj = plan["failure_aware_adjustment"]

    assert plan["gear"] == "verify"
    assert plan["branches"] == 2
    assert plan["depth"] == 1
    assert adj["adjusted"] is True
    assert adj["original_gear"] == "branch_and_critic"
    assert adj["effective_gear"] == "verify"
    assert "branch_and_critic" in adj["avoided_gears"]
    assert adj["estimated_branch_savings"] > 0
    assert adj["avoidance_token_cost"] > 0
    assert len(plan["avoidance_rules"]) == 1


def test_python_verify_timeout_trims_verification_compute() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3)
    engine.record_failure({"tool": "python_verify", "error": "TimeoutError: snippet timed out"})
    engine.record_failure({"tool": "python_verify", "error": "TimeoutError: snippet timed out"})

    base_plan = {"gear": "branch_and_critic", "branches": 3, "depth": 2, "verify_code": True}
    updated = apply_avoidance_rules_to_compute_plan(base_plan, autopsy_engine=engine)

    assert updated["verify_code"] is False
    assert updated["depth"] == 1
    assert updated["branches"] == 2
    assert updated["failure_aware_adjustment"]["adjusted"] is True
    assert updated["failure_aware_adjustment"]["estimated_branch_savings"] == 4


def test_reflex_escalates_to_verify_on_repeated_code_failures() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3)
    engine.record_failure({"tool": "python_verify", "error": "KeyError: 'missing_token'"})
    engine.record_failure({"tool": "python_verify", "error": "KeyError: 'missing_token'"})

    plan = resolve_compute_plan(
        route_recommendation={"compute_gear": "reflex"},
        problem="lookup missing_token safely",
        autopsy_engine=engine,
    )

    assert plan["gear"] == "verify"
    assert plan["verify_code"] is True
    assert plan["failure_aware_adjustment"]["adjusted"] is True
    assert plan["failure_aware_adjustment"]["original_gear"] == "reflex"
    assert plan["failure_aware_adjustment"]["effective_gear"] == "verify"


def test_unrelated_rule_does_not_mutate_gear() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3)
    engine.record_failure({"tool": "shell", "error": "PermissionError: '/etc/shadow'"})

    plan = resolve_compute_plan(compute_gear="verify", autopsy_engine=engine)

    assert plan["gear"] == "verify"
    assert plan["branches"] == 2
    assert plan["depth"] == 1
    assert plan["verify_code"] is True
    assert plan["failure_aware_adjustment"]["adjusted"] is False
    assert len(plan["avoidance_rules"]) == 1
    assert "AVOIDANCE RULES" in plan["avoidance_prompt_block"]


def test_pruned_zero_roi_rules_stop_triggering_gear_avoidance() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1)
    engine.record_failure(
        {
            "tool": "celestia_reasoner",
            "error": "TimeoutError: branch_and_critic exceeded latency budget",
        }
    )

    # Consume grace period with zero prevented errors
    engine.analyze_and_score_rules(mark_injected=True)
    engine.analyze_and_score_rules(mark_injected=True)
    pruned_check = engine.analyze_and_score_rules(mark_injected=False)
    assert len(pruned_check["pruned_rules"]) == 1

    plan = resolve_compute_plan(compute_gear="branch_and_critic", autopsy_engine=engine)
    assert plan["gear"] == "branch_and_critic"
    assert plan["branches"] == 3
    assert plan["depth"] == 2
    assert plan["failure_aware_adjustment"]["adjusted"] is False


def test_celestia_reasoner_end_to_end_avoids_failing_gear_without_double_injection(
    tmp_path: Path,
) -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3)
    rule = engine.record_failure(
        {
            "tool": "celestia_reasoner",
            "error": "TimeoutError: branch_and_critic exceeded latency budget",
        }
    )
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", autopsy_engine=engine)

    seen_calls: list[tuple[str, int]] = []

    async def _runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict:
        seen_calls.append((strategy, depth))
        return {
            "title": strategy,
            "proposal": "Clean bounded solution.",
            "scores": {"correctness": 85, "completeness": 82, "elegance": 84, "edge_cases": 80},
        }

    result = asyncio.run(
        reasoner.reason(
            "Optimize cache lookup",
            compute_gear="branch_and_critic",
            verify_code=False,
            branch_runner=_runner,
        )
    )

    assert result["ok"] is True
    assert result["compute_gear"] == "verify"
    assert len(seen_calls) == 2
    assert all(depth == 1 for _, depth in seen_calls)
    assert rule.times_injected == 1
