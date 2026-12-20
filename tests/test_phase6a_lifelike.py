from __future__ import annotations

import ast
import asyncio
import ctypes
import json
import logging
import random
import subprocess
import sys
import tomllib
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate, ReactionIntent, apply_jitter
from core.loader import PluginContext, PluginLoader
from core.state import CompanionState
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.ambient_senses import AmbientSensesRule
from plugins.rules.debug_spiral import DebugSpiralRule, count_dev_browser_alternations
from ui.protocol import (
    VALID_POSES,
    VALID_PROPS,
    encode_message,
    msg_avatar_moved,
    msg_avatar_poked,
    msg_set_props,
    msg_sync,
    normalize_props,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POOL_PATH = PROJECT_ROOT / "data" / "dialogue_pool.json"


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_ctx(
    bus: EventBus,
    *,
    config: dict[str, Any] | None = None,
    global_config: dict[str, Any] | None = None,
    state: CompanionState | None = None,
    gate: InterruptionGate | None = None,
    dialogue: DialogueEngine | None = None,
) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config or {},
        global_config=global_config or {},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.phase6a"),
        state=state,
        gate=gate,
        dialogue=dialogue,
    )


# ---------------------------------------------------------------------------
# 1. Assets, Protocol & Forbidden-Import Hygiene
# ---------------------------------------------------------------------------


def test_phase6a_assets_and_protocol_helpers() -> None:
    assets_dir = PROJECT_ROOT / "ui" / "assets"
    for pose in VALID_POSES:
        blink_path = assets_dir / f"{pose}_blink.png"
        assert blink_path.is_file(), f"Missing blink frame {blink_path}"
        with Image.open(blink_path) as img:
            assert img.size == (256, 256)
            assert img.mode == "RGBA"
            assert img.getpixel((0, 0))[3] == 0
            assert img.getpixel((255, 255))[3] == 0

    for prop in VALID_PROPS:
        prop_path = assets_dir / "props" / f"{prop}.png"
        assert prop_path.is_file(), f"Missing prop asset {prop_path}"
        with Image.open(prop_path) as img:
            assert img.size == (256, 256)
            assert img.mode == "RGBA"
            assert img.getpixel((0, 0))[3] == 0
            assert img.getpixel((255, 255))[3] == 0

    for sfx_name in ("pop", "poke", "drop"):
        wav_path = assets_dir / "sfx" / f"{sfx_name}.wav"
        assert wav_path.is_file(), f"Missing SFX {wav_path}"
        with wave.open(str(wav_path), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getnframes() > 0

    assert normalize_props(["zzz", "headphones", "invalid", "HEADPHONES"]) == ["headphones", "zzz"]
    assert msg_set_props(["coffee", "headphones"])["props"] == ["headphones", "coffee"]
    assert msg_sync(pose="chill", visible=True, suspend_render=False, props=["zzz"])["props"] == ["zzz"]
    assert msg_avatar_moved(x=10, y=20, edge="top-left", offset_x=10, offset_y=20)["type"] == "avatar_moved"
    assert msg_avatar_poked(poke_count=4)["poke_count"] == 4


def test_overlay_zero_forbidden_imports() -> None:
    forbidden = {
        "winrt",
        "httpx",
        "PIL",
        "sqlite3",
        "sqlite_vec",
        "wave",
        "psutil",
        "asyncio",
        "requests",
        "http",
    }
    overlay_src = (PROJECT_ROOT / "ui" / "overlay.py").read_text(encoding="utf-8")
    tree = ast.parse(overlay_src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(forbidden), f"ui/overlay.py imported forbidden modules: {imported & forbidden}"

    probe_code = (
        "import json, sys\n"
        "import ui.overlay\n"
        "bad = sorted(m for m in sys.modules if m in "
        "{'winrt','httpx','PIL','sqlite3','sqlite_vec','wave','psutil','asyncio','requests','http','winsound'} "
        "or m.startswith(('winrt.', 'httpx.', 'PIL.', 'sqlite3.', 'http.')))\n"
        "print(json.dumps(bad))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
        check=True,
    )
    assert proc.stdout.strip() == "[]", f"Forbidden modules loaded at import time: {proc.stdout}"


# ---------------------------------------------------------------------------
# 2. Overlay Blinking, Prop Layering, Drag vs Poke & Tray Controls
# ---------------------------------------------------------------------------


def test_overlay_blink_pause_props_and_hot_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QSize
    import ui.overlay as ov

    assets_tmp = tmp_path / "assets"
    (assets_tmp / "props").mkdir(parents=True)
    for pose in VALID_POSES:
        Image.new("RGBA", (64, 64), (40, 80, 200, 255)).save(assets_tmp / f"{pose}.png")
    # Provide blink frame ONLY for chill; copilot lacks blink file (graceful no-op)
    Image.new("RGBA", (64, 64), (200, 40, 80, 255)).save(assets_tmp / "chill_blink.png")
    Image.new("RGBA", (64, 64), (30, 210, 60, 255)).save(assets_tmp / "props" / "headphones.png")

    monkeypatch.setattr(ov, "ASSETS_DIR", assets_tmp)
    _get_qapp()
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text("[overlay]\n", encoding="utf-8")

    worker = ov.WsClientWorker(ws_url="ws://127.0.0.1:0")
    overlay = ov.AvatarOverlay(
        ws_worker=worker,
        config_path=cfg_file,
        prefs_path=tmp_path / "overlay_prefs.json",
        blink_enabled=True,
        blink_min_interval_ms=2000,
        blink_max_interval_ms=3000,
        blink_duration_ms=130,
        sfx_enabled=False,
    )
    try:
        overlay.show()
        assert overlay._blink_pixmap is not None
        assert overlay._blink_wait_timer.isActive() is True

        # Trigger blink start manually & verify fullscreen pauses both timers immediately
        overlay._on_blink_start()
        assert overlay._is_blinking is True
        assert overlay._blink_close_timer.isActive() is True

        overlay.apply_visibility(visible=False, suspend_render=True)
        assert overlay._is_blinking is False
        assert overlay._blink_wait_timer.isActive() is False
        assert overlay._blink_close_timer.isActive() is False

        # Restore visibility resumes blink timer
        overlay.apply_visibility(visible=True, suspend_render=False)
        assert overlay._blink_wait_timer.isActive() is True

        # Switching to pose without blink file gracefully pauses blinking without error
        overlay.set_pose("copilot", transition_ms=0)
        assert overlay._blink_pixmap is None
        assert overlay._blink_wait_timer.isActive() is False

        # Prop layering + hot reload
        overlay.set_pose("chill", transition_ms=0)
        overlay.set_props(["headphones", "coffee"])  # coffee missing -> skipped cleanly
        assert overlay._active_props == ["headphones", "coffee"]
        assert "headphones" in overlay._prop_pixmaps
        assert overlay._prop_pixmaps["headphones"].toImage().pixelColor(32, 32).green() > 180

        # Replace prop & blink on disk and call reload_sprites()
        Image.new("RGBA", (64, 64), (240, 200, 20, 255)).save(assets_tmp / "props" / "headphones.png")
        Image.new("RGBA", (64, 64), (10, 230, 230, 255)).save(assets_tmp / "chill_blink.png")
        overlay.reload_sprites()
        assert overlay._prop_pixmaps["headphones"].toImage().pixelColor(32, 32).red() > 200
        assert overlay._blink_pixmap is not None
        assert overlay._blink_pixmap.toImage().pixelColor(32, 32).green() > 200
        # Smoke paint with active props
        assert overlay.grab().deviceIndependentSize().toSize() == QSize(128, 128)
    finally:
        overlay._tray.hide()
        overlay.close()


def test_overlay_drag_vs_click_vs_poke_and_prefs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    import ui.overlay as ov

    app = _get_qapp()
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text("[overlay]\n", encoding="utf-8")
    prefs_file = tmp_path / "overlay_prefs.json"

    sent_msgs: list[dict[str, Any]] = []
    sfx_calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        ov,
        "play_micro_sfx",
        lambda name, *, enabled=True, assets_dir=None: (sfx_calls.append((name, enabled)), enabled)[1],
    )

    worker = ov.WsClientWorker(ws_url="ws://127.0.0.1:0")
    monkeypatch.setattr(worker, "send", lambda payload: (sent_msgs.append(payload), True)[1])

    overlay = ov.AvatarOverlay(
        ws_worker=worker,
        config_path=cfg_file,
        prefs_path=prefs_file,
        blink_enabled=False,
        sfx_enabled=True,
    )
    try:
        overlay.show()
        default_pos = overlay.pos()

        # Check streamlined Obsidian context menu actions exist
        menu_texts = [a.text() for a in overlay._context_menu.actions()]
        assert any("Spotlight" in t for t in menu_texts)
        assert any("Workbench" in t for t in menu_texts)

        def _mouse(etype: Any, gx: int, gy: int) -> QMouseEvent:
            local = QPointF(64.0, 64.0)
            gpf = QPointF(float(gx), float(gy))
            btn = Qt.MouseButton.LeftButton if etype != QEvent.Type.MouseMove else Qt.MouseButton.NoButton
            btns = Qt.MouseButton.LeftButton if etype != QEvent.Type.MouseButtonRelease else Qt.MouseButton.NoButton
            return QMouseEvent(etype, local, gpf, btn, btns, Qt.KeyboardModifier.NoModifier)

        # 1. Single click (move <= 8px) -> opens Quick-Reply & sends avatar_clicked
        cx, cy = default_pos.x() + 64, default_pos.y() + 64
        overlay.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress, cx, cy))
        overlay.mouseMoveEvent(_mouse(QEvent.Type.MouseMove, cx + 3, cy + 2))
        overlay.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease, cx + 3, cy + 2))
        assert overlay._quick_reply is not None
        assert overlay._quick_reply.isVisible() is True
        assert sent_msgs[-1]["type"] == "avatar_clicked"

        # 2. Rapid pokes (>= 3 clicks within 4s) -> dismisses Quick-Reply and emits avatar_poked
        overlay.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress, cx, cy))
        overlay.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease, cx, cy))
        overlay.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress, cx, cy))
        overlay.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease, cx, cy))
        assert overlay._quick_reply.isVisible() is False
        assert sent_msgs[-1]["type"] == "avatar_poked"
        assert sent_msgs[-1]["poke_count"] == 3
        assert ("poke", True) in sfx_calls

        # 3. Drag > 8px moves avatar clamped inside availableGeometry, preserves WS_EX_NOACTIVATE, saves prefs
        overlay.mousePressEvent(_mouse(QEvent.Type.MouseButtonPress, cx, cy))
        overlay.mouseMoveEvent(_mouse(QEvent.Type.MouseMove, cx - 120, cy - 100))
        assert overlay._dragging is True
        assert overlay._drag_visual_pixmap is not None
        overlay.mouseReleaseEvent(_mouse(QEvent.Type.MouseButtonRelease, cx - 120, cy - 100))
        assert overlay._dragging is False
        assert overlay.pos() != default_pos
        assert sent_msgs[-1]["type"] == "avatar_moved"
        assert ("drop", True) in sfx_calls
        assert prefs_file.is_file()
        saved = json.loads(prefs_file.read_text(encoding="utf-8"))
        assert isinstance(saved["custom_offset"], list)

        avail = overlay._screen_available_rect()
        assert avail[0] <= overlay.x() <= avail[0] + avail[2] - overlay.width()
        assert avail[1] <= overlay.y() <= avail[1] + avail[3] - overlay.height()

        if sys.platform == "win32":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            ex_style = user32.GetWindowLongPtrW(ctypes.c_void_p(int(overlay.winId())), -20)
            assert ex_style & 0x08000000  # WS_EX_NOACTIVATE preserved after drag

        app.processEvents()
    finally:
        overlay._tray.hide()
        overlay.close()


# ---------------------------------------------------------------------------
# 3. AvatarWs Prop Bridge & Fullscreen Duration + PostFullscreenRule
# ---------------------------------------------------------------------------


async def test_avatar_ws_props_and_touch_events() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    moved_events: list[Event] = []
    poked_events: list[Event] = []
    bus.subscribe("sense.avatar.moved", lambda ev: moved_events.append(ev))
    bus.subscribe("sense.avatar.poked", lambda ev: poked_events.append(ev))

    reaction = AvatarWsReaction()
    await reaction.start(
        _make_ctx(
            bus,
            config={"host": "127.0.0.1", "port": 0},
            global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 220}},
            state=state,
        )
    )
    port = reaction.bound_port

    try:
        from websockets.asyncio.client import connect as async_connect

        async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
            sync0 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sync0["props"] == []

            await bus.publish(Event(topic="avatar.prop.set", payload={"prop": "headphones", "enabled": True}))
            msg1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert msg1["type"] == "set_props"
            assert msg1["props"] == ["headphones"]
            assert state.active_props == {"headphones"}

            await bus.publish(Event(topic="avatar.prop.set", payload={"prop": "coffee", "enabled": True}))
            msg2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert msg2["props"] == ["headphones", "coffee"]

            await bus.publish(Event(topic="avatar.prop.set", payload={"prop": "headphones", "enabled": False}))
            msg3 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert msg3["props"] == ["coffee"]

            await ws.send(encode_message(msg_avatar_moved(x=10, y=20, edge="top-left", offset_x=10, offset_y=20)))
            await ws.send(encode_message(msg_avatar_poked(poke_count=5)))
            await asyncio.sleep(0.05)
            await bus.drain()

            assert len(moved_events) == 1
            assert moved_events[0].payload["edge"] == "top-left"
            assert len(poked_events) == 1
            assert poked_events[0].payload["poke_count"] == 5
    finally:
        await reaction.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 5. Debug Spiral & Jitter / Silent Glance
# ---------------------------------------------------------------------------


async def test_debug_spiral_detector_and_cooldown() -> None:
    now = [100.0]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0},
        clock=lambda: now[0],
        idle_provider=lambda: 5.0,
    )
    await gate.start()

    rule = DebugSpiralRule(clock=lambda: now[0])
    await rule.start(_make_ctx(bus, config={"window_s": 120.0, "min_alternations": 8, "cooldown_s": 1800.0, "proactive_bubbles": True}, state=state))
    bus.subscribe("sense.window.changed", rule.on_event)

    shown: list[Event] = []
    poses: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    bus.subscribe("avatar.pose.set", lambda ev: poses.append(ev))

    try:
        seq = [
            ("Code.exe", "bug.py"),
            ("chrome.exe", "StackOverflow"),
            ("windowsterminal.exe", "pytest"),
            ("msedge.exe", "Docs"),
            ("godot4.exe", "Scene"),
            ("chrome.exe", "Issue"),
            ("antigravity_cli.exe", "Session"),
            ("firefox.exe", "MDN"),
            ("devenv.exe", "App.sln"),
        ]
        for proc, title in seq:
            now[0] += 5.0
            await bus.publish(Event(topic="sense.window.changed", payload={"process": proc, "title": title}))
        await bus.drain()

        assert count_dev_browser_alternations(state.window_history, now=now[0]) == 8
        assert len(shown) == 1
        assert shown[0].payload["rule_id"] == "debug_spiral"
        assert shown[0].payload["pose"] == "copilot"
        assert state.has_fact("copilot.suggested_actions")

        # Further flips inside 30-min cooldown do not spam
        now[0] += 10.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Docs 2"}))
        await bus.drain()
        assert len(shown) == 1
    finally:
        await rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_jitter_silent_glance_roll_and_ambient_routing() -> None:
    rng = random.Random(99)
    samples = [apply_jitter(10.0, 0.20, rng=rng) for _ in range(50)]
    assert all(8.0 <= s <= 12.0 for s in samples)
    assert len({round(s, 4) for s in samples}) > 10

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH)
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={
            "debounce_window_s": 0.0,
            "silence_floor_s": 0.0,
            "jitter_ratio": 0.20,
            "silent_glance_chance": 1.0,  # deterministic silent roll
            "silent_glance_min_s": 0.05,
            "silent_glance_max_s": 0.06,
        },
        idle_provider=lambda: 5.0,
        rng=random.Random(1),
    )
    await gate.start()

    shown: list[Event] = []
    poses: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    bus.subscribe("avatar.pose.set", lambda ev: poses.append(ev))

    ambient = AmbientSensesRule()
    await ambient.start(_make_ctx(bus, config={"poke_cooldown_s": 0.0, "move_cooldown_s": 0.0}, state=state))
    bus.subscribe("sense.avatar.poked", ambient.on_event)
    bus.subscribe("sense.avatar.moved", ambient.on_event)

    try:
        # 1. Low-urgency text-less intent hits silent_glance_chance=1.0 -> side_eye pose, 0 bubbles, reverts to chill!
        glance_intent = ReactionIntent(
            rule_id="test_glance",
            category="track_repeated",
            priority=Priority.LOW,
            allow_silent_glance=True,
        )
        await bus.publish(Event(topic="reaction.intent", payload=glance_intent.to_payload(), priority=Priority.LOW))
        await bus.drain()
        assert shown == []
        assert gate.stats["emitted_silent_glance"] == 1
        assert state.mood == "side_eye"

        await asyncio.sleep(0.09)
        await bus.drain()
        assert state.mood == "chill"
        assert any(p.payload.get("reason") == "silent_glance_revert" for p in poses)

        # 2. User-triggered poke & move bypass silent glance and emit bubbles directly
        await bus.publish(Event(topic="sense.avatar.poked", payload={"poke_count": 6}))
        await bus.drain()
        assert len(shown) == 1
        assert shown[0].payload["pose"] == "exasperated"

        await bus.publish(Event(topic="sense.avatar.moved", payload={"edge": "top-right"}))
        await bus.drain()
        assert len(shown) == 2
        assert "top-right" in shown[1].payload["text"]
    finally:
        await ambient.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 6. Full PluginLoader Discovery & Config Integrity
# ---------------------------------------------------------------------------


async def test_plugin_loader_loads_phase6a_plugins_cleanly(tmp_path: Path) -> None:
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    assert cfg["overlay"]["blink_enabled"] is True
    assert cfg["overlay"]["sfx_enabled"] is True
    assert cfg["gate"]["jitter_ratio"] == pytest.approx(0.20)
    assert cfg["gate"]["silent_glance_chance"] == pytest.approx(0.35)
    assert cfg["rules"]["debug_spiral"]["enabled"] is True
    assert cfg["rules"]["debug_spiral"]["min_alternations"] == 14
    assert cfg["rules"]["debug_spiral"]["cooldown_s"] == pytest.approx(3600.0)
    assert cfg["rules"]["debug_spiral"]["proactive_bubbles"] is False
    assert cfg["rules"]["ambient_senses"]["enabled"] is True

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH)
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue)
    await gate.start()

    loader = PluginLoader(
        bus=bus,
        config_path=PROJECT_ROOT / "plugins.toml",
        plugins_root=PROJECT_ROOT / "plugins",
        state=state,
        gate=gate,
        dialogue=dialogue,
    )
    loader.global_config.setdefault("reactions", {}).setdefault("avatar_ws", {})["port"] = 0
    loader.global_config.setdefault("senses", {}).setdefault("browser_bridge", {})["port"] = 0

    try:
        await loader.start_all()

        assert loader.load_errors == []
        for key in (
            "rule.debug_spiral",
            "rule.ambient_senses",
        ):
            assert key in loader.loaded_plugins, f"Missing loaded plugin {key}"
    finally:
        await loader.stop_all()
        await gate.stop()
        state.detach()
        await bus.shutdown()
