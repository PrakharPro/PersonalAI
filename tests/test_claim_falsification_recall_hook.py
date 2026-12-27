"""Deterministic tests for claim_falsification_recall_hook and TemporalRecallEngine wiring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core.cognition import claim_falsification_recall_hook as hook
from core.recall import TemporalRecallEngine


def _iso_at(base: datetime, *, hours_ago: float = 0.0) -> str:
    return (base - timedelta(hours=hours_ago)).isoformat(timespec="milliseconds")


def _seed_sample_repo(root: Path) -> None:
    (root / "core").mkdir(parents=True, exist_ok=True)
    (root / "core" / "service.py").write_text(
        "def run_service():\n    return 'ok'\n\n\nclass Worker:\n    def execute(self):\n        return True\n",
        encoding="utf-8",
    )


def test_verified_path_and_symbol_claim_passes(tmp_path: Path) -> None:
    _seed_sample_repo(tmp_path)
    entries = [
        {
            "id": 1,
            "kind": "note",
            "content": "Entry point is `core/service.py::run_service` and `core/service.py:1-2`.",
            "created_at": "2026-12-27T01:00:00+00:00",
        }
    ]
    report: dict[str, object] = {}
    out = hook.verify_memory_claim_before_recall(
        entries, query="service", workspace_root=tmp_path, report_out=report
    )
    assert len(out) == 1
    cf = out[0]["claim_falsification"]
    assert cf["status"] == "verified"
    assert cf["verified_count"] >= 2
    assert cf["falsified_count"] == 0
    assert cf["contradiction_count"] == 0
    assert out[0]["falsified"] is False
    assert report["verified_count"] == 1
    assert report["falsified_count"] == 0
    assert report["returned_count"] == 1


def test_falsified_path_symbol_and_line_filtered_and_exposed(tmp_path: Path) -> None:
    _seed_sample_repo(tmp_path)
    entries = [
        {"id": 1, "content": "Check `core/missing_file.py` for routing.", "created_at": "2026-12-27T01:00:00+00:00"},
        {"id": 2, "content": "Calls `core/service.py::ghost_fn` at startup.", "created_at": "2026-12-27T01:00:00+00:00"},
        {"id": 3, "content": "See `core/service.py:999` for timeout.", "created_at": "2026-12-27T01:00:00+00:00"},
        {"id": 4, "content": "Verified `core/service.py::Worker.execute` helper.", "created_at": "2026-12-27T01:00:00+00:00"},
    ]

    report_filtered: dict[str, object] = {}
    filtered = hook.verify_memory_claim_before_recall(
        entries, workspace_root=tmp_path, include_falsified=False, report_out=report_filtered
    )
    assert [e["id"] for e in filtered] == [4]
    assert report_filtered["falsified_count"] == 3
    assert report_filtered["dropped_ids"] == [1, 2, 3]

    exposed = hook.verify_memory_claim_before_recall(
        entries, workspace_root=tmp_path, include_falsified=True
    )
    assert [e["id"] for e in exposed] == [1, 2, 3, 4]
    by_id = {e["id"]: e for e in exposed}
    assert by_id[1]["claim_falsification"]["status"] == "falsified"
    assert by_id[2]["claim_falsification"]["status"] == "falsified"
    assert by_id[3]["claim_falsification"]["status"] == "falsified"
    assert by_id[4]["claim_falsification"]["status"] == "verified"


def test_contradictory_memory_claims_filter_older_entry(tmp_path: Path) -> None:
    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    entries = [
        {"id": 10, "content": "api_port = 8080 for local server", "created_at": _iso_at(now, hours_ago=10)},
        {"id": 11, "content": "api_port = 9000 for local server", "created_at": _iso_at(now, hours_ago=1)},
        {"id": 20, "content": "tls is enabled for gateway", "created_at": _iso_at(now, hours_ago=8)},
        {"id": 21, "content": "tls is disabled for gateway", "created_at": _iso_at(now, hours_ago=0.5)},
    ]

    report: dict[str, object] = {}
    filtered = hook.verify_memory_claim_before_recall(
        entries, workspace_root=tmp_path, include_falsified=False, now=now, report_out=report
    )
    assert [e["id"] for e in filtered] == [11, 21]
    assert report["contradiction_count"] == 2
    assert set(report["dropped_ids"]) == {10, 20}

    exposed = hook.verify_memory_claim_before_recall(
        entries, workspace_root=tmp_path, include_falsified=True, now=now
    )
    by_id = {e["id"]: e for e in exposed}
    assert by_id[10]["claim_falsification"]["status"] == "falsified"
    assert by_id[10]["claim_falsification"]["contradictions"][0]["contradicted_by_id"] == 11
    assert by_id[20]["claim_falsification"]["status"] == "falsified"
    assert by_id[20]["claim_falsification"]["contradictions"][0]["contradicted_by_id"] == 21


def test_newer_falsified_code_claim_does_not_supersede_verified_older_entry(tmp_path: Path) -> None:
    _seed_sample_repo(tmp_path)
    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    entries = [
        {
            "id": 1,
            "content": "handler = core/service.py::run_service",
            "created_at": _iso_at(now, hours_ago=12),
        },
        {
            "id": 2,
            "content": "handler = core/nonexistent.py::fake_fn",
            "created_at": _iso_at(now, hours_ago=0.5),
        },
    ]

    filtered = hook.verify_memory_claim_before_recall(
        entries, workspace_root=tmp_path, include_falsified=False, now=now
    )
    assert [e["id"] for e in filtered] == [1]
    assert filtered[0]["claim_falsification"]["status"] == "verified"
    assert filtered[0]["claim_falsification"]["contradiction_count"] == 0


def test_neutral_prose_entry_passes_as_unverified(tmp_path: Path) -> None:
    entries = [
        {
            "id": 7,
            "content": "User prefers concise release notes with clear bullet points.",
            "created_at": "2026-12-27T10:00:00+00:00",
        }
    ]
    out = hook.verify_memory_claim_before_recall(entries, workspace_root=tmp_path)
    assert len(out) == 1
    assert out[0]["claim_falsification"]["status"] == "unverified"
    assert out[0]["falsified"] is False


def test_temporal_recall_engine_calls_hook_and_filters_falsified(tmp_path: Path) -> None:
    _seed_sample_repo(tmp_path)
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "recall.db"
    engine = TemporalRecallEngine(db_path=db_path, workspace_root=tmp_path)
    try:
        good = engine.record_snapshot(
            "note",
            "primary_entry = core/service.py::run_service handles alpha routing dispatch queue",
            dedup_window_s=0.0,
            created_at=_iso_at(now, hours_ago=4),
        )
        bad_code = engine.record_snapshot(
            "note",
            "legacy_retry = core/service.py::missing_fn triggers omega telemetry dispatch alarm",
            dedup_window_s=0.0,
            created_at=_iso_at(now, hours_ago=1),
        )
        assert good["id"] != bad_code["id"]

        with patch.object(
            hook,
            "verify_memory_claim_before_recall",
            wraps=hook.verify_memory_claim_before_recall,
        ) as spy:
            hits = engine.recall("dispatch", since_hours=48.0, limit=10, consolidate=False, now=now)
            assert spy.call_count == 1

        assert [h["id"] for h in hits] == [good["id"]]
        assert hits[0]["claim_falsification"]["status"] == "verified"
        assert engine._last_claim_falsification_report["falsified_count"] >= 1
        assert bad_code["id"] in engine._last_claim_falsification_report["dropped_ids"]

        all_hits = engine.search(
            "dispatch",
            since_hours=48.0,
            limit=10,
            consolidate=False,
            include_superseded=True,
            now=now,
        )
        by_id = {h["id"]: h for h in all_hits}
        assert good["id"] in by_id
        assert bad_code["id"] in by_id
        assert by_id[bad_code["id"]]["claim_falsification"]["status"] == "falsified"
    finally:
        engine.close()
