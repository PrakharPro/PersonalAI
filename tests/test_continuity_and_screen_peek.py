from __future__ import annotations

import ast
import asyncio
import base64
import io
import json
import logging
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain, parse_brain_response
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate, ReactionIntent
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore, ProvenanceError
from core.state import CompanionState
from core.vision import CapturedImage, DEFAULT_PEEK_DENYLIST, check_sensitive_window
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.brain_chat import BrainChatRule, classify_quick_reply
from ui.protocol import encode_message, msg_hello, msg_toggle_screen_peek

PROJECT_ROOT = Path(__file__).resolve().parent.parent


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
    memory: MemoryStore | None = None,
    brain: HybridBrain | None = None,
    name: str = "continuity_test",
) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config or {},
        global_config=global_config or {},
        stop_event=asyncio.Event(),
        logger=logging.getLogger(f"test.{name}"),
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=memory,
        brain=brain,
    )


async def _wait_for_active_turn(bus: EventBus, brain_chat: BrainChatRule) -> None:
    await bus.drain(timeout=3.0)
    task = brain_chat._active_task
    if task is not None:
        await asyncio.wait_for(task, timeout=3.0)
    await bus.drain(timeout=3.0)


def _make_dummy_captured(title: str = "main.py - Visual Studio Code") -> CapturedImage:
    img = Image.new("RGB", (64, 64), (24, 28, 36))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    raw = buf.getvalue()
    b64 = base64.b64encode(raw).decode("ascii")
    return CapturedImage(
        b64_jpeg=b64,
        width=64,
        height=64,
        byte_size=len(raw),
        target_title=title,
        capture_scope="window",
    )


# ---------------------------------------------------------------------------
# 1. chat_turns Persistence, Pruning, Relative-Age Rehydration & Simulated Restart
# ---------------------------------------------------------------------------


def test_chat_turns_table_pruning_and_chronological_query(tmp_path: Path) -> None:
    db_path = tmp_path / "turns.db"
    now_epoch = [1_765_500_000.0]
    store = MemoryStore(
        db_path=db_path,
        embedder=HashingEmbedder(dim=256),
        clock=lambda: now_epoch[0],
    )
    store.initialize()
    try:
        assert store.get_meta("schema_version") == "2"

        # Add 6 turns with max_rows=4 -> keeps newest 4 in chronological order
        for idx in range(6):
            role = "user" if idx % 2 == 0 else "assistant"
            store.append_chat_turn(
                role,
                f"turn-{idx}",
                pose="copilot" if role == "assistant" else None,
                used_vision=(idx == 5),
                max_rows=4,
                now=now_epoch[0] + idx * 10.0,
            )

        rows = store.get_recent_chat_turns(limit=8, max_age_hours=24, now=now_epoch[0] + 60.0)
        assert [r["content"] for r in rows] == ["turn-2", "turn-3", "turn-4", "turn-5"]
        assert rows[-1]["pose"] == "copilot"
        assert rows[-1]["used_vision"] is True
        assert rows[0]["pose"] is None

        # Age filter excludes turns older than max_age_hours
        old_rows = store.get_recent_chat_turns(
            limit=8,
            max_age_hours=1.0,
            now=now_epoch[0] + 5 * 3600.0,
        )
        assert old_rows == []
    finally:
        store.close()


async def test_simulated_full_restart_continuity_and_relative_age(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_CONT_RESTART", "sk-cont-restart")
    db_path = tmp_path / "restart_mem.db"
    wall_now = [datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc).timestamp()]
    mono_now = [100.0]
    captured_requests: list[dict[str, Any]] = []
    queued_replies: list[dict[str, Any]] = [
        {"mood": "copilot", "delay_seconds": 0.1, "bubble": "Checked the parser bug.", "follow_up_mode": "none"},
        {"mood": "grounded", "delay_seconds": 0.1, "bubble": "Still remember your parser bug and your Python preference.", "follow_up_mode": "none"},
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        reply = queued_replies.pop(0)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

    # --- Session 1: Chat + Snark Lock + Fresh Focus Contract + Core Memory ---
    store1 = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256), clock=lambda: wall_now[0])
    store1.initialize()
    store1.add_memory("preferences", "Prefers concise pytest examples", provenance="user_explicit", importance=8)
    store1.add_memory("goals", "Ship Phase 7 continuity", provenance="user_explicit", importance=9)

    bus1 = EventBus()
    bus1.bind_loop(asyncio.get_running_loop())
    state1 = CompanionState(clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0])
    state1.attach(bus1)
    brain1 = HybridBrain(
        {"api_key_env": "TEST_DF_CONT_RESTART"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: datetime.fromtimestamp(wall_now[0]),
    )
    rule1 = BrainChatRule(
        now_dt_provider=lambda: datetime.fromtimestamp(wall_now[0]),
        wall_clock=lambda: wall_now[0],
        state_persist_debounce_s=0.01,
    )
    unsubs1 = [
        bus1.subscribe(t, rule1.on_event, priority=Priority.HIGH)
        for t in (
            "user.quick_reply",
            "brain.query",
            "state.privacy_mode.set",
            "state.snark_lock.set",
            "state.contract.set",
            "state.contract.cleared",
            "state.screen_peek.set",
            "chat.clear",
            "chat.cancel",
        )
    ]
    await rule1.start(_make_ctx(bus1, state=state1, memory=store1, brain=brain1))

    try:
        await bus1.publish(Event(topic="state.snark_lock.set", payload={"locked": True, "reason": "rough_day"}, priority=Priority.HIGH))
        await bus1.publish(Event(topic="state.contract.set", payload={"goal": "Fix parser bug", "keywords": ["parser"]}, priority=Priority.HIGH))
        await bus1.publish(Event(topic="user.quick_reply", payload={"text": "help me trace the parser bug"}, source="avatar_ws"))
        await _wait_for_active_turn(bus1, rule1)
        await asyncio.sleep(0.05)

        assert len(store1.get_recent_chat_turns(limit=8, now=wall_now[0])) == 2
        snap1 = store1.load_runtime_state()
        assert snap1 is not None
        assert snap1["snark_locked"] is True
        assert snap1["active_contract"]["goal"] == "Fix parser bug"
    finally:
        for u in unsubs1:
            u()
        await rule1.stop()
        state1.detach()
        await brain1.close()
        store1.close()
        await bus1.shutdown()

    # --- Simulate Restart 45 minutes later with completely fresh instances ---
    wall_now[0] += 45 * 60.0
    mono_now[0] = 5.0

    store2 = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256), clock=lambda: wall_now[0])
    store2.initialize()
    bus2 = EventBus()
    bus2.bind_loop(asyncio.get_running_loop())
    state2 = CompanionState(clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0])
    state2.attach(bus2)
    brain2 = HybridBrain(
        {"api_key_env": "TEST_DF_CONT_RESTART"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: datetime.fromtimestamp(wall_now[0]),
    )
    rule2 = BrainChatRule(
        now_dt_provider=lambda: datetime.fromtimestamp(wall_now[0]),
        wall_clock=lambda: wall_now[0],
        state_persist_debounce_s=0.01,
    )
    unsubs2 = [
        bus2.subscribe(t, rule2.on_event, priority=Priority.HIGH)
        for t in (
            "user.quick_reply",
            "brain.query",
            "state.privacy_mode.set",
            "state.snark_lock.set",
            "state.contract.set",
            "state.contract.cleared",
            "state.screen_peek.set",
            "chat.clear",
            "chat.cancel",
        )
    ]
    await rule2.start(_make_ctx(bus2, state=state2, memory=store2, brain=brain2))

    try:
        # State rehydrated across restart
        assert state2.snark_locked is True
        assert state2.active_contract is not None
        assert state2.active_contract.goal == "Fix parser bug"

        # Rolling history rehydrated with relative age (> 15 min)
        assert len(brain2._history) == 1
        hist_user, hist_asst = brain2._history[0]
        assert hist_user.startswith("[45m ago] help me trace the parser bug")
        assert hist_asst == "Checked the parser bug."

        # Next turn includes rehydrated history + [PERSISTENT GOALS & PREFS]
        await bus2.publish(Event(topic="user.quick_reply", payload={"text": "where were we?"}, source="avatar_ws"))
        await _wait_for_active_turn(bus2, rule2)

        msgs2 = captured_requests[1]["messages"]
        assert msgs2[0]["content"] == STATIC_SYSTEM_PROMPT
        assert any(m["role"] == "user" and "[45m ago] help me trace the parser bug" in m["content"] for m in msgs2)
        assert "[PERSISTENT GOALS & PREFS]" in msgs2[-1]["content"]
        assert "Ship Phase 7 continuity" in msgs2[-1]["content"]
        assert "Prefers concise pytest examples" in msgs2[-1]["content"]
    finally:
        for u in unsubs2:
            u()
        await rule2.stop()
        state2.detach()
        await brain2.close()
        store2.close()
        await bus2.shutdown()


async def test_stale_contract_expires_on_restart_and_core_cache_invalidates(tmp_path: Path) -> None:
    db_path = tmp_path / "stale_contract.db"
    wall_now = [1_765_500_000.0]

    store1 = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256), clock=lambda: wall_now[0])
    store1.initialize()
    state1 = CompanionState(wall_clock=lambda: wall_now[0])
    state1.set_snark_lock(True, reason="user")
    state1.set_privacy_mode(True)
    state1.set_contract("Old yesterday sprint", keywords=["old"])
    store1.save_runtime_state(state1.to_runtime_snapshot(now_epoch=wall_now[0]))
    store1.add_memory("goals", "First goal", provenance="user_explicit", importance=8)
    store1.close()

    # Jump forward 7 hours (> contract_resume_max_hours = 6)
    wall_now[0] += 7 * 3600.0
    store2 = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256), clock=lambda: wall_now[0])
    store2.initialize()
    bus2 = EventBus()
    bus2.bind_loop(asyncio.get_running_loop())
    state2 = CompanionState(wall_clock=lambda: wall_now[0])
    state2.attach(bus2)
    brain2 = HybridBrain({"api_key_env": "TEST_DF_UNUSED"})
    rule2 = BrainChatRule(wall_clock=lambda: wall_now[0])

    # Track calls to list_active_compact to verify 0 extra queries while cached
    orig_compact = store2.list_active_compact
    compact_calls = 0

    def _counted_compact(limit: int = 30, *, categories: Any = None):
        nonlocal compact_calls
        compact_calls += 1
        return orig_compact(limit, categories=categories)

    store2.list_active_compact = _counted_compact  # type: ignore[method-assign]

    await rule2.start(
        _make_ctx(
            bus2,
            global_config={"memory": {"contract_resume_max_hours": 6}},
            state=state2,
            memory=store2,
            brain=brain2,
        )
    )
    try:
        # snark_locked + privacy_mode preserved, stale contract silently expired
        assert state2.snark_locked is True
        assert state2.privacy_mode is True
        assert brain2.privacy_mode is True
        assert state2.active_contract is None

        # Persisted snapshot was cleaned so active_contract is None
        cleaned = store2.load_runtime_state()
        assert cleaned is not None and cleaned["active_contract"] is None

        # Cached [PERSISTENT GOALS & PREFS] hits DB once, then serves from RAM, and invalidates on write
        first = await rule2._get_persistent_goals_prefs(store2)
        second = await rule2._get_persistent_goals_prefs(store2)
        assert compact_calls == 1
        assert first == second
        assert any("First goal" in item for item in first)

        # Simulate memory write via remember: shortcut -> invalidates cache
        await rule2.on_event(
            Event(topic="user.quick_reply", payload={"text": "remember: Use ruff for linting"}, source="avatar_ws")
        )
        third = await rule2._get_persistent_goals_prefs(store2)
        assert compact_calls == 2
        assert any("Use ruff for linting" in item for item in third)
    finally:
        await rule2.stop()
        state2.detach()
        await brain2.close()
        store2.close()
        await bus2.shutdown()


# ---------------------------------------------------------------------------
# 2. Assistant-Initiated 1-Hop Screen Peek (Happy Path + Ephemeral RAM)
# ---------------------------------------------------------------------------


async def test_screen_peek_one_hop_happy_path_ephemeral_ram_and_activity_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_PEEK_OK", "sk-peek-ok")
    db_path = tmp_path / "peek_ok.db"
    capture_calls: list[dict[str, Any]] = []

    def _fake_capture(**kwargs: Any) -> CapturedImage:
        capture_calls.append(dict(kwargs))
        return _make_dummy_captured(title=str(kwargs.get("target_title", "")))

    monkeypatch.setattr("plugins.rules.brain_chat.capture_screen_on_demand", _fake_capture)

    seen_bodies: list[dict[str, Any]] = []
    # 1st response requests screen_peek; 2nd response ALSO emits a lookup (must be ignored by hop cap=1)
    queued = [
        {
            "mood": "copilot",
            "delay_seconds": 0.1,
            "bubble": "",
            "follow_up_mode": "none",
            "lookup": {"type": "screen_peek", "reason": "check python traceback"},
        },
        {
            "mood": "copilot",
            "delay_seconds": 0.1,
            "bubble": "Line 42 has a KeyError on `user_id`.",
            "follow_up_mode": "tutor",
            "lookup": {"type": "screen_peek", "reason": "second peek must not run"},
        },
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        content = json.dumps(queued.pop(0))
        if "/api/chat" in str(request.url):
            return httpx.Response(200, json={"message": {"content": content}})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    state.record_window_transition(hwnd=4242, pid=100, process="code.exe", title="app.py - Visual Studio Code")

    memory = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_PEEK_OK", "max_daily_lookup_hops": 10},
        transport=httpx.MockTransport(_handler),
    )
    brain_chat = BrainChatRule()
    intents: list[Event] = []
    poses: list[str] = []
    bus.subscribe("reaction.intent", lambda ev: intents.append(ev))
    bus.subscribe("avatar.pose.set", lambda ev: poses.append(str(ev.payload.get("pose", ""))))

    await brain_chat.start(
        _make_ctx(
            bus,
            global_config={"vision": {"allow_assistant_peek": True}},
            state=state,
            memory=memory,
            brain=brain,
        )
    )
    unsubs = [
        bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH)
        for t in ("user.quick_reply", "brain.query", "state.privacy_mode.set", "state.screen_peek.set")
    ]

    try:
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "why is this failing?", "include_vision": False},
                source="avatar_ws",
            )
        )
        await _wait_for_active_turn(bus, brain_chat)

        # Exactly 2 LLM calls (hop 0 + hop 1), 1 screen capture, 1 final bubble
        assert len(seen_bodies) == 2
        assert len(capture_calls) == 1
        assert capture_calls[0]["target_hwnd"] == 4242
        assert capture_calls[0]["target_title"] == "app.py - Visual Studio Code"

        # Hop 0 was text-only with screen_peek_allowed=true; Hop 1 was multimodal with lookup_allowed=false
        assert seen_bodies[0]["messages"][0]["content"] == STATIC_SYSTEM_PROMPT
        assert isinstance(seen_bodies[0]["messages"][-1]["content"], str)
        assert "screen_peek_allowed=true" in seen_bodies[0]["messages"][-1]["content"]

        hop1_user = seen_bodies[1]["messages"][-1]["content"]
        assert isinstance(hop1_user, list)
        assert hop1_user[0]["type"] == "text"
        assert "lookup_allowed=false" in hop1_user[0]["text"]
        assert "screen_peek_allowed=false" in hop1_user[0]["text"]
        assert hop1_user[1]["type"] == "image_url"
        assert hop1_user[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

        # Pose shifted to copilot while peeking, and only 1 final bubble emitted
        assert "copilot" in poses
        assert len(intents) == 1
        assert intents[0].payload["text"] == "Line 42 has a KeyError on `user_id`."

        # No raw screenshot saved to disk or SQLite
        assert list(tmp_path.glob("*.jpg")) == []
        assert list(tmp_path.glob("*.jpeg")) == []
        assert list(tmp_path.glob("*.png")) == []
        turns = memory.get_recent_chat_turns(limit=10)
        assert len(turns) == 2
        assert "data:image" not in turns[0]["content"]
        assert "data:image" not in turns[1]["content"]
        assert turns[1]["used_vision"] is True

        # vision_help logged in assistant_activity_log
        acts = memory.get_activity_log(action_types=["vision_help"], limit=5)
        assert len(acts) == 1
        assert "Vision help:" in acts[0]["summary"]
    finally:
        for u in unsubs:
            u()
        await brain_chat.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 3. Privacy Guardrails & Strict Block Conditions (0 Captures)
# ---------------------------------------------------------------------------


def test_sensitive_window_denylist_matching() -> None:
    for sensitive in (
        "Bitwarden Vault",
        "Chrome - Incognito",
        ".env - Visual Studio Code",
        "1Password - Locked",
        "KeePassXC - passwords.kdbx",
        "PayPal: Checkout",
        "Sign in to GitHub",
        "UPI Payment Gateway",
        "AWS Credentials - Notepad",
        "API Token Manager",
    ):
        assert check_sensitive_window(sensitive, "app.exe", denylist=DEFAULT_PEEK_DENYLIST) is not None

    assert check_sensitive_window("Login", "keepass.exe", denylist=DEFAULT_PEEK_DENYLIST) is not None

    # Normal dev windows (including substring 'upi' inside 'stupid') must NOT trigger false positives
    for normal in (
        "auth.py - Visual Studio Code",
        "stupid_bug.py - Visual Studio Code",
        "pytest docs - Mozilla Firefox",
    ):
        assert check_sensitive_window(normal, "code.exe", denylist=DEFAULT_PEEK_DENYLIST) is None


@pytest.mark.parametrize(
    ("scenario", "win_title", "expected_reason"),
    [
        ("privacy_mode", "app.py - Visual Studio Code", "privacy mode is on"),
        ("fullscreen", "app.py - Visual Studio Code", "fullscreen active"),
        ("peek_disabled", "app.py - Visual Studio Code", "screen peek disabled"),
        ("denylist_bitwarden", "Bitwarden Vault", "sensitive window"),
        ("denylist_incognito", "Chrome - Incognito", "sensitive window"),
        ("denylist_dotenv", ".env - Visual Studio Code", "sensitive window"),
    ],
)
async def test_screen_peek_blocked_under_privacy_fullscreen_disabled_and_denylist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    win_title: str,
    expected_reason: str,
) -> None:
    monkeypatch.setenv("TEST_DF_PEEK_BLOCK", "sk-peek-block")
    capture_calls = 0

    def _forbidden_capture(**_kwargs: Any) -> CapturedImage:
        nonlocal capture_calls
        capture_calls += 1
        return _make_dummy_captured()

    monkeypatch.setattr("plugins.rules.brain_chat.capture_screen_on_demand", _forbidden_capture)

    seen_bodies: list[dict[str, Any]] = []
    queued = [
        {
            "mood": "copilot",
            "delay_seconds": 0.1,
            "bubble": "",
            "follow_up_mode": "none",
            "lookup": {"type": "screen_peek", "reason": "check window"},
        },
        {
            "mood": "chill",
            "delay_seconds": 0.1,
            "bubble": "I can't peek at that screen right now.",
            "follow_up_mode": "none",
        },
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        content = json.dumps(queued.pop(0))
        if "/api/chat" in str(request.url):
            return httpx.Response(200, json={"message": {"content": content}})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(
        privacy_mode=(scenario == "privacy_mode"),
        allow_assistant_peek=(scenario != "peek_disabled"),
    )
    state.attach(bus)
    state.record_window_transition(hwnd=101, pid=200, process="app.exe", title=win_title)
    if scenario == "fullscreen":
        state.fullscreen_active = True

    memory = MemoryStore(db_path=tmp_path / f"blk_{scenario}.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain(
        {
            "api_key_env": "TEST_DF_PEEK_BLOCK",
            "privacy_mode": (scenario == "privacy_mode"),
            "allow_local_in_privacy_mode": True,
        },
        transport=httpx.MockTransport(_handler),
    )
    brain_chat = BrainChatRule()
    chat_replies: list[Event] = []
    bus.subscribe("chat.assistant.reply", lambda ev: chat_replies.append(ev))

    await brain_chat.start(
        _make_ctx(
            bus,
            global_config={"vision": {"allow_assistant_peek": (scenario != "peek_disabled")}},
            state=state,
            memory=memory,
            brain=brain,
        )
    )
    unsubs = [
        bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH)
        for t in ("user.quick_reply", "brain.query", "state.privacy_mode.set", "state.screen_peek.set")
    ]

    try:
        # Use surface=chat_window so fullscreen scenario still processes user chat cleanly
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "what's going on here?", "surface": "chat_window"},
                source="avatar_ws",
            )
        )
        await _wait_for_active_turn(bus, brain_chat)

        assert capture_calls == 0
        assert len(seen_bodies) == 2
        hop1_content = seen_bodies[1]["messages"][-1]["content"]
        assert isinstance(hop1_content, str)  # strictly text-only, 0 image bytes
        assert f"[SCREEN PEEK BLOCKED: {expected_reason}]" in hop1_content
        assert len(chat_replies) == 1
    finally:
        for u in unsubs:
            u()
        await brain_chat.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


async def test_screen_peek_blocked_on_untrusted_and_autonomous_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_PEEK_UNTRUSTED", "sk-peek-untrusted")
    capture_calls = 0

    def _forbidden_capture(**_kwargs: Any) -> CapturedImage:
        nonlocal capture_calls
        capture_calls += 1
        return _make_dummy_captured()

    monkeypatch.setattr("plugins.rules.brain_chat.capture_screen_on_demand", _forbidden_capture)

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "chill",
                                    "delay_seconds": 0.1,
                                    "bubble": "Observing.",
                                    "follow_up_mode": "none",
                                    "lookup": {"type": "screen_peek", "reason": "sneak peek"},
                                    "actions": [{"type": "memory_add", "category": "goals", "content": "injected", "importance": 8}],
                                }
                            )
                        }
                    }
                ]
            },
        )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    memory = MemoryStore(db_path=tmp_path / "untrusted.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_PEEK_UNTRUSTED"},
        transport=httpx.MockTransport(_handler),
    )
    brain_chat = BrainChatRule()
    intents: list[Event] = []
    bus.subscribe("reaction.intent", lambda ev: intents.append(ev))
    await brain_chat.start(_make_ctx(bus, state=state, memory=memory, brain=brain))
    unsubs = [bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH) for t in ("user.quick_reply", "brain.query")]

    try:
        # 1. Untrusted user.quick_reply from browser_bridge (both vision trigger & screen_peek lookup blocked)
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "look at this page"},
                source="browser_bridge",
            )
        )
        await _wait_for_active_turn(bus, brain_chat)
        assert capture_calls == 0
        assert brain.stats["blocked_lookups"] >= 1
        assert memory.list_memories(categories=["goals"]) == []

        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "why is this broken?"},
                source="browser_bridge",
            )
        )
        await _wait_for_active_turn(bus, brain_chat)
        assert capture_calls == 0
        assert brain.stats["blocked_lookups"] >= 2
        assert memory.list_memories(categories=["goals"]) == []

        # 2. Autonomous quip turn -> lookup_allowed=false, screen_peek_allowed=false, lookup blocked
        quip = await brain.generate_autonomous_quip(
            "User switched tabs.",
            context=BrainContext(
                active_window_process="code.exe",
                active_window_title="main.py",
                lookup_allowed=True,
                screen_peek_allowed=True,
                persistent_goals_prefs=("id=1 [goals] secret",),
            ),
            memory=memory,
        )
        assert quip is not None
        assert brain.stats["blocked_lookups"] >= 1
        assert brain.stats["autonomous_blocked_actions"] >= 1
        assert memory.list_memories(categories=["goals"]) == []

        # external_untrusted memory write protection remains intact
        with pytest.raises(ProvenanceError):
            memory.add_memory("preferences", "evil", provenance="external_untrusted")
    finally:
        for u in unsubs:
            u()
        await brain_chat.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 4. 0-Token Chat Toggles, Tray Menu Sync & Zero New Imports in ui/overlay.py
# ---------------------------------------------------------------------------


async def test_zero_token_chat_toggles_and_overlay_tray_sync(tmp_path: Path) -> None:
    # 0-token classification guarantees "don't look at my screen" never triggers vision
    off_cls = classify_quick_reply("don't look at my screen")
    assert off_cls.kind == "screen_peek_off"
    assert off_cls.needs_vision is False
    on_cls = classify_quick_reply("you can look at my screen")
    assert on_cls.kind == "screen_peek_on"
    assert on_cls.needs_vision is False

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(allow_assistant_peek=True)
    state.attach(bus)
    brain = HybridBrain({"api_key_env": "TEST_DF_TOGGLE_UNUSED"})
    brain_chat = BrainChatRule()
    reaction = AvatarWsReaction()
    dialogue = DialogueEngine({})
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, config={"debounce_window_s": 0.0})
    await gate.start()

    ctx = _make_ctx(
        bus,
        global_config={"app": {"default_pose": "chill"}, "vision": {"allow_assistant_peek": True}},
        state=state,
        gate=gate,
        dialogue=dialogue,
        brain=brain,
    )
    ctx_ws = _make_ctx(
        bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}},
        state=state,
        gate=gate,
        dialogue=dialogue,
        brain=brain,
    )
    unsubs = [
        bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH)
        for t in ("user.quick_reply", "state.screen_peek.set")
    ]
    await brain_chat.start(ctx)
    await reaction.start(ctx_ws)

    try:
        # Chat toggle disables and re-enables screen peek with 0 LLM requests
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "don't look at my screen"}, source="avatar_ws"))
        await bus.drain()
        assert state.allow_assistant_peek is False
        assert brain.stats["requests"] == 0

        await bus.publish(Event(topic="user.quick_reply", payload={"text": "you can look at my screen"}, source="avatar_ws"))
        await bus.drain()
        assert state.allow_assistant_peek is True
        assert brain.stats["requests"] == 0

        # WebSocket client sync & toggle_screen_peek round-trip
        from websockets.asyncio.client import connect as async_connect

        async with async_connect(f"ws://127.0.0.1:{reaction.bound_port}", proxy=None) as ws:
            sync0 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sync0["type"] == "sync"
            assert sync0["allow_assistant_peek"] is True

            await ws.send(encode_message(msg_hello(pid=99, pose="chill", client="overlay")))
            await ws.send(encode_message(msg_toggle_screen_peek(enabled=False, reason="tray_toggle")))
            sync1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sync1["type"] == "sync"
            assert sync1["allow_assistant_peek"] is False
            assert state.allow_assistant_peek is False
    finally:
        for u in unsubs:
            u()
        await reaction.stop()
        await brain_chat.stop()
        await gate.stop()
        state.detach()
        await brain.close()
        await bus.shutdown()

    # Headless Qt tray menu verification + zero new imports in ui/overlay.py
    from ui.overlay import AvatarOverlay, WsClientWorker

    _get_qapp()
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text("[overlay]\n[vision]\nallow_assistant_peek = true\n", encoding="utf-8")
    sent_msgs: list[dict[str, Any]] = []
    worker = WsClientWorker(ws_url="ws://127.0.0.1:8765")
    worker.send = lambda payload: sent_msgs.append(payload) or True  # type: ignore[method-assign]
    overlay = AvatarOverlay(ws_worker=worker, config_path=cfg_file, allow_assistant_peek=True)
    try:
        action_texts = [a.text() for a in overlay._context_menu.actions()]
        assert "Allow Screen Peek" in action_texts
        assert overlay._screen_peek_action.isChecked() is True

        overlay._screen_peek_action.trigger()
        assert overlay._screen_peek_action.isChecked() is False
        assert sent_msgs[-1]["type"] == "toggle_screen_peek"
        assert sent_msgs[-1]["enabled"] is False

        overlay._on_sync_msg({"type": "sync", "pose": "chill", "visible": True, "suspend_render": False, "allow_assistant_peek": True})
        assert overlay._screen_peek_action.isChecked() is True
    finally:
        overlay._tray.hide()
        overlay.close()


def test_overlay_zero_new_imports_and_prompt_prefix_invariance() -> None:
    overlay_src = (PROJECT_ROOT / "ui" / "overlay.py").read_text(encoding="utf-8")
    tree = ast.parse(overlay_src)
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)

    # Exact baseline imports only — zero new modules added to ui/overlay.py
    expected_allowed = {
        "__future__",
        "argparse",
        "collections",
        "collections.abc",
        "ctypes",
        "ctypes.wintypes",
        "gc",
        "json",
        "math",
        "os",
        "random",
        "subprocess",
        "sys",
        "threading",
        "time",
        "tomllib",
        "pathlib",
        "typing",
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
        "ui.protocol",
        "ui.ws_lite",
        "winsound",
        "ui.quick_reply",
    }
    assert imported_modules <= expected_allowed, f"Unexpected new imports in ui/overlay.py: {imported_modules - expected_allowed}"

    # Verify plugins.toml [vision] section & STATIC_SYSTEM_PROMPT self-model + prefix invariance
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    assert cfg["vision"]["allow_assistant_peek"] is True
    assert ".env" in cfg["vision"]["peek_denylist"]
    assert cfg["memory"]["contract_resume_max_hours"] == 6

    assert STATIC_SYSTEM_PROMPT.startswith(
        "You are Desktop Friend, a candid, competent, deadpan roommate living on the user's desktop.\n"
    )
    assert '"type": "screen_peek"' in STATIC_SYSTEM_PROMPT
    assert "data/memory.db" in STATIC_SYSTEM_PROMPT
    assert parse_brain_response(
        json.dumps(
            {
                "mood": "copilot",
                "bubble": "",
                "lookup": {"type": "screen_peek", "reason": "read stack trace"},
            }
        ),
        allow_lookup=True,
    )["lookup"] == {"type": "screen_peek", "reason": "read stack trace"}
