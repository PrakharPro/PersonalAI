"""Read-only Mind (BeliefGraph) and CodeGraph blast-radius REST API routes."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass
import math
from pathlib import Path
import re
import threading
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core.belief_graph import BeliefGraph
from core.cognition.counterfactual_simulator import simulate_edit_impact
from core.cognition.epistemic_calibrator import EpistemicCalibrator
from core.rsi.config import is_forbidden_secret_path
from core.tools.code_graph import CodeGraphIndex

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_CACHE_MAX, _CACHE_TTL_S, _STALE_REFRESH_S = 128, 60.0, 120.0
_MAX_PROPOSED_SOURCE_BYTES = 512 * 1024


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

    return [
        Route("/api/mind/belief-graph", api_mind_belief_graph, methods=["GET"]),
        Route("/api/mind/code-graph/blast-radius", api_mind_code_graph_blast_radius, methods=["GET"]),
        Route("/api/mind/epistemic-calibration", api_mind_epistemic_calibration, methods=["GET"]),
        Route("/api/mind/counterfactual-impact", api_mind_counterfactual_impact, methods=["POST"]),
    ]
