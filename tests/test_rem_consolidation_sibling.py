from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.belief_graph import BeliefGraph
from core.cognition import memory_consolidation, rem_consolidation_sibling


def _iso_offset(now: datetime, *, hours: float = 0.0) -> str:
    return (now - timedelta(hours=hours)).isoformat(timespec="milliseconds")


def test_sibling_loc_and_public_api() -> None:
    sibling_path = Path(rem_consolidation_sibling.__file__).resolve()
    text = sibling_path.read_text(encoding="utf-8")
    loc = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
    assert loc <= 360

    for sym in (
        "DEFAULT_REM_HALF_LIFE_HOURS",
        "build_rem_marker",
        "extract_rem_marker",
        "record_evidence",
        "consolidate_and_supersede",
    ):
        assert hasattr(rem_consolidation_sibling, sym)


def test_build_and_extract_rem_marker_states() -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    consolidated = rem_consolidation_sibling.build_rem_marker(
        {
            "id": 1,
            "content": "cache timeout fixed by increasing pool",
            "created_at": _iso_offset(now, hours=1.0),
            "cluster_size": 3,
            "causal": {"symptom": "timeout", "root_cause": "pool exhausted", "fix": "limit=64"},
            "unique_signals": ["ERR_POOL_429"],
        },
        now=now,
    )
    assert consolidated["consolidated"] is True
    assert consolidated["stale"] is False
    assert consolidated["salience"] > 0.5
    assert 0.9 < consolidated["freshness"] <= 1.0
    assert consolidated["causal_slots"] == 3

    superseded = rem_consolidation_sibling.extract_rem_marker(
        {
            "id": 2,
            "content": "old fact",
            "created_at": _iso_offset(now, hours=1.0),
            "superseded": True,
        },
        now=now,
    )
    assert superseded["consolidated"] is False
    assert superseded["stale"] is True
    assert superseded["salience"] == 0.0
    assert superseded["freshness"] == 0.0

    aged = rem_consolidation_sibling.build_rem_marker(
        {
            "id": 3,
            "content": "plain note",
            "created_at": _iso_offset(now, hours=120.0),
        },
        now=now,
    )
    assert aged["consolidated"] is False
    assert aged["stale"] is True
    assert aged["freshness"] < 0.25


def test_record_evidence_reuses_hypothesis_and_transitions_status(tmp_path: Path) -> None:
    db_path = tmp_path / "beliefs.sqlite3"
    graph = BeliefGraph(db_path=db_path)

    r1 = rem_consolidation_sibling.record_evidence(
        topic="cache_pool",
        statement="Pool limit 64 resolves 503 bursts.",
        polarity="support",
        summary="Load test #1 passed with zero 503 errors.",
        weight=0.7,
        belief_graph=graph,
    )
    assert r1["ok"] is True
    hid = r1["hypothesis_id"]
    assert r1["support_count"] == 1
    assert r1["refute_count"] == 0

    r2 = rem_consolidation_sibling.record_evidence(
        topic="cache_pool",
        statement="  Pool limit 64   resolves 503 bursts. ",
        polarity="support",
        summary="Load test #2 confirmed p99 stability.",
        weight=0.7,
        belief_graph=graph,
    )
    assert r2["hypothesis_id"] == hid
    assert r2["support_count"] == 2
    assert r2["status"] == "supported"

    r3 = rem_consolidation_sibling.record_evidence(
        topic="cache_pool",
        statement="Legacy file core/gone.py handles retries.",
        polarity="refute",
        summary="File core/gone.py does not exist on disk.",
        weight=0.9,
        is_falsifier=True,
        db_path=db_path,
    )
    assert r3["hypothesis_id"] != hid
    assert r3["status"] == "disproven"
    assert r3["refute_count"] == 1
    assert r3["confidence"] <= 0.10


def test_consolidate_and_supersede_persists_belief_evidence(tmp_path: Path) -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core" / "live.py").write_text("# live\n", encoding="utf-8")
    db_path = tmp_path / "rem_beliefs.sqlite3"

    records = [
        {
            "id": 1,
            "kind": "note",
            "content": "auth timeout error 503 during login; symptom: auth timeout 503",
            "created_at": _iso_offset(now, hours=3.0),
            "score": 0.7,
        },
        {
            "id": 2,
            "kind": "note",
            "content": "auth timeout error 503 during login; root_cause: pool exhausted; fix: raised pool limit",
            "created_at": _iso_offset(now, hours=2.0),
            "score": 0.8,
        },
        {
            "id": 3,
            "kind": "note",
            "content": "cache_backend = memcached in core/live.py",
            "created_at": _iso_offset(now, hours=4.0),
            "score": 0.75,
        },
        {
            "id": 4,
            "kind": "note",
            "content": "cache_backend = redis in core/live.py",
            "created_at": _iso_offset(now, hours=0.5),
            "score": 0.85,
        },
        {
            "id": 5,
            "kind": "note",
            "content": "retry handler lives in core/missing_handler.py",
            "created_at": _iso_offset(now, hours=1.0),
            "score": 0.6,
        },
    ]

    plain = rem_consolidation_sibling.consolidate_and_supersede(records, workspace_root=tmp_path, now=now)
    assert "belief_updates" not in plain
    assert set(plain["stats"].keys()) == {
        "input_count",
        "active_count",
        "superseded_count",
        "stale_path_count",
        "contradiction_count",
        "clusters_merged",
        "duplicates_compressed",
    }

    report = rem_consolidation_sibling.consolidate_and_supersede(
        records,
        workspace_root=tmp_path,
        include_superseded=True,
        now=now,
        belief_db_path=db_path,
        belief_topic="rem_test_topic",
    )
    updates = report["belief_updates"]
    assert any(u["polarity"] == "support" for u in updates)
    refutes = [u for u in updates if u["polarity"] == "refute"]
    assert len(refutes) == 2
    assert any(u["status"] == "disproven" for u in refutes)

    summary = BeliefGraph(db_path=db_path).summarize_topic("rem_test_topic")
    assert summary["total_hypotheses"] >= 3
    assert summary["disproven_count"] >= 1


def test_memory_consolidation_delegates_to_sibling(tmp_path: Path) -> None:
    now = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
    rec = {
        "id": 7,
        "content": "symptom: crash; fix: patched guard",
        "created_at": _iso_offset(now, hours=1.0),
        "causal": {"symptom": "crash", "root_cause": "", "fix": "patched guard"},
    }
    assert memory_consolidation.build_rem_marker(rec, now=now) == rem_consolidation_sibling.build_rem_marker(rec, now=now)
    assert memory_consolidation.extract_rem_marker(rec, now=now) == rem_consolidation_sibling.extract_rem_marker(rec, now=now)

    db_path = tmp_path / "delegate.sqlite3"
    ev = memory_consolidation.record_evidence(
        topic="delegate",
        statement="Delegated evidence works.",
        polarity="support",
        summary="Verified via memory_consolidation.record_evidence.",
        db_path=db_path,
    )
    assert ev["ok"] is True
    assert ev["support_count"] == 1

    res = memory_consolidation.consolidate_and_supersede(
        [rec],
        workspace_root=tmp_path,
        now=now,
        belief_db_path=db_path,
        belief_topic="delegate",
    )
    assert res["stats"]["active_count"] == 1
    assert len(res["belief_updates"]) == 1
