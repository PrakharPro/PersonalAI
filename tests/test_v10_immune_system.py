from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import time

from core.bus import Event, EventBus
from core.immune_system import ImmuneSystem, register_immune_tools
from core.tools.registry import ToolContext, ToolRegistry


class _StubToolForge:
    def __init__(self) -> None:
        self._tools = {
            "healthy_calc": {"name": "healthy_calc", "enabled": True, "ok": True, "error": ""},
            "broken_scraper": {"name": "broken_scraper", "enabled": True, "ok": False, "error": "ImportError: missing bs4"},
        }

    def list_tools(self) -> list[dict]:
        return [dict(v) for v in self._tools.values()]

    def test_tool(self, name: str) -> dict:
        t = self._tools[name]
        return {"ok": t["ok"], "error": t["error"]}

    def toggle_tool(self, name: str, enabled: bool) -> dict:
        self._tools[name]["enabled"] = bool(enabled)
        return dict(self._tools[name])


class _StubBrain:
    def __init__(self) -> None:
        self._provider_cooldowns = {
            "gemini": time.monotonic() - 15.0,  # expired
            "openai": time.monotonic() + 300.0,  # still active
        }


async def test_immune_db_wal_forged_quarantine_cooldown_tmp_and_ledger_reload(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ledger_path = data_dir / "immune_ledger.json"

    # 1. Create real SQLite WAL DB and keep connection open (like a live service) so -wal stays uncheckpointed
    db_path = data_dir / "sample.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, payload TEXT)")
    conn.executemany("INSERT INTO items (payload) VALUES (?)", [("x" * 400,) for _ in range(10)])
    conn.commit()
    wal_path = Path(f"{db_path}-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 512

    # 2. Create a stale .tmp file (> 1h old) and a fresh .tmp file + real .db file
    stale_tmp = data_dir / "orphan_old.tmp"
    stale_tmp.write_text("stale", encoding="utf-8")
    old_ts = time.time() - 7200.0
    os.utime(stale_tmp, (old_ts, old_ts))

    fresh_tmp = data_dir / "active_recent.tmp"
    fresh_tmp.write_text("fresh", encoding="utf-8")

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[Event] = []
    bus.subscribe("immune.*", lambda ev: events.append(ev))

    forge = _StubToolForge()
    brain = _StubBrain()

    immune = ImmuneSystem(
        ledger_path=ledger_path,
        data_dir=data_dir,
        wal_threshold_bytes=512,
        stale_tmp_age_s=3600.0,
        tool_forge=forge,
        brain=brain,
        bus=bus,
    )

    try:
        # Initial health check detects bloated WAL, broken forged tool, expired cooldown, stale tmp
        chk1 = immune.check_health()
        assert chk1["health_score"] < 85
        assert chk1["db_checks"][0]["ok"] is True
        assert chk1["db_checks"][0]["wal_bloated"] is True
        assert chk1["stale_temps"] == 1
        assert "gemini" in chk1["expired_cooldowns"]
        assert "openai" not in chk1["expired_cooldowns"]

        # Auto-heal fixes all 4 issues safely
        healed = immune.auto_heal()
        await bus.drain()

        kinds = {a["kind"] for a in healed["actions"]}
        assert "wal_checkpoint" in kinds
        assert "forged_tool_quarantine" in kinds
        assert "cooldown_cleared" in kinds
        assert "stale_tmp_cleanup" in kinds
        assert healed["healed_count"] == 4

        # Verify actual side effects
        assert db_path.exists()  # real DB preserved
        assert not stale_tmp.exists()  # stale tmp removed
        assert fresh_tmp.exists()  # fresh tmp preserved
        assert forge._tools["broken_scraper"]["enabled"] is False  # broken quarantined
        assert forge._tools["healthy_calc"]["enabled"] is True  # healthy untouched
        assert "gemini" not in brain._provider_cooldowns  # expired cleared
        assert "openai" in brain._provider_cooldowns  # active preserved
        assert healed["health_after"]["health_score"] == 100
        assert healed["health_after"]["status"] == "healthy"

        topics = {e.topic for e in events}
        assert "immune.heartbeat" in topics
        assert "immune.healed" in topics
    finally:
        conn.close()
        await bus.shutdown()

    # Reload from ledger JSON and verify incident history persisted
    immune2 = ImmuneSystem(ledger_path=ledger_path, data_dir=data_dir)
    st2 = immune2.get_status()
    assert st2["total_healed"] == 4
    assert len(st2["recent_incidents"]) == 4
    assert st2["health_score"] == 100


async def test_eventbus_fault_clustering_and_immune_tools(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    cluster_events: list[Event] = []
    bus.subscribe("immune.fault_cluster", lambda ev: cluster_events.append(ev))

    immune = ImmuneSystem(
        ledger_path=data_dir / "immune_ledger.json",
        data_dir=data_dir,
        bus=bus,
    )
    reg = ToolRegistry()
    register_immune_tools(reg, immune)
    ctx = ToolContext(active_workspace_path=str(tmp_path), bus=bus)

    try:
        # Emit same normalized error 3 times (varying line numbers -> single cluster)
        for line_no in (12, 45, 91):
            bus.emit_nowait(
                Event(
                    topic="tool.failed",
                    payload={"tool": "web_fetch", "error": f"TimeoutError: connection reset at line {line_no}"},
                    source="tools",
                )
            )
        await bus.drain()

        assert len(cluster_events) == 1
        status = immune.get_status()
        assert len(status["error_clusters"]) == 1
        assert status["error_clusters"][0]["count"] == 3
        assert status["error_clusters"][0]["escalated"] is True

        # Tool calls: immune_status & immune_heal_now
        r_stat = await reg.execute("immune_status", {}, ctx)
        assert r_stat.ok is True
        d_stat = json.loads(r_stat.output)
        assert d_stat["ok"] is True
        assert d_stat["health_score"] <= 90  # penalized by escalated fault cluster

        r_heal = await reg.execute("immune_heal_now", {}, ctx)
        assert r_heal.ok is True
        d_heal = json.loads(r_heal.output)
        assert d_heal["ok"] is True
        assert "health_after" in d_heal
    finally:
        await bus.shutdown()
