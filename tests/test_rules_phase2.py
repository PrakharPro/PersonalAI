from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path

import pytest

from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate, ReactionIntent
from core.loader import PluginContext
from core.state import CompanionState, FocusContract
from plugins.rules.distraction_drift import DistractionDriftRule, classify_window
from plugins.rules.idle_return import IdleReturnRule
from plugins.rules.late_night import LateNightRule
from ui.overlay import FOCUS_SESSION_PRESETS, clamp_bubble_position

POOL_PATH = Path(__file__).resolve().parent.parent / "data" / "dialogue_pool.json"


def test_classify_window_avoids_false_positives_and_honors_contract_exemptions() -> None:
    contract = FocusContract(goal="Study Python", target_keywords=("python", "youtube"), target_processes=("code.exe",))

    # "index.py" must NOT match bare "x"
    assert classify_window("Code.exe", "index.py - Personal AI", contract)[0] is False
    assert classify_window("firefox.exe", "Mozilla Firefox", contract)[0] is False

    # Contract keyword "youtube" exempts YouTube study lectures
    assert classify_window("chrome.exe", "Linear Algebra - YouTube", contract)[0] is False

    # Reddit / X / Twitch still classify as distraction
    assert classify_window("chrome.exe", "r/programming - Reddit", contract) == (True, "reddit", "Reddit")
    assert classify_window("chrome.exe", "Home / X", contract) == (True, "x", "X")


async def test_distraction_drift_hop_preserves_timer_and_self_corrects_silently() -> None:
    now = [100.0]
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0, "strike_backoff_s": 3000.0},
        clock=lambda: now[0],
        idle_provider=lambda: 5.0,
    )
    shown: list[Event] = []
    poses: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    bus.subscribe("avatar.pose.set", lambda ev: poses.append(ev))
    await gate.start()

    rule = DistractionDriftRule()
    ctx = PluginContext(
        bus=bus,
        config={"grace_period_s": 0.08, "strike2_delay_s": 0.08, "self_correct_pose": "copilot"},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.dd"),
        state=state,
        gate=gate,
        dialogue=dialogue,
    )
    await rule.start(ctx)
    bus.subscribe("sense.window.changed", rule.on_event)
    bus.subscribe("state.contract.*", rule.on_event)
    bus.subscribe("sense.fullscreen.entered", rule.on_event)

    try:
        # Without contract, distraction windows do nothing
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "YouTube"}))
        await asyncio.sleep(0.1)
        await bus.drain()
        assert shown == []

        # Set contract, enter YouTube, wait 50ms, then hop directly to Reddit:
        # timer must NOT reset (should still fire at ~80ms total, not 130ms!).
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Build Phase 2", "keywords": ["code"]}))
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "YouTube"}))
        await asyncio.sleep(0.05)
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Reddit"}))
        await asyncio.sleep(0.05)
        await bus.drain()

        assert len(shown) == 1
        assert shown[0].payload["pose"] == "side_eye"
        assert "Reddit" in shown[0].payload["text"] or "scroll" in shown[0].payload["text"].lower() or len(shown[0].payload["text"]) > 0

        # Switch back to Code.exe BEFORE Strike 2 -> silent visual-only copilot pose, no extra bubble!
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "main.py"}))
        await asyncio.sleep(0.1)
        await bus.drain()

        assert len(shown) == 1
        assert any(p.payload["pose"] == "copilot" and p.payload.get("reason") == "self_corrected" for p in poses)
        assert state.ignored_strikes == 0

        # Full drift past Strike 1 + Strike 2 triggers exasperated sign-off + cooldown
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Twitch"}))
        await asyncio.sleep(0.2)
        await bus.drain()
        assert len(shown) == 3
        assert shown[-1].payload["pose"] == "exasperated"
        assert state.is_in_cooldown(now[0]) is True
    finally:
        await rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_late_night_and_idle_return_rules() -> None:
    now = [100.0]
    fake_dt = [datetime(2026, 12, 11, 22, 30, 0)]
    bus = EventBus()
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
    shown: list[Event] = []
    poses: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    bus.subscribe("avatar.pose.set", lambda ev: poses.append(ev))
    await gate.start()

    late_rule = LateNightRule(now_dt_provider=lambda: fake_dt[0], clock=lambda: now[0])
    idle_rule = IdleReturnRule()
    await late_rule.start(
        PluginContext(
            bus=bus,
            config={"bedtime_hour": 1, "bedtime_minute": 0, "morning_cutoff_hour": 5, "checkin_interval_s": 1800.0, "startup_grace_s": 0.0},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.late"),
            state=state,
            gate=gate,
            dialogue=dialogue,
        )
    )
    await idle_rule.start(
        PluginContext(
            bus=bus,
            config={"min_idle_seconds": 300.0, "long_idle_seconds": 900.0},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.idle"),
            state=state,
            gate=gate,
            dialogue=dialogue,
        )
    )
    bus.subscribe("sense.window.changed", late_rule.on_event)
    bus.subscribe("sense.idle.resumed", late_rule.on_event)
    bus.subscribe("sense.idle.resumed", idle_rule.on_event)

    try:
        # 22:30 -> not late night
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "main.py"}))
        await bus.drain()
        assert shown == []
        assert poses == []

        # 01:30 -> sleepy pose + 1 check-in, then quiet on next event inside cooldown
        fake_dt[0] = datetime(2026, 12, 12, 1, 30, 0)
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "main.py"}))
        await bus.drain()
        assert any(p.payload["pose"] == "sleepy" for p in poses)
        assert len(shown) == 1

        now[0] += 60.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "gate.py"}))
        await bus.drain()
        assert len(shown) == 1  # Blackboard cooldown prevents repeat

        # Short idle (< 300s) ignored by idle_return
        await bus.publish(Event(topic="sense.idle.resumed", payload={"was_idle_seconds": 120.0, "reached_threshold": 60}))
        await bus.drain()
        assert len(shown) == 1

        # Long idle (>= 900s) emits idle_return bubble
        await bus.publish(Event(topic="sense.idle.resumed", payload={"was_idle_seconds": 950.0, "reached_threshold": 600}))
        await bus.drain()
        assert len(shown) == 2
        assert shown[-1].payload["rule_id"] == "idle_return"

        # 06:00 -> morning reset back to chill
        fake_dt[0] = datetime(2026, 12, 12, 6, 0, 0)
        state.set_mood("sleepy")
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "main.py"}))
        await bus.drain()
        assert any(p.payload["pose"] == "chill" and p.payload.get("reason") == "morning_reset" for p in poses)
    finally:
        await late_rule.stop()
        await idle_rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


def test_clamp_bubble_position_at_125_dpi_logical_bounds() -> None:
    # 1920x1080 @ 125% DPI => ~1536x826 available logical area
    avail = (0, 0, 1536, 826)
    avatar = (1392, 698, 128, 128)  # right=1520, bottom=826
    x, y, tail_x = clamp_bubble_position(avatar, avail, (240, 72), gap_px=8, edge_padding=6)

    assert x == 1280  # 1520 - 240, inside [6, 1290]
    assert y == 618   # 698 - 72 - 8
    assert x + 240 <= avail[2] - 6
    assert y >= avail[1] + 6
    # Tail points toward avatar center (1392 + 64 = 1456 -> 1456 - 1280 = 176)
    assert tail_x == 176

    # Avatar pinned near top-left edge clamps safely inside screen bounds
    x2, y2, tail2 = clamp_bubble_position((0, 0, 128, 128), avail, (240, 72), gap_px=8, edge_padding=6)
    assert x2 == 6
    assert y2 == 6
    assert 18 <= tail2 <= 222


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 GDI text renderer runs on Windows")
def test_win32_gdi_bubble_text_renderer() -> None:
    from PySide6.QtWidgets import QApplication
    from ui.overlay import _render_bubble_text_win32

    _app = QApplication.instance() or QApplication([])
    pm, lw, lh = _render_bubble_text_win32("Still on YouTube — wrapping check.", 216)
    assert not pm.isNull()
    assert 20 <= lw <= 216
    assert lh >= 12


def test_focus_presets_exclude_browser_executables() -> None:
    browser_exes = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"}
    for goal, _keywords, processes in FOCUS_SESSION_PRESETS:
        proc_set = {p.lower() for p in processes}
        assert proc_set.isdisjoint(browser_exes), f"Preset {goal!r} exempts browser exe: {proc_set & browser_exes}"


async def test_distraction_drift_evaluates_current_window_on_contract_start_and_active_scroll() -> None:
    now = [100.0]
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 180.0, "typing_pause_s": 2.0, "breakpoint_window_grace_s": 5.0},
        clock=lambda: now[0],
        idle_provider=lambda: 0.1,  # User actively scrolling YouTube
    )
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    rule = DistractionDriftRule()
    ctx = PluginContext(
        bus=bus,
        config={"grace_period_s": 0.05, "strike2_delay_s": 0.5, "self_correct_pose": "copilot"},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.dd_contract_start"),
        state=state,
        gate=gate,
        dialogue=dialogue,
    )
    await rule.start(ctx)
    bus.subscribe("sense.window.changed", rule.on_event)
    bus.subscribe("state.contract.*", rule.on_event)
    bus.subscribe("sense.fullscreen.entered", rule.on_event)

    try:
        # 1. User already has YouTube open in Edge BEFORE starting Study / Reading focus contract
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "msedge.exe", "title": "Music Mix - YouTube"}))
        await bus.drain()
        assert shown == []

        # 2. User triggers test bubble right before starting contract (must NOT consume silence floor)
        gate.submit(ReactionIntent(rule_id="tray_test", category="idle_return", pose="side_eye", priority=Priority.HIGH, user_triggered=True, require_breakpoint=False))
        await bus.drain()
        assert len(shown) == 1

        # 3. Start Study / Reading contract (no msedge.exe in processes) without any subsequent window switch
        now[0] += 10.0  # Past 5s breakpoint_window_grace_s
        await bus.publish(
            Event(
                topic="state.contract.set",
                payload={"goal": "Study / Reading", "keywords": ["study", "lecture", "pdf"], "processes": ["acrobat.exe"]},
            )
        )
        await bus.drain()

        # Wait past 50ms grace period while user is actively scrolling (idle=0.1s)
        await asyncio.sleep(0.08)
        await bus.drain()
        assert len(shown) == 2
        assert shown[1].payload["pose"] == "side_eye"
        assert shown[1].payload["rule_id"] == "distraction_drift"
    finally:
        await rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()
