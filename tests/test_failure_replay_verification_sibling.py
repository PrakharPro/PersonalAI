from __future__ import annotations

from core.cognition import failure_autopsy
from core.cognition import failure_replay_verification_sibling as sibling
from core.cognition.failure_autopsy import (
    AvoidanceRule,
    FailureAutopsyEngine,
    FailureSignature,
    ReplayVerificationResult,
)


def test_reexports_preserve_backwards_compatibility() -> None:
    assert AvoidanceRule is sibling.AvoidanceRule
    assert ReplayVerificationResult is sibling.ReplayVerificationResult
    assert failure_autopsy._OVERBROAD_PATTERNS is sibling.OVERBROAD_PATTERNS
    assert failure_autopsy._build_directive is sibling.build_avoidance_directive


def test_synthesize_avoidance_rule_from_signature_and_mapping() -> None:
    sig = FailureSignature(
        signature_id="abc123def456",
        tool_name="python_verify",
        error_type="KeyError",
        normalized_message="KeyError: 'api_secret'",
        trigger_pattern="api_secret",
        raw_sample="KeyError: 'api_secret'",
        recall_trace={"matched_count": 0},
    )
    rule = sibling.synthesize_avoidance_rule(sig, now=1000.0)
    assert rule.rule_id == "avoid_abc123def456"
    assert rule.occurrences == 1
    assert rule.created_at == 1000.0
    assert "api_secret" in rule.avoidance_directive
    assert "not match('api_secret') before invoking python_verify" == rule.check_assertion
    assert rule.raw_samples == ["KeyError: 'api_secret'"]

    mapping_sig = {
        "signature_id": "abc123def456",
        "tool_name": "python_verify",
        "error_type": "KeyError",
        "normalized_message": "KeyError: 'api_secret'",
        "trigger_pattern": "api_secret",
        "raw_sample": "sample_2",
        "recall_trace": {"matched_count": 2, "ids": ["m1", "m2"]},
    }
    updated = sibling.synthesize_avoidance_rule(mapping_sig, existing_rule=rule, now=2000.0)
    assert updated is rule
    assert updated.occurrences == 2
    assert updated.last_seen_at == 2000.0
    assert updated.recall_trace["matched_count"] == 2

    # Sample deduplication and max-4 cap
    for idx in range(5):
        sibling.synthesize_avoidance_rule(
            {**mapping_sig, "raw_sample": f"sample_{idx}"},
            existing_rule=rule,
            now=2000.0 + idx,
        )
    assert len(rule.raw_samples) == 4

    # Reactivating a pruned rule resets counters and flags
    rule.status = "pruned"
    rule.times_injected = 5
    rule.prevented_errors = 1
    rule.overbroad = True
    rule.verified = True
    sibling.synthesize_avoidance_rule(mapping_sig, existing_rule=rule, now=3000.0)
    assert rule.status == "active"
    assert rule.times_injected == 0
    assert rule.prevented_errors == 0
    assert rule.overbroad is False
    assert rule.verified is False


def test_verify_rule_replay_outcomes() -> None:
    sig = FailureSignature(
        signature_id="sig_ok",
        tool_name="read_file",
        error_type="FileNotFoundError",
        normalized_message="FileNotFoundError: 'missing_cfg.yaml'",
        trigger_pattern="missing_cfg\\.yaml",
        raw_sample="FileNotFoundError: 'missing_cfg.yaml'",
    )
    rule = sibling.synthesize_avoidance_rule(sig)

    ok_res = sibling.verify_rule_replay(rule)
    assert ok_res.passed is True
    assert ok_res.reason == "verified"
    assert ok_res.positive_hits == 1
    assert ok_res.false_positives == 0
    assert rule.verified is True
    assert rule.verification_runs == 1
    assert rule.verification_passed == 1

    # Overbroad pattern
    rule.trigger_pattern = ".*"
    overbroad_res = sibling.verify_rule_replay(rule)
    assert overbroad_res.passed is False
    assert overbroad_res.reason == "overbroad_pattern"
    assert overbroad_res.false_positives > 0
    assert rule.overbroad is True

    # Invalid regex
    rule.trigger_pattern = "[unclosed"
    invalid_res = sibling.verify_rule_replay(rule)
    assert invalid_res.passed is False
    assert invalid_res.reason == "invalid_regex"
    assert rule.overbroad is True

    # False positive on clean control
    rule.trigger_pattern = "safe_check"
    fp_res = sibling.verify_rule_replay(rule)
    assert fp_res.passed is False
    assert fp_res.reason == "false_positive_on_clean_control"
    assert fp_res.false_positives >= 1
    assert rule.overbroad is True

    # Missed replay sample
    rule.trigger_pattern = "never_present_token"
    rule.error_type = "ToolError"
    miss_res = sibling.verify_rule_replay(rule, replay_samples=["completely different message"])
    assert miss_res.passed is False
    assert miss_res.reason == "missed_replay_sample"
    assert miss_res.positive_hits == 0

    # Verbose directive (> 45 tokens)
    rule.trigger_pattern = "missing_cfg\\.yaml"
    rule.token_cost = 50
    verbose_res = sibling.verify_rule_replay(rule, replay_samples=["missing_cfg.yaml"])
    assert verbose_res.passed is False
    assert verbose_res.reason == "directive_too_verbose"


def test_prune_zero_roi_rules_marks_eviction_targets() -> None:
    overbroad = sibling.synthesize_avoidance_rule(
        {
            "signature_id": "r_over",
            "tool_name": "shell",
            "error_type": "ToolError",
            "normalized_message": "generic",
            "trigger_pattern": ".*",
            "raw_sample": "generic",
        }
    )
    overbroad.overbroad = True

    zero_roi = sibling.synthesize_avoidance_rule(
        {
            "signature_id": "r_zero",
            "tool_name": "shell",
            "error_type": "KeyError",
            "normalized_message": "KeyError: 'stale_key'",
            "trigger_pattern": "stale_key",
            "raw_sample": "KeyError: 'stale_key'",
        }
    )
    zero_roi.times_injected = 3
    zero_roi.prevented_errors = 0

    low_roi = sibling.synthesize_avoidance_rule(
        {
            "signature_id": "r_low",
            "tool_name": "shell",
            "error_type": "KeyError",
            "normalized_message": "KeyError: 'weak_key'",
            "trigger_pattern": "weak_key",
            "raw_sample": "KeyError: 'weak_key'",
        }
    )
    low_roi.times_injected = 20
    low_roi.prevented_errors = 1  # roi ~ 0.04 < 0.1

    keeper = sibling.synthesize_avoidance_rule(
        {
            "signature_id": "r_keep",
            "tool_name": "python_verify",
            "error_type": "KeyError",
            "normalized_message": "KeyError: 'core_key'",
            "trigger_pattern": "core_key",
            "raw_sample": "KeyError: 'core_key'",
        }
    )
    keeper.verified = True
    keeper.times_injected = 4
    keeper.prevented_errors = 3

    overflow = sibling.synthesize_avoidance_rule(
        {
            "signature_id": "r_overflow",
            "tool_name": "read_file",
            "error_type": "FileNotFoundError",
            "normalized_message": "FileNotFoundError: 'temp_note.md'",
            "trigger_pattern": "temp_note\\.md",
            "raw_sample": "FileNotFoundError: 'temp_note.md'",
        }
    )
    overflow.times_injected = 1
    overflow.prevented_errors = 0

    pruned = sibling.prune_zero_roi_rules(
        [overbroad, zero_roi, low_roi, keeper, overflow],
        rent_grace_period=3,
        min_roi=0.1,
        max_prompt_tokens=keeper.token_cost,
    )
    pruned_ids = {item["rule_id"] for item in pruned}
    assert overbroad.rule_id in pruned_ids
    assert zero_roi.rule_id in pruned_ids
    assert low_roi.rule_id in pruned_ids
    assert overflow.rule_id in pruned_ids
    assert keeper.rule_id not in pruned_ids
    assert keeper.status == "active"


def test_engine_run_autopsy_wires_sibling_end_to_end() -> None:
    engine = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1)
    result = engine.run_autopsy(
        {"tool": "python_verify", "error": "KeyError: 'session_token'"},
        verify=True,
    )
    assert result["signature"]["tool_name"] == "python_verify"
    assert result["signature"]["error_type"] == "KeyError"
    assert result["rule"]["verified"] is True
    assert "session_token" in result["rule"]["avoidance_directive"]
    assert result["verification"]["passed"] is True
    assert result["pruned_rules"] == []

    # Second run updates the same rule and prunes a zero-ROI sibling rule
    stale = engine.record_failure({"tool": "shell", "error": "FileNotFoundError: 'old_file.txt'"})
    stale.times_injected = 2
    stale.prevented_errors = 0

    result2 = engine.run_autopsy(
        {"tool": "python_verify", "error": "KeyError: 'session_token'"},
        verify=True,
    )
    assert result2["rule"]["occurrences"] == 2
    assert any(p["rule_id"] == stale.rule_id for p in result2["pruned_rules"])
