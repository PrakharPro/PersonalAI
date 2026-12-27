"""Read-only Mind (BeliefGraph) and CodeGraph blast-radius REST API routes."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core.belief_graph import BeliefGraph
from core.cognition.counterfactual_simulator import simulate_edit_impact
from core.cognition.epistemic_calibrator import EpistemicCalibrator
from core.cognition.mcts_search import get_mcts_telemetry_snapshot, run_adaptive_mcts
from core.cognition.pareto_evolver import (
    DEFAULT_MINIMIZE_OBJECTIVES,
    compute_crowding_distances,
    compute_hypervolume_proxy,
    evaluate_quadratic_membership_pareto,
    run_pareto_evolution,
)
from core.rsi.config import is_forbidden_secret_path, sanitize_rsi_text
from core.tools.code_graph import CodeGraphIndex

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_CACHE_MAX, _CACHE_TTL_S, _STALE_REFRESH_S = 128, 60.0, 120.0
_MAX_PROPOSED_SOURCE_BYTES = 512 * 1024
_VALID_MCTS_GEARS = frozenset({"reflex", "parallel_live", "uct_background"})
_VALID_MCTS_MODES = frozenset({"live", "background"})


def _default_to_jsonable(obj: Any) -> Any:
    return obj


def _default_resolve_repo_root(wctx: Any) -> Path:
    repo_root = getattr(wctx, "repo_root", None)
    if repo_root is not None:
        return Path(repo_root).resolve(strict=False)
    orch_root = getattr(getattr(wctx, "rsi_orchestrator", None), "repo_root", None)
    if orch_root is not None:
        return Path(orch_root).resolve(strict=False)
    return Path(__file__).resolve().parent.parent.resolve(strict=False)


def _parse_bool(raw: str | None, *, default: bool) -> bool:
    val = str(raw).strip().lower() if raw is not None else ""
    return True if val in ("1", "true", "yes", "on") else (False if val in ("0", "false", "no", "off") else default)


def _parse_int(raw: str | None, *, default: int, low: int, high: int, name: str) -> tuple[int | None, str | None]:
    if raw is None or not str(raw).strip():
        return default, None
    try:
        val = int(str(raw).strip())
    except ValueError:
        return None, f"Invalid {name} parameter"
    return max(low, min(high, val)), None


def _parse_float(raw: str | None, *, low: float, high: float, name: str) -> tuple[float | None, str | None]:
    if raw is None or not str(raw).strip():
        return None, None
    try:
        val = float(str(raw).strip())
    except ValueError:
        return None, f"Invalid {name} parameter"
    if not math.isfinite(val) or val < low or val > high:
        return None, f"{name} must be between {low} and {high}"
    return val, None


def _sanitize_blast_target(repo_root: Path, raw_target: str) -> tuple[str | None, str | None]:
    raw = str(raw_target or "")
    if not raw.strip():
        return None, "target query parameter is required"
    if len(raw) > 300:
        return None, "target parameter is too long"
    if any(ord(ch) < 32 for ch in raw):
        return None, "Invalid control character in target"
    cleaned = raw.strip()
    if "%2e%2e" in cleaned.lower():
        return None, "Path traversal is not allowed"
    if cleaned.startswith(("/", "\\", "~")) or _DRIVE_RE.match(cleaned) or Path(cleaned).is_absolute():
        return None, "Absolute or home-relative paths are not allowed"
    norm = cleaned.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if ".." in parts:
        return None, "Path traversal is not allowed"
    if parts and parts[0].lower() == ".git":
        return None, "Access to .git is forbidden"
    if is_forbidden_secret_path(norm):
        return None, "Access to sensitive path is forbidden"
    root_res = repo_root.resolve(strict=False)
    if ("/" in norm) or norm.lower().endswith(".py") or (root_res / norm).exists():
        try:
            rel_posix = (root_res / norm).resolve(strict=False).relative_to(root_res).as_posix()
        except ValueError:
            return None, "Target escapes repository root"
        if not rel_posix or rel_posix == "." or rel_posix.lower() == ".git" or rel_posix.lower().startswith(".git/"):
            return None, "Invalid target path"
        if is_forbidden_secret_path(rel_posix):
            return None, "Access to sensitive path is forbidden"
        return rel_posix, None
    if ".." in norm or not _SYMBOL_RE.match(norm):
        return None, "Invalid symbol or path target"
    return norm, None


def _resolve_belief_graph(wctx: Any, repo_root: Path) -> BeliefGraph | None:
    for owner in (wctx, getattr(wctx, "state", None), getattr(wctx, "celestia_reasoner", None)):
        if owner is not None and (cand := getattr(owner, "belief_graph", None)) is not None:
            return cand
    planner = getattr(wctx, "goal_planner", None)
    if planner is not None and (cand := getattr(planner, "_belief_graph", None)) is not None:
        return cand
    cfg = getattr(wctx, "config", None)
    raw_db = cfg.get("belief_db_path") if isinstance(cfg, Mapping) else None
    db_path = Path(str(raw_db)) if raw_db else (repo_root / "data" / "belief_graph.sqlite3")
    return BeliefGraph(db_path=db_path) if db_path.is_file() else None


def _resolve_epistemic_calibrator(wctx: Any, repo_root: Path) -> tuple[EpistemicCalibrator, str]:
    owners = (
        wctx,
        getattr(wctx, "state", None),
        getattr(wctx, "celestia_reasoner", None),
        getattr(wctx, "router_intel", None),
    )
    for owner in owners:
        if owner is None:
            continue
        for attr in ("epistemic_calibrator", "_calibrator"):
            cand = getattr(owner, attr, None)
            if cand is not None and callable(getattr(cand, "summary", None)) and callable(getattr(cand, "domain_stats", None)):
                return cand, "calibrator"
    esc = getattr(wctx, "compute_escalator", None)
    if esc is not None:
        for attr in ("_calibrator", "calibrator"):
            cand = getattr(esc, attr, None)
            if cand is not None and callable(getattr(cand, "summary", None)) and callable(getattr(cand, "domain_stats", None)):
                return cand, "calibrator"
    cal = EpistemicCalibrator()
    bg = _resolve_belief_graph(wctx, repo_root)
    hydrated = 0
    if bg is not None:
        for h in bg.rank_hypotheses(include_disproven=True, limit=100):
            if h.status in ("supported", "disproven"):
                cal.record_outcome(h.topic or "general", h.confidence, 1.0 if h.status == "supported" else 0.0)
                hydrated += 1
    return cal, ("belief_graph" if hydrated > 0 else "empty")


def _query_epistemic_calibration(
    wctx: Any, repo_root: Path, *, domain: str, raw_confidence: float | None
) -> dict[str, Any]:
    cal, source = _resolve_epistemic_calibrator(wctx, repo_root)
    payload: dict[str, Any] = {"ok": True, "source": source, **cal.summary()}
    clean_domain = " ".join(domain.split()).strip().lower()
    if clean_domain:
        payload["domain"] = clean_domain
        payload["domain_stats"] = cal.domain_stats(clean_domain)
        if raw_confidence is not None:
            payload["raw_confidence"] = raw_confidence
            payload["calibrated_confidence"] = cal.calibrate(clean_domain, raw_confidence)
    return payload


def _redact_mcts_value(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_rsi_text(obj, max_len=256, single_line=True)
    if isinstance(obj, dict):
        return {str(k): _redact_mcts_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_redact_mcts_value(v) for v in obj]
    return obj


def _build_cognition_scorer(
    wctx: Any,
    repo_root: Path,
    *,
    target: str,
) -> tuple[Callable[[Any], float], EpistemicCalibrator, BeliefGraph | None, str]:
    cal, cal_source = _resolve_epistemic_calibrator(wctx, repo_root)
    bg = _resolve_belief_graph(wctx, repo_root)
    belief_scores: dict[str, float] = {}
    if bg is not None:
        for h in bg.rank_hypotheses(include_disproven=True, limit=64):
            eff = 0.05 if h.status == "disproven" else max(0.0, min(1.0, float(h.confidence)))
            for raw_key in (h.topic, h.title, h.id):
                k = str(raw_key or "").strip().lower()
                if k and (k not in belief_scores or eff > belief_scores[k]):
                    belief_scores[k] = eff
    scoring_source = "belief_graph+epistemic_calibrator" if (bg is not None and belief_scores) else f"epistemic_calibrator:{cal_source}"
    clean_target = target.strip().lower()

    def _score(cand: Any) -> float:
        key = str(cand or "").strip().lower()
        if clean_target and key == clean_target:
            base = 1.0
        elif key in belief_scores:
            base = belief_scores[key]
        else:
            stats = cal.domain_stats(key or "general")
            if int(stats.get("samples") or 0) > 0:
                base = max(0.0, min(1.0, float(stats["empirical_accuracy"]) * (1.0 - 0.5 * float(stats["brier_score"]))))
            else:
                base = 0.25 if clean_target else 0.5
        return float(cal.calibrate(key or "general", base))

    return _score, cal, bg, scoring_source


def _query_mcts_search(
    wctx: Any,
    repo_root: Path,
    *,
    limit: int,
    probe: bool,
    mode: str,
    gear: str,
    calibrated_confidence: float,
    max_nodes: int | None,
    candidates: list[str],
    target: str,
) -> dict[str, Any]:
    probe_result: dict[str, Any] | None = None
    scoring_source = ""
    if probe:
        clean_target = target.strip()
        score_fn, cal, bg, scoring_source = _build_cognition_scorer(wctx, repo_root, target=clean_target)
        desired = (max_nodes or 10) if mode == "background" else 4
        if candidates:
            pool = candidates[:12]
        else:
            pool = []
            if bg is not None:
                seen_topics: set[str] = set()
                for h in bg.rank_hypotheses(include_disproven=False, limit=12):
                    tok = sanitize_rsi_text(h.topic or h.title or h.id, max_len=64, single_line=True)
                    if tok and tok not in seen_topics:
                        seen_topics.add(tok)
                        pool.append(tok)
            defaults = [f"n{i}" for i in range(desired)] if mode == "background" else ["c0", "c1", "c2", "c3"]
            for d in defaults:
                if len(pool) >= desired:
                    break
                if d not in pool:
                    pool.append(d)
        probe_domain = clean_target or (pool[0] if pool else "general")
        effective_conf = cal.calibrate(probe_domain, calibrated_confidence)
        raw_probe = run_adaptive_mcts(
            pool,
            score_fn=score_fn,
            calibrated_confidence=effective_conf,
            mode=mode,
            max_nodes=max_nodes,
            gear=gear or None,
        )
        probe_result = _redact_mcts_value(raw_probe)
    snap = get_mcts_telemetry_snapshot()
    runs = list(snap.get("recent_runs") or [])
    if gear and not probe:
        runs = [r for r in runs if str(r.get("gear") or "") == gear]
    runs = [_redact_mcts_value(r) for r in runs[-limit:]]
    avg_elapsed = round(sum(float(r.get("elapsed_ms") or 0.0) for r in runs) / len(runs), 3) if runs else 0.0
    mean_score = round(sum(float(r.get("best_score") or 0.0) for r in runs) / len(runs), 4) if runs else 0.0
    payload: dict[str, Any] = {
        "ok": True,
        "source": "mcts_probe" if probe else "mcts_telemetry",
        "gear_filter": gear,
        "total_runs": int(snap.get("total_runs") or 0),
        "gear_counts": dict(snap.get("gear_counts") or {"reflex": 0, "parallel_live": 0, "uct_background": 0}),
        "total_branches_evaluated": int(snap.get("total_branches_evaluated") or 0),
        "total_nodes_expanded": int(snap.get("total_nodes_expanded") or 0),
        "average_elapsed_ms": avg_elapsed,
        "mean_best_score": mean_score,
        "recent_runs": runs,
    }
    if probe_result is not None:
        payload["scoring_source"] = scoring_source
        payload["probe_result"] = probe_result
    return payload


def _resolve_pareto_db_path(wctx: Any, repo_root: Path) -> Path:
    cfg = getattr(wctx, "config", None)
    raw_db = cfg.get("pareto_db_path") if isinstance(cfg, Mapping) else None
    return Path(str(raw_db)) if raw_db else (repo_root / "data" / "pareto_history.sqlite3")


def _load_pareto_runs(db_path: Path, limit: int) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=3.0)) as conn:
            rows = conn.execute(
                "SELECT run_id, created_at, generations, frontier_size, hypervolume_proxy, frontier_json "
                "FROM pareto_runs ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
    except sqlite3.Error:
        return []
    runs: list[dict[str, Any]] = []
    for run_id, created_at, generations, frontier_size, hv, frontier_json in rows:
        try:
            raw_frontier = json.loads(frontier_json) if frontier_json else []
        except (TypeError, ValueError):
            raw_frontier = []
        clean_frontier = _redact_mcts_value(raw_frontier) if isinstance(raw_frontier, list) else []
        runs.append({
            "run_id": sanitize_rsi_text(str(run_id or ""), max_len=64, single_line=True),
            "created_at": float(created_at or 0.0),
            "generations": int(generations or 0),
            "frontier_size": int(frontier_size or len(clean_frontier)),
            "hypervolume_proxy": float(hv or 0.0),
            "frontier": clean_frontier,
        })
    return runs


def _summarize_best_by_objective(frontier: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    best: dict[str, dict[str, Any]] = {}
    for key in DEFAULT_MINIMIZE_OBJECTIVES:
        scored: list[tuple[float, str, Any]] = []
        for cand in frontier:
            raw = cand.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
                scored.append((float(raw), str(cand.get("id") or ""), float(raw)))
        if scored:
            _, cid, val = min(scored, key=lambda item: (item[0], item[1]))
            best[key] = {"id": cid, "value": val}
    return best


def _query_pareto_frontier(
    wctx: Any,
    repo_root: Path,
    *,
    limit: int,
    probe: bool,
    generations: int,
    seed: int,
    min_correctness: float,
) -> dict[str, Any]:
    recent_runs = _load_pareto_runs(_resolve_pareto_db_path(wctx, repo_root), limit)
    base: dict[str, Any] = {
        "ok": True,
        "objectives": list(DEFAULT_MINIMIZE_OBJECTIVES),
        "min_correctness": min_correctness,
        "total_runs": len(recent_runs),
        "recent_runs": recent_runs,
    }
    if probe:
        algo = evaluate_quadratic_membership_pareto(list(range(0, 600)), list(range(300, 900)))
        seed_candidates = list(algo.get("candidates") or []) + [
            {"id": "balanced_cache", "correctness": 1.0, "latency_ms": 2.4, "memory_kb": 18.0, "token_cost": 14.0},
            {"id": "lean_stream", "correctness": 1.0, "latency_ms": 6.5, "memory_kb": 6.0, "token_cost": 8.0},
        ]
        evo = _redact_mcts_value(
            run_pareto_evolution(
                seed_candidates, generations=generations, population_size=12,
                min_correctness=min_correctness, seed=seed,
            )
        )
        frontier = list(evo.get("frontier") or [])
        return {
            **base,
            "source": "pareto_probe",
            "frontier_size": len(frontier),
            "hypervolume_proxy": float(evo.get("hypervolume_proxy") or 0.0),
            "best_by_objective": dict(evo.get("best_by_objective") or {}),
            "crowding_distances": list(evo.get("crowding_distances") or []),
            "frontier": frontier,
            "algorithmic_speedup": float(algo.get("speedup") or 0.0),
            "probe_result": evo,
        }
    if recent_runs:
        latest_frontier = list(recent_runs[0].get("frontier") or [])
        dists = compute_crowding_distances(latest_frontier, objectives=DEFAULT_MINIMIZE_OBJECTIVES)
        hv = float(recent_runs[0].get("hypervolume_proxy") or compute_hypervolume_proxy(latest_frontier))
        return {
            **base,
            "source": "sqlite_history",
            "frontier_size": len(latest_frontier),
            "hypervolume_proxy": hv,
            "best_by_objective": _summarize_best_by_objective(latest_frontier),
            "crowding_distances": [None if math.isinf(d) else round(d, 6) for d in dists],
            "frontier": latest_frontier,
        }
    return {
        **base,
        "source": "empty",
        "frontier_size": 0,
        "hypervolume_proxy": 0.0,
        "best_by_objective": {},
        "crowding_distances": [],
        "frontier": [],
    }


def _query_belief_graph(
    bg: BeliefGraph, *, topic: str, include_disproven: bool, include_evidence: bool, limit: int
) -> dict[str, Any]:
    norm_topic = " ".join(topic.split()).strip()
    ranked = bg.rank_hypotheses(norm_topic or None, include_disproven=include_disproven, limit=limit)
    items = [
        {**h.to_dict(), **({"evidence": [e.to_dict() for e in bg.list_evidence(h.id)]} if include_evidence else {})}
        for h in ranked
    ]
    topics: list[str] = []
    if hasattr(bg, "_connect"):
        try:
            with contextlib.closing(bg._connect()) as conn:
                rows = conn.execute("SELECT DISTINCT topic FROM hypotheses ORDER BY topic ASC LIMIT 100").fetchall()
                topics = [str(r[0]) for r in rows if r and r[0]]
        except Exception:
            topics = []
    if not topics:
        topics = sorted({str(h.get("topic") or "") for h in items if h.get("topic")})
    return {
        "ok": True,
        "topic": norm_topic,
        "total_hypotheses": len(items),
        "active_count": sum(1 for h in items if h.get("status") == "active"),
        "supported_count": sum(1 for h in items if h.get("status") == "supported"),
        "disproven_count": sum(1 for h in items if h.get("status") == "disproven"),
        "leading_hypothesis_id": items[0]["id"] if items else None,
        "topics": topics,
        "hypotheses": items,
    }


@dataclass(slots=True)
class _IndexState:
    index: CodeGraphIndex
    generation: int = 0
    last_refresh_mono: float = 0.0
    refreshing: bool = False


class _CodeGraphCache:
    """Thread-safe bounded blast-radius cache with stale-while-revalidate refresh."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._indices: dict[tuple[str, str], _IndexState] = {}
        self._entries: OrderedDict[tuple[str, str, str, int, int, int], tuple[float, dict[str, Any]]] = OrderedDict()
        self._bg_tasks: set[asyncio.Task[None]] = set()

    def _get_state(self, root: Path, db_path: Path | None) -> _IndexState:
        root_res = root.resolve(strict=False)
        key = (str(root_res), str(db_path.resolve(strict=False)) if db_path is not None else "")
        with self._lock:
            state = self._indices.get(key)
            if state is None:
                state = _IndexState(index=CodeGraphIndex(root_res, db_path=db_path))
                self._indices[key] = state
            return state

    def _cache_key(
        self, root: Path, db_path: Path | None, target: str, max_hops: int, limit: int, gen: int
    ) -> tuple[str, str, str, int, int, int]:
        return (str(root.resolve(strict=False)), str(db_path.resolve(strict=False)) if db_path else "", target, max_hops, limit, gen)

    def _get_cached(self, key: tuple[str, str, str, int, int, int]) -> dict[str, Any] | None:
        with self._lock:
            hit = self._entries.get(key)
            if hit is None or (time.monotonic() - hit[0]) > _CACHE_TTL_S:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return hit[1]

    def _put_cached(self, key: tuple[str, str, str, int, int, int], payload: dict[str, Any]) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic(), payload)
            self._entries.move_to_end(key)
            while len(self._entries) > _CACHE_MAX:
                self._entries.popitem(last=False)

    def schedule_refresh(self, state: _IndexState, *, include_git: bool) -> bool:
        with self._lock:
            if state.refreshing:
                return True
            state.refreshing = True

        async def _run() -> None:
            try:
                await asyncio.to_thread(state.index.refresh, include_git=include_git)
                with self._lock:
                    state.generation += 1
                    state.last_refresh_mono = time.monotonic()
            except Exception:
                pass
            finally:
                with self._lock:
                    state.refreshing = False

        try:
            task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            with self._lock:
                state.refreshing = False
            return False
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return True

    def query_blast_radius(
        self, root: Path, db_path: Path | None, target: str, *, max_hops: int, limit: int
    ) -> tuple[_IndexState, dict[str, Any], int]:
        state = self._get_state(root, db_path)
        idx = state.index
        file_count = int(idx.stats().get("files") or 0)
        if file_count == 0:
            idx.refresh(include_git=False)
            with self._lock:
                state.generation += 1
                state.last_refresh_mono = time.monotonic()
            file_count = int(idx.stats().get("files") or 0)
        return state, idx.blast_radius(target, max_hops=max_hops, limit=limit), file_count


def build_mind_routes(
    wctx: Any,
    *,
    resolve_repo_root: Callable[[Any], Path] | None = None,
    to_jsonable: Callable[[Any], Any] = _default_to_jsonable,
) -> list[Route]:
    """Build read-only `/api/mind/*` Starlette routes for BeliefGraph and CodeGraph blast-radius."""
    repo_resolver = resolve_repo_root or _default_resolve_repo_root
    cg_cache = _CodeGraphCache()

    async def api_mind_belief_graph(request: Request) -> JSONResponse:
        qp = request.query_params
        limit, err = _parse_int(qp.get("limit"), default=20, low=1, high=100, name="limit")
        if err or limit is None:
            return JSONResponse({"ok": False, "error": err or "Invalid limit parameter"}, status_code=400)
        topic = str(qp.get("topic") or "").strip()
        bg = _resolve_belief_graph(wctx, repo_resolver(wctx))
        if bg is None:
            return JSONResponse({
                "ok": True, "topic": " ".join(topic.split()).strip(), "total_hypotheses": 0,
                "active_count": 0, "supported_count": 0, "disproven_count": 0,
                "leading_hypothesis_id": None, "topics": [], "hypotheses": [],
            })
        payload = await asyncio.to_thread(
            _query_belief_graph, bg, topic=topic,
            include_disproven=_parse_bool(qp.get("include_disproven"), default=True),
            include_evidence=_parse_bool(qp.get("include_evidence"), default=False),
            limit=limit,
        )
        return JSONResponse(to_jsonable(payload))

    async def api_mind_code_graph_blast_radius(request: Request) -> JSONResponse:
        qp, repo_root = request.query_params, repo_resolver(wctx)
        target, t_err = _sanitize_blast_target(repo_root, qp.get("target") or "")
        if t_err or target is None:
            return JSONResponse({"ok": False, "error": t_err or "Invalid target"}, status_code=400)
        max_hops, h_err = _parse_int(qp.get("max_hops"), default=3, low=1, high=6, name="max_hops")
        if h_err or max_hops is None:
            return JSONResponse({"ok": False, "error": h_err or "Invalid max_hops parameter"}, status_code=400)
        limit, l_err = _parse_int(qp.get("limit"), default=60, low=1, high=200, name="limit")
        if l_err or limit is None:
            return JSONResponse({"ok": False, "error": l_err or "Invalid limit parameter"}, status_code=400)
        refresh = _parse_bool(qp.get("refresh"), default=False)
        cfg = getattr(wctx, "config", None)
        raw_db = cfg.get("code_graph_db_path") if isinstance(cfg, Mapping) else None
        db_path = Path(str(raw_db)) if raw_db else None
        state = cg_cache._get_state(repo_root, db_path)
        key = cg_cache._cache_key(repo_root, db_path, target, max_hops, limit, state.generation)
        if not refresh and (cached := cg_cache._get_cached(key)) is not None:
            stale = (time.monotonic() - state.last_refresh_mono) > _STALE_REFRESH_S
            pending = cg_cache.schedule_refresh(state, include_git=False) if stale else state.refreshing
            return JSONResponse({**cached, "cached": True, "refresh_pending": pending})
        state, data, file_count = await asyncio.to_thread(
            cg_cache.query_blast_radius, repo_root, db_path, target, max_hops=max_hops, limit=limit
        )
        key = cg_cache._cache_key(repo_root, db_path, target, max_hops, limit, state.generation)
        stale = file_count > 0 and (time.monotonic() - state.last_refresh_mono) > _STALE_REFRESH_S
        pending = cg_cache.schedule_refresh(state, include_git=refresh) if (refresh or stale) else state.refreshing
        clean_data = {k: v for k, v in to_jsonable(data).items() if k != "db_path"}
        payload = {"ok": True, "target": target, "max_hops": max_hops, "limit": limit, "cached": False, "refresh_pending": pending, **clean_data}
        cg_cache._put_cached(key, payload)
        return JSONResponse(payload)

    async def api_mind_epistemic_calibration(request: Request) -> JSONResponse:
        qp = request.query_params
        domain = str(qp.get("domain") or "").strip()
        raw_conf, err = _parse_float(qp.get("raw_confidence"), low=0.0, high=1.0, name="raw_confidence")
        if err:
            return JSONResponse({"ok": False, "error": err}, status_code=400)
        payload = await asyncio.to_thread(
            _query_epistemic_calibration, wctx, repo_resolver(wctx), domain=domain, raw_confidence=raw_conf
        )
        return JSONResponse(to_jsonable(payload))

    async def api_mind_counterfactual_impact(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, Mapping):
            return JSONResponse({"ok": False, "error": "JSON body must be an object"}, status_code=400)
        repo_root = repo_resolver(wctx)
        raw_target = body.get("target_file") if body.get("target_file") is not None else body.get("target")
        target, t_err = _sanitize_blast_target(repo_root, str(raw_target or ""))
        if t_err or target is None:
            return JSONResponse({"ok": False, "error": t_err or "Invalid target_file"}, status_code=400)
        if not target.lower().endswith(".py"):
            return JSONResponse({"ok": False, "error": "target_file must be a relative .py path"}, status_code=400)
        proposed_source = body.get("proposed_source")
        if not isinstance(proposed_source, str):
            return JSONResponse({"ok": False, "error": "proposed_source must be a string"}, status_code=400)
        if len(proposed_source.encode("utf-8")) > _MAX_PROPOSED_SOURCE_BYTES:
            return JSONResponse({"ok": False, "error": "proposed_source exceeds maximum size"}, status_code=400)
        raw_hops = body.get("max_hops")
        max_hops, h_err = _parse_int(str(raw_hops) if raw_hops is not None else None, default=1, low=1, high=6, name="max_hops")
        if h_err or max_hops is None:
            return JSONResponse({"ok": False, "error": h_err or "Invalid max_hops parameter"}, status_code=400)
        result = await asyncio.to_thread(simulate_edit_impact, repo_root, target, proposed_source, max_hops=max_hops)
        return JSONResponse(to_jsonable({"ok": True, "target_file": target, "max_hops": max_hops, **result}))

    async def api_mind_mcts_search(request: Request) -> JSONResponse:
        qp = request.query_params
        limit, l_err = _parse_int(qp.get("limit"), default=12, low=1, high=32, name="limit")
        if l_err or limit is None:
            return JSONResponse({"ok": False, "error": l_err or "Invalid limit parameter"}, status_code=400)
        probe = _parse_bool(qp.get("probe"), default=False)
        mode = str(qp.get("mode") or "live").strip().lower()
        if mode not in _VALID_MCTS_MODES:
            return JSONResponse({"ok": False, "error": "Invalid mode parameter (expected live or background)"}, status_code=400)
        gear = str(qp.get("gear") or "").strip().lower()
        if gear and gear not in _VALID_MCTS_GEARS:
            return JSONResponse({"ok": False, "error": "Invalid gear parameter"}, status_code=400)
        raw_conf, c_err = _parse_float(qp.get("calibrated_confidence"), low=0.0, high=1.0, name="calibrated_confidence")
        if c_err:
            return JSONResponse({"ok": False, "error": c_err}, status_code=400)
        conf = raw_conf if raw_conf is not None else (0.35 if mode == "live" else 0.30)
        raw_max_nodes = qp.get("max_nodes")
        max_nodes: int | None = None
        if raw_max_nodes is not None and str(raw_max_nodes).strip():
            max_nodes, n_err = _parse_int(raw_max_nodes, default=10, low=1, high=12, name="max_nodes")
            if n_err or max_nodes is None:
                return JSONResponse({"ok": False, "error": n_err or "Invalid max_nodes parameter"}, status_code=400)
        raw_candidates = str(qp.get("candidates") or "")
        if len(raw_candidates) > 512:
            return JSONResponse({"ok": False, "error": "candidates parameter is too long"}, status_code=400)
        raw_target = str(qp.get("target") or "")
        if len(raw_target) > 64:
            return JSONResponse({"ok": False, "error": "target parameter is too long"}, status_code=400)
        clean_candidates: list[str] = []
        for tok in raw_candidates.split(","):
            piece = tok.strip()
            if not piece:
                continue
            if is_forbidden_secret_path(piece):
                return JSONResponse({"ok": False, "error": "Access to sensitive path is forbidden"}, status_code=400)
            sanitized = sanitize_rsi_text(piece, max_len=64, single_line=True)
            if sanitized:
                clean_candidates.append(sanitized)
        clean_target = raw_target.strip()
        if clean_target:
            if is_forbidden_secret_path(clean_target):
                return JSONResponse({"ok": False, "error": "Access to sensitive path is forbidden"}, status_code=400)
            clean_target = sanitize_rsi_text(clean_target, max_len=64, single_line=True)
        payload = await asyncio.to_thread(
            _query_mcts_search,
            wctx,
            repo_resolver(wctx),
            limit=limit,
            probe=probe,
            mode=mode,
            gear=gear,
            calibrated_confidence=conf,
            max_nodes=max_nodes,
            candidates=clean_candidates,
            target=clean_target,
        )
        return JSONResponse(to_jsonable(payload))

    async def api_mind_pareto_frontier(request: Request) -> JSONResponse:
        qp = request.query_params
        limit, l_err = _parse_int(qp.get("limit"), default=10, low=1, high=30, name="limit")
        if l_err or limit is None:
            return JSONResponse({"ok": False, "error": l_err or "Invalid limit parameter"}, status_code=400)
        generations, g_err = _parse_int(qp.get("generations"), default=3, low=0, high=10, name="generations")
        if g_err or generations is None:
            return JSONResponse({"ok": False, "error": g_err or "Invalid generations parameter"}, status_code=400)
        seed, s_err = _parse_int(qp.get("seed"), default=42, low=0, high=100000, name="seed")
        if s_err or seed is None:
            return JSONResponse({"ok": False, "error": s_err or "Invalid seed parameter"}, status_code=400)
        raw_corr, c_err = _parse_float(qp.get("min_correctness"), low=0.0, high=1.0, name="min_correctness")
        if c_err:
            return JSONResponse({"ok": False, "error": c_err}, status_code=400)
        min_corr = raw_corr if raw_corr is not None else 1.0
        payload = await asyncio.to_thread(
            _query_pareto_frontier,
            wctx,
            repo_resolver(wctx),
            limit=limit,
            probe=_parse_bool(qp.get("probe"), default=False),
            generations=generations,
            seed=seed,
            min_correctness=min_corr,
        )
        return JSONResponse(to_jsonable(payload))

    return [
        Route("/api/mind/belief-graph", api_mind_belief_graph, methods=["GET"]),
        Route("/api/mind/code-graph/blast-radius", api_mind_code_graph_blast_radius, methods=["GET"]),
        Route("/api/mind/epistemic-calibration", api_mind_epistemic_calibration, methods=["GET"]),
        Route("/api/mind/counterfactual-impact", api_mind_counterfactual_impact, methods=["POST"]),
        Route("/api/mind/mcts-search", api_mind_mcts_search, methods=["GET"]),
        Route("/api/mind/pareto-frontier", api_mind_pareto_frontier, methods=["GET"]),
    ]
