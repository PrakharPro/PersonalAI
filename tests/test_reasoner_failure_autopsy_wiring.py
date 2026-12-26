from __future__ import annotations

import asyncio
from pathlib import Path

from core.celestia_reasoner import CelestiaReasoner
from core.cognition.failure_autopsy import (
    FailureAutopsyEngine,
    analyze_and_score_rules,
    extract_failure_signature,
)


def test_signature_normalization_and_testable_avoidance_rules() -> None:
    err1 = {
        "tool": "python_verify",
        "error": 'File "C:\\temp\\tmpabc123.py", line 12, in <module>\nKeyError: \'missing_token\' at 0x7ff0abcd',
    }
    err2 = {
        "tool": "python_verify",
        "error": 'File "C:\\temp\\tmpxyz999.py", line 48, in <module>\nKeyError: \'missing_token\' at 0x1234dead',
    }
    sig1 = extract_failure_signature(err1)
    sig2 = extract_failure_signature(err2)
    assert sig1.signature_id == sig2.signature_id
    assert sig1.tool_name == "python_verify"
    assert sig1.error_type == "KeyError"

    engine = FailureAutopsyEngine(rent_grace_period=3)
    res = analyze_and_score_rules(tool_errors=[err1, err2], engine=engine, mark_injected=False)
    assert res["active_count"] == 1
    assert len(res["new_signatures"]) == 1
    rule = res["active_rules"][0]
    assert rule["occurrences"] == 2
    assert "missing_token" in rule["avoidance_directive"]
    assert "check:" in res["prompt_block"]

    bad_hits = engine.test_candidate("data['missing_token']")
    clean_hits = engine.test_candidate("data.get('safe_value', 0)")
    assert len(bad_hits) == 1
    assert clean_hits == []


def test_mdl_pruning_removes_zero_roi_rules_after_grace_period() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3, min_roi=0.1)
    rule_a = engine.record_failure({"tool": "read_file", "error": "FileNotFoundError: 'ghost.cfg'"})
    rule_b = engine.record_failure({"tool": "python_verify", "error": "KeyError: 'api_mode'"})

    # Grace period: 3 injections, both stay active
    for turn in range(3):
        out = engine.analyze_and_score_rules(
            mark_injected=True,
            prevented_rule_ids=[rule_b.rule_id] if turn == 0 else None,
        )
        active_ids = {r["rule_id"] for r in out["active_rules"]}
        assert rule_a.rule_id in active_ids
        assert rule_b.rule_id in active_ids
        assert out["pruned_rules"] == []

    # Turn 4: past grace period -> rule_a (0 ROI) is pruned, rule_b survives
    after = engine.analyze_and_score_rules(mark_injected=False)
    active_ids_after = {r["rule_id"] for r in after["active_rules"]}
    pruned_ids_after = {r["rule_id"] for r in after["pruned_rules"]}
    assert rule_a.rule_id not in active_ids_after
    assert rule_a.rule_id in pruned_ids_after
    assert rule_b.rule_id in active_ids_after
    surviving = next(r for r in after["active_rules"] if r["rule_id"] == rule_b.rule_id)
    assert surviving["mdl_roi_score"] > 0.0


def test_reasoner_resolve_compute_plan_and_turn_wiring(tmp_path: Path) -> None:
    autopsy = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1)
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", autopsy_engine=autopsy)

    # Direct resolve_compute_plan hook with explicit tool error
    plan = reasoner.resolve_compute_plan(
        compute_gear="verify",
        tool_errors=[{"tool": "shell", "error": "PermissionError: '/etc/shadow'"}],
        mark_rules_injected=False,
    )
    assert plan["gear"] == "verify"
    assert len(plan["avoidance_rules"]) == 1
    assert "AVOIDANCE RULES" in plan["avoidance_prompt_block"]

    # Turn 1: branch fails python verification -> captures tool failure
    async def _turn1_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict:
        return {
            "title": strategy,
            "proposal": "Probe failure",
            "code_snippet": "assert False, \"KeyError: 'missing_token'\"",
            "scores": {"correctness": 70, "completeness": 70, "elegance": 70, "edge_cases": 70},
        }

    r1 = asyncio.run(
        reasoner.reason(
            "Validate token lookup",
            branches=2,
            depth=1,
            verify_code=True,
            branch_runner=_turn1_runner,
        )
    )
    assert r1["ok"] is True

    # Turn 2: captured failure distilled into avoidance rule and injected into depth-1 parent_ctx
    seen_contexts: list[str] = []

    async def _turn2_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict:
        seen_contexts.append(parent_ctx)
        return {
            "title": strategy,
            "proposal": "Safe lookup without verification snippet",
            "scores": {"correctness": 80, "completeness": 80, "elegance": 80, "edge_cases": 80},
        }

    r2 = asyncio.run(
        reasoner.reason(
            "Validate token lookup again",
            branches=2,
            depth=1,
            verify_code=False,
            branch_runner=_turn2_runner,
        )
    )
    assert any("missing_token" in ctx for ctx in seen_contexts)
    assert any("missing_token" in rule["avoidance_directive"] for rule in r2["avoidance_rules"])

    # Turn 3: still within/at grace period (times_injected=2 for KeyError rule, 1 for PermissionError)
    # Run once more without prevention so KeyError rule gets pruned in Turn 4
    asyncio.run(
        reasoner.reason(
            "Another attempt",
            branches=2,
            depth=1,
            verify_code=False,
            branch_runner=_turn2_runner,
        )
    )
    r4 = asyncio.run(
        reasoner.reason(
            "Post-grace attempt",
            branches=2,
            depth=1,
            verify_code=False,
            branch_runner=_turn2_runner,
        )
    )
    assert len(r4["pruned_rules"]) >= 1
    assert any(rule["error_type"] == "KeyError" for rule in r4["pruned_rules"])
