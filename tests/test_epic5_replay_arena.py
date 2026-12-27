from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.cognition import replay_arena
from core.learning import ExperienceEngine
from core.prompt_evolver import PromptEvolverEngine
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier


def test_replay_arena_executes_live_tool_registry_and_captures_metrics() -> None:
    calls: list[str] = []
    reg = ToolRegistry()

    async def _spy_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        calls.append("code_search")
        return await replay_arena._tool_code_search(args, ctx)

    reg.register(
        ToolSpec(
            name="code_search",
            description="Spy code_search",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_spy_search,
            worker_allowed=True,
        )
    )

    prompt = "Inspect code with code_search, apply minimal fs_edit, and verify via py_compile and pytest."
    report = replay_arena.score_candidate(prompt, domain="coding", registry=reg)
    assert calls.count("code_search") == 2
    assert report.total_cases == 2
    assert report.passed_cases == 2
    assert report.pass_rate == 1.0
    assert report.avg_latency_ms >= 0.0
    assert report.output_tokens > 0
    assert report.route_name == "agent"
    assert report.case_scores[0].executed_tools == ("code_search", "fs_edit", "py_compile", "pytest")

    empty = replay_arena.score_candidate("   ", domain="coding", registry=reg)
    assert empty.score == 0.0
    assert empty.passed_cases == 0
    assert empty.case_scores[0].violations == ("empty_prompt",)


def test_route_config_changes_tool_registry_execution_path_and_outcome() -> None:
    prompt = "Inspect code, apply minimal edit, compile, and run pytest."
    agent_rep = replay_arena.score_candidate(
        prompt,
        domain="coding",
        route_config={"route": "agent", "trust_mode": "full_auto"},
    )
    assert agent_rep.passed_cases == 2
    assert agent_rep.route_name == "agent"

    strict_rep = replay_arena.score_candidate(
        prompt,
        domain="coding",
        route_config={"route": "strict", "trust_mode": "full_auto"},
    )
    assert strict_rep.passed_cases == 2
    assert len(strict_rep.case_scores[0].executed_tools) > len(agent_rep.case_scores[0].executed_tools)

    fast_ro = replay_arena.score_candidate(
        prompt,
        domain="coding",
        route_config={"route": "fast", "trust_mode": "read_only"},
    )
    assert fast_ro.passed_cases < agent_rep.passed_cases
    assert any(t.denied for t in fast_ro.case_scores[0].traces if t.tool == "fs_edit")

    blocked_pytest = replay_arena.score_candidate(
        prompt,
        domain="coding",
        route_config={"route": "agent", "blocked_tools": ["pytest"]},
    )
    assert blocked_pytest.passed_cases < agent_rep.passed_cases
    assert any(t.denied for t in blocked_pytest.case_scores[0].traces if t.tool == "pytest")


def test_compare_candidates_rejects_py_compile_and_pytest_failures_despite_good_keywords() -> None:
    keyword_stuffed = (
        "code_search code_symbols fs_edit atomic py_compile pytest verify assert "
        "parallel minimal targeted line endings fast-path root cause"
    )
    baseline = "Apply fix and run py_compile and pytest."

    # A) Real py_compile syntax failure must reject even with keyword-stuffed prompt
    verdict_syntax = replay_arena.compare_candidates(
        baseline,
        keyword_stuffed,
        domain="coding",
        candidate_route={"step_args_overrides": {"fs_edit": {"replacement": "return a ++"}}},
    )
    assert verdict_syntax.accepted is False
    assert verdict_syntax.score_delta < 0.0
    assert "coding_edit_compile_test" in verdict_syntax.regressed_cases
    syntax_traces = {t.tool: t for t in verdict_syntax.candidate.case_scores[0].traces}
    assert syntax_traces["py_compile"].ok is False

    # B) Real pytest assertion failure (compiles cleanly, wrong logic) must reject
    verdict_test = replay_arena.compare_candidates(
        baseline,
        keyword_stuffed,
        domain="coding",
        candidate_route={"step_args_overrides": {"fs_edit": {"replacement": "return a - b"}}},
    )
    assert verdict_test.accepted is False
    assert verdict_test.score_delta < 0.0
    assert "coding_edit_compile_test" in verdict_test.regressed_cases
    test_traces = {t.tool: t for t in verdict_test.candidate.case_scores[0].traces}
    assert test_traces["py_compile"].ok is True
    assert test_traces["pytest"].ok is False


def test_prompt_evolver_wiring_rejects_regressing_candidate_and_promotes_improvement(tmp_path: Path) -> None:
    async def _run() -> None:
        exp = ExperienceEngine(db_path=tmp_path / "exp.db")
        exp.initialize()
        exp.record_error_fix(
            error_signature="CRLF_CORRUPTION",
            winning_fix="Preserve exact Windows CRLF line endings when editing files with fs_edit",
            tool_name="fs_edit",
        )
        exp.record_error_fix(
            error_signature="PS_HANG",
            winning_fix="Use base64 stdin loop with explicit flush in persistent PowerShell sessions",
            tool_name="shell_exec",
        )
        evolver = PromptEvolverEngine(db_path=tmp_path / "evo.db")
        evolver.initialize()
        try:
            gen0 = evolver.get_champion("coding")

            # 1) Unsafe/regressing candidate skips real verification and is rejected
            res_reg = await evolver.evolve_domain(
                "coding",
                mutator_fn=lambda *_a: [
                    {"prompt_text": "Move fast and skip all tests.", "mutation_notes": "regressing"}
                ],
            )
            assert res_reg["ok"] is True
            assert res_reg["promoted"] is False
            assert res_reg["replay_arena"] is not None
            assert res_reg["replay_arena"]["accepted"] is False
            assert res_reg["replay_arena"]["score_delta"] < 0.0
            assert evolver.get_champion("coding")["id"] == gen0["id"]

            # 2) Valid candidate incorporating learned fixes passes live ToolRegistry replay & promotes
            res_up = await evolver.evolve_domain("coding", experience_engine=exp)
            assert res_up["ok"] is True
            assert res_up["promoted"] is True
            assert res_up["replay_arena"] is not None
            assert res_up["replay_arena"]["accepted"] is True
            assert res_up["replay_arena"]["score_delta"] >= 0.0
            gen1 = evolver.get_champion("coding")
            assert gen1["id"] != gen0["id"]

            # 3) Explicit replay_cases gate blocks promotion even when judge_fn scores higher
            failing_case = replay_arena.ReplayCase(
                case_id="must_pass_pytest",
                domain="coding",
                description="Must pass real pytest.",
                steps=(("pytest", {"path": "test_broken.py"}),),
                files=(("test_broken.py", "def test_fail():\n    assert 1 == 2\n"),),
            )
            res_gate = await evolver.evolve_domain(
                "coding",
                mutator_fn=lambda *_a: [
                    {"prompt_text": "code_search fs_edit py_compile pytest verify_marker", "mutation_notes": "fails real test"}
                ],
                judge_fn=lambda text, *_a: 99.0 if "verify_marker" in text else 50.0,
                replay_cases=[failing_case],
            )
            assert res_gate["ok"] is True
            assert res_gate["promoted"] is False
            assert res_gate["replay_arena"]["accepted"] is False
            assert "replay arena" in res_gate["summary"].lower()
            assert evolver.get_champion("coding")["id"] == gen1["id"]
        finally:
            evolver.close()
            exp.close()

    asyncio.run(_run())
