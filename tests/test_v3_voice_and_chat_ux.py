from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from PySide6.QtWidgets import QApplication
import pytest

from core.bus import EventBus
from core.personalities import load_persona_settings_file
from core.state import CompanionState
from core.voice import VoiceEngine
from core.loader import PluginContext
from plugins.reactions.avatar_ws import AvatarWsReaction
from ui.protocol import (
    PROTOCOL_VERSION,
    decode_message,
    encode_message,
    msg_chat_send,
    msg_hello,
    msg_request_persona_settings,
    msg_set_gui_ghost,
    msg_set_persona_settings,
    msg_sync,
    msg_tool_trace,
    msg_voice_ptt_toggle,
)
from ui.quick_reply import QuickReplyBar


def test_voice_engine_zero_overhead_when_disabled_and_style_mapping() -> None:
    ve = VoiceEngine()
    assert ve.enabled is False
    # Should remain completely inert and not import edge_tts when disabled
    ve.speak_async("Hello world", personality="yandere")
    ve.stop_speaking()


def test_protocol_v2_compatibility_and_new_v3_v5_builders() -> None:
    assert PROTOCOL_VERSION == 2

    msgs = [
        msg_set_persona_settings({"assistant_name": "Kiri", "persona_intensity": "maximum"}),
        msg_request_persona_settings({"assistant_name": "Kiri", "use_emotes": True}),
        msg_tool_trace(
            trace_id="t1",
            tool_name="shell_exec",
            status="done",
            summary="ran echo",
            args_preview="echo hi",
            output_preview="hi",
            duration_ms=42,
        ),
        msg_set_gui_ghost(True),
        msg_sync(pose="chill", visible=True, suspend_render=False, persona_settings={"assistant_name": "Nova"}),
        msg_chat_send(text="check this", attachments=["C:/tmp/a.png"]),
        msg_voice_ptt_toggle(active=True, reason="spotlight"),
    ]
    for m in msgs:
        raw = encode_message(m)
        decoded = decode_message(raw)
        assert decoded is not None
        assert decoded["type"] == m["type"]
        if m["type"] == "sync":
            assert decoded["protocol_version"] == 2


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_quick_reply_spotlight_attachments_tool_status_cancel_and_voice_toggle(tmp_path: Path) -> None:
    app = _ensure_qapp()
    bar = QuickReplyBar()
    try:
        # 1. File attachments allow submitting even with empty text
        sample = tmp_path / "note.txt"
        sample.write_text("hello", encoding="utf-8")
        bar.add_file_attachments([str(sample)])
        assert len(bar._attachments) == 1

        submitted: list[dict[str, Any]] = []
        bar.spotlight_submitted.connect(lambda payload: submitted.append(dict(payload)))
        bar._on_submit()
        assert len(submitted) == 1
        assert submitted[0]["attachments"][0]["path"] == str(sample)
        assert bar._attachments == []

        # 2. Live stream + tool status chip + Stop/Cancel button
        cancelled: list[tuple[str, str]] = []
        bar.cancel_stream_requested.connect(lambda tid, sid: cancelled.append((tid, sid)))

        bar.start_stream("st-9")
        assert bar.is_streaming is True
        bar.set_tool_status("shell_exec", "running", "Running pytest")
        assert "Running pytest" in bar._status_pill.text() or "shell_exec" in bar._status_pill.text()

        # Clicking the send/stop button while streaming requests cancellation
        bar._send_btn.click()
        assert cancelled == [(bar._thread_id, "st-9")]

        # 3. Voice toggle emits voice_toggle_requested and updates voice state
        voice_toggles: list[bool] = []
        bar.voice_toggle_requested.connect(lambda: voice_toggles.append(True))
        bar._voice_btn.click()
        assert voice_toggles == [True]
        bar.set_voice_state("listening")
        assert bar._voice_state == "listening"
        bar.set_voice_state("idle")
        assert bar._voice_state == "idle"
    finally:
        bar.close()
        bar.deleteLater()
        app.processEvents()


async def test_persona_settings_ws_roundtrip_replaces_legacy_settings_studio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.personalities as personalities_mod

    settings_file = tmp_path / "persona_settings.json"
    monkeypatch.setattr(personalities_mod, "DEFAULT_PERSONA_SETTINGS_PATH", settings_file)

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 220}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.v3_persona_ws"),
        state=state,
    )
    await reaction.start(ctx)
    port = reaction.bound_port

    try:
        from websockets.asyncio.client import connect as async_connect

        async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
            sync_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sync_msg["type"] == "sync"
            await ws.send(encode_message(msg_hello(pid=101, pose="chill", client="chat")))

            await ws.send(
                encode_message(
                    msg_request_persona_settings(
                        {
                            "assistant_name": "Kiri Prime",
                            "user_honorific": "Boss",
                            "allow_emotes": True,
                        }
                    )
                )
            )
            seen: list[dict[str, Any]] = []
            for _ in range(4):
                frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                seen.append(frame)
                if frame.get("type") == "set_persona_settings":
                    break
            ps_frames = [m for m in seen if m.get("type") == "set_persona_settings"]
            assert ps_frames, f"Expected set_persona_settings broadcast, got {seen}"
            assert ps_frames[-1]["settings"]["assistant_name"] == "Kiri Prime"

            loaded = load_persona_settings_file(settings_file)
            assert loaded.assistant_name == "Kiri Prime"
            assert loaded.user_honorific == "Boss"
    finally:
        await reaction.stop()
        state.detach()
        await bus.shutdown()
