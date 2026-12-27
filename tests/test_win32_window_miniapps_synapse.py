from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus, Priority
from core.miniapps import AppStudioEngine, register_miniapp_tools
from core.synapses.win32_window_miniapps_synapse import (
    Win32WindowMiniappsSynapse,
    inject_window_context_shim,
    register_window_miniapps_synapse,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from plugins.senses._win32 import (
    QUNS_ACCEPTS_NOTIFICATIONS,
    QUNS_PRESENTATION_MODE,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    Rect,
)
from plugins.senses.win32_window import FullscreenSnapshot, _notify_snapshot_hooks


def _make_snapshot(
    *,
    quns_state: int = QUNS_ACCEPTS_NOTIFICATIONS,
    hwnd: int = 101,
    pid: int = 4242,
    process: str = "code.exe",
    title: str = "editor.py - VS Code",
    class_name: str = "Chrome_WidgetWin_1",
    is_visible_uncloaked: bool = True,
    is_shell_or_desktop: bool = False,
    is_maximized_with_chrome: bool = False,
    window_rect: Rect | None = Rect(100, 100, 1100, 700),
    monitor_rect: Rect | None = Rect(0, 0, 1920, 1080),
    monitor_is_primary: bool = True,
    own_pid: int = 9999,
) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=quns_state,
        hwnd=hwnd,
        pid=pid,
        tid=1,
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


def test_in_memory_overlay_leaves_disk_html_untouched(tmp_path: Path) -> None:
    apps_dir = tmp_path / "miniapps"
    engine = AppStudioEngine(apps_dir=apps_dir)
    disk_html_path = apps_dir / "regex_json_studio" / "index.html"
    original_disk_html = disk_html_path.read_text(encoding="utf-8")
    try:
        assert isinstance(engine._win32_window_synapse, Win32WindowMiniappsSynapse)
        snap = _make_snapshot(
            quns_state=QUNS_RUNNING_D3D_FULL_SCREEN,
            hwnd=202,
            process="eldenring.exe",
            title="ELDEN RING",
            window_rect=Rect(0, 0, 1920, 1080),
        )
        _notify_snapshot_hooks(snap)
        ctx = engine.get_window_context()
        assert ctx["is_fullscreen"] is True
        assert ctx["desktop_mode"] == "fullscreen_game"

        # Served HTML has in-memory shim overlay; on-disk index.html is byte-for-byte untouched
        served_app = engine.get_app("regex_json_studio")
        assert served_app is not None
        assert "data-kiri-window-context-shim" in served_app["html"]
        assert "ELDEN RING" in served_app["html"]
        assert disk_html_path.read_text(encoding="utf-8") == original_disk_html
        assert "data-kiri-window-context-shim" not in original_disk_html
    finally:
        engine.detach_window_synapse()

    assert engine._win32_window_synapse is None
    _notify_snapshot_hooks(_make_snapshot(hwnd=303, process="notepad.exe", title="After Detach"))
    assert engine.get_window_context() == {}


def test_inject_window_context_shim_is_idempotent_and_escapes_script_tag() -> None:
    html = "<!DOCTYPE html><html><head><title>Demo</title></head><body>Hi</body></html>"
    first = inject_window_context_shim(
        "demo", html, {"title": "Bad</script>Title", "is_fullscreen": True}, command={"action_name": "pause"}
    )
    assert first.count('data-kiri-window-context-shim="1"') == 1
    assert "</script>Title" not in first
    assert r"<\/script>Title" in first
    assert '"action_name": "pause"' in first

    second = inject_window_context_shim("demo", first, {"title": "Updated", "is_fullscreen": False})
    assert second.count('data-kiri-window-context-shim="1"') == 1
    assert "Updated" in second
    assert r"<\/script>Title" not in second


@pytest.mark.asyncio
async def test_fullscreen_enter_exit_duration_callbacks_and_events(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    received_events: list[Any] = []
    bus.subscribe("synapse.win32_window_miniapps.context_updated", lambda ev: received_events.append(ev))

    now_val = [100.0]
    engine = AppStudioEngine(apps_dir=tmp_path / "miniapps", bus=bus, attach_window_synapse=False)
    synapse = register_window_miniapps_synapse(engine, bus=bus, clock=lambda: now_val[0])
    callback_hits: list[dict[str, Any]] = []

    def _good_cb(ctx: dict[str, Any]) -> None:
        callback_hits.append(ctx)

    def _boom_cb(_ctx: dict[str, Any]) -> None:
        raise RuntimeError("callback failure isolated")

    unreg = synapse.register_callback(_good_cb, slug="*")
    synapse.register_callback(_boom_cb, slug="*")

    try:
        engine.set_state("command_scratchpad", {"notes": "keep me"})

        pres = _make_snapshot(
            quns_state=QUNS_PRESENTATION_MODE,
            hwnd=501,
            process="powerpnt.exe",
            title="Deck.pptx",
            window_rect=Rect(0, 0, 1920, 1080),
        )
        res_enter = synapse.on_snapshot_captured(pres)
        assert res_enter is not None
        assert res_enter["transition"] == "fullscreen_enter"
        assert res_enter["desktop_mode"] == "presentation"
        assert "command_scratchpad" in res_enter["synced_slugs"]

        # State on disk is not polluted by passive window events
        assert engine.get_state("command_scratchpad") == {"notes": "keep me"}
        served = engine.get_app("command_scratchpad")
        assert served is not None and "Deck.pptx" in served["html"]

        now_val[0] = 142.5
        normal = _make_snapshot(
            quns_state=QUNS_ACCEPTS_NOTIFICATIONS,
            hwnd=501,
            process="code.exe",
            title="Work",
            window_rect=Rect(100, 100, 1060, 640),
        )
        res_exit = synapse.on_snapshot_captured(normal)
        assert res_exit is not None and res_exit["transition"] == "fullscreen_exit"
        exit_ctx = engine.get_window_context()
        assert exit_ctx["fullscreen_duration_s"] == 42.5
        assert exit_ctx["desktop_mode"] == "idle"
        assert len(callback_hits) == 2
        unreg()

        await bus.drain()
        assert len(received_events) == 2
        assert all(ev.priority == Priority.HIGH for ev in received_events)
    finally:
        synapse.detach()
        await bus.shutdown()


def test_shell_own_pid_and_focus_cooldown_rules(tmp_path: Path) -> None:
    now_val = [10.0]
    engine = AppStudioEngine(apps_dir=tmp_path / "miniapps", attach_window_synapse=False)
    synapse = register_window_miniapps_synapse(engine, focus_cooldown_s=5.0, clock=lambda: now_val[0])
    try:
        assert synapse.on_snapshot_captured(_make_snapshot(hwnd=0)) is None
        assert synapse.on_snapshot_captured(_make_snapshot(is_shell_or_desktop=True)) is None
        assert synapse.on_snapshot_captured(_make_snapshot(pid=9999, own_pid=9999)) is None

        first = synapse.on_snapshot_captured(_make_snapshot(hwnd=11, process="a.exe", title="A"))
        assert first is not None and first["transition"] == "window_focus"

        now_val[0] = 12.0
        assert synapse.on_snapshot_captured(_make_snapshot(hwnd=12, process="b.exe", title="B")) is None

        now_val[0] = 12.5
        fs = synapse.on_snapshot_captured(
            _make_snapshot(hwnd=13, process="vlc.exe", title="Movie", window_rect=Rect(0, 0, 1920, 1080))
        )
        assert fs is not None and fs["transition"] == "fullscreen_enter"
        assert fs["desktop_mode"] == "fullscreen_media"
    finally:
        synapse.detach()


@pytest.mark.asyncio
async def test_split_read_only_window_context_and_active_desktop_action_tools(tmp_path: Path) -> None:
    engine = AppStudioEngine(apps_dir=tmp_path / "miniapps", attach_window_synapse=False)
    reg = ToolRegistry()
    register_miniapp_tools(reg, engine)
    ctx = ToolContext(registry=reg)
    try:
        wc_spec = reg.get("app_studio_window_context")
        assert wc_spec is not None
        assert wc_spec.tier == ToolTier.READ_ONLY
        assert wc_spec.mutating is False

        # app_studio_manage no longer exposes window_context
        r_old = await reg.execute("app_studio_manage", {"action": "window_context"}, ctx)
        assert r_old.ok is False

        syn = engine._win32_window_synapse
        assert isinstance(syn, Win32WindowMiniappsSynapse)
        syn.on_snapshot_captured(
            _make_snapshot(
                quns_state=QUNS_RUNNING_D3D_FULL_SCREEN,
                hwnd=77,
                process="game.exe",
                title="Boss Fight",
                window_rect=Rect(0, 0, 1920, 1080),
            )
        )

        # Read-only window_context returns ONLY ok and window_context (no raw stats/transitions)
        r_wc = await reg.execute("app_studio_window_context", {}, ctx)
        assert r_wc.ok, r_wc.output
        data = json.loads(r_wc.output)
        assert set(data.keys()) == {"ok", "window_context"}
        assert data["window_context"]["process"] == "game.exe"

        # Tier resolver: adapt_layout without persist is READ_ONLY; persist=True is SAFE_WRITE
        act_spec = reg.get("app_studio_desktop_action")
        assert act_spec is not None and act_spec.tier_resolver is not None
        assert act_spec.tier_resolver({"command": "adapt_layout"}) == ToolTier.READ_ONLY
        assert act_spec.tier_resolver({"command": "dispatch_command", "persist": True}) == ToolTier.SAFE_WRITE

        r_adapt = await reg.execute(
            "app_studio_desktop_action",
            {"command": "adapt_layout", "slug": "deep_work_timer"},
            ctx,
        )
        assert r_adapt.ok, r_adapt.output
        directives = json.loads(r_adapt.output)["envelope"]["directives"]
        assert directives["compact_mode"] is True
        assert directives["pause_background_timers"] is True
        assert directives["recommended_fps"] == 0

        # Validation: invalid action_name & persist without confirm rejected
        r_bad = await reg.execute(
            "app_studio_desktop_action",
            {"command": "dispatch_command", "slug": "deep_work_timer", "action_name": "BAD NAME!"},
            ctx,
        )
        assert r_bad.ok is False
        r_unconf = await reg.execute(
            "app_studio_desktop_action",
            {"command": "dispatch_command", "slug": "deep_work_timer", "action_name": "pause", "persist": True},
            ctx,
        )
        assert r_unconf.ok is False

        # Confirmed persist preserves existing state keys
        engine.set_state("deep_work_timer", {"sessions": ["s1"]})
        r_pers = await reg.execute(
            "app_studio_desktop_action",
            {
                "command": "dispatch_command",
                "slug": "deep_work_timer",
                "action_name": "pause_timer",
                "payload": {"reason": "game"},
                "persist": True,
                "confirm": True,
            },
            ctx,
        )
        assert r_pers.ok, r_pers.output
        st = engine.get_state("deep_work_timer")
        assert st["sessions"] == ["s1"]
        assert st["_desktop_command"]["action_name"] == "pause_timer"

        # Bind reactive trigger & verify automatic dispatch on matching snapshot
        r_bind = await reg.execute(
            "app_studio_desktop_action",
            {
                "command": "bind_trigger",
                "slug": "deep_work_timer",
                "event_kind": "fullscreen_exit",
                "action_name": "resume_timer",
                "payload": {"auto": True},
                "trigger_id": "t_resume",
            },
            ctx,
        )
        assert r_bind.ok, r_bind.output
        res_exit = syn.on_snapshot_captured(_make_snapshot(hwnd=77, process="code.exe", title="VS Code"))
        assert res_exit is not None and res_exit["triggers_fired"] == 1
        app_after = engine.get_app("deep_work_timer")
        assert app_after is not None and '"action_name": "resume_timer"' in app_after["html"]

        r_clr = await reg.execute(
            "app_studio_desktop_action",
            {"command": "clear_trigger", "trigger_id": "t_resume"},
            ctx,
        )
        assert r_clr.ok and json.loads(r_clr.output)["removed"] == 1
    finally:
        engine.detach_window_synapse()
