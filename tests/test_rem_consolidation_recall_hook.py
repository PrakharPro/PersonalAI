"""Unit tests for REM consolidation superseding hook wired into TemporalRecallEngine.retrieve()."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.cognition import rem_consolidation_recall_hook
from core.recall import TemporalRecallEngine


def _iso_at(base: datetime, *, hours_ago: float = 0.0) -> str:
    return (base - timedelta(hours=hours_ago)).isoformat(timespec="milliseconds")


def test_filter_superseded_memories_drops_contradicted_facts() -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    memories = [
        {
            "id": 1,
            "kind": "note",
            "content": "api_port = 8080 for local dev server",
            "created_at": _iso_at(now, hours_ago=12.0),
            "score": 0.90,
        },
        {
            "id": 2,
            "kind": "note",
            "content": "api_port = 9000 for local dev server",
            "created_at": _iso_at(now, hours_ago=0.5),
            "score": 0.70,
        },
    ]

    filtered = rem_consolidation_recall_hook.filter_superseded_memories(memories, now=now)
    assert [m["id"] for m in filtered] == [2]
    assert filtered[0]["superseded"] is False
    assert filtered[0]["supersedes"] == [1]


def test_filter_superseded_memories_drops_missing_disk_paths(tmp_path: Path) -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core" / "active_mod.py").write_text("# exists\n", encoding="utf-8")

    memories = [
        {
            "id": 10,
            "kind": "note",
            "content": "Handler lives in core/removed_mod.py for routing",
            "created_at": _iso_at(now, hours_ago=2.0),
            "score": 0.85,
        },
        {
            "id": 11,
            "kind": "note",
            "content": "Handler lives in core/active_mod.py for routing",
            "created_at": _iso_at(now, hours_ago=3.0),
            "score": 0.75,
        },
    ]

    filtered = rem_consolidation_recall_hook.filter_superseded_memories(
        memories, workspace_root=tmp_path, now=now
    )
    assert [m["id"] for m in filtered] == [11]


def test_filter_superseded_memories_respects_explicit_supersede_markers() -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    memories = [
        {"id": 1, "content": "old flag true", "superseded": True, "created_at": _iso_at(now, hours_ago=1.0)},
        {"id": 2, "content": "old ref fact", "superseded_by": 99, "created_at": _iso_at(now, hours_ago=1.0)},
        {"id": 3, "content": "debunked claim", "status": "debunked", "created_at": _iso_at(now, hours_ago=1.0)},
        {
            "id": 4,
            "content": "metadata superseded claim",
            "metadata": {"superseded": True, "supersede_reason": "user_retracted"},
            "created_at": _iso_at(now, hours_ago=1.0),
        },
        {"id": 5, "content": "active verified fact", "created_at": _iso_at(now, hours_ago=1.0)},
    ]

    active_only = rem_consolidation_recall_hook.filter_superseded_memories(memories, now=now)
    assert [m["id"] for m in active_only] == [5]

    with_sup = rem_consolidation_recall_hook.filter_superseded_memories(
        memories, include_superseded=True, now=now
    )
    assert with_sup[0]["id"] == 5
    assert [m["id"] for m in with_sup[1:]] == [1, 2, 3, 4]
    assert all(m["superseded"] is True for m in with_sup[1:])
    assert with_sup[-1]["supersede_reason"] == "user_retracted"


def test_filter_superseded_memories_edge_cases_and_idempotency() -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    assert rem_consolidation_recall_hook.filter_superseded_memories([], now=now) == []

    # Non-mapping entries ignored safely; prior cluster/ranking metadata preserved.
    prior_marker = {
        "consolidated": True,
        "salience": 0.62,
        "freshness": 0.95,
        "stale": False,
        "cluster_size": 3,
        "causal_slots": 3,
        "supersedes_count": 0,
        "signals_count": 1,
    }
    consolidated = [
        "not-a-mapping",
        {
            "id": 42,
            "kind": "terminal",
            "content": "gateway timeout resolved by raising pool limit",
            "created_at": _iso_at(now, hours_ago=0.5),
            "score": 1.12,
            "base_score": 0.78,
            "rem_boost": 0.34,
            "cluster_size": 3,
            "source_ids": [40, 41, 42],
            "rem_marker": prior_marker,
            "rem_consolidated": True,
            "rem_salience": 0.62,
            "rem_freshness": 0.95,
            "causal": {"symptom": "timeout", "root_cause": "pool exhausted", "fix": "raised limit"},
            "causal_summary": "timeout -> pool exhausted -> raised limit",
            "unique_signals": ["ERR_POOL_EXHAUSTED"],
        },
    ]

    result = rem_consolidation_recall_hook.filter_superseded_memories(consolidated, now=now)  # type: ignore[arg-type]
    assert len(result) == 1
    item = result[0]
    assert item["id"] == 42
    assert item["cluster_size"] == 3
    assert item["source_ids"] == [40, 41, 42]
    assert item["score"] == 1.12
    assert item["base_score"] == 0.78
    assert item["rem_boost"] == 0.34
    assert item["rem_consolidated"] is True
    assert item["rem_salience"] == 0.62
    assert item["causal_summary"] == "timeout -> pool exhausted -> raised limit"
    assert item["unique_signals"] == ["ERR_POOL_EXHAUSTED"]


def test_filter_superseded_memories_include_superseded_deduplicates_ids() -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    memories = [
        {
            "id": 100,
            "kind": "note",
            "content": "db_host = old.internal for billing service",
            "created_at": _iso_at(now, hours_ago=5.0),
        },
        {
            "id": 101,
            "kind": "note",
            "content": "db_host = new.internal for billing service",
            "created_at": _iso_at(now, hours_ago=0.5),
        },
    ]

    with_sup = rem_consolidation_recall_hook.filter_superseded_memories(
        memories, include_superseded=True, now=now
    )
    ids = [m["id"] for m in with_sup]
    assert ids == [101, 100]
    assert len(ids) == len(set(ids))


def test_temporal_recall_engine_retrieve_and_search_invoke_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core" / "live_service.py").write_text("# active\n", encoding="utf-8")

    eng = TemporalRecallEngine(tmp_path / "recall_hook.db", workspace_root=tmp_path)
    try:
        stale_path = eng.record_snapshot(
            "note",
            "billing retry policy in core/obsolete_service.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=2.0),
            dedup_window_s=0.0,
        )
        old_claim = eng.record_snapshot(
            "note",
            "retry_mode = legacy in core/live_service.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=4.0),
            dedup_window_s=0.0,
        )
        new_claim = eng.record_snapshot(
            "note",
            "retry_mode = adaptive in core/live_service.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=0.5),
            dedup_window_s=0.0,
        )

        calls: list[int] = []
        orig_filter = rem_consolidation_recall_hook.filter_superseded_memories

        def _spy_filter(memories, **kwargs):
            calls.append(len(memories))
            return orig_filter(memories, **kwargs)

        monkeypatch.setattr(rem_consolidation_recall_hook, "filter_superseded_memories", _spy_filter)

        # retrieve() filters superseded records by default
        hits = eng.retrieve("retry_mode billing retry policy", since_hours=48.0, limit=10, now=now)
        assert len(calls) == 1
        hit_ids = {h["id"] for h in hits}
        assert new_claim["id"] in hit_ids
        assert old_claim["id"] not in hit_ids
        assert stale_path["id"] not in hit_ids

        # retrieve() with consolidate=False still filters via the hook
        raw_hits = eng.retrieve(
            "retry_mode billing retry policy",
            since_hours=48.0,
            limit=10,
            consolidate=False,
            now=now,
        )
        assert len(calls) == 2
        raw_ids = {h["id"] for h in raw_hits}
        assert new_claim["id"] in raw_ids
        assert old_claim["id"] not in raw_ids
        assert stale_path["id"] not in raw_ids

        # retrieve() with empty query also filters superseded snapshots
        timeline_hits = eng.retrieve("", since_hours=48.0, limit=10, now=now)
        assert len(calls) == 3
        tl_ids = {h["id"] for h in timeline_hits}
        assert new_claim["id"] in tl_ids
        assert old_claim["id"] not in tl_ids
        assert stale_path["id"] not in tl_ids

        # search() routes through retrieve() and honors include_superseded=True
        all_hits = eng.search(
            "retry_mode billing retry policy",
            since_hours=48.0,
            limit=10,
            include_superseded=True,
        )
        assert len(calls) == 4
        all_ids = {h["id"] for h in all_hits}
        assert {new_claim["id"], old_claim["id"], stale_path["id"]}.issubset(all_ids)
    finally:
        eng.close()


def test_search_threads_workspace_root_and_now_through_retrieve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    other_ws = tmp_path / "other_ws"
    (other_ws / "core").mkdir(parents=True)
    (other_ws / "core" / "live_target.py").write_text("# active\n", encoding="utf-8")

    eng = TemporalRecallEngine(tmp_path / "search_thread.db", workspace_root=tmp_path)
    try:
        stale = eng.record_snapshot(
            "note",
            "target handler in core/deleted_target.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=1.0),
            dedup_window_s=0.0,
        )
        live = eng.record_snapshot(
            "note",
            "target handler in core/live_target.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=2.0),
            dedup_window_s=0.0,
        )

        seen_kwargs: list[dict[str, object]] = []
        orig_filter = rem_consolidation_recall_hook.filter_superseded_memories

        def _spy_filter(memories, **kwargs):
            seen_kwargs.append(dict(kwargs))
            return orig_filter(memories, **kwargs)

        monkeypatch.setattr(rem_consolidation_recall_hook, "filter_superseded_memories", _spy_filter)

        hits = eng.search("target handler", workspace_root=other_ws, now=now, since_hours=24.0, limit=10)
        assert [h["id"] for h in hits] == [live["id"]]
        assert stale["id"] not in {h["id"] for h in hits}
        assert len(seen_kwargs) == 1
        assert seen_kwargs[0]["workspace_root"] == other_ws
        assert seen_kwargs[0]["now"] == now
    finally:
        eng.close()


def test_live_recall_hook_and_autopsy_hook_filter_superseded_memories(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from core.rag import live_recall_hook
    from core.synapses import recall_autopsy_hook

    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core" / "live_mod.py").write_text("# active\n", encoding="utf-8")

    eng = TemporalRecallEngine(tmp_path / "callers.db", workspace_root=tmp_path)
    try:
        stale = eng.record_snapshot(
            "note",
            "worker_mode = deprecated in core/live_mod.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=5.0),
            dedup_window_s=0.0,
        )
        live = eng.record_snapshot(
            "note",
            "worker_mode = active_v2 in core/live_mod.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=0.5),
            dedup_window_s=0.0,
        )
        brain = SimpleNamespace(_recall_engine=eng, _context_cache=None, stats={})

        # Query path in live_recall_hook uses engine.retrieve()
        q_res = live_recall_hook.warm_temporal_cache(
            brain, query="worker_mode", workspace_path=str(tmp_path), since_hours=48.0, limit=5
        )
        q_ids = {item["id"] for item in q_res["items"]}
        assert live["id"] in q_ids
        assert stale["id"] not in q_ids

        # Empty-query timeline path in live_recall_hook calls filter_superseded_memories()
        tl_res = live_recall_hook.warm_temporal_cache(
            brain, query="", workspace_path=str(tmp_path), since_hours=48.0, limit=5
        )
        tl_ids = {item["id"] for item in tl_res["items"]}
        assert live["id"] in tl_ids
        assert stale["id"] not in tl_ids

        # recall_autopsy_hook prefers engine.retrieve() and excludes superseded facts
        trace = recall_autopsy_hook.attach_recall_to_autopsy(
            {
                "signature_id": "sig-001",
                "tool_name": "worker_tool",
                "error_type": "RuntimeError",
                "trigger_pattern": "worker_mode",
                "normalized_message": "worker_mode mismatch",
            },
            recall_engine=eng,
            limit=5,
            since_hours=48.0,
        )
        snap_ids = {s["snapshot_id"] for s in trace["snapshots"]}
        assert live["id"] in snap_ids
        assert stale["id"] not in snap_ids
    finally:
        eng.close()
