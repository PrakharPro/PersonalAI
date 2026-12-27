"""Eviction hook wired into HybridBrain.retrieve_context() and FailureAutopsyEngine."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
import logging
import re
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_MAX_HISTORY = 50


def invalidate_on_recall(
    cache: Any,
    *,
    stats: MutableMapping[str, Any] | None = None,
) -> int:
    """Purge expired entries from ``cache`` before live context recall.

    Never raises so recall paths remain resilient even if a cache backend fails.
    """
    evict_fn = getattr(cache, "evict_expired", None)
    if not callable(evict_fn):
        return 0
    try:
        evicted = max(0, int(evict_fn() or 0))
    except Exception:
        logger.debug("invalidate_on_recall failed while evicting expired cache entries", exc_info=True)
        return 0
    if evicted > 0 and isinstance(stats, MutableMapping):
        stats["rag_cache_expired_evictions"] = int(stats.get("rag_cache_expired_evictions", 0)) + evicted
    return evicted


def _extract_field(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _matches_failure_cue(
    content: str,
    category: str,
    *,
    trigger_pattern: str,
    error_type: str,
    tool_name: str,
) -> bool:
    haystack = f"{category} {content}"
    trig = str(trigger_pattern or "").strip()
    if trig:
        try:
            if re.search(trig, haystack, re.IGNORECASE):
                return True
        except re.error:
            if trig.replace("\\", "").lower() in haystack.lower():
                return True
    err_tok = str(error_type or "").strip().lower()
    if err_tok and err_tok not in ("toolerror", "zeroroimemory") and err_tok in haystack.lower():
        return True
    tool_tok = str(tool_name or "").strip().lower()
    if tool_tok and tool_tok not in ("unknown_tool", "memory_eviction") and tool_tok in haystack.lower():
        return True
    return False


class MemoryEvictionHook:
    """Thread-safe eviction coordinator for stale open loops and zero-ROI memories."""

    def __init__(
        self,
        memory_store: Any = None,
        *,
        autopsy_engine: Any = None,
        default_min_importance: float = 2.0,
        default_max_age_days: int = 14,
    ) -> None:
        self._memory_store = memory_store
        self._autopsy_engine = autopsy_engine
        self.default_min_importance = max(0.0, min(10.0, float(default_min_importance)))
        self.default_max_age_days = max(0, int(default_max_age_days))
        self._lock = threading.RLock()
        self.total_runs = 0
        self.total_memories_evicted = 0
        self.total_open_loops_expired = 0
        self.total_tensions_pruned = 0
        self._history: list[dict[str, Any]] = []

    def evict_stale_open_loops(
        self,
        *,
        max_age_days: int | None = None,
        max_surfaces: int = 3,
        tension_threshold: float = 0.25,
        now: Any = None,
    ) -> dict[str, Any]:
        """Expire stale open loops and prune minor unresolved tensions on ``memory_store``."""
        store = self._memory_store
        expired = 0
        mem_pruned = 0
        loops_pruned = 0
        if store is not None:
            eff_days = self.default_max_age_days if max_age_days is None else max(0, int(max_age_days))
            expire_fn = getattr(store, "expire_stale_open_loops", None)
            if callable(expire_fn):
                try:
                    expired = max(
                        0,
                        int(expire_fn(max_age_days=eff_days, max_surfaces=max_surfaces, now=now) or 0),
                    )
                except Exception:
                    logger.debug("evict_stale_open_loops: expire_stale_open_loops failed", exc_info=True)
            prune_fn = getattr(store, "prune_minor_unresolved_tensions", None)
            if callable(prune_fn):
                try:
                    res = prune_fn(threshold=tension_threshold)
                    if isinstance(res, Mapping):
                        mem_pruned = max(0, int(res.get("memories_pruned", 0) or 0))
                        loops_pruned = max(0, int(res.get("open_loops_pruned", 0) or 0))
                except Exception:
                    logger.debug("evict_stale_open_loops: prune_minor_unresolved_tensions failed", exc_info=True)
        return {
            "expired_open_loops": expired,
            "memories_tension_pruned": mem_pruned,
            "open_loops_tension_pruned": loops_pruned,
            "total_evicted": expired + mem_pruned + loops_pruned,
        }

    def _fetch_active_candidates(self, limit: int) -> list[Any]:
        store = self._memory_store
        if store is None:
            return []
        list_active = getattr(store, "list_active_memories", None)
        if callable(list_active):
            try:
                return list(list_active(limit=limit) or ())
            except Exception:
                logger.debug("list_active_memories failed during eviction", exc_info=True)
        list_all = getattr(store, "list_memories", None)
        if callable(list_all):
            try:
                return list(list_all(limit=limit) or ())
            except Exception:
                logger.debug("list_memories failed during eviction", exc_info=True)
        return []

    def _evict_memory_id(self, memory_id: int, *, now: float | None = None) -> bool:
        store = self._memory_store
        if store is None:
            return False
        forget_fn = getattr(store, "forget_memory", None)
        if callable(forget_fn):
            try:
                return bool(forget_fn(memory_id, now=now))
            except TypeError:
                return bool(forget_fn(memory_id))
            except Exception:
                logger.debug("forget_memory(%s) failed", memory_id, exc_info=True)
                return False
        purge_fn = getattr(store, "purge_memory", None)
        if callable(purge_fn):
            try:
                return bool(purge_fn(memory_id))
            except Exception:
                logger.debug("purge_memory(%s) failed", memory_id, exc_info=True)
        return False

    def prune_zero_roi_islands(
        self,
        *,
        trigger_pattern: str = "",
        error_type: str = "",
        tool_name: str = "",
        negative_replay: bool = True,
        max_evictions: int = 8,
        min_importance: float | None = None,
        max_age_days: int | None = None,
        register_avoidance: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Evict unpinned zero-ROI memories (and stale open loops on negative replay)."""
        eff_limit = max(1, int(max_evictions))
        eff_min_imp = self.default_min_importance if min_importance is None else max(0.0, float(min_importance))
        eff_days = self.default_max_age_days if max_age_days is None else max(0, int(max_age_days))

        evicted_ids: list[int] = []
        if self._memory_store is not None:
            candidates = self._fetch_active_candidates(max(32, eff_limit * 8))
            has_cue = bool(str(trigger_pattern or "").strip() or str(error_type or "").strip() or str(tool_name or "").strip())
            selected: list[tuple[float, int]] = []
            for item in candidates:
                if bool(_extract_field(item, "pinned", False)):
                    continue
                raw_id = _extract_field(item, "id", None)
                if raw_id is None:
                    continue
                importance = float(_extract_field(item, "importance", 10.0) or 0.0)
                content = str(_extract_field(item, "content", "") or "")
                category = str(_extract_field(item, "category", "") or "")
                low_roi = importance <= eff_min_imp
                cue_match = negative_replay and has_cue and _matches_failure_cue(
                    content,
                    category,
                    trigger_pattern=trigger_pattern,
                    error_type=error_type,
                    tool_name=tool_name,
                )
                if low_roi or cue_match:
                    selected.append((0.0 if cue_match else importance, int(raw_id)))
            selected.sort(key=lambda pair: (pair[0], pair[1]))
            for _, mid in selected[:eff_limit]:
                if self._evict_memory_id(mid, now=now):
                    evicted_ids.append(mid)

        loop_res = (
            self.evict_stale_open_loops(max_age_days=eff_days, now=now)
            if negative_replay
            else {"expired_open_loops": 0, "memories_tension_pruned": 0, "open_loops_tension_pruned": 0, "total_evicted": 0}
        )
        expired_loops = int(loop_res["expired_open_loops"])
        tensions_pruned = int(loop_res["memories_tension_pruned"]) + int(loop_res["open_loops_tension_pruned"])
        outcome = self.record_eviction_outcome(
            evicted_ids=evicted_ids,
            expired_open_loops=expired_loops,
            tensions_pruned=tensions_pruned,
            reason="negative_replay_pruning" if negative_replay else "zero_roi_pruning",
            trigger_pattern=trigger_pattern,
            tool_name=tool_name or "memory_eviction",
            error_type=error_type or "ZeroROIMemory",
            register_avoidance=register_avoidance,
        )
        return {
            "evicted_memory_ids": evicted_ids,
            "evicted_count": len(evicted_ids),
            "expired_open_loops": expired_loops,
            "tensions_pruned": tensions_pruned,
            "negative_replay": bool(negative_replay),
            "trigger_pattern": str(trigger_pattern or ""),
            "tool_name": str(tool_name or ""),
            "avoidance_rule_id": outcome.get("avoidance_rule_id"),
            "outcome": outcome,
        }

    def record_eviction_outcome(
        self,
        *,
        evicted_ids: Sequence[int] = (),
        expired_open_loops: int = 0,
        tensions_pruned: int = 0,
        reason: str = "",
        trigger_pattern: str = "",
        tool_name: str = "memory_eviction",
        error_type: str = "ZeroROIMemory",
        register_avoidance: bool = False,
    ) -> dict[str, Any]:
        """Record an eviction pass outcome and optionally register an avoidance rule."""
        ids = [int(i) for i in evicted_ids]
        exp_cnt = max(0, int(expired_open_loops))
        tens_cnt = max(0, int(tensions_pruned))
        avoidance_rule_id: str | None = None

        if (
            register_avoidance
            and self._autopsy_engine is not None
            and (ids or exp_cnt > 0 or tens_cnt > 0)
            and callable(getattr(self._autopsy_engine, "record_failure", None))
        ):
            try:
                err_msg = (
                    f"{error_type}: pruned {len(ids)} zero-ROI memories and "
                    f"{exp_cnt} stale loops ({reason or trigger_pattern or 'eviction'})"
                )
                rule = self._autopsy_engine.record_failure({"tool": tool_name, "error": err_msg})
                avoidance_rule_id = getattr(rule, "rule_id", None)
            except Exception:
                logger.debug("record_eviction_outcome failed to register avoidance rule", exc_info=True)

        entry = {
            "timestamp": time.time(),
            "evicted_ids": ids,
            "evicted_count": len(ids),
            "expired_open_loops": exp_cnt,
            "tensions_pruned": tens_cnt,
            "reason": str(reason or ""),
            "trigger_pattern": str(trigger_pattern or ""),
            "tool_name": str(tool_name or "memory_eviction"),
            "avoidance_rule_id": avoidance_rule_id,
        }
        with self._lock:
            self.total_runs += 1
            self.total_memories_evicted += len(ids)
            self.total_open_loops_expired += exp_cnt
            self.total_tensions_pruned += tens_cnt
            self._history.append(entry)
            if len(self._history) > _MAX_HISTORY:
                del self._history[:-_MAX_HISTORY]
        return entry

    def get_stats(self) -> dict[str, Any]:
        """Return thread-safe snapshot of eviction counters."""
        with self._lock:
            return {
                "total_runs": self.total_runs,
                "total_memories_evicted": self.total_memories_evicted,
                "total_open_loops_expired": self.total_open_loops_expired,
                "total_tensions_pruned": self.total_tensions_pruned,
                "history_size": len(self._history),
            }
