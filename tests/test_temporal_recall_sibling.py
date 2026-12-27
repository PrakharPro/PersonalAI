from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

from core.bus import Event, EventBus
from core.recall import TemporalRecallEngine
from core.synapses.temporal_recall_sibling import (
    TemporalRecallSibling,
    extract_domain,
    is_low_signal_window,
)


def test_extract_domain_normalizes_urls() -> None:
    assert extract_domain("https://www.example.com/path?a=1") == "example.com"
    assert extract_domain("docs.python.org/3/library/sqlite3.html") == "docs.python.org"
    assert extract_domain("") == ""
    assert extract_domain("   ") == ""


def test_is_low_signal_window_filters_shell_noise() -> None:
    assert is_low_signal_window("explorer.exe", "Program Manager") is True
    assert is_low_signal_window("explorer.exe", "System Tray Overflow Window.") is True
    assert is_low_signal_window("pythonw.exe", "") is True
    assert is_low_signal_window("Code.exe", "recall.py — Personal AI") is False
    assert is_low_signal_window("explorer.exe", "Downloads") is False


async def test_sibling_attach_bus_filters_noise_and_is_idempotent(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    eng = TemporalRecallEngine(tmp_path / "sibling_bus.db")
    try:
        assert isinstance(eng._sibling, TemporalRecallSibling)
        eng.attach_bus(bus)
        eng.attach_bus(bus)

        bus.emit_nowait(
            Event(
                topic="sense.window.changed",
                payload={"app_name": "explorer.exe", "window_title": "Program Manager"},
                source="sense",
            )
        )
        bus.emit_nowait(
            Event(
                topic="sense.window.changed",
                payload={"app_name": "Code.exe", "window_title": "temporal_recall_sibling.py"},
                source="sense",
            )
        )
        bus.emit_nowait(
            Event(
                topic="sense.browser.active_tab",
                payload={
                    "browser": "Edge",
                    "title": "Python Docs",
                    "url": "https://www.docs.python.org/3/index.html",
                },
                source="sense",
            )
        )
        await bus.drain()

        tl = eng.get_timeline(since_hours=1.0, limit=10)
        assert len(tl) == 2
        assert {item["kind"] for item in tl} == {"window", "browser"}
    finally:
        eng.close()
        await bus.shutdown()


def test_sibling_consolidate_and_avoid_ranking_and_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = TemporalRecallEngine(tmp_path / "sibling_consolidate.db")
    try:
        now_dt = datetime.now(timezone.utc)
        candidates = [
            {
                "id": 1,
                "kind": "note",
                "content": "older lower score",
                "score": 0.4,
                "created_at": (now_dt - timedelta(hours=2)).isoformat(),
            },
            {
                "id": 2,
                "kind": "note",
                "content": "higher score entry",
                "score": 0.9,
                "created_at": (now_dt - timedelta(hours=1)).isoformat(),
            },
        ]

        # Non-consolidated deterministic ranking
        ranked = eng._sibling.consolidate_and_avoid(
            "score", candidates, limit=2, consolidate=False, now_dt=now_dt
        )
        assert [item["id"] for item in ranked] == [2, 1]

        # Consolidate path calls rem_recall_synapse.surface_consolidated_recall
        def _fake_surface(items, **_kwargs):
            out = [dict(i) for i in items]
            out[0]["score"] = 0.95
            out[0]["rem_consolidated"] = True
            return out

        monkeypatch.setattr(
            "core.synapses.temporal_recall_sibling.rem_recall_synapse.surface_consolidated_recall",
            _fake_surface,
        )
        surfaced = eng._sibling.consolidate_and_avoid(
            "score", candidates, limit=2, consolidate=True, now_dt=now_dt
        )
        assert surfaced[0]["id"] == 1
        assert surfaced[0]["rem_consolidated"] is True

        # Prime report and verify persist error fallback preserves prior loops/markers
        eng._last_avoidance_report = {
            "ok": True,
            "persisted_loops": ["loop-a"],
            "markers": ["marker-a"],
        }

        def _boom_persist(**_kwargs):
            raise RuntimeError("persist failure")

        monkeypatch.setattr(
            "core.synapses.temporal_recall_sibling.rem_failure_consolidation_synapse.persist_avoidance_to_episodic",
            _boom_persist,
        )
        fallback = eng._sibling.consolidate_and_avoid(
            "score", candidates, limit=2, consolidate=False, now_dt=now_dt
        )
        assert eng._last_avoidance_report["ok"] is False
        assert "persist failure" in eng._last_avoidance_report["error"]
        assert fallback[0]["rem_avoidance_fallback"]["persisted_loops"] == ["loop-a"]
        assert fallback[0]["rem_avoidance_fallback"]["markers"] == ["marker-a"]

        # Verify merge error fallback attaches metadata and respects limit
        def _ok_persist(**_kwargs):
            return {
                "persisted_count": 1,
                "persisted_loops": ["loop-b"],
                "markers": ["marker-b"],
                "surfaced_rules": [{"id": 99, "kind": "note", "content": "avoid rule", "score": 1.0}],
            }

        def _boom_merge(*_args, **_kwargs):
            raise ValueError("merge failure")

        monkeypatch.setattr(
            "core.synapses.temporal_recall_sibling.rem_failure_consolidation_synapse.persist_avoidance_to_episodic",
            _ok_persist,
        )
        monkeypatch.setattr(
            "core.synapses.temporal_recall_sibling.rem_failure_consolidation_synapse.merge_surfaced_avoidance",
            _boom_merge,
        )
        merged_fb = eng._sibling.consolidate_and_avoid(
            "score", candidates, limit=2, consolidate=False, now_dt=now_dt
        )
        assert eng._last_avoidance_report["ok"] is False
        assert "merge failure" in eng._last_avoidance_report["error"]
        assert len(merged_fb) == 2
        assert merged_fb[0]["id"] == 99
        assert merged_fb[0]["rem_avoidance_fallback"]["persisted_loops"] == ["loop-b"]
    finally:
        eng.close()


def test_sibling_summarize_activity_and_engine_integration(tmp_path: Path) -> None:
    eng = TemporalRecallEngine(tmp_path / "sibling_summary.db")
    try:
        eng.record_snapshot(
            "browser",
            "SQLite docs",
            app_name="Edge",
            window_title="SQLite",
            url="https://www.sqlite.org/fts5.html",
        )
        eng.record_snapshot(
            "browser",
            "SQLite docs duplicate outside window",
            app_name="Edge",
            window_title="SQLite",
            url="https://www.sqlite.org/fts5.html",
        )
        eng.record_snapshot(
            "window",
            "Editing recall.py",
            app_name="Code.exe",
            window_title="recall.py",
        )

        # Insert a duplicate content hash manually (bypassing dedup) to verify highlight dedup
        eng.record_snapshot(
            "browser",
            "SQLite docs",
            app_name="Edge",
            window_title="SQLite",
            url="https://www.sqlite.org/fts5.html",
            dedup_window_s=0.0,
        )

        summary = eng.summarize_activity(hours=24.0)
        assert summary["total_snapshots"] == 4
        assert summary["by_kind"] == {"browser": 3, "window": 1}
        assert summary["top_apps"][0] == {"app_name": "Edge", "count": 3}
        assert summary["top_domains"][0] == {"domain": "sqlite.org", "count": 3}
        assert len(summary["recent_highlights"]) == 3

        hits = eng.search("SQLite docs", since_hours=24.0, limit=5)
        assert hits and hits[0]["kind"] == "browser"
    finally:
        eng.close()
