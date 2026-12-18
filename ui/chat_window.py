from __future__ import annotations

import argparse
from datetime import datetime
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QCloseEvent,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QGuiApplication,
    QIcon,
    QKeyEvent,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.protocol import (
    CHAT_WINDOW_TITLE,
    DEFAULT_OUTFIT,
    DEFAULT_PERSONALITY,
    PERSONALITY_LABELS,
    SETTINGS_STUDIO_WINDOW_TITLE,
    VALID_PERSONALITIES,
    decode_message,
    encode_message,
    is_valid_personality,
    is_valid_pose,
    msg_approval_response,
    msg_chat_cancel,
    msg_chat_clear,
    msg_chat_history_request,
    msg_chat_send,
    msg_hello,
    msg_project_cancel,
    msg_request_outfit,
    msg_request_personality,
    msg_toggle_privacy_mode,
    msg_toggle_snark_lock,
    sanitize_outfit_id,
)
from ui.ws_lite import LiteWebSocketClient, WsClosed

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
PROPS_DIR = ASSETS_DIR / "props"
KIRI_MANIFEST_PATH = PROJECT_ROOT / "assets" / "kiri" / "manifest.json"

_VALID_CHAT_PROPS: tuple[str, ...] = (
    "headphones",
    "coffee",
    "notebook",
    "rsi_wrench",
    "zzz",
)
_VALID_ACTIVITY_KINDS: tuple[str, ...] = (
    "idle",
    "focus",
    "worker_job",
    "rsi",
    "music",
    "project",
)
_DEFAULT_STATE_AXES: dict[str, float] = {
    "energy": 0.72,
    "curiosity": 0.45,
    "warmth": 0.50,
    "focus_sync": 0.35,
    "restlessness": 0.20,
}
_AXIS_META: tuple[tuple[str, str, str, str], ...] = (
    ("energy", "E", "Energy", "#DDA95E"),
    ("curiosity", "C", "Curiosity", "#6CAEE0"),
    ("warmth", "W", "Warmth", "#D98A6C"),
    ("focus_sync", "F", "Focus Sync", "#72C496"),
    ("restlessness", "R", "Restlessness", "#9E8EC9"),
)

_MOOD_HEX_COLORS: dict[str, str] = {
    "chill": "#7FA1C3",
    "copilot": "#6CAEE0",
    "side_eye": "#DDA95E",
    "exasperated": "#D97766",
    "hype": "#72C496",
    "grounded": "#88B89E",
    "sleepy": "#9E8EC9",
}

_ACTIVITY_PILL_STYLES: dict[str, tuple[str, str, str, str]] = {
    "idle": ("Idle", "#A89E92", "#2B2622", "#3E3832"),
    "focus": ("Focus", "#88B89E", "#1D2F27", "#3D6654"),
    "worker_job": ("Tinkering", "#DDA95E", "#33281A", "#6A502D"),
    "rsi": ("Self-Upgrade", "#6CAEE0", "#1A2B3A", "#3B6285"),
    "music": ("Music", "#9E8EC9", "#282236", "#564978"),
    "project": ("Project", "#72C496", "#1A2E24", "#3B7A5A"),
}

_APPROVAL_RISK_STYLES: dict[str, tuple[str, str, str, str]] = {
    "low": ("LOW RISK", "#72C496", "#1A2E24", "#3B7A5A"),
    "medium": ("MEDIUM RISK", "#DDA95E", "#33281A", "#6A502D"),
    "high": ("HIGH RISK", "#E07A6B", "#3B1E1C", "#8C3F38"),
}

_INLINE_TOKEN_RE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*)")

_CHAT_STYLESHEET = """
QMainWindow {
    background-color: #1A1816;
    color: #F2ECE4;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#ChatHeader {
    background-color: #23201D;
    border-bottom: 1px solid #35302B;
}
QLabel#HeaderTitle {
    color: #F2ECE4;
    font-size: 15px;
    font-weight: 600;
}
QLabel#HeaderStatus {
    color: #C2B7AA;
    font-size: 11px;
}
QFrame#MoodStrip {
    background-color: #1A1816;
    border: 1px solid #35302B;
    border-radius: 6px;
}
QLabel#MoodBandPill {
    background-color: #2B2622;
    color: #D9CBB9;
    border: 1px solid #3E3832;
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 10px;
    font-weight: 600;
}
QLabel#ActivityStatusPill {
    background-color: #2B2622;
    color: #A89E92;
    border: 1px solid #3E3832;
    border-radius: 5px;
    padding: 1px 7px;
    font-size: 10px;
    font-weight: 600;
}
QFrame#ProjectProgressBar {
    background-color: #1D2521;
    border-bottom: 1px solid #2F4B3E;
}
QLabel#ProjectProgressLabel {
    color: #BCE6CF;
    font-size: 11px;
    font-weight: 500;
}
QScrollArea#ChatScroll {
    background-color: #1A1816;
    border: none;
}
QWidget#TranscriptContainer {
    background-color: #1A1816;
}
QLabel#EmptyHintLabel {
    color: #8E8377;
    font-size: 13px;
    padding: 24px;
}
QFrame#ThinkingCard {
    background-color: #23201D;
    border: 1px solid #35302B;
    border-radius: 10px;
}
QLabel#ThinkingLabel {
    color: #C2B7AA;
    font-size: 12px;
}
QFrame#ComposerFrame {
    background-color: #23201D;
    border-top: 1px solid #35302B;
}
QPlainTextEdit#ChatInput {
    background-color: #1A1816;
    color: #F2ECE4;
    border: 1px solid #35302B;
    border-radius: 8px;
    padding: 8px 10px;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
    selection-background-color: #4E453C;
}
QPlainTextEdit#ChatInput:focus {
    border-color: #DDA95E;
}
QPushButton {
    background-color: #2B2723;
    color: #DFD5C8;
    border: 1px solid #3B352F;
    border-radius: 6px;
    padding: 5px 10px;
    font-family: "Segoe UI", sans-serif;
    font-size: 11px;
    font-weight: 500;
}
QPushButton:hover:enabled {
    background-color: #35302B;
    border-color: #DDA95E;
    color: #F2ECE4;
}
QPushButton:checked {
    background-color: #2D3843;
    color: #F2ECE4;
    border-color: #6CAEE0;
}
QPushButton#ChillToggleBtn:checked {
    background-color: #1F342C;
    border-color: #88B89E;
    color: #DDF3E8;
}
QPushButton#PrivacyToggleBtn:checked {
    background-color: #3A2E1B;
    border-color: #DDA95E;
    color: #F7E4C0;
}
QPushButton#JournalButton {
    background-color: #2E2822;
    border-color: #5C4B38;
    color: #EBD8BE;
}
QPushButton#JournalButton:hover:enabled {
    background-color: #3B3229;
    border-color: #DDA95E;
    color: #FFF4E4;
}
QPushButton#PrimaryButton {
    background-color: #2E4B40;
    border-color: #88B89E;
    color: #F2ECE4;
    font-weight: 600;
    padding: 6px 14px;
}
QPushButton#PrimaryButton:hover:enabled {
    background-color: #395D4F;
}
QPushButton#DangerButton {
    background-color: #422321;
    border-color: #9A5048;
    color: #F4CCC8;
}
QPushButton#DangerButton:hover:enabled {
    background-color: #572B28;
    border-color: #D97766;
}
QPushButton#CopyBtn {
    background-color: #2A2622;
    border: 1px solid #3B352F;
    border-radius: 5px;
    padding: 2px 8px;
    font-size: 11px;
    color: #C2B7AA;
}
QPushButton#CopyBtn:hover {
    background-color: #35302B;
    border-color: #DDA95E;
    color: #F2ECE4;
}
QPushButton#CopyBtn[copied="true"] {
    background-color: #1D3428;
    border-color: #72C496;
    color: #72C496;
}
QComboBox#HeaderCombo {
    background-color: #2B2723;
    color: #DFD5C8;
    border: 1px solid #3B352F;
    border-radius: 6px;
    padding: 3px 8px;
    font-family: "Segoe UI", sans-serif;
    font-size: 11px;
    font-weight: 500;
    min-width: 82px;
}
QComboBox#HeaderCombo:hover {
    background-color: #35302B;
    border-color: #DDA95E;
    color: #F2ECE4;
}
QComboBox#HeaderCombo::drop-down {
    border: none;
    width: 16px;
}
QComboBox#HeaderCombo QAbstractItemView {
    background-color: #23201D;
    color: #F2ECE4;
    border: 1px solid #4A433C;
    selection-background-color: #3A322B;
    selection-color: #FFE4BE;
}
QFrame#CodeBlockFrame {
    background-color: #151412;
    border: 1px solid #2E2A26;
    border-radius: 7px;
}
QFrame#CodeBlockHeader {
    background-color: #1D1B18;
    border-bottom: 1px solid #2E2A26;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}
QLabel#CodeLangLabel {
    color: #B4A899;
    font-size: 11px;
    font-family: "Cascadia Mono", "Consolas", monospace;
}
QLabel#CodeBodyLabel {
    color: #EAE1D5;
    font-family: "Cascadia Mono", "Consolas", monospace;
    font-size: 12px;
    padding: 8px 10px;
}
QScrollBar:vertical {
    background: #1A1816;
    width: 9px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #35302B;
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background: #4A433C;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


def _blend_hex(hex_a: str, hex_b: str, t: float) -> str:
    """Linearly interpolate between two #RRGGBB colors."""
    ratio = max(0.0, min(1.0, float(t)))
    ca = QColor(hex_a)
    cb = QColor(hex_b)
    if not ca.isValid() or not cb.isValid():
        return hex_a
    r = round(ca.red() + (cb.red() - ca.red()) * ratio)
    g = round(ca.green() + (cb.green() - ca.green()) * ratio)
    b = round(ca.blue() + (cb.blue() - ca.blue()) * ratio)
    return f"#{r:02X}{g:02X}{b:02X}"


def _modulate_mood_color(
    mood: str,
    *,
    warmth: float = 0.5,
    energy: float = 0.72,
    grounded: bool = False,
) -> str:
    if grounded:
        return _MOOD_HEX_COLORS["grounded"]
    base = _MOOD_HEX_COLORS.get(mood, _MOOD_HEX_COLORS["chill"])
    warm_mixed = _blend_hex(base, "#D79A5A", 0.25 * max(0.0, min(1.0, float(warmth))))
    col = QColor(warm_mixed)
    h, s, v, _a = col.getHsvF()
    if h >= 0:
        energy_c = max(0.0, min(1.0, float(energy)))
        s_adj = max(0.15, min(0.95, s * (0.85 + 0.25 * energy_c)))
        v_adj = max(0.35, min(0.95, v * (0.88 + 0.14 * energy_c)))
        col.setHsvF(h, s_adj, v_adj, 1.0)
        return col.name(QColor.NameFormat.HexRgb).upper()
    return warm_mixed


def _normalize_chat_props(raw_props: Any) -> list[str]:
    if not isinstance(raw_props, (list, tuple, set)):
        return []
    requested = {str(p).strip().lower() for p in raw_props if str(p).strip()}
    return [prop for prop in _VALID_CHAT_PROPS if prop in requested]


def _clamp_axis(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:
        return default
    return max(0.0, min(1.0, num))


def _format_affect_summary(raw: Any) -> str:
    """Format optional derived['affect_summary'] (string or dict) for MoodStrip tooltip."""
    if isinstance(raw, str):
        return " ".join(raw.split()).strip()
    if isinstance(raw, dict):
        parts: list[str] = []
        if "valence" in raw and not isinstance(raw["valence"], bool):
            try:
                val = max(-1.0, min(1.0, float(raw["valence"])))
                if val == val:
                    parts.append(f"Valence: {val:+.2f}")
            except (TypeError, ValueError):
                pass
        if "arousal" in raw:
            ar = _clamp_axis(raw["arousal"], 0.5)
            parts.append(f"Arousal: {int(round(ar * 100))}%")
        vagal_key = "vagal_stability" if "vagal_stability" in raw else ("b_vagal" if "b_vagal" in raw else None)
        if vagal_key is not None and not isinstance(raw[vagal_key], bool):
            try:
                bv = float(raw[vagal_key])
                if bv == bv:
                    parts.append(f"Vagal Stability: {bv:.2f}")
            except (TypeError, ValueError):
                pass
        sec_key = (
            "relational_security"
            if "relational_security" in raw
            else ("s_att" if "s_att" in raw else None)
        )
        if sec_key is not None:
            sec = _clamp_axis(raw[sec_key], 0.55)
            parts.append(f"Relational Security: {int(round(sec * 100))}%")
        if parts:
            return " | ".join(parts)
        fallback = [f"{k}: {v}" for k, v in raw.items() if v is not None and str(v).strip()]
        return " | ".join(fallback)
    return ""


def split_message_segments(text: str) -> list[tuple[str, str, str]]:
    """Split message text into ('text', '', body) and ('code', lang, code) segments."""
    raw = str(text or "")
    if not raw.strip():
        return []

    segments: list[tuple[str, str, str]] = []
    text_lines: list[str] = []
    code_lines: list[str] = []
    in_code = False
    code_lang = ""

    for line in raw.replace("\r\n", "\n").split("\n"):
        stripped = line.lstrip()
        if not in_code:
            if stripped.startswith("```"):
                chunk = "\n".join(text_lines).strip("\n")
                if chunk.strip():
                    segments.append(("text", "", chunk))
                text_lines.clear()
                code_lang = stripped[3:].strip()
                in_code = True
            else:
                text_lines.append(line)
        else:
            if line.strip() == "```":
                segments.append(("code", code_lang, "\n".join(code_lines)))
                code_lines.clear()
                code_lang = ""
                in_code = False
            else:
                code_lines.append(line)

    if in_code:
        segments.append(("code", code_lang, "\n".join(code_lines)))
    elif text_lines:
        chunk = "\n".join(text_lines).strip("\n")
        if chunk.strip():
            segments.append(("text", "", chunk))

    return segments or [("text", "", raw.strip())]


def render_inline_markdown_html(text: str) -> str:
    """Safely escape prose and render inline `code`, **bold**, and line breaks."""
    escaped = html.escape(str(text or "").replace("\r\n", "\n"), quote=True)

    def _replace_token(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith("`") and tok.endswith("`") and len(tok) >= 2:
            inner = tok[1:-1]
            return (
                '<code style="background-color:#2A2622; color:#F2C48D; '
                'padding:1px 4px; border-radius:4px; '
                'font-family:\'Cascadia Mono\',\'Consolas\',monospace;">'
                f"{inner}</code>"
            )
        if tok.startswith("**") and tok.endswith("**") and len(tok) >= 4:
            inner = tok[2:-2]
            return f"<b>{inner}</b>"
        return tok

    formatted = _INLINE_TOKEN_RE.sub(_replace_token, escaped)
    return formatted.replace("\n", "<br>")


def _format_msg_time(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


class ChatWsWorker(QObject):
    """Dedicated chat WebSocket client on a daemon thread with 0-polling blocking recv."""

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

    def __init__(self, ws_url: str, initial_pose: str = "chill") -> None:
        super().__init__()
        self._ws_url = ws_url
        self._initial_pose = initial_pose
        self._stop_event = threading.Event()
        self._ws_lock = threading.Lock()
        self._ws: LiteWebSocketClient | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="chat-ws-client", daemon=True)
        self._thread.start()

    def send(self, payload: dict[str, Any]) -> bool:
        encoded = encode_message(payload)
        with self._ws_lock:
            ws = self._ws
            if ws is None:
                return False
            try:
                ws.send_text(encoded)
                return True
            except Exception:
                return False

    def stop(self, timeout: float = 1.5) -> None:
        self._stop_event.set()
        with self._ws_lock:
            ws = self._ws
            self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def _run(self) -> None:
        backoff = 0.5
        while not self._stop_event.is_set():
            was_connected = False
            try:
                with LiteWebSocketClient(self._ws_url, open_timeout=5.0) as ws:
                    was_connected = True
                    backoff = 0.5
                    with self._ws_lock:
                        self._ws = ws
                    self.connected.emit()
                    ws.send_text(
                        encode_message(
                            msg_hello(pid=os.getpid(), pose=self._initial_pose, client="chat")
                        )
                    )
                    ws.send_text(encode_message(msg_chat_history_request(limit=100)))

                    while not self._stop_event.is_set():
                        raw = ws.recv_text()
                        msg = decode_message(raw)
                        if msg is None:
                            continue
                        mtype = msg.get("type")
                        if mtype == "sync":
                            self.sync_received.emit(msg)
                        elif mtype == "set_pose":
                            self.pose_received.emit(msg)
                        elif mtype == "set_props":
                            self.props_received.emit(msg)
                        elif mtype == "set_inner_state":
                            self.inner_state_received.emit(msg)
                        elif mtype == "set_ambient_env":
                            self.ambient_env_received.emit(msg)
                        elif mtype == "activity_status":
                            self.activity_status_received.emit(msg)
                        elif mtype == "set_auto_grounded":
                            self.auto_grounded_received.emit(msg)
                        elif mtype == "set_outfit":
                            self.outfit_received.emit(msg)
                        elif mtype == "set_personality":
                            self.personality_received.emit(msg)
                        elif mtype == "chat_message":
                            self.chat_message_received.emit(msg)
                        elif mtype == "chat_history":
                            self.chat_history_received.emit(msg)
                        elif mtype == "chat_status":
                            self.chat_status_received.emit(msg)
                        elif mtype == "chat_cleared":
                            self.chat_cleared_received.emit(msg)
                        elif mtype == "approval_request":
                            self.approval_request_received.emit(msg)
                        elif mtype == "approval_resolved":
                            self.approval_resolved_received.emit(msg)
                        elif mtype == "project_progress":
                            self.project_progress_received.emit(msg)
                        elif mtype == "tool_trace":
                            self.tool_trace_received.emit(msg)
                        elif mtype == "set_persona_settings":
                            self.persona_settings_received.emit(msg)
                        elif mtype == "shutdown":
                            self.shutdown_received.emit()
                            self._stop_event.set()
                            return
            except WsClosed:
                pass
            except Exception:
                pass
            finally:
                with self._ws_lock:
                    self._ws = None
                if was_connected:
                    self.disconnected.emit()

            if self._stop_event.wait(backoff):
                break
            backoff = min(5.0, backoff * 2.0)


def _copy_to_clipboard(text: str) -> bool:
    """Copy text to the system clipboard with brief retry if Windows clipboard is transiently locked."""
    cb = QGuiApplication.clipboard()
    if cb is None:
        return False
    for attempt in range(3):
        cb.setText(text)
        if cb.text() == text:
            return True
        if attempt < 2:
            time.sleep(0.015)
    return cb.text() == text


def _refresh_button_style(btn: QPushButton) -> None:
    style = btn.style()
    if style is not None:
        style.unpolish(btn)
        style.polish(btn)
    btn.update()


class MiniRigPortrait(QWidget):
    """44x44 0-FPS live mini-rig portrait compositing pose, outfit head crop, props, and ambient tint."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MiniRigPortrait")
        self.setFixedSize(44, 44)
        self._pose: str = "chill"
        self._outfit: str = DEFAULT_OUTFIT
        self._outfit_meta: dict[str, Any] | None = None
        self._outfit_meta_loaded_for: str | None = None
        self._props: list[str] = []
        self._tint_hex: str = "#000000"
        self._tint_alpha: float = 0.0
        self._lamp_mode: str = "off"
        self._border_hex: str = _MOOD_HEX_COLORS["chill"]
        self._grounded: bool = False
        self._cached_pixmap: QPixmap | None = None
        self._render_key: tuple[Any, ...] | None = None
        self._manifest_cache: dict[str, Any] | None = None
        self._manifest_loaded: bool = False
        self._rebuild_cache()

    def _load_outfit_meta(self, outfit: str) -> dict[str, Any] | None:
        oid = sanitize_outfit_id(outfit)
        if self._outfit_meta_loaded_for == oid:
            return self._outfit_meta
        self._outfit_meta_loaded_for = oid
        self._outfit_meta = None
        if oid == "casual_bust":
            return None
        meta_path = ASSETS_DIR / "outfits" / oid / "outfit.json"
        if meta_path.is_file():
            try:
                raw = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._outfit_meta = raw
            except Exception:
                self._outfit_meta = None
        return self._outfit_meta

    def _load_manifest(self) -> dict[str, Any] | None:
        if self._manifest_loaded:
            return self._manifest_cache
        self._manifest_loaded = True
        if KIRI_MANIFEST_PATH.is_file():
            try:
                data = json.loads(KIRI_MANIFEST_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._manifest_cache = data
            except Exception:
                self._manifest_cache = None
        return self._manifest_cache

    def _load_pose_pixmap(self, pose: str) -> tuple[QPixmap | None, bool]:
        oid = sanitize_outfit_id(self._outfit)
        if oid != "casual_bust":
            outfit_pose = ASSETS_DIR / "outfits" / oid / f"{pose}.png"
            if outfit_pose.is_file():
                pm = QPixmap(str(outfit_pose))
                if not pm.isNull():
                    return pm, True
        manifest = self._load_manifest()
        if isinstance(manifest, dict):
            poses = manifest.get("poses")
            if isinstance(poses, dict):
                pose_info = poses.get(pose)
                if isinstance(pose_info, dict):
                    layers = pose_info.get("layers")
                    if isinstance(layers, list) and layers:
                        canvas = QPixmap(88, 88)
                        canvas.fill(Qt.GlobalColor.transparent)
                        p = QPainter(canvas)
                        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                        loaded_any = False
                        for layer in layers:
                            if not isinstance(layer, dict):
                                continue
                            rel = str(layer.get("path", "")).strip()
                            if not rel:
                                continue
                            lpath = KIRI_MANIFEST_PATH.parent / rel
                            if lpath.is_file():
                                lpm = QPixmap(str(lpath))
                                if not lpm.isNull():
                                    p.drawPixmap(QRect(0, 0, 88, 88), lpm)
                                    loaded_any = True
                        p.end()
                        if loaded_any:
                            return canvas, False
        path = ASSETS_DIR / f"{pose}.png"
        if path.is_file():
            pm = QPixmap(str(path))
            if not pm.isNull():
                return pm, False
        return None, False

    def _load_prop_pixmap(self, prop: str) -> QPixmap | None:
        path = PROPS_DIR / f"{prop}.png"
        if path.is_file():
            pm = QPixmap(str(path))
            if not pm.isNull():
                return pm
        return None

    def update_state(
        self,
        *,
        pose: str | None = None,
        outfit: str | None = None,
        props: list[str] | tuple[str, ...] | None = None,
        tint_hex: str | None = None,
        tint_alpha: float | None = None,
        lamp_mode: str | None = None,
        border_hex: str | None = None,
        grounded: bool | None = None,
    ) -> bool:
        if pose is not None and is_valid_pose(pose):
            self._pose = pose
        if outfit is not None:
            self._outfit = sanitize_outfit_id(outfit)
        if props is not None:
            self._props = _normalize_chat_props(props)
        if tint_hex is not None:
            self._tint_hex = str(tint_hex or "#000000").strip() or "#000000"
        if tint_alpha is not None:
            self._tint_alpha = max(0.0, min(0.65, float(tint_alpha)))
        if lamp_mode is not None:
            self._lamp_mode = str(lamp_mode or "off").strip().lower()
        if border_hex is not None:
            self._border_hex = str(border_hex).strip() or _MOOD_HEX_COLORS["chill"]
        if grounded is not None:
            self._grounded = bool(grounded)

        new_key = (
            self._pose,
            self._outfit,
            tuple(self._props),
            self._tint_hex,
            round(self._tint_alpha, 3),
            self._lamp_mode,
            self._border_hex,
            self._grounded,
        )
        if new_key == self._render_key:
            return False
        self._rebuild_cache()
        self.update()
        return True

    def _rebuild_cache(self) -> None:
        self._render_key = (
            self._pose,
            self._outfit,
            tuple(self._props),
            self._tint_hex,
            round(self._tint_alpha, 3),
            self._lamp_mode,
            self._border_hex,
            self._grounded,
        )
        canvas = QPixmap(88, 88)
        canvas.fill(Qt.GlobalColor.transparent)
        canvas.setDevicePixelRatio(2.0)

        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        clip_path = QPainterPath()
        clip_path.addRoundedRect(1.5, 1.5, 41.0, 41.0, 9.0, 9.0)
        painter.save()
        painter.setClipPath(clip_path)

        # Warm studio backdrop
        painter.fillRect(QRect(0, 0, 44, 44), QColor("#1A1816"))
        if self._lamp_mode in ("warm_amber", "warm_room"):
            glow = QRadialGradient(22.0, 10.0, 28.0)
            glow_color = QColor("#FFB86C" if self._lamp_mode == "warm_amber" else "#FF9E64")
            glow_color.setAlphaF(0.24)
            glow.setColorAt(0.0, glow_color)
            glow.setColorAt(1.0, QColor(0, 0, 0, 0))
            painter.fillRect(QRect(0, 0, 44, 44), QBrush(glow))

        # Sprite + active props composited into scratch layer for clean ambient tinting
        sprite_layer = QPixmap(88, 88)
        sprite_layer.fill(Qt.GlobalColor.transparent)
        sp = QPainter(sprite_layer)
        sp.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        pose_pm, is_outfit_sprite = self._load_pose_pixmap(self._pose)
        if pose_pm is not None:
            if is_outfit_sprite:
                meta = self._load_outfit_meta(self._outfit)
                crop_rc = None
                if isinstance(meta, dict):
                    raw_crop = meta.get("head_crop_rect")
                    if isinstance(raw_crop, (list, tuple)) and len(raw_crop) == 4:
                        cx0, cy0, cw, ch = (float(raw_crop[0]), float(raw_crop[1]), float(raw_crop[2]), float(raw_crop[3]))
                        if 0.0 <= cx0 <= 1.0 and 0.0 <= cy0 <= 1.0 and 0.0 < cw <= 1.0 and 0.0 < ch <= 1.0:
                            crop_rc = QRect(
                                int(round(cx0 * pose_pm.width())),
                                int(round(cy0 * pose_pm.height())),
                                max(1, int(round(cw * pose_pm.width()))),
                                max(1, int(round(ch * pose_pm.height()))),
                            )
                        elif cw > 1.0 and ch > 1.0:
                            crop_rc = QRect(int(round(cx0)), int(round(cy0)), int(round(cw)), int(round(ch)))
                if crop_rc is None and pose_pm.height() > pose_pm.width() * 1.2:
                    side = min(pose_pm.width(), int(round(pose_pm.height() * 0.34)))
                    crop_rc = QRect(max(0, (pose_pm.width() - side) // 2), max(0, int(round(pose_pm.height() * 0.02))), side, side)
                if crop_rc is not None:
                    pose_pm = pose_pm.copy(crop_rc.intersected(pose_pm.rect()))
            sp.drawPixmap(QRect(4, 4, 80, 84), pose_pm)
        for prop in self._props:
            prop_pm = self._load_prop_pixmap(prop)
            if prop_pm is not None:
                sp.drawPixmap(QRect(4, 4, 80, 84), prop_pm)
        if self._tint_alpha > 0.005:
            tint_col = QColor(self._tint_hex)
            if tint_col.isValid():
                tint_col.setAlphaF(min(0.45, self._tint_alpha))
                sp.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
                sp.fillRect(QRect(0, 0, 88, 88), tint_col)
        sp.end()

        sprite_layer.setDevicePixelRatio(2.0)
        painter.drawPixmap(0, 0, sprite_layer)
        painter.restore()

        # Mood-reactive border ring
        ring_hex = _MOOD_HEX_COLORS["grounded"] if self._grounded else self._border_hex
        ring_col = QColor(ring_hex)
        if not ring_col.isValid():
            ring_col = QColor("#7FA1C3")
        painter.setPen(QPen(ring_col, 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(1, 1, 42, 42, 9, 9)
        painter.end()

        self._cached_pixmap = canvas

    def paintEvent(self, event: Any) -> None:
        del event
        if self._cached_pixmap is None:
            return
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._cached_pixmap)
        painter.end()


class CodeBlockWidget(QFrame):
    """Fenced code block card with dedicated one-click Copy code action."""

    copied = Signal(str)

    def __init__(self, lang: str, code_text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CodeBlockFrame")
        self.lang = str(lang or "").strip()
        self.code_text = str(code_text or "")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = QFrame(self)
        header.setObjectName("CodeBlockHeader")
        hrow = QHBoxLayout(header)
        hrow.setContentsMargins(10, 4, 8, 4)
        hrow.setSpacing(8)

        lang_label = QLabel(self.lang or "code", header)
        lang_label.setObjectName("CodeLangLabel")
        hrow.addWidget(lang_label)
        hrow.addStretch(1)

        self.copy_code_btn = QPushButton("Copy code", header)
        self.copy_code_btn.setObjectName("CopyBtn")
        self.copy_code_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_code_btn.clicked.connect(self.copy_code)
        hrow.addWidget(self.copy_code_btn)

        layout.addWidget(header)

        self._body_label = QLabel(self.code_text, self)
        self._body_label.setObjectName("CodeBodyLabel")
        self._body_label.setTextFormat(Qt.TextFormat.PlainText)
        self._body_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._body_label.setWordWrap(True)
        layout.addWidget(self._body_label)

        self._reset_timer = QTimer(self)
        self._reset_timer.setSingleShot(True)
        self._reset_timer.timeout.connect(self._reset_copy_label)

    def copy_code(self) -> bool:
        if not _copy_to_clipboard(self.code_text):
            return False
        self.copy_code_btn.setText("Copied ✓")
        self.copy_code_btn.setProperty("copied", True)
        _refresh_button_style(self.copy_code_btn)
        self._reset_timer.start(1400)
        self.copied.emit(self.code_text)
        return True

    def _reset_copy_label(self) -> None:
        self.copy_code_btn.setText("Copy code")
        self.copy_code_btn.setProperty("copied", False)
        _refresh_button_style(self.copy_code_btn)


class ChatMessageCard(QFrame):
    """Single chat message bubble/card with full-message Copy and per-code-block Copy."""

    copied = Signal(str)

    def __init__(
        self,
        msg: dict[str, Any],
        parent: QWidget | None = None,
        *,
        warmth: float = 0.5,
        energy: float = 0.72,
        grounded: bool = False,
    ) -> None:
        super().__init__(parent)
        self.role = str(msg.get("role", "assistant")).strip().lower()
        if self.role not in ("user", "assistant", "system"):
            self.role = "assistant"
        self.raw_text = str(msg.get("text", "")).strip()
        self.msg_id = msg.get("id")
        self.mood = str(msg.get("mood") or msg.get("pose") or "chill").strip().lower()
        self.source = str(msg.get("source") or "chat").strip()
        self.provider = str(msg.get("provider") or "").strip().lower()
        self.used_vision = bool(msg.get("used_vision", False))
        self.code_blocks: list[CodeBlockWidget] = []

        if self.role == "user":
            bg = "#26303A"
            border = "#445A70"
        else:
            bg = "#23201D"
            border = _modulate_mood_color(
                self.mood,
                warmth=warmth,
                energy=energy,
                grounded=grounded or self.mood == "grounded",
            )
        self._card_bg = bg
        self._card_border = border

        self.setStyleSheet(
            f"""
            ChatMessageCard {{
                background-color: {bg};
                border: 1px solid {border};
                border-radius: 10px;
            }}
            """
        )
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 9, 12, 10)
        outer.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        if self.role == "user":
            sender_text = "You"
            sender_color = "#C3D8EE"
        else:
            mood_tag = self.mood if is_valid_pose(self.mood) else "chill"
            sender_text = f"Kiri · {mood_tag}"
            sender_color = _MOOD_HEX_COLORS.get(mood_tag, "#C2B7AA")

        sender_lbl = QLabel(sender_text, self)
        sender_lbl.setStyleSheet(f"color: {sender_color}; font-size: 11px; font-weight: 600;")
        header.addWidget(sender_lbl)

        time_str = _format_msg_time(msg.get("ts"))
        if time_str:
            ts_lbl = QLabel(time_str, self)
            ts_lbl.setStyleSheet("color: #93877A; font-size: 11px;")
            header.addWidget(ts_lbl)

        if self.used_vision:
            vis_badge = QLabel("Screen", self)
            vis_badge.setStyleSheet(
                "background-color: #1D2C3A; color: #83B8EB; border: 1px solid #3B5B78; "
                "border-radius: 4px; padding: 0px 5px; font-size: 10px;"
            )
            header.addWidget(vis_badge)

        if self.role == "assistant" and self.provider == "ollama":
            loc_badge = QLabel("Local Ollama", self)
            loc_badge.setStyleSheet(
                "background-color: #362A1B; color: #DDA95E; border: 1px solid #6E5430; "
                "border-radius: 4px; padding: 0px 5px; font-size: 10px;"
            )
            header.addWidget(loc_badge)

        header.addStretch(1)

        self.copy_btn = QPushButton("Copy", self)
        self.copy_btn.setObjectName("CopyBtn")
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setToolTip("Copy full message")
        self.copy_btn.clicked.connect(self.copy_text)
        header.addWidget(self.copy_btn)
        outer.addLayout(header)

        for seg_kind, seg_lang, seg_body in split_message_segments(self.raw_text):
            if seg_kind == "code":
                block = CodeBlockWidget(seg_lang, seg_body, parent=self)
                self.code_blocks.append(block)
                outer.addWidget(block)
            else:
                lbl = QLabel(render_inline_markdown_html(seg_body), self)
                lbl.setTextFormat(Qt.TextFormat.RichText)
                lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                lbl.setOpenExternalLinks(False)
                lbl.setWordWrap(True)
                lbl.setStyleSheet("color: #F2ECE4; font-size: 13px; line-height: 1.35;")
                outer.addWidget(lbl)

        self._reset_timer = QTimer(self)
        self._reset_timer.setSingleShot(True)
        self._reset_timer.timeout.connect(self._reset_copy_label)

    def copy_text(self) -> bool:
        if not self.raw_text:
            return False
        if not _copy_to_clipboard(self.raw_text):
            return False
        self.copy_btn.setText("Copied ✓")
        self.copy_btn.setProperty("copied", True)
        _refresh_button_style(self.copy_btn)
        self._reset_timer.start(1400)
        self.copied.emit(self.raw_text)
        return True

    def _reset_copy_label(self) -> None:
        self.copy_btn.setText("Copy")
        self.copy_btn.setProperty("copied", False)
        _refresh_button_style(self.copy_btn)


class ApprovalCard(QFrame):
    """Interactive human-in-the-loop approval card rendered inside the chat transcript."""

    decision_submitted = Signal(str, str)

    def __init__(
        self,
        card_msg: dict[str, Any],
        *,
        on_decide: Any | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ApprovalCard")
        self.approval_id = str(card_msg.get("approval_id", "") or "").strip()
        self.tool_name = str(card_msg.get("tool_name", "") or "").strip()
        raw_risk = str(card_msg.get("risk", "medium") or "medium").strip().lower()
        self.risk = raw_risk if raw_risk in _APPROVAL_RISK_STYLES else "medium"
        self._on_decide = on_decide
        self.resolved = False
        self.outcome: str | None = None
        try:
            raw_exp = float(card_msg.get("expires_in_s", 90.0))
        except (TypeError, ValueError):
            raw_exp = 90.0
        self._remaining_s = max(0, int(round(raw_exp)))

        risk_label, risk_fg, risk_bg, risk_border = _APPROVAL_RISK_STYLES[self.risk]
        self._active_border = risk_border
        self.setStyleSheet(
            f"""
            ApprovalCard {{
                background-color: #25221E;
                border: 1px solid {risk_border};
                border-radius: 10px;
            }}
            """
        )
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)

        title_text = str(card_msg.get("title", "") or f"Approve {self.tool_name}").strip()
        self.title_label = QLabel(title_text, self)
        self.title_label.setStyleSheet("color: #F2ECE4; font-size: 13px; font-weight: 600;")
        self.title_label.setWordWrap(True)
        header.addWidget(self.title_label, 1)

        self.risk_badge = QLabel(risk_label, self)
        self.risk_badge.setStyleSheet(
            f"background-color: {risk_bg}; color: {risk_fg}; border: 1px solid {risk_border}; "
            "border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 700;"
        )
        header.addWidget(self.risk_badge)
        outer.addLayout(header)

        summary_text = str(card_msg.get("summary", "") or "").strip()
        self.summary_label = QLabel(summary_text, self)
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.summary_label.setStyleSheet("color: #D9CBB9; font-size: 12px;")
        if not summary_text:
            self.summary_label.hide()
        outer.addWidget(self.summary_label)

        details_raw = card_msg.get("details")
        if isinstance(details_raw, (list, tuple)) and details_raw:
            grid_frame = QFrame(self)
            grid_frame.setStyleSheet(
                "background-color: #1A1816; border: 1px solid #322D28; border-radius: 6px;"
            )
            grid = QGridLayout(grid_frame)
            grid.setContentsMargins(8, 6, 8, 6)
            grid.setHorizontalSpacing(10)
            grid.setVerticalSpacing(4)
            grid.setColumnStretch(1, 1)
            row_idx = 0
            for item in details_raw:
                if not isinstance(item, dict):
                    continue
                lbl_txt = str(item.get("label", "") or "").strip()
                val_txt = str(item.get("value", "") or "").strip()
                if not lbl_txt or not val_txt:
                    continue
                k_lbl = QLabel(f"{lbl_txt}:", grid_frame)
                k_lbl.setStyleSheet("color: #A89E92; font-size: 11px; font-weight: 600;")
                k_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
                v_lbl = QLabel(val_txt, grid_frame)
                v_lbl.setWordWrap(True)
                v_lbl.setTextFormat(Qt.TextFormat.PlainText)
                v_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                if any(tok in lbl_txt.lower() for tok in ("path", "dir", "command", "arguments", "root")):
                    v_lbl.setStyleSheet(
                        'color: #EAE1D5; font-size: 11px; font-family: "Cascadia Mono", "Consolas", monospace;'
                    )
                else:
                    v_lbl.setStyleSheet("color: #EAE1D5; font-size: 11px;")
                grid.addWidget(k_lbl, row_idx, 0)
                grid.addWidget(v_lbl, row_idx, 1)
                row_idx += 1
            if row_idx > 0:
                outer.addWidget(grid_frame)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 2, 0, 0)
        footer.setSpacing(8)

        self.countdown_label = QLabel(
            f"Expires in {self._remaining_s}s" if self._remaining_s > 0 else "Expired",
            self,
        )
        self.countdown_label.setStyleSheet("color: #A89E92; font-size: 11px;")
        footer.addWidget(self.countdown_label)

        self.status_label = QLabel("", self)
        self.status_label.setStyleSheet("color: #C2B7AA; font-size: 11px; font-weight: 600;")
        footer.addWidget(self.status_label)
        footer.addStretch(1)

        self.deny_btn = QPushButton("Deny", self)
        self.deny_btn.setObjectName("DangerButton")
        self.deny_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.deny_btn.clicked.connect(lambda: self._submit_decision("deny"))
        footer.addWidget(self.deny_btn)

        self.approve_btn = QPushButton("Approve", self)
        self.approve_btn.setObjectName("PrimaryButton")
        self.approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.approve_btn.clicked.connect(lambda: self._submit_decision("approve"))
        footer.addWidget(self.approve_btn)
        outer.addLayout(footer)

        self._countdown_timer = QTimer(self)
        self._countdown_timer.setInterval(1000)
        self._countdown_timer.timeout.connect(self._on_countdown_tick)
        if self._remaining_s > 0:
            self._countdown_timer.start()

    def set_remaining_seconds(self, expires_in_s: float) -> None:
        if self.resolved:
            return
        self._remaining_s = max(0, int(round(float(expires_in_s))))
        if self._remaining_s > 0:
            self.countdown_label.setText(f"Expires in {self._remaining_s}s")
            if not self._countdown_timer.isActive():
                self._countdown_timer.start()
        else:
            self._countdown_timer.stop()
            self.countdown_label.setText("Expired")

    def _on_countdown_tick(self) -> None:
        if self.resolved:
            self._countdown_timer.stop()
            return
        if self._remaining_s > 1:
            self._remaining_s -= 1
            self.countdown_label.setText(f"Expires in {self._remaining_s}s")
        else:
            self._remaining_s = 0
            self._countdown_timer.stop()
            self.countdown_label.setText("Expired")

    def _submit_decision(self, decision: str) -> None:
        if self.resolved:
            return
        self.approve_btn.setEnabled(False)
        self.deny_btn.setEnabled(False)
        self.status_label.setText("Sent...")
        ok = True
        if callable(self._on_decide):
            res = self._on_decide(self.approval_id, decision)
            if res is False:
                ok = False
        if not ok:
            self.approve_btn.setEnabled(True)
            self.deny_btn.setEnabled(True)
            self.status_label.setText("Not connected")
            return
        self.decision_submitted.emit(self.approval_id, decision)

    def mark_resolved(self, outcome: str) -> None:
        clean_outcome = str(outcome or "resolved").strip().lower() or "resolved"
        self.resolved = True
        self.outcome = clean_outcome
        self._countdown_timer.stop()
        self.approve_btn.setEnabled(False)
        self.deny_btn.setEnabled(False)
        self.countdown_label.setText("")
        self.status_label.setText(f"Resolved: {clean_outcome}")
        self.setStyleSheet(
            """
            ApprovalCard {
                background-color: #1E1C1A;
                border: 1px solid #35302B;
                border-radius: 10px;
            }
            """
        )
        self.title_label.setStyleSheet("color: #8E8377; font-size: 13px; font-weight: 600;")
        self.summary_label.setStyleSheet("color: #8E8377; font-size: 12px;")
        self.status_label.setStyleSheet("color: #8E8377; font-size: 11px; font-weight: 600;")


class ToolTraceCard(QFrame):
    """Collapsible inline live action trace card for tool executions."""

    def __init__(self, msg: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ToolTraceCard")
        self.trace_id = str(msg.get("trace_id", "") or "")
        self._expanded = False

        self.setStyleSheet(
            """
            QFrame#ToolTraceCard {
                background-color: #201E1B;
                border: 1px solid #3C352E;
                border-radius: 9px;
            }
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 7, 10, 7)
        root.setSpacing(5)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        self._toggle_btn = QPushButton("▸", self)
        self._toggle_btn.setFixedWidth(22)
        self._toggle_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #C2B6A8; font-size: 12px; padding: 0; }"
        )
        self._toggle_btn.clicked.connect(self.toggle_expanded)
        header.addWidget(self._toggle_btn)

        self.status_label = QLabel("⏳", self)
        self.status_label.setStyleSheet("color: #E2B86B; font-size: 12px; font-weight: 600;")
        header.addWidget(self.status_label)

        self.title_label = QLabel("", self)
        self.title_label.setStyleSheet("color: #E6DDD3; font-size: 12px; font-weight: 600;")
        header.addWidget(self.title_label)

        self.summary_label = QLabel("", self)
        self.summary_label.setStyleSheet("color: #A89E92; font-size: 11px;")
        self.summary_label.setWordWrap(True)
        header.addWidget(self.summary_label, 1)

        self.duration_label = QLabel("", self)
        self.duration_label.setStyleSheet("color: #8E8377; font-size: 10px;")
        header.addWidget(self.duration_label)

        root.addLayout(header)

        self._details_frame = QFrame(self)
        self._details_frame.setStyleSheet(
            "QFrame { background-color: #171513; border: 1px solid #2F2A25; border-radius: 6px; }"
        )
        dlayout = QVBoxLayout(self._details_frame)
        dlayout.setContentsMargins(8, 6, 8, 6)
        dlayout.setSpacing(4)

        self.args_label = QLabel("", self._details_frame)
        self.args_label.setWordWrap(True)
        self.args_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.args_label.setStyleSheet(
            "color: #C9BFA9; font-family: Consolas, 'Cascadia Mono', monospace; font-size: 11px;"
        )
        dlayout.addWidget(self.args_label)

        self.output_label = QLabel("", self._details_frame)
        self.output_label.setWordWrap(True)
        self.output_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.output_label.setStyleSheet(
            "color: #9EC59E; font-family: Consolas, 'Cascadia Mono', monospace; font-size: 11px;"
        )
        dlayout.addWidget(self.output_label)

        self._details_frame.hide()
        root.addWidget(self._details_frame)

        self.update_trace(msg)

    @property
    def expanded(self) -> bool:
        return self._expanded

    def toggle_expanded(self) -> None:
        self._expanded = not self._expanded
        self._details_frame.setVisible(self._expanded)
        self._toggle_btn.setText("▾" if self._expanded else "▸")

    def update_trace(self, msg: dict[str, Any]) -> None:
        tool_name = str(msg.get("tool_name", "") or "tool").strip()
        status = str(msg.get("status", "running") or "running").strip().lower()
        summary = str(msg.get("summary", "") or "").strip()
        args_preview = str(msg.get("args_preview", "") or "").strip()
        output_preview = str(msg.get("output_preview", "") or "").strip()
        duration_ms = msg.get("duration_ms")

        icon_map = {
            "running": ("⏳", "#E2B86B"),
            "done": ("✓", "#7FD88A"),
            "error": ("✕", "#E57373"),
            "blocked": ("⛔", "#E59866"),
        }
        icon, color = icon_map.get(status, ("•", "#A89E92"))
        self.status_label.setText(icon)
        self.status_label.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: 700;")
        self.title_label.setText(tool_name)
        self.summary_label.setText(summary or status)
        if duration_ms is not None:
            try:
                self.duration_label.setText(f"{int(duration_ms)} ms")
            except (TypeError, ValueError):
                self.duration_label.setText("")
        else:
            self.duration_label.setText("")

        if args_preview:
            self.args_label.setText(f"args: {args_preview}")
            self.args_label.show()
        else:
            self.args_label.hide()

        if output_preview:
            self.output_label.setText(f"out: {output_preview}")
            out_color = "#E58A8A" if status in ("error", "blocked") else "#9EC59E"
            self.output_label.setStyleSheet(
                f"color: {out_color}; font-family: Consolas, 'Cascadia Mono', monospace; font-size: 11px;"
            )
            self.output_label.show()
        else:
            self.output_label.hide()


class ChatInputEdit(QPlainTextEdit):
    """Multi-line chat composer: Enter sends, Shift+Enter inserts a newline, supports file drop."""

    send_requested = Signal()
    files_dropped = Signal(list)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ChatInput")
        self.setPlaceholderText("Message Kiri... (Enter to send, Shift+Enter for newline)")
        self.setTabChangesFocus(True)
        self.setAcceptDrops(True)
        self.setFixedHeight(44)
        self.textChanged.connect(self._adjust_height)

    def _adjust_height(self) -> None:
        doc = self.document()
        lines = max(1, int(doc.lineCount()))
        target = max(44, min(130, 18 + lines * 20))
        if self.height() != target:
            self.setFixedHeight(target)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: Any) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile() and u.toLocalFile()]
            if paths:
                self.files_dropped.emit(paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                event.accept()
                self.send_requested.emit()
                return
        super().keyPressEvent(event)


class DedicatedChatWindow(QMainWindow):
    """Standalone dedicated chat window synchronized over the loopback WebSocket bridge."""

    def __init__(
        self,
        ws_worker: Any | None = None,
        *,
        initial_pose: str = "chill",
        config_path: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ws_worker = ws_worker
        self._config_path = Path(config_path).resolve() if config_path is not None else None
        self._pose = initial_pose if is_valid_pose(initial_pose) else "chill"
        self._outfit: str = DEFAULT_OUTFIT
        self._personality: str = DEFAULT_PERSONALITY
        self._available_outfits: list[dict[str, Any]] = []
        self._syncing_combos: bool = False
        self._props: list[str] = []
        self._connected = False
        self._snark_locked = False
        self._auto_grounded = False
        self._privacy_mode = False
        self._focus_goal: str | None = None
        self._pinned = False
        self._thinking = False
        self._thinking_base_text = "Thinking"
        self._thinking_dots = 0
        self._journal_proc: subprocess.Popen[Any] | None = None
        self._studio_proc: subprocess.Popen[Any] | None = None
        self._assistant_name: str = "Kiri"
        self._persona_settings: dict[str, Any] = {}
        self._pending_attachments: list[str] = []

        self._state_axes: dict[str, float] = dict(_DEFAULT_STATE_AXES)
        self._state_derived: dict[str, Any] = {
            "band": "warm_chill",
            "tone_mode": "normal",
            "breath_period_ms": 4048,
            "blink_interval_ms": 5900,
        }
        self._ambient_env: dict[str, Any] = {
            "tint_name": "daylight_neutral",
            "tint_hex": "#000000",
            "tint_alpha": 0.0,
            "lamp_mode": "off",
            "posture_hint": "normal",
            "cadence_bpm": 0,
            "tinkering_active": False,
        }
        self._activity_status: dict[str, str] = {
            "kind": "idle",
            "label": "Idle",
            "detail": "",
        }
        self._mood_border_hex: str = _MOOD_HEX_COLORS.get(self._pose, "#7FA1C3")

        self._message_cards: list[ChatMessageCard] = []
        self._card_rows: list[QWidget] = []
        self._rendered_keys: set[tuple[Any, ...]] = set()
        self._approval_cards: dict[str, ApprovalCard] = {}
        self._trace_cards: dict[str, ToolTraceCard] = {}
        self._active_project_run_id: int | None = None

        self.setAcceptDrops(True)
        self.setWindowTitle(CHAT_WINDOW_TITLE)
        ico_path = ASSETS_DIR / "desktop_friend.ico"
        fallback_icon = ASSETS_DIR / "chill.png"
        if ico_path.is_file():
            self.setWindowIcon(QIcon(str(ico_path)))
        elif fallback_icon.is_file():
            self.setWindowIcon(QIcon(str(fallback_icon)))
        self.resize(580, 740)
        self.setMinimumSize(440, 480)
        self.setStyleSheet(_CHAT_STYLESHEET)

        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header
        self._header = QFrame(central)
        self._header.setObjectName("ChatHeader")
        hlayout = QHBoxLayout(self._header)
        hlayout.setContentsMargins(12, 10, 12, 10)
        hlayout.setSpacing(10)

        self._mini_rig = MiniRigPortrait(self._header)
        self._avatar_widget = self._mini_rig
        hlayout.addWidget(self._mini_rig)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(3)

        title_top = QHBoxLayout()
        title_top.setContentsMargins(0, 0, 0, 0)
        title_top.setSpacing(6)

        self._title_label = QLabel("Kiri", self._header)
        self._title_label.setObjectName("HeaderTitle")
        title_top.addWidget(self._title_label)

        self._activity_pill = QLabel("Idle", self._header)
        self._activity_pill.setObjectName("ActivityStatusPill")
        title_top.addWidget(self._activity_pill)

        self._mood_band_label = QLabel("warm_chill · normal", self._header)
        self._mood_band_label.setObjectName("MoodBandPill")
        title_top.addWidget(self._mood_band_label)
        title_top.addStretch(1)
        title_col.addLayout(title_top)

        self._status_label = QLabel("Connecting...", self._header)
        self._status_label.setObjectName("HeaderStatus")
        title_col.addWidget(self._status_label)

        # Compact 5-axis mood strip
        self._mood_strip = QFrame(self._header)
        self._mood_strip.setObjectName("MoodStrip")
        strip_layout = QHBoxLayout(self._mood_strip)
        strip_layout.setContentsMargins(6, 2, 6, 2)
        strip_layout.setSpacing(8)
        self._mood_axis_labels: dict[str, QLabel] = {}
        self._mood_axis_fills: dict[str, QFrame] = {}
        for axis_key, short_lbl, full_lbl, accent_hex in _AXIS_META:
            axis_box = QHBoxLayout()
            axis_box.setContentsMargins(0, 0, 0, 0)
            axis_box.setSpacing(3)
            lbl = QLabel(short_lbl, self._mood_strip)
            lbl.setStyleSheet("color: #A89E92; font-size: 9px; font-weight: 600;")
            lbl.setToolTip(full_lbl)
            axis_box.addWidget(lbl)

            track = QFrame(self._mood_strip)
            track.setFixedSize(26, 5)
            track.setStyleSheet("background-color: #2D2824; border-radius: 2px;")
            fill = QFrame(track)
            fill.setGeometry(0, 0, 14, 5)
            fill.setStyleSheet(f"background-color: {accent_hex}; border-radius: 2px;")
            axis_box.addWidget(track)

            self._mood_axis_labels[axis_key] = lbl
            self._mood_axis_fills[axis_key] = fill
            strip_layout.addLayout(axis_box)
        strip_layout.addStretch(1)
        title_col.addWidget(self._mood_strip)

        hlayout.addLayout(title_col, 1)

        btn_col = QHBoxLayout()
        btn_col.setContentsMargins(0, 0, 0, 0)
        btn_col.setSpacing(5)

        self._outfit_combo = QComboBox(self._header)
        self._outfit_combo.setObjectName("HeaderCombo")
        self._outfit_combo.setToolTip("Switch Kiri's outfit")
        self._populate_outfit_combo(
            [
                {"id": oid, "label": oid.replace("_", " ").title()}
                for oid in ("casual", "office", "maid", "school", "home", "furry", "casual_bust")
            ]
        )
        self._outfit_combo.currentIndexChanged.connect(self._on_outfit_combo_changed)
        btn_col.addWidget(self._outfit_combo)

        self._personality_combo = QComboBox(self._header)
        self._personality_combo.setObjectName("HeaderCombo")
        self._personality_combo.setToolTip("Switch Kiri's personality")
        for pid in VALID_PERSONALITIES:
            self._personality_combo.addItem(PERSONALITY_LABELS.get(pid, pid.title()), pid)
        self._personality_combo.currentIndexChanged.connect(self._on_personality_combo_changed)
        btn_col.addWidget(self._personality_combo)

        self._snark_btn = QPushButton("Chill", self._header)
        self._snark_btn.setObjectName("ChillToggleBtn")
        self._snark_btn.setCheckable(True)
        self._snark_btn.setToolTip("Toggle Rough Day / Chill Mode (0% Snark)")
        self._snark_btn.clicked.connect(self._on_snark_toggled)
        btn_col.addWidget(self._snark_btn)

        self._privacy_btn = QPushButton("Local Only", self._header)
        self._privacy_btn.setObjectName("PrivacyToggleBtn")
        self._privacy_btn.setCheckable(True)
        self._privacy_btn.setToolTip("Toggle Privacy Mode (Local Ollama only)")
        self._privacy_btn.clicked.connect(self._on_privacy_toggled)
        btn_col.addWidget(self._privacy_btn)

        self._journal_btn = QPushButton("Journal", self._header)
        self._journal_btn.setObjectName("JournalButton")
        self._journal_btn.setToolTip("Open Kiri's Journal & Memory Viewer")
        self._journal_btn.clicked.connect(self.open_journal)
        btn_col.addWidget(self._journal_btn)

        self._studio_btn = QPushButton("Studio", self._header)
        self._studio_btn.setObjectName("StudioButton")
        self._studio_btn.setToolTip("Open Persona & Agent Settings Studio")
        self._studio_btn.clicked.connect(self.open_studio)
        btn_col.addWidget(self._studio_btn)

        self._pin_btn = QPushButton("Pin", self._header)
        self._pin_btn.setCheckable(True)
        self._pin_btn.setToolTip("Keep chat window on top")
        self._pin_btn.clicked.connect(self._on_pin_toggled)
        btn_col.addWidget(self._pin_btn)

        self._clear_btn = QPushButton("Clear", self._header)
        self._clear_btn.setToolTip("Clear chat history")
        self._clear_btn.clicked.connect(self._on_clear_clicked)
        btn_col.addWidget(self._clear_btn)

        hlayout.addLayout(btn_col)
        root.addWidget(self._header)

        # Compact project progress bar (shown only while a background project run is active)
        self._project_bar = QFrame(central)
        self._project_bar.setObjectName("ProjectProgressBar")
        pbar_layout = QHBoxLayout(self._project_bar)
        pbar_layout.setContentsMargins(12, 5, 12, 5)
        pbar_layout.setSpacing(8)
        self._project_progress_label = QLabel("", self._project_bar)
        self._project_progress_label.setObjectName("ProjectProgressLabel")
        pbar_layout.addWidget(self._project_progress_label, 1)
        self._project_cancel_btn = QPushButton("Cancel Run", self._project_bar)
        self._project_cancel_btn.setObjectName("DangerButton")
        self._project_cancel_btn.setToolTip("Cancel the active background project run (does not cancel chat)")
        self._project_cancel_btn.clicked.connect(self._on_project_cancel_clicked)
        pbar_layout.addWidget(self._project_cancel_btn)
        self._project_bar.hide()
        root.addWidget(self._project_bar)

        # Scrollable transcript
        self._scroll = QScrollArea(central)
        self._scroll.setObjectName("ChatScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._transcript_widget = QWidget(self._scroll)
        self._transcript_widget.setObjectName("TranscriptContainer")
        self._transcript_layout = QVBoxLayout(self._transcript_widget)
        self._transcript_layout.setContentsMargins(14, 14, 14, 14)
        self._transcript_layout.setSpacing(10)

        self._empty_label = QLabel(
            "Start a conversation with Kiri.\n"
            "Use Screen to share your active window, Deep Tutor for longer technical help, or Copy on any reply.",
            self._transcript_widget,
        )
        self._empty_label.setObjectName("EmptyHintLabel")
        self._empty_label.setWordWrap(True)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._transcript_layout.addWidget(self._empty_label)
        self._transcript_layout.addStretch(1)

        # Thinking indicator bar (shown only while generating)
        self._thinking_frame = QFrame(self._transcript_widget)
        self._thinking_frame.setObjectName("ThinkingCard")
        trow = QHBoxLayout(self._thinking_frame)
        trow.setContentsMargins(12, 8, 10, 8)
        trow.setSpacing(8)
        self._thinking_label = QLabel("Thinking...", self._thinking_frame)
        self._thinking_label.setObjectName("ThinkingLabel")
        trow.addWidget(self._thinking_label, 1)
        self._stop_btn = QPushButton("Stop", self._thinking_frame)
        self._stop_btn.setObjectName("DangerButton")
        self._stop_btn.clicked.connect(self._on_stop_clicked)
        trow.addWidget(self._stop_btn)
        self._thinking_frame.hide()
        self._transcript_layout.addWidget(self._thinking_frame)

        self._scroll.setWidget(self._transcript_widget)
        root.addWidget(self._scroll, 1)

        # Composer
        self._composer = QFrame(central)
        self._composer.setObjectName("ComposerFrame")
        clayout = QVBoxLayout(self._composer)
        clayout.setContentsMargins(12, 10, 12, 12)
        clayout.setSpacing(8)

        self._attach_strip = QFrame(self._composer)
        self._attach_strip.setObjectName("AttachmentStrip")
        self._attach_layout = QHBoxLayout(self._attach_strip)
        self._attach_layout.setContentsMargins(0, 0, 0, 0)
        self._attach_layout.setSpacing(6)
        self._attach_strip.hide()
        clayout.addWidget(self._attach_strip)

        self._input = ChatInputEdit(self._composer)
        self._input.send_requested.connect(self.send_current_input)
        self._input.files_dropped.connect(self.add_attachments)
        clayout.addWidget(self._input)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)

        self._attach_btn = QPushButton("+", self._composer)
        self._attach_btn.setFixedWidth(30)
        self._attach_btn.setToolTip("Attach files or images (or drag & drop into chat)")
        self._attach_btn.clicked.connect(self._on_attach_clicked)
        btn_row.addWidget(self._attach_btn)

        self._vision_btn = QPushButton("Screen", self._composer)
        self._vision_btn.setCheckable(True)
        self._vision_btn.setToolTip("Include active window/screen snapshot with this message")
        btn_row.addWidget(self._vision_btn)

        self._tutor_btn = QPushButton("Deep Tutor", self._composer)
        self._tutor_btn.setCheckable(True)
        self._tutor_btn.setToolTip("Force deep tutor reasoning mode")
        btn_row.addWidget(self._tutor_btn)

        btn_row.addStretch(1)

        self._composer_stop_btn = QPushButton("Stop", self._composer)
        self._composer_stop_btn.setObjectName("DangerButton")
        self._composer_stop_btn.setToolTip("Cancel active reply & abort GUI actions")
        self._composer_stop_btn.clicked.connect(self._on_stop_clicked)
        self._composer_stop_btn.hide()
        btn_row.addWidget(self._composer_stop_btn)

        self._send_btn = QPushButton("Send", self._composer)
        self._send_btn.setObjectName("PrimaryButton")
        self._send_btn.clicked.connect(self.send_current_input)
        btn_row.addWidget(self._send_btn)
        clayout.addLayout(btn_row)

        root.addWidget(self._composer)

        self._thinking_timer = QTimer(self)
        self._thinking_timer.setInterval(350)
        self._thinking_timer.timeout.connect(self._on_thinking_tick)

        self._update_mood_strip()
        self._update_activity_pill()
        self._apply_mood_theme()
        self._update_avatar_pixmap()
        self._update_status_label()
        self._update_input_placeholder()

        if self._ws_worker is not None:
            self._connect_worker(self._ws_worker)

    def _connect_worker(self, worker: Any) -> None:
        worker.connected.connect(self._on_ws_connected)
        worker.disconnected.connect(self._on_ws_disconnected)
        worker.sync_received.connect(self._on_sync_msg)
        worker.pose_received.connect(self._on_pose_msg)
        if hasattr(worker, "props_received"):
            worker.props_received.connect(self._on_props_msg)
        if hasattr(worker, "inner_state_received"):
            worker.inner_state_received.connect(self._on_inner_state_msg)
        if hasattr(worker, "ambient_env_received"):
            worker.ambient_env_received.connect(self._on_ambient_env_msg)
        if hasattr(worker, "activity_status_received"):
            worker.activity_status_received.connect(self._on_activity_status_msg)
        if hasattr(worker, "auto_grounded_received"):
            worker.auto_grounded_received.connect(self._on_auto_grounded_msg)
        if hasattr(worker, "outfit_received"):
            worker.outfit_received.connect(self._on_outfit_msg)
        if hasattr(worker, "personality_received"):
            worker.personality_received.connect(self._on_personality_msg)
        worker.chat_message_received.connect(self._on_chat_message_msg)
        worker.chat_history_received.connect(self._on_chat_history_msg)
        worker.chat_status_received.connect(self._on_chat_status_msg)
        worker.chat_cleared_received.connect(self._on_chat_cleared_msg)
        if hasattr(worker, "approval_request_received"):
            worker.approval_request_received.connect(self._on_approval_request_msg)
        if hasattr(worker, "approval_resolved_received"):
            worker.approval_resolved_received.connect(self._on_approval_resolved_msg)
        if hasattr(worker, "project_progress_received"):
            worker.project_progress_received.connect(self._on_project_progress_msg)
        if hasattr(worker, "tool_trace_received"):
            worker.tool_trace_received.connect(self._on_tool_trace_msg)
        if hasattr(worker, "persona_settings_received"):
            worker.persona_settings_received.connect(self._on_persona_settings_msg)
        worker.shutdown_received.connect(self._on_shutdown_msg)

    def _is_grounded(self) -> bool:
        tone = str(self._state_derived.get("tone_mode", "normal")).strip().lower()
        return bool(self._snark_locked or self._auto_grounded or tone == "grounded")

    def _apply_mood_theme(self) -> None:
        grounded = self._is_grounded()
        warmth = self._state_axes.get("warmth", 0.5)
        energy = self._state_axes.get("energy", 0.72)
        border_hex = _modulate_mood_color(
            self._pose,
            warmth=warmth,
            energy=energy,
            grounded=grounded,
        )
        self._mood_border_hex = border_hex

        lamp_mode = str(self._ambient_env.get("lamp_mode", "off")).strip().lower()
        if lamp_mode == "warm_amber":
            header_bg = (
                "qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                "stop:0 rgba(255, 184, 108, 0.10), stop:1 #23201D)"
            )
        elif lamp_mode == "warm_room":
            header_bg = (
                "qlineargradient(x1:0, y1:0, x2:0, y2:1, "
                "stop:0 rgba(255, 158, 100, 0.08), stop:1 #23201D)"
            )
        else:
            header_bg = "#23201D"

        self._header.setStyleSheet(
            f"QFrame#ChatHeader {{ background: {header_bg}; border-bottom: 1px solid {border_hex}; }}"
        )
        self._composer.setStyleSheet(
            f"QFrame#ComposerFrame {{ background-color: #23201D; border-top: 1px solid {border_hex}; }}"
        )
        self._input.setStyleSheet(
            f"QPlainTextEdit#ChatInput {{ background-color: #1A1816; color: #F2ECE4; "
            f"border: 1px solid #35302B; border-radius: 8px; padding: 8px 10px; }}"
            f"QPlainTextEdit#ChatInput:focus {{ border-color: {border_hex}; }}"
        )

    def _update_avatar_pixmap(self) -> None:
        self._mini_rig.update_state(
            pose=self._pose,
            outfit=self._outfit,
            props=self._props,
            tint_hex=str(self._ambient_env.get("tint_hex", "#000000")),
            tint_alpha=float(self._ambient_env.get("tint_alpha", 0.0) or 0.0),
            lamp_mode=str(self._ambient_env.get("lamp_mode", "off")),
            border_hex=self._mood_border_hex,
            grounded=self._is_grounded(),
        )

    def _update_mood_strip(self) -> None:
        grounded = self._is_grounded()
        tone_mode = "grounded" if grounded else str(self._state_derived.get("tone_mode", "normal"))
        band = "grounded_steady" if grounded else str(self._state_derived.get("band", "warm_chill"))
        self._mood_band_label.setText(f"{band} · {tone_mode}")
        if grounded:
            self._mood_band_label.setStyleSheet(
                "background-color: #1F342C; color: #DDF3E8; border: 1px solid #88B89E; "
                "border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
            )
        else:
            self._mood_band_label.setStyleSheet(
                "background-color: #2B2622; color: #D9CBB9; border: 1px solid #3E3832; "
                "border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
            )

        tooltip_parts: list[str] = []
        for axis_key, _short_lbl, full_lbl, accent_hex in _AXIS_META:
            val = _clamp_axis(self._state_axes.get(axis_key), _DEFAULT_STATE_AXES[axis_key])
            pct = int(round(val * 100))
            fill = self._mood_axis_fills.get(axis_key)
            if fill is not None:
                width = max(2, min(26, round(26 * val)))
                fill.setGeometry(0, 0, width, 5)
                fill.setStyleSheet(f"background-color: {accent_hex}; border-radius: 2px;")
            lbl = self._mood_axis_labels.get(axis_key)
            if lbl is not None:
                lbl.setToolTip(f"{full_lbl}: {pct}%")
            tooltip_parts.append(f"{full_lbl}: {pct}%")
        tooltip_parts.append(f"band: {band}")
        tooltip_parts.append(f"tone: {tone_mode}")
        base_tooltip = " | ".join(tooltip_parts)
        affect_summary = _format_affect_summary(self._state_derived.get("affect_summary"))
        if affect_summary:
            self._mood_strip.setToolTip(f"{base_tooltip}\n{affect_summary}")
        else:
            self._mood_strip.setToolTip(base_tooltip)

    def _update_activity_pill(self) -> None:
        kind = str(self._activity_status.get("kind", "idle") or "idle").strip().lower()
        if kind not in _VALID_ACTIVITY_KINDS:
            kind = "idle"
        default_label, fg, bg, border = _ACTIVITY_PILL_STYLES[kind]
        label = str(self._activity_status.get("label", "") or "").strip() or default_label
        detail = str(self._activity_status.get("detail", "") or "").strip()
        self._activity_pill.setText(label)
        self._activity_pill.setProperty("activityKind", kind)
        self._activity_pill.setStyleSheet(
            f"QLabel#ActivityStatusPill {{ background-color: {bg}; color: {fg}; "
            f"border: 1px solid {border}; border-radius: 5px; padding: 1px 7px; "
            f"font-size: 10px; font-weight: 600; }}"
        )
        self._activity_pill.setToolTip(detail or f"Activity: {label} ({kind})")

    def _update_status_label(self) -> None:
        parts = ["Connected" if self._connected else "Connecting...", self._pose]
        if self._personality != DEFAULT_PERSONALITY:
            parts.append(PERSONALITY_LABELS.get(self._personality, self._personality))
        if self._outfit != DEFAULT_OUTFIT:
            parts.append(f"outfit: {self._outfit}")
        if self._snark_locked:
            parts.append("0% snark")
        elif self._auto_grounded:
            parts.append("auto-grounded")
        if self._privacy_mode:
            parts.append("local Ollama")
        if self._focus_goal:
            parts.append(f"focus: {self._focus_goal}")
        lamp_mode = str(self._ambient_env.get("lamp_mode", "off")).strip().lower()
        if lamp_mode == "warm_amber":
            parts.append("amber lamp")
        elif lamp_mode == "warm_room":
            parts.append("warm glow")
        elif lamp_mode == "dim":
            parts.append("dim battery")
        self._status_label.setText("  ·  ".join(parts))

    def _update_input_placeholder(self) -> None:
        name = self._assistant_name or "Kiri"
        if self._privacy_mode:
            self._input.setPlaceholderText(
                f"Message {name} (Local Ollama only)... (Enter to send, Shift+Enter for newline)"
            )
        else:
            self._input.setPlaceholderText(
                f"Message {name}... (Enter to send, Shift+Enter for newline)"
            )

    def _scroll_to_bottom(self) -> None:
        QTimer.singleShot(0, self._apply_scroll_bottom)

    def _apply_scroll_bottom(self) -> None:
        sb = self._scroll.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def _clear_cards_only(self) -> None:
        for card in self._approval_cards.values():
            card._countdown_timer.stop()
        self._approval_cards.clear()
        self._trace_cards.clear()
        for row_widget in self._card_rows:
            self._transcript_layout.removeWidget(row_widget)
            row_widget.deleteLater()
        self._card_rows.clear()
        self._message_cards.clear()
        self._rendered_keys.clear()
        self._empty_label.setVisible(True)

    def _msg_dedupe_key(self, msg: dict[str, Any]) -> tuple[Any, ...]:
        msg_id = msg.get("id")
        if msg_id is not None:
            return ("id", int(msg_id))
        ts_val = msg.get("ts")
        ts_round = round(float(ts_val), 3) if ts_val is not None else None
        return ("sig", str(msg.get("role", "")), str(msg.get("text", "")).strip(), ts_round)

    def append_message_card(self, msg: dict[str, Any]) -> ChatMessageCard | None:
        text = str(msg.get("text", "")).strip()
        if not text:
            return None
        key = self._msg_dedupe_key(msg)
        if key in self._rendered_keys:
            return None
        self._rendered_keys.add(key)

        self._empty_label.setVisible(False)
        row_widget = QWidget(self._transcript_widget)
        row_widget.setStyleSheet("background: transparent;")
        row_layout = QHBoxLayout(row_widget)
        if str(msg.get("role", "assistant")).strip().lower() == "user":
            row_layout.setContentsMargins(44, 0, 0, 0)
        else:
            row_layout.setContentsMargins(0, 0, 24, 0)
        row_layout.setSpacing(0)

        card = ChatMessageCard(
            msg,
            parent=row_widget,
            warmth=self._state_axes.get("warmth", 0.5),
            energy=self._state_axes.get("energy", 0.72),
            grounded=self._is_grounded(),
        )
        row_layout.addWidget(card)
        self._card_rows.append(row_widget)
        self._message_cards.append(card)
        # Insert right before the trailing stretch + thinking card.
        insert_idx = max(1, self._transcript_layout.count() - 2)
        self._transcript_layout.insertWidget(insert_idx, row_widget)
        self._scroll_to_bottom()
        return card

    def append_approval_card(self, msg: dict[str, Any]) -> ApprovalCard | None:
        approval_id = str(msg.get("approval_id", "") or "").strip()
        if not approval_id:
            return None
        existing = self._approval_cards.get(approval_id)
        if existing is not None:
            if not existing.resolved:
                try:
                    existing.set_remaining_seconds(float(msg.get("expires_in_s", 90.0)))
                except (TypeError, ValueError):
                    pass
            return existing

        self._empty_label.setVisible(False)
        row_widget = QWidget(self._transcript_widget)
        row_widget.setStyleSheet("background: transparent;")
        row_layout = QHBoxLayout(row_widget)
        row_layout.setContentsMargins(0, 0, 24, 0)
        row_layout.setSpacing(0)

        card = ApprovalCard(
            msg,
            on_decide=self._send_approval_decision,
            parent=row_widget,
        )
        row_layout.addWidget(card)
        self._card_rows.append(row_widget)
        self._approval_cards[approval_id] = card
        insert_idx = max(1, self._transcript_layout.count() - 2)
        self._transcript_layout.insertWidget(insert_idx, row_widget)
        self._scroll_to_bottom()
        return card

    def append_or_update_tool_trace(self, msg: dict[str, Any]) -> ToolTraceCard | None:
        trace_id = str(msg.get("trace_id", "") or "").strip()
        if not trace_id:
            return None
        existing = self._trace_cards.get(trace_id)
        if existing is not None:
            existing.update_trace(msg)
            self._scroll_to_bottom()
            return existing

        self._empty_label.setVisible(False)
        row_widget = QWidget(self._transcript_widget)
        row_widget.setStyleSheet("background: transparent;")
        row_layout = QHBoxLayout(row_widget)
        row_layout.setContentsMargins(0, 0, 24, 0)
        row_layout.setSpacing(0)

        card = ToolTraceCard(msg, parent=row_widget)
        row_layout.addWidget(card)
        self._card_rows.append(row_widget)
        self._trace_cards[trace_id] = card
        insert_idx = max(1, self._transcript_layout.count() - 2)
        self._transcript_layout.insertWidget(insert_idx, row_widget)
        self._scroll_to_bottom()
        return card

    def _send_approval_decision(self, approval_id: str, decision: str) -> bool:
        if self._ws_worker is None:
            return False
        return bool(
            self._ws_worker.send(
                msg_approval_response(approval_id=approval_id, decision=decision)
            )
        )

    def _clear_project_progress(self) -> None:
        self._active_project_run_id = None
        self._project_progress_label.setText("")
        self._project_cancel_btn.setEnabled(True)
        self._project_bar.hide()

    def _on_project_cancel_clicked(self) -> None:
        rid = self._active_project_run_id
        if rid is None or rid <= 0 or self._ws_worker is None:
            return
        if self._ws_worker.send(msg_project_cancel(run_id=rid)):
            self._project_cancel_btn.setEnabled(False)

    def set_thinking_status(self, status: str, detail: str = "") -> None:
        norm = str(status or "idle").strip().lower()
        if norm == "thinking":
            clean_detail = str(detail or "Thinking...").strip() or "Thinking..."
            self._thinking_base_text = clean_detail.rstrip(".")
            self._thinking = True
            self._thinking_dots = 0
            self._thinking_label.setText(f"{self._thinking_base_text}...")
            self._thinking_frame.show()
            self._composer_stop_btn.show()
            if not self._thinking_timer.isActive():
                self._thinking_timer.start()
            self._scroll_to_bottom()
        else:
            self._thinking = False
            self._thinking_timer.stop()
            self._thinking_frame.hide()
            self._composer_stop_btn.hide()

    def _on_thinking_tick(self) -> None:
        if not self._thinking:
            self._thinking_timer.stop()
            return
        self._thinking_dots = (self._thinking_dots % 3) + 1
        self._thinking_label.setText(f"{self._thinking_base_text}{'.' * self._thinking_dots}")

    def open_journal(self) -> bool:
        """Launch Kiri's Journal (detached ui/memory_viewer.py --tab journal) with single-instance guard."""
        if self._journal_proc is not None and self._journal_proc.poll() is None:
            return False
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "ui" / "memory_viewer.py"),
            "--tab",
            "journal",
        ]
        if self._config_path is not None:
            cmd.extend(["--config", str(self._config_path)])
        try:
            self._journal_proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT))
            return True
        except OSError:
            self._journal_proc = None
            return False

    def open_studio(self) -> bool:
        """Launch Persona & Agent Settings Studio (single-instance guard)."""
        if self._studio_proc is not None and self._studio_proc.poll() is None:
            return False
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "ui" / "settings_studio.py"),
        ]
        if self._config_path is not None:
            cmd.extend(["--config", str(self._config_path)])
        try:
            self._studio_proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT))
            return True
        except OSError:
            self._studio_proc = None
            return False

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: Any) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile() and u.toLocalFile()]
            if paths:
                self.add_attachments(paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def add_attachments(self, paths: list[str]) -> None:
        changed = False
        for raw in paths:
            p = str(raw or "").strip()
            if p and p not in self._pending_attachments:
                self._pending_attachments.append(p)
                changed = True
        if changed:
            self._refresh_attachment_strip()

    def _remove_attachment(self, path: str) -> None:
        if path in self._pending_attachments:
            self._pending_attachments.remove(path)
            self._refresh_attachment_strip()

    def _refresh_attachment_strip(self) -> None:
        while self._attach_layout.count():
            item = self._attach_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not self._pending_attachments:
            self._attach_strip.hide()
            return
        for p in self._pending_attachments:
            name = Path(p).name or p
            chip = QFrame(self._attach_strip)
            chip.setStyleSheet(
                "QFrame { background-color: #2E2924; border: 1px solid #4A423A; border-radius: 6px; }"
            )
            cl = QHBoxLayout(chip)
            cl.setContentsMargins(6, 2, 4, 2)
            cl.setSpacing(4)
            lbl = QLabel(name, chip)
            lbl.setToolTip(p)
            lbl.setStyleSheet("color: #E6DDD3; font-size: 11px;")
            cl.addWidget(lbl)
            rm = QPushButton("×", chip)
            rm.setFixedSize(16, 16)
            rm.setStyleSheet(
                "QPushButton { background: transparent; border: none; color: #C2B6A8; font-weight: 700; padding: 0; }"
            )
            rm.clicked.connect(lambda _checked=False, target=p: self._remove_attachment(target))
            cl.addWidget(rm)
            self._attach_layout.addWidget(chip)
        self._attach_layout.addStretch(1)
        self._attach_strip.show()

    def _on_attach_clicked(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Attach files or images")
        if files:
            self.add_attachments(files)

    def send_current_input(self) -> bool:
        text = self._input.toPlainText().strip()
        attachments = list(self._pending_attachments)
        if not text and not attachments:
            return False
        include_vision = self._vision_btn.isChecked()
        mode = "tutor" if self._tutor_btn.isChecked() else "auto"
        if self._ws_worker is not None:
            sent = self._ws_worker.send(
                msg_chat_send(
                    text=text,
                    include_vision=include_vision,
                    mode=mode,
                    attachments=attachments if attachments else None,
                )
            )
            if not sent:
                self._status_label.setText("Not connected yet — message not sent")
                return False
        self._input.clear()
        self._pending_attachments.clear()
        self._refresh_attachment_strip()
        self._vision_btn.setChecked(False)
        return True

    def _populate_outfit_combo(self, outfits: list[dict[str, Any]]) -> None:
        self._syncing_combos = True
        try:
            self._outfit_combo.clear()
            for item in outfits:
                oid = sanitize_outfit_id(str(item.get("id", "")))
                label = str(item.get("label", oid.replace("_", " ").title())).strip()
                self._outfit_combo.addItem(label, oid)
            idx = self._outfit_combo.findData(self._outfit)
            if idx < 0 and self._outfit:
                self._outfit_combo.addItem(self._outfit.replace("_", " ").title(), self._outfit)
                idx = self._outfit_combo.findData(self._outfit)
            if idx >= 0:
                self._outfit_combo.setCurrentIndex(idx)
        finally:
            self._syncing_combos = False

    def _sync_combo_selection(self, combo: QComboBox, value: str) -> None:
        self._syncing_combos = True
        try:
            idx = combo.findData(value)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        finally:
            self._syncing_combos = False

    def _on_outfit_combo_changed(self, idx: int) -> None:
        if self._syncing_combos or idx < 0:
            return
        oid = sanitize_outfit_id(str(self._outfit_combo.itemData(idx) or ""))
        if oid == self._outfit:
            return
        self._outfit = oid
        self._update_avatar_pixmap()
        self._update_status_label()
        if self._ws_worker is not None:
            self._ws_worker.send(msg_request_outfit(oid, reason="chat_window"))

    def _on_personality_combo_changed(self, idx: int) -> None:
        if self._syncing_combos or idx < 0:
            return
        pid = str(self._personality_combo.itemData(idx) or DEFAULT_PERSONALITY).strip().lower()
        if not is_valid_personality(pid) or pid == self._personality:
            return
        self._personality = pid
        self._update_status_label()
        if self._ws_worker is not None:
            self._ws_worker.send(msg_request_personality(pid, reason="chat_window"))

    def _on_snark_toggled(self, checked: bool) -> None:
        self._snark_locked = bool(checked)
        self._update_mood_strip()
        self._apply_mood_theme()
        self._update_avatar_pixmap()
        self._update_status_label()
        if self._ws_worker is not None:
            self._ws_worker.send(msg_toggle_snark_lock(locked=self._snark_locked, reason="chat_window"))

    def _on_privacy_toggled(self, checked: bool) -> None:
        self._privacy_mode = bool(checked)
        self._update_status_label()
        self._update_input_placeholder()
        if self._ws_worker is not None:
            self._ws_worker.send(msg_toggle_privacy_mode(enabled=self._privacy_mode, reason="chat_window"))

    def _on_pin_toggled(self, checked: bool) -> None:
        self._pinned = bool(checked)
        was_visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._pinned)
        if was_visible:
            self.show()
            self.raise_()

    def _on_clear_clicked(self) -> None:
        self._clear_cards_only()
        self.set_thinking_status("idle", "")
        if self._ws_worker is not None:
            self._ws_worker.send(msg_chat_clear())

    def _on_stop_clicked(self) -> None:
        self.set_thinking_status("cancelled", "")
        if self._ws_worker is not None:
            self._ws_worker.send(msg_chat_cancel())

    def _on_ws_connected(self) -> None:
        self._connected = True
        self._update_status_label()

    def _on_ws_disconnected(self) -> None:
        self._connected = False
        self.set_thinking_status("idle", "")
        self._clear_project_progress()
        self._update_status_label()

    def _apply_inner_state_payload(self, state_payload: dict[str, Any]) -> None:
        axes = state_payload.get("axes") if isinstance(state_payload.get("axes"), dict) else state_payload
        if isinstance(axes, dict):
            for key, default_val in _DEFAULT_STATE_AXES.items():
                if key in axes:
                    self._state_axes[key] = _clamp_axis(axes[key], default_val)
        derived = state_payload.get("derived")
        if isinstance(derived, dict):
            for key in ("band", "tone_mode", "breath_period_ms", "blink_interval_ms", "affect_summary"):
                if key in derived:
                    self._state_derived[key] = derived[key]

    def _apply_ambient_env_payload(self, amb: dict[str, Any]) -> None:
        for key in (
            "tint_name",
            "tint_hex",
            "tint_alpha",
            "lamp_mode",
            "posture_hint",
            "cadence_bpm",
            "tinkering_active",
        ):
            if key in amb:
                self._ambient_env[key] = amb[key]

    def _apply_activity_status_payload(self, act: dict[str, Any]) -> None:
        kind = str(act.get("kind", "idle") or "idle").strip().lower()
        if kind not in _VALID_ACTIVITY_KINDS:
            kind = "idle"
        default_label = _ACTIVITY_PILL_STYLES[kind][0]
        label = str(act.get("label", "") or "").strip() or default_label
        detail = str(act.get("detail", "") or "").strip()
        self._activity_status = {"kind": kind, "label": label, "detail": detail}

    def _on_sync_msg(self, msg: dict[str, Any]) -> None:
        pose = str(msg.get("pose", self._pose))
        if is_valid_pose(pose):
            self._pose = pose
        if "props" in msg:
            self._props = _normalize_chat_props(msg.get("props"))
        if "snark_locked" in msg:
            self._snark_locked = bool(msg["snark_locked"])
            self._snark_btn.setChecked(self._snark_locked)
        if "auto_grounded" in msg:
            self._auto_grounded = bool(msg["auto_grounded"])
        if "privacy_mode" in msg:
            self._privacy_mode = bool(msg["privacy_mode"])
            self._privacy_btn.setChecked(self._privacy_mode)
            self._update_input_placeholder()
        if "active_contract" in msg:
            contract = msg["active_contract"]
            self._focus_goal = str(contract.get("goal", "")).strip() if isinstance(contract, dict) else None
            if not self._focus_goal:
                self._focus_goal = None
        if isinstance(msg.get("available_outfits"), list) and msg["available_outfits"]:
            self._available_outfits = [dict(x) for x in msg["available_outfits"] if isinstance(x, dict)]
            self._populate_outfit_combo(self._available_outfits)
        if "outfit" in msg:
            self._outfit = sanitize_outfit_id(str(msg.get("outfit", DEFAULT_OUTFIT)))
            self._sync_combo_selection(self._outfit_combo, self._outfit)
        if "personality" in msg:
            p_val = str(msg.get("personality", DEFAULT_PERSONALITY) or DEFAULT_PERSONALITY).strip().lower()
            if p_val:
                self._personality = p_val
                if self._personality_combo.findData(p_val) < 0:
                    self._personality_combo.addItem(PERSONALITY_LABELS.get(p_val, p_val.replace("_", " ").title()), p_val)
                self._sync_combo_selection(self._personality_combo, p_val)
        ps = msg.get("persona_settings")
        if isinstance(ps, dict):
            self._apply_persona_settings_payload(ps)
        sv = msg.get("state_vector")
        if isinstance(sv, dict):
            self._apply_inner_state_payload(sv)
        amb = msg.get("ambient_env")
        if isinstance(amb, dict):
            self._apply_ambient_env_payload(amb)
        act = msg.get("activity_status")
        if isinstance(act, dict):
            self._apply_activity_status_payload(act)

        self._update_mood_strip()
        self._update_activity_pill()
        self._apply_mood_theme()
        self._update_avatar_pixmap()
        self._update_status_label()

    def _on_pose_msg(self, msg: dict[str, Any]) -> None:
        pose = str(msg.get("pose", ""))
        if is_valid_pose(pose) and pose != self._pose:
            self._pose = pose
            self._apply_mood_theme()
            self._update_avatar_pixmap()
            self._update_status_label()

    def _on_props_msg(self, msg: dict[str, Any]) -> None:
        self._props = _normalize_chat_props(msg.get("props", []))
        self._update_avatar_pixmap()

    def _on_inner_state_msg(self, msg: dict[str, Any]) -> None:
        self._apply_inner_state_payload(msg)
        self._update_mood_strip()
        self._apply_mood_theme()
        self._update_avatar_pixmap()

    def _on_ambient_env_msg(self, msg: dict[str, Any]) -> None:
        amb = msg.get("ambient_env") if isinstance(msg.get("ambient_env"), dict) else msg
        if isinstance(amb, dict):
            self._apply_ambient_env_payload(amb)
            self._apply_mood_theme()
            self._update_avatar_pixmap()
            self._update_status_label()

    def _on_activity_status_msg(self, msg: dict[str, Any]) -> None:
        self._apply_activity_status_payload(msg)
        self._update_activity_pill()

    def _on_auto_grounded_msg(self, msg: dict[str, Any]) -> None:
        raw = msg.get("active", msg.get("auto_grounded", False))
        self._auto_grounded = bool(raw)
        self._update_mood_strip()
        self._apply_mood_theme()
        self._update_avatar_pixmap()
        self._update_status_label()

    def _on_outfit_msg(self, msg: dict[str, Any]) -> None:
        if isinstance(msg.get("available_outfits"), list) and msg["available_outfits"]:
            self._available_outfits = [dict(x) for x in msg["available_outfits"] if isinstance(x, dict)]
            self._populate_outfit_combo(self._available_outfits)
        if "outfit" in msg:
            self._outfit = sanitize_outfit_id(str(msg.get("outfit", DEFAULT_OUTFIT)))
            self._sync_combo_selection(self._outfit_combo, self._outfit)
            self._update_avatar_pixmap()
            self._update_status_label()

    def _apply_persona_settings_payload(self, ps: dict[str, Any]) -> None:
        self._persona_settings = dict(ps)
        name = str(ps.get("assistant_name", "") or "").strip()
        if name:
            self._assistant_name = name
            self._title_label.setText(name)
            self._update_input_placeholder()
        custom = ps.get("custom_personalities")
        if isinstance(custom, dict):
            self._syncing_combos = True
            try:
                for pid, prof in custom.items():
                    if isinstance(prof, dict) and self._personality_combo.findData(pid) < 0:
                        lbl = str(prof.get("label", pid.replace("_", " ").title())).strip() or pid
                        self._personality_combo.addItem(lbl, pid)
                self._sync_combo_selection(self._personality_combo, self._personality)
            finally:
                self._syncing_combos = False

    def _on_persona_settings_msg(self, msg: dict[str, Any]) -> None:
        ps = msg.get("settings") if isinstance(msg.get("settings"), dict) else msg
        if isinstance(ps, dict):
            self._apply_persona_settings_payload(ps)
            self._update_status_label()

    def _on_tool_trace_msg(self, msg: dict[str, Any]) -> None:
        self.append_or_update_tool_trace(msg)

    def _on_personality_msg(self, msg: dict[str, Any]) -> None:
        p_val = str(msg.get("personality", DEFAULT_PERSONALITY) or DEFAULT_PERSONALITY).strip().lower()
        if p_val:
            self._personality = p_val
            if self._personality_combo.findData(p_val) < 0:
                self._personality_combo.addItem(PERSONALITY_LABELS.get(p_val, p_val.replace("_", " ").title()), p_val)
            self._sync_combo_selection(self._personality_combo, p_val)
            self._update_status_label()

    def _on_chat_history_msg(self, msg: dict[str, Any]) -> None:
        raw_msgs = msg.get("messages", [])
        if not isinstance(raw_msgs, list):
            return
        self._clear_cards_only()
        for item in raw_msgs:
            if isinstance(item, dict):
                self.append_message_card(item)

    def _on_chat_message_msg(self, msg: dict[str, Any]) -> None:
        pose = msg.get("pose")
        if isinstance(pose, str) and is_valid_pose(pose) and pose != self._pose:
            self._pose = pose
            self._apply_mood_theme()
            self._update_avatar_pixmap()
            self._update_status_label()
        self.append_message_card(msg)

    def _on_chat_status_msg(self, msg: dict[str, Any]) -> None:
        self.set_thinking_status(str(msg.get("status", "idle")), str(msg.get("detail", "")))

    def _on_chat_cleared_msg(self, msg: dict[str, Any]) -> None:
        del msg
        self._clear_cards_only()
        self.set_thinking_status("idle", "")

    def _on_approval_request_msg(self, msg: dict[str, Any]) -> None:
        self.append_approval_card(msg)

    def _on_approval_resolved_msg(self, msg: dict[str, Any]) -> None:
        approval_id = str(msg.get("approval_id", "") or "").strip()
        outcome = str(msg.get("outcome", "") or "").strip().lower()
        card = self._approval_cards.get(approval_id)
        if card is not None:
            card.mark_resolved(outcome)

    def _on_project_progress_msg(self, msg: dict[str, Any]) -> None:
        status = str(msg.get("status", "running") or "running").strip().lower()
        raw_rid = msg.get("run_id")
        if isinstance(raw_rid, bool) or raw_rid is None:
            return
        try:
            run_id = int(raw_rid)
        except (TypeError, ValueError):
            return
        if status == "finished":
            if self._active_project_run_id is None or self._active_project_run_id == run_id:
                self._clear_project_progress()
            return
        slug = str(msg.get("slug", "") or "").strip()
        summary = str(msg.get("summary", "") or "").strip()
        self._active_project_run_id = run_id
        prefix = f"Project #{run_id} ({slug})" if slug else f"Project #{run_id}"
        self._project_progress_label.setText(f"{prefix}: {summary}" if summary else f"{prefix}: Running...")
        self._project_cancel_btn.setEnabled(True)
        self._project_bar.show()

    def _on_shutdown_msg(self) -> None:
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._thinking_timer.stop()
        for card in self._approval_cards.values():
            card._countdown_timer.stop()
        if self._ws_worker is not None and hasattr(self._ws_worker, "stop"):
            self._ws_worker.stop(timeout=1.0)
        super().closeEvent(event)


def _load_chat_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    with config_path.open("rb") as fh:
        return tomllib.load(fh)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Desktop Friend Dedicated Chat Window")
    parser.add_argument("--ws-url", default=None, help="WebSocket server URL")
    parser.add_argument("--config", default=str(PROJECT_ROOT / "plugins.toml"), help="Path to plugins.toml")
    parser.add_argument("--pose", default=None, help="Initial pose")
    args = parser.parse_args(argv)

    config_path = Path(args.config).resolve()
    cfg = _load_chat_config(config_path)
    app_cfg = cfg.get("app", {})
    ws_cfg = cfg.get("ws", {})

    ws_url = args.ws_url or f"ws://{ws_cfg.get('host', '127.0.0.1')}:{int(ws_cfg.get('port', 8765))}"
    initial_pose = args.pose or str(app_cfg.get("default_pose", "chill"))

    app = QApplication.instance()
    created_app = app is None
    if app is None:
        app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])

    worker = ChatWsWorker(ws_url=ws_url, initial_pose=initial_pose)
    window = DedicatedChatWindow(
        ws_worker=worker,
        initial_pose=initial_pose,
        config_path=config_path,
    )
    window.show()
    worker.start()

    try:
        return int(app.exec()) if created_app or isinstance(app, QApplication) else 0
    finally:
        worker.stop(timeout=1.0)


if __name__ == "__main__":
    raise SystemExit(main())
