"""Thin eviction hook wired into HybridBrain.retrieve_context()."""

from __future__ import annotations

from collections.abc import MutableMapping
import logging
from typing import Any

logger = logging.getLogger(__name__)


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
