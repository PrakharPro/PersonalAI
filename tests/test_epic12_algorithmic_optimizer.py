"""Unit tests for quadratic-to-linear algorithmic optimizer (Epic 12.1b / Darwin L6)."""

from __future__ import annotations

from pathlib import Path

from core.cognition.algorithmic_optimizer import (
    linear_membership_optimized,
    optimize_quadratic_membership,
    quadratic_membership_baseline,
)
from core.cognition.pareto_evolver import evaluate_quadratic_membership_pareto
from core.rsi.athena.darwin_l6_alpha_evolve import run_darwin_l6_alpha_evolve

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_optimize_quadratic_membership_speedup_and_bit_identity() -> None:
    left = list(range(0, 1200))
    right = list(range(600, 1800))
    vecs = [
        (left, right),
        (list(range(0, 900, 2)), list(range(1, 900, 2))),
        ([], [1, 2, 3]),
        ([1, 2, 3], []),
        ([3, 1, 2, 3, 1], [1, 3]),
        (["alpha", "beta", "gamma", "alpha"], ["gamma", "alpha"]),
    ]
    report = optimize_quadratic_membership(left, right, test_vectors=vecs)
    assert report["ok"] is True
    assert report["exact_match"] is True
    assert report["speedup"] >= 3.0, f"expected >=3.0x speedup, got {report['speedup']}x"
    assert report["vectors_checked"] == len(vecs) + 1
    assert report["vectors_passed"] == len(vecs) + 1
    assert report["baseline_complexity"] == "O(n*m)"
    assert report["optimized_complexity"] == "O(n+m)"
    assert report["result"] == quadratic_membership_baseline(left, right)
    assert report["output_len"] == 600
    assert len(report["candidates"]) == 2


def test_linear_membership_handles_unhashable_and_type_identity() -> None:
    left = [{"a": 1}, [1, 2], "x", {"b": 2}, True, 1]
    right = [{"b": 2}, [1, 2], 1]
    expected = quadratic_membership_baseline(left, right)
    actual = linear_membership_optimized(left, right)
    assert actual == expected
    assert [type(x) for x in actual] == [type(x) for x in expected]

    # bool/int equality corner case in Python
    report = optimize_quadratic_membership(
        list(range(0, 800)),
        list(range(400, 1200)),
        test_vectors=[(left, right), ([1, 0], [True, False])],
    )
    assert report["exact_match"] is True


def test_pareto_evolver_hook_selects_optimized_candidate() -> None:
    left = list(range(0, 1200))
    right = list(range(600, 1800))
    res = evaluate_quadratic_membership_pareto(
        left,
        right,
        test_vectors=[(list(range(0, 400, 2)), list(range(1, 400, 2)))],
    )
    assert res["ok"] is True
    assert res["exact_match"] is True
    assert res["speedup"] >= 3.0
    assert "optimized_hash_membership" in res["frontier_ids"]


def test_darwin_l6_algorithmic_3x_speedup_passes() -> None:
    report = run_darwin_l6_alpha_evolve(PROJECT_ROOT)
    by_id = {c["id"]: c for c in report["challenges"]}
    assert by_id["l6_algorithmic_3x_speedup_discovery"]["passed"] is True, by_id["l6_algorithmic_3x_speedup_discovery"]
    assert by_id["l6_pareto_frontier_dominance"]["passed"] is True, by_id["l6_pareto_frontier_dominance"]


def test_modules_under_360_loc() -> None:
    for rel in ("core/cognition/algorithmic_optimizer.py", "core/cognition/pareto_evolver.py"):
        loc = len((PROJECT_ROOT / rel).read_text(encoding="utf-8").splitlines())
        assert loc <= 360, f"{rel} exceeds 360 LOC ({loc})"
