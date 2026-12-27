"""Tests for MemoryEvictionHook and FailureAutopsyEngine pruning wiring."""

from __future__ import annotations

from pathlib import Path

from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.memory import MemoryStore
from core.memory_eviction_hook import MemoryEvictionHook


def _make_store(tmp_path: Path) -> MemoryStore:
    store = MemoryStore(db_path=tmp_path / "mem.db")
    store.initialize()
    return store


def test_evict_stale_open_loops_expires_old_and_prunes_tensions(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    now_ts = 1_700_000_000.0
    old_ts = now_ts - (20 * 86400.0)

    store.create_open_loop(
        topic="old follow-up",
        context_summary="Check old build error from weeks ago",
        source_type="user_chat",
        source_trust="user_explicit",
        priority=3,
        now=old_ts,
        unresolved_tension=0.1,
    )
    store.create_open_loop(
        topic="fresh follow-up",
        context_summary="Current task still active",
        source_type="user_chat",
        source_trust="user_explicit",
        priority=8,
        now=now_ts - 3600.0,
        unresolved_tension=0.15,
    )
    store.add_memory(
        category="facts",
        content="Minor unresolved note for tension pruning",
        importance=7,
        unresolved_tension=0.12,
    )

    hook = MemoryEvictionHook(memory_store=store, default_max_age_days=14)
    res = hook.evict_stale_open_loops(max_age_days=14, tension_threshold=0.25, now=now_ts)

    assert res["expired_open_loops"] == 1
    assert res["memories_tension_pruned"] == 1
    assert res["open_loops_tension_pruned"] == 1
    assert res["total_evicted"] == 3


def test_prune_zero_roi_islands_and_register_avoidance_rule(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    low_rec = store.add_memory(
        category="facts",
        content="stale scratch note about missing_widget",
        importance=2,
    )
    pinned_rec = store.add_memory(
        category="facts",
        content="critical pinned note about missing_widget",
        importance=1,
        pinned=True,
    )
    high_rec = store.add_memory(
        category="facts",
        content="important user preference unrelated to failure",
        importance=9,
    )

    autopsy = FailureAutopsyEngine()
    hook = MemoryEvictionHook(memory_store=store, autopsy_engine=autopsy, default_min_importance=2)
    res = hook.prune_zero_roi_islands(
        trigger_pattern="missing_widget",
        error_type="KeyError",
        tool_name="lookup_tool",
        negative_replay=True,
        register_avoidance=True,
    )

    assert low_rec.id in res["evicted_memory_ids"]
    assert pinned_rec.id not in res["evicted_memory_ids"]
    assert high_rec.id not in res["evicted_memory_ids"]
    assert res["evicted_count"] == 1
    assert res["avoidance_rule_id"] is not None
    assert res["avoidance_rule_id"].startswith("avoid_")
    assert hook.get_stats()["total_memories_evicted"] == 1
    assert hook.get_stats()["total_runs"] == 1


def test_record_avoidance_rule_triggers_eviction_only_on_negative_replay(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    stale_mem = store.add_memory(
        category="facts",
        content="low roi island cache entry bad_key_42",
        importance=1,
    )
    keep_mem = store.add_memory(
        category="facts",
        content="durable high priority fact",
        importance=9,
    )

    hook = MemoryEvictionHook(memory_store=store, default_min_importance=2)
    engine = FailureAutopsyEngine(memory_eviction_hook=hook)

    # Positive replay must NOT trigger zero-ROI eviction.
    pos_rule = engine.record_avoidance_rule(
        {"tool": "json_tool", "error": "KeyError: 'bad_key_42'"},
        replay_outcome="positive",
    )
    assert "memory_eviction" not in pos_rule.recall_trace
    assert hook.get_stats()["total_runs"] == 0

    # Negative replay MUST invoke prune_zero_roi_islands() and attach eviction trace.
    neg_rule = engine.record_avoidance_rule(
        {"tool": "json_tool", "error": "KeyError: 'bad_key_42'"},
        replay_outcome="negative",
    )
    eviction = neg_rule.recall_trace["memory_eviction"]
    assert stale_mem.id in eviction["evicted_memory_ids"]
    assert keep_mem.id not in eviction["evicted_memory_ids"]
    assert eviction["negative_replay"] is True
    assert hook.get_stats()["total_runs"] == 1
