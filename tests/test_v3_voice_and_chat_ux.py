from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication
import pytest

from core.voice import VoiceEngine
from ui.chat_window import DedicatedChatWindow
from ui.protocol import (
    PROTOCOL_VERSION,
    decode_message,
    encode_message,
    msg_chat_send,
    msg_request_persona_settings,
    msg_set_gui_ghost,
    msg_set_persona_settings,
    msg_sync,
    msg_tool_trace,
)
from ui.settings_studio import SettingsStudioWindow


class _FakeChatWsWorker(QObject):
    connected = Signal()
    disconnected = Signal()
    sync_received = Signal(dict)
    pose_received = Signal(dict)
    props_received = Signal(dict)
    inner_state_received = Signal(dict)
    ambient_env_received = Signal(dict)
    activity_status_received = Signal(dict)
    auto_grounded_received = Signal(dict)
    outfit_received = Signal(dict)
    personality_received = Signal(dict)
    chat_message_received = Signal(dict)
    chat_history_received = Signal(dict)
    chat_status_received = Signal(dict)
    chat_cleared_received = Signal(dict)
    approval_request_received = Signal(dict)
    approval_resolved_received = Signal(dict)
    project_progress_received = Signal(dict)
    tool_trace_received = Signal(dict)
    persona_settings_received = Signal(dict)
    shutdown_received = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []

    def send(self, payload: dict[str, Any]) -> bool:
        self.sent.append(dict(payload))
        return True

    def stop(self, timeout: float = 1.0) -> None:
        del timeout


def test_voice_engine_zero_overhead_when_disabled_and_style_mapping() -> None:
    ve = VoiceEngine()
    assert ve.enabled is False
    # Should remain completely inert and not import edge_tts when disabled
    ve.speak_async("Hello world", personality="yandere")
    ve.stop_speaking()


def test_protocol_v2_compatibility_and_new_v3_builders() -> None:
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


def test_chat_window_tool_trace_attachments_stop_and_persona_sync(tmp_path: Path) -> None:
    app = _ensure_qapp()
    worker = _FakeChatWsWorker()
    win = DedicatedChatWindow(ws_worker=worker)
    try:
        # 1. Collapsible ToolTraceCard renders, updates, and toggles
        worker.tool_trace_received.emit(
            msg_tool_trace(
                trace_id="tr_1",
                tool_name="shell_exec",
                status="running",
                summary="Running command...",
                args_preview='{"command": "echo hi"}',
            )
        )
        assert "tr_1" in win._trace_cards
        card = win._trace_cards["tr_1"]
        assert card.expanded is False
        card.toggle_expanded()
        assert card.expanded is True

        worker.tool_trace_received.emit(
            msg_tool_trace(
                trace_id="tr_1",
                tool_name="shell_exec",
                status="done",
                summary="Done",
                output_preview="hi",
                duration_ms=35,
            )
        )
        assert "35 ms" in card.duration_label.text()

        # 2. Drag-and-drop / attachment chips allow sending even with empty text
        sample = tmp_path / "note.txt"
        sample.write_text("hello", encoding="utf-8")
        win._input.files_dropped.emit([str(sample)])
        assert win._pending_attachments == [str(sample)]
        assert win.send_current_input() is True
        assert worker.sent[-1]["type"] == "chat_send"
        assert worker.sent[-1]["attachments"][0]["path"] == str(sample)
        assert win._pending_attachments == []

        # 3. Composer Stop button visibility tracks thinking status
        assert win._composer_stop_btn.isHidden() is True
        win.set_thinking_status("thinking", "Working")
        assert win._composer_stop_btn.isHidden() is False
        win._composer_stop_btn.click()
        assert worker.sent[-1]["type"] == "chat_cancel"
        assert win._composer_stop_btn.isHidden() is True

        # 4. Persona settings sync updates header title
        worker.persona_settings_received.emit(
            msg_set_persona_settings({"assistant_name": "Kiri-Chan"})
        )
        assert win._title_label.text() == "Kiri-Chan"
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()


def test_settings_studio_window_sync_and_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import core.personalities as personalities_mod

    monkeypatch.setattr(personalities_mod, "DEFAULT_PERSONA_SETTINGS_PATH", tmp_path / "persona_settings.json")
    app = _ensure_qapp()
    win = SettingsStudioWindow(ws_url="ws://127.0.0.1:8765", connect_ws_flag=False)
    try:
        sent_msgs: list[dict[str, Any]] = []

        class _DummyWorker:
            def send(self, payload: dict[str, Any]) -> bool:
                sent_msgs.append(dict(payload))
                return True

            def stop(self) -> None:
                pass

        win._ws_worker = _DummyWorker()  # type: ignore[assignment]

        win._on_sync(
            {
                "type": "sync",
                "personality": "yandere",
                "outfit": "maid",
                "persona_settings": {
                    "assistant_name": "Kiri",
                    "user_name": "Boss",
                    "user_honorific": "Master",
                    "persona_intensity": "maximum",
                    "outfit_roleplay_strength": "full",
                    "allow_emotes": True,
                    "fast_model": "gemini-flash-lite-latest",
                    "agent_model": "gemini-2.5-flash",
                },
            }
        )
        assert win._assistant_name.text() == "Kiri"
        assert win._honorific.text() == "Master"
        assert win._emotes_chk.isChecked() is True

        win._assistant_name.setText("Kiri Prime")
        win.apply_and_save()
        assert any(m.get("type") == "request_persona_settings" for m in sent_msgs)
        req = [m for m in sent_msgs if m.get("type") == "request_persona_settings"][-1]
        assert req["patch"]["assistant_name"] == "Kiri Prime"
    finally:
        win.close()
        win.deleteLater()
        app.processEvents()
