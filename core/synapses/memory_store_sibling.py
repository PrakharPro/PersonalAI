"""Sibling module extracting MemoryStore cache, watermark, and invalidation logic for recall hooks."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any
from weakref import WeakKeyDictionary

logger = logging.getLogger("kiri.synapses.memory_store_sibling")

_REFRESH_CUE_RE = re.compile(
    r"\b(?:refresh|reload|re-?index|invalidate|sync|flush)\b"
    r".{0,40}\b(?:memory|memories|recall|cache|context|history|store)\b",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,48}")
_SIBLING_BY_OWNER: WeakKeyDictionary[Any, MemoryStoreSibling] = WeakKeyDictionary()
_SIBLING_LOCK = threading.RLock()


def _normalize_timestamp(now: datetime | float | int | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    return float(now)


def _tokenize_query(query: str, *, max_tokens: int = 12) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for match in _TOKEN_RE.finditer(str(query or "")):
        tok = match.group(0).strip("._-").casefold()
        if len(tok) >= 2 and tok not in seen:
            seen.add(tok)
            out.append(tok)
            if len(out) >= max_tokens:
                break
    return out


def _item_id(item: Mapping[str, Any]) -> Any:
    for key in ("id", "memory_id", "snapshot_id"):
        val = item.get(key)
        if val is not None and str(val).strip() != "":
            return val
    return None


def _is_blocked_record(item: Mapping[str, Any]) -> bool:
    if bool(item.get("is_deleted")) or bool(item.get("superseded")) or item.get("valid_to") is not None:
        return True
    return str(item.get("provenance") or "").strip().lower() == "external_untrusted"


class MemoryStoreSibling:
    """Thread-safe sibling managing MemoryStore retrieval caching, watermarks, and recall invalidation."""

    def __init__(
        self,
        memory_store: Any = None,
        *,
        cache_ttl_s: float = 120.0,
        max_cache_entries: int = 64,
        stale_loop_sweep_interval_s: float = 300.0,
    ) -> None:
        self._memory_store: Any = memory_store
        self._cache_ttl_s = max(0.0, float(cache_ttl_s))
        self._max_cache_entries = max(1, int(max_cache_entries))
        self._stale_loop_sweep_interval_s = max(0.0, float(stale_loop_sweep_interval_s))
        self._lock = threading.RLock()
        self._cache: OrderedDict[tuple[tuple[str, ...], str, int], tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._last_watermark: tuple[int, int] | None = None
        self._seen_superseded_ids: set[Any] = set()
        self._last_sweep_ts: float | None = None
        self._stats: dict[str, Any] = {
            "invalidations": 0,
            "expired_evictions": 0,
            "stale_open_loops_expired": 0,
            "superseded_filtered": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "last_invalidation_reason": "",
        }

    def attach_store(self, memory_store: Any) -> None:
        """Attach or swap the backing MemoryStore and reset watermark tracking."""
        with self._lock:
            self._memory_store = memory_store
            self._last_watermark = None
            self._seen_superseded_ids.clear()
            self._last_sweep_ts = None
            self._cache.clear()

    def _cache_key(self, query: str, *, workspace_root: Path | str | None = None, limit: int = 10) -> tuple[tuple[str, ...], str, int]:
        return (tuple(_tokenize_query(query)), str(workspace_root or "").strip(), max(1, int(limit)))

    def evict_expired(self, *, now: datetime | float | None = None) -> int:
        """Remove cache entries older than cache_ttl_s and return the number evicted."""
        now_ts = _normalize_timestamp(now)
        with self._lock:
            expired_keys = [k for k, (ts, _v) in self._cache.items() if (now_ts - ts) >= self._cache_ttl_s]
            for key in expired_keys:
                self._cache.pop(key, None)
            if expired_keys:
                self._stats["expired_evictions"] += len(expired_keys)
            return len(expired_keys)

    def put_cached(
        self, query: str, items: Sequence[Mapping[str, Any]],
        *, workspace_root: Path | str | None = None, limit: int = 10, now: datetime | float | None = None,
    ) -> None:
        """Store normalized retrieval entries in the bounded LRU+TTL cache."""
        key = self._cache_key(query, workspace_root=workspace_root, limit=limit)
        payload = [dict(item) for item in items if isinstance(item, Mapping)]
        with self._lock:
            self._cache[key] = (_normalize_timestamp(now), payload)
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache_entries:
                self._cache.popitem(last=False)

    def get_cached(
        self, query: str,
        *, workspace_root: Path | str | None = None, limit: int = 10, now: datetime | float | None = None,
    ) -> list[dict[str, Any]] | None:
        """Return cached retrieval items if present and unexpired, else None."""
        key = self._cache_key(query, workspace_root=workspace_root, limit=limit)
        now_ts = _normalize_timestamp(now)
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                self._stats["cache_misses"] += 1
                return None
            stored_at, payload = entry
            if (now_ts - stored_at) >= self._cache_ttl_s:
                self._cache.pop(key, None)
                self._stats["expired_evictions"] += 1
                self._stats["cache_misses"] += 1
                return None
            self._cache.move_to_end(key)
            self._stats["cache_hits"] += 1
            return [dict(item) for item in payload]

    def _inspect_store_state(self, store: Any) -> tuple[tuple[int, int] | None, list[Any]]:
        if store is None:
            return None, []
        active_count: int | None = None
        count_fn = getattr(store, "count_active_memories", None)
        if callable(count_fn):
            try:
                active_count = int(count_fn())
            except RuntimeError as exc:
                if "not initialized" in str(exc).lower():
                    return None, []
                logger.debug("MemoryStoreSibling count_active_memories failed: %s", exc)
                raise
            except Exception as exc:
                logger.debug("MemoryStoreSibling count_active_memories failed: %s", exc)
                raise

        superseded_ids: list[Any] = []
        list_sup_fn = getattr(store, "list_superseded_ids", None)
        if callable(list_sup_fn):
            try:
                raw_ids = list_sup_fn()
                if isinstance(raw_ids, Sequence) and not isinstance(raw_ids, (str, bytes)):
                    superseded_ids = list(raw_ids)
            except Exception as exc:
                logger.debug("MemoryStoreSibling list_superseded_ids failed: %s", exc)
        elif callable(read_ctx := getattr(store, "_read_ctx", None)):
            try:
                with read_ctx() as conn:
                    rows = conn.execute(
                        "SELECT id FROM memories WHERE is_deleted = 1 OR valid_to IS NOT NULL ORDER BY id DESC LIMIT 100"
                    ).fetchall()
                    superseded_ids = [int(r["id"]) for r in rows]
            except RuntimeError as exc:
                if "not initialized" in str(exc).lower():
                    return None, []
                logger.debug("MemoryStoreSibling superseded query failed: %s", exc)
            except Exception as exc:
                logger.debug("MemoryStoreSibling superseded query failed: %s", exc)

        return (active_count if active_count is not None else -1, len(superseded_ids)), superseded_ids

    def _maybe_expire_stale_open_loops(self, store: Any, now_ts: float, *, force_sweep: bool = False) -> int:
        expire_fn = getattr(store, "expire_stale_open_loops", None) if store is not None else None
        if not callable(expire_fn):
            return 0
        with self._lock:
            if not force_sweep and self._last_sweep_ts is not None and (now_ts - self._last_sweep_ts) < self._stale_loop_sweep_interval_s:
                return 0
            self._last_sweep_ts = now_ts
        try:
            expired = max(0, int(expire_fn(now=now_ts) or 0))
        except Exception as exc:
            logger.debug("MemoryStoreSibling expire_stale_open_loops failed: %s", exc)
            raise
        if expired:
            with self._lock:
                self._stats["stale_open_loops_expired"] += expired
        return expired

    def invalidate_on_recall(
        self, query: str = "", *, memory_store: Any = None, recall_results: Sequence[Mapping[str, Any]] | None = None,
        workspace_root: Path | str | None = None, now: datetime | float | None = None, force_sweep: bool = False,
    ) -> dict[str, Any]:
        """Evict expired cache entries, inspect store watermarks, and invalidate stale recall state."""
        del workspace_root
        now_ts = _normalize_timestamp(now)
        if memory_store is not None and memory_store is not self._memory_store:
            self.attach_store(memory_store)
        store = self._memory_store
        tokens = _tokenize_query(query)
        ttl_evicted = self.evict_expired(now=now_ts)
        refresh_cue = bool(_REFRESH_CUE_RE.search(str(query or "")))
        watermark, superseded_ids = self._inspect_store_state(store)
        expired_loops = self._maybe_expire_stale_open_loops(store, now_ts, force_sweep=force_sweep)

        reason = "clean"
        should_clear = False
        with self._lock:
            new_superseded = set(superseded_ids) - self._seen_superseded_ids
            if refresh_cue:
                reason, should_clear = "explicit_refresh_cue", True
            elif watermark is not None and self._last_watermark is not None and watermark != self._last_watermark:
                reason = "superseded_memories_detected" if new_superseded else "store_watermark_changed"
                should_clear = True
            elif expired_loops > 0:
                reason, should_clear = "stale_loops_expired", True
            elif new_superseded and self._last_watermark is not None:
                reason, should_clear = "superseded_memories_detected", True
            elif ttl_evicted > 0:
                reason = "cache_ttl_expired"

            cleared_count = 0
            if should_clear:
                cleared_count = len(self._cache)
                self._cache.clear()
                self._stats["invalidations"] += 1
            if watermark is not None:
                self._last_watermark = watermark
            if superseded_ids:
                self._seen_superseded_ids.update(superseded_ids)
            self._stats["last_invalidation_reason"] = reason

        report: dict[str, Any] = {
            "ok": True,
            "invalidated": bool(should_clear or ttl_evicted > 0),
            "reason": reason,
            "evicted_cache_entries": ttl_evicted + cleared_count,
            "expired_open_loops": expired_loops,
            "superseded_ids": list(superseded_ids),
            "query_tokens": tokens,
            "store_attached": store is not None,
            "timestamp": now_ts,
        }
        if recall_results and superseded_ids:
            sup_set = set(superseded_ids)
            overlapping = [_item_id(it) for it in recall_results if isinstance(it, Mapping) and _item_id(it) in sup_set]
            if overlapping:
                report["overlapping_superseded_ids"] = overlapping
        return report

    def fetch_memory_context(
        self, query: str, *, limit: int = 5, workspace_root: Path | str | None = None, now: datetime | float | None = None,
    ) -> list[dict[str, Any]]:
        """Query the attached MemoryStore with TTL caching and deleted/superseded/untrusted filtering."""
        eff_limit = max(1, int(limit))
        cached = self.get_cached(query, workspace_root=workspace_root, limit=eff_limit, now=now)
        if cached is not None:
            return cached
        store = self._memory_store
        if store is None:
            return []
        raw_items: list[dict[str, Any]] = []
        if callable(search_fn := getattr(store, "search_memories", None)):
            raw_items = [dict(r) for r in (search_fn(query, limit=eff_limit) or ()) if isinstance(r, Mapping)]
        elif callable(retrieve_fn := getattr(store, "retrieve_on_demand", None)):
            for hit in retrieve_fn(query, limit=eff_limit) or ():
                if isinstance(hit, Mapping):
                    raw_items.append(dict(hit))
                elif hasattr(hit, "memory") and hasattr(hit.memory, "to_dict"):
                    d = dict(hit.memory.to_dict())
                    if hasattr(hit, "score"):
                        d["score"] = round(float(hit.score), 4)
                    raw_items.append(d)
        filtered = [item for item in raw_items if not _is_blocked_record(item)]
        self.put_cached(query, filtered, workspace_root=workspace_root, limit=eff_limit, now=now)
        return filtered

    def filter_invalidated_results(
        self, results: Sequence[Mapping[str, Any]], *, superseded_ids: set[Any] | Sequence[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Drop results that match superseded IDs or carry deleted/superseded/valid_to flags."""
        sup_set = set(superseded_ids) if superseded_ids else set()
        kept: list[dict[str, Any]] = []
        dropped = 0
        for raw in results:
            if not isinstance(raw, Mapping):
                continue
            rid = _item_id(raw)
            if (rid is not None and rid in sup_set) or _is_blocked_record(raw):
                dropped += 1
            else:
                kept.append(dict(raw))
        if dropped:
            with self._lock:
                self._stats["superseded_filtered"] += dropped
        return kept

    def get_stats(self) -> dict[str, Any]:
        """Return a snapshot of cache and invalidation telemetry counters."""
        with self._lock:
            return {**self._stats, "cache_entries": len(self._cache)}


def invalidate_on_recall(
    engine_or_store: Any = None, *, query: str = "", recall_results: Sequence[Mapping[str, Any]] | None = None,
    workspace_root: Path | str | None = None, now: datetime | float | None = None, force_sweep: bool = False,
) -> dict[str, Any]:
    """Module-level recall invalidation hook that never raises on store errors."""
    now_ts = _normalize_timestamp(now)
    sibling = getattr(engine_or_store, "_memory_sibling", None) if engine_or_store is not None else None
    if not isinstance(sibling, MemoryStoreSibling):
        if engine_or_store is None:
            sibling = MemoryStoreSibling()
        else:
            with _SIBLING_LOCK:
                sibling = _SIBLING_BY_OWNER.get(engine_or_store)
                if sibling is None:
                    store = getattr(engine_or_store, "_memory_store", engine_or_store)
                    sibling = MemoryStoreSibling(memory_store=store)
                    try:
                        _SIBLING_BY_OWNER[engine_or_store] = sibling
                    except TypeError:
                        pass
    try:
        return sibling.invalidate_on_recall(
            query=query, recall_results=recall_results, workspace_root=workspace_root, now=now_ts, force_sweep=force_sweep,
        )
    except Exception as exc:
        logger.debug("invalidate_on_recall failed safely: %s", exc)
        return {
            "ok": False, "invalidated": False, "reason": "error", "error": f"{type(exc).__name__}: {exc}",
            "evicted_cache_entries": 0, "expired_open_loops": 0, "superseded_ids": [],
            "query_tokens": _tokenize_query(query),
            "store_attached": getattr(sibling, "_memory_store", None) is not None, "timestamp": now_ts,
        }
