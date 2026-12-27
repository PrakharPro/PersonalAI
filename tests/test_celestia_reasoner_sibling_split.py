from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from core import celestia_reasoner
from core.bus import EventBus
from core.celestia_reasoner import CelestiaReasoner
from core.synapses import celestia_reasoner_reasoning_synapse as reasoning_syn

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_synapse_module_budget_and_parent_extraction() -> None:
    syn_path = REPO_ROOT / "core" / "synapses" / "celestia_reasoner_reasoning_synapse.py"
    parent_path = REPO_ROOT / "core" / "celestia_reasoner.py"

    assert syn_path.is_file()
    syn_lines = syn_path.read_text(encoding="utf-8").splitlines()
    assert len(syn_lines) <= 360

    parent_src = parent_path.read_text(encoding="utf-8")
    tree = ast.parse(parent_src)
    defined_funcs = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    for extracted in (
        "_hidden_flags",
        "_run_python_snippet_sync",
        "_extract_python_snippet",
        "_render_reasoning_tree_html",
    ):
        assert extracted not in defined_funcs

    assert celestia_reasoner._rsyn is reasoning_syn


def test_extract_and_run_python_snippet() -> None:
    proposal = "Try this:\n```python\nprint('SYNAPSE_OK')\n```"
    assert reasoning_syn.extract_python_snippet(proposal) == "print('SYNAPSE_OK')"
    assert reasoning_syn.extract_python_snippet(proposal, "assert True") == "assert True"
    assert reasoning_syn.extract_python_snippet("no code fence") == ""

    ok_empty, msg_empty = reasoning_syn.run_python_snippet_sync("   ")
    assert ok_empty is False and "Empty" in msg_empty

    ok_pass, msg_pass = reasoning_syn.run_python_snippet_sync("assert 1 + 1 == 2\nprint('PASS_MARKER')")
    assert ok_pass is True and "PASS_MARKER" in msg_pass

    ok_fail, msg_fail = reasoning_syn.run_python_snippet_sync("raise AssertionError('boom')")
    assert ok_fail is False and "boom" in msg_fail


def test_scoring_ranking_pruning_and_refinement_helpers() -> None:
    # Weights: 0.35 * 80 + 0.25 * 80 + 0.15 * 80 + 0.25 * 80 = 80.0
    base, axes = reasoning_syn.score_reasoning_branch(
        {"correctness": 80, "completeness": 80, "elegance": 80, "edge_cases": 80},
        None,
    )
    assert base == 80.0
    assert axes == {"correctness": 80, "completeness": 80, "elegance": 80, "edge_cases": 80}

    boosted, _ = reasoning_syn.score_reasoning_branch({"correctness": 120, "completeness": 90, "elegance": 95, "edge_cases": 95}, True)
    assert boosted == 100.0

    penalized, _ = reasoning_syn.score_reasoning_branch({"correctness": 10, "completeness": 10, "elegance": 10, "edge_cases": 10}, False)
    assert penalized == 0.0

    nodes = [
        reasoning_syn.build_branch_node(
            node_id="d1_b1",
            parent_id=None,
            depth=1,
            strategy_name="A",
            raw={"title": "Weak", "proposal": "p1", "scores": {"correctness": 50, "completeness": 50, "elegance": 50, "edge_cases": 50}},
            snippet="",
            avoidance_hits=[],
            verification_ok=None,
            verification_output="",
        ),
        reasoning_syn.build_branch_node(
            node_id="d1_b2",
            parent_id=None,
            depth=1,
            strategy_name="B",
            raw={"title": "Strong", "proposal": "p2", "scores": {"correctness": 90, "completeness": 85, "elegance": 80, "edge_cases": 85}},
            snippet="",
            avoidance_hits=["r1"],
            verification_ok=True,
            verification_output="ok",
        ),
    ]
    ranked = reasoning_syn.rank_and_prune_depth1(nodes)
    assert ranked[0]["id"] == "d1_b2" and ranked[0]["pruned"] is False
    assert ranked[1]["id"] == "d1_b1" and ranked[1]["pruned"] is True
    assert ranked[0]["avoidance_hits"] == ["r1"]

    worse = {"id": "d2_b1", "score": 70.0, "pruned": False}
    winner_after_worse = reasoning_syn.select_refinement_winner(ranked[0], worse)
    assert winner_after_worse is ranked[0]
    assert worse["pruned"] is True

    better = {"id": "d2_b2", "score": 99.0, "pruned": False}
    winner_after_better = reasoning_syn.select_refinement_winner(ranked[0], better)
    assert winner_after_better is better
    assert better["pruned"] is False


def test_voi_synthesis_strategies_prompt_and_html_render() -> None:
    assert len(reasoning_syn.select_strategies(0)) == 1
    assert len(reasoning_syn.select_strategies(99)) == len(reasoning_syn.REASONING_STRATEGIES)

    prompt = reasoning_syn.build_branch_prompt("Solve X", "Minimal", "Keep simple", 2, parent_context="Draft v1")
    assert "Refine & strengthen" in prompt and "Draft v1" in prompt

    fallback = reasoning_syn.build_fallback_branch_payload("Solve X", "Minimal", "Keep simple", 1)
    assert fallback["title"] == "Minimal (Depth 1)"
    assert "Solve X" in fallback["proposal"]

    baseline = {"id": "d1_b1", "score": 75.0, "verification_ok": None}
    same_best = {"id": "d1_b1", "score": 75.5, "verification_ok": None}
    assert reasoning_syn.compute_voi_flipped(
        best_node=same_best,
        baseline=baseline,
        claim_draft_mutated=False,
        claim_guard_mutated=False,
    ) is False
    assert reasoning_syn.compute_voi_flipped(
        best_node={"id": "d1_b2", "score": 75.0, "verification_ok": None},
        baseline=baseline,
        claim_draft_mutated=False,
        claim_guard_mutated=False,
    ) is True
    assert reasoning_syn.compute_voi_flipped(
        best_node=same_best,
        baseline=baseline,
        claim_draft_mutated=True,
        claim_guard_mutated=False,
    ) is True

    best = {
        "id": "d1_b2",
        "title": "Winner <One>",
        "strategy": "Edge-Case Hardened",
        "score": 88.6,
        "scores": {"correctness": 90, "completeness": 88, "elegance": 85, "edge_cases": 89},
        "proposal": "Use <safe> lock",
        "verification_ok": True,
        "verification_output": "GREEN_CHECK",
        "pruned": False,
        "depth": 1,
    }
    conf, synth = reasoning_syn.build_synthesis_summary(
        best_node=best,
        final_proposal=best["proposal"],
        draft_verified=True,
        claim_summary="0 falsified",
    )
    assert conf == 89
    assert "GREEN_CHECK" in synth and "0 falsified" in synth

    html_out = reasoning_syn.render_reasoning_tree_html(
        problem="Problem <script>",
        winner_id="d1_b2",
        confidence=conf,
        synthesis_md=synth,
        nodes=[
            best,
            {
                "id": "d1_b1",
                "title": "Loser",
                "strategy": "Minimal",
                "score": 40.0,
                "scores": {},
                "proposal": "bad",
                "verification_ok": False,
                "pruned": True,
                "depth": 1,
            },
        ],
    )
    assert "Problem &lt;script&gt;" in html_out
    assert "WINNER" in html_out and "VERIFIED PASS" in html_out
    assert "PRUNED" in html_out and "VERIFY FAIL" in html_out


@pytest.mark.asyncio
async def test_reasoner_delegates_end_to_end_via_synapse(tmp_path: Path) -> None:
    async def _runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        if depth == 1 and "First-Principles" in strategy:
            return {
                "title": "Baseline Weak",
                "proposal": "Naive approach",
                "scores": {"correctness": 60, "completeness": 60, "elegance": 60, "edge_cases": 60},
            }
        if depth == 1:
            return {
                "title": "Strong Verified",
                "proposal": "Solid approach\n```python\nassert 3 * 3 == 9\nprint('SYN_E2E_OK')\n```",
                "scores": {"correctness": 82, "completeness": 80, "elegance": 78, "edge_cases": 81},
            }
        return {
            "title": "Refined Regression",
            "proposal": "Worse refinement",
            "scores": {"correctness": 50, "completeness": 50, "elegance": 50, "edge_cases": 50},
        }

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    published_artifacts: list[dict[str, Any]] = []
    bus.subscribe("chat.artifact", lambda ev: published_artifacts.append(dict(ev.payload)))
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", bus=bus)
    try:
        result = await reasoner.reason(
            "Design a lock-free counter",
            branches=2,
            depth=2,
            verify_code=True,
            branch_runner=_runner,
        )
        await bus.drain()
    finally:
        await bus.shutdown()

    assert result["ok"] is True
    assert result["voi_flipped"] is True
    assert result["winner_id"] == "d1_b2"
    assert "SYN_E2E_OK" in result["synthesis_md"]
    assert "Celestia Reasoning Tree Visualizer" in result["html_report"]
    assert len(published_artifacts) == 1
    assert published_artifacts[0]["kind"] == "html"
    assert published_artifacts[0]["language"] == "html"
    assert published_artifacts[0]["content"] == result["html_report"]
    by_id = {n["id"]: n for n in result["nodes"]}
    assert by_id["d1_b1"]["pruned"] is True
    assert by_id["d2_b1"]["pruned"] is True
    assert by_id["d1_b2"]["verification_ok"] is True
