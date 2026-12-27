from __future__ import annotations

from core.cognition import replay_arena_evaluator
from core.cognition.failure_autopsy import AvoidanceRule, FailureAutopsyEngine
from core.cognition.replay_arena import ReplayCase, ToolTrace


def test_repeated_tool_traces_produce_verified_avoidance_rules() -> None:
    traces = [
        ToolTrace(tool="python_verify", ok=False, denied=False, latency_ms=12.0, output_tokens=8, summary="KeyError: 'api_secret'"),
        ToolTrace(tool="python_verify", ok=False, denied=False, latency_ms=10.5, output_tokens=8, summary="KeyError: 'api_secret'"),
        ToolTrace(tool="python_verify", ok=True, denied=False, latency_ms=4.0, output_tokens=4, summary="ok healthy execution"),
    ]
    report = replay_arena_evaluator.evaluate_and_prune(tool_traces=traces, min_occurrences=2)
    assert report.extracted_error_traces == 2
    assert report.repeated_error_groups == 1
    assert len(report.verified_rules) == 1
    rule = report.verified_rules[0]
    assert rule.verified is True
    assert rule.status == "verified"
    assert rule.tool_name == "python_verify"
    assert rule.error_type == "KeyError"
    assert "api_secret" in rule.avoidance_directive
    assert rule.false_positives == 0
    assert rule.replay_hits == 2
    assert rule.description_bits > 0.0


def test_live_replay_cases_convert_repeated_failures_and_keep_clean_controls() -> None:
    cases = (
        ReplayCase(
            case_id="fail_compile_1",
            domain="coding",
            description="Compile missing file 1",
            steps=(("py_compile", {"path": "ghost_mod.py"}),),
        ),
        ReplayCase(
            case_id="fail_compile_2",
            domain="coding",
            description="Compile missing file 2",
            steps=(("py_compile", {"path": "ghost_mod.py"}),),
        ),
        ReplayCase(
            case_id="pass_compile",
            domain="coding",
            description="Compile valid file",
            steps=(("py_compile", {"path": "ok_mod.py"}),),
            files=(("ok_mod.py", "def ok():\n    return 1\n"),),
        ),
    )
    report = replay_arena_evaluator.evaluate_and_prune(replay_cases=cases, min_occurrences=2)
    assert len(report.replay_case_scores) == 3
    assert report.extracted_error_traces == 2
    assert report.repeated_error_groups == 1
    assert len(report.verified_rules) == 1
    rule = report.verified_rules[0]
    assert rule.tool_name == "py_compile"
    assert rule.false_positives == 0
    assert rule.verified is True


def test_overbroad_rule_is_rejected_and_pruned() -> None:
    overbroad = AvoidanceRule(
        rule_id="avoid_broad",
        signature_id="broad",
        tool_name="shell",
        error_type="ToolError",
        trigger_pattern=".*",
        avoidance_directive="Avoid everything.",
        check_assertion="never",
        occurrences=3,
        raw_samples=["shell failed"],
    )
    report = replay_arena_evaluator.evaluate_and_prune([overbroad], min_occurrences=2)
    assert len(report.verified_rules) == 0
    assert len(report.pruned_rules) == 1
    assert report.pruned_rules[0].prune_reason == "overbroad_false_positive"
    assert overbroad.status == "pruned"
    assert overbroad.overbroad is True
    assert overbroad.verified is False


def test_mdl_pruning_drops_zero_roi_rules_and_keeps_high_roi() -> None:
    high_roi = AvoidanceRule(
        rule_id="avoid_good",
        signature_id="good",
        tool_name="python_verify",
        error_type="KeyError",
        trigger_pattern="session_token",
        avoidance_directive="Verify session_token before calling python_verify.",
        check_assertion="session_token in payload",
        occurrences=3,
        times_injected=3,
        prevented_errors=2,
        raw_samples=["KeyError: 'session_token'"],
    )
    zero_roi = AvoidanceRule(
        rule_id="avoid_bloat",
        signature_id="bloat",
        tool_name="read_file",
        error_type="FileNotFoundError",
        trigger_pattern="stale_legacy_cfg",
        avoidance_directive="Confirm stale_legacy_cfg exists before calling read_file.",
        check_assertion="exists(stale_legacy_cfg)",
        occurrences=2,
        times_injected=3,
        prevented_errors=0,
        raw_samples=["FileNotFoundError: 'stale_legacy_cfg'"],
    )
    negative_gain = AvoidanceRule(
        rule_id="avoid_neg",
        signature_id="neg",
        tool_name="fs_edit",
        error_type="ValueError",
        trigger_pattern="bad_indent_token",
        avoidance_directive="Validate indentation for bad_indent_token before editing files in workspace.",
        check_assertion="valid indent",
        occurrences=1,
        times_injected=2,
        prevented_errors=0,
        raw_samples=["ValueError: bad_indent_token"],
    )
    report = replay_arena_evaluator.evaluate_and_prune(
        [high_roi, zero_roi, negative_gain],
        rent_grace_period=3,
        min_roi=0.1,
        min_occurrences=2,
    )
    kept_ids = {r.rule_id for r in report.kept_rules}
    pruned_reasons = {r.rule_id: r.prune_reason for r in report.pruned_rules}
    assert kept_ids == {"avoid_good"}
    assert high_roi.status == "active"
    assert high_roi.verified is True
    assert pruned_reasons["avoid_bloat"] == "zero_roi_rent"
    assert pruned_reasons["avoid_neg"] == "negative_mdl_gain"
    assert zero_roi.status == "pruned"
    assert negative_gain.status == "pruned"
    assert report.tokens_pruned > 0


def test_token_budget_starvation_prunes_lower_roi_rules() -> None:
    r1 = AvoidanceRule(
        rule_id="avoid_top",
        signature_id="top",
        tool_name="pytest",
        error_type="AssertionError",
        trigger_pattern="invariant_alpha",
        avoidance_directive="Check invariant_alpha before pytest.",
        check_assertion="alpha",
        occurrences=4,
        times_injected=2,
        prevented_errors=2,
        token_cost=10,
        raw_samples=["AssertionError: invariant_alpha"],
    )
    r2 = AvoidanceRule(
        rule_id="avoid_low",
        signature_id="low",
        tool_name="pytest",
        error_type="AssertionError",
        trigger_pattern="invariant_beta",
        avoidance_directive="Check invariant_beta before pytest.",
        check_assertion="beta",
        occurrences=2,
        times_injected=0,
        prevented_errors=0,
        token_cost=10,
        raw_samples=["AssertionError: invariant_beta"],
    )
    report = replay_arena_evaluator.evaluate_and_prune([r1, r2], max_prompt_tokens=16, min_occurrences=2)
    assert [r.rule_id for r in report.kept_rules] == ["avoid_top"]
    assert report.prompt_tokens_used == 10
    assert report.pruned_rules[0].rule_id == "avoid_low"
    assert report.pruned_rules[0].prune_reason == "token_budget_starved"


def test_failure_autopsy_post_mortem_wires_evaluator(monkeypatch) -> None:
    engine = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1, verify_min_occurrences=2)
    calls: list[int] = []
    real_eval = replay_arena_evaluator.evaluate_and_prune

    def _spy_eval(*args, **kwargs):
        calls.append(len(args[0]) if args else 0)
        return real_eval(*args, **kwargs)

    monkeypatch.setattr(replay_arena_evaluator, "evaluate_and_prune", _spy_eval)

    traces = [
        ToolTrace(tool="fs_edit", ok=False, denied=False, latency_ms=5.0, output_tokens=4, summary="FileNotFoundError: 'missing_target.py'"),
        ToolTrace(tool="fs_edit", ok=False, denied=False, latency_ms=4.0, output_tokens=4, summary="FileNotFoundError: 'missing_target.py'"),
    ]
    out = engine.post_mortem(
        tool_errors=[
            {"tool": "python_verify", "error": "KeyError: 'cfg_key'"},
            {"tool": "python_verify", "error": "KeyError: 'cfg_key'"},
        ],
        tool_traces=traces,
    )
    assert calls == [1]
    assert len(out["verified_rules"]) == 2
    assert "AVOIDANCE RULES" in out["prompt_block"]
    assert out["evaluation"]["repeated_error_groups"] == 1
    assert any(r["tool_name"] == "python_verify" for r in out["verified_rules"])
    assert any(r["tool_name"] == "fs_edit" for r in out["verified_rules"])


def test_evaluate_and_prune_is_deterministic() -> None:
    traces = [
        ToolTrace(tool="code_search", ok=False, denied=False, latency_ms=3.0, output_tokens=4, summary="ValueError: 'bad_regex'"),
        ToolTrace(tool="code_search", ok=False, denied=False, latency_ms=3.0, output_tokens=4, summary="ValueError: 'bad_regex'"),
    ]
    first = replay_arena_evaluator.evaluate_and_prune(tool_traces=traces, min_occurrences=2).to_dict()
    second = replay_arena_evaluator.evaluate_and_prune(tool_traces=traces, min_occurrences=2).to_dict()
    assert first == second


def test_hybrid_brain_tool_error_invokes_post_mortem_and_verifies_rule() -> None:
    import asyncio
    from types import SimpleNamespace
    from core.brain import BrainConfig, BrainContext, HybridBrain, STATIC_SYSTEM_PROMPT
    from core.tools.registry import ToolResult, ToolTier

    autopsy = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1, verify_min_occurrences=2)
    pm_calls: list[int] = []
    real_pm = autopsy.post_mortem

    def _spy_pm(*args, **kwargs):
        pm_calls.append(len(kwargs.get("tool_traces") or ()))
        return real_pm(*args, **kwargs)

    autopsy.post_mortem = _spy_pm  # type: ignore[method-assign]
    brain = HybridBrain(config=BrainConfig(primary_provider="nvidia", local_fallback_policy="never"), autopsy_engine=autopsy)
    brain._nvidia_api_key = "test-key"

    class _FailingRegistry:
        is_shade_scoped = False

        def get(self, name: str):
            return SimpleNamespace(name=name, tier=ToolTier.READ_ONLY, mutating=False)

        def resolve_effective_tier(self, name: str, args: dict, trust_mode: str = "safe"):
            return ToolTier.READ_ONLY

        async def execute(self, name: str, args: dict, tool_ctx, approved: bool = False, scope: str = "chat"):
            return ToolResult(ok=False, output="KeyError: 'missing_live_key'", summary="KeyError: 'missing_live_key'")

    tc1 = {"id": "c1", "type": "function", "function": {"name": "read_cfg", "arguments": '{"k": "1"}'}}
    tc2 = {"id": "c2", "type": "function", "function": {"name": "read_cfg", "arguments": '{"k": "2"}'}}
    responses = [
        ("nvidia", "m", "", [tc1], None, 5, 5, 0),
        ("nvidia", "m", "", [tc2], None, 5, 5, 0),
        ("nvidia", "m", "done", [], None, 5, 5, 0),
    ]
    idx = {"i": 0}

    async def _fake_cloud(*args, **kwargs):
        out = responses[min(idx["i"], len(responses) - 1)]
        idx["i"] += 1
        return out

    brain._call_cloud_full = _fake_cloud
    tool_ctx = SimpleNamespace(workspace_path="", active_workspace_path="", memory=None, skill_manager=None, state=None)

    async def _run() -> None:
        resp = await brain._run_tool_loop(
            messages=[{"role": "system", "content": STATIC_SYSTEM_PROMPT}, {"role": "user", "content": "read"}],
            user_text="read", context=BrainContext(), mode="banter",
            registry=_FailingRegistry(),  # type: ignore[arg-type]
            tool_ctx=tool_ctx,  # type: ignore[arg-type]
            openai_tools=[], allow_tools=True, is_user_reply=True, is_worker=False, scope="chat",
            max_steps=4, max_calls=4, start_step=0, calls_used=0, initial_effort="low",
            initial_used_vision=False, initial_used_dev_tools=False, image_b64=None, on_tool_start=None,
        )
        assert resp.bubble.startswith("done")

    asyncio.run(_run())
    assert pm_calls == [1, 1]
    assert brain.stats["failure_autopsy_runs"] == 2
    assert brain.stats["failure_autopsy_verified"] >= 1
    assert brain._last_autopsy_report is not None
    assert "evaluation" in brain._last_autopsy_report
