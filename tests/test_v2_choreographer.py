from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event, EventBus, Priority
from core.loader import PluginContext, PluginLoader
from core.state import CompanionState
from plugins.rules.sensory_choreographer import (
    CHOREO_VALID_PROPS,
    MAX_SIMULTANEOUS_PROPS,
    SensoryChoreographerRule,
)
from plugins.senses._win32 import MemoryStatus, PowerStatus, SystemCpuTimes
from plugins.senses.system_vitals import SystemVitalsSense

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_ctx(
    bus: EventBus,
    *,
    state: CompanionState,
    config: dict[str, Any] | None = None,
    stop_event: asyncio.Event | None = None,
    name: str = "choreo_test",
) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=dict(config or {}),
        global_config={},
        stop_event=stop_event or asyncio.Event(),
        logger=logging.getLogger(f"test.{name}"),
        state=state,
    )


async def _wire_choreo(
    bus: EventBus,
    state: CompanionState,
    *,
    now_dt: list[datetime],
    config: dict[str, Any] | None = None,
) -> tuple[SensoryChoreographerRule, list[Any]]:
    choreo = SensoryChoreographerRule(now_dt_provider=lambda: now_dt[0])
    await choreo.start(_make_ctx(bus, state=state, config=config))
    topics = (
        "system.started",
        "sense.fullscreen.entered",
        "sense.fullscreen.exited",
        "sense.window.changed",
        "sense.power.low_battery",
        "sense.power.ac_changed",
        "sense.power.recovered",
        "sense.system.high_load",
        "sense.system.recovered",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "sense.avatar.poked",
        "sense.avatar.patted",
        "sense.avatar.touched",
        "sense.avatar.moved",
        "avatar.patted",
        "avatar.bubble.show",
        "avatar.bubble.clear",
        "chat.status",
        "chat.assistant.reply",
        "state.snark_lock.set",
        "state.personality.set",
        "state.outfit.set",
        "state.contract.*",
        "worker.job.started",
        "worker.job.finished",
        "rsi.run.started",
        "rsi.run.finished",
        "project.run.started",
        "project.run.finished",
    )
    unsubs = [bus.subscribe(t, choreo.on_event, priority=Priority.LOW) for t in topics]
    return choreo, unsubs


# ---------------------------------------------------------------------------
# 1. SystemVitalsSense Hysteresis (Battery + CPU/RAM Recovery)
# ---------------------------------------------------------------------------


async def test_system_vitals_recovery_hysteresis_and_fullscreen_preserve() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    power_events: list[Event] = []
    load_events: list[Event] = []
    bus.subscribe("sense.power.*", lambda ev: power_events.append(ev))
    bus.subscribe("sense.system.*", lambda ev: load_events.append(ev))

    pwr = [PowerStatus(ac_online=False, battery_percent=18, has_battery=True, charging=False)]
    mem = [MemoryStatus(percent_used=95.0, total_mb=16000.0, avail_mb=800.0)]
    sense = SystemVitalsSense(
        power_provider=lambda: pwr[0],
        cpu_provider=lambda: SystemCpuTimes(10, 20, 10),
        memory_provider=lambda: mem[0],
    )
    await sense.start(_make_ctx(bus, state=state, config={"sample_interval_s": 3600.0}))
    try:
        await bus.drain()
        assert [e.topic for e in power_events] == ["sense.power.low_battery"]
        assert [e.topic for e in load_events] == ["sense.system.high_load"]
        assert state.has_fact("power.battery_low")

        # Fullscreen freezes state without false recovery
        state.fullscreen_active = True
        pwr[0] = PowerStatus(ac_online=True, battery_percent=80, has_battery=True, charging=True)
        mem[0] = MemoryStatus(percent_used=30.0, total_mb=16000.0, avail_mb=11000.0)
        sense._sample_once()
        await bus.drain()
        assert len(power_events) == 1 and len(load_events) == 1

        # Exiting fullscreen allows recovery events to fire cleanly
        state.fullscreen_active = False
        sense._sample_once()
        await bus.drain()
        assert "sense.power.recovered" in [e.topic for e in power_events]
        assert "sense.system.recovered" in [e.topic for e in load_events]
        assert not state.has_fact("power.battery_low")
    finally:
        await sense.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. Deterministic Priority Matrix (P0 Fullscreen -> P1 Grounded -> P2 Hold -> P3 Tinkering/Battery/Night)
# ---------------------------------------------------------------------------


async def test_choreographer_priority_matrix_and_locks() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    now_dt = [datetime(2026, 12, 12, 14, 0, 0)]
    poses: list[Event] = []
    props_ev: list[Event] = []
    ambients: list[Event] = []
    activities: list[Event] = []
    bus.subscribe("avatar.pose.set", lambda ev: poses.append(ev))
    bus.subscribe("avatar.props.set", lambda ev: props_ev.append(ev))
    bus.subscribe("avatar.ambient.set", lambda ev: ambients.append(ev))
    bus.subscribe("avatar.activity.status", lambda ev: activities.append(ev))

    choreo, unsubs = await _wire_choreo(
        bus,
        state,
        now_dt=now_dt,
        config={"speech_hold_s": 0.25, "touch_hold_s": 0.25},
    )
    try:
        await bus.drain()
        assert state.has_fact("choreographer.active")

        # P3: low battery -> sleepy pose + dim_low_battery tint
        await bus.publish(Event(topic="sense.power.low_battery", payload={"battery_percent": 15}))
        await bus.drain()
        assert poses[-1].payload["pose"] == "sleepy"
        assert ambients[-1].payload["tint_name"] == "dim_low_battery"

        # P3 higher tier: RSI tinkering overrides sleepy -> copilot + rsi_wrench/notebook props + activity status
        await bus.publish(Event(topic="rsi.run.started", payload={"run_id": 7, "slug": "speedup-som"}))
        await bus.drain()
        assert poses[-1].payload["pose"] == "copilot"
        assert "rsi_wrench" in props_ev[-1].payload["props"]
        assert activities[-1].payload["kind"] == "rsi"
        assert "speedup-som" in activities[-1].payload["label"]

        # P2 hold: active bubble pauses choreographer pose override
        poses_before_bubble = len(poses)
        await bus.publish(Event(topic="avatar.bubble.show", payload={"text": "Heads up!", "duration_ms": 5000}))
        await bus.publish(Event(topic="rsi.run.finished", payload={"run_id": 7}))
        await bus.drain()
        assert len(poses) == poses_before_bubble

        # Clearing bubble resumes P3 pose (still low battery -> sleepy)
        await bus.publish(Event(topic="avatar.bubble.clear", payload={}))
        await bus.drain()
        assert poses[-1].payload["pose"] == "sleepy"

        # P1 grounded lock overrides everything while non-fullscreen
        await bus.publish(Event(topic="state.snark_lock.set", payload={"locked": True}))
        await bus.drain()
        assert poses[-1].payload["pose"] == "grounded"
        assert ambients[-1].payload["tone_mode"] == "grounded"

        # P0 fullscreen sets suspend_render=True and suppresses pose/prop emissions
        poses_before_fs = len(poses)
        await bus.publish(Event(topic="sense.fullscreen.entered", payload={"process": "game.exe"}))
        await bus.publish(Event(topic="sense.system.high_load", payload={"reason": "cpu", "cpu_percent": 95.0}))
        await bus.drain()
        assert ambients[-1].payload["suspend_render"] is True
        assert len(poses) == poses_before_fs
    finally:
        for u in unsubs:
            u()
        await choreo.stop()
        assert not state.has_fact("choreographer.active")
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 3. Prop Cap (<= 3), Late Night + Idle Zzz, & Morning Coffee
# ---------------------------------------------------------------------------


async def test_choreographer_prop_cap_late_night_zzz_and_coffee() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    # Morning window (08:00) grants morning coffee prop
    now_dt = [datetime(2026, 12, 12, 8, 0, 0)]
    props_ev: list[Event] = []
    bus.subscribe("avatar.props.set", lambda ev: props_ev.append(ev))

    choreo, unsubs = await _wire_choreo(bus, state, now_dt=now_dt, config={"zzz_idle_min_s": 60.0})
    try:
        await bus.drain()
        assert "coffee" in props_ev[-1].payload["props"]

        # Trigger tinkering + contract + coffee + late-night zzz -> capped at MAX_SIMULTANEOUS_PROPS (3)
        now_dt[0] = datetime(2026, 12, 13, 2, 15, 0)
        await bus.publish(Event(topic="sense.idle.threshold", payload={"idle_seconds": 120.0}))
        await bus.publish(Event(topic="project.run.started", payload={"run_id": 1, "slug": "demo"}))
        await bus.drain()
        final_props = props_ev[-1].payload["props"]
        assert len(final_props) <= MAX_SIMULTANEOUS_PROPS
        assert set(final_props).issubset(set(CHOREO_VALID_PROPS))
        assert "rsi_wrench" in final_props
        assert "notebook" in final_props

        # Activity resumes -> clears zzz
        await bus.publish(Event(topic="sense.idle.resumed", payload={}))
        await bus.publish(Event(topic="project.run.finished", payload={"run_id": 1}))
        await bus.drain()
        assert "zzz" not in props_ev[-1].payload["props"]
    finally:
        for u in unsubs:
            u()
        await choreo.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 4. PluginLoader Discovery & Zero-LLM Visual Arbitration
# ---------------------------------------------------------------------------


async def test_choreographer_plugin_loader_integration() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    loader = PluginLoader(
        bus=bus,
        config_path=PROJECT_ROOT / "plugins.toml",
        plugins_root=PROJECT_ROOT / "plugins",
        state=state,
    )
    loader.global_config.setdefault("reactions", {}).setdefault("avatar_ws", {})["port"] = 0
    loader.global_config.setdefault("senses", {}).setdefault("browser_bridge", {})["port"] = 0
    try:
        await loader.start_all()
        assert loader.load_errors == []
        assert "rule.sensory_choreographer" in loader.loaded_plugins
        assert state.has_fact("choreographer.active")
    finally:
        await loader.stop_all()
        state.detach()
        await bus.shutdown()
