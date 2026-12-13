from __future__ import annotations

import ast
import asyncio
import ctypes
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from core.bus import Event, EventBus
from core.loader import PluginContext
from plugins.senses import _win32
from plugins.senses._win32 import (
    CHILDID_SELF,
    DWMWA_EXTENDED_FRAME_BOUNDS,
    EVENT_OBJECT_LOCATIONCHANGE,
    EVENT_SYSTEM_FOREGROUND,
    OBJID_WINDOW,
    Rect,
    WindowInfo,
    get_extended_frame_bounds,
)
from plugins.senses.win32_window import Win32WindowSense
from ui.protocol import OVERLAY_WINDOW_TITLE

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp() -> Any:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class _FakeHookThread:
    def __init__(
        self,
        *,
        events: tuple[int, ...],
        callback: Any,
        location_callback: Any = None,
        namechange_callback: Any = None,
        name: str = "",
    ) -> None:
        self.events = tuple(events)
        self.callback = callback
        self.location_callback = location_callback
        self.namechange_callback = namechange_callback
        self.name = name
        self.started = False
        self.stopped = False
        self.location_tid_history: list[int] = []
        self.namechange_tid_history: list[int] = []

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def set_location_hook_thread(self, tid: int) -> None:
        self.location_tid_history.append(tid)

    def set_namechange_hook_thread(self, tid: int) -> None:
        self.namechange_tid_history.append(tid)


def _make_ctx(bus: EventBus, config: dict[str, Any] | None = None) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config or {},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.v2_overlay_geometry"),
    )


# ---------------------------------------------------------------------------
# 1. Win32 DWM Extended Frame Bounds & Coalesced Window Geometry
# ---------------------------------------------------------------------------


def test_dwm_extended_frame_bounds_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert DWMWA_EXTENDED_FRAME_BOUNDS == 9
    if not hasattr(_win32, "dwmapi") or _win32.dwmapi is None:
        pytest.skip("Win32 dwmapi not available")

    class _FakeDwmapi:
        def __init__(self, hr: int, rect_vals: tuple[int, int, int, int]) -> None:
            self.hr = hr
            self.rect_vals = rect_vals
            self.calls: list[tuple[int, int]] = []

        def DwmGetWindowAttribute(self, hwnd: Any, attr: Any, buf: Any, size: Any) -> int:
            self.calls.append((int(getattr(attr, "value", attr)), int(getattr(size, "value", size))))
            if self.hr == 0:
                rect_ptr = ctypes.cast(buf, ctypes.POINTER(_win32.RECT))
                rect_ptr.contents.left = self.rect_vals[0]
                rect_ptr.contents.top = self.rect_vals[1]
                rect_ptr.contents.right = self.rect_vals[2]
                rect_ptr.contents.bottom = self.rect_vals[3]
            return self.hr

    fake_dwm = _FakeDwmapi(0, (107, 80, 1293, 913))
    monkeypatch.setattr(_win32, "dwmapi", fake_dwm)
    monkeypatch.setattr(_win32, "get_window_rect", lambda hwnd: Rect(100, 80, 1300, 920))

    bounds = get_extended_frame_bounds(12345)
    assert bounds == Rect(107, 80, 1293, 913)
    assert fake_dwm.calls[0][0] == 9

    # Non-zero HRESULT falls back cleanly to GetWindowRect
    fake_dwm_fail = _FakeDwmapi(-2147467259, (0, 0, 0, 0))
    monkeypatch.setattr(_win32, "dwmapi", fake_dwm_fail)
    assert get_extended_frame_bounds(12345) == Rect(100, 80, 1300, 920)


async def test_win32_window_coalesced_geometry_and_companion_ignore() -> None:
    bus = EventBus()
    geom_events: list[Event] = []
    changed_events: list[Event] = []
    bus.subscribe("sense.window.geometry", lambda ev: geom_events.append(ev))
    bus.subscribe("sense.window.changed", lambda ev: changed_events.append(ev))

    current_hwnd = 101
    windows = {
        101: WindowInfo(101, 1001, 501, "Code.exe", "overlay.py", "Chrome_WidgetWin_1"),
        202: WindowInfo(202, 1002, 502, "python.exe", OVERLAY_WINDOW_TITLE, "Qt6Window"),
        303: WindowInfo(303, 1003, 503, "explorer.exe", "", "Progman"),
    }
    rects = {
        101: Rect(200, 180, 1200, 900),
        202: Rect(1700, 900, 1856, 1056),
        303: Rect(0, 0, 1920, 1080),
    }

    sense = Win32WindowSense(
        hook_factory=_FakeHookThread,
        window_info_provider=lambda hwnd: windows.get(hwnd),
        foreground_hwnd_provider=lambda: current_hwnd,
        rect_provider=lambda hwnd: rects.get(hwnd),
        monitor_info_provider=lambda hwnd: (Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), True),
        maximized_provider=lambda hwnd: False,
        shell_checker=lambda hwnd, cls: cls == "Progman",
    )
    await sense.start(_make_ctx(bus, {"debounce_ms": 20, "location_coalesce_ms": 40, "emit_initial": True}))
    await bus.drain()

    hook: _FakeHookThread = sense._hook_thread
    assert hook.location_tid_history == [501]
    assert len(geom_events) == 1
    assert geom_events[0].payload["hwnd"] == 101
    assert geom_events[0].payload["rect_phys"] == [200, 180, 1200, 900]
    assert geom_events[0].payload["mon_rc_phys"] == [0, 0, 1920, 1080]
    assert geom_events[0].payload["is_maximized"] is False
    assert geom_events[0].payload["is_shell"] is False
    assert geom_events[0].payload["provenance"] == "external_untrusted"

    # Sub-2px jitter is ignored; rapid burst coalesces at 40ms to final rect
    rects[101] = Rect(201, 180, 1201, 900)
    hook.location_callback(EVENT_OBJECT_LOCATIONCHANGE, 101, OBJID_WINDOW, CHILDID_SELF, 501, 1)
    await asyncio.sleep(0.06)
    await bus.drain()
    assert len(geom_events) == 1  # < 2px skipped

    rects[101] = Rect(240, 200, 1240, 920)
    hook.location_callback(EVENT_OBJECT_LOCATIONCHANGE, 101, OBJID_WINDOW, CHILDID_SELF, 501, 2)
    await asyncio.sleep(0.01)
    rects[101] = Rect(280, 220, 1280, 940)
    hook.location_callback(EVENT_OBJECT_LOCATIONCHANGE, 101, OBJID_WINDOW, CHILDID_SELF, 501, 3)
    # Non-window/child/background hwnd ignored
    hook.location_callback(EVENT_OBJECT_LOCATIONCHANGE, 101, -4, CHILDID_SELF, 501, 4)
    hook.location_callback(EVENT_OBJECT_LOCATIONCHANGE, 999, OBJID_WINDOW, CHILDID_SELF, 501, 5)
    await asyncio.sleep(0.07)
    await bus.drain()
    assert len(geom_events) == 2
    assert geom_events[1].payload["rect_phys"] == [280, 220, 1280, 940]

    # Companion window unhooks location hook & emits nothing
    current_hwnd = 202
    hook.callback(EVENT_SYSTEM_FOREGROUND, 202, OBJID_WINDOW, CHILDID_SELF, 502, 6)
    await asyncio.sleep(0.05)
    await bus.drain()
    assert hook.location_tid_history[-1] == 0
    assert len(geom_events) == 2
    assert len(changed_events) == 1

    # Shell window emits is_shell=True and keeps location_tid=0
    current_hwnd = 303
    hook.callback(EVENT_SYSTEM_FOREGROUND, 303, OBJID_WINDOW, CHILDID_SELF, 503, 7)
    await asyncio.sleep(0.05)
    await bus.drain()
    assert hook.location_tid_history[-1] == 0
    assert len(geom_events) == 3
    assert geom_events[-1].payload["is_shell"] is True

    await sense.stop()


# ---------------------------------------------------------------------------
# 2. Import Ceiling, PROP_SLOTS, DPI Math & Spatial Modes
# ---------------------------------------------------------------------------


def test_overlay_import_ceiling_and_prop_slots() -> None:
    import ui.overlay as ov

    assert ov.PROP_SLOTS["rsi_wrench"] == (176, 92, 246, 160)
    # Ensure rsi_wrench does not overlap headphones, notebook, coffee, or zzz
    rw = ov.PROP_SLOTS["rsi_wrench"]
    for name, box in ov.PROP_SLOTS.items():
        if name == "rsi_wrench":
            continue
        overlap_x = min(rw[2], box[2]) - max(rw[0], box[0])
        overlap_y = min(rw[3], box[3]) - max(rw[1], box[1])
        assert not (overlap_x > 0 and overlap_y > 0), f"rsi_wrench overlaps {name}"

    src = (PROJECT_ROOT / "ui" / "overlay.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = {"PIL", "numpy", "sqlite3", "PySide6.QtQuick", "PySide6.QtQml", "core.brain", "core.memory"}
    assert not (imported & forbidden)


def test_dpi_conversion_and_four_spatial_modes() -> None:
    from ui.overlay import compute_spatial_target, phys_rect_to_dip

    # Secondary 150% DPI monitor starting at logical x=1920, physical origin (2880, 0)
    dip = phys_rect_to_dip(
        rect_phys=[3180, 270, 4380, 1170],
        mon_rc_phys=[2880, 0, 5760, 1620],
        screen_geo_dip=(1920, 0, 1920, 1080),
        dpr=1.5,
    )
    assert dip == (2120.0, 180.0, 800.0, 600.0)

    avail = (0, 0, 1920, 1040)
    avatar_size = (156, 156)

    # 1. perched_window with caption-button exclusion (>= 156 DIP from win_right_dip)
    mode, tx, ty, tilt = compute_spatial_target(
        "auto",
        avatar_size=avatar_size,
        avail_rect=avail,
        win_rect_dip=(200.0, 200.0, 600.0, 500.0),
        is_maximized=False,
        is_shell=False,
    )
    assert mode == "perched_window"
    assert ty == 200 - 156 + 2
    assert tx + 156 <= (200 + 600) - 156
    assert tilt == 0.0

    # 2. edge_peek on maximized window (hover slides back out)
    mode_peek, px_peek, _py_peek, tilt_peek = compute_spatial_target(
        "auto",
        avatar_size=avatar_size,
        avail_rect=avail,
        win_rect_dip=(0.0, 0.0, 1920.0, 1040.0),
        is_maximized=True,
        hovered=False,
    )
    assert mode_peek == "edge_peek"
    assert px_peek > 1920 - 156
    assert tilt_peek == -12.0

    mode_hover, px_hover, _py_hover, tilt_hover = compute_spatial_target(
        "auto",
        avatar_size=avatar_size,
        avail_rect=avail,
        win_rect_dip=(0.0, 0.0, 1920.0, 1040.0),
        is_maximized=True,
        hovered=True,
    )
    assert mode_hover == "edge_peek"
    assert px_hover <= 1920 - 156
    assert tilt_hover == 0.0

    # 3. taskbar_dock when shell / insufficient headroom (< 96 DIP) / idle >= 30s
    mode_shell, dx, dy, _ = compute_spatial_target(
        "auto",
        avatar_size=avatar_size,
        avail_rect=avail,
        win_rect_dip=(0.0, 0.0, 1920.0, 1080.0),
        is_shell=True,
    )
    assert mode_shell == "taskbar_dock"
    assert dx == 1920 - 156 - 16
    assert dy == 1040 - 156

    mode_low_head, *_ = compute_spatial_target(
        "auto",
        avatar_size=avatar_size,
        avail_rect=avail,
        win_rect_dip=(200.0, 40.0, 800.0, 700.0),
    )
    assert mode_low_head == "taskbar_dock"

    # 4. free_pinned honors custom_offset
    mode_free, fx, fy, _ = compute_spatial_target(
        "free_pinned",
        avatar_size=avatar_size,
        avail_rect=avail,
        win_rect_dip=(200.0, 200.0, 600.0, 500.0),
        custom_offset=(420, 310),
    )
    assert mode_free == "free_pinned"
    assert (fx, fy) == (420, 310)


# ---------------------------------------------------------------------------
# 3. 3-Tier Adaptive Scheduler, Cached Ambient Tint, Manifest Fallback & Perf
# ---------------------------------------------------------------------------


def test_adaptive_scheduler_cached_tint_manifest_and_perf_stats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ui.overlay as ov

    app = _get_qapp()
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text("[overlay]\n", encoding="utf-8")

    fake_now = [100.0]
    fake_idle = [0.0]
    fake_cursor = [(10, 10)]
    sent_msgs: list[dict[str, Any]] = []

    worker = ov.WsClientWorker(ws_url="ws://127.0.0.1:0")
    monkeypatch.setattr(worker, "send", lambda payload: (sent_msgs.append(payload), True)[1])

    overlay = ov.AvatarOverlay(
        ws_worker=worker,
        config_path=cfg_file,
        prefs_path=tmp_path / "prefs.json",
        logical_size=156,
        blink_enabled=True,
        sfx_enabled=False,
        idle_seconds_provider=lambda: fake_idle[0],
        cursor_pos_provider=lambda: fake_cursor[0],
        clock=lambda: fake_now[0],
    )
    try:
        overlay.show()
        app.processEvents()

        # Tier 2 (10 FPS) on active desktop with cadence_bpm > 0
        overlay.set_props(["headphones", "rsi_wrench"])
        overlay._on_ambient_env_msg(
            {
                "type": "set_ambient_env",
                "tint_name": "amber_late_night",
                "tint_hex": "#FFB86C",
                "tint_alpha": 0.12,
                "lamp_mode": "warm_amber",
                "cadence_bpm": 100,
                "tinkering_active": True,
            }
        )
        assert overlay._anim_fps == 10
        assert overlay._anim_timer.interval() == 100
        assert overlay._effective_cadence_bpm == 100

        # Cached ambient tint reused within <= 2% delta, rebuilt on > 2% delta
        pm1 = overlay._get_tinted_pixmap(overlay._current_pixmap, is_blink=False)
        overlay._tint_alpha = 0.13  # +1% <= 2%
        pm2 = overlay._get_tinted_pixmap(overlay._current_pixmap, is_blink=False)
        assert pm2 is pm1
        overlay._tint_alpha = 0.20  # +7% > 2%
        pm3 = overlay._get_tinted_pixmap(overlay._current_pixmap, is_blink=False)
        assert pm3 is not pm1

        # Tier 3 (30 FPS) when cursor enters < 260 DIP proximity while moving
        ax, ay = overlay.x(), overlay.y()
        overlay.evaluate_cursor_proximity(float(ax + 50), float(ay + 50), now=fake_now[0])
        assert overlay._anim_fps == 30
        assert overlay._anim_timer.interval() == 33

        # Tier 1 (0 FPS) when cursor stationary > 4.0s: pauses cadence & blinking, headphones kept
        fake_now[0] += 4.5
        overlay._on_anim_tick()
        assert overlay._anim_fps == 0
        assert overlay._anim_timer.isActive() is False
        assert overlay._effective_cadence_bpm == 0
        assert "headphones" in overlay._active_props
        assert "rsi_wrench" in overlay._active_props

        # get_perf_stats reports counters without waking timer or painting
        paints_before = overlay._paint_count
        overlay._on_perf_stats_requested({"type": "get_perf_stats", "request_id": "req-1"})
        assert sent_msgs[-1]["type"] == "perf_stats"
        assert sent_msgs[-1]["request_id"] == "req-1"
        assert sent_msgs[-1]["paint_count"] == paints_before
        assert sent_msgs[-1]["anim_fps"] == 0
        assert sent_msgs[-1]["active_timers"] == 0
        assert overlay._anim_timer.isActive() is False

        # Idle >= 20s also forces Tier 1 0 FPS even if cursor moved
        fake_now[0] += 1.0
        fake_idle[0] = 25.0
        overlay._last_cursor_move_ts = fake_now[0]
        assert overlay._update_scheduler(now=fake_now[0]) == 0

        # Fullscreen hidden forces 0 FPS and stops all timers
        fake_idle[0] = 0.0
        overlay._on_visibility_msg({"type": "set_visibility", "visible": False, "suspend_render": True, "reason": "fullscreen_entered"})
        assert overlay._anim_fps == 0
        assert overlay._anim_timer.isActive() is False

        # Optional assets/kiri/manifest.json multi-layer loader + per-pose fallback
        kiri_dir = tmp_path / "kiri" / "chill"
        kiri_dir.mkdir(parents=True)
        Image.new("RGBA", (64, 64), (10, 20, 30, 255)).save(kiri_dir / "base.png")
        Image.new("RGBA", (64, 64), (200, 10, 10, 255)).save(kiri_dir / "hair_front.png")
        manifest_file = tmp_path / "kiri" / "manifest.json"
        manifest_file.write_text(
            json.dumps(
                {
                    "poses": {
                        "chill": {
                            "layers": {
                                "base": "chill/base.png",
                                "hair_front": "chill/hair_front.png",
                            }
                        },
                        "copilot": {
                            "layers": {
                                "base": "copilot/missing_file.png",
                            }
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        loaded_chill = ov._load_manifest_pose_layers(manifest_file, "chill")
        assert loaded_chill is not None and len(loaded_chill["layers"]) == 2
        assert ov._load_manifest_pose_layers(manifest_file, "copilot") is None
    finally:
        overlay._tray.hide()
        overlay.close()


# ---------------------------------------------------------------------------
# 4. Click-Dodge, Gravity Ballistics, Poke Recoil & Crown Head-Pat
# ---------------------------------------------------------------------------


def test_click_dodge_gravity_ballistics_and_head_pat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    import ui.overlay as ov

    _get_qapp()
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text("[overlay]\n", encoding="utf-8")

    fake_now = [500.0]
    sent_msgs: list[dict[str, Any]] = []
    monkeypatch.setattr(ov, "play_micro_sfx", lambda *_a, **_kw: True)

    worker = ov.WsClientWorker(ws_url="ws://127.0.0.1:0")
    monkeypatch.setattr(worker, "send", lambda payload: (sent_msgs.append(payload), True)[1])

    overlay = ov.AvatarOverlay(
        ws_worker=worker,
        config_path=cfg_file,
        prefs_path=tmp_path / "prefs.json",
        logical_size=156,
        blink_enabled=False,
        sfx_enabled=False,
        idle_seconds_provider=lambda: 0.0,
        cursor_pos_provider=lambda: (0, 0),
        clock=lambda: fake_now[0],
    )
    try:
        overlay.show()
        avail = overlay._screen_available_rect()

        # 1. Perch on a synthetic window, then trigger lateral click-dodge (36-56 DIP)
        overlay._win_rect_dip = (float(avail[0] + 200), float(avail[1] + 240), 700.0, 500.0)
        overlay._win_is_maximized = False
        overlay._win_is_shell = False
        overlay._requested_spatial_mode = "auto"
        overlay._apply_spatial_placement(animate=False)
        assert overlay._spatial_mode == "perched_window"
        perch_x = overlay.x()

        # Fast horizontal cursor approach toward perched avatar
        overlay.evaluate_cursor_proximity(float(perch_x - 30), float(overlay.y() + 20), now=fake_now[0])
        fake_now[0] += 0.05
        res = overlay.evaluate_cursor_proximity(float(perch_x - 5), float(overlay.y() + 20), now=fake_now[0])
        assert res["dodged"] is True
        assert 36 <= abs(overlay._dodge_offset_x) <= 56
        assert any(m.get("type") == "avatar_spatial_event" and m.get("event") == "dodged" for m in sent_msgs)

        # Disabled in free_pinned
        overlay._dodge_offset_x = 0
        overlay.set_spatial_mode("free_pinned")
        overlay._custom_offset = (400, 300)
        overlay.reanchor()
        overlay.evaluate_cursor_proximity(float(overlay.x() - 30), float(overlay.y() + 20), now=fake_now[0])
        fake_now[0] += 0.05
        res_free = overlay.evaluate_cursor_proximity(float(overlay.x() - 5), float(overlay.y() + 20), now=fake_now[0])
        assert res_free["dodged"] is False

        # 2. Gravity ballistics: falls under g=1800 DIP/s^2, 1 damped bounce, then settles
        overlay.move(avail[0] + 300, avail[1] + 100)
        overlay.drop_with_gravity(vx=60.0, vy=0.0)
        assert overlay._physics_active is True
        assert overlay._anim_fps == 30

        bounced_seen = False
        for _ in range(120):
            overlay._step_gravity(0.033)
            if overlay._bounced:
                bounced_seen = True
            if not overlay._physics_active:
                break
        assert bounced_seen is True
        assert overlay._physics_active is False
        assert overlay.y() == avail[1] + avail[3] - overlay.height()

        # 3. Immediate tactile recoil on single poke click (#1)
        local = QPointF(20.0, 80.0)
        gpf = QPointF(float(overlay.x() + 20), float(overlay.y() + 80))
        overlay.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, local, gpf, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        overlay.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, local, gpf, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
        assert overlay._recoil_active is True
        assert overlay._recoil_scale_y < 1.0

        # 4. Crown head-pat sweeps (>= 90 DIP with >= 2 reversals) -> avatar_patted
        sent_msgs.clear()
        pat_xs = [45.0, 105.0, 50.0, 100.0]
        patted = False
        for idx, px in enumerate(pat_xs):
            fake_now[0] += 0.08
            if overlay._process_crown_pat(px, 30.0, now=fake_now[0]):
                patted = True
        assert patted is True
        pat_msgs = [m for m in sent_msgs if m.get("type") == "avatar_patted"]
        assert len(pat_msgs) == 1
        assert pat_msgs[0]["pat_count"] == 1
    finally:
        overlay._tray.hide()
        overlay.close()


def test_overlay_somatic_recoil_seq_gated_on_active_scheduler_tier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ui.overlay as ov

    app = _get_qapp()
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text("[overlay]\n", encoding="utf-8")

    fake_now = [800.0]
    fake_idle = [0.0]
    fake_cursor = [(20, 20)]
    worker = ov.WsClientWorker(ws_url="ws://127.0.0.1:0")
    monkeypatch.setattr(worker, "send", lambda _payload: True)

    overlay = ov.AvatarOverlay(
        ws_worker=worker,
        config_path=cfg_file,
        prefs_path=tmp_path / "prefs.json",
        logical_size=156,
        blink_enabled=False,
        sfx_enabled=False,
        idle_seconds_provider=lambda: fake_idle[0],
        cursor_pos_provider=lambda: fake_cursor[0],
        clock=lambda: fake_now[0],
    )
    try:
        overlay.show()
        app.processEvents()
        assert overlay.evaluate_scheduler_tier(now=fake_now[0]) > 0

        # 1. New flinch recoil_seq while active triggers subtle involuntary flinch
        overlay._on_v2_msg(
            {
                "type": "set_inner_state",
                "derived": {
                    "breath_period_ms": 3650,
                    "blink_interval_ms": 4800,
                    "recoil_seq": 1,
                    "recoil_kind": "flinch",
                },
            }
        )
        assert overlay._breath_period_ms == 3650
        assert overlay._last_recoil_seq == 1
        assert overlay._recoil_active is True
        assert overlay._recoil_sx == pytest.approx(0.96)
        assert overlay._recoil_scale_y == pytest.approx(1.04)
        assert overlay._recoil_tilt == pytest.approx(-1.8)
        assert overlay._recoil_dur == pytest.approx(0.14)

        # Let recoil settle, then duplicate recoil_seq=1 must NOT re-trigger
        overlay._recoil_active = False
        overlay._on_v2_msg(
            {
                "type": "set_inner_state",
                "derived": {"recoil_seq": 1, "recoil_kind": "flinch"},
            }
        )
        assert overlay._recoil_active is False

        # 2. New orient recoil_seq while active triggers positive perk tilt
        overlay._on_v2_msg(
            {
                "type": "set_inner_state",
                "derived": {"recoil_seq": 2, "recoil_kind": "orient"},
            }
        )
        assert overlay._last_recoil_seq == 2
        assert overlay._recoil_active is True
        assert overlay._recoil_tilt == pytest.approx(1.8)

        # 3. Stationary cursor > 4.0s (Tier 1 0-FPS idle) -> recoil_seq MUST NOT wake overlay!
        overlay._recoil_active = False
        fake_now[0] += 5.0
        overlay._on_anim_tick()
        assert overlay.evaluate_scheduler_tier(now=fake_now[0]) == 0
        assert overlay._anim_fps == 0
        assert overlay._anim_timer.isActive() is False

        overlay._on_v2_msg(
            {
                "type": "set_inner_state",
                "derived": {"recoil_seq": 3, "recoil_kind": "flinch"},
            }
        )
        assert overlay._last_recoil_seq == 3
        assert overlay._recoil_active is False
        assert overlay._anim_fps == 0
        assert overlay._anim_timer.isActive() is False

        # 4. Desktop idle >= 20s -> recoil_seq MUST NOT wake overlay!
        fake_idle[0] = 25.0
        overlay._last_cursor_move_ts = fake_now[0]
        assert overlay.evaluate_scheduler_tier(now=fake_now[0]) == 0
        overlay._on_v2_msg(
            {
                "type": "set_inner_state",
                "derived": {"recoil_seq": 4, "recoil_kind": "orient"},
            }
        )
        assert overlay._last_recoil_seq == 4
        assert overlay._recoil_active is False
        assert overlay._anim_fps == 0
        assert overlay._anim_timer.isActive() is False
    finally:
        overlay._tray.hide()
        overlay.close()
