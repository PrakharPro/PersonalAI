from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from core.brain import BrainConfig, HybridBrain, HybridContextCache
from core.memory_eviction_hook import invalidate_on_recall


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _StubIndexer:
    def __init__(self, hits: list[dict[str, Any]]) -> None:
        self.hits = list(hits)
        self.calls: list[tuple[str, str]] = []
        self.version = 1

    def search(
        self,
        query: str,
        *,
        scope: str = "workspace",
        workspace_path: str | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        self.calls.append((query, scope))
        return [dict(h) for h in self.hits[:top_k]]


def test_invalidate_on_recall_evicts_expired_and_updates_stats() -> None:
    clock = _FakeClock(10.0)
    cache = HybridContextCache(max_entries=8, ttl_s=15.0, similarity_threshold=0.9, monotonic_clock=clock)
    cache.put("stale query", [{"path": "old.py", "snippet": "old"}], scope="workspace", top_k=3)

    clock.advance(10.0)
    cache.put("fresh query", [{"path": "new.py", "snippet": "new"}], scope="workspace", top_k=3)

    clock.advance(6.0)  # stale age=16s (expired), fresh age=6s (alive)
    stats: dict[str, int] = {}
    evicted = invalidate_on_recall(cache, stats=stats)

    assert evicted == 1
    assert stats["rag_cache_expired_evictions"] == 1
    assert cache.get_stats()["entries"] == 1
    assert cache.has_exact("stale query", scope="workspace", top_k=3) is False
    assert cache.has_exact("fresh query", scope="workspace", top_k=3) is True


def test_invalidate_on_recall_handles_missing_or_failing_cache() -> None:
    stats: dict[str, int] = {}
    assert invalidate_on_recall(None, stats=stats) == 0
    assert invalidate_on_recall(object(), stats=stats) == 0

    class _BoomCache:
        def evict_expired(self) -> int:
            raise RuntimeError("boom")

    assert invalidate_on_recall(_BoomCache(), stats=stats) == 0
    assert stats == {}


@pytest.mark.asyncio
async def test_retrieve_context_invokes_evict_expired_before_lookup() -> None:
    clock = _FakeClock(50.0)
    cfg = BrainConfig(rag_cache_enabled=True, rag_cache_ttl_s=10.0, rag_cache_max_entries=8)
    brain = HybridBrain(config=cfg)
    brain._context_cache = HybridContextCache(
        max_entries=8,
        ttl_s=10.0,
        similarity_threshold=0.9,
        monotonic_clock=clock,
    )

    indexer = _StubIndexer([{"path": "a.py", "snippet": "v1"}])
    # Prime stale entry at t=50
    hits1, r1 = await brain.retrieve_context("alpha topic", indexer=indexer, scope="workspace", top_k=3)
    assert r1.hit is False
    assert hits1[0]["snippet"] == "v1"

    # Prime fresh entry at t=58
    clock.advance(8.0)
    indexer.hits = [{"path": "b.py", "snippet": "fresh"}]
    hits2, r2 = await brain.retrieve_context("beta topic", indexer=indexer, scope="workspace", top_k=3)
    assert r2.hit is False
    assert hits2[0]["snippet"] == "fresh"

    # Advance so alpha is expired (age=12s) while beta is still alive (age=4s)
    clock.advance(4.0)
    indexer.hits = [{"path": "a.py", "snippet": "v2"}]

    call_order: list[str] = []
    orig_evict = brain._context_cache.evict_expired
    orig_lookup = brain._context_cache.lookup

    def _spy_evict() -> int:
        call_order.append("evict_expired")
        return orig_evict()

    def _spy_lookup(*args: Any, **kwargs: Any) -> Any:
        call_order.append("lookup")
        return orig_lookup(*args, **kwargs)

    with (
        patch.object(brain._context_cache, "evict_expired", side_effect=_spy_evict),
        patch.object(brain._context_cache, "lookup", side_effect=_spy_lookup),
    ):
        # Expired query must trigger eviction before lookup and fetch fresh v2
        hits_alpha, r_alpha = await brain.retrieve_context("alpha topic", indexer=indexer, scope="workspace", top_k=3)
        assert call_order[:2] == ["evict_expired", "lookup"]
        assert r_alpha.hit is False
        assert hits_alpha[0]["snippet"] == "v2"
        assert brain.stats["rag_cache_expired_evictions"] == 1

        # Fresh non-expired entry must still hit cache
        hits_beta, r_beta = await brain.retrieve_context("beta topic", indexer=indexer, scope="workspace", top_k=3)
        assert r_beta.hit is True
        assert hits_beta[0]["snippet"] == "fresh"
        assert brain.stats["rag_cache_expired_evictions"] == 1


@pytest.mark.asyncio
async def test_retrieve_context_skips_eviction_when_cache_inactive() -> None:
    cfg = BrainConfig(rag_cache_enabled=True, rag_cache_ttl_s=10.0, rag_cache_max_entries=8)
    brain = HybridBrain(config=cfg)
    indexer = _StubIndexer([{"path": "a.py", "snippet": "v1"}])

    with patch.object(brain._context_cache, "evict_expired") as mock_evict:
        hits, res = await brain.retrieve_context(
            "alpha topic",
            indexer=indexer,
            scope="workspace",
            top_k=3,
            use_cache=False,
        )
        assert res.hit is False
        assert hits[0]["snippet"] == "v1"
        mock_evict.assert_not_called()

    brain_off = HybridBrain(config=BrainConfig(rag_cache_enabled=False, rag_cache_max_entries=8))
    with patch.object(brain_off._context_cache, "evict_expired") as mock_evict_off:
        hits_off, res_off = await brain_off.retrieve_context(
            "alpha topic",
            indexer=indexer,
            scope="workspace",
            top_k=3,
            use_cache=True,
        )
        assert res_off.hit is False
        assert hits_off[0]["snippet"] == "v1"
        mock_evict_off.assert_not_called()

