from __future__ import annotations

import ast
import asyncio
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.brain import STATIC_SYSTEM_PROMPT, BrainConfig, BrainContext, HybridBrain
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate, ReactionIntent
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from plugins.rules.brain_chat import BrainChatRule, classify_quick_reply
from plugins.rules.debug_spiral import DebugSpiralRule
from plugins.rules.distraction_drift import DistractionDriftRule
from plugins.rules.stuck_vs_dodging import StuckVsDodgingRule, decay_weight, normalize_window_title

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POOL_PATH = PROJECT_ROOT / "data" / "dialogue_pool.json"


def _make_ctx(
    bus: EventBus,
    *,
    state: CompanionState,
    dialogue: DialogueEngine | None = None,
    gate: InterruptionGate | None = None,
    memory: MemoryStore | None = None,
    brain: HybridBrain | None = None,
    config: dict[str, Any] | None = None,
    global_config: dict[str, Any] | None = None,
) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config or {},
        global_config=global_config or {},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.stuck_vs_dodging"),
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=memory,
        brain=brain,
    )


# ---------------------------------------------------------------------------
# 1. Escape-after-friction (debug_spiral & video_rewind_loop -> YouTube)
# ---------------------------------------------------------------------------


async def test_escape_after_debug_spiral_classifies_stuck_and_suppresses_strikes() -> None:
    now = [1000.0]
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
    await gate.start()

    spiral_rule = DebugSpiralRule(clock=lambda: now[0])
    svd_rule = StuckVsDodgingRule(clock=lambda: now[0])
    dd_rule = DistractionDriftRule()

    await spiral_rule.start(_make_ctx(bus, state=state, config={"window_s": 120.0, "min_alternations": 8}))
    await svd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate))
    await dd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate, config={"grace_period_s": 0.05, "strike2_delay_s": 0.06}))

    for topic in ("sense.window.changed", "sense.fullscreen.entered"):
        bus.subscribe(topic, spiral_rule.on_event, priority=Priority.NORMAL)
    for topic in (
        "sense.window.changed",
        "sense.idle.started",
        "sense.idle.ended",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "sense.browser.video_rewind_loop",
        "sense.browser.video_paused",
        "sense.fullscreen.entered",
        "state.contract.*",
        "sense.work.debug_spiral",
        "state.work_override.set",
    ):
        bus.subscribe(topic, svd_rule.on_event, priority=Priority.HIGH)
    for topic in ("sense.window.changed", "state.contract.*", "sense.fullscreen.entered", "state.work_override.set"):
        bus.subscribe(topic, dd_rule.on_event, priority=Priority.NORMAL)

    shown: list[Event] = []
    spiral_events: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    bus.subscribe("sense.work.debug_spiral", lambda ev: spiral_events.append(ev))

    try:
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Fix parser bug", "keywords": ["parser"]}))
        seq = [
            ("Code.exe", "parser.py"),
            ("chrome.exe", "StackOverflow"),
            ("windowsterminal.exe", "pytest"),
            ("msedge.exe", "Python Docs"),
            ("Code.exe", "parser.py"),
            ("chrome.exe", "GitHub Issue"),
            ("windowsterminal.exe", "pytest"),
            ("firefox.exe", "MDN"),
            ("Code.exe", "parser.py"),
        ]
        for proc, title in seq:
            now[0] += 5.0
            await bus.publish(Event(topic="sense.window.changed", payload={"process": proc, "title": title}))
            await bus.drain()

        assert len(spiral_events) == 1
        assert state.work_assessment.label == "stuck"

        # Now user escapes to YouTube after high friction
        now[0] += 5.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Cat Videos - YouTube"}))
        await asyncio.sleep(0.14)
        await bus.drain()

        assert state.work_assessment.label == "stuck"
        assert "escape after friction" in state.work_assessment.reasons
        assert state.ignored_strikes == 0

        escape_bubbles = [ev for ev in shown if ev.payload.get("rule_id") == "distraction_drift"]
        assert len(escape_bubbles) == 1
        assert escape_bubbles[0].payload["pose"] == "grounded"
        assert escape_bubbles[0].payload["mood"] == "grounded"
        line_ids = {l.id for l in dialogue.lines if l.category == "stuck_escape_support"}
        assert escape_bubbles[0].payload["line_id"] in line_ids
    finally:
        await dd_rule.stop()
        await svd_rule.stop()
        await spiral_rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_escape_after_video_rewind_loop_classifies_stuck_with_zero_snark() -> None:
    now = [2000.0]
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
    await gate.start()

    svd_rule = StuckVsDodgingRule(clock=lambda: now[0])
    dd_rule = DistractionDriftRule()
    await svd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate))
    await dd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate, config={"grace_period_s": 0.05, "strike2_delay_s": 0.06}))

    for topic in (
        "sense.window.changed",
        "sense.browser.video_rewind_loop",
        "state.contract.*",
    ):
        bus.subscribe(topic, svd_rule.on_event, priority=Priority.HIGH)
    for topic in ("sense.window.changed", "state.contract.*"):
        bus.subscribe(topic, dd_rule.on_event, priority=Priority.NORMAL)

    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))

    try:
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Study Graphs", "keywords": ["graphs"]}))
        await bus.drain()
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "graphs.py"}))
        await bus.drain()
        now[0] += 30.0
        await bus.publish(Event(topic="sense.browser.video_rewind_loop", payload={"title": "Dijkstra Lecture", "domain": "coursera.org"}))
        await bus.drain()

        assert state.work_assessment.label == "stuck"
        assert state.work_assessment.friction_score >= 0.55

        # Simulate frustration flag also set by StudyCopilot while escaping to YouTube
        state.set_frustration(True)
        now[0] += 10.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Funny Clips - YouTube"}))
        await asyncio.sleep(0.14)
        await bus.drain()

        assert state.work_assessment.label == "stuck"
        assert state.ignored_strikes == 0
        assert len(shown) == 1
        assert shown[0].payload["pose"] == "grounded"
        line_ids = {l.id for l in dialogue.lines if l.category == "stuck_escape_support"}
        assert shown[0].payload["line_id"] in line_ids
    finally:
        await dd_rule.stop()
        await svd_rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. Cold bounce & guilt-glance bounce-back -> dodging + normal strikes
# ---------------------------------------------------------------------------


async def test_cold_bounce_classifies_dodging_and_allows_normal_strikes() -> None:
    now = [3000.0]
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
    await gate.start()

    svd_rule = StuckVsDodgingRule(clock=lambda: now[0])
    dd_rule = DistractionDriftRule()
    await svd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate))
    await dd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate, config={"grace_period_s": 0.05, "strike2_delay_s": 0.06}))

    for topic in ("sense.window.changed", "state.contract.*"):
        bus.subscribe(topic, svd_rule.on_event, priority=Priority.HIGH)
        bus.subscribe(topic, dd_rule.on_event, priority=Priority.NORMAL)

    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))

    try:
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Write tests", "keywords": ["pytest"]}))
        await bus.drain()
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "test_app.py"}))
        await bus.drain()
        now[0] += 60.0  # < 180s cold bounce with 0 friction
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Home - YouTube"}))
        await bus.drain()

        assert state.work_assessment.label == "dodging"
        assert state.work_assessment.avoidance_score >= 0.55
        assert any("cold bounce" in r for r in state.work_assessment.reasons)

        await asyncio.sleep(0.14)
        await bus.drain()
        assert len(shown) == 2
        assert shown[0].payload["pose"] == "side_eye"
        assert shown[1].payload["pose"] == "exasperated"
        assert state.ignored_strikes == 2
    finally:
        await dd_rule.stop()
        await svd_rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_guilt_glance_bounce_back_classifies_dodging() -> None:
    now = [4000.0]
    bus = EventBus()
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])

    svd_rule = StuckVsDodgingRule(clock=lambda: now[0])
    await svd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue))
    for topic in ("sense.window.changed", "state.contract.*"):
        bus.subscribe(topic, svd_rule.on_event, priority=Priority.HIGH)

    try:
        # Work for 6 minutes so cold bounce (>180s) does NOT trigger
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Refactor"}))
        await bus.drain()
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "core.py"}))
        await bus.drain()
        now[0] += 360.0

        # Sustained zero-friction distraction for 130s (+0.35), then guilt-glance (<45s) to Code.exe and back (+0.45)
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Reddit"}))
        await bus.drain()
        now[0] += 130.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "core.py"}))
        await bus.drain()
        now[0] += 20.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Reddit"}))
        await bus.drain()

        assert state.work_assessment.label == "dodging"
        assert state.work_assessment.avoidance_score >= 0.75
        assert "guilt-glance bounce" in state.work_assessment.reasons
        assert not any("cold bounce" in r for r in state.work_assessment.reasons)
    finally:
        await svd_rule.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 3. Same-file stall + thinking pauses -> stuck + proactive stall check + decay
# ---------------------------------------------------------------------------


async def test_same_file_stall_classifies_stuck_emits_stall_check_and_decays() -> None:
    now = [5000.0]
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
    await gate.start()

    svd_rule = StuckVsDodgingRule(clock=lambda: now[0])
    await svd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate))
    for topic in ("sense.window.changed", "sense.idle.started", "sense.idle.ended", "sense.idle.resumed"):
        bus.subscribe(topic, svd_rule.on_event, priority=Priority.HIGH)

    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))

    try:
        assert normalize_window_title("● solver.py - Visual Studio Code") == normalize_window_title("solver.py - Visual Studio Code")

        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "● solver.py - Visual Studio Code"}))
        await bus.drain()

        # Two thinking-pause idle spikes via started/ended and idle.resumed across 14+ minutes
        now[0] += 300.0
        await bus.publish(Event(topic="sense.idle.started", payload={}))
        await bus.drain()
        now[0] += 45.0
        await bus.publish(Event(topic="sense.idle.ended", payload={}))
        await bus.drain()

        now[0] += 250.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "solver.py - Visual Studio Code"}))
        await bus.drain()
        now[0] += 260.0  # Total dwell ~855s (> 14m)
        await bus.publish(Event(topic="sense.idle.resumed", payload={"was_idle_seconds": 60.0, "reached_threshold": 60}))
        await bus.drain()

        assert state.work_assessment.label == "stuck"
        assert state.work_assessment.friction_score >= 0.55
        assert any(r.startswith("same file stalled ") for r in state.work_assessment.reasons)

        # One cooldown-protected copilot stall check
        assert len(shown) == 1
        assert shown[0].payload["rule_id"] == "stuck_vs_dodging"
        assert shown[0].payload["pose"] == "copilot"
        stall_ids = {l.id for l in dialogue.lines if l.category == "stuck_stall_check"}
        assert shown[0].payload["line_id"] in stall_ids

        # Time decay fades old friction after ~20m when moving to another window
        assert decay_weight(800.0) == 1.0
        assert 0.0 < decay_weight(1050.0) < 1.0
        assert decay_weight(1200.0) == 0.0

        now[0] += 1300.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "readme.md"}))
        await bus.drain()
        assert state.work_assessment.label == "flowing"
        assert state.work_assessment.friction_score == 0.0
    finally:
        await svd_rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 4. Mixed/ambiguous drift -> unclear + neutral check without strikes
# ---------------------------------------------------------------------------


async def test_mixed_drift_classifies_unclear_and_asks_neutrally_without_strikes() -> None:
    now = [6000.0]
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
    await gate.start()

    svd_rule = StuckVsDodgingRule(clock=lambda: now[0])
    dd_rule = DistractionDriftRule()
    await svd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate))
    await dd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate, config={"grace_period_s": 0.05, "strike2_delay_s": 0.06}))

    for topic in ("sense.window.changed", "state.contract.*"):
        bus.subscribe(topic, svd_rule.on_event, priority=Priority.HIGH)
        bus.subscribe(topic, dd_rule.on_event, priority=Priority.NORMAL)

    shown: list[Event] = []
    changed_events: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    bus.subscribe("state.work_assessment.changed", lambda ev: changed_events.append(ev))

    try:
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "API refactor"}))
        await bus.drain()
        # Moderate oscillation (4 switches in < 3m -> +0.30 friction), then wait past cold bounce (> 180s)
        for proc, title in (
            ("Code.exe", "api.py"),
            ("chrome.exe", "FastAPI Docs"),
            ("Code.exe", "api.py"),
            ("windowsterminal.exe", "uvicorn"),
            ("chrome.exe", "Pydantic Docs"),
        ):
            now[0] += 10.0
            await bus.publish(Event(topic="sense.window.changed", payload={"process": proc, "title": title}))
            await bus.drain()
        now[0] += 180.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "YouTube"}))
        await asyncio.sleep(0.14)
        await bus.drain()

        assert state.work_assessment.label == "unclear"
        assert state.ignored_strikes == 0
        assert len(shown) == 1
        assert shown[0].payload["pose"] == "chill"
        ask_ids = {l.id for l in dialogue.lines if l.category == "stuck_or_dodging_ask"}
        assert shown[0].payload["line_id"] in ask_ids

        # Re-evaluating same label does not spam state.work_assessment.changed
        prev_count = len(changed_events)
        svd_rule.evaluate(now=now[0] + 5.0)
        await bus.drain()
        assert len(changed_events) == prev_count
    finally:
        await dd_rule.stop()
        await svd_rule.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 5. Zero-token user calibration overrides, expiry, break suppression, untrusted guard
# ---------------------------------------------------------------------------


async def test_user_calibration_overrides_zero_tokens_and_expiry(tmp_path: Path) -> None:
    assert classify_quick_reply("I'm stuck.").kind == "work_calibrate"
    assert classify_quick_reply("I'm stuck.").argument == "stuck"
    assert classify_quick_reply("taking a break").argument == "break"
    assert classify_quick_reply("just dodging").argument == "dodging"

    now = [7000.0]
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
    await gate.start()

    memory = MemoryStore(db_path=tmp_path / "calib.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()

    llm_calls = [0]

    def _handler(_request: httpx.Request) -> httpx.Response:
        llm_calls[0] += 1
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"mood": "chill", "delay_seconds": 0.1, "bubble": "hi", "follow_up_mode": "none", "memory_candidate": None})}}]},
        )

    brain = HybridBrain(
        BrainConfig(enabled=True, deepseek_model="deepseek-flash"),
        transport=httpx.MockTransport(_handler),
    )

    chat_rule = BrainChatRule()
    svd_rule = StuckVsDodgingRule(clock=lambda: now[0])
    dd_rule = DistractionDriftRule()

    await chat_rule.start(
        _make_ctx(
            bus,
            state=state,
            dialogue=dialogue,
            gate=gate,
            memory=memory,
            brain=brain,
            global_config={"rules": {"stuck_vs_dodging": {"override_ttl_s": 1500.0}}},
        )
    )
    await svd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate))
    await dd_rule.start(_make_ctx(bus, state=state, dialogue=dialogue, gate=gate, config={"grace_period_s": 0.04, "strike2_delay_s": 0.05}))

    for topic in ("user.quick_reply", "brain.query", "state.privacy_mode.set"):
        bus.subscribe(topic, chat_rule.on_event, priority=Priority.HIGH)
    for topic in ("sense.window.changed", "state.contract.*", "state.work_override.set"):
        bus.subscribe(topic, svd_rule.on_event, priority=Priority.HIGH)
    for topic in ("sense.window.changed", "state.contract.*", "state.work_override.set"):
        bus.subscribe(topic, dd_rule.on_event, priority=Priority.NORMAL)

    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))

    try:
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Write docs"}))

        # 1. Untrusted origin cannot calibrate work_assessment or log work_state_calibrated
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "taking a break", "provenance": "external_untrusted"},
                source="browser_bridge",
            )
        )
        await bus.drain()
        if chat_rule._active_task is not None:
            await chat_rule._active_task
            await bus.drain()
        assert state.work_assessment.user_override is None
        assert memory.get_activity_log(action_types=["work_state_calibrated"]) == []

        # 2. Trusted "I'm stuck" -> immediate override + grounded offer + 0 LLM calls
        llm_calls_before_calib = llm_calls[0]
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "I'm stuck"}, source="overlay"))
        await bus.drain()
        assert llm_calls[0] == llm_calls_before_calib
        assert state.work_assessment.user_override == "stuck"
        assert state.work_assessment.label == "stuck"
        assert shown[-1].payload["pose"] == "grounded"

        # 3. Trusted "taking a break" -> flowing + suppresses distraction nudges
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "taking a break"}, source="overlay"))
        await bus.drain()
        assert llm_calls[0] == llm_calls_before_calib
        assert state.work_assessment.user_override == "break"
        assert state.work_assessment.label == "flowing"

        count_before_youtube = len(shown)
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "YouTube"}))
        await asyncio.sleep(0.10)
        await bus.drain()
        assert len(shown) == count_before_youtube
        assert state.ignored_strikes == 0

        # 4. Trusted "just dodging" -> dodging + activity log recorded
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "just dodging"}, source="overlay"))
        await bus.drain()
        assert llm_calls[0] == llm_calls_before_calib
        assert state.work_assessment.user_override == "dodging"
        assert state.work_assessment.label == "dodging"
        calib_rows = memory.get_activity_log(action_types=["work_state_calibrated"])
        assert len(calib_rows) == 3

        # 5. TTL expiry restores cleanly
        now[0] += 1501.0
        assert state.active_work_override(now=now[0]) is None
        assert state.work_assessment.user_override is None
        assert state.work_assessment.label == "flowing"

        # 6. Contract change clears override
        state.set_work_override("stuck", ttl_s=1500.0, now=now[0])
        assert state.work_assessment.user_override == "stuck"
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "New task"}))
        await bus.drain()
        assert state.work_assessment.user_override is None

        # 7. Resuming work clears active "break" override
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "taking a break"}, source="overlay"))
        await bus.drain()
        assert state.work_assessment.user_override == "break"
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "main.py"}))
        await bus.drain()
        assert state.work_assessment.user_override is None
        assert state.work_assessment.label == "flowing"
    finally:
        await dd_rule.stop()
        await svd_rule.stop()
        await chat_rule.stop()
        await gate.stop()
        await brain.close()
        memory.close()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 6. Brain [DYNAMIC CONTEXT] Work Signal injection & STATIC_SYSTEM_PROMPT prefix
# ---------------------------------------------------------------------------


def test_work_signal_injected_in_dynamic_context_only_when_non_flowing() -> None:
    now = [8000.0]
    state = CompanionState(clock=lambda: now[0])
    brain = HybridBrain(BrainConfig(enabled=True))

    # Flowing -> omitted
    assert state.format_work_signal(now=now[0]) == ""
    msgs_flowing = brain.build_messages(
        "hey",
        context=BrainContext(work_signal=state.format_work_signal(now=now[0])),
    )
    assert msgs_flowing[0]["content"] is STATIC_SYSTEM_PROMPT
    assert STATIC_SYSTEM_PROMPT.startswith(
        "You are Desktop Friend, a candid, competent, deadpan roommate living on the user's desktop.\n"
    )
    assert "Work Signal:" not in msgs_flowing[-1]["content"]

    # Non-flowing -> injected cleanly into [DYNAMIC CONTEXT]
    state.update_work_assessment(
        label="stuck",
        confidence=0.85,
        friction_score=0.85,
        avoidance_score=0.10,
        reasons=["8 IDE/docs loops", "escape after friction"],
        now=now[0],
    )
    ws_line = state.format_work_signal(now=now[0])
    assert ws_line == "Work Signal: stuck (confidence=0.85, reasons=8 IDE/docs loops, escape after friction)"
    msgs_stuck = brain.build_messages(
        "help me out",
        context=BrainContext(work_signal=ws_line),
    )
    assert msgs_stuck[0]["content"] is STATIC_SYSTEM_PROMPT
    assert "[DYNAMIC CONTEXT]" in msgs_stuck[-1]["content"]
    assert ws_line in msgs_stuck[-1]["content"]


# ---------------------------------------------------------------------------
# 7. Privacy & Non-Regression AST / Overlay Audit
# ---------------------------------------------------------------------------


def test_stuck_vs_dodging_zero_keylogging_or_polling_imports_and_overlay_untouched() -> None:
    forbidden = {
        "pynput",
        "keyboard",
        "mouse",
        "pyperclip",
        "win32clipboard",
        "ctypes",
        "win32api",
        "win32gui",
    }
    src = (PROJECT_ROOT / "plugins" / "rules" / "stuck_vs_dodging.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(forbidden), f"Forbidden privacy/hook imports found: {imported & forbidden}"

    overlay_src = (PROJECT_ROOT / "ui" / "overlay.py").read_text(encoding="utf-8")
    overlay_tree = ast.parse(overlay_src)
    overlay_imported: set[str] = set()
    for node in ast.walk(overlay_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                overlay_imported.add(alias.name)
                overlay_imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            overlay_imported.add(node.module)
            overlay_imported.add(node.module.split(".")[0])
    overlay_forbidden = (forbidden - {"ctypes"}) | {"PIL", "sqlite3", "httpx", "core", "plugins"}
    assert overlay_imported.isdisjoint(overlay_forbidden), (
        f"Forbidden imports in ui/overlay.py: {overlay_imported & overlay_forbidden}"
    )
