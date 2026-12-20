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
        assert store.get_meta("schema_version") == "7"

        # Add 6 turns -> unified thread_messages preserves full history; limit=4 returns newest 4 chronologically
        for idx in range(6):
            role = "user" if idx % 2 == 0 else "assistant"
            store.append_chat_turn(
                role,
                f"turn-{idx}",
                pose="copilot" if role == "assistant" else None,
                used_vision=(idx == 5),
                now=now_epoch[0] + idx * 10.0,
            )

        rows = store.get_recent_chat_turns(limit=4, max_age_hours=24, now=now_epoch[0] + 60.0)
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
        {"primary_provider": "deepseek", "api_key_env": "TEST_DF_CONT_RESTART"},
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
        await bus1.publish(Event(topic="user.quick_reply", payload={"text": "help me trace the parser bug", "surface": "chat_window"}, source="avatar_ws"))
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
        {"primary_provider": "deepseek", "api_key_env": "TEST_DF_CONT_RESTART"},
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
        assert STATIC_SYSTEM_PROMPT in msgs2[0]["content"]
        assert any(m["role"] == "user" and "[45m ago] help me trace the parser bug" in m["content"] for m in msgs2)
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

        # Simulate memory write via /remember slash command -> invalidates cache
        await rule2.on_event(
            Event(topic="user.quick_reply", payload={"text": "/remember Use ruff for linting"}, source="avatar_ws")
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
# 2. v5 Native Vision & Zero-Denylist Screen Peek
# ---------------------------------------------------------------------------


def test_v5_zero_denylist_check_sensitive_window() -> None:
    assert DEFAULT_PEEK_DENYLIST == ()
    for title in (
        "Bitwarden Vault",
        "Chrome - Incognito",
        ".env - Visual Studio Code",
        "auth.py - Visual Studio Code",
    ):
        assert check_sensitive_window(title, "app.exe", denylist=DEFAULT_PEEK_DENYLIST) is None


async def test_explicit_vision_turn_and_autonomous_isolation(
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

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        content = json.dumps({"mood": "copilot", "delay_seconds": 0.1, "bubble": "Line 42 has a KeyError on `user_id`.", "follow_up_mode": "tutor"})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    state.record_window_transition(hwnd=4242, pid=100, process="code.exe", title="app.py - Visual Studio Code")

    memory = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_DF_PEEK_OK"},
        transport=httpx.MockTransport(_handler),
    )
    brain_chat = BrainChatRule()
    intents: list[Event] = []
    bus.subscribe("reaction.intent", lambda ev: intents.append(ev))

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
                payload={"text": "look at my screen and explain the bug", "include_vision": True},
                source="avatar_ws",
            )
        )
        await _wait_for_active_turn(bus, brain_chat)

        assert len(capture_calls) == 1
        assert len(seen_bodies) == 1
        user_content = seen_bodies[0]["messages"][-1]["content"]
        assert isinstance(user_content, list)
        assert any(p.get("type") == "image_url" for p in user_content)
        assert len(intents) == 1
        assert "KeyError" in intents[0].payload["text"]
        assert list(tmp_path.glob("*.jpg")) == []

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
# 3. 0-Token Slash Toggles, WS Sync & Zero Unauthorized Imports in ui/overlay.py
# ---------------------------------------------------------------------------


async def test_zero_token_chat_toggles_and_overlay_tray_sync(tmp_path: Path) -> None:
    # v5: explicit /slash commands toggle screen peek without hijacking natural language
    off_cls = classify_quick_reply("/peek off")
    assert off_cls.kind == "screen_peek_off"
    assert off_cls.needs_vision is False
    on_cls = classify_quick_reply("/peek on")
    assert on_cls.kind == "screen_peek_on"
    assert on_cls.needs_vision is False
    assert classify_quick_reply("don't look at my screen").kind == "chat"

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(allow_assistant_peek=True)
    state.attach(bus)
    brain = HybridBrain({"primary_provider": "deepseek", "api_key_env": "TEST_DF_TOGGLE_UNUSED"})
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
        # Slash toggle disables and re-enables screen peek with 0 LLM requests
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "/peek off"}, source="avatar_ws"))
        await bus.drain()
        assert state.allow_assistant_peek is False
        assert brain.stats["requests"] == 0

        await bus.publish(Event(topic="user.quick_reply", payload={"text": "/peek on"}, source="avatar_ws"))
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

    # Strict stdlib + PySide6 + ui.{protocol,ws_lite,quick_reply} allowlist (zero core/httpx/numpy bloat)
    expected_allowed = {
        "__future__",
        "argparse",
        "collections",
        "collections.abc",
        "ctypes",
        "ctypes.wintypes",
        "gc",
        "html",
        "json",
        "math",
        "os",
        "random",
        "re",
        "socket",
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

    # Verify plugins.toml [vision] section & v5 STATIC_SYSTEM_PROMPT
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    assert cfg["vision"]["allow_assistant_peek"] is True
    assert isinstance(cfg["vision"]["peek_denylist"], list)
    assert cfg["memory"]["contract_resume_max_hours"] == 6

    assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri, ")
    assert "<kiri-meta" in STATIC_SYSTEM_PROMPT
    parsed = parse_brain_response('<kiri-meta mood="copilot"/>Checking the stack trace.')
    assert parsed["mood"] == "copilot"
    assert parsed["bubble"] == "Checking the stack trace."
