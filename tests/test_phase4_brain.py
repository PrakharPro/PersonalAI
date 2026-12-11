from __future__ import annotations

import ast
import asyncio
import base64
import ctypes
import io
import json
import logging
import os
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from core.brain import (
    STATIC_SYSTEM_PROMPT,
    VALID_FOLLOW_UP_MODES,
    BrainConfig,
    BrainContext,
    HybridBrain,
    load_dotenv,
    parse_brain_response,
)
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate, ReactionIntent
from core.loader import PluginContext, PluginLoader
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.vision import CapturedImage, capture_screen_on_demand, encode_pil_image_to_jpeg_b64
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.brain_chat import BrainChatRule, classify_quick_reply
from plugins.rules.memory_recorder import MemoryRecorderRule
from plugins.senses._win32 import Rect
from ui.protocol import (
    COMPANION_WINDOW_TITLES,
    OVERLAY_WINDOW_TITLE,
    QUICK_REPLY_WINDOW_TITLE,
    VALID_POSES,
    encode_message,
    msg_quick_reply,
    msg_sync,
    msg_toggle_privacy_mode,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_dialogue(tmp_path: Path) -> DialogueEngine:
    pool = {
        "grounded_support": [
            {
                "id": "g_fallback",
                "pose": "grounded",
                "mood": "grounded",
                "delay_seconds": 0.2,
                "text": "Fallback grounded line.",
            }
        ],
        "idle_return": [
            {
                "id": "idle_1",
                "pose": "chill",
                "mood": "chill",
                "delay_seconds": 0.2,
                "text": "Back already?",
            }
        ],
    }
    pool_path = tmp_path / "dialogue_pool.json"
    pool_path.write_text(json.dumps(pool), encoding="utf-8")
    return DialogueEngine.from_file(pool_path)


# ---------------------------------------------------------------------------
# 1. .env Loader & Credential Hygiene
# ---------------------------------------------------------------------------


def test_load_dotenv_and_credential_hygiene(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    env_key = "TEST_DF_PHASE4_API_KEY"
    other_key = "TEST_DF_PHASE4_EXTRA"
    preset_key = "TEST_DF_PHASE4_PRESET"
    monkeypatch.delenv(env_key, raising=False)
    monkeypatch.delenv(other_key, raising=False)
    monkeypatch.setenv(preset_key, "already_set")

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# comment line",
                "",
                f'export {env_key}="sk-test-secret-9999"',
                f"{other_key}='single_quoted_val'",
                f"{preset_key}=should_not_override",
                "INVALID LINE WITHOUT EQUALS",
            ]
        ),
        encoding="utf-8-sig",
    )

    assert load_dotenv(tmp_path / "does_not_exist.env") == 0
    count = load_dotenv(env_file)
    assert count == 2
    assert os.environ[env_key] == "sk-test-secret-9999"
    assert os.environ[other_key] == "single_quoted_val"
    assert os.environ[preset_key] == "already_set"

    # Repo hygiene: no sk- in plugins.toml, .env in .gitignore
    toml_text = (PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8")
    assert "sk-" not in toml_text
    toml_data = tomllib.loads(toml_text)
    assert toml_data["brain"]["api_key_env"] == "DEEPSEEK_API_KEY"

    gitignore_lines = {
        line.strip()
        for line in (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert ".env" in gitignore_lines

    # Secret scrubbing in repr, _scrub_secret, and failure logs
    def _failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom Bearer {os.environ[env_key]}", request=request)

    brain = HybridBrain(
        {"api_key_env": env_key, "ollama_base_url": "http://127.0.0.1:9"},
        transport=httpx.MockTransport(_failing_handler),
    )
    try:
        assert "sk-test-secret-9999" not in repr(brain)
        assert "sk-test-secret-9999" not in brain._scrub_secret(
            f"Authorization Bearer {os.environ[env_key]} raw={os.environ[env_key]}"
        )
        with caplog.at_level(logging.WARNING):
            resp = asyncio.run(brain.respond("hi"))
        assert resp.provider == "local_fallback"
        for rec in caplog.records:
            assert "sk-test-secret-9999" not in rec.getMessage()
    finally:
        asyncio.run(brain.close())

    # Sync payload never carries any API key fields
    sync_payload = msg_sync(
        pose="chill",
        visible=True,
        suspend_render=False,
        snark_locked=False,
        active_contract=None,
        privacy_mode=True,
    )
    assert "api_key" not in sync_payload
    assert "sk-" not in json.dumps(sync_payload)


# ---------------------------------------------------------------------------
# 2. Immutable STATIC_SYSTEM_PROMPT & Dynamic Context Placement
# ---------------------------------------------------------------------------


def test_static_system_prompt_prefix_and_dynamic_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DF_PHASE4_PREFIX_KEY", "sk-dummy-prefix")
    brain = HybridBrain(
        {
            "api_key_env": "TEST_DF_PHASE4_PREFIX_KEY",
            "max_history_turns": 2,
            "reanchor_every_turns": 2,
        },
        now_dt_provider=lambda: datetime(2026, 12, 11, 14, 30),
    )

    ctx_banter = BrainContext(
        local_time_str="2026-12-11 14:30 (Friday)",
        active_window_process="code.exe",
        active_window_title="overlay.py - VS Code",
        contract_goal="Finish Phase 4",
        snark_locked=False,
        frustration_active=False,
        late_night=False,
        rolling_summary="7d: 2 completed, 0 cancelled, 90.0m focus, 1 distractions",
        retrieved_memories=("[preferences] Likes concise code",),
    )
    ctx_locked = BrainContext(
        local_time_str="2026-12-11 23:45 (Friday)",
        active_window_process="chrome.exe",
        active_window_title="Docs",
        contract_goal=None,
        snark_locked=True,
        frustration_active=True,
        late_night=True,
        rolling_summary="",
        retrieved_memories=("[goals] Pass tests",),
        privacy_mode=True,
    )

    m_banter = brain.build_messages("hey there", context=ctx_banter, mode="banter")
    m_tutor = brain.build_messages(
        "explain this",
        context=ctx_banter,
        mode="tutor",
        image_b64="AAAA",
    )
    m_locked = brain.build_messages(
        "rough day",
        context=ctx_locked,
        mode="banter",
        include_reanchor=True,
    )

    for msgs in (m_banter, m_tutor, m_locked):
        assert msgs[0] == {"role": "system", "content": STATIC_SYSTEM_PROMPT}
        assert msgs[0]["content"] is STATIC_SYSTEM_PROMPT

    # Dynamic state strictly inside final user message, never in system message
    last_banter = m_banter[-1]["content"]
    assert "[DYNAMIC CONTEXT]" in last_banter
    assert "code.exe | overlay.py - VS Code" in last_banter
    assert "focus_contract: Finish Phase 4" in last_banter
    assert "7d: 2 completed" in last_banter
    assert "[preferences] Likes concise code" in last_banter
    assert "User: hey there" in last_banter

    assert isinstance(m_tutor[-1]["content"], list)
    assert "[DYNAMIC CONTEXT]" in m_tutor[-1]["content"][0]["text"]
    assert m_tutor[-1]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"

    last_locked = m_locked[-1]["content"]
    assert "snark_locked=true" in last_locked
    assert "frustration_active=true" in last_locked
    assert "privacy_mode=true" in last_locked
    assert "[PERSONA RE-ANCHOR]" in last_locked

    # Bounded text-only history never stores base64 image payloads
    brain._history.append(("turn1", "reply1"))
    brain._history.append(("turn2", "reply2"))
    brain._history.append(("turn3", "reply3"))
    m_hist = brain.build_messages("turn4", context=ctx_banter, mode="banter")
    # 1 system + 2*2 history + 1 current user = 6 messages
    assert len(m_hist) == 6
    assert [m["content"] for m in m_hist[1:5]] == ["turn2", "reply2", "turn3", "reply3"]


# ---------------------------------------------------------------------------
# 3. DeepSeek V4.1 Flash Banter & Tutor+Vision via MockTransport
# ---------------------------------------------------------------------------


async def test_deepseek_banter_and_tutor_vision_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DF_PHASE4_DS_KEY", "sk-mock-deepseek")
    captured_requests: list[tuple[str, dict[str, Any], str]] = []
    turn_idx = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn_idx
        turn_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), body, request.headers.get("Authorization", "")))

        if turn_idx == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "mood": "side_eye",
                                        "delay_seconds": 0.3,
                                        "bubble": "Back on docs already?",
                                        "follow_up_mode": "banter",
                                        "memory_candidate": None,
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 25,
                        "prompt_cache_hit_tokens": 420,
                    },
                },
            )
        if turn_idx == 2:
            # Empty content under json_object triggers retry without response_format
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": ""}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 0},
                },
            )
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
                                    "bubble": "Line 14 awaits the coroutine.",
                                    "follow_up_mode": "tutor",
                                    "memory_candidate": {
                                        "category": "goals",
                                        "content": "Debugging async pipeline",
                                        "importance": 8,
                                    },
                                }
                            )
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 900,
                    "completion_tokens": 60,
                    "prompt_tokens_details": {"cached_tokens": 450},
                },
            },
        )

    brain = HybridBrain(
        {
            "api_key_env": "TEST_DF_PHASE4_DS_KEY",
            "deepseek_model": "deepseek-flash",
            "banter_temperature": 0.7,
        },
        transport=httpx.MockTransport(_handler),
    )
    try:
        # 1. Banter turn
        r1 = await brain.respond("hey", mode="banter")
        assert r1.provider == "deepseek"
        assert r1.mood == "side_eye"
        assert r1.bubble == "Back on docs already?"
        assert r1.cache_hit_tokens == 420
        assert r1.prompt_tokens == 500
        assert r1.completion_tokens == 25
        assert r1.used_vision is False

        url1, req1, auth1 = captured_requests[0]
        assert url1 == "https://api.deepseek.com/v1/chat/completions"
        assert auth1 == "Bearer sk-mock-deepseek"
        assert req1["reasoning_effort"] == "none"
        assert req1["temperature"] == pytest.approx(0.7)
        assert req1["response_format"] == {"type": "json_object"}
        assert req1["messages"][0]["content"] == STATIC_SYSTEM_PROMPT

        # 2. Tutor + Vision turn (hits empty json_mode on req2, retries without response_format on req3)
        r2 = await brain.respond("explain this traceback", mode="tutor", image_b64="ZmFrZWpwZWc=")
        assert r2.provider == "deepseek"
        assert r2.mood == "copilot"
        assert r2.used_vision is True
        assert r2.cache_hit_tokens == 450
        assert r2.memory_candidate == {
            "category": "goals",
            "content": "Debugging async pipeline",
            "importance": 8,
        }

        assert len(captured_requests) == 3
        _, req2, _ = captured_requests[1]
        _, req3, _ = captured_requests[2]
        assert req2["reasoning_effort"] == "high"
        assert "temperature" not in req2
        assert req2["response_format"] == {"type": "json_object"}
        assert req3["reasoning_effort"] == "high"
        assert "temperature" not in req3
        assert "response_format" not in req3
        assert req3["messages"][-1]["content"][1] == {
            "type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64,ZmFrZWpwZWc="},
        }
        assert brain.stats["cache_hit_tokens"] == 870
    finally:
        await brain.close()


# ---------------------------------------------------------------------------
# 4. Robust JSON Parsing & Snark-Lock Clamp
# ---------------------------------------------------------------------------


def test_parse_brain_response_formats_and_snark_lock_clamp() -> None:
    # Direct JSON
    d1 = parse_brain_response(
        '{"mood": "hype", "delay_seconds": 9.9, "bubble": "Shipped.", "follow_up_mode": "checkin", "memory_candidate": {"category": "habits", "content": "Ships late", "importance": 99}}'
    )
    assert d1["mood"] == "hype"
    assert d1["delay_seconds"] == 2.5
    assert d1["follow_up_mode"] == "checkin"
    assert d1["memory_candidate"] == {"category": "habits", "content": "Ships late", "importance": 10}

    # Fenced JSON
    d2 = parse_brain_response(
        '```json\n{"mood": "copilot", "delay_seconds": -1, "bubble": "Check line 9.", "follow_up_mode": "tutor"}\n```'
    )
    assert d2["mood"] == "copilot"
    assert d2["delay_seconds"] == 0.0
    assert d2["follow_up_mode"] in VALID_FOLLOW_UP_MODES

    # Balanced brace extraction with braces inside string
    d3 = parse_brain_response(
        'Here is the result: {"mood": "side_eye", "delay_seconds": 0.5, "bubble": "Fix {x} in dict.", "follow_up_mode": "invalid_mode"} trailing'
    )
    assert d3["mood"] == "side_eye"
    assert d3["bubble"] == "Fix {x} in dict."
    assert d3["follow_up_mode"] == "none"

    # Plain-text fallback
    d4 = parse_brain_response("Plain non-JSON answer.")
    assert d4["mood"] == "chill"
    assert d4["bubble"] == "Plain non-JSON answer."
    assert d4["memory_candidate"] is None

    # Snark-lock & frustration hard clamp even when LLM outputs side_eye/exasperated
    for raw_pose in ("side_eye", "exasperated", "hype"):
        clamped = parse_brain_response(
            json.dumps({"mood": raw_pose, "delay_seconds": 0.3, "bubble": "Steady."}),
            snark_locked=True,
        )
        assert clamped["mood"] == "grounded"

    frustrated = parse_brain_response(
        json.dumps({"mood": "exasperated", "delay_seconds": 0.3, "bubble": "Take a breath."}),
        frustration_active=True,
    )
    assert frustrated["mood"] == "grounded"

    plain_locked = parse_brain_response("Take one step.", snark_locked=True)
    assert plain_locked["mood"] == "grounded"

    with pytest.raises(ValueError):
        parse_brain_response("   ")


# ---------------------------------------------------------------------------
# 5. Ollama Fallback, Privacy Mode, & Double-Failure Local Fallback
# ---------------------------------------------------------------------------


async def test_ollama_fallback_privacy_mode_and_double_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_PHASE4_FB_KEY", "sk-fb-secret")
    ollama_bodies: list[dict[str, Any]] = []
    deepseek_hits = 0

    def _fallback_handler(request: httpx.Request) -> httpx.Response:
        nonlocal deepseek_hits
        if "deepseek" in str(request.url):
            deepseek_hits += 1
            return httpx.Response(503, text="upstream down")
        body = json.loads(request.content.decode("utf-8"))
        ollama_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": json.dumps(
                        {
                            "mood": "side_eye",
                            "delay_seconds": 0.2,
                            "bubble": "Local phi4-mini reporting.",
                            "follow_up_mode": "none",
                        }
                    )
                }
            },
        )

    brain = HybridBrain(
        {
            "api_key_env": "TEST_DF_PHASE4_FB_KEY",
            "ollama_keep_alive": "2m",
            "ollama_model": "phi4-mini",
        },
        transport=httpx.MockTransport(_fallback_handler),
    )
    try:
        # DeepSeek 503 -> Ollama fallback
        r1 = await brain.respond("status?")
        assert r1.provider == "ollama"
        assert r1.bubble == "Local phi4-mini reporting."
        assert deepseek_hits == 1
        assert ollama_bodies[-1]["keep_alive"] == "2m"
        assert ollama_bodies[-1]["format"] == "json"
        assert ollama_bodies[-1]["stream"] is False

        # privacy_mode=True -> 0 outbound DeepSeek calls
        brain.set_privacy_mode(True)
        r2 = await brain.respond("private note", image_b64="IMG_B64")
        assert r2.provider == "ollama"
        assert r2.used_vision is False  # ollama_supports_vision=False by default
        assert deepseek_hits == 1  # unchanged!
        assert "Screen capture omitted" in ollama_bodies[-1]["messages"][-1]["content"]
    finally:
        await brain.close()

    # Missing API key -> skips DeepSeek and goes to Ollama
    monkeypatch.delenv("TEST_DF_PHASE4_MISSING_KEY", raising=False)
    calls_no_key: list[str] = []

    def _no_key_handler(request: httpx.Request) -> httpx.Response:
        calls_no_key.append(str(request.url))
        return httpx.Response(
            200,
            json={"message": {"content": '{"mood": "chill", "delay_seconds": 0.1, "bubble": "No-key local."}'}},
        )

    brain_nokey = HybridBrain(
        {"api_key_env": "TEST_DF_PHASE4_MISSING_KEY"},
        transport=httpx.MockTransport(_no_key_handler),
    )
    try:
        r_nokey = await brain_nokey.respond("hi")
        assert r_nokey.provider == "ollama"
        assert all("deepseek" not in u for u in calls_no_key)
    finally:
        await brain_nokey.close()

    # Double failure -> local_fallback (grounded when snark-locked, chill otherwise)
    def _all_fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    brain_down = HybridBrain(
        {"api_key_env": "TEST_DF_PHASE4_FB_KEY"},
        transport=httpx.MockTransport(_all_fail_handler),
    )
    try:
        r_chill = await brain_down.respond("hi")
        assert r_chill.provider == "local_fallback"
        assert r_chill.mood == "chill"

        r_grounded = await brain_down.respond("hi", context=BrainContext(snark_locked=True))
        assert r_grounded.provider == "local_fallback"
        assert r_grounded.mood == "grounded"
    finally:
        await brain_down.close()


# ---------------------------------------------------------------------------
# 6. On-Demand Vision Encoding & Capture Guards
# ---------------------------------------------------------------------------


def test_vision_encoding_and_capture_on_demand(monkeypatch: pytest.MonkeyPatch) -> None:
    # Oversized noisy RGBA image -> RGB, resized <= 1280, compressed <= max_bytes
    rng = os.urandom(1600 * 900 * 4)
    big_img = Image.frombytes("RGBA", (1600, 900), rng)
    try:
        b64, w, h, byte_size = encode_pil_image_to_jpeg_b64(
            big_img, max_dimension=1280, quality=75, max_bytes=90_000
        )
        assert max(w, h) <= 1280
        assert min(w, h) >= 320
        assert byte_size <= 90_000
        decoded = base64.b64decode(b64)
        assert len(decoded) == byte_size
        with Image.open(io.BytesIO(decoded)) as check_img:
            assert check_img.format == "JPEG"
            assert check_img.mode == "RGB"
    finally:
        big_img.close()

    # capture_screen_on_demand with mocked grabber and win32 window rect
    class _TrackedImage:
        def __init__(self, inner: Image.Image) -> None:
            self._inner = inner
            self.closed = False

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def close(self) -> None:
            self.closed = True
            self._inner.close()

    created_imgs: list[_TrackedImage] = []
    grab_calls: list[dict[str, Any]] = []

    def _fake_grab(**kwargs: Any) -> Any:
        grab_calls.append(dict(kwargs))
        raw_img = Image.new("RGB", (800, 600), (40, 80, 120))
        tracked = _TrackedImage(raw_img)
        created_imgs.append(tracked)
        return tracked

    monkeypatch.setattr("core.vision.is_window_visible_uncloaked", lambda _hwnd: True)
    monkeypatch.setattr("core.vision.get_window_rect", lambda _hwnd: Rect(100, 100, 900, 700))

    cap_win = capture_screen_on_demand(
        target_hwnd=12345,
        target_title="slide.pptx - PowerPoint",
        grab_fn=_fake_grab,
    )
    assert isinstance(cap_win, CapturedImage)
    assert cap_win.capture_scope == "window"
    assert grab_calls[-1] == {"bbox": (100, 100, 900, 700), "all_screens": True}
    assert created_imgs[-1].closed is True

    # Companion window titles must fall back to full screen
    for comp_title in COMPANION_WINDOW_TITLES:
        cap_comp = capture_screen_on_demand(
            target_hwnd=12345,
            target_title=comp_title,
            grab_fn=_fake_grab,
        )
        assert cap_comp.capture_scope == "screen"
        assert grab_calls[-1] == {}
        assert created_imgs[-1].closed is True

    # Tiny window rect (< 32px) falls back to screen
    monkeypatch.setattr("core.vision.get_window_rect", lambda _hwnd: Rect(10, 10, 20, 20))
    cap_tiny = capture_screen_on_demand(
        target_hwnd=12345,
        target_title="Tiny",
        grab_fn=_fake_grab,
    )
    assert cap_tiny.capture_scope == "screen"


# ---------------------------------------------------------------------------
# 7. End-to-End Quick-Reply Loop (WS -> BrainChatRule -> Gate -> Memory)
# ---------------------------------------------------------------------------


async def test_end_to_end_quick_reply_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from websockets.asyncio.client import connect as async_connect

    monkeypatch.setenv("TEST_DF_PHASE4_E2E_KEY", "sk-e2e-secret")
    vision_calls: list[dict[str, Any]] = []

    def _fake_capture(**kwargs: Any) -> CapturedImage:
        vision_calls.append(dict(kwargs))
        return CapturedImage(
            b64_jpeg="U0xJREVfSkZJRg==",
            width=640,
            height=360,
            byte_size=128,
            target_title=str(kwargs.get("target_title", "")),
            capture_scope="window",
        )

    monkeypatch.setattr("plugins.rules.brain_chat.capture_screen_on_demand", _fake_capture)

    brain_requests: list[dict[str, Any]] = []

    def _mock_llm(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        brain_requests.append(body)
        last_msg = body["messages"][-1]["content"]
        last_text = last_msg[0]["text"] if isinstance(last_msg, list) else last_msg

        if "rough day" in last_text.lower():
            # Even if LLM stubbornly emits side_eye, snark-lock clamps to grounded + preserves text!
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "mood": "side_eye",
                                        "delay_seconds": 0.1,
                                        "bubble": "Got you. Zero snark—take one slow breath.",
                                        "follow_up_mode": "none",
                                        "memory_candidate": None,
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 20, "prompt_cache_hit_tokens": 150},
                },
            )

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
                                    "bubble": "This slide shows the async event loop queue.",
                                    "follow_up_mode": "tutor",
                                    "memory_candidate": {
                                        "category": "preferences",
                                        "content": "Prefers concise architecture diagrams",
                                        "importance": 6,
                                    },
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 400, "completion_tokens": 35, "prompt_cache_hit_tokens": 300},
            },
        )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    state.record_window_transition(hwnd=999, pid=4321, process="powerpnt.exe", title="Lecture4.pptx")
    dialogue = _make_dialogue(tmp_path)
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0},
    )
    memory = MemoryStore(
        db_path=tmp_path / "e2e.db",
        embedder=HashingEmbedder(dim=256),
        config={"max_vec_distance": 0.99},
    )
    memory.initialize()
    memory.add_memory(
        category="goals",
        content="Studying async event loop slides for lecture",
        provenance="user_explicit",
        importance=8,
    )

    brain = HybridBrain(
        {"api_key_env": "TEST_DF_PHASE4_E2E_KEY"},
        transport=httpx.MockTransport(_mock_llm),
    )

    stop_event = asyncio.Event()
    avatar_ws = AvatarWsReaction()
    brain_chat = BrainChatRule()
    recorder = MemoryRecorderRule()

    def _ctx(name: str) -> PluginContext:
        return PluginContext(
            bus=bus,
            config={"host": "127.0.0.1", "port": 0} if name == "avatar_ws" else {},
            global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 100}},
            stop_event=stop_event,
            logger=logging.getLogger(f"test.{name}"),
            state=state,
            gate=gate,
            dialogue=dialogue,
            memory=memory,
            brain=brain,
        )

    pose_events: list[Event] = []
    bubble_events: list[Event] = []
    bus.subscribe("avatar.pose.set", lambda ev: pose_events.append(ev))
    bus.subscribe("avatar.bubble.show", lambda ev: bubble_events.append(ev))

    await gate.start()
    await avatar_ws.start(_ctx("avatar_ws"))
    await brain_chat.start(_ctx("brain_chat"))
    await recorder.start(_ctx("memory_recorder"))

    unsub_bc = [
        bus.subscribe(topic, brain_chat.on_event, priority=Priority.HIGH)
        for topic in ("user.quick_reply", "brain.query", "state.privacy_mode.set")
    ]
    unsub_rec = [
        bus.subscribe(topic, recorder.on_event, priority=Priority.LOW)
        for topic in ("state.contract.set", "state.contract.cleared", "reaction.intent", "system.stopping")
    ]

    async def _recv_until(ws: Any, target_type: str, timeout: float = 3.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            rem = max(0.05, deadline - asyncio.get_running_loop().time())
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=rem))
            if msg.get("type") == target_type:
                return msg

    try:
        async with async_connect(f"ws://127.0.0.1:{avatar_ws.bound_port}", proxy=None) as ws:
            initial_sync = await _recv_until(ws, "sync")
            assert initial_sync["privacy_mode"] is False

            # A. "rough day" -> instant 0% snark + grounded preserved text
            await ws.send(encode_message(msg_quick_reply(text="rough day")))
            b1 = await _recv_until(ws, "show_bubble")
            assert state.snark_locked is True
            assert b1["pose"] == "grounded"
            assert b1["mood"] == "grounded"
            assert b1["text"] == "Got you. Zero snark—take one slow breath."

            # Unlock snark so next turns test non-locked poses
            await ws.send(encode_message(msg_quick_reply(text="snark on")))
            b_unlock = await _recv_until(ws, "show_bubble")
            assert state.snark_locked is False
            assert b_unlock["pose"] == "side_eye"

            # B. "focus: write auth tests" -> contract set
            await ws.send(encode_message(msg_quick_reply(text="focus: write auth tests")))
            b_focus = await _recv_until(ws, "show_bubble")
            assert state.active_contract is not None
            assert state.active_contract.goal == "write auth tests"
            assert "Locked in: write auth tests." in b_focus["text"]

            # C. "done" -> contract completed & logged to MemoryStore
            await ws.send(encode_message(msg_quick_reply(text="done")))
            b_done = await _recv_until(ws, "show_bubble")
            assert state.active_contract is None
            assert "Session wrapped: write auth tests." in b_done["text"]
            await asyncio.sleep(0.05)
            summary = await asyncio.to_thread(memory.get_rolling_summary, 7)
            assert summary.completed_sessions == 1

            # D. "explain this slide" with include_vision=True -> tutor + vision + memory retrieval
            pose_events.clear()
            await ws.send(encode_message(msg_quick_reply(text="explain this slide", include_vision=True)))
            b_tutor = await _recv_until(ws, "show_bubble")
            assert len(vision_calls) == 1
            assert vision_calls[0]["target_hwnd"] == 999
            assert any(ev.payload.get("pose") == "copilot" for ev in pose_events)
            assert b_tutor["pose"] == "copilot"
            assert "async event loop queue" in b_tutor["text"]

            # Verify on-demand memory & rolling summary were injected into LLM prompt
            tutor_req = brain_requests[-1]
            assert tutor_req["reasoning_effort"] == "high"
            assert "temperature" not in tutor_req
            tutor_user_text = tutor_req["messages"][-1]["content"][0]["text"]
            assert "1 completed" in tutor_user_text
            assert "Studying async event loop slides" in tutor_user_text

            # Verify assistant_inferred memory candidate persisted
            await asyncio.sleep(0.05)
            recent_mems = await asyncio.to_thread(memory.list_memories, limit=10)
            assert any(
                m.provenance == "assistant_inferred" and "concise architecture diagrams" in m.content
                for m in recent_mems
            )

        # E. Fullscreen entered mid-flight drops bubble
        gate_started = asyncio.Event()

        async def _slow_respond(*args: Any, **kwargs: Any) -> Any:
            gate_started.set()
            await asyncio.sleep(0.15)
            return await HybridBrain.respond(brain, *args, **kwargs)

        monkeypatch.setattr(brain, "respond", _slow_respond)
        bubble_count_before = len(bubble_events)
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "still there?", "include_vision": False},
                source="test",
                priority=Priority.HIGH,
            )
        )
        await asyncio.wait_for(gate_started.wait(), timeout=2.0)
        await bus.publish(Event(topic="sense.fullscreen.entered", priority=Priority.CRITICAL))
        await asyncio.sleep(0.25)
        await bus.drain()
        assert state.fullscreen_active is True
        assert len(bubble_events) == bubble_count_before

        # F. Privacy toggle via WS syncs state & brain
        await bus.publish(Event(topic="sense.fullscreen.exited", priority=Priority.HIGH))
        async with async_connect(f"ws://127.0.0.1:{avatar_ws.bound_port}", proxy=None) as ws2:
            await _recv_until(ws2, "sync")
            await ws2.send(encode_message(msg_toggle_privacy_mode(enabled=True)))
            sync2 = await _recv_until(ws2, "sync")
            assert sync2["privacy_mode"] is True
            assert state.privacy_mode is True
            assert brain.privacy_mode is True
    finally:
        for u in unsub_bc + unsub_rec:
            u()
        await recorder.stop()
        await brain_chat.stop()
        await avatar_ws.stop()
        await gate.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 8. UI QuickReplyBar, Win32 Hotkey, NOACTIVATE, & Overlay Isolation
# ---------------------------------------------------------------------------


def test_quick_reply_ui_hotkey_noactivate_and_isolation(tmp_path: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from ui.overlay import AvatarOverlay, SpeechBubbleWindow, WsClientWorker, parse_win32_hotkey
    from ui.quick_reply import QuickReplyBar, clamp_quick_reply_position

    # 1. Pure clamping helper
    x, y = clamp_quick_reply_position((1800, 950, 128, 128), (0, 0, 1920, 1040), (310, 44))
    assert 6 <= x <= 1920 - 310 - 6
    assert 6 <= y <= 1040 - 44 - 6
    x_top, y_top = clamp_quick_reply_position((10, 10, 128, 128), (0, 0, 1920, 1040), (310, 44))
    assert x_top == 6
    assert y_top == 6

    # 2. Hotkey parser
    assert parse_win32_hotkey("ctrl+alt+space") == (0x4000 | 0x0002 | 0x0001, 0x20)
    assert parse_win32_hotkey("alt+shift+k") == (0x4000 | 0x0001 | 0x0004, ord("K"))
    assert parse_win32_hotkey("ctrl+shift+f1") == (0x4000 | 0x0002 | 0x0004, 0x70)
    assert parse_win32_hotkey("none") is None
    assert parse_win32_hotkey("space") is None  # missing modifier
    assert parse_win32_hotkey("ctrl+badkey") is None

    # 3. QuickReplyBar Enter / Escape / Screen-toggle behavior
    _get_qapp()
    bar = QuickReplyBar(width=310)
    submitted_items: list[tuple[str, bool]] = []
    dismissed_count = 0
    bar.submitted.connect(lambda txt, vis: submitted_items.append((txt, vis)))

    def _on_dismiss() -> None:
        nonlocal dismissed_count
        dismissed_count += 1

    bar.dismissed.connect(_on_dismiss)

    try:
        assert not bool(bar.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        assert bar.windowTitle() == QUICK_REPLY_WINDOW_TITLE

        bar.show_anchored((1700, 900, 128, 128), (0, 0, 1920, 1040), privacy_mode=True, snark_locked=False)
        assert bar.isVisible()
        assert not bar._vision_btn.isChecked()
        assert "Local Ollama only" in bar._input.placeholderText()

        bar._vision_btn.setChecked(True)
        bar._input.setText("explain this slide")
        QTest.keyClick(bar._input, Qt.Key.Key_Return)
        assert submitted_items == [("explain this slide", True)]
        assert not bar.isVisible()
        assert not bar._vision_btn.isChecked()

        # Escape dismisses
        bar.show_anchored((1700, 900, 128, 128), (0, 0, 1920, 1040), snark_locked=True)
        QTest.keyClick(bar._input, Qt.Key.Key_Escape)
        assert dismissed_count >= 1
        assert not bar.isVisible()
    finally:
        bar.close()

    # 4. AvatarOverlay lazy instantiation & permanent WS_EX_NOACTIVATE
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text("[overlay]\n", encoding="utf-8")
    worker = WsClientWorker(ws_url="ws://127.0.0.1:0")
    overlay = AvatarOverlay(ws_worker=worker, config_path=cfg_file)
    bubble = SpeechBubbleWindow()
    try:
        assert overlay._quick_reply is None  # lazy instantiation on init!
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        assert bool(bubble.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        assert overlay.windowTitle() == OVERLAY_WINDOW_TITLE

        overlay.show()
        bubble.show_message(
            text="Hi",
            mood="chill",
            duration_ms=2000,
            avatar_rect=(1700, 900, 128, 128),
            avail_rect=(0, 0, 1920, 1040),
        )
        if sys.platform == "win32":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            _WS_EX_NOACTIVATE = 0x08000000
            ov_style = user32.GetWindowLongPtrW(ctypes.c_void_p(int(overlay.winId())), -20)
            bb_style = user32.GetWindowLongPtrW(ctypes.c_void_p(int(bubble.winId())), -20)
            assert ov_style & _WS_EX_NOACTIVATE
            assert bb_style & _WS_EX_NOACTIVATE

        overlay.open_quick_reply()
        assert overlay._quick_reply is not None
        assert overlay._quick_reply.isVisible()
        overlay.apply_visibility(visible=False, suspend_render=True)
        assert not overlay._quick_reply.isVisible()
    finally:
        if overlay._quick_reply is not None:
            overlay._quick_reply.close()
        bubble.close()
        overlay._tray.hide()
        overlay.close()

    # 5. AST + fresh-subprocess sys.modules isolation check for ui/overlay.py
    forbidden = {
        "httpx",
        "httpx2",
        "openai",
        "PIL",
        "sqlite3",
        "core.brain",
        "core.vision",
        "ui.quick_reply",
        "ui.memory_viewer",
    }
    overlay_src = (PROJECT_ROOT / "ui" / "overlay.py").read_text(encoding="utf-8")
    tree = ast.parse(overlay_src)
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_imports.add(alias.name)
                top_level_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module)
            top_level_imports.add(node.module.split(".")[0])
    assert not (top_level_imports & forbidden), f"Forbidden top-level imports: {top_level_imports & forbidden}"

    probe_code = (
        "import json, sys, tempfile\n"
        "from pathlib import Path\n"
        "from PySide6.QtWidgets import QApplication\n"
        "import ui.overlay as ov\n"
        "app = QApplication([])\n"
        "w = ov.WsClientWorker('ws://127.0.0.1:0')\n"
        "cfg = Path(tempfile.gettempdir()) / 'df_iso_probe.toml'\n"
        "cfg.write_text('[overlay]\\n', encoding='utf-8')\n"
        "o = ov.AvatarOverlay(ws_worker=w, config_path=cfg)\n"
        "forbidden = {'httpx','httpx2','openai','PIL','sqlite3','core.brain','core.vision','ui.quick_reply','ui.memory_viewer'}\n"
        "loaded = sorted(m for m in sys.modules if m in forbidden or m.split('.')[0] in {'httpx','httpx2','openai','PIL','sqlite3'})\n"
        "o._tray.hide(); o.close()\n"
        "print(json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
        check=True,
    )
    assert proc.stdout.strip() == "[]", f"Forbidden sys.modules loaded by ui/overlay.py: {proc.stdout}"
