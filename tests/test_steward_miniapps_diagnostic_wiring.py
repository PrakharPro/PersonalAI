from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.miniapps import AppStudioEngine
from core.steward import StewardEngine, resolve_ronova_drama_tier
from core.synapses.steward_miniapps_synapse import StewardMiniAppsSynapse
from core.tools.registry import ToolRegistry


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def emit_nowait(self, event: Any) -> None:
        self.events.append(event)

    def topics(self) -> list[str]:
        return [str(getattr(e, "topic", "")) for e in self.events]


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _make_steward(
    tmp_path: Path,
    *,
    bus: _FakeBus,
    clock: _FakeClock,
    procs: list[dict[str, Any]],
    ports: list[dict[str, Any]],
) -> tuple[StewardEngine, AppStudioEngine]:
    studio = AppStudioEngine(apps_dir=tmp_path / "miniapps", bus=bus, seed_builtins=False)
    steward = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
        bus=bus,
        app_studio=studio,
        clock=clock,
        now_dt_provider=lambda: datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        process_scanner=lambda: list(procs),
        port_scanner=lambda: list(ports),
        process_killer=lambda pid, name: (True, f"killed {name}:{pid}"),
    )
    return steward, studio


def test_synapse_spawns_miniapp_only_on_recurring_friction(tmp_path: Path) -> None:
    clock = _FakeClock(100.0)
    bus = _FakeBus()
    studio = AppStudioEngine(apps_dir=tmp_path / "miniapps", bus=bus, seed_builtins=False)
    syn = StewardMiniAppsSynapse(
        app_studio=studio,
        recurrence_threshold=2,
        window_s=600.0,
        clock=clock,
        drama_tier_resolver=resolve_ronova_drama_tier,
    )

    first = syn.record_and_maybe_spawn(
        friction_kind="reap_process",
        target_key="dev_port:5173",
        title="Dev Port :5173 Rescue",
        summary="Orphaned vite server on :5173.",
        proposal_id="prop_abc123",
        pid=4242,
        port=5173,
        process_name="node.exe",
        ram_percent=62.0,
    )
    assert first["ok"] is True
    assert first["spawned"] is False
    assert first["occurrences"] == 1
    assert studio.list_apps() == []

    clock.now += 45.0
    second = syn.record_and_maybe_spawn(
        friction_kind="reap_process",
        target_key="dev_port:5173",
        title="Dev Port :5173 Rescue",
        summary="Orphaned vite server still holding :5173.",
        proposal_id="prop_abc123",
        pid=4242,
        port=5173,
        process_name="node.exe",
        ram_percent=62.0,
    )
    assert second["ok"] is True
    assert second["spawned"] is True
    assert second["occurrences"] == 2
    slug = second["slug"]
    assert slug.startswith("diag_")

    app = studio.get_app(slug)
    assert app is not None
    assert "window.kiriAppState" in app["html"]
    assert "prop_abc123" in app["html"]
    assert "netstat -ano | findstr :5173" in app["html"]
    assert app["category"] == "Diagnostics"
    assert len(app["state"]["history"]) == 1
    assert "miniapp.diagnostic.spawned" in bus.topics()

    # Preserve operator notes on recurring updates
    studio.set_state(slug, {**app["state"], "notes": "Checked vite config"})
    clock.now += 30.0
    third = syn.record_and_maybe_spawn(
        friction_kind="reap_process",
        target_key="dev_port:5173",
        title="Dev Port :5173 Rescue",
        summary="Still stuck on :5173.",
        proposal_id="prop_abc123",
        pid=4242,
        port=5173,
        process_name="node.exe",
        ram_percent=62.0,
    )
    assert third["spawned"] is True
    assert third["occurrences"] == 3
    updated_state = studio.get_state(slug)
    assert updated_state["notes"] == "Checked vite config"
    assert len(updated_state["history"]) == 2

    # Window expiry resets count back to 1 (no spawn)
    clock.now += 700.0
    after_window = syn.record_and_maybe_spawn(
        friction_kind="reap_process",
        target_key="dev_port:5173",
        title="Dev Port :5173 Rescue",
        summary="Fresh isolated event.",
        proposal_id="prop_xyz999",
        pid=5000,
        port=5173,
    )
    assert after_window["spawned"] is False
    assert after_window["occurrences"] == 1


def test_synapse_bridges_ronova_drama_tier_and_registers_miniapp_tools(tmp_path: Path) -> None:
    registry = ToolRegistry()
    studio = AppStudioEngine(apps_dir=tmp_path / "miniapps", seed_builtins=False)
    syn = StewardMiniAppsSynapse(
        app_studio=studio,
        registry=registry,
        recurrence_threshold=1,
        drama_tier_resolver=resolve_ronova_drama_tier,
    )

    res = syn.record_and_maybe_spawn(
        friction_kind="reap_process",
        target_key="hog:9001",
        title="High RAM Hog",
        summary="Critical RAM pressure.",
        pid=9001,
        process_name="python.exe",
        ram_percent=92.0,
    )
    assert res["spawned"] is True
    assert res["drama_tier"] == "final_verdict"
    assert "FINAL VERDICT" in (studio.get_app(res["slug"]) or {})["html"]

    assert registry.get("app_studio_publish") is not None
    assert registry.get("app_studio_manage") is not None

    # Idempotent re-registration on subsequent spawn
    res2 = syn.record_and_maybe_spawn(
        friction_kind="reap_process",
        target_key="hog:9001",
        title="High RAM Hog",
        summary="Still critical.",
        pid=9001,
        process_name="python.exe",
        ram_percent=93.0,
    )
    assert res2["spawned"] is True
    assert syn.stats()["apps_spawned"] == 1


def test_steward_recurring_dev_port_friction_spawns_diagnostic_miniapp(tmp_path: Path) -> None:
    bus = _FakeBus()
    clock = _FakeClock(500.0)
    procs = [
        {"pid": 5555, "ppid": 99999, "name": "node.exe", "cmdline": "node vite", "rss_mb": 220.0, "has_window": False, "age_s": 1200.0}
    ]
    ports = [{"port": 5173, "pid": 5555, "name": "node.exe", "orphaned": True}]
    steward, studio = _make_steward(tmp_path, bus=bus, clock=clock, procs=procs, ports=ports)

    r1 = asyncio.run(steward.inspect_system_pressure({"ram_percent": 50.0}))
    assert r1["ok"] is True
    assert r1["diagnostic_miniapps"] == []
    assert len(r1["proposals"]) == 1

    clock.now += 60.0
    r2 = asyncio.run(steward.inspect_system_pressure({"ram_percent": 52.0}))
    assert r2["ok"] is True
    assert len(r2["diagnostic_miniapps"]) == 1
    diag = r2["diagnostic_miniapps"][0]
    assert diag["spawned"] is True
    assert diag["occurrences"] == 2
    assert studio.get_app(diag["slug"]) is not None

    # Proposal payload carries live diagnostic miniapp link
    prop_diag = r2["proposals"][0]["payload"]["diagnostic_miniapp"]
    assert prop_diag["slug"] == diag["slug"]
    assert prop_diag["url"] == f"/api/apps/{diag['slug']}"
    assert "steward.diagnostic_miniapp.spawned" in bus.topics()
    assert "miniapp.diagnostic.spawned" in bus.topics()


def test_steward_recurring_ram_hog_friction_spawns_final_verdict_miniapp(tmp_path: Path) -> None:
    bus = _FakeBus()
    clock = _FakeClock(800.0)
    procs = [
        {"pid": 7777, "ppid": 1, "name": "chrome.exe", "cmdline": "chrome", "rss_mb": 3072.0, "has_window": True, "age_s": 3600.0}
    ]
    steward, studio = _make_steward(tmp_path, bus=bus, clock=clock, procs=procs, ports=[])

    r1 = asyncio.run(steward.inspect_system_pressure({"ram_percent": 91.0}))
    assert r1["diagnostic_miniapps"] == []

    clock.now += 20.0
    r2 = asyncio.run(steward.inspect_system_pressure({"ram_percent": 91.5}))
    assert len(r2["diagnostic_miniapps"]) == 1
    diag = r2["diagnostic_miniapps"][0]
    assert diag["drama_tier"] == "final_verdict"
    app = studio.get_app(diag["slug"])
    assert app is not None
    assert "FINAL VERDICT" in app["html"]


def test_steward_html_escaping_prevents_xss(tmp_path: Path) -> None:
    studio = AppStudioEngine(apps_dir=tmp_path / "miniapps", seed_builtins=False)
    syn = StewardMiniAppsSynapse(app_studio=studio, recurrence_threshold=1)
    malicious = "<script>alert(1)</script>"
    res = syn.record_and_maybe_spawn(
        friction_kind="reap_process",
        target_key="xss_test",
        title=f"Proc {malicious}",
        summary=f"Summary {malicious}",
        process_name=malicious,
    )
    assert res["spawned"] is True
    html_out = (studio.get_app(res["slug"]) or {})["html"]
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out


def test_steward_start_subscribes_and_spawns_miniapp_via_event_bus(tmp_path: Path) -> None:
    from core.bus import Event, EventBus

    async def _run() -> None:
        bus = EventBus()
        clock = _FakeClock(2000.0)
        spawned_events: list[Event] = []
        bus.subscribe("steward.diagnostic_miniapp.spawned", lambda ev: spawned_events.append(ev))

        studio = AppStudioEngine(apps_dir=tmp_path / "miniapps", bus=bus, seed_builtins=False)
        steward = StewardEngine(
            state_path=tmp_path / "steward_state.json",
            quarantine_dir=tmp_path / "quarantine",
            bus=bus,
            app_studio=studio,
            clock=clock,
            now_dt_provider=lambda: datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        )
        await steward.start()
        try:
            await bus.publish(Event(topic="steward.dev_port.collision", payload={"port": 5173, "pid": 4321, "name": "node.exe"}))
            await bus.drain()
            assert spawned_events == []

            clock.now += 15.0
            await bus.publish(Event(topic="steward.dev_port.collision", payload={"port": 5173, "pid": 4321, "name": "node.exe"}))
            await bus.drain()
            assert len(spawned_events) == 1
            ev_payload = spawned_events[0].payload
            assert ev_payload["url"].startswith("/api/apps/diag_")
            assert ev_payload["interactive_tool"] is True
            app = studio.get_app(ev_payload["slug"])
            assert app is not None
            assert "window.kiriAppState" in app["html"]

            # Also verify steward.friction.detected & steward.visual.diagnosis subscriptions
            await bus.publish(Event(topic="steward.friction.detected", payload={"friction_kind": "reap_orphan", "target_key": "worker:99", "pid": 99, "force": True}))
            await bus.publish(Event(topic="steward.visual.diagnosis", payload={"workspace": "demo_repo", "diagnosis": "Layout overflow", "force": True}))
            await bus.drain()
            assert len(spawned_events) == 3
        finally:
            await steward.stop()

    asyncio.run(_run())
