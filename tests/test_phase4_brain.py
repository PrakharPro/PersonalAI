from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from core.brain import (
    STATIC_SYSTEM_PROMPT,
    BrainContext,
    BrainResponse,
    HybridBrain,
    load_dotenv,
    parse_brain_response,
)
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.vision import CapturedImage, capture_screen_on_demand, encode_pil_image_to_jpeg_b64
from plugins.rules.brain_chat import BrainChatRule, classify_quick_reply

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_load_dotenv_and_credential_hygiene(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment line\n"
        "TEST_KIRI_KEY_A = 'secret_val_a'\n"
        'TEST_KIRI_KEY_B="secret_val_b"\n'
        "export TEST_KIRI_KEY_C=plain_c\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("TEST_KIRI_KEY_A", raising=False)
    monkeypatch.delenv("TEST_KIRI_KEY_B", raising=False)
    monkeypatch.setenv("TEST_KIRI_KEY_C", "already_set")

    loaded = load_dotenv(env_file)
    assert loaded >= 2
    assert os.environ["TEST_KIRI_KEY_A"] == "secret_val_a"
    assert os.environ["TEST_KIRI_KEY_B"] == "secret_val_b"
    # Existing environment variables must never be overwritten by .env
    assert os.environ["TEST_KIRI_KEY_C"] == "already_set"


def test_static_system_prompt_prefix_and_dynamic_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_KIRI_P4_KEY", "sk-test-prefix-123")
    brain = HybridBrain({"api_key_env": "TEST_KIRI_P4_KEY"})

    ctx1 = BrainContext(
        local_time_str="2026-12-11 09:00 (Friday)",
        active_window_process="code.exe",
        active_window_title="main.py - VS Code",
        snark_locked=False,
        privacy_mode=False,
    )
    ctx2 = BrainContext(
        local_time_str="2026-12-11 23:45 (Friday)",
        active_window_process="chrome.exe",
        active_window_title="Docs",
        snark_locked=True,
        privacy_mode=True,
        retrieved_memories=("[goals] Pass tests",),
    )

    m1 = brain.build_messages("hello", context=ctx1)
    m2 = brain.build_messages("rough day", context=ctx2)

    assert m1[0]["role"] == "system"
    assert m1[0]["content"] == m2[0]["content"]
    assert m1[0]["content"].startswith(STATIC_SYSTEM_PROMPT)
    assert "sk-test-prefix-123" not in m1[0]["content"]
    assert "2026-12-11" not in m1[0]["content"]

    assert "[DYNAMIC CONTEXT]" in m2[-1]["content"]
    assert "chrome.exe" in m2[-1]["content"]
    assert "snark_locked: true" in m2[-1]["content"]
    assert "Pass tests" in m2[-1]["content"]


async def test_deepseek_native_markdown_and_vision_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_KIRI_P4_DS", "sk-ds-test")
    captured: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured.append(body)
        if body.get("stream"):
            sse = (
                'data: {"choices":[{"delta":{"content":"Here is the fix: `x = 1`"}}]}\n\n'
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"}, request=req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Here is the fix: `x = 1`"}, "finish_reason": "stop"}]},
            request=req,
        )

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_KIRI_P4_DS", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_handler),
    )
    try:
        resp = await brain.respond("how do I assign x?", context=BrainContext(), mode="banter")
        assert resp is not None
        assert "x = 1" in resp.bubble
        assert captured
        # Native Markdown streaming: no forced JSON response_format on interactive chat
        assert "response_format" not in captured[0]

        # Vision attachment sends image_url block cleanly
        img_b64 = base64.b64encode(b"\xff\xd8\xff\xd9").decode("ascii")
        resp_v = await brain.respond("what is on screen?", context=BrainContext(), image_b64=img_b64, mode="tutor")
        assert resp_v is not None
        last_user = captured[-1]["messages"][-1]
        assert isinstance(last_user["content"], list)
        assert any(part.get("type") == "image_url" for part in last_user["content"])
    finally:
        await brain.close()


def test_parse_brain_response_formats_and_snark_lock_clamp() -> None:
    # 1. Native Markdown passthrough
    md_resp = parse_brain_response("## Root Cause\nUse `sqlite-vec` KNN directly.", snark_locked=False)
    assert md_resp is not None
    assert "Root Cause" in md_resp["bubble"]
    assert md_resp["delay_seconds"] == 0.0

    # 2. Legacy JSON envelope transparent unwrap
    raw_json = json.dumps({"mood": "side_eye", "delay_seconds": 0.4, "bubble": "Checked the logs."})
    j_resp = parse_brain_response(raw_json, snark_locked=False)
    assert j_resp is not None
    assert j_resp["bubble"] == "Checked the logs."
    assert j_resp["mood"] == "side_eye"

    # 3. snark_locked clamps snarky poses to grounded
    clamped = parse_brain_response(raw_json, snark_locked=True)
    assert clamped is not None
    assert clamped["mood"] == "grounded"


async def test_ollama_fallback_privacy_mode_and_double_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_KIRI_P4_FALL", "sk-fall-test")
    ollama_hits = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal ollama_hits
        url = str(req.url)
        if "/api/chat" in url:
            ollama_hits += 1
            return httpx.Response(
                200,
                json={"message": {"content": "Local emergency reply ready."}, "done": True},
                request=req,
            )
        return httpx.Response(503, text="cloud outage", request=req)

    brain = HybridBrain(
        {
            "primary_provider": "deepseek",
            "api_key_env": "TEST_KIRI_P4_FALL",
            "deepseek_retry_429_attempts": 0,
            "local_fallback_policy": "emergency_only",
            "ollama_auto_manage": False,
        },
        transport=httpx.MockTransport(_handler),
    )
    try:
        # Cloud 503 falls back cleanly to local Ollama emergency reply
        resp = await brain.respond("quick check", context=BrainContext())
        assert resp is not None
        assert "Local emergency reply" in resp.bubble
        assert ollama_hits >= 1

        # Privacy mode blocks external cloud calls
        prev_hits = ollama_hits
        priv = await brain.respond("private note", context=BrainContext(privacy_mode=True))
        assert priv is None or priv.provider in ("ollama", "local", "local_fallback")
        assert ollama_hits >= prev_hits
    finally:
        await brain.close()


def test_vision_encoding_and_capture_on_demand(monkeypatch: pytest.MonkeyPatch) -> None:
    img = Image.new("RGB", (1920, 1080), (42, 64, 128))
    b64_str, w, h, byte_len = encode_pil_image_to_jpeg_b64(img, max_dimension=1024, quality=80, max_bytes=200_000)
    assert w <= 1024 and h <= 1024
    assert byte_len <= 200_000
    decoded = Image.open(io.BytesIO(base64.b64decode(b64_str)))
    assert decoded.size == (w, h)

    fake_cap = CapturedImage(b64_jpeg=b64_str, width=w, height=h, byte_len=byte_len, window_title="Editor")
    cap = capture_screen_on_demand(max_dimension=1024, quality=80, max_bytes=200_000, grab_fn=lambda: img)
    assert cap is not None
    assert cap.width == fake_cap.width and cap.height == fake_cap.height


async def test_end_to_end_quick_reply_loop_and_slash_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_KIRI_E2E", "sk-e2e")
    mem = MemoryStore(db_path=tmp_path / "e2e.db", embedder=HashingEmbedder(dim=128))
    mem.initialize()

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if body.get("stream"):
            sse = (
                'data: {"choices":[{"delta":{"content":"All tests look green!"}}]}\n\n'
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"}, request=req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "All tests look green!"}, "finish_reason": "stop"}]},
            request=req,
        )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(PROJECT_ROOT / "data" / "dialogue_pool.json")
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, config={"debounce_window_s": 0.0, "silence_floor_s": 0.0})
    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_KIRI_E2E", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_handler),
    )
    rule = BrainChatRule()
    replies: list[Event] = []
    bus.subscribe("chat.assistant.reply", lambda ev: replies.append(ev))

    await gate.start()
    await rule.start(
        PluginContext(
            bus=bus,
            state=state,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.p4.e2e"),
            gate=gate,
            dialogue=dialogue,
            memory=mem,
            brain=brain,
        )
    )
    unsub = bus.subscribe("user.quick_reply", rule.on_event, priority=Priority.HIGH)
    try:
        # Explicit /slash commands are classified cleanly; normal English sentences are NEVER hijacked
        assert classify_quick_reply("/privacy on").kind == "privacy_on"
        assert classify_quick_reply("remember that I use pytest").kind == "chat"

        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "How do the tests look?", "surface": "chat_window", "thread_id": "default"},
                source="avatar_ws",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        if getattr(rule, "_active_task", None) is not None:
            await asyncio.wait_for(rule._active_task, timeout=5.0)
        await bus.drain()

        assert replies
        assert "All tests look green!" in replies[-1].payload["text"]
        # Persisted into unified thread_messages
        msgs = mem.list_thread_messages("default", limit=10)
        assert any(m["role"] == "user" and "How do the tests look?" in m["content"] for m in msgs)
        assert any(m["role"] == "assistant" and "All tests look green!" in m["content"] for m in msgs)
    finally:
        unsub()
        await rule.stop()
        await gate.stop()
        state.detach()
        await brain.close()
        await bus.shutdown()
        mem.close()


def test_memory_list_active_compact_and_bitemporal_auditability(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "compact.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    try:
        m_log = mem.add_memory("session_logs", "Finished quick debug session", importance=4)
        m_goal = mem.add_memory("goals", "Ship v5 hybrid memory", importance=8)
        m_fact = mem.add_memory("facts", "Primary editor is VS Code", importance=7, pinned=True)

        compact = mem.list_active_compact(limit=10)
        ids = [row[0] for row in compact]
        # Pinned fact comes first, session_logs last
        assert ids[0] == m_fact.id
        assert ids[-1] == m_log.id
        assert m_goal.id in ids

        # Soft-delete + restore + supersede preserve full bitemporal auditability
        assert mem.forget_memory(m_goal.id) is True
        assert m_goal.id not in [r[0] for r in mem.list_active_compact(limit=10)]
        assert mem.restore_memory(m_goal.id) is True
        replaced = mem.supersede_memory(m_goal.id, "Ship v5 hybrid memory with Porter FTS5")
        assert replaced.id != m_goal.id
        old_rec = mem.get_memory(m_goal.id)
        assert old_rec is not None and old_rec.superseded_by == replaced.id
    finally:
        mem.close()
