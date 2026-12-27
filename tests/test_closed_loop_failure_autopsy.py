from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from core.brain import BrainConfig, BrainContext, HybridBrain, STATIC_SYSTEM_PROMPT
from core.cognition.failure_autopsy import (
    FailureAutopsyEngine,
    record_and_prune,
)


def test_repeated_tool_errors_promote_to_verified_avoidance_rules() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3, min_roi=0.1, verify_min_occurrences=2)
    err1 = {
        "tool": "python_verify",
        "error": "File \"C:\\temp\\tmpabc1.py\", line 10\nKeyError: 'missing_api_token'",
    }
    err2 = {
        "tool": "python_verify",
        "error": "File \"C:\\temp\\tmpxyz2.py\", line 22\nKeyError: 'missing_api_token'",
    }

    first = record_and_prune(tool_errors=[err1], engine=engine)
    assert first["active_count"] == 1
    assert first["verified_count"] == 0
    assert first["verification_results"] == []
    assert first["active_rules"][0]["verified"] is False

    second = record_and_prune(tool_errors=[err2], engine=engine)
    assert second["active_count"] == 1
    assert second["verified_count"] == 1
    assert len(second["verification_results"]) == 1
    vr = second["verification_results"][0]
    assert vr["passed"] is True
    assert vr["positive_hits"] == vr["positive_total"]
    assert vr["false_positives"] == 0
    rule = second["verified_rules"][0]
    assert rule["verified"] is True
    assert rule["verification_passed"] == 1
    assert rule["occurrences"] == 2
    assert "missing_api_token" in rule["avoidance_directive"]
    assert rule["mdl_description_cost"] > 0.0


def test_user_correction_converts_to_verified_rule() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3, min_roi=0.1)
    res = engine.record_and_prune(
        user_corrections=["Never pass unvalidated 'legacy_flag' to deploy script"],
        tool_name="deploy_tool",
    )
    assert res["verified_count"] == 1
    rule = res["verified_rules"][0]
    assert rule["source_kind"] == "user_correction"
    assert rule["verified"] is True
    assert rule["tool_name"] == "deploy_tool"
    assert "legacy_flag" in rule["avoidance_directive"]


def test_overbroad_rule_rejected_by_replay_verification_and_pruned() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=3, min_roi=0.1)
    rule = engine.record_failure({"tool": "shell", "error": "ToolError: generic failure"})
    rule.trigger_pattern = ".*"

    vr = engine.verify_rule_replay(rule)
    assert vr.passed is False
    assert vr.reason == "overbroad_pattern"
    assert vr.false_positives > 0
    assert rule.verified is False
    assert rule.overbroad is True

    pruned = engine.prune_zero_roi_rules()
    pruned_ids = {p["rule_id"] for p in pruned}
    assert rule.rule_id in pruned_ids
    assert engine.test_candidate("anything") == []


def test_mdl_heuristic_prunes_zero_roi_prompt_bloat_and_enforces_token_budget() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1, max_prompt_tokens=60)
    bloat_a = engine.record_failure({"tool": "read_file", "error": "FileNotFoundError: 'old_alpha.cfg'"})
    bloat_b = engine.record_failure({"tool": "read_file", "error": "FileNotFoundError: 'old_beta.cfg'"})
    useful = engine.record_failure({"tool": "python_verify", "error": "KeyError: 'session_key'"})
    # Make all three pass replay verification
    for r in (bloat_a, bloat_b, useful):
        assert engine.verify_rule_replay(r).passed is True

    # Inject all rules (tight token budget will still allow active tracking before grace period)
    useful.times_injected = 2
    useful.prevented_errors = 1
    bloat_a.times_injected = 2
    bloat_a.prevented_errors = 0
    bloat_b.times_injected = 1
    bloat_b.prevented_errors = 0

    budget = useful.token_cost + 1
    out = engine.record_and_prune(max_prompt_tokens=budget)
    active_ids = {r["rule_id"] for r in out["active_rules"]}
    pruned_ids = {r["rule_id"] for r in out["pruned_rules"]}

    assert useful.rule_id in active_ids
    assert bloat_a.rule_id in pruned_ids
    assert bloat_b.rule_id in pruned_ids
    assert out["tokens_pruned"] > 0
    assert out["prompt_tokens_used"] <= budget
    assert useful.mdl_net_gain() > bloat_a.mdl_net_gain()


def test_hybrid_brain_respond_error_path_wires_record_and_prune_and_injects_verified_rules() -> None:
    autopsy = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1, verify_min_occurrences=2)
    cfg = BrainConfig(primary_provider="nvidia", local_fallback_policy="never")
    brain = HybridBrain(config=cfg, autopsy_engine=autopsy)
    brain._nvidia_api_key = "test-key"
    brain._call_cloud_full = AsyncMock(side_effect=KeyError("missing_api_key"))

    ctx = BrainContext()
    static_before = STATIC_SYSTEM_PROMPT

    async def _run() -> None:
        # Clean turn before failures has no avoidance block
        msgs_clean = brain.build_messages("hello", context=ctx)
        assert "AVOIDANCE RULES" not in msgs_clean[1]["content"]

        # Two repeated failures in respond() promote a verified rule
        await brain.respond("run tool", context=ctx, tools_required=True)
        assert brain.stats["failure_autopsy_runs"] == 1
        assert brain._last_autopsy_report is not None
        assert brain._last_autopsy_report["verified_count"] == 0

        await brain.respond("run tool again", context=ctx, tools_required=True)
        assert brain.stats["failure_autopsy_runs"] == 2
        assert brain.stats["failure_autopsy_verified"] >= 1
        assert brain._last_autopsy_report["verified_count"] >= 1

        # Next build_messages() injects verified avoidance block (injection 1 & 2)
        msgs_after_1 = brain.build_messages("try again", context=ctx)
        assert "[AVOIDANCE RULES — TEST-TIME INVARIANTS]" in msgs_after_1[1]["content"]
        assert "missing_api_key" in msgs_after_1[1]["content"]
        assert STATIC_SYSTEM_PROMPT == static_before
        assert msgs_after_1[0]["content"].startswith(STATIC_SYSTEM_PROMPT)

        # Injection 2 reaches grace period with zero prevented errors
        msgs_after_2 = brain.build_messages("try again 2", context=ctx)
        assert "[AVOIDANCE RULES — TEST-TIME INVARIANTS]" in msgs_after_2[1]["content"]

        # Next build_messages() prunes the zero-ROI rule and stops injecting it
        msgs_pruned = brain.build_messages("try again 3", context=ctx)
        assert "AVOIDANCE RULES" not in msgs_pruned[1]["content"]

    asyncio.run(_run())


def test_record_and_prune_credits_prevention_by_tool_name_before_pruning() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1, verify_min_occurrences=1)
    rule = engine.record_failure({"tool": "python_verify", "error": "KeyError: 'config_flag'"})
    assert engine.verify_rule_replay(rule).passed is True
    # Rule is at the exact rent grace threshold with 0 prevented errors
    rule.times_injected = 2
    rule.prevented_errors = 0

    out = engine.record_and_prune(prevented_rule_ids=["python_verify"])
    assert out["prevented_credited"] == 1
    assert rule.prevented_errors == 1
    assert rule.status == "active"
    assert rule.rule_id in {r["rule_id"] for r in out["active_rules"]}
    assert rule.rule_id not in {r["rule_id"] for r in out["pruned_rules"]}


def test_hybrid_brain_respond_success_credits_injected_rules_and_ollama_error_records_signature() -> None:
    autopsy = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1, verify_min_occurrences=2)
    cfg = BrainConfig(primary_provider="nvidia", local_fallback_policy="always")
    brain = HybridBrain(config=cfg, autopsy_engine=autopsy)
    brain._nvidia_api_key = "test-key"
    ctx = BrainContext()

    async def _run() -> None:
        # Fail cloud twice -> promotes a verified rule; ollama also fails -> records ollama_fallback signature
        brain._call_cloud_full = AsyncMock(side_effect=KeyError("missing_token"))
        brain._call_ollama = AsyncMock(side_effect=TimeoutError("ollama_down"))
        await brain.respond("turn 1", context=ctx)
        await brain.respond("turn 2", context=ctx)

        tracked_tools = {r.tool_name for r in autopsy._rules.values()}
        assert "cloud_llm" in tracked_tools
        assert "ollama_fallback" in tracked_tools

        # Now cloud succeeds while verified rule is injected -> accrues prevention credit
        brain._call_cloud_full = AsyncMock(
            return_value=("nvidia", "test-model", "all good", "", None, 10, 5, 0)
        )
        await brain.respond("turn 3", context=ctx)
        assert brain.stats["failure_autopsy_prevented"] >= 1
        cloud_rules = [r for r in autopsy._rules.values() if r.tool_name == "cloud_llm"]
        assert cloud_rules and cloud_rules[0].prevented_errors >= 1

    asyncio.run(_run())


def test_hybrid_brain_tool_loop_enforces_avoidance_gating_and_credits_clean_tool_success() -> None:
    from types import SimpleNamespace
    from core.tools.registry import ToolResult, ToolTier

    autopsy = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1, verify_min_occurrences=1)
    autopsy.record_and_prune(
        tool_errors=[{"tool": "read_file", "error": "PermissionError: 'secret_ghost.cfg'"}],
        verify_min_occurrences=1,
    )
    cfg = BrainConfig(primary_provider="nvidia", local_fallback_policy="never")
    brain = HybridBrain(config=cfg, autopsy_engine=autopsy)
    brain._nvidia_api_key = "test-key"

    executed_calls: list[dict] = []

    class _FakeRegistry:
        is_shade_scoped = False

        def get(self, name: str):
            return SimpleNamespace(name=name, tier=ToolTier.READ_ONLY, mutating=False)

        def resolve_effective_tier(self, name: str, args: dict, trust_mode: str = "safe"):
            return ToolTier.READ_ONLY

        async def execute(self, name: str, args: dict, tool_ctx, approved: bool = False, scope: str = "chat"):
            executed_calls.append({"name": name, "args": args})
            return ToolResult(ok=True, output='{"ok": true, "content": "hello"}', summary="ok")

    tc_blocked = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "read_file", "arguments": '{"path": "secret_ghost.cfg"}'},
    }
    tc_clean = {
        "id": "call_2",
        "type": "function",
        "function": {"name": "read_file", "arguments": '{"path": "ok.txt"}'},
    }
    responses = [
        ("nvidia", "m", "", [tc_blocked], None, 10, 5, 0),
        ("nvidia", "m", "", [tc_clean], None, 10, 5, 0),
        ("nvidia", "m", "done", [], None, 10, 5, 0),
    ]
    call_idx = {"i": 0}

    async def _fake_cloud_full(*args, **kwargs):
        res = responses[min(call_idx["i"], len(responses) - 1)]
        call_idx["i"] += 1
        return res

    brain._call_cloud_full = _fake_cloud_full
    tool_ctx = SimpleNamespace(workspace_path="", active_workspace_path="", memory=None, skill_manager=None, state=None)

    async def _run() -> None:
        resp = await brain._run_tool_loop(
            messages=[{"role": "system", "content": STATIC_SYSTEM_PROMPT}, {"role": "user", "content": "read files"}],
            user_text="read files",
            context=BrainContext(),
            mode="banter",
            registry=_FakeRegistry(),  # type: ignore[arg-type]
            tool_ctx=tool_ctx,  # type: ignore[arg-type]
            openai_tools=[],
            allow_tools=True,
            is_user_reply=True,
            is_worker=False,
            scope="chat",
            max_steps=4,
            max_calls=4,
            start_step=0,
            calls_used=0,
            initial_effort="low",
            initial_used_vision=False,
            initial_used_dev_tools=False,
            image_b64=None,
            on_tool_start=None,
        )
        assert resp.bubble == "done"
        # Blocked invocation never reached registry.execute; only the clean call executed
        assert len(executed_calls) == 1
        assert executed_calls[0]["args"]["path"] == "ok.txt"
        assert brain.stats["failure_autopsy_blocked"] >= 1
        assert brain.stats["failure_autopsy_prevented"] >= 2
        rf_rule = next(r for r in autopsy._rules.values() if r.tool_name == "read_file")
        assert rf_rule.prevented_errors >= 2

    asyncio.run(_run())
