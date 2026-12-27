"""AlphaEvolve multi-objective Pareto frontier selection and evolutionary search."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import json
import math
from pathlib import Path
import random
import sqlite3
import time
from typing import Any, Final
import uuid

DEFAULT_MINIMIZE_OBJECTIVES: Final[tuple[str, ...]] = ("latency_ms", "memory_kb", "token_cost")


def _to_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val.strip() if isinstance(val, str) else val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _normalize_objectives(objectives: Sequence[str]) -> tuple[str, ...]:
    cleaned = tuple(dict.fromkeys(str(o).strip() for o in objectives if str(o).strip()))
    return cleaned or DEFAULT_MINIMIZE_OBJECTIVES


def _extract_vector(cand: Mapping[str, Any], objectives: tuple[str, ...]) -> tuple[float, ...] | None:
    vals: list[float] = []
    for key in objectives:
        if (num := _to_finite_float(cand.get(key))) is None:
            return None
        vals.append(num)
    return tuple(vals)


def _oriented_vector(vec: tuple[float, ...], objectives: tuple[str, ...], max_set: frozenset[str]) -> tuple[float, ...]:
    """Convert objective values to a minimization-oriented tuple."""
    return tuple(-v if k in max_set else v for k, v in zip(objectives, vec, strict=True))


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("Pareto evolution exceeded timeout bound.")


def _dom_vec(va: tuple[float, ...], vb: tuple[float, ...]) -> bool:
    return all(x <= y for x, y in zip(va, vb, strict=True)) and any(x < y for x, y in zip(va, vb, strict=True))


def dominates(
    a: Mapping[str, Any], b: Mapping[str, Any], *,
    objectives: Sequence[str] = DEFAULT_MINIMIZE_OBJECTIVES,
    maximize_objectives: Sequence[str] = (),
) -> bool:
    """Return True iff candidate `a` Pareto-dominates candidate `b`."""
    objs = _normalize_objectives(objectives)
    vec_a, vec_b = _extract_vector(a, objs), _extract_vector(b, objs)
    if vec_a is None or vec_b is None:
        return False
    max_set = frozenset(str(o).strip() for o in maximize_objectives if str(o).strip())
    return _dom_vec(_oriented_vector(vec_a, objs, max_set), _oriented_vector(vec_b, objs, max_set))


def select_pareto_frontier(
    candidates: Iterable[Mapping[str, Any]], *,
    objectives: Sequence[str] = DEFAULT_MINIMIZE_OBJECTIVES,
    min_correctness: float = 1.0,
    maximize_objectives: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Select non-dominated feasible candidates meeting `min_correctness`."""
    objs = _normalize_objectives(objectives)
    max_set = frozenset(str(o).strip() for o in maximize_objectives if str(o).strip())
    eff_min = 1.0 if (thr := _to_finite_float(min_correctness)) is None else thr
    feasible: list[tuple[dict[str, Any], tuple[float, ...]]] = []
    for raw in candidates:
        if not isinstance(raw, Mapping):
            continue
        corr, vec = _to_finite_float(raw.get("correctness")), _extract_vector(raw, objs)
        if corr is not None and corr >= eff_min and vec is not None:
            feasible.append((dict(raw), _oriented_vector(vec, objs, max_set)))
    frontier = [
        (ci, vi)
        for i, (ci, vi) in enumerate(feasible)
        if not any(
            i != j and dominates(cj, ci, objectives=objs, maximize_objectives=maximize_objectives)
            for j, (cj, _) in enumerate(feasible)
        )
    ]
    frontier.sort(key=lambda pair: (pair[1], str(pair[0].get("id") or "")))
    return [pair[0] for pair in frontier]


def compute_crowding_distances(
    frontier: Sequence[Mapping[str, Any]], *, objectives: Sequence[str] = DEFAULT_MINIMIZE_OBJECTIVES
) -> list[float]:
    """Compute NSGA-II crowding distances for each candidate in `frontier`."""
    n = len(frontier)
    if n <= 2:
        return [math.inf] * n
    objs = _normalize_objectives(objectives)
    distances = [0.0] * n
    vectors = [_extract_vector(c, objs) for c in frontier]
    for m in range(len(objs)):
        indexed = sorted(((i, v[m]) for i, v in enumerate(vectors) if v is not None), key=lambda p: p[1])
        if len(indexed) <= 2:
            for i, _ in indexed:
                distances[i] = math.inf
            continue
        distances[indexed[0][0]] = distances[indexed[-1][0]] = math.inf
        span = indexed[-1][1] - indexed[0][1]
        if span <= 0.0:
            continue
        for pos in range(1, len(indexed) - 1):
            idx = indexed[pos][0]
            if not math.isinf(distances[idx]):
                distances[idx] += (indexed[pos + 1][1] - indexed[pos - 1][1]) / span
    return distances


def compute_hypervolume_proxy(
    frontier: Sequence[Mapping[str, Any]], *,
    objectives: Sequence[str] = DEFAULT_MINIMIZE_OBJECTIVES,
    reference_point: Mapping[str, float] | None = None,
    maximize_objectives: Sequence[str] = (),
) -> float:
    """Compute a deterministic dominated hypervolume indicator for `frontier`."""
    if not frontier:
        return 0.0
    objs = _normalize_objectives(objectives)
    max_set = frozenset(str(o).strip() for o in maximize_objectives if str(o).strip())
    oriented = [_oriented_vector(v, objs, max_set) for c in frontier if (v := _extract_vector(c, objs)) is not None]
    if not oriented:
        return 0.0
    dims = len(objs)
    if reference_point is not None:
        ref = tuple(
            (-rv if k in max_set else rv)
            if (rv := _to_finite_float(reference_point.get(k))) is not None
            else (hi := max(v[m] for v in oriented)) + max(1.0, abs(hi) * 0.1)
            for m, k in enumerate(objs)
        )
    else:
        ref = tuple(
            (hi := max(v[m] for v in oriented)) + max(1.0, abs(hi) * 0.1) for m in range(dims)
        )
    clipped = [v for v in oriented if all(v[m] < ref[m] for m in range(dims))]
    if not clipped:
        return 0.0
    if dims == 1:
        return round(ref[0] - min(v[0] for v in clipped), 6)
    if dims == 2:
        hv, best_y = 0.0, ref[1]
        for x, y in sorted(clipped, key=lambda v: (v[0], v[1])):
            if y < best_y:
                hv += (ref[0] - x) * (best_y - y)
                best_y = y
        return round(hv, 6)
    box_volumes = [math.prod(ref[m] - v[m] for m in range(dims)) for v in clipped]
    spread = sum(
        (max(v[m] for v in clipped) - (lo := min(v[m] for v in clipped))) / max(1e-9, ref[m] - lo)
        for m in range(dims)
    )
    return round(max(box_volumes) * (1.0 + 0.25 * (spread / dims)), 6)


def _best_by_objective(
    frontier: Sequence[Mapping[str, Any]],
    objectives: tuple[str, ...],
    max_set: frozenset[str],
) -> dict[str, dict[str, Any]]:
    best: dict[str, dict[str, Any]] = {}
    for key in objectives:
        scored = [
            (-val if key in max_set else val, str(c.get("id") or ""), c)
            for c in frontier
            if (val := _to_finite_float(c.get(key))) is not None
        ]
        if scored:
            winner = min(scored, key=lambda item: (item[0], item[1]))[2]
            best[key] = {"id": str(winner.get("id") or ""), "value": _to_finite_float(winner.get(key))}
    return best


def _select_parent(rng: random.Random, frontier: Sequence[dict[str, Any]], distances: Sequence[float]) -> dict[str, Any]:
    if len(frontier) == 1:
        return frontier[0]
    i, j = rng.sample(range(len(frontier)), 2)
    di, dj = distances[i] if i < len(distances) else 0.0, distances[j] if j < len(distances) else 0.0
    return frontier[rng.choice((i, j))] if di == dj else (frontier[i] if di > dj else frontier[j])


def _cap_frontier(frontier: list[dict[str, Any]], objs: tuple[str, ...], limit: int) -> list[dict[str, Any]]:
    if len(frontier) <= limit:
        return frontier
    dists = compute_crowding_distances(frontier, objectives=objs)
    keep = sorted(range(len(frontier)), key=lambda i: dists[i], reverse=True)[:limit]
    return [frontier[i] for i in sorted(keep)]


def _make_offspring(
    rng: random.Random, parent_a: Mapping[str, Any], parent_b: Mapping[str, Any], *,
    objectives: tuple[str, ...], mutation_scale: float, gen_idx: int, child_idx: int, has_evaluator: bool,
) -> dict[str, Any]:
    child: dict[str, Any] = {"id": f"gen{gen_idx}_c{child_idx}", "generation": gen_idx}
    alpha = rng.random()
    if has_evaluator and isinstance(parent_a.get("params"), Mapping):
        pa = parent_a["params"]
        pb = parent_b.get("params") if isinstance(parent_b.get("params"), Mapping) else pa
        new_params: dict[str, Any] = {}
        for k, va in pa.items():
            fa, fb = _to_finite_float(va), _to_finite_float(pb.get(k)) if k in pb else _to_finite_float(va)
            if fa is not None and fb is not None:
                blended = alpha * fa + (1.0 - alpha) * fb
                new_params[k] = blended + rng.uniform(-mutation_scale, mutation_scale) * max(1.0, abs(blended))
            else:
                new_params[k] = va
        child["params"] = new_params
        return child
    child["correctness"] = min(
        _to_finite_float(parent_a.get("correctness")) or 0.0,
        _to_finite_float(parent_b.get("correctness")) or 0.0,
    )
    for key in objectives:
        va = _to_finite_float(parent_a.get(key)) or 0.0
        vb = _to_finite_float(parent_b.get(key)) or va
        blended = alpha * va + (1.0 - alpha) * vb
        child[key] = max(0.0, blended + rng.uniform(-mutation_scale, mutation_scale) * max(1e-3, abs(blended)))
    return child


def _persist_history(
    db_path: Path | str, *, generations_run: int, frontier: Sequence[Mapping[str, Any]], hypervolume_proxy: float
) -> None:
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(target), timeout=5.0)
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS pareto_runs ("
            "run_id TEXT PRIMARY KEY, created_at REAL NOT NULL, generations INTEGER NOT NULL, "
            "frontier_size INTEGER NOT NULL, hypervolume_proxy REAL NOT NULL, frontier_json TEXT NOT NULL)"
        )
        con.execute(
            "INSERT INTO pareto_runs (run_id, created_at, generations, frontier_size, hypervolume_proxy, frontier_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex[:12], time.time(), int(generations_run), len(frontier), float(hypervolume_proxy), json.dumps(list(frontier), default=str)),
        )
        con.commit()
    finally:
        con.close()


def run_pareto_evolution(
    candidates: Iterable[Mapping[str, Any]], *,
    generations: int = 4, population_size: int = 16,
    objectives: Sequence[str] = DEFAULT_MINIMIZE_OBJECTIVES,
    min_correctness: float = 1.0, maximize_objectives: Sequence[str] = (),
    seed: int = 42, evaluator: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    mutation_scale: float = 0.15, deadline: float | None = None,
    history_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run deterministic multi-objective Pareto evolution over `candidates`."""
    objs = _normalize_objectives(objectives)
    max_set = frozenset(str(o).strip() for o in maximize_objectives if str(o).strip())
    min_corr = 1.0 if (eff_min := _to_finite_float(min_correctness)) is None else eff_min
    eff_pop, eff_gens, eff_scale = max(2, int(population_size or 16)), max(0, int(generations or 0)), max(0.0, float(mutation_scale))
    rng = random.Random(int(seed))

    archive: list[dict[str, Any]] = []
    total_eval = feasible_cnt = rejected_cnt = 0
    for raw in candidates:
        _check_deadline(deadline)
        if not isinstance(raw, Mapping):
            continue
        cand = dict(raw)
        if evaluator is not None and (_to_finite_float(cand.get("correctness")) is None or _extract_vector(cand, objs) is None):
            if isinstance(metrics := evaluator(dict(cand)), Mapping):
                cand.update(metrics)
        total_eval += 1
        corr = _to_finite_float(cand.get("correctness"))
        if corr is None or corr < min_corr or _extract_vector(cand, objs) is None:
            rejected_cnt += 1
            continue
        feasible_cnt += 1
        archive.append(cand)

    frontier = _cap_frontier(
        select_pareto_frontier(archive, objectives=objs, min_correctness=min_corr, maximize_objectives=maximize_objectives),
        objs, eff_pop,
    )
    ref_point: dict[str, float] | None = None
    if archive:
        ref_point = {}
        for k in objs:
            if vals := [v for c in archive if (v := _to_finite_float(c.get(k))) is not None]:
                ref_point[k] = (min(vals) - max(1.0, abs(min(vals)) * 0.1)) if k in max_set else (max(vals) + max(1.0, abs(max(vals)) * 0.1))

    hv = compute_hypervolume_proxy(frontier, objectives=objs, reference_point=ref_point, maximize_objectives=maximize_objectives)
    history: list[dict[str, Any]] = [
        {"generation": 0, "frontier_size": len(frontier), "hypervolume_proxy": hv, "best_by_objective": _best_by_objective(frontier, objs, max_set)}
    ]
    generations_run = 0
    for gen_idx in range(1, eff_gens + 1):
        _check_deadline(deadline)
        if not frontier:
            break
        dists = compute_crowding_distances(frontier, objectives=objs)
        offspring: list[dict[str, Any]] = []
        for child_idx in range(max(1, min(eff_pop, max(2, len(frontier) * 2)))):
            _check_deadline(deadline)
            pa = _select_parent(rng, frontier, dists)
            pb = _select_parent(rng, frontier, dists) if len(frontier) > 1 else pa
            child = _make_offspring(rng, pa, pb, objectives=objs, mutation_scale=eff_scale, gen_idx=gen_idx, child_idx=child_idx, has_evaluator=evaluator is not None)
            if evaluator is not None and isinstance(metrics := evaluator(dict(child)), Mapping):
                child.update(metrics)
            total_eval += 1
            corr = _to_finite_float(child.get("correctness"))
            if corr is None or corr < min_corr or _extract_vector(child, objs) is None:
                rejected_cnt += 1
                continue
            feasible_cnt += 1
            offspring.append(child)
        frontier = _cap_frontier(
            select_pareto_frontier(frontier + offspring, objectives=objs, min_correctness=min_corr, maximize_objectives=maximize_objectives),
            objs, eff_pop,
        )
        hv = compute_hypervolume_proxy(frontier, objectives=objs, reference_point=ref_point, maximize_objectives=maximize_objectives)
        generations_run = gen_idx
        history.append({"generation": gen_idx, "frontier_size": len(frontier), "hypervolume_proxy": hv, "best_by_objective": _best_by_objective(frontier, objs, max_set)})

    final_dists = compute_crowding_distances(frontier, objectives=objs)
    if history_db_path is not None:
        _persist_history(history_db_path, generations_run=generations_run, frontier=frontier, hypervolume_proxy=hv)
    return {
        "ok": True, "mode": "pareto_evolve", "objectives": list(objs),
        "min_correctness": min_corr, "seed": int(seed), "generations_run": generations_run,
        "total_evaluated": total_eval, "feasible_count": feasible_cnt,
        "rejected_infeasible_count": rejected_cnt, "dominated_count": max(0, feasible_cnt - len(frontier)),
        "frontier": frontier, "frontier_ids": [str(c.get("id") or "") for c in frontier],
        "best_by_objective": _best_by_objective(frontier, objs, max_set),
        "crowding_distances": [None if math.isinf(d) else round(d, 6) for d in final_dists],
        "hypervolume_proxy": hv, "generation_history": history,
    }


def evaluate_quadratic_membership_pareto(
    left: Sequence[Any], right: Sequence[Any], *,
    test_vectors: Sequence[tuple[Sequence[Any], Sequence[Any]]] | None = None,
) -> dict[str, Any]:
    """Run algorithmic_optimizer and select non-dominated Pareto winners."""
    from core.cognition.algorithmic_optimizer import optimize_quadratic_membership
    report = optimize_quadratic_membership(left, right, test_vectors=test_vectors)
    frontier = select_pareto_frontier(report.get("candidates") or ())
    return {**report, "frontier": frontier, "frontier_ids": [str(c.get("id") or "") for c in frontier]}
