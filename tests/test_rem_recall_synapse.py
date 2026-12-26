"""Deterministic tests for REM consolidation markers and TemporalRecallEngine wiring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.cognition.memory_consolidation import consolidate_and_supersede
from core.rag import rem_recall_synapse
from core.recall import TemporalRecallEngine


def _iso_at(base: datetime, *, hours_ago: float = 0.0) -> str:
    return (base - timedelta(hours=hours_ago)).isoformat(timespec="milliseconds")


def test_consolidation_attaches_rem_markers_for_episodes_and_stale_records(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core/live_cache.py").write_text("# active\n", encoding="utf-8")

    records = [
        {
            "id": 1,
            "kind": "terminal",
            "content": "redis cache timeout error 503 during peak burst login; symptom: redis cache timeout 503",
            "created_at": _iso_at(now, hours_ago=2.0),
            "score": 0.72,
        },
        {
            "id": 2,
            "kind": "terminal",
            "content": "redis cache timeout error 503 during peak burst login; root_cause: pool exhausted",
            "created_at": _iso_at(now, hours_ago=1.5),
            "score": 0.74,
        },
        {
            "id": 3,
            "kind": "terminal",
            "content": "redis cache timeout error 503 during peak burst login; fix: raised pool limit 64",
            "created_at": _iso_at(now, hours_ago=1.0),
            "score": 0.76,
        },
        {
            "id": 4,
            "kind": "note",
            "content": "cache_backend = old_memcached for core/live_cache.py",
            "created_at": _iso_at(now, hours_ago=24.0),
            "score": 0.70,
        },
        {
            "id": 5,
            "kind": "note",
            "content": "cache_backend = redis_cluster for core/live_cache.py",
            "created_at": _iso_at(now, hours_ago=0.5),
            "score": 0.71,
        },
        {
            "id": 6,
            "kind": "note",
            "content": "stale note pointing at core/deleted_cache.py",
            "created_at": _iso_at(now, hours_ago=10.0),
            "score": 0.80,
        },
    ]

    report = consolidate_and_supersede(records, workspace_root=tmp_path, include_superseded=True, now=now)
    by_id = {r["id"]: r for r in report["records"]}

    cluster_rec = by_id[3]
    assert cluster_rec["cluster_size"] == 3
    assert cluster_rec["rem_consolidated"] is True
    assert cluster_rec["rem_marker"]["consolidated"] is True
    assert cluster_rec["rem_marker"]["salience"] > 0.0
    assert cluster_rec["rem_marker"]["freshness"] > 0.9

    new_fact = by_id[5]
    assert new_fact["rem_consolidated"] is True
    assert new_fact["rem_marker"]["supersedes_count"] == 1
    assert new_fact["rem_marker"]["salience"] > 0.0

    stale_rec = by_id[6]
    assert stale_rec["superseded"] is True
    assert stale_rec["rem_consolidated"] is False
    assert stale_rec["rem_salience"] == 0.0
    assert stale_rec["rem_marker"]["stale"] is True


def test_surface_consolidated_recall_outranks_stale_chunks() -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    candidates = [
        {
            "id": 10,
            "kind": "note",
            "content": "Generic old note mentioning redis cache latency.",
            "created_at": _iso_at(now, hours_ago=140.0),
            "score": 0.82,
        },
        {
            "id": 21,
            "kind": "terminal",
            "content": "redis cache latency spike error 503 during peak login burst; symptom: redis cache timeout",
            "created_at": _iso_at(now, hours_ago=1.4),
            "score": 0.70,
        },
        {
            "id": 22,
            "kind": "terminal",
            "content": "redis cache latency spike error 503 during peak login burst; root_cause: pool exhausted",
            "created_at": _iso_at(now, hours_ago=1.2),
            "score": 0.71,
        },
        {
            "id": 23,
            "kind": "terminal",
            "content": "redis cache latency spike error 503 during peak login burst; fix: doubled pool limit",
            "created_at": _iso_at(now, hours_ago=1.0),
            "score": 0.72,
        },
    ]

    ranked = rem_recall_synapse.surface_consolidated_recall(
        candidates,
        query="redis cache latency",
        now=now,
    )
    assert len(ranked) == 2
    top = ranked[0]
    stale = ranked[1]
    assert top["id"] in {21, 22, 23}
    assert top["rem_consolidated"] is True
    assert top["rem_boost"] > 0.0
    assert stale["id"] == 10
    assert stale["rem_consolidated"] is False
    assert top["score"] > stale["score"]


def test_temporal_recall_engine_retrieve_context_calls_rem_synapse_and_ranks_consolidated_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    eng = TemporalRecallEngine(tmp_path / "recall.db", workspace_root=tmp_path)
    try:
        stale = eng.record_snapshot(
            "note",
            "gateway retry storm note mentioning gateway retry storm metrics",
            app_name="Notepad",
            created_at=_iso_at(now, hours_ago=144.0),
            dedup_window_s=0.0,
        )
        ep1 = eng.record_snapshot(
            "terminal",
            "gateway retry storm error 502 during peak traffic burst; symptom: gateway retry storm timeout",
            app_name="Terminal",
            created_at=_iso_at(now, hours_ago=1.5),
            dedup_window_s=0.0,
        )
        ep2 = eng.record_snapshot(
            "terminal",
            "gateway retry storm error 502 during peak traffic burst; root_cause: jitter missing",
            app_name="Terminal",
            created_at=_iso_at(now, hours_ago=1.2),
            dedup_window_s=0.0,
        )
        ep3 = eng.record_snapshot(
            "terminal",
            "gateway retry storm error 502 during peak traffic burst; fix: enabled jitter backoff",
            app_name="Terminal",
            created_at=_iso_at(now, hours_ago=1.0),
            dedup_window_s=0.0,
        )

        calls: list[int] = []
        orig_surface = rem_recall_synapse.surface_consolidated_recall

        def _spy_surface(*args, **kwargs):
            calls.append(len(args[0]) if args else 0)
            return orig_surface(*args, **kwargs)

        monkeypatch.setattr(rem_recall_synapse, "surface_consolidated_recall", _spy_surface)

        hits = eng.retrieve_context("gateway retry storm", since_hours=240.0, limit=10, now=now)
        assert len(calls) == 1
        assert calls[0] == 4
        assert len(hits) == 2

        top = hits[0]
        assert top["id"] in {ep1["id"], ep2["id"], ep3["id"]}
        assert top["cluster_size"] == 3
        assert top["rem_consolidated"] is True
        assert top["rem_boost"] > 0.0
        assert hits[1]["id"] == stale["id"]
        assert top["score"] > hits[1]["score"]

        # Verify public TemporalRecallEngine.search() path end-to-end as well
        search_hits = eng.search("gateway retry storm", since_hours=240.0, limit=10)
        assert len(calls) == 2
        assert len(search_hits) == 2
        search_top = search_hits[0]
        assert search_top["id"] in {ep1["id"], ep2["id"], ep3["id"]}
        assert search_top["rem_consolidated"] is True
        assert search_top["rem_marker"]["consolidated"] is True
        assert search_top["rem_salience"] > 0.0
        assert search_top["rem_boost"] > 0.0
        assert search_hits[1]["id"] == stale["id"]
        assert search_top["score"] > search_hits[1]["score"]
    finally:
        eng.close()


def test_retrieve_context_demotes_superseded_stale_chunks_when_included(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core/router_v2.py").write_text("# live\n", encoding="utf-8")

    eng = TemporalRecallEngine(tmp_path / "superseded.db", workspace_root=tmp_path)
    try:
        stale_path = eng.record_snapshot(
            "note",
            "router handler in core/router_old.py for auth flow",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=4.0),
            dedup_window_s=0.0,
        )
        old_claim = eng.record_snapshot(
            "note",
            "router_mode = legacy in core/router_v2.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=6.0),
            dedup_window_s=0.0,
        )
        new_claim = eng.record_snapshot(
            "note",
            "router_mode = async_v2 in core/router_v2.py",
            app_name="Code",
            created_at=_iso_at(now, hours_ago=0.5),
            dedup_window_s=0.0,
        )

        active_hits = eng.retrieve_context("router_mode router handler", since_hours=48.0, limit=10, now=now)
        active_ids = {h["id"] for h in active_hits}
        assert new_claim["id"] in active_ids
        assert stale_path["id"] not in active_ids
        assert old_claim["id"] not in active_ids

        all_hits = eng.retrieve_context(
            "router_mode router handler",
            since_hours=48.0,
            limit=10,
            include_superseded=True,
            now=now,
        )
        assert all_hits[0]["id"] == new_claim["id"]
        assert all_hits[0]["rem_consolidated"] is True
        sup_ids = {h["id"] for h in all_hits[1:] if h.get("superseded")}
        assert stale_path["id"] in sup_ids
        assert old_claim["id"] in sup_ids
        assert len(eng.get_timeline(since_hours=None, limit=20)) == 3
    finally:
        eng.close()


def test_edge_cases_empty_and_unconsolidated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert rem_recall_synapse.surface_consolidated_recall([], query="anything") == []

    eng = TemporalRecallEngine(tmp_path / "edge.db", workspace_root=tmp_path)
    try:
        eng.record_snapshot("note", "Standalone note about sqlite backups", app_name="Notes")

        assert len(eng.retrieve_context("   ", since_hours=24.0, limit=5)) == 1

        called = False

        def _spy(*args, **kwargs):
            nonlocal called
            called = True
            return []

        monkeypatch.setattr(rem_recall_synapse, "surface_consolidated_recall", _spy)
        raw = eng.retrieve_context("sqlite backups", consolidate=False, since_hours=24.0, limit=5)
        assert called is False
        assert len(raw) == 1
    finally:
        eng.close()
