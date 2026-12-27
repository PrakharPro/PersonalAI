from __future__ import annotations

import json

import pytest

from core.cognition.synthesis_executor import synthesize_and_verify_variants
from core.synapses import synthesis_lab_bench_verify_synapse as synapse

VERBOSE_SOURCE = '''
def compute_weighted_score(base_value: int, multiplier: int) -> int:
    """Compute a deterministic weighted score with verbose documentation and dead code."""
    seconds_in_two_hours = 2 * 60 * 60
    if False:
        return -999999
    if True:
        scaled = base_value * multiplier + (seconds_in_two_hours - 7200)
        return scaled + 10
    return base_value - 1
'''


@pytest.fixture(autouse=True)
def _reset_history() -> None:
    synapse._clear_falsification_history()


def test_synthesize_and_verify_wires_lab_bench_verification() -> None:
    cases = [
        {"args": (3, 4), "expected": 22},
        {"args": (10, 2), "expected": 30},
        {"args": (-5, 3), "expected": -5},
    ]
    res = synthesize_and_verify_variants(
        VERBOSE_SOURCE,
        entry_func="compute_weighted_score",
        test_cases=cases,
    )

    assert res["ok"] is True
    assert res["verified_before_speak"] is True
    assert res["falsification_results"] == []

    lab = res["lab_bench_verification"]
    assert lab["ok"] is True
    assert lab["verified"] is True
    assert lab["falsified"] is False
    assert lab["verdict"] == "verified"
    assert lab["distinct_inputs"] >= 2
    assert lab["distinct_outputs"] >= 2
    assert lab["lab_property"]["all_passed"] is True
    assert lab["lab_profile"]["ok"] is True
    assert lab["lab_stats"] is not None
    assert lab["lab_stats"]["ok"] is True

    assert lab["recorded_history_count"] >= 1
    history = synapse._get_falsification_history()
    assert len(history) == 1
    assert history[0]["verified"] is True


def test_single_case_is_augmented_with_differing_input() -> None:
    src = """
def add_offset(value: int) -> int:
    return value + 10
"""
    report = synapse.run_verified_variant(
        {"name": "compact", "code": src},
        entry_func="add_offset",
        baseline_code=src,
        test_cases=[{"args": (5,)}],
    )
    assert report["ok"] is True
    assert report["verified"] is True
    assert report["distinct_inputs"] >= 2
    assert report["distinct_outputs"] >= 2
    assert report["input_varying"] is True


def test_baseline_divergence_is_falsified_and_recorded() -> None:
    baseline = """
def scale(x: int) -> int:
    return x * 2
"""
    buggy_variant = """
def scale(x: int) -> int:
    return x * 3
"""
    report = synapse.run_verified_variant(
        {"name": "buggy", "code": buggy_variant},
        entry_func="scale",
        baseline_code=baseline,
        test_cases=[{"args": (2,)}, {"args": (5,)}],
    )
    assert report["verified"] is False
    assert report["falsified"] is True
    kinds = {item["kind"] for item in report["falsification_results"]}
    assert "baseline_divergence" in kinds
    assert "lab_property_violation" in kinds

    assert report["recorded_history_count"] >= 1
    history = synapse._get_falsification_history()
    assert len(history) == 1
    assert history[0]["falsified"] is True
    assert any(f["kind"] == "baseline_divergence" for f in history[0]["falsification_results"])


def test_expected_mismatch_and_runtime_error_are_falsified() -> None:
    wrong_src = """
def divide(a: int, b: int) -> float:
    return a / b
"""
    report = synapse.run_verified_variant(
        {"name": "err_var", "code": wrong_src},
        entry_func="divide",
        test_cases=[
            {"args": (10, 2), "expected": 99.0},
            {"args": (10, 0), "expected": 0.0},
        ],
    )
    assert report["verified"] is False
    assert report["falsified"] is True
    kinds = {item["kind"] for item in report["falsification_results"]}
    assert "expected_mismatch" in kinds
    assert "execution_error" in kinds
    assert "lab_property_violation" in kinds


def test_constant_output_echo_stub_is_falsified() -> None:
    echo_src = """
def always_same(x: int) -> int:
    return 42
"""
    report = synapse.run_verified_variant(
        {"name": "stub", "code": echo_src},
        entry_func="always_same",
        baseline_code=echo_src,
        test_cases=[{"args": (1,)}, {"args": (9,)}],
    )
    assert report["verified"] is False
    assert report["falsified"] is True
    kinds = {item["kind"] for item in report["falsification_results"]}
    assert "constant_output_echo" in kinds


def test_standalone_string_invocation_avoids_recursion() -> None:
    report = synapse.run_verified_variant(VERBOSE_SOURCE, entry_func="compute_weighted_score")
    assert report["ok"] is True
    assert report["verified"] is True
    assert report["distinct_inputs"] >= 2
    assert report["distinct_outputs"] >= 2


def test_secrets_are_redacted_from_report_and_history() -> None:
    fake_secret = "sk-test1234567890abcdef"
    src = f'''
def tag(label: str) -> str:
    api_key = "{fake_secret}"
    return f"{{label}}:{{len(api_key)}}"
'''
    report = synapse.run_verified_variant(
        {"name": "secret_var", "code": src},
        entry_func="tag",
        test_cases=[{"args": ("a",)}, {"args": ("b",)}],
    )
    assert fake_secret not in json.dumps(report)
    assert fake_secret not in json.dumps(synapse._get_falsification_history())


def test_unsafe_ast_variant_is_falsified() -> None:
    for bad in (
        "import os\ndef bad(x):\n    return os.getcwd()\n",
        "def bad(x):\n    return eval(x)\n",
    ):
        report = synapse.run_verified_variant({"name": "unsafe", "code": bad}, entry_func="bad")
        assert report["ok"] is False
        assert report["verified"] is False
        assert report["falsified"] is True
        assert any(f["kind"] == "unsafe_ast" for f in report["falsification_results"])
