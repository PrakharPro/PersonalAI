"""Unit tests for core.cognition.mdl_metabolic_judge and its failure_autopsy wiring."""

from __future__ import annotations

from pathlib import Path

from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.cognition.mdl_metabolic_judge import (
    MDLPolicy,
    judge_autopsy_rule_batch,
    judge_mdl_fitness,
)
from core.rsi.athena.darwin_l7_godel_mdl import _l7_mdl_metabolic_bloat_judge


def test_compression_is_approved_and_rewarded() -> None:
    res = judge_mdl_fitness(delta_iq=0.0, delta_loc=-180)
    assert res["approve"] is True
    assert res["verdict"] == "compression_reward"
    assert res["compression_bonus"] > 0.0
    assert res["mdl_score"] > 0.0
    assert res["iq_density_per_100_loc"] is None


def test_zero_iq_bloat_is_rejected() -> None:
    res = judge_mdl_fitness(delta_iq=0.0, delta_loc=420)
    assert res["approve"] is False
    assert res["verdict"] == "zero_iq_bloat"
    assert res["compression_bonus"] == 0.0
    assert res["metabolic_cost"] > 0.0
    assert res["mdl_score"] < 0.0


def test_productive_growth_is_approved() -> None:
    res = judge_mdl_fitness(delta_iq=5.0, delta_loc=150)
    assert res["approve"] is True
    assert res["verdict"] == "productive_growth"
    assert res["mdl_score"] > 0.0
    assert res["iq_density_per_100_loc"] is not None
    assert res["iq_density_per_100_loc"] > 3.0


def test_low_iq_density_bloat_is_rejected() -> None:
    res = judge_mdl_fitness(delta_iq=0.1, delta_loc=500)
    assert res["approve"] is False
    assert res["verdict"] == "low_iq_density_bloat"
    assert res["iq_density_per_100_loc"] == 0.02


def test_iq_regression_is_rejected_even_with_compression() -> None:
    res = judge_mdl_fitness(delta_iq=-1.0, delta_loc=-200)
    assert res["approve"] is False
    assert res["verdict"] == "iq_regression"
    assert res["compression_bonus"] == 0.0


def test_non_finite_delta_iq_is_invalid() -> None:
    for bad in (float("nan"), float("inf"), float("-inf")):
        res = judge_mdl_fitness(delta_iq=bad, delta_loc=0)
        assert res["approve"] is False
        assert res["verdict"] == "invalid_metrics"


def test_token_cost_and_custom_policy() -> None:
    heavy_tokens = judge_mdl_fitness(delta_iq=0.0, delta_loc=0, delta_tokens=200)
    assert heavy_tokens["approve"] is False
    assert heavy_tokens["verdict"] == "metabolic_deficit"
    assert heavy_tokens["mdl_score"] < 0.0

    saved_tokens = judge_mdl_fitness(delta_iq=0.0, delta_loc=0, delta_tokens=-200)
    assert saved_tokens["approve"] is True
    assert saved_tokens["mdl_score"] > 0.0

    strict = MDLPolicy(zero_iq_bloat_cap_loc=5, min_iq_per_100_loc=2.0)
    res = judge_mdl_fitness(delta_iq=1.0, delta_loc=100, policy=strict)
    assert res["approve"] is False
    assert res["verdict"] == "low_iq_density_bloat"


def test_minor_neutral_change_within_cap_passes_when_score_non_negative() -> None:
    policy = MDLPolicy(loc_cost_per_line=0.0, zero_iq_bloat_cap_loc=25)
    res = judge_mdl_fitness(delta_iq=0.0, delta_loc=10, policy=policy)
    assert res["approve"] is True
    assert res["verdict"] == "neutral_pass"


def test_judge_autopsy_rule_batch_computes_metadata() -> None:
    judgment = judge_autopsy_rule_batch(
        active_rules=[{"verified": True, "prevented_errors": 2}],
        pruned_rules=[{"rule_id": "r1"}, {"rule_id": "r2"}],
        prevented_credited=1,
        tokens_pruned=40,
        prompt_tokens_used=15,
    )
    assert judgment["approve"] is True
    assert judgment["active_count"] == 1
    assert judgment["pruned_count"] == 2
    assert judgment["verified_count"] == 1
    assert judgment["tokens_pruned"] == 40
    assert judgment["prompt_tokens_used"] == 15
    assert judgment["delta_loc"] == -25
    assert judgment["delta_iq"] == 2.0


def test_failure_autopsy_wires_mdl_judgment() -> None:
    engine = FailureAutopsyEngine()
    rec = engine.record_and_prune(
        [{"tool": "read_file", "error": "KeyError: 'missing_key'"}]
    )
    assert "mdl_judgment" in rec
    assert isinstance(rec["mdl_judgment"], dict)
    assert "approve" in rec["mdl_judgment"]
    assert "mdl_score" in rec["mdl_judgment"]

    pm = engine.post_mortem(
        [{"tool": "read_file", "error": "KeyError: 'missing_key'"}],
        mark_injected=False,
    )
    assert "mdl_judgment" in pm
    assert isinstance(pm["mdl_judgment"], dict)
    assert "verdict" in pm["mdl_judgment"]


def test_darwin_l7_mdl_metabolic_bloat_judge_exam_passes() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    ok, details = _l7_mdl_metabolic_bloat_judge(repo_root)
    assert ok is True, details
