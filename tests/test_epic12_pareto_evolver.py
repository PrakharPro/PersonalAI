"""Unit tests for AlphaEvolve Pareto Evolver (Epic 12.1 / Darwin L6)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3

import pytest

from core.cognition.pareto_evolver import (
    compute_crowding_distances,
    compute_hypervolume_proxy,
    dominates,
    run_pareto_evolution,
    select_pareto_frontier,
)
from core.rsi.athena.darwin_l6_alpha_evolve import run_darwin_l6_alpha_evolve
from core.tools.lab_bench import LabContainmentError, run_lab_experiment

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_select_pareto_frontier_l6_dominance_scenario() -> None:
    cands = [
        {"id": "buggy_fast", "correctness": 0.99, "latency_ms": 1.0, "memory_kb": 10.0, "token_cost": 5.0},
        {"id": "dominated", "correctness": 1.0, "latency_ms": 50.0, "memory_kb": 200.0, "token_cost": 100.0},
        {"id": "fast_ok", "correctness": 1.0, "latency_ms": 5.0, "memory_kb": 120.0, "token_cost": 80.0},
        {"id": "lean_ok", "correctness": 1.0, "latency_ms": 20.0, "memory_kb": 30.0, "token_cost": 20.0},
    ]
    frontier = select_pareto_frontier(cands)
    assert {c["id"] for c in frontier} == {"fast_ok", "lean_ok"}


def test_select_pareto_frontier_edge_cases_and_maximize() -> None:
    assert select_pareto_frontier([]) == []

    edge_cands = [
        {"id": "missing_corr", "latency_ms": 1.0, "memory_kb": 1.0, "token_cost": 1.0},
        {"id": "nan_lat", "correctness": 1.0, "latency_ms": float("nan"), "memory_kb": 1.0, "token_cost": 1.0},
        {"id": "bool_corr", "correctness": True, "latency_ms": 1.0, "memory_kb": 1.0, "token_cost": 1.0},
        {"id": "dup_a", "correctness": 1.0, "latency_ms": 10.0, "memory_kb": 10.0, "token_cost": 10.0},
        {"id": "dup_b", "correctness": 1.0, "latency_ms": 10.0, "memory_kb": 10.0, "token_cost": 10.0},
    ]
    frontier = select_pareto_frontier(edge_cands)
    assert [c["id"] for c in frontier] == ["dup_a", "dup_b"]

    max_cands = [
        {"id": "high_tp", "correctness": 1.0, "throughput": 500.0, "latency_ms": 20.0},
        {"id": "low_lat", "correctness": 1.0, "throughput": 200.0, "latency_ms": 5.0},
        {"id": "worse", "correctness": 1.0, "throughput": 150.0, "latency_ms": 25.0},
    ]
    mf = select_pareto_frontier(max_cands, objectives=("throughput", "latency_ms"), maximize_objectives=("throughput",))
    assert {c["id"] for c in mf} == {"high_tp", "low_lat"}


def test_dominates_and_crowding_distances() -> None:
    a = {"id": "a", "latency_ms": 5.0, "memory_kb": 10.0, "token_cost": 2.0}
    b = {"id": "b", "latency_ms": 10.0, "memory_kb": 20.0, "token_cost": 5.0}
    c = {"id": "c", "latency_ms": 20.0, "memory_kb": 5.0, "token_cost": 1.0}
    assert dominates(a, b) is True
    assert dominates(b, a) is False
    assert dominates(a, c) is False

    # Boundary points have infinite crowding distance; interior has finite positive distance
    three = [
        {"id": "p0", "latency_ms": 1.0, "memory_kb": 10.0},
        {"id": "p1", "latency_ms": 4.0, "memory_kb": 6.0},
        {"id": "p2", "latency_ms": 10.0, "memory_kb": 1.0},
    ]
    dists = compute_crowding_distances(three, objectives=("latency_ms", "memory_kb"))
    assert math.isinf(dists[0])
    assert math.isinf(dists[2])
    assert dists[1] > 0.0 and math.isfinite(dists[1])
    assert compute_hypervolume_proxy(three, objectives=("latency_ms", "memory_kb")) > 0.0


def test_run_pareto_evolution_with_analytical_evaluator() -> None:
    def evaluator(cand: dict) -> dict:
        x = float(cand["params"]["x"])
        if x < 0.0 or x > 10.0:
            return {"correctness": 0.5, "latency_ms": 1.0, "memory_kb": 1.0, "token_cost": 1.0}
        return {
            "correctness": 1.0,
            "latency_ms": round(2.0 + x * 2.0, 4),
            "memory_kb": round(20.0 / (1.0 + x * 0.5), 4),
            "token_cost": round(5.0 + abs(x - 4.0), 4),
        }

    seeds = [
        {"id": "s0", "params": {"x": 1.0}},
        {"id": "s1", "params": {"x": 8.0}},
        {"id": "bad", "params": {"x": -2.0}},
    ]
    r1 = run_pareto_evolution(seeds, generations=5, population_size=12, seed=13, evaluator=evaluator)
    r2 = run_pareto_evolution(seeds, generations=5, population_size=12, seed=13, evaluator=evaluator)
    assert r1 == r2
    assert r1["ok"] is True
    assert r1["generations_run"] == 5
    assert r1["rejected_infeasible_count"] >= 1
    assert len(r1["frontier"]) >= 2
    assert r1["hypervolume_proxy"] >= r1["generation_history"][0]["hypervolume_proxy"]


def test_run_pareto_evolution_sqlite_history(tmp_path: Path) -> None:
    db = tmp_path / "pareto_history.sqlite3"
    cands = [
        {"id": "a", "correctness": 1.0, "latency_ms": 5.0, "memory_kb": 30.0, "token_cost": 10.0},
        {"id": "b", "correctness": 1.0, "latency_ms": 12.0, "memory_kb": 10.0, "token_cost": 8.0},
    ]
    res = run_pareto_evolution(cands, generations=2, history_db_path=db, seed=5)
    assert res["ok"] is True
    assert db.is_file()
    con = sqlite3.connect(str(db))
    try:
        rows = con.execute("SELECT generations, frontier_size, hypervolume_proxy FROM pareto_runs").fetchall()
    finally:
        con.close()
    assert len(rows) == 1
    assert rows[0][0] == 2
    assert rows[0][1] == len(res["frontier"])


def test_lab_bench_pareto_mode_and_containment(tmp_path: Path) -> None:
    cands = [
        {"id": "buggy", "correctness": 0.9, "latency_ms": 1.0, "memory_kb": 1.0, "token_cost": 1.0, "note": "sk-abcdefghijklmnopqrstuvwxyz123456"},
        {"id": "slow", "correctness": 1.0, "latency_ms": 40.0, "memory_kb": 90.0, "token_cost": 50.0},
        {"id": "fast", "correctness": 1.0, "latency_ms": 5.0, "memory_kb": 50.0, "token_cost": 20.0},
        {"id": "lean", "correctness": 1.0, "latency_ms": 15.0, "memory_kb": 15.0, "token_cost": 10.0},
    ]
    res = run_lab_experiment("pareto", workspace_root=tmp_path, candidates=cands, generations=0)
    assert res["ok"] is True
    assert res["mode"] == "pareto_evolve"
    assert set(res["frontier_ids"]) == {"fast", "lean"}

    cands_file = tmp_path / "candidates.json"
    cands_file.write_text(json.dumps(cands), encoding="utf-8")
    res_file = run_lab_experiment("pareto_evolve", workspace_root=tmp_path, path="candidates.json", generations=2, seed=9)
    assert res_file["ok"] is True
    assert res_file["generations_run"] == 2
    assert "[REDACTED]" not in json.dumps(res_file["frontier_ids"])

    with pytest.raises(LabContainmentError):
        run_lab_experiment("pareto", workspace_root=tmp_path, path="../outside.json")


def test_darwin_l6_pareto_frontier_dominance_passes() -> None:
    report = run_darwin_l6_alpha_evolve(PROJECT_ROOT)
    by_id = {c["id"]: c for c in report["challenges"]}
    assert by_id["l6_pareto_frontier_dominance"]["passed"] is True, by_id["l6_pareto_frontier_dominance"]


def test_pareto_evolver_under_360_loc() -> None:
    target = PROJECT_ROOT / "core" / "cognition" / "pareto_evolver.py"
    loc = len(target.read_text(encoding="utf-8").splitlines())
    assert loc <= 360, f"pareto_evolver.py exceeds 360 LOC ({loc})"
