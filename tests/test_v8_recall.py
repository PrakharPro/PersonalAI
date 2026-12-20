from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from core.bus import Event, EventBus
from core.recall import TemporalRecallEngine, register_recall_tools
from core.tools.registry import ToolContext, ToolRegistry


def _iso_offset(*, hours: float = 0.0, days: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(hours=hours, days=days)
    return dt.isoformat(timespec="milliseconds")


def test_snapshot_dedup_search_since_hours_and_prune(tmp_path: Path) -> None:
    eng = TemporalRecallEngine(tmp_path / "recall.db")
    try:
        # 1. Consecutive identical (kind, content_hash) within dedup_window_s returns deduped=True
        s1 = eng.record_clipboard("https://docs.python.org/3/library/sqlite3.html", app_name="Chrome")
        assert s1["deduped"] is False
        s2 = eng.record_clipboard("https://docs.python.org/3/library/sqlite3.html", app_name="Chrome")
        assert s2["deduped"] is True
        assert s2["id"] == s1["id"]

        # Distinct content inserts a new row
        s3 = eng.record_clipboard("docker compose up --build", app_name="WindowsTerminal")
        assert s3["deduped"] is False
        assert s3["id"] != s1["id"]
        assert len(eng.get_clipboard_history(limit=10)) == 2

        # 2. Record diverse kinds across time windows
        eng.record_snapshot(
            "window",
            "Editing core/recall.py in VS Code",
            app_name="Code.exe",
            window_title="recall.py — Personal AI",
        )
        eng.record_snapshot(
            "browser",
            "SQLite FTS5 porter tokenizer benchmarks",
            app_name="Edge",
            window_title="SQLite FTS5 Extension",
            url="https://www.sqlite.org/fts5.html",
        )
        eng.record_snapshot(
            "terminal",
            "pytest tests/test_v8_recall.py -> 4 passed",
            app_name="PowerShell",
            window_title="pwsh",
        )
        eng.record_snapshot(
            "ocr",
            "Invoice #88421 total due $450.00",
            app_name="Acrobat",
            window_title="invoice_88421.pdf",
        )

        # Old snapshot (45 days ago) should be excluded by since_hours=24 and removed by prune_older_than(30)
        old_snap = eng.record_snapshot(
            "note",
            "Legacy migration checklist from last quarter",
            app_name="Notepad",
            created_at=_iso_offset(days=45),
        )
        assert old_snap["deduped"] is False

        # FTS5 search across kinds
        hits_fts = eng.search("SQLite FTS5 porter", since_hours=24.0)
        assert hits_fts and hits_fts[0]["kind"] == "browser"
        assert "sqlite.org" in hits_fts[0]["url"]

        hits_ocr = eng.search("Invoice 88421", kind="ocr", since_hours=24.0)
        assert len(hits_ocr) == 1
        assert hits_ocr[0]["app_name"] == "Acrobat"

        # since_hours filtering excludes the 45-day-old snapshot
        assert eng.search("Legacy migration checklist", since_hours=24.0) == []
        assert len(eng.search("Legacy migration checklist", since_hours=24.0 * 60)) == 1

        # Activity summary rollup
        summary = eng.summarize_activity(hours=24.0)
        assert summary["total_snapshots"] == 6
        assert summary["by_kind"]["clipboard"] == 2
        assert summary["by_kind"]["browser"] == 1
        assert any(d["domain"] == "sqlite.org" for d in summary["top_domains"])
        assert any(a["app_name"] == "Code.exe" for a in summary["top_apps"])
        assert len(summary["recent_highlights"]) >= 5

        # Prune older than 30 days deletes only the 45-day-old row
        pruned = eng.prune_older_than(days=30)
        assert pruned == 1
        assert eng.search("Legacy migration checklist", since_hours=24.0 * 90) == []
    finally:
        eng.close()


async def test_attach_bus_auto_capture_and_events(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    recorded_events: list[Event] = []
    bus.subscribe("recall.snapshot.recorded", lambda ev: recorded_events.append(ev))

    eng = TemporalRecallEngine(tmp_path / "bus_recall.db")
    try:
        eng.attach_bus(bus)
        # Re-attaching same bus is idempotent (no duplicate handlers)
        eng.attach_bus(bus)

        bus.emit_nowait(
            Event(
                topic="sense.window.changed",
                payload={"app_name": "Code.exe", "window_title": "main.py — Personal AI"},
                source="sense",
            )
        )
        bus.emit_nowait(
            Event(
                topic="sense.browser.active_tab",
                payload={
                    "browser": "Chrome",
                    "title": "FastAPI WebSockets Documentation",
                    "url": "https://fastapi.tiangolo.com/advanced/websockets/",
                },
                source="sense",
            )
        )
        await bus.drain()

        tl = eng.get_timeline(since_hours=1.0, limit=10)
        assert len(tl) == 2
        kinds = {item["kind"] for item in tl}
        assert kinds == {"window", "browser"}
        assert any("fastapi.tiangolo.com" in item["url"] for item in tl)
        assert len(recorded_events) == 2
    finally:
        eng.close()
        await bus.shutdown()


async def test_recall_tools_search_timeline_clipboard(tmp_path: Path) -> None:
    eng = TemporalRecallEngine(tmp_path / "tools_recall.db")
    reg = ToolRegistry()
    register_recall_tools(reg, eng)
    ctx = ToolContext(active_workspace_path=str(tmp_path))

    try:
        eng.record_clipboard("export KIRI_MODE=singularity", app_name="Terminal")
        eng.record_snapshot(
            "browser",
            "Playwright headless Edge testing guide",
            app_name="Edge",
            window_title="Playwright Docs",
            url="https://playwright.dev/python/docs/intro",
        )

        r_search = await reg.execute("recall_search", {"query": "Playwright headless Edge", "limit": 5}, ctx)
        assert r_search.ok is True
        d_search = json.loads(r_search.output)
        assert d_search["count"] == 1
        assert d_search["results"][0]["kind"] == "browser"

        r_tl = await reg.execute("recall_timeline", {"since_hours": 24, "limit": 10}, ctx)
        assert r_tl.ok is True
        d_tl = json.loads(r_tl.output)
        assert d_tl["count"] == 2

        r_clip = await reg.execute("recall_clipboard", {"limit": 10}, ctx)
        assert r_clip.ok is True
        d_clip = json.loads(r_clip.output)
        assert d_clip["count"] == 1
        assert "KIRI_MODE=singularity" in d_clip["items"][0]["content"]

        r_empty = await reg.execute("recall_search", {"query": "   "}, ctx)
        assert r_empty.ok is False
    finally:
        eng.close()
