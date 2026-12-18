from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate, ReactionIntent
from core.state import CompanionState

POOL_PATH = Path(__file__).resolve().parent.parent / "data" / "dialogue_pool.json"


async def test_gate_fullscreen_suppresses_and_clears_active_bubble() -> None:
    now = [100.0]
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0},
        clock=lambda: now[0],
        idle_provider=lambda: 5.0,
    )
    shown: list[Event] = []
    cleared: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    bus.subscribe("avatar.bubble.clear", lambda ev: cleared.append(ev))
    await gate.start()

    try:
        # Emit a bubble first so _bubble_may_be_active is True
        gate.submit(ReactionIntent(rule_id="test", category="idle_return", require_breakpoint=False))
        await bus.drain()
        assert len(shown) == 1

        # Fullscreen entered -> state locks and gate clears active bubble
        await bus.publish(Event(topic="sense.fullscreen.entered", priority=Priority.CRITICAL))
        await bus.drain()
        assert state.fullscreen_active is True
        assert len(cleared) == 1

        # Proactive intents while fullscreen are dropped
        gate.submit(ReactionIntent(rule_id="test2", category="late_night", require_breakpoint=False))
        await bus.drain()
        assert len(shown) == 1
        assert gate.stats["dropped_fullscreen"] >= 1
    finally:
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_gate_snark_and_frustration_lockout_forces_grounded() -> None:
    now = [100.0]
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
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        await bus.publish(Event(topic="state.snark_lock.set", payload={"locked": True, "reason": "rough_day"}, priority=Priority.HIGH))
        await bus.drain()
        gate.submit(
            ReactionIntent(
                rule_id="distraction_drift",
                category="distraction_drift_strike1",
                pose="side_eye",
                text="Sarcastic override text",
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(shown) == 1
        assert shown[0].payload["pose"] == "grounded"
        assert shown[0].payload["mood"] == "grounded"
        assert shown[0].payload["text"] != "Sarcastic override text"

        # v3 Decision #9: frustration_active does NOT force grounded when manual snark_locked=False
        await bus.publish(Event(topic="state.snark_lock.set", payload={"locked": False}, priority=Priority.HIGH))
        await bus.publish(Event(topic="state.frustration.set", payload={"active": True}, priority=Priority.HIGH))
        await bus.drain()
        gate.submit(
            ReactionIntent(
                rule_id="distraction_drift",
                category="distraction_drift_strike1",
                pose="exasperated",
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(shown) == 2
        assert shown[1].payload["pose"] == "exasperated"
    finally:
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_gate_debounce_merger_arbitrates_highest_utility_into_one_bubble() -> None:
    now = [100.0]
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    state.set_contract("Compiler Lab")
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.05},
        clock=lambda: now[0],
        idle_provider=lambda: 5.0,
    )
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        gate.submit(ReactionIntent(rule_id="late_night", category="late_night", priority=Priority.LOW, require_breakpoint=False))
        gate.submit(
            ReactionIntent(
                rule_id="distraction_drift",
                category="distraction_drift_strike1",
                priority=Priority.NORMAL,
                tags=("youtube", "has_contract"),
                is_distraction_nudge=True,
                strike=1,
                require_breakpoint=False,
            )
        )
        await asyncio.sleep(0.08)
        await bus.drain()
        assert len(shown) == 1
        assert shown[0].payload["rule_id"] == "distraction_drift"
        assert gate.stats["merged_debounce"] == 1
        assert gate.has_active_timers is False
    finally:
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_gate_breakpoint_deferral_releases_on_window_switch_and_expires_stale() -> None:
    now = [100.0]
    idle = [0.1]  # Actively typing/clicking
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={
            "debounce_window_s": 0.0,
            "typing_pause_s": 2.0,
            "breakpoint_window_grace_s": 5.0,
            "breakpoint_recheck_s": 0.02,
            "breakpoint_max_defer_s": 0.06,
            "silence_floor_s": 0.0,
        },
        clock=lambda: now[0],
        idle_provider=lambda: idle[0],
    )
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        # 1. Defers while actively typing, then releases immediately on window switch
        gate.submit(ReactionIntent(rule_id="late_night", category="late_night", priority=Priority.LOW))
        await bus.drain()
        assert len(shown) == 0
        assert gate.stats["deferred"] == 1
        assert gate.has_active_timers is True

        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "main.py"}))
        await bus.drain()
        assert len(shown) == 1
        assert gate.has_active_timers is False

        # 2. If user keeps typing past breakpoint_max_defer_s, drop stale silently & stop timer
        now[0] += 20.0  # Past window grace
        gate.submit(ReactionIntent(rule_id="late_night_2", category="late_night", priority=Priority.LOW))
        await bus.drain()
        assert len(shown) == 1
        assert gate.has_active_timers is True

        now[0] += 0.1  # Advance fake clock past deadline
        await asyncio.sleep(0.05)
        await bus.drain()
        assert len(shown) == 1
        assert gate.stats["dropped_stale"] == 1
        assert gate.has_active_timers is False
    finally:
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_gate_two_strike_backoff_and_silence_floor() -> None:
    now = [100.0]
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    state.set_contract("Study")
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={
            "debounce_window_s": 0.0,
            "silence_floor_s": 180.0,
            "max_distraction_strikes": 2,
            "strike_backoff_s": 3000.0,
        },
        clock=lambda: now[0],
        idle_provider=lambda: 5.0,
    )
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        # Strike 1 emits side_eye
        gate.submit(
            ReactionIntent(
                rule_id="distraction_drift",
                category="distraction_drift_strike1",
                pose="side_eye",
                is_distraction_nudge=True,
                strike=1,
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(shown) == 1
        assert shown[0].payload["pose"] == "side_eye"
        assert state.ignored_strikes == 1

        # Routine LOW bubble within 180s silence floor is suppressed
        now[0] += 30.0
        gate.submit(ReactionIntent(rule_id="idle_return", category="idle_return", priority=Priority.LOW, require_breakpoint=False))
        await bus.drain()
        assert len(shown) == 1
        assert gate.stats["suppressed_silence"] == 1

        # Strike 2 (at +120s, allow_bypass_silence=True) delivers exasperated sign-off & arms 50m cooldown
        now[0] += 90.0
        gate.submit(
            ReactionIntent(
                rule_id="distraction_drift",
                category="distraction_drift_strike2",
                pose="exasperated",
                allow_bypass_silence=True,
                is_distraction_nudge=True,
                strike=2,
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(shown) == 2
        assert shown[1].payload["pose"] == "exasperated"
        assert state.is_in_cooldown(now[0]) is True

        # Proactive bubble during 50m cooldown is dropped
        now[0] += 600.0
        gate.submit(ReactionIntent(rule_id="late_night", category="late_night", priority=Priority.LOW, require_breakpoint=False))
        await bus.drain()
        assert len(shown) == 2
        assert gate.stats["dropped_cooldown"] == 1

        # After 50m cooldown expires, proactive bubbles resume cleanly
        now[0] += 2500.0
        gate.submit(ReactionIntent(rule_id="late_night", category="late_night", priority=Priority.LOW, require_breakpoint=False))
        await bus.drain()
        assert len(shown) == 3
        assert state.ignored_strikes == 0
    finally:
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_gate_distraction_bypasses_breakpoint_while_ambient_defers(caplog) -> None:
    now = [100.0]
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    state.set_contract("Study")
    state.last_window_change_ts = 80.0  # 20s ago -> past 5s window grace
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0, "typing_pause_s": 2.0, "breakpoint_window_grace_s": 5.0},
        clock=lambda: now[0],
        idle_provider=lambda: 0.1,  # User actively scrolling/typing
    )
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        with caplog.at_level(logging.INFO, logger="core.gate"):
            # Distraction Strike 1 with bypass_breakpoint=True fires immediately despite active scrolling
            gate.submit(
                ReactionIntent(
                    rule_id="distraction_drift",
                    category="distraction_drift_strike1",
                    pose="side_eye",
                    is_distraction_nudge=True,
                    strike=1,
                    require_breakpoint=False,
                    bypass_breakpoint=True,
                )
            )
            await bus.drain()
            assert len(shown) == 1
            assert shown[0].payload["pose"] == "side_eye"

            # Ambient late_night / idle_return still defer while actively typing/scrolling
            gate.submit(ReactionIntent(rule_id="late_night", category="late_night", priority=Priority.LOW, require_breakpoint=True))
            await bus.drain()
            assert len(shown) == 1
            assert gate.stats["deferred"] == 1
            assert "reason=deferred_breakpoint" in caplog.text
    finally:
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_gate_user_triggered_bubble_does_not_consume_silence_floor_and_logs_reasons(caplog) -> None:
    now = [100.0]
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    state.set_contract("Deep Work")
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 180.0},
        clock=lambda: now[0],
        idle_provider=lambda: 5.0,
    )
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        with caplog.at_level(logging.INFO, logger="core.gate"):
            # 1. User triggers tray test bubble at t=100
            gate.submit(
                ReactionIntent(
                    rule_id="tray_test",
                    category="idle_return",
                    pose="side_eye",
                    priority=Priority.HIGH,
                    user_triggered=True,
                    require_breakpoint=False,
                )
            )
            await bus.drain()
            assert len(shown) == 1

            # 2. 10s later (< 180s floor), proactive distraction Strike 1 MUST NOT be blocked by the test bubble
            now[0] += 10.0
            gate.submit(
                ReactionIntent(
                    rule_id="distraction_drift",
                    category="distraction_drift_strike1",
                    pose="side_eye",
                    is_distraction_nudge=True,
                    strike=1,
                    require_breakpoint=False,
                    bypass_breakpoint=True,
                )
            )
            await bus.drain()
            assert len(shown) == 2

            # 3. Another proactive routine bubble 10s after Strike 1 IS blocked by silence_floor and logs reason
            now[0] += 10.0
            gate.submit(ReactionIntent(rule_id="idle_return", category="idle_return", priority=Priority.LOW, require_breakpoint=False))
            await bus.drain()
            assert len(shown) == 2
            assert gate.stats["suppressed_silence"] == 1
            assert "reason=silence_floor" in caplog.text
    finally:
        await gate.stop()
        state.detach()
        await bus.shutdown()
