from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core.memory import HashingEmbedder, MemoryStore
from core.recall import TemporalRecallEngine
from core.synapses import memory_store_sibling
from core.synapses.memory_store_sibling import MemoryStoreSibling, invalidate_on_recall
from core.synapses.recall_autopsy_hook import attach_recall_to_autopsy


def _make_memory_store(tmp_path: Path | None = None) -> MemoryStore:
    db_path: Path | str = ":memory:" if tmp_path is None else (tmp_path / "memory.db")
    store = MemoryStore(
        db_path=db_path,
        embedder=HashingEmbedder(dim=64),
    )
    store.initialize()
    return store


def test_sibling_ttl_cache_put_get_evict_expired() -> None:
    sib = MemoryStoreSibling(cache_ttl_s=30.0, max_cache_entries=2)
    base_ts = 1_000.0

    sib.put_cached("alpha beta", [{"id": 1, "content": "first"}], limit=5, now=base_ts)
    sib.put_cached("gamma delta", [{"id": 2, "content": "second"}], limit=5, now=base_ts + 10.0)

    # Normalized token order/case still hits cache
    hit = sib.get_cached("ALPHA beta!", limit=5, now=base_ts + 15.0)
    assert hit == [{"id": 1, "content": "first"}]

    # Adding a 3rd entry evicts the least-recently-used ("gamma delta")
    sib.put_cached("epsilon zeta", [{"id": 3, "content": "third"}], limit=5, now=base_ts + 20.0)
    assert sib.get_cached("gamma delta", limit=5, now=base_ts + 21.0) is None
    assert sib.get_cached("alpha beta", limit=5, now=base_ts + 25.0) is not None

    # At t=base_ts+35, "alpha beta" (stored at +0) is expired; "epsilon zeta" (stored at +20) is alive
    evicted = sib.evict_expired(now=base_ts + 35.0)
    assert evicted == 1
    assert sib.get_cached("alpha beta", limit=5, now=base_ts + 36.0) is None
    assert sib.get_cached("epsilon zeta", limit=5, now=base_ts + 36.0) == [{"id": 3, "content": "third"}]
    stats = sib.get_stats()
    assert stats["expired_evictions"] == 1
    assert stats["cache_hits"] >= 2


def test_invalidate_on_recall_refresh_cue_watermark_and_supersede(tmp_path: Path) -> None:
    store = _make_memory_store(tmp_path)
    try:
        m1 = store.add_memory("facts", "Preferred deployment port is 8080", provenance="user_explicit")
        sib = MemoryStoreSibling(memory_store=store, cache_ttl_s=120.0)
        now_dt = datetime.now(timezone.utc)

        # Prime cache and baseline watermark
        sib.put_cached("deployment port", [{"id": m1.id, "content": m1.content}], now=now_dt)
        r0 = sib.invalidate_on_recall("deployment port", now=now_dt)
        assert r0["ok"] is True
        assert r0["invalidated"] is False
        assert r0["reason"] == "clean"
        assert r0["store_attached"] is True

        # Explicit refresh cue invalidates and clears cache
        r_cue = sib.invalidate_on_recall("please refresh recall cache", now=now_dt + timedelta(seconds=1))
        assert r_cue["invalidated"] is True
        assert r_cue["reason"] == "explicit_refresh_cue"
        assert r_cue["evicted_cache_entries"] == 1

        # Supersede memory and verify watermark/superseded detection fires
        sib.put_cached("deployment port", [{"id": m1.id, "content": m1.content}], now=now_dt + timedelta(seconds=2))
        m2 = store.supersede_memory(m1.id, "Preferred deployment port is 9090", provenance="user_explicit")
        r_sup = sib.invalidate_on_recall(
            "deployment port",
            recall_results=[{"id": m1.id, "content": m1.content}, {"id": m2.id, "content": m2.content}],
            now=now_dt + timedelta(seconds=3),
        )
        assert r_sup["invalidated"] is True
        assert r_sup["reason"] == "superseded_memories_detected"
        assert m1.id in r_sup["superseded_ids"]
        assert r_sup["overlapping_superseded_ids"] == [m1.id]

        # Filtering drops the superseded record while keeping the replacement
        filtered = sib.filter_invalidated_results(
            [{"id": m1.id, "content": m1.content}, {"id": m2.id, "content": m2.content}],
            superseded_ids=r_sup["superseded_ids"],
        )
        assert [item["id"] for item in filtered] == [m2.id]
        assert sib.get_stats()["superseded_filtered"] == 1
    finally:
        store.close()


def test_invalidate_on_recall_stale_open_loop_sweep_interval() -> None:
    calls: list[float] = []

    class _LoopStore:
        def count_active_memories(self) -> int:
            return 3

        def expire_stale_open_loops(self, *, now: float | None = None) -> int:
            calls.append(float(now or 0.0))
            return 2

    sib = MemoryStoreSibling(memory_store=_LoopStore(), stale_loop_sweep_interval_s=300.0)
    r1 = sib.invalidate_on_recall("status check", now=1000.0)
    assert r1["expired_open_loops"] == 2
    assert r1["invalidated"] is True
    assert r1["reason"] == "stale_loops_expired"
    assert len(calls) == 1

    # Within interval: sweep skipped
    r2 = sib.invalidate_on_recall("status check", now=1100.0)
    assert r2["expired_open_loops"] == 0
    assert len(calls) == 1

    # force_sweep bypasses interval
    r3 = sib.invalidate_on_recall("status check", now=1120.0, force_sweep=True)
    assert r3["expired_open_loops"] == 2
    assert len(calls) == 2

    # After interval elapses: sweep runs again
    r4 = sib.invalidate_on_recall("status check", now=1450.0)
    assert r4["expired_open_loops"] == 2
    assert len(calls) == 3


def test_fetch_memory_context_filters_blocked_and_caches(tmp_path: Path) -> None:
    store = _make_memory_store(tmp_path)
    try:
        m1 = store.add_memory("facts", "SQLite WAL mode improves concurrent read latency", provenance="user_explicit")
        m_del = store.add_memory("facts", "SQLite deleted legacy note", provenance="user_explicit")
        store.forget_memory(m_del.id)

        sib = MemoryStoreSibling(memory_store=store, cache_ttl_s=60.0)
        first = sib.fetch_memory_context("SQLite WAL", limit=5, now=2000.0)
        assert any(item["id"] == m1.id for item in first)
        assert all(item["id"] != m_del.id for item in first)
        assert sib.get_stats()["cache_misses"] == 1

        # Second call returns cached result without touching store.search_memories
        with patch.object(store, "search_memories", side_effect=AssertionError("should hit cache")):
            second = sib.fetch_memory_context("SQLite WAL", limit=5, now=2010.0)
        assert second == first
        assert sib.get_stats()["cache_hits"] == 1
    finally:
        store.close()


def test_temporal_recall_engine_recall_and_search_invoke_hook(tmp_path: Path) -> None:
    store = _make_memory_store(tmp_path)
    engine = TemporalRecallEngine(db_path=tmp_path / "recall.db", memory_store=store)
    try:
        m1 = store.add_memory("facts", "Active workspace uses FastAPI", provenance="user_explicit")
        snap = engine.record_snapshot(
            "note",
            "FastAPI router latency trace note",
            app_name="VSCode",
            window_title="api.py",
        )

        # Call live recall()
        with patch.object(
            memory_store_sibling,
            "invalidate_on_recall",
            wraps=memory_store_sibling.invalidate_on_recall,
        ) as spy:
            hits = engine.recall("FastAPI latency", limit=5)
            assert spy.call_count == 1
        assert hits
        assert hits[0]["id"] == snap["id"]
        assert engine._last_invalidation_report["ok"] is True
        assert engine._last_invalidation_report["store_attached"] is True

        # search() delegates through recall()
        with patch.object(
            memory_store_sibling,
            "invalidate_on_recall",
            wraps=memory_store_sibling.invalidate_on_recall,
        ) as spy:
            search_hits = engine.search("refresh recall cache", limit=5)
            assert spy.call_count == 1
        assert isinstance(search_hits, list)
        assert engine._last_invalidation_report["reason"] == "explicit_refresh_cue"

        # Supersede memory with same numeric ID check via include_superseded toggle
        store.supersede_memory(m1.id, "Active workspace uses Starlette", provenance="user_explicit")
        with patch.object(
            memory_store_sibling,
            "invalidate_on_recall",
            return_value={
                "ok": True,
                "invalidated": True,
                "reason": "superseded_memories_detected",
                "superseded_ids": [snap["id"]],
            },
        ):
            filtered = engine.recall("FastAPI latency", limit=5, include_superseded=False)
            assert all(item["id"] != snap["id"] for item in filtered)
            included = engine.recall("FastAPI latency", limit=5, include_superseded=True)
            assert any(item["id"] == snap["id"] for item in included)
    finally:
        engine.close()
        store.close()


def test_recall_autopsy_hook_prefers_recall_and_preserves_query_context(tmp_path: Path) -> None:
    engine = TemporalRecallEngine(db_path=tmp_path / "autopsy_recall.db")
    try:
        engine.record_snapshot(
            "terminal",
            "pytest failed with KeyError: 'session_id' in auth_service",
            app_name="WindowsTerminal",
            window_title="auth_service",
        )
        trace = attach_recall_to_autopsy(
            {
                "signature_id": "sig001",
                "tool_name": "auth_service",
                "error_type": "KeyError",
                "trigger_pattern": "session_id",
                "normalized_message": "KeyError: 'session_id'",
            },
            recall_engine=engine,
            limit=3,
        )
        assert trace["status"] == "linked"
        assert trace["matched_count"] >= 1
        assert "invalidation_reason" in trace
        assert trace["invalidation_reason"] == engine._last_invalidation_report["reason"]
    finally:
        engine.close()

    # query_context still takes precedence when present
    class _QC:
        def query_context(self, query: str, *, limit: int = 3, since_hours: float = 168.0) -> list[dict[str, Any]]:
            return [{"id": 7, "kind": "note", "snippet": f"qc:{query}", "score": 0.8}]

        def recall(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            raise AssertionError("recall() should not be called when query_context() exists")

    qc_trace = attach_recall_to_autopsy(
        {"signature_id": "sig002", "tool_name": "tool_a", "error_type": "ValueError", "normalized_message": "bad input"},
        recall_engine=_QC(),
    )
    assert qc_trace["status"] == "linked"
    assert qc_trace["snapshots"][0]["snapshot_id"] == 7


def test_invalidate_on_recall_isolates_store_exceptions() -> None:
    class _BoomStore:
        def count_active_memories(self) -> int:
            raise RuntimeError("db locked")

        def expire_stale_open_loops(self, *, now: float | None = None) -> int:
            raise RuntimeError("cannot expire")

    report = invalidate_on_recall(_BoomStore(), query="check health")
    assert report["ok"] is False
    assert report["invalidated"] is False
    assert report["reason"] == "error"
    assert "db locked" in report["error"]
