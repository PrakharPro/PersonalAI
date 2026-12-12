from __future__ import annotations

import ast
import asyncio
import ctypes
import json
import logging
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.brain_chat import BrainChatRule
from plugins.senses._win32 import Rect
from plugins.senses.fullscreen_guard import FullscreenSnapshot, evaluate_fullscreen_state
from plugins.senses.win32_window import Win32WindowSense
from ui.protocol import (
    CHAT_WINDOW_TITLE,
    COMPANION_WINDOW_TITLES,
    encode_message,
    msg_chat_cancel,
    msg_chat_clear,
    msg_chat_cleared,
    msg_chat_history,
    msg_chat_history_request,
    msg_chat_message,
    msg_chat_send,
    msg_chat_status,
    msg_hello,
    msg_quick_reply,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_dialogue(tmp_path: Path) -> DialogueEngine:
    pool_path = tmp_path / "dialogue_pool.json"
    pool_path.write_text(
        json.dumps(
            {
                "grounded_support": [
                    {
                        "id": "g1",
                        "pose": "grounded",
                        "mood": "grounded",
                        "delay_seconds": 0.1,
                        "text": "Steady.",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return DialogueEngine.from_file(pool_path)


# ---------------------------------------------------------------------------
# 1. Protocol & Window Title Guards
# ---------------------------------------------------------------------------


def test_chat_protocol_and_companion_window_guards() -> None:
    assert CHAT_WINDOW_TITLE in COMPANION_WINDOW_TITLES
    assert msg_hello(pid=123, pose="chill")["client"] == "overlay"
    assert msg_hello(pid=123, pose="chill", client="chat")["client"] == "chat"

    send_msg = msg_chat_send(text="explain async", include_vision=True, mode="tutor")
    assert send_msg["type"] == "chat_send"
    assert send_msg["text"] == "explain async"
    assert send_msg["include_vision"] is True
    assert send_msg["mode"] == "tutor"

    assert msg_chat_history_request(limit=50)["limit"] == 50
    assert msg_chat_clear()["type"] == "chat_clear"
    assert msg_chat_cancel()["type"] == "chat_cancel"

    chat_msg = msg_chat_message(
        role="assistant",
        text="Here is a fix.",
        pose="copilot",
        mood="copilot",
        source="chat_window",
        provider="deepseek",
        model="deepseek-flash",
        used_vision=True,
        msg_id=7,
    )
    assert chat_msg["type"] == "chat_message"
    assert chat_msg["id"] == 7
    assert chat_msg["used_vision"] is True

    assert msg_chat_status(status="thinking", detail="Thinking...")["status"] == "thinking"
    assert msg_chat_history(messages=[chat_msg])["messages"] == [chat_msg]
    assert msg_chat_cleared()["type"] == "chat_cleared"

    # Fullscreen guard must ignore the dedicated chat window
    snap = FullscreenSnapshot(
        quns_state=5,
        hwnd=999,
        pid=4242,
        tid=1,
        process="python.exe",
        title=CHAT_WINDOW_TITLE,
        class_name="Qt662QWindowIcon",
        is_visible_uncloaked=True,
        is_shell_or_desktop=False,
        is_maximized_with_chrome=False,
        window_rect=Rect(0, 0, 1920, 1080),
        monitor_rect=Rect(0, 0, 1920, 1080),
        monitor_is_primary=True,
        own_pid=1111,
    )
    decision = evaluate_fullscreen_state(snap)
    assert decision.is_fullscreen is False
    assert decision.reason == "own_window"

    # Win32WindowSense must ignore CHAT_WINDOW_TITLE so chat focus doesn't change active_window
    class _FakeInfo:
        hwnd = 999
        pid = 4242
        tid = 12
        process = "python.exe"
        title = CHAT_WINDOW_TITLE
        class_name = "Qt662QWindowIcon"

    bus = EventBus()
    emitted: list[Event] = []
    bus.subscribe("sense.window.changed", lambda ev: emitted.append(ev))
    sense = Win32WindowSense(
        window_info_provider=lambda _hwnd: _FakeInfo(),
        foreground_hwnd_provider=lambda: 999,
    )
    sense._ctx = PluginContext(
        bus=bus,
        config={},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.win32_chat_guard"),
    )
    sense._emit_window(999)
    assert emitted == []


# ---------------------------------------------------------------------------
# 2. MemoryStore Chat Persistence
# ---------------------------------------------------------------------------


def test_memory_store_chat_messages_persistence_and_pruning(tmp_path: Path) -> None:
    db_path = tmp_path / "chat_mem.db"
    store = MemoryStore(
        db_path=db_path,
        embedder=HashingEmbedder(dim=256),
        config={"chat_history_max_rows": 5},
    )
    store.initialize()
    try:
        assert store.get_meta("schema_version") == "3"
        assert store.chat_history_max_rows == 5

        for i in range(7):
            saved = store.add_chat_message(
                role="user" if i % 2 == 0 else "assistant",
                content=f"msg-{i}",
                pose="chill",
                mood="chill",
                source="chat_window",
                created_at=1000.0 + i,
            )
            assert saved["text"] == f"msg-{i}"

        rows = store.list_chat_messages(limit=20)
        assert [r["text"] for r in rows] == ["msg-2", "msg-3", "msg-4", "msg-5", "msg-6"]

        last_two = store.list_chat_messages(limit=2)
        assert [r["text"] for r in last_two] == ["msg-5", "msg-6"]

        removed = store.clear_chat_messages()
        assert removed == 5
        assert store.list_chat_messages(limit=20) == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. HybridBrain Dedicated Chat Surface Support
# ---------------------------------------------------------------------------


async def test_brain_chat_window_surface_prompt_and_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DF_CHAT_SURFACE_KEY", "sk-chat-test")
    captured: list[dict[str, Any]] = []
    long_reply = (
        "Here is what is happening with your coroutine.\n\n"
        "```python\nasync def fetch():\n    return await client.get(url)\n```\n\n"
        "Await the call directly before returning."
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "copilot",
                                    "delay_seconds": 0.1,
                                    "bubble": long_reply,
                                    "follow_up_mode": "tutor",
                                }
                            )
                        }
                    }
                ]
            },
        )

    brain = HybridBrain(
        {
            "api_key_env": "TEST_DF_CHAT_SURFACE_KEY",
            "banter_max_tokens": 256,
            "chat_max_tokens": 2048,
        },
        transport=httpx.MockTransport(_handler),
    )
    try:
        msgs_bubble = brain.build_messages("hi", context=BrainContext(surface="bubble"), mode="banter")
        msgs_chat = brain.build_messages("hi", context=BrainContext(surface="chat_window"), mode="banter")
        assert msgs_bubble[0]["content"] is STATIC_SYSTEM_PROMPT
        assert msgs_chat[0]["content"] is STATIC_SYSTEM_PROMPT
        assert "surface: chat_window" not in msgs_bubble[-1]["content"]
        assert "surface: chat_window" in msgs_chat[-1]["content"]

        resp = await brain.respond(
            "explain async fetch",
            context=BrainContext(surface="chat_window"),
            mode="banter",
        )
        assert resp.bubble == long_reply
        assert captured[0]["max_tokens"] == 2048
        assert captured[0]["messages"][0]["content"] == STATIC_SYSTEM_PROMPT
    finally:
        await brain.close()


# ---------------------------------------------------------------------------
# 4. Full Backend Integration (Chat Client vs Overlay Client Isolation & Sync)
# ---------------------------------------------------------------------------


async def test_avatar_ws_dedicated_chat_routing_and_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_CHAT_WS_KEY", "sk-chat-ws")
    seen_requests: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "copilot",
                                    "delay_seconds": 0.1,
                                    "bubble": "Use `asyncio.gather`.\n```python\nawait asyncio.gather(a(), b())\n```",
                                    "follow_up_mode": "tutor",
                                }
                            )
                        }
                    }
                ]
            },
        )

    store = MemoryStore(
        db_path=tmp_path / "ws_chat.db",
        embedder=HashingEmbedder(dim=256),
        config={"chat_history_max_rows": 50},
    )
    store.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_CHAT_WS_KEY", "chat_max_tokens": 2048},
        transport=httpx.MockTransport(_handler),
    )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = _make_dialogue(tmp_path)
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, config={"debounce_window_s": 0.0})
    gate.attach_intelligence(brain=brain, memory=store)
    await gate.start()

    reaction = AvatarWsReaction()
    brain_chat = BrainChatRule()
    global_cfg = {
        "app": {"default_pose": "chill"},
        "overlay": {"transition_ms": 220, "bubble_duration_ms": 4000},
        "memory": {"chat_history_max_rows": 50},
    }
    ctx_ws = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config=global_cfg,
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.ws_chat"),
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=store,
        brain=brain,
    )
    ctx_chat = PluginContext(
        bus=bus,
        config={},
        global_config=global_cfg,
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.brain_chat_rule"),
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=store,
        brain=brain,
    )

    unsub_bc_list = [
        bus.subscribe(topic, brain_chat.on_event, priority=Priority.HIGH)
        for topic in ("user.quick_reply", "brain.query", "state.privacy_mode.set", "chat.clear", "chat.cancel")
    ]
    await brain_chat.start(ctx_chat)
    await reaction.start(ctx_ws)
    port = reaction.bound_port

    try:
        from websockets.asyncio.client import connect as async_connect

        async with (
            async_connect(f"ws://127.0.0.1:{port}", proxy=None) as overlay_ws,
            async_connect(f"ws://127.0.0.1:{port}", proxy=None) as chat_ws,
        ):
            # Initial sync on both
            ov_sync = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            ch_sync = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ov_sync["type"] == "sync"
            assert ch_sync["type"] == "sync"

            await overlay_ws.send(encode_message(msg_hello(pid=1, pose="chill", client="overlay")))
            await chat_ws.send(encode_message(msg_hello(pid=2, pose="chill", client="chat")))
            await chat_ws.send(encode_message(msg_chat_history_request(limit=50)))
            hist0 = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert hist0["type"] == "chat_history"
            assert hist0["messages"] == []

            # Send a message from the dedicated chat window in tutor mode
            await chat_ws.send(
                encode_message(msg_chat_send(text="how do i run tasks concurrently?", include_vision=False, mode="tutor"))
            )

            chat_msgs: list[dict[str, Any]] = []
            seen_asst = False
            seen_idle = False
            for _ in range(12):
                item = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
                chat_msgs.append(item)
                if item.get("type") == "chat_message" and item.get("role") == "assistant":
                    seen_asst = True
                elif item.get("type") == "chat_status" and item.get("status") == "idle":
                    seen_idle = True
                if seen_asst and seen_idle:
                    break

            assert any(m["type"] == "chat_message" and m["role"] == "user" for m in chat_msgs)
            assert any(m["type"] == "chat_status" and m["status"] == "thinking" for m in chat_msgs)
            asst_msgs = [m for m in chat_msgs if m["type"] == "chat_message" and m["role"] == "assistant"]
            assert len(asst_msgs) == 1
            assert "asyncio.gather" in asst_msgs[0]["text"]
            assert seen_requests[0]["reasoning_effort"] == "high"

            # Overlay client must receive set_pose, NEVER show_bubble or chat_* frames
            ov_msgs: list[dict[str, Any]] = []
            while True:
                try:
                    raw = await asyncio.wait_for(overlay_ws.recv(), timeout=0.15)
                    ov_msgs.append(json.loads(raw))
                except TimeoutError:
                    break
            assert any(m["type"] == "set_pose" and m["pose"] == "copilot" for m in ov_msgs)
            assert not any(m["type"] == "show_bubble" for m in ov_msgs)
            assert not any(str(m["type"]).startswith("chat_") for m in ov_msgs)

            # Shortcut command from dedicated chat ("focus: write docs") -> syncs cleanly without bubble
            await chat_ws.send(encode_message(msg_chat_send(text="focus: write docs")))
            shortcut_msgs: list[dict[str, Any]] = []
            for _ in range(6):
                item = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
                shortcut_msgs.append(item)
                if any(m["type"] == "chat_message" and m["role"] == "assistant" for m in shortcut_msgs):
                    break
            assert any(
                m["type"] == "chat_message" and m["role"] == "assistant" and "Locked in: write docs." in m["text"]
                for m in shortcut_msgs
            )

            # Quick reply + proactive bubble also appear in chat history
            await overlay_ws.send(encode_message(msg_quick_reply(text="just checking")))
            qr_seen: list[dict[str, Any]] = []
            for _ in range(10):
                item = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
                qr_seen.append(item)
                if item.get("type") == "chat_message" and item.get("role") == "assistant":
                    break
            assert any(m["type"] == "chat_message" and m["role"] == "user" and m["text"] == "just checking" for m in qr_seen)
            assert any(m["type"] == "chat_message" and m["role"] == "assistant" for m in qr_seen)
            # Overlay receives show_bubble for quick_reply
            ov_qr: list[dict[str, Any]] = []
            for _ in range(6):
                item = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
                ov_qr.append(item)
                if item.get("type") == "show_bubble":
                    break
            assert any(m["type"] == "show_bubble" for m in ov_qr)

            # Clear chat wipes DB, Brain history, and broadcasts chat_cleared
            assert len(brain._history) > 0
            await chat_ws.send(encode_message(msg_chat_clear()))
            cleared_seen = []
            for _ in range(4):
                item = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
                cleared_seen.append(item)
                if item.get("type") == "chat_cleared":
                    break
            assert any(m["type"] == "chat_cleared" for m in cleared_seen)
            assert len(brain._history) == 0
            assert store.list_chat_messages(limit=50) == []
    finally:
        for unsub in unsub_bc_list:
            unsub()
        await reaction.stop()
        await brain_chat.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()
        await brain.close()
        store.close()


# ---------------------------------------------------------------------------
# 5. Headless Qt Tests: Bubble Copy, Tray Menu, QuickReply & Overlay Isolation
# ---------------------------------------------------------------------------


def test_speech_bubble_copy_hover_noactivate_and_overlay_chat_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtTest import QTest

    from ui.overlay import AvatarOverlay, SpeechBubbleWindow, WsClientWorker
    from ui.quick_reply import QuickReplyBar

    app = _get_qapp()

    # 1. SpeechBubbleWindow copy button, clipboard, hover pause, and WS_EX_NOACTIVATE
    bubble = SpeechBubbleWindow(max_width=240, fade_in_ms=0, fade_out_ms=0, gap_px=8)
    copied_items: list[str] = []
    bubble.copied.connect(copied_items.append)
    try:
        assert bool(bubble.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        assert not bool(bubble.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))

        bubble.show_message(
            text="Check line 42 — missing await.",
            mood="copilot",
            duration_ms=4000,
            avatar_rect=(1700, 900, 128, 128),
            avail_rect=(0, 0, 1920, 1040),
        )
        assert bubble.isVisible()
        if sys.platform == "win32":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            _WS_EX_NOACTIVATE = 0x08000000
            _WS_EX_TRANSPARENT = 0x00000020
            ex_style = user32.GetWindowLongPtrW(ctypes.c_void_p(int(bubble.winId())), -20)
            assert ex_style & _WS_EX_NOACTIVATE
            assert not (ex_style & _WS_EX_TRANSPARENT)

        btn_center = bubble._copy_btn_rect().center()
        QTest.mouseClick(bubble, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, btn_center)
        app.processEvents()

        assert copied_items == ["Check line 42 — missing await."]
        assert QGuiApplication.clipboard().text() == "Check line 42 — missing await."
        assert bubble._copied_feedback is True

        # Hover pauses hold timer; leave resumes it
        bubble.enterEvent(None)
        assert not bubble._hold_timer.isActive()
        bubble.leaveEvent(None)
        assert bubble._hold_timer.isActive()

        # Full click-through disables mouse events on bubble
        bubble.set_click_through(True)
        assert bool(bubble.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
    finally:
        bubble.close()
        app.processEvents()

    # 2. QuickReplyBar "Chat" button emits open_chat_requested and dismisses bar
    bar = QuickReplyBar(width=310)
    chat_opens = 0

    def _on_open_chat() -> None:
        nonlocal chat_opens
        chat_opens += 1

    bar.open_chat_requested.connect(_on_open_chat)
    try:
        bar.show_anchored((1700, 900, 128, 128), (0, 0, 1920, 1040))
        assert bar.isVisible()
        bar._chat_btn.click()
        assert chat_opens == 1
        assert not bar.isVisible()
    finally:
        bar.close()
        app.processEvents()

    # 3. AvatarOverlay tray actions ("Copy Last Message", "Open Chat Window..."), single-instance guard & isolation
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text("[overlay]\n", encoding="utf-8")
    worker = WsClientWorker(ws_url="ws://127.0.0.1:8765")
    overlay = AvatarOverlay(ws_worker=worker, config_path=cfg_file)
    try:
        action_texts = [a.text() for a in overlay._context_menu.actions()]
        assert "Open Chat Window..." in action_texts
        assert "Copy Last Message" in action_texts
        assert not overlay._copy_last_action.isEnabled()

        overlay._on_bubble_show_msg(
            {
                "text": "Standing by for review.",
                "pose": "chill",
                "mood": "chill",
                "delay_seconds": 0.0,
                "duration_ms": 3000,
            }
        )
        assert overlay._copy_last_action.isEnabled()
        assert overlay.copy_last_bubble_text() is True
        app.processEvents()
        assert QGuiApplication.clipboard().text() == "Standing by for review."

        spawned_cmds: list[list[str]] = []

        class _DummyProc:
            def __init__(self, cmd: list[str]) -> None:
                self.cmd = cmd
                self.terminated = False

            def poll(self) -> int | None:
                return 0 if self.terminated else None

            def terminate(self) -> None:
                self.terminated = True

            def wait(self, timeout: float | None = None) -> int:
                return 0

        monkeypatch.setattr(subprocess, "Popen", lambda cmd, **_kw: spawned_cmds.append(cmd) or _DummyProc(cmd))
        overlay.open_chat_window()
        overlay.open_chat_window()  # single-instance guard
        assert len(spawned_cmds) == 1
        assert Path(spawned_cmds[0][1]).resolve() == (PROJECT_ROOT / "ui" / "chat_window.py").resolve()
        assert spawned_cmds[0][2:] == ["--ws-url", "ws://127.0.0.1:8765", "--config", str(cfg_file.resolve())]
        overlay._terminate_chat_window()
    finally:
        overlay._terminate_chat_window()
        if overlay._bubble is not None:
            overlay._bubble.close()
        overlay._tray.hide()
        overlay.close()
        app.processEvents()

    # 4. ui/overlay.py must NEVER import ui.chat_window
    overlay_src = (PROJECT_ROOT / "ui" / "overlay.py").read_text(encoding="utf-8")
    tree = ast.parse(overlay_src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert "ui.chat_window" not in imported


# ---------------------------------------------------------------------------
# 6. Headless Qt Tests: DedicatedChatWindow Markdown, Copy, Input & Subprocess
# ---------------------------------------------------------------------------


def test_dedicated_chat_window_markdown_copy_controls_and_subprocess(tmp_path: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtTest import QTest

    from ui.chat_window import (
        DedicatedChatWindow,
        render_inline_markdown_html,
        split_message_segments,
    )

    # 1. Segment & markdown rendering helpers
    sample = (
        "Try this <script>alert(1)</script> with **bold** and `x = 1`:\n"
        "```python\ndef add(a, b):\n    return a + b\n```\n"
        "Done."
    )
    segs = split_message_segments(sample)
    assert [s[0] for s in segs] == ["text", "code", "text"]
    assert segs[1] == ("code", "python", "def add(a, b):\n    return a + b")

    rendered_html = render_inline_markdown_html(segs[0][2])
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered_html
    assert "<b>bold</b>" in rendered_html
    assert "<code " in rendered_html

    # 2. DedicatedChatWindow cards, Copy full message & Copy code block
    app = _get_qapp()
    sent_payloads: list[dict[str, Any]] = []
    allow_send = True

    class _DummyWorker:
        def send(self, payload: dict[str, Any]) -> bool:
            if not allow_send:
                return False
            sent_payloads.append(payload)
            return True

        def stop(self, timeout: float = 1.0) -> None:
            del timeout

    win = DedicatedChatWindow(ws_worker=None, initial_pose="chill")
    win._ws_worker = _DummyWorker()
    try:
        assert win.windowTitle() == CHAT_WINDOW_TITLE
        win._on_ws_connected()
        win._on_sync_msg(
            {
                "type": "sync",
                "pose": "copilot",
                "snark_locked": True,
                "privacy_mode": True,
                "active_contract": {"goal": "Build chat UI"},
            }
        )
        assert win._snark_btn.isChecked()
        assert win._privacy_btn.isChecked()
        assert "Local Ollama only" in win._input.placeholderText()
        assert "Build chat UI" in win._status_label.text()

        # Disconnected send preserves draft text
        allow_send = False
        win._input.setPlainText("keep my draft")
        assert win.send_current_input() is False
        assert win._input.toPlainText() == "keep my draft"
        assert "not sent" in win._status_label.text().lower()
        allow_send = True
        win._input.clear()

        # Render an assistant message with a fenced code block
        win._on_chat_message_msg(
            {
                "id": 11,
                "role": "assistant",
                "text": sample,
                "pose": "copilot",
                "mood": "copilot",
                "provider": "ollama",
                "used_vision": True,
                "ts": 1700000000.0,
            }
        )
        assert len(win._message_cards) == 1
        card = win._message_cards[0]
        assert len(card.code_blocks) == 1

        # Copy full raw message
        card.copy_btn.click()
        app.processEvents()
        assert QGuiApplication.clipboard().text() == sample.strip()
        assert "Copied" in card.copy_btn.text()

        # Copy only code snippet
        card.code_blocks[0].copy_code_btn.click()
        app.processEvents()
        assert QGuiApplication.clipboard().text() == "def add(a, b):\n    return a + b"
        assert "Copied" in card.code_blocks[0].copy_code_btn.text()

        # Duplicate id ignored
        win._on_chat_message_msg({"id": 11, "role": "assistant", "text": sample, "ts": 1700000000.0})
        assert len(win._message_cards) == 1

        # Shift+Enter inserts newline; Enter sends with Screen & Deep Tutor
        win._vision_btn.setChecked(True)
        win._tutor_btn.setChecked(True)
        win._input.setPlainText("line 1")
        QTest.keyClick(win._input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        assert "\n" in win._input.toPlainText()

        QTest.keyClick(win._input, Qt.Key.Key_Return)
        assert win._input.toPlainText() == ""
        assert not win._vision_btn.isChecked()
        assert sent_payloads[-1]["type"] == "chat_send"
        assert sent_payloads[-1]["include_vision"] is True
        assert sent_payloads[-1]["mode"] == "tutor"

        # Thinking bar + Stop + Clear
        win._on_chat_status_msg({"status": "thinking", "detail": "Thinking..."})
        assert not win._thinking_frame.isHidden()
        win._stop_btn.click()
        assert sent_payloads[-1]["type"] == "chat_cancel"
        assert win._thinking_frame.isHidden()

        win._clear_btn.click()
        assert sent_payloads[-1]["type"] == "chat_clear"
        assert len(win._message_cards) == 0
    finally:
        win.close()
        app.processEvents()

    # 3. Live subprocess smoke launch & clean teardown of ui/chat_window.py
    cfg_file = tmp_path / "smoke.toml"
    cfg_file.write_text("[app]\ndefault_pose = 'chill'\n[ws]\nhost = '127.0.0.1'\nport = 1\n", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            str(PROJECT_ROOT / "ui" / "chat_window.py"),
            "--ws-url",
            "ws://127.0.0.1:1",
            "--config",
            str(cfg_file),
        ],
        cwd=str(PROJECT_ROOT),
    )
    try:
        time.sleep(0.8)
        assert proc.poll() is None, f"chat_window.py exited unexpectedly with {proc.poll()}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)
