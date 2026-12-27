from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event, EventBus, Priority
from core.remote_bridge import RemoteBridgeEngine
from core.synapses.win32_window_remote_bridge_synapse import (
    GROUNDING_REQUEST_TOPIC,
    PAIRING_QR_TOPIC,
    Win32WindowRemoteBridgeSynapse,
    attach_win32_window_remote_bridge_synapse,
    classify_grounding_mode,
    compute_window_coverage_ratio,
)
from core.vision_som import UIAElement
from plugins.senses import win32_window as ww
from plugins.senses._win32 import QUNS_ACCEPTS_NOTIFICATIONS, QUNS_RUNNING_D3D_FULL_SCREEN, Rect, WindowInfo


def _make_snapshot(
    *,
    hwnd: int = 1001,
    pid: int = 4200,
    tid: int = 700,
    process: str = "notepad.exe",
    title: str = "notes.txt - Notepad",
    class_name: str = "Notepad",
    quns_state: int = QUNS_ACCEPTS_NOTIFICATIONS,
    is_visible_uncloaked: bool = True,
    is_shell_or_desktop: bool = False,
    is_maximized_with_chrome: bool = False,
    window_rect: Rect | None = Rect(100, 100, 1060, 640),
    monitor_rect: Rect | None = Rect(0, 0, 1920, 1080),
    monitor_is_primary: bool = True,
    own_pid: int = 9999,
) -> ww.FullscreenSnapshot:
    return ww.FullscreenSnapshot(
        quns_state=quns_state,
        hwnd=hwnd,
        pid=pid,
        tid=tid,
        process=process,
        title=title,
        class_name=class_name,
        is_visible_uncloaked=is_visible_uncloaked,
        is_shell_or_desktop=is_shell_or_desktop,
        is_maximized_with_chrome=is_maximized_with_chrome,
        window_rect=window_rect,
        monitor_rect=monitor_rect,
        monitor_is_primary=monitor_is_primary,
        own_pid=own_pid,
    )


@pytest.mark.asyncio
async def test_engine_init_autowires_snapshot_hook_and_emits_qr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.remote_bridge.get_lan_ip", lambda: "192.168.1.42")
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    received: list[Event] = []
    bus.subscribe(PAIRING_QR_TOPIC, received.append)

    eng = RemoteBridgeEngine(config_path=tmp_path / "rb.json", bus=bus, port=8790)
    try:
        assert eng._window_synapse is not None
        snap = _make_snapshot()
        ww._notify_snapshot_hooks(snap)
        await bus.drain()

        assert len(received) == 1
        ev = received[0]
        assert ev.topic == PAIRING_QR_TOPIC
        assert ev.priority == Priority.NORMAL
        payload = ev.payload
        assert payload["lan_ip"] == "192.168.1.42"
        assert payload["port"] == 8790
        assert "http://192.168.1.42:8790/mobile?token=" in payload["mobile_url"]
        assert payload["qr_svg"].startswith("<svg ") and "</svg>" in payload["qr_svg"]
        assert payload["fullscreen_decision"] == {"is_fullscreen": False, "reason": "normal"}
        assert payload["grounding_mode"] == "desktop_grounded"
        assert payload["transition"] == "initial"
        assert payload["window"]["coverage_ratio"] == compute_window_coverage_ratio(snap)
        assert 0.24 < payload["window"]["coverage_ratio"] < 0.26
    finally:
        await eng.stop()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_fullscreen_enter_exit_transitions_and_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.remote_bridge.get_lan_ip", lambda: "10.0.0.5")
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    received: list[Event] = []
    bus.subscribe(PAIRING_QR_TOPIC, received.append)

    eng = RemoteBridgeEngine(config_path=tmp_path / "rb.json", bus=bus)
    try:
        normal_snap = _make_snapshot(hwnd=2001, title="Editor")
        fs_snap = _make_snapshot(
            hwnd=2002,
            process="game.exe",
            title="Arena",
            quns_state=QUNS_RUNNING_D3D_FULL_SCREEN,
            window_rect=Rect(0, 0, 1920, 1080),
        )
        ww._notify_snapshot_hooks(normal_snap)
        ww._notify_snapshot_hooks(fs_snap)
        ww._notify_snapshot_hooks(normal_snap)
        await bus.drain()

        assert len(received) == 3
        assert received[0].payload["transition"] == "initial"
        assert received[1].priority == Priority.HIGH
        assert received[1].payload["transition"] == "fullscreen_entered"
        assert received[1].payload["grounding_mode"] == "fullscreen_companion"
        assert received[1].payload["fullscreen_decision"] == {"is_fullscreen": True, "reason": "quns_d3d"}
        assert received[1].payload["window"]["coverage_ratio"] == 1.0
        assert received[2].priority == Priority.HIGH
        assert received[2].payload["transition"] == "fullscreen_exited"
        assert received[2].payload["grounding_mode"] == "desktop_grounded"
    finally:
        await eng.stop()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_dedup_window_and_lan_ip_change(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    received: list[Event] = []
    bus.subscribe(PAIRING_QR_TOPIC, received.append)

    current_ip = {"value": "192.168.10.1"}
    eng = RemoteBridgeEngine(config_path=tmp_path / "rb.json", bus=bus, attach_window_synapse=False)
    syn = attach_win32_window_remote_bridge_synapse(
        eng,
        bus=bus,
        lan_ip_provider=lambda: current_ip["value"],
    )
    try:
        snap1 = _make_snapshot(hwnd=3001, title="Doc A")
        assert syn.on_snapshot_captured(snap1) is not None
        # Identical snapshot is deduplicated
        assert syn.on_snapshot_captured(snap1) is None
        # Window title change emits
        snap2 = _make_snapshot(hwnd=3001, title="Doc B")
        pkt2 = syn.on_snapshot_captured(snap2)
        assert pkt2 is not None and pkt2.transition == "window_changed"
        # LAN IP change emits and updates mobile URL + QR SVG
        current_ip["value"] = "192.168.10.99"
        pkt3 = syn.on_snapshot_captured(snap2)
        assert pkt3 is not None
        assert pkt3.transition == "lan_changed"
        assert pkt3.lan_ip == "192.168.10.99"
        assert "192.168.10.99" in pkt3.mobile_url
        assert pkt3.qr_svg != pkt2.qr_svg

        stats = syn.stats()
        assert stats["snapshots_seen"] == 4
        assert stats["packets_emitted"] == 3
        assert stats["deduped"] == 1
        await bus.drain()
        assert len(received) == 3
    finally:
        syn.detach()
        await eng.stop()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_blocking_dialog_uia_summary_and_remote_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.remote_bridge.get_lan_ip", lambda: "192.168.1.50")
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    received: list[Event] = []
    bus.subscribe(PAIRING_QR_TOPIC, received.append)

    dialog_snap = _make_snapshot(
        hwnd=4001,
        process="updater.exe",
        title="Connection Error",
        class_name="#32770",
        window_rect=Rect(600, 350, 1000, 550),
    )
    elements = [
        UIAElement(
            som_id=1,
            name="Retry",
            control_type="Button",
            automation_id="btnRetry",
            x=700,
            y=480,
            width=80,
            height=30,
            hwnd=4001,
            focused=True,
        ),
        UIAElement(
            som_id=2,
            name="Cancel",
            control_type="Button",
            automation_id="btnCancel",
            x=800,
            y=480,
            width=80,
            height=30,
            hwnd=4001,
        ),
    ]

    eng = RemoteBridgeEngine(config_path=tmp_path / "rb.json", bus=bus, attach_window_synapse=False)
    syn = Win32WindowRemoteBridgeSynapse(
        eng,
        bus=bus,
        snapshot_provider=lambda own_pid, hwnd=None: dialog_snap,
        uia_elements_provider=lambda hwnd: elements,
    )
    syn.bind_bus(bus)
    try:
        bus.emit_nowait(
            Event(topic=GROUNDING_REQUEST_TOPIC, payload={"hwnd": 4001}, source="test")
        )
        await bus.drain()

        assert len(received) == 1
        p = received[0].payload
        assert p["transition"] == "remote_request"
        assert p["grounding_mode"] == "blocking_dialog"
        assert p["uia_summary"]["is_blocking_dialog"] is True
        assert p["uia_summary"]["node_count"] == 2
        assert p["uia_summary"]["primary_som_target"]["name"] == "Retry"
        assert syn.stats()["remote_requests"] == 1
    finally:
        syn.detach()
        await eng.stop()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_win32_window_sense_fullscreen_emits_pairing_qr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.remote_bridge.get_lan_ip", lambda: "192.168.1.77")
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    received: list[Event] = []
    bus.subscribe(PAIRING_QR_TOPIC, received.append)

    eng = RemoteBridgeEngine(config_path=tmp_path / "rb.json", bus=bus)
    state = {"quns": QUNS_ACCEPTS_NOTIFICATIONS, "hwnd": 5001}

    class _Ctx:
        def __init__(self, b: EventBus) -> None:
            self.bus = b

    sense = ww.Win32WindowSense(
        foreground_hwnd_provider=lambda: state["hwnd"],
        window_info_provider=lambda h: WindowInfo(h, 5500, 123, "player.exe", "Movie", "PlayerWnd"),
        rect_provider=lambda h: Rect(0, 0, 1920, 1080) if state["quns"] == QUNS_RUNNING_D3D_FULL_SCREEN else Rect(100, 100, 900, 600),
        raw_rect_provider=lambda h: Rect(0, 0, 1920, 1080) if state["quns"] == QUNS_RUNNING_D3D_FULL_SCREEN else Rect(100, 100, 900, 600),
        monitor_info_provider=lambda h: (Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), True),
        maximized_provider=lambda h: False,
        visible_provider=lambda h: True,
        quns_provider=lambda: state["quns"],
        shell_checker=lambda h, c: False,
    )
    sense._ctx = _Ctx(bus)  # type: ignore[assignment]
    try:
        state["quns"] = QUNS_RUNNING_D3D_FULL_SCREEN
        assert sense._evaluate_fullscreen() is True
        state["quns"] = QUNS_ACCEPTS_NOTIFICATIONS
        assert sense._evaluate_fullscreen() is False
        await bus.drain()

        assert len(received) == 2
        assert received[0].payload["fullscreen_decision"]["is_fullscreen"] is True
        assert received[0].payload["grounding_mode"] == "fullscreen_companion"
        assert received[1].payload["transition"] == "fullscreen_exited"
    finally:
        await eng.stop()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_detach_unregisters_hook_and_replay_last(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.remote_bridge.get_lan_ip", lambda: "192.168.1.99")
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    received: list[Event] = []
    bus.subscribe(PAIRING_QR_TOPIC, received.append)

    snap = _make_snapshot(hwnd=6001, title="ReplayMe")
    ww._notify_snapshot_hooks(snap)

    replayed: list[ww.FullscreenSnapshot] = []
    unreg_replay = ww.register_snapshot_hook(replayed.append, replay_last=True)
    try:
        assert len(replayed) == 1
        assert replayed[0].hwnd == 6001
    finally:
        unreg_replay()

    eng = RemoteBridgeEngine(config_path=tmp_path / "rb.json", bus=bus)
    await eng.stop()

    ww._notify_snapshot_hooks(_make_snapshot(hwnd=6002, title="AfterDetach"))
    await bus.drain()
    assert received == []

    # Also verify idle desktop grounding mode helper
    idle = _make_snapshot(hwnd=0, is_shell_or_desktop=True)
    assert classify_grounding_mode(idle, ww.FullscreenDecision(False, "no_foreground_window")) == "idle_desktop"
    await bus.shutdown()
