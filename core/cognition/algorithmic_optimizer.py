"""Quadratic-to-linear algorithmic optimizer with bit-identity and speedup verification."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import statistics
import sys
import time
from typing import Any


def quadratic_membership_baseline(left: Sequence[Any], right: Sequence[Any]) -> list[Any]:
    """Return elements of `left` present in `right` via order-preserving O(n*m) scan."""
    return [item for item in left if item in right]


def linear_membership_optimized(left: Sequence[Any], right: Sequence[Any]) -> list[Any]:
    """Return elements of `left` present in `right` via order-preserving O(n+m) hash lookup.

    Falls back to split hashable/unhashable lookup when `right` or `left` contains
    unhashable elements so output remains bit-identical to the baseline scan.
    """
    try:
        right_set = set(right)
        return [item for item in left if item in right_set]
    except TypeError:
        hashable_right: set[Any] = set()
        unhashable_right: list[Any] = []
        for elem in right:
            try:
                hashable_right.add(elem)
            except TypeError:
                unhashable_right.append(elem)
        out: list[Any] = []
        for item in left:
            try:
                found = item in hashable_right
            except TypeError:
                found = False
            if not found and unhashable_right:
                found = item in unhashable_right
            if found:
                out.append(item)
        return out


def _bit_identical(a: Sequence[Any], b: Sequence[Any]) -> bool:
    if len(a) != len(b):
        return False
    return all(type(x) is type(y) and x == y for x, y in zip(a, b, strict=True))


def _verify_bit_identity(left: Sequence[Any], right: Sequence[Any]) -> tuple[bool, list[Any], list[Any]]:
    baseline_out = quadratic_membership_baseline(left, right)
    optimized_out = linear_membership_optimized(left, right)
    return _bit_identical(baseline_out, optimized_out), baseline_out, optimized_out


def _measure_ms(
    fn: Callable[[Sequence[Any], Sequence[Any]], list[Any]],
    left: Sequence[Any],
    right: Sequence[Any],
    repeats: int,
) -> tuple[float, list[Any]]:
    runs = max(1, int(repeats))
    samples: list[float] = []
    last_out: list[Any] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        last_out = fn(left, right)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return float(statistics.median(samples)), last_out


def _estimate_lookup_kb(right: Sequence[Any], *, use_set: bool) -> float:
    base_bytes = sys.getsizeof(right)
    if not use_set:
        return round(base_bytes / 1024.0, 4)
    try:
        extra_bytes = sys.getsizeof(set(right))
    except TypeError:
        extra_bytes = base_bytes * 2
    return round((base_bytes + extra_bytes) / 1024.0, 4)


def optimize_quadratic_membership(
    left: Sequence[Any],
    right: Sequence[Any],
    *,
    test_vectors: Sequence[tuple[Sequence[Any], Sequence[Any]]] | None = None,
    repeats: int = 3,
    min_speedup: float = 3.0,
) -> dict[str, Any]:
    """Benchmark O(n*m) vs O(n+m) membership and verify bit-identical outputs."""
    eff_repeats = max(1, int(repeats))
    eff_min_speedup = max(0.0, float(min_speedup))

    baseline_ms, baseline_out = _measure_ms(quadratic_membership_baseline, left, right, eff_repeats)
    optimized_ms, optimized_out = _measure_ms(linear_membership_optimized, left, right, eff_repeats)
    speedup = baseline_ms / max(optimized_ms, 1e-6)

    vectors_checked = 1
    vectors_passed = 1 if _bit_identical(baseline_out, optimized_out) else 0
    for vec in test_vectors or ():
        vl, vr = vec
        vectors_checked += 1
        matched, _, _ = _verify_bit_identity(vl, vr)
        if matched:
            vectors_passed += 1

    exact_match = vectors_passed == vectors_checked
    correctness = 1.0 if exact_match else round(vectors_passed / max(1, vectors_checked), 4)
    base_mem_kb = _estimate_lookup_kb(right, use_set=False)
    opt_mem_kb = _estimate_lookup_kb(right, use_set=True)
    rounded_speedup = round(speedup, 3)

    candidates = [
        {
            "id": "baseline_quadratic_membership",
            "correctness": 1.0,
            "latency_ms": round(baseline_ms, 4),
            "memory_kb": base_mem_kb,
            "token_cost": 10.0,
            "complexity": "O(n*m)",
            "speedup": 1.0,
        },
        {
            "id": "optimized_hash_membership",
            "correctness": correctness,
            "latency_ms": round(optimized_ms, 4),
            "memory_kb": opt_mem_kb,
            "token_cost": 12.0,
            "complexity": "O(n+m)",
            "speedup": rounded_speedup,
        },
    ]

    return {
        "ok": exact_match and speedup >= eff_min_speedup,
        "algorithm": "hash_set_membership",
        "baseline_complexity": "O(n*m)",
        "optimized_complexity": "O(n+m)",
        "baseline_ms": round(baseline_ms, 4),
        "optimized_ms": round(optimized_ms, 4),
        "speedup": rounded_speedup,
        "min_speedup": eff_min_speedup,
        "exact_match": exact_match,
        "vectors_checked": vectors_checked,
        "vectors_passed": vectors_passed,
        "output_len": len(optimized_out),
        "result": optimized_out,
        "candidates": candidates,
    }
