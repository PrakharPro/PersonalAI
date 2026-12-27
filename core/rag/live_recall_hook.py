"""Live chat recall hook wiring TemporalRecallEngine into HybridBrain and HybridContextCache."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
import logging
from pathlib import Path
import re
import time
from typing import Any
from weakref import WeakKeyDictionary

from core.cognition import rem_consolidation_recall_hook
from core.recall import DEFAULT_RECALL_DB_PATH, TemporalRecallEngine

logger = logging.getLogger(__name__)

TEMPORAL_CACHE_SCOPE = "temporal_recall"
_TIMELINE_CACHE_KEY = "__timeline__"
_LAST_WORKSPACE_BY_BRAIN: WeakKeyDictionary[Any, str] = WeakKeyDictionary()
_LAST_WATERMARK_BY_BRAIN: WeakKeyDictionary[Any, tuple[int, str]] = WeakKeyDictionary()
_WS_RE = re.compile(r"\s+")
_REFRESH_CUE_RE = re.compile(
    r"\b(?:refresh|reload|re-?index|invalidate|sync)\b.{0,40}\b(?:recall|timeline|clipboard|context|cache|history)\b",
    re.IGNORECASE,
)


def _bump_stat(brain: Any, key: str, delta: int = 1) -> None:
    stats = getattr(brain, "stats", None)
    if delta and isinstance(stats, MutableMapping):
        stats[key] = int(stats.get(key, 0)) + delta


def _elapsed_ms(start_t: float) -> float:
    return round(max(0.0, (time.perf_counter() - start_t) * 1000.0), 4)


def _resolve_workspace(context: Any = None, workspace_path: str | Path | None = None) -> str | None:
    raw = workspace_path if workspace_path is not None else getattr(context, "workspace_path", "")
    return (str(raw).strip() if raw is not None else "") or None


def resolve_recall_engine(
    brain: Any,
    *,
    recall_engine: Any = None,
    context: Any = None,
    create_if_missing: bool = False,
    db_path: Path | str = DEFAULT_RECALL_DB_PATH,
) -> TemporalRecallEngine | Any | None:
    """Resolve an active TemporalRecallEngine from explicit arg, brain, or context."""
    for cand in (
        recall_engine,
        getattr(brain, "_recall_engine", None),
        getattr(brain, "recall_engine", None),
        getattr(context, "recall_engine", None),
    ):
        if cand is not None:
            return cand
    if not create_if_missing:
        return None
    try:
        engine = TemporalRecallEngine(db_path=db_path)
    except Exception:
        logger.debug("resolve_recall_engine failed to initialize TemporalRecallEngine", exc_info=True)
        return None
    if brain is not None:
        try:
            setattr(brain, "_recall_engine", engine)
        except Exception:
            pass
    return engine


def format_temporal_recall_line(snapshot: Mapping[str, Any], *, max_len: int = 220) -> str:
    """Format a TemporalRecallEngine snapshot dict into a concise single prompt line."""
    if not isinstance(snapshot, Mapping):
        return ""
    kind = str(snapshot.get("kind") or "note").strip().lower() or "note"
    app = _WS_RE.sub(" ", str(snapshot.get("app_name") or "").strip())
    title = _WS_RE.sub(" ", str(snapshot.get("window_title") or "").strip())
    body = _WS_RE.sub(" ", str(snapshot.get("snippet") or snapshot.get("content") or snapshot.get("url") or "").strip())
    label = " | ".join(p for p in (app, title) if p)
    if not label and not body:
        return ""
    line = f"[temporal:{kind}] {label} — {body}" if (label and body) else f"[temporal:{kind}] {body or label}"
    cap = max(24, int(max_len))
    return line if len(line) <= cap else line[: cap - 3].rstrip() + "..."


def _snapshots_to_lines(items: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    lines: list[str] = []
    seen: set[str] = set()
    for item in items:
        line = format_temporal_recall_line(item)
        if line and (key := line.casefold()) not in seen:
            seen.add(key)
            lines.append(line)
    return tuple(lines)


def merge_temporal_recall_lines(
    existing: Sequence[str],
    additions: Sequence[str],
    *,
    max_items: int = 8,
) -> tuple[str, ...]:
    """Append unique temporal recall lines while preserving all existing entries."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in existing or ():
        if txt := str(raw or "").strip():
            out.append(txt)
            seen.add(_WS_RE.sub(" ", txt).casefold())
    cap = max(0, int(max_items))
    for raw in additions or ():
        if len(out) >= cap:
            break
        txt = str(raw or "").strip()
        norm = _WS_RE.sub(" ", txt).casefold()
        if txt and norm not in seen:
            seen.add(norm)
            out.append(txt)
    return tuple(out)


def _safe_invalidate(invalidate_fn: Any, *, scope: str | None = TEMPORAL_CACHE_SCOPE, workspace_path: str | Path | None = None) -> int:
    if not callable(invalidate_fn):
        return 0
    try:
        return max(0, int(invalidate_fn(scope=scope, workspace_path=workspace_path) or 0))
    except Exception:
        logger.debug("live_recall_hook cache invalidation failed", exc_info=True)
        return 0


def _read_watermark(engine: Any, *, since_hours: float) -> tuple[int, str] | None:
    get_timeline = getattr(engine, "get_timeline", None)
    if not callable(get_timeline):
        return None
    try:
        latest = get_timeline(since_hours=since_hours, limit=1)
        top = latest[0] if latest else None
        return (int(top.get("id") or 0), str(top.get("created_at") or "")) if isinstance(top, Mapping) else None
    except Exception:
        logger.debug("live_recall_hook watermark check failed", exc_info=True)
        return None


def _get_usable_cache(brain: Any) -> Any | None:
    cache = getattr(brain, "_context_cache", None)
    if cache is None or int(getattr(cache, "max_entries", 0) or 0) <= 0:
        return None
    return cache if callable(getattr(cache, "lookup", None)) else None


def _query_engine(
    engine: Any,
    query: str,
    *,
    kind: str | None,
    since_hours: float,
    limit: int,
    workspace_root: str | None,
) -> list[dict[str, Any]]:
    fn = getattr(engine, "retrieve", None) or getattr(engine, "retrieve_context", None) or getattr(engine, "search", None)
    if not callable(fn):
        return []
    raw = fn(query, kind=kind, since_hours=since_hours, limit=limit, workspace_root=workspace_root)
    return [dict(item) for item in (raw or ()) if isinstance(item, Mapping)]


def warm_temporal_cache(
    brain: Any,
    *,
    recall_engine: Any = None,
    query: str = "",
    context: Any = None,
    scope: str = TEMPORAL_CACHE_SCOPE,
    workspace_path: str | Path | None = None,
    since_hours: float = 72.0,
    limit: int = 5,
    kind: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Query or hit HybridContextCache for temporal recall snapshots and warm entries."""
    started = time.perf_counter()
    engine = resolve_recall_engine(brain, recall_engine=recall_engine, context=context)
    if engine is None:
        return {"hit": False, "hit_type": "unavailable", "warmed": 0, "items": [], "lines": (), "latency_ms": _elapsed_ms(started)}

    cache = _get_usable_cache(brain)
    eff_ws = _resolve_workspace(context=context, workspace_path=workspace_path)
    eff_limit = max(1, int(limit))
    clean_query = str(query or "").strip()

    if clean_query:
        if cache is not None and not force:
            try:
                cached = cache.lookup(clean_query, scope=scope, workspace_path=eff_ws, top_k=eff_limit, allow_semantic=True)
            except Exception:
                logger.debug("warm_temporal_cache lookup failed", exc_info=True)
                cached = None
            if cached is not None and getattr(cached, "hit", False):
                items = [dict(c) for c in getattr(cached, "chunks", ()) if isinstance(c, Mapping)]
                _bump_stat(brain, "temporal_recall_cache_hits", 1)
                return {
                    "hit": True,
                    "hit_type": str(getattr(cached, "hit_type", "exact") or "exact"),
                    "warmed": 0,
                    "items": items,
                    "lines": _snapshots_to_lines(items),
                    "latency_ms": _elapsed_ms(started),
                }

        items = _query_engine(engine, clean_query, kind=kind, since_hours=since_hours, limit=eff_limit, workspace_root=eff_ws)
        warmed = 0
        if cache is not None and items and callable(getattr(cache, "put", None)):
            try:
                warmed = 1 if cache.put(clean_query, items, scope=scope, workspace_path=eff_ws, top_k=eff_limit) else 0
            except Exception:
                logger.debug("warm_temporal_cache put failed", exc_info=True)
        _bump_stat(brain, "temporal_recall_cache_misses", 1)
        _bump_stat(brain, "temporal_recall_cache_warmed", warmed)
        return {"hit": False, "hit_type": "miss", "warmed": warmed, "items": items, "lines": _snapshots_to_lines(items), "latency_ms": _elapsed_ms(started)}

    get_timeline = getattr(engine, "get_timeline", None)
    if not callable(get_timeline):
        return {"hit": False, "hit_type": "miss", "warmed": 0, "items": [], "lines": (), "latency_ms": _elapsed_ms(started)}
    items = [dict(r) for r in (get_timeline(kind=kind, since_hours=since_hours, limit=eff_limit) or ()) if isinstance(r, Mapping)]
    if items:
        ws_root = eff_ws if (eff_ws and Path(eff_ws).is_dir()) else None
        items = rem_consolidation_recall_hook.filter_superseded_memories(
            items, workspace_root=ws_root
        )
    warmed = 0
    if cache is not None and items and callable(getattr(cache, "put", None)):
        try:
            warmed += int(bool(cache.put(_TIMELINE_CACHE_KEY, items, scope=scope, workspace_path=eff_ws, top_k=eff_limit)))
            seen_cues: set[str] = set()
            for item in items:
                cue = str(item.get("app_name") or item.get("window_title") or "").strip()
                if cue and (low := cue.casefold()) not in seen_cues:
                    seen_cues.add(low)
                    warmed += int(bool(cache.put(cue, [item], scope=scope, workspace_path=eff_ws, top_k=1)))
                    if len(seen_cues) >= 3:
                        break
        except Exception:
            logger.debug("warm_temporal_cache timeline put failed", exc_info=True)
    _bump_stat(brain, "temporal_recall_cache_warmed", warmed)
    return {"hit": False, "hit_type": "timeline", "warmed": warmed, "items": items, "lines": _snapshots_to_lines(items), "latency_ms": _elapsed_ms(started)}


def _noop_result(started: float) -> dict[str, Any]:
    return {"invoked": False, "invalidated": 0, "cache_hit": False, "hit_type": "skipped", "warmed": 0, "items": [], "lines": (), "latency_ms": _elapsed_ms(started)}


def invalidate_on_chat_recall(
    brain: Any,
    *,
    context: Any = None,
    user_text: str = "",
    is_user_reply: bool = True,
    privacy_mode: bool = False,
    isolated: bool = False,
    recall_engine: Any = None,
    workspace_path: str | Path | None = None,
    since_hours: float = 72.0,
    limit: int = 4,
    force_invalidate: bool = False,
    invalidate_fn: Any = None,
) -> dict[str, Any]:
    """Invalidate stale temporal recall cache entries and surface live temporal context."""
    started = time.perf_counter()
    if (
        (not is_user_reply and not force_invalidate)
        or privacy_mode
        or isolated
        or bool(getattr(context, "privacy_mode", False))
        or bool(getattr(context, "isolate_from_kiri_persona", False))
        or bool(getattr(context, "active_shade_id", ""))
        or bool(getattr(context, "system_prompt_override", ""))
        or bool(getattr(brain, "_privacy_mode", False))
    ):
        return _noop_result(started)

    try:
        target_invalidate = invalidate_fn if callable(invalidate_fn) else getattr(brain, "invalidate_context_cache", None)
        engine = resolve_recall_engine(brain, recall_engine=recall_engine, context=context)
        eff_ws = _resolve_workspace(context=context, workspace_path=workspace_path)
        clean_text = str(user_text or "").strip()

        invalidated = 0
        ws_switched = False
        if eff_ws and brain is not None:
            try:
                prev_ws = _LAST_WORKSPACE_BY_BRAIN.get(brain)
                if prev_ws and prev_ws != eff_ws:
                    ws_switched = True
                    invalidated += _safe_invalidate(target_invalidate, scope=TEMPORAL_CACHE_SCOPE, workspace_path=prev_ws)
                _LAST_WORKSPACE_BY_BRAIN[brain] = eff_ws
            except TypeError:
                pass

        watermark_changed = False
        if engine is not None and brain is not None and (current_wm := _read_watermark(engine, since_hours=since_hours)) is not None:
            try:
                prev_wm = _LAST_WATERMARK_BY_BRAIN.get(brain)
                watermark_changed = prev_wm is not None and prev_wm != current_wm
                _LAST_WATERMARK_BY_BRAIN[brain] = current_wm
            except TypeError:
                pass

        has_refresh_cue = bool(_REFRESH_CUE_RE.search(clean_text))
        if force_invalidate or has_refresh_cue or watermark_changed or ws_switched:
            invalidated += _safe_invalidate(target_invalidate, scope=TEMPORAL_CACHE_SCOPE, workspace_path=eff_ws)

        invoked = bool(engine is not None and clean_text)
        warm_res = (
            warm_temporal_cache(
                brain,
                recall_engine=engine,
                query=clean_text,
                context=context,
                scope=TEMPORAL_CACHE_SCOPE,
                workspace_path=eff_ws,
                since_hours=since_hours,
                limit=limit,
                force=bool(force_invalidate or has_refresh_cue),
            )
            if invoked
            else {"hit": False, "hit_type": "miss", "warmed": 0, "items": [], "lines": ()}
        )
        if invoked:
            _bump_stat(brain, "temporal_recall_live_calls", 1)
        _bump_stat(brain, "temporal_recall_invalidations", invalidated)
        lines: tuple[str, ...] = tuple(warm_res.get("lines") or ())
        _bump_stat(brain, "temporal_recall_lines_injected", len(lines))
        return {
            "invoked": invoked,
            "invalidated": invalidated,
            "cache_hit": bool(warm_res.get("hit", False)),
            "hit_type": str(warm_res.get("hit_type") or "miss"),
            "warmed": int(warm_res.get("warmed") or 0),
            "items": list(warm_res.get("items") or ()),
            "lines": lines,
            "latency_ms": _elapsed_ms(started),
        }
    except Exception:
        logger.debug("live_recall_hook.invalidate_on_chat_recall failed", exc_info=True)
        return _noop_result(started)
