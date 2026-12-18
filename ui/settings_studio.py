from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.personalities import (
    OUTFIT_PROFILES,
    PersonaSettings,
    load_persona_settings_file,
    save_persona_settings_file,
)
from ui.protocol import (
    DEFAULT_OUTFIT,
    DEFAULT_PERSONALITY,
    PERSONALITY_LABELS,
    SETTINGS_STUDIO_WINDOW_TITLE,
    VALID_PERSONALITIES,
    VALID_POSES,
    decode_message,
    encode_message,
    msg_hello,
    msg_request_outfit,
    msg_request_persona_settings,
    msg_request_personality,
)
from ui.ws_lite import LiteWebSocketClient, WsClosed

_DARK_QSS = """
QMainWindow, QWidget { background: #141418; color: #eceaf2; font-family: "Segoe UI", sans-serif; font-size: 13px; }
QTabWidget::pane { border: 1px solid #2b2b36; border-radius: 6px; background: #1a1a22; padding: 6px; }
QTabBar::tab { background: #1c1c26; color: #a7a3b8; padding: 8px 16px; border-top-left-radius: 6px; border-top-right-radius: 6px; margin-right: 4px; }
QTabBar::tab:selected { background: #2a2638; color: #ffffff; font-weight: 600; }
QGroupBox { border: 1px solid #2f2f3d; border-radius: 6px; margin-top: 10px; padding-top: 10px; font-weight: 600; color: #d7cef8; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
QLineEdit, QComboBox, QPlainTextEdit, QDoubleSpinBox { background: #121218; color: #f1eff7; border: 1px solid #353547; border-radius: 5px; padding: 5px 8px; }
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus { border-color: #8c7ae6; }
QPushButton { background: #292938; color: #f0eef7; border: 1px solid #3e3e52; border-radius: 6px; padding: 6px 14px; font-weight: 600; }
QPushButton:hover { background: #36364a; }
QPushButton#PrimaryBtn { background: #7458e8; border-color: #8b72f5; color: #ffffff; }
QPushButton#PrimaryBtn:hover { background: #8267f2; }
QPushButton#DangerBtn { background: #4a232b; border-color: #7c3543; color: #ffd4dc; }
"""


class StudioWsWorker(QObject):
    connected = Signal()
    disconnected = Signal()
    sync_received = Signal(dict)
    persona_settings_received = Signal(dict)
    shutdown_received = Signal()

    def __init__(self, ws_url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ws_url = ws_url
        self._stop = threading.Event()
        self._ws_lock = threading.Lock()
        self._ws: LiteWebSocketClient | None = None
        self._outbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="studio-ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._ws_lock:
            ws = self._ws
            self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def send(self, payload: dict[str, Any]) -> bool:
        encoded = encode_message(payload)
        with self._ws_lock:
            ws = self._ws
            if ws is not None:
                try:
                    ws.send_text(encoded)
                    return True
                except Exception:
                    return False
        self._outbox.put(payload)
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            was_connected = False
            try:
                with LiteWebSocketClient(self._ws_url, open_timeout=4.0) as ws:
                    was_connected = True
                    with self._ws_lock:
                        self._ws = ws
                    self.connected.emit()
                    ws.send_text(encode_message(msg_hello(pid=os.getpid(), pose="chill", client="settings")))
                    while not self._outbox.empty():
                        try:
                            out_msg = self._outbox.get_nowait()
                            ws.send_text(encode_message(out_msg))
                        except queue.Empty:
                            break
                    while not self._stop.is_set():
                        raw = ws.recv_text()
                        msg = decode_message(raw)
                        if msg is None:
                            continue
                        mtype = msg.get("type")
                        if mtype == "sync":
                            self.sync_received.emit(msg)
                        elif mtype == "set_persona_settings":
                            self.persona_settings_received.emit(msg)
                        elif mtype == "shutdown":
                            self.shutdown_received.emit()
                            self._stop.set()
                            return
            except (OSError, WsClosed):
                pass
            except Exception:
                pass
            finally:
                with self._ws_lock:
                    self._ws = None
                if was_connected:
                    self.disconnected.emit()
            if self._stop.wait(1.2):
                break


class SettingsStudioWindow(QMainWindow):
    """Tabbed PySide6 Persona & Agent Settings Studio synced live over WebSocket."""

    def __init__(self, *, ws_url: str = "ws://127.0.0.1:8765", connect_ws_flag: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(SETTINGS_STUDIO_WINDOW_TITLE)
        self.resize(640, 620)
        self.setStyleSheet(_DARK_QSS)

        self._ws_url = ws_url
        self._settings = load_persona_settings_file()
        self._personality = DEFAULT_PERSONALITY
        self._outfit = DEFAULT_OUTFIT
        self._ws_worker: StudioWsWorker | None = None

        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("Persona & Agent Settings Studio")
        title.setStyleSheet("font-size: 16px; font-weight: 700; color: #ffffff;")
        self._conn_lbl = QLabel("Offline (local file)")
        self._conn_lbl.setStyleSheet("color: #9e9bb0; font-size: 12px;")
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(self._conn_lbl)
        root.addLayout(header)

        self._tabs = QTabWidget(central)
        root.addWidget(self._tabs, 1)

        self._build_persona_tab()
        self._build_outfit_tab()
        self._build_brain_voice_tab()

        footer = QHBoxLayout()
        self._status_lbl = QLabel("")
        self._status_lbl.setStyleSheet("color: #8ee0a8; font-size: 12px;")
        self._apply_btn = QPushButton("Apply && Save")
        self._apply_btn.setObjectName("PrimaryBtn")
        self._apply_btn.clicked.connect(self.apply_and_save)
        self._close_btn = QPushButton("Close")
        self._close_btn.clicked.connect(self.close)
        footer.addWidget(self._status_lbl, 1)
        footer.addWidget(self._apply_btn)
        footer.addWidget(self._close_btn)
        root.addLayout(footer)

        self.load_from_settings(self._settings, personality=self._personality, outfit=self._outfit)

        if connect_ws_flag:
            self._ws_worker = StudioWsWorker(ws_url, parent=self)
            self._ws_worker.connected.connect(lambda: self._conn_lbl.setText("Connected (live sync)"))
            self._ws_worker.disconnected.connect(lambda: self._conn_lbl.setText("Reconnecting..."))
            self._ws_worker.sync_received.connect(self._on_sync)
            self._ws_worker.persona_settings_received.connect(self._on_persona_settings_msg)
            self._ws_worker.shutdown_received.connect(self.close)
            self._ws_worker.start()

    def _build_persona_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(10)

        id_box = QGroupBox("Identity & Dynamic")
        form = QFormLayout(id_box)
        self._assistant_name = QLineEdit()
        self._user_name = QLineEdit()
        self._user_name.setPlaceholderText("Optional (e.g. Alex)")
        self._honorific = QLineEdit()
        self._honorific.setPlaceholderText("auto (from outfit/persona) or Master / Boss / Senpai / Darling...")
        self._dynamic = QComboBox()
        self._dynamic.setEditable(True)
        self._dynamic.addItems(["auto", "Personal Assistant", "Devoted Maid", "Classmate / Kouhai", "Partner", "Rival / Villainess", "Roommate"])
        form.addRow("Assistant Name:", self._assistant_name)
        form.addRow("Your Name:", self._user_name)
        form.addRow("Calls You (Honorific):", self._honorific)
        form.addRow("Relationship Dynamic:", self._dynamic)
        layout.addWidget(id_box)

        p_box = QGroupBox("Personality & Expressiveness")
        p_form = QFormLayout(p_box)
        self._personality_combo = QComboBox()
        self._intensity_combo = QComboBox()
        self._intensity_combo.addItems(["subtle", "standard", "full", "maximum"])
        self._length_combo = QComboBox()
        self._length_combo.addItems(["concise", "natural", "detailed"])
        self._emotes_chk = QCheckBox("Enable *roleplay action emotes* (*smirks*, *leans in*, etc.)")
        self._custom_instr = QPlainTextEdit()
        self._custom_instr.setPlaceholderText("Custom instructions always obeyed by her persona...")
        self._custom_instr.setMaximumHeight(82)
        p_form.addRow("Active Personality:", self._personality_combo)
        p_form.addRow("Persona Intensity:", self._intensity_combo)
        p_form.addRow("Response Length:", self._length_combo)
        p_form.addRow("", self._emotes_chk)
        p_form.addRow("Custom Directives:", self._custom_instr)
        layout.addWidget(p_box)

        c_box = QGroupBox("Create / Edit Custom Personality")
        c_form = QFormLayout(c_box)
        self._custom_slug = QLineEdit()
        self._custom_slug.setPlaceholderText("slug (e.g. goth_gf, strict_coach)")
        self._custom_label = QLineEdit()
        self._custom_label.setPlaceholderText("Display label")
        self._custom_pose = QComboBox()
        self._custom_pose.addItems(list(VALID_POSES))
        self._custom_temp = QDoubleSpinBox()
        self._custom_temp.setRange(-0.4, 0.4)
        self._custom_temp.setSingleStep(0.05)
        self._custom_directive = QPlainTextEdit()
        self._custom_directive.setPlaceholderText("Describe voice, attitude, speech cadence...")
        self._custom_directive.setMaximumHeight(64)
        c_btns = QHBoxLayout()
        save_c_btn = QPushButton("Save Custom Preset")
        save_c_btn.clicked.connect(self._on_save_custom_personality)
        del_c_btn = QPushButton("Delete Custom")
        del_c_btn.setObjectName("DangerBtn")
        del_c_btn.clicked.connect(self._on_delete_custom_personality)
        c_btns.addWidget(save_c_btn)
        c_btns.addWidget(del_c_btn)
        c_btns.addStretch(1)
        c_form.addRow("Preset ID:", self._custom_slug)
        c_form.addRow("Label:", self._custom_label)
        c_form.addRow("Default Pose:", self._custom_pose)
        c_form.addRow("Temp Delta:", self._custom_temp)
        c_form.addRow("Voice Directive:", self._custom_directive)
        c_form.addRow("", c_btns)
        layout.addWidget(c_box)

        self._tabs.addTab(tab, "Identity && Persona")

    def _build_outfit_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        o_box = QGroupBox("Outfit Roleplay & Ambient Chatter")
        form = QFormLayout(o_box)
        self._outfit_combo = QComboBox()
        for oid, prof in OUTFIT_PROFILES.items():
            self._outfit_combo.addItem(prof.label, oid)
        self._outfit_strength = QComboBox()
        self._outfit_strength.addItems(["off", "subtle", "full"])
        pro_row = QHBoxLayout()
        self._proact_slider = QSlider(Qt.Orientation.Horizontal)
        self._proact_slider.setRange(0, 100)
        self._proact_lbl = QLabel("70%")
        self._proact_slider.valueChanged.connect(lambda v: self._proact_lbl.setText(f"{v}%"))
        pro_row.addWidget(self._proact_slider, 1)
        pro_row.addWidget(self._proact_lbl)
        form.addRow("Active Outfit:", self._outfit_combo)
        form.addRow("Outfit Roleplay Strength:", self._outfit_strength)
        form.addRow("Proactive Chatter:", pro_row)
        layout.addWidget(o_box)
        layout.addStretch(1)
        self._tabs.addTab(tab, "Outfit && Behavior")

    def _build_brain_voice_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        m_box = QGroupBox("Tiered Brain Model Routing")
        m_form = QFormLayout(m_box)
        self._fast_model = QComboBox()
        self._fast_model.setEditable(True)
        self._fast_model.addItems(["", "gemini-flash-lite-latest", "gemini-4-helium", "deepseek-chat"])
        self._agent_model = QComboBox()
        self._agent_model.setEditable(True)
        self._agent_model.addItems(
            [
                "",
                "gemini-4-helium",
                "gemini-4-neon",
                "gemini-4-carbon",
                "gemini-flash-lite-latest",
                "deepseek-chat",
                "deepseek-reasoner",
            ]
        )
        m_form.addRow("Fast Model (ambient quips):", self._fast_model)
        m_form.addRow("Agent Model (chat/tools/GUI):", self._agent_model)
        layout.addWidget(m_box)

        v_box = QGroupBox("Optional Voice Mode (0 extra RAM when off)")
        v_form = QFormLayout(v_box)
        self._voice_chk = QCheckBox("Enable persona-matched TTS & Push-to-Talk microphone")
        self._voice_hotkey = QLineEdit("ctrl+alt+v")
        self._voice_rate = QSlider(Qt.Orientation.Horizontal)
        self._voice_rate.setRange(-50, 50)
        self._voice_pitch = QSlider(Qt.Orientation.Horizontal)
        self._voice_pitch.setRange(-20, 20)
        test_btn = QPushButton("Test Voice")
        test_btn.clicked.connect(self._on_test_voice)
        v_form.addRow("", self._voice_chk)
        v_form.addRow("Push-to-Talk Hotkey:", self._voice_hotkey)
        v_form.addRow("Speech Rate Delta:", self._voice_rate)
        v_form.addRow("Voice Pitch Delta:", self._voice_pitch)
        v_form.addRow("", test_btn)
        layout.addWidget(v_box)
        layout.addStretch(1)
        self._tabs.addTab(tab, "Brain && Voice")

    def _repopulate_personality_combo(self, selected: str) -> None:
        self._personality_combo.clear()
        for pid in VALID_PERSONALITIES:
            self._personality_combo.addItem(PERSONALITY_LABELS.get(pid, pid.title()), pid)
        for cid, cinfo in sorted(self._settings.custom_personalities.items()):
            lbl = str(cinfo.get("label") or cid.title())
            self._personality_combo.addItem(f"{lbl} (Custom)", cid)
        idx = self._personality_combo.findData(selected)
        if idx >= 0:
            self._personality_combo.setCurrentIndex(idx)

    def load_from_settings(self, settings: PersonaSettings, *, personality: str | None = None, outfit: str | None = None) -> None:
        self._settings = settings
        if personality:
            self._personality = str(personality).strip().lower()
        if outfit:
            self._outfit = str(outfit).strip().lower()
        self._assistant_name.setText(settings.assistant_name)
        self._user_name.setText(settings.user_name)
        self._honorific.setText(settings.user_honorific)
        self._dynamic.setCurrentText(settings.relationship_dynamic)
        self._repopulate_personality_combo(self._personality)
        self._intensity_combo.setCurrentText(settings.persona_intensity)
        self._length_combo.setCurrentText(settings.response_length)
        self._emotes_chk.setChecked(bool(settings.allow_emotes))
        self._custom_instr.setPlainText(settings.custom_instructions)
        oidx = self._outfit_combo.findData(self._outfit)
        if oidx >= 0:
            self._outfit_combo.setCurrentIndex(oidx)
        self._outfit_strength.setCurrentText(settings.outfit_roleplay_strength)
        self._proact_slider.setValue(int(round(settings.proactivity_level * 100)))
        self._fast_model.setCurrentText(settings.fast_model)
        self._agent_model.setCurrentText(settings.agent_model)
        self._voice_chk.setChecked(bool(settings.voice_enabled))
        self._voice_hotkey.setText(settings.voice_hotkey)
        self._voice_rate.setValue(int(settings.voice_rate))
        self._voice_pitch.setValue(int(settings.voice_pitch))

    def collect_patch(self) -> tuple[dict[str, Any], str, str]:
        patch = {
            "assistant_name": self._assistant_name.text().strip() or "Kiri",
            "user_name": self._user_name.text().strip(),
            "user_honorific": self._honorific.text().strip() or "auto",
            "relationship_dynamic": self._dynamic.currentText().strip() or "auto",
            "persona_intensity": self._intensity_combo.currentText().strip() or "full",
            "outfit_roleplay_strength": self._outfit_strength.currentText().strip() or "full",
            "allow_emotes": bool(self._emotes_chk.isChecked()),
            "response_length": self._length_combo.currentText().strip() or "natural",
            "proactivity_level": round(self._proact_slider.value() / 100.0, 2),
            "custom_instructions": self._custom_instr.toPlainText().strip(),
            "custom_personalities": dict(self._settings.custom_personalities),
            "fast_model": self._fast_model.currentText().strip(),
            "agent_model": self._agent_model.currentText().strip(),
            "voice_enabled": bool(self._voice_chk.isChecked()),
            "voice_hotkey": self._voice_hotkey.text().strip() or "ctrl+alt+v",
            "voice_rate": int(self._voice_rate.value()),
            "voice_pitch": int(self._voice_pitch.value()),
        }
        pid = str(self._personality_combo.currentData() or DEFAULT_PERSONALITY)
        oid = str(self._outfit_combo.currentData() or DEFAULT_OUTFIT)
        return patch, pid, oid

    def apply_and_save(self) -> dict[str, Any]:
        patch, pid, oid = self.collect_patch()
        self._settings = self._settings.merged_with_patch(patch)
        self._personality = pid
        self._outfit = oid
        try:
            save_persona_settings_file(self._settings)
        except Exception:
            pass
        if self._ws_worker is not None:
            self._ws_worker.send(msg_request_persona_settings(patch, reason="settings_studio"))
            self._ws_worker.send(msg_request_personality(pid, reason="settings_studio"))
            self._ws_worker.send(msg_request_outfit(oid, reason="settings_studio"))
        self._status_lbl.setText("Saved & synced live!")
        return patch

    def _on_save_custom_personality(self) -> None:
        slug = "".join(c for c in self._custom_slug.text().strip().lower() if c.isalnum() or c in ("_", "-"))[:32]
        if not slug or slug in VALID_PERSONALITIES:
            QMessageBox.warning(self, "Invalid ID", "Choose a unique custom slug (not a built-in personality name).")
            return
        directive = self._custom_directive.toPlainText().strip()
        if not directive:
            QMessageBox.warning(self, "Missing Directive", "Enter a voice directive for your custom personality.")
            return
        self._settings.custom_personalities[slug] = {
            "label": self._custom_label.text().strip() or slug.title(),
            "prompt_directive": directive,
            "default_pose": self._custom_pose.currentText(),
            "temp_delta": float(self._custom_temp.value()),
            "top_p_delta": 0.0,
        }
        self._repopulate_personality_combo(slug)
        self._status_lbl.setText(f"Added custom preset '{slug}' — click Apply & Save.")

    def _on_delete_custom_personality(self) -> None:
        cur = str(self._personality_combo.currentData() or "")
        if cur in self._settings.custom_personalities:
            del self._settings.custom_personalities[cur]
            self._repopulate_personality_combo(DEFAULT_PERSONALITY)
            self._status_lbl.setText(f"Removed custom preset '{cur}' — click Apply & Save.")

    def _on_test_voice(self) -> None:
        from core.voice import VoiceEngine

        eng = VoiceEngine()
        eng.set_enabled(True)
        pid = str(self._personality_combo.currentData() or DEFAULT_PERSONALITY)
        eng.speak_async(
            f"Hi! I am {self._assistant_name.text().strip() or 'Kiri'}, testing my {pid} voice.",
            personality=pid,
            rate_delta=int(self._voice_rate.value()),
            pitch_delta=int(self._voice_pitch.value()),
        )

    def _on_sync(self, msg: dict[str, Any]) -> None:
        raw_ps = msg.get("persona_settings")
        settings = PersonaSettings.from_mapping(raw_ps) if isinstance(raw_ps, dict) else self._settings
        self.load_from_settings(
            settings,
            personality=msg.get("personality"),
            outfit=msg.get("outfit"),
        )

    def _on_persona_settings_msg(self, msg: dict[str, Any]) -> None:
        raw_ps = msg.get("settings")
        if isinstance(raw_ps, dict):
            self.load_from_settings(PersonaSettings.from_mapping(raw_ps))

    def closeEvent(self, event: Any) -> None:
        if self._ws_worker is not None:
            self._ws_worker.stop()
        super().closeEvent(event)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Desktop Friend Persona & Agent Settings Studio")
    parser.add_argument("--ws-url", default="ws://127.0.0.1:8765")
    args = parser.parse_args(argv)
    app = QApplication.instance() or QApplication(sys.argv)
    win = SettingsStudioWindow(ws_url=args.ws_url)
    win.show()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
