"""Unit tests for Epic 9.1: Domain Brier-Score Epistemic Calibrator."""

from __future__ import annotations

from pathlib import Path

from core.cognition.compute_escalator import ComputeEscalator, select_compute_gear
from core.cognition.epistemic_calibrator import EpistemicCalibrator
from core.rsi.athena.darwin_singularity import run_darwin_singularity

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _seed_calibrator() -> EpistemicCalibrator:
    cal = EpistemicCalibrator()
    for i in range(15):
        cal.record_outcome("concurrency_race", 0.92, 1 if i < 3 else 0)
        cal.record_outcome("syntax_format", 0.90, 1 if i < 14 else 0)
    return cal


def test_overconfident_and_calibrated_domain_stats() -> None:
    cal = _seed_calibrator()
    race = cal.domain_stats("concurrency_race")
    syntax = cal.domain_stats("syntax_format")

    assert race["samples"] == 15
    assert race["brier_score"] > 0.50
    assert race["ece"] > 0.50
    assert race["is_overconfident"] is True
    assert race["is_blind_spot"] is True
    assert cal.calibrate("concurrency_race", 0.92) < 0.45

    assert syntax["samples"] == 15
    assert syntax["brier_score"] < 0.15
    assert syntax["is_blind_spot"] is False
    assert cal.calibrate("syntax_format", 0.90) > 0.80
    assert cal.calibrate("syntax_format", 0.90) > cal.calibrate("concurrency_race", 0.92)


def test_cold_start_clamping_summary_and_reset() -> None:
    cal = EpistemicCalibrator()
    empty_stats = cal.domain_stats("unknown_domain")
    assert empty_stats["samples"] == 0
    assert empty_stats["brier_score"] == 0.0
    assert empty_stats["is_blind_spot"] is False
    assert cal.calibrate("unknown_domain", 0.73) == 0.73
    assert cal.calibrate("unknown_domain", 1.8) == 1.0
    assert cal.calibrate("unknown_domain", -0.5) == 0.0

    cal.record_outcome("  Alpha ", 1.5, True)
    cal.record_outcome("alpha", 0.9, False)
    cal.record_outcome("alpha", 0.9, False)
    cal.record_outcome("beta", 0.8, 1)
    summary = cal.summary()
    assert summary["total_samples"] == 4
    assert "alpha" in summary["domains"]
    assert "beta" in summary["domains"]
    assert summary["worst_domain"] == "alpha"
    assert "alpha" in summary["blind_spots"]

    cal.reset("alpha")
    assert cal.domain_stats("alpha")["samples"] == 0
    assert cal.domain_stats("beta")["samples"] == 1
    cal.reset()
    assert cal.summary()["total_samples"] == 0


def test_compute_escalator_escalates_overconfident_domain() -> None:
    cal = _seed_calibrator()
    esc = ComputeEscalator(calibrator=cal)

    d_race = esc.select_compute_gear("Check lock ordering", domain="concurrency_race", confidence=0.92)
    d_syntax = esc.select_compute_gear("Format docstring", domain="syntax_format", confidence=0.90)
    assert d_race["gear"] == "branch_and_critic"
    assert d_syntax["gear"] == "reflex"
    assert d_race["entropy"] > d_syntax["entropy"]
    assert d_race["components"]["raw_confidence"] == 0.92
    assert d_race["components"]["calibrated_confidence"] < 0.45

    cal_race = cal.calibrate("concurrency_race", 0.92)
    cal_syntax = cal.calibrate("syntax_format", 0.90)
    g_race = select_compute_gear(confidence=cal_race, uncertainty=1.0 - cal_race)
    g_syntax = select_compute_gear(confidence=cal_syntax, uncertainty=1.0 - cal_syntax)
    assert g_race["gear"] == "branch_and_critic"
    assert g_syntax["gear"] == "reflex"

    baseline = ComputeEscalator().select_compute_gear("hi", task_kind="chat")
    assert baseline["gear"] == "reflex"
    assert baseline["components"]["epistemic_boost"] == 0.0
    assert "raw_confidence" not in baseline["components"]


def test_darwin_singularity_passes_l4_brier_calibrated_epistemic_router() -> None:
    res = run_darwin_singularity(PROJECT_ROOT)
    by_id = {c["id"]: c for c in res["challenges"]}
    challenge = by_id["l4_brier_calibrated_epistemic_router"]
    assert challenge["passed"] is True, challenge["detail"]
