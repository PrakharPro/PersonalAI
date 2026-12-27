from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.shades import resolve_tool_authorities
from core.synapses.win32_window_tool_forge_synapse import Win32WindowToolForgeSynapse
from core.tool_forge import ToolForge, register_forge_tools
from core.tools.registry import ToolContext, ToolRegistry
from plugins.senses._win32 import QUNS_ACCEPTS_NOTIFICATIONS, QUNS_RUNNING_D3D_FULL_SCREEN, Rect
from plugins.senses.win32_window import FullscreenSnapshot


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[object] = []

    def emit_nowait(self, event: object) -> None:
        self.events.append(event)


def _normal_snapshot(hwnd: int = 4242) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=QUNS_ACCEPTS_NOTIFICATIONS,
        hwnd=hwnd,
        pid=100,
        tid=101,
        process="app.exe",
        title="Network Error",
        class_name="#32770",
        is_visible_uncloaked=True,
        is_shell_or_desktop=False,
        is_maximized_with_chrome=False,
        window_rect=Rect(100, 100, 600, 400),
        monitor_rect=Rect(0, 0, 1920, 1080),
        monitor_is_primary=True,
        own_pid=999,
    )


def _fullscreen_snapshot(hwnd: int = 5151) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=QUNS_RUNNING_D3D_FULL_SCREEN,
        hwnd=hwnd,
        pid=200,
        tid=201,
        process="game.exe",
        title="Game",
        class_name="UnityWndClass",
        is_visible_uncloaked=True,
        is_shell_or_desktop=False,
        is_maximized_with_chrome=False,
        window_rect=Rect(0, 0, 1920, 1080),
        monitor_rect=Rect(0, 0, 1920, 1080),
        monitor_is_primary=True,
        own_pid=999,
    )


def _sample_dialog_tree() -> dict:
    return {
        "hwnd": 4242,
        "name": "Network Error",
        "class_name": "#32770",
        "control_type": "Dialog",
        "rect": [100, 100, 500, 300],
        "children": [
            {
                "hwnd": 4243,
                "name": "Connection lost with API_KEY=sk-proj-supersecret9876543210",
                "control_type": "Text",
                "automation_id": "msg_text",
                "rect": [120, 140, 420, 40],
            },
            {
                "hwnd": 4244,
                "name": "Password",
                "control_type": "Edit",
                "automation_id": "pwd_box",
                "value": "hunter2-secret-pass",
                "is_password": True,
                "rect": [120, 190, 260, 28],
            },
            {
                "hwnd": 4245,
                "name": "Retry",
                "control_type": "Button",
                "automation_id": "btn_retry",
                "rect": [120, 240, 100, 32],
            },
            {
                "hwnd": 4246,
                "name": "Cancel",
                "control_type": "Button",
                "automation_id": "btn_cancel",
                "rect": [240, 240, 100, 32],
            },
            {
                "hwnd": 4247,
                "name": "Permanently Delete Cache",
                "control_type": "Button",
                "automation_id": "btn_wipe",
                "rect": [360, 240, 180, 32],
            },
        ],
    }


def _make_ctx(registry: ToolRegistry, bus: _FakeBus | None = None) -> ToolContext:
    return ToolContext(active_workspace_path=".", registry=registry, bus=bus)


def test_register_forge_tools_wires_win32_uia_bridge(tmp_path: Path) -> None:
    registry = ToolRegistry()
    forge = ToolForge(registry, forged_dir=tmp_path)
    register_forge_tools(registry, forge)

    assert registry.get("forge_tool") is not None
    assert registry.get("forge_manage") is not None
    assert registry.get("win32_uia_forge_tool") is not None
    assert "tool_forge" in resolve_tool_authorities("win32_uia_forge_tool")


def test_fullscreen_snapshot_blocks_forging_unless_overridden(tmp_path: Path) -> None:
    registry = ToolRegistry()
    bus = _FakeBus()
    forge = ToolForge(registry, forged_dir=tmp_path, bus=bus)
    synapse = Win32WindowToolForgeSynapse(snapshot_provider=lambda _pid: _fullscreen_snapshot())

    blocked = synapse.forge_tool_from_uia(
        tool_forge=forge,
        registry=registry,
        bus=bus,
        tree_provider=lambda _h: _sample_dialog_tree(),
    )
    assert blocked["ok"] is False
    assert blocked["forged"] is False
    assert blocked["blocked_by_fullscreen"] is True
    assert blocked["fullscreen_reason"] == "quns_d3d"
    assert any(getattr(ev, "topic", "") == "synapse.win32_uia_tool_forge.blocked" for ev in bus.events)

    allowed = synapse.forge_tool_from_uia(
        tool_forge=forge,
        registry=registry,
        bus=bus,
        tree_provider=lambda _h: _sample_dialog_tree(),
        allow_fullscreen=True,
    )
    assert allowed["ok"] is True
    assert allowed["forged"] is True
    assert registry.get(allowed["name"]) is not None


def test_password_and_inline_secret_redaction_before_forging(tmp_path: Path) -> None:
    registry = ToolRegistry()
    forge = ToolForge(registry, forged_dir=tmp_path)
    synapse = Win32WindowToolForgeSynapse(snapshot_provider=lambda _pid: _normal_snapshot())

    res = synapse.forge_tool_from_uia(
        tool_forge=forge,
        registry=registry,
        tree_provider=lambda _h: _sample_dialog_tree(),
    )
    assert res["ok"] is True
    tool_src = (tmp_path / f"{res['slug']}.py").read_text(encoding="utf-8")
    assert "hunter2-secret-pass" not in tool_src
    assert "sk-proj-supersecret9876543210" not in tool_src
    assert res["plan"]["redacted_count"] >= 1


def test_win32_uia_forge_tool_end_to_end_real_non_echo_execution(tmp_path: Path) -> None:
    registry = ToolRegistry()
    bus = _FakeBus()
    forge = ToolForge(registry, forged_dir=tmp_path, bus=bus)
    register_forge_tools(registry, forge)

    spec = registry.get("win32_uia_forge_tool")
    assert spec is not None
    ctx = _make_ctx(registry, bus)

    raw_forge = asyncio.run(
        spec.handler(
            {
                "action": "forge",
                "hwnd": 4242,
                "controls": [_sample_dialog_tree()],
                "snapshot": {
                    "quns_state": QUNS_ACCEPTS_NOTIFICATIONS,
                    "hwnd": 4242,
                    "pid": 100,
                    "tid": 101,
                    "process": "app.exe",
                    "title": "Network Error",
                    "class_name": "#32770",
                    "window_rect": [100, 100, 600, 400],
                    "monitor_rect": [0, 0, 1920, 1080],
                    "monitor_is_primary": True,
                },
            },
            ctx,
        )
    )
    assert raw_forge.ok is True
    forged_payload = json.loads(raw_forge.output)
    assert forged_payload["forged"] is True
    forged_spec = registry.get(forged_payload["name"])
    assert forged_spec is not None

    r_retry = json.loads(asyncio.run(forged_spec.handler({"query": "Retry"}, ctx)).output)
    r_cancel = json.loads(asyncio.run(forged_spec.handler({"query": "Cancel"}, ctx)).output)
    r_none = json.loads(asyncio.run(forged_spec.handler({"query": "nonexistent_btn"}, ctx)).output)
    r_safe_del = json.loads(asyncio.run(forged_spec.handler({"query": "Delete", "allow_destructive": False}, ctx)).output)
    r_allow_del = json.loads(asyncio.run(forged_spec.handler({"query": "Delete", "allow_destructive": True}, ctx)).output)

    assert r_retry["matched_count"] == 1
    assert r_retry["recommended_action"]["name"] == "Retry"
    assert r_retry["recommended_action"]["center"] == [170, 256]

    assert r_cancel["matched_count"] == 1
    assert r_cancel["recommended_action"]["name"] == "Cancel"
    assert r_cancel["recommended_action"]["center"] == [290, 256]

    assert r_none["matched_count"] == 0
    assert r_none["has_match"] is False
    assert r_none["recommended_action"] is None

    assert r_safe_del["matched_count"] == 0
    assert r_allow_del["matched_count"] == 1
    assert r_allow_del["recommended_action"]["is_destructive"] is True


def test_win32_uia_forge_tool_inspect_action(tmp_path: Path) -> None:
    registry = ToolRegistry()
    forge = ToolForge(registry, forged_dir=tmp_path)
    register_forge_tools(registry, forge)

    spec = registry.get("win32_uia_forge_tool")
    assert spec is not None
    res = asyncio.run(
        spec.handler(
            {
                "action": "inspect",
                "hwnd": 4242,
                "controls": [_sample_dialog_tree()],
                "snapshot": {
                    "quns_state": QUNS_ACCEPTS_NOTIFICATIONS,
                    "hwnd": 4242,
                    "pid": 100,
                    "tid": 101,
                    "process": "app.exe",
                    "title": "Network Error",
                    "class_name": "#32770",
                    "window_rect": [100, 100, 600, 400],
                    "monitor_rect": [0, 0, 1920, 1080],
                    "monitor_is_primary": True,
                },
            },
            _make_ctx(registry),
        )
    )
    assert res.ok is True
    data = json.loads(res.output)
    assert data["action"] == "inspect"
    assert data["fullscreen"]["is_fullscreen"] is False
    assert data["plan"]["dialog_kind"] == "error_dialog"
    assert data["plan"]["control_count"] >= 4
    assert registry.get(data["plan"]["tool_name"]) is None
