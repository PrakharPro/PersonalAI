"""Bounded LRU + TTL live chat context cache hook for TokenOptimizer and HybridBrain."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import MutableMapping, Sequence
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any

logger = logging.getLogger("desktop_friend.token_cache_hook")

_WS_RE = re.compile(r"\s+")
_REFRESH_CUE_RE = re.compile(
    r"\b(?:refresh|reload|re-?index|invalidate)\b.{0,40}\b(?:context|cache|codebase|docs?|memory)\b",
    re.IGNORECASE,
)


def _norm_str(value: Any) -> str:
    return _WS_RE.sub(" ", str(value or "").strip())


def _bump_stat(brain: Any, key: str, delta: int = 1) -> None:
    stats = getattr(brain, "stats", None)
    if delta and isinstance(stats, MutableMapping):
        stats[key] = int(stats.get(key, 0)) + delta


def _elapsed_ms(started: float) -> float:
    return round(max(0.0, (time.perf_counter() - started) * 1000.0), 4)


def _estimate_tokens(lines: Sequence[str]) -> int:
    total_chars = sum(len(str(line or "")) for line in lines)
    return max(1, total_chars // 4) if total_chars > 0 else 0


@dataclass(frozen=True, slots=True)
class CachedContextEntry:
    key: str
    lines: tuple[str, ...]
    rag_lines: tuple[str, ...]
    temporal_lines: tuple[str, ...]
    est_tokens: int
    workspace_path: str
    thread_id: str
    mode: str
    memory_epoch: int
    created_at: float
    expires_at: float


class LiveChatContextCache:
    """Thread-safe bounded LRU + TTL cache for live chat recalled context."""

    def __init__(self, max_entries: int = 128, *, default_ttl_seconds: float = 300.0) -> None:
        self._max_entries = max(1, int(max_entries))
        self._default_ttl_seconds = max(1.0, float(default_ttl_seconds))
        self._entries: OrderedDict[str, CachedContextEntry] = OrderedDict()
        self._lock = threading.RLock()
        self._memory_epoch = 0
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._evictions = 0
        self._est_tokens_saved = 0
        self._total_hit_latency_ms = 0.0

    @staticmethod
    def make_key(
        query: str, *, workspace_path: str | Path | None = "",
        thread_id: str = "default", mode: str = "banter", scope: str = "live_chat",
    ) -> str:
        parts = (
            _norm_str(scope).casefold() or "live_chat",
            _norm_str(mode).casefold() or "banter",
            _norm_str(thread_id) or "default",
            _norm_str(workspace_path).replace("\\", "/").casefold(),
            _norm_str(query).casefold(),
        )
        hasher = hashlib.blake2b(digest_size=16)
        for part in parts:
            hasher.update(part.encode("utf-8", errors="replace"))
            hasher.update(b"\x1e")
        return hasher.hexdigest()

    def get(self, key: str, *, now: float | None = None) -> CachedContextEntry | None:
        started = time.perf_counter()
        cur_now = float(now if now is not None else time.time())
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            if entry.expires_at <= cur_now or entry.memory_epoch != self._memory_epoch:
                self._entries.pop(key, None)
                self._misses += 1
                self._evictions += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            self._est_tokens_saved += entry.est_tokens
            self._total_hit_latency_ms += _elapsed_ms(started)
            return entry

    def put(
        self, key: str, lines: Sequence[str], *, rag_lines: Sequence[str] = (),
        temporal_lines: Sequence[str] = (), workspace_path: str | Path | None = "",
        thread_id: str = "default", mode: str = "banter",
        ttl_seconds: float | None = None, now: float | None = None,
    ) -> CachedContextEntry:
        cur_now = float(now if now is not None else time.time())
        ttl = self._default_ttl_seconds if ttl_seconds is None else max(0.0, float(ttl_seconds))
        clean = lambda seq: tuple(s for s in (_norm_str(x) for x in seq) if s)  # noqa: E731
        clean_lines = clean(lines)
        with self._lock:
            entry = CachedContextEntry(
                key=key, lines=clean_lines, rag_lines=clean(rag_lines),
                temporal_lines=clean(temporal_lines), est_tokens=_estimate_tokens(clean_lines),
                workspace_path=_norm_str(workspace_path).replace("\\", "/"),
                thread_id=_norm_str(thread_id) or "default",
                mode=_norm_str(mode).casefold() or "banter",
                memory_epoch=self._memory_epoch, created_at=cur_now, expires_at=cur_now + ttl,
            )
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
                self._evictions += 1
            return entry

    def invalidate(
        self, *, workspace_path: str | Path | None = None,
        thread_id: str | None = None, reason: str = "memory_write",
    ) -> int:
        _ = reason
        norm_ws = _norm_str(workspace_path).replace("\\", "/").casefold() if workspace_path else ""
        norm_tid = _norm_str(thread_id) if thread_id else ""
        with self._lock:
            self._memory_epoch += 1
            if not norm_ws and not norm_tid:
                removed = len(self._entries)
                self._entries.clear()
                self._invalidations += removed
                return removed
            to_drop = [
                k for k, e in self._entries.items()
                if (norm_ws and e.workspace_path.casefold() == norm_ws)
                or (norm_tid and e.thread_id == norm_tid)
            ]
            for k in to_drop:
                self._entries.pop(k, None)
            self._invalidations += len(to_drop)
            return len(to_drop)

    def clear(self) -> int:
        with self._lock:
            removed = len(self._entries)
            self._entries.clear()
            self._memory_epoch += 1
            return removed

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self._hits + self._misses
            return {
                "entries": len(self._entries),
                "max_entries": self._max_entries,
                "hits": self._hits,
                "misses": self._misses,
                "invalidations": self._invalidations,
                "evictions": self._evictions,
                "hit_rate": round(self._hits / total, 4) if total > 0 else 0.0,
                "est_tokens_saved": self._est_tokens_saved,
                "avg_hit_latency_ms": round(self._total_hit_latency_ms / self._hits, 4) if self._hits > 0 else 0.0,
                "memory_epoch": self._memory_epoch,
            }


def resolve_token_cache(
    brain: Any = None, token_optimizer: Any = None, *, create_if_missing: bool = True,
) -> LiveChatContextCache | None:
    """Resolve the active LiveChatContextCache from token_optimizer or brain."""
    for cand in (
        getattr(token_optimizer, "context_cache", None) if token_optimizer is not None else None,
        getattr(brain, "_token_context_cache", None) if brain is not None else None,
        getattr(getattr(brain, "_token_optimizer", None), "context_cache", None) if brain is not None else None,
    ):
        if isinstance(cand, LiveChatContextCache):
            return cand
    if not create_if_missing:
        return None
    cache = LiveChatContextCache()
    if brain is not None:
        try:
            setattr(brain, "_token_context_cache", cache)
        except Exception:
            pass
    return cache


def merge_cached_context_lines(
    existing: Sequence[str], additions: Sequence[str], *, max_items: int = 10,
) -> tuple[str, ...]:
    """Append unique cached context lines while preserving existing memories."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in existing or ():
        if txt := _norm_str(raw):
            out.append(txt)
            seen.add(txt.casefold())
    cap = max(0, int(max_items))
    for raw in additions or ():
        if len(out) >= cap:
            break
        txt = _norm_str(raw)
        if txt and (key := txt.casefold()) not in seen:
            seen.add(key)
            out.append(txt)
    return tuple(out)


def _ctx_meta(context: Any, mode: str) -> tuple[str, str, str]:
    ws = _norm_str(getattr(context, "workspace_path", "") if context is not None else "")
    tid = _norm_str(getattr(context, "thread_id", "default") if context is not None else "default") or "default"
    return ws, tid, _norm_str(mode).casefold() or "banter"


def invalidate_on_memory_write(
    brain: Any = None, *, token_optimizer: Any = None,
    workspace_path: str | Path | None = None, thread_id: str | None = None,
    reason: str = "memory_write",
) -> int:
    """Invalidate live chat cached context entries on memory writes or cache resets."""
    cache = resolve_token_cache(brain, token_optimizer, create_if_missing=False)
    if cache is None:
        return 0
    try:
        removed = cache.invalidate(workspace_path=workspace_path, thread_id=thread_id, reason=reason)
    except Exception:
        logger.debug("token_cache_hook invalidation failed", exc_info=True)
        return 0
    if removed > 0:
        _bump_stat(brain, "token_context_cache_invalidations", removed)
    return removed


def get_cached_context(
    brain: Any, *, user_text: str = "", context: Any = None, mode: str = "banter",
    is_user_reply: bool = True, privacy_mode: bool = False,
    isolated: bool = False, token_optimizer: Any = None,
) -> dict[str, Any]:
    """Look up cached live chat context prior to running RAG/temporal recall."""
    started = time.perf_counter()
    clean_query = _norm_str(user_text)
    miss: dict[str, Any] = {
        "hit": False, "skipped": True, "lines": (), "rag_lines": (),
        "temporal_lines": (), "est_tokens_saved": 0, "key": "",
    }
    if brain is None or not is_user_reply or privacy_mode or isolated or not clean_query:
        return {**miss, "latency_ms": _elapsed_ms(started)}
    ws, tid, eff_mode = _ctx_meta(context, mode)
    if _REFRESH_CUE_RE.search(clean_query):
        invalidate_on_memory_write(
            brain, token_optimizer=token_optimizer, workspace_path=ws or None,
            thread_id=tid, reason="refresh_cue",
        )
        return {**miss, "skipped": False, "refreshed": True, "latency_ms": _elapsed_ms(started)}
    cache = resolve_token_cache(brain, token_optimizer, create_if_missing=True)
    if cache is None:
        return {**miss, "latency_ms": _elapsed_ms(started)}
    key = cache.make_key(clean_query, workspace_path=ws, thread_id=tid, mode=eff_mode)
    entry = cache.get(key)
    elapsed = _elapsed_ms(started)
    if entry is not None:
        _bump_stat(brain, "token_context_cache_hits", 1)
        _bump_stat(brain, "token_context_cache_tokens_saved", entry.est_tokens)
        return {
            "hit": True, "skipped": False, "lines": entry.lines,
            "rag_lines": entry.rag_lines, "temporal_lines": entry.temporal_lines,
            "est_tokens_saved": entry.est_tokens, "latency_ms": elapsed,
            "key": key, "cache_stats": cache.stats(),
        }
    _bump_stat(brain, "token_context_cache_misses", 1)
    return {**miss, "skipped": False, "latency_ms": elapsed, "key": key}


def store_cached_context(
    brain: Any, *, user_text: str, lines: Sequence[str],
    rag_lines: Sequence[str] = (), temporal_lines: Sequence[str] = (),
    context: Any = None, mode: str = "banter",
    token_optimizer: Any = None, ttl_seconds: float = 300.0,
) -> dict[str, Any]:
    """Store newly retrieved live chat context lines into the cache."""
    clean_query = _norm_str(user_text)
    if brain is None or not clean_query or not lines:
        return {"stored": False, "key": "", "est_tokens": 0}
    cache = resolve_token_cache(brain, token_optimizer, create_if_missing=True)
    if cache is None:
        return {"stored": False, "key": "", "est_tokens": 0}
    ws, tid, eff_mode = _ctx_meta(context, mode)
    key = cache.make_key(clean_query, workspace_path=ws, thread_id=tid, mode=eff_mode)
    entry = cache.put(
        key, lines, rag_lines=rag_lines, temporal_lines=temporal_lines,
        workspace_path=ws, thread_id=tid, mode=eff_mode, ttl_seconds=ttl_seconds,
    )
    return {"stored": True, "key": key, "est_tokens": entry.est_tokens}
