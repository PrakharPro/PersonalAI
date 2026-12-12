from __future__ import annotations

import argparse
from datetime import datetime
import html
import os
from pathlib import Path
import re
import sys
import threading
import time
import tomllib
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QGuiApplication, QIcon, QKeyEvent, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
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
    decode_message,
    encode_message,
    is_valid_pose,
    msg_chat_cancel,
    msg_chat_clear,
    msg_chat_history_request,
    msg_chat_send,
    msg_hello,
    msg_toggle_privacy_mode,
    msg_toggle_snark_lock,
)
from ui.ws_lite import LiteWebSocketClient, WsClosed

ASSETS_DIR = Path(__file__).resolve().parent / "assets"

_MOOD_HEX_COLORS: dict[str, str] = {
    "chill": "#6E8CAF",
    "copilot": "#5FA5E1",
    "side_eye": "#D7A85A",
    "exasperated": "#D76E5F",
    "hype": "#69C391",
    "grounded": "#82AF9B",
    "sleepy": "#9182C3",
}

_INLINE_TOKEN_RE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*)")

_CHAT_STYLESHEET = """
QMainWindow {
    background-color: #181A20;
    color: #EEF1F6;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#ChatHeader {
    background-color: #1F222A;
    border-bottom: 1px solid #2E3440;
}
QLabel#HeaderTitle {
    color: #EEF1F6;
    font-size: 15px;
    font-weight: 600;
}
QLabel#HeaderStatus {
    color: #9FB4CC;
    font-size: 11px;
}
QScrollArea#ChatScroll {
    background-color: #181A20;
    border: none;
}
QWidget#TranscriptContainer {
    background-color: #181A20;
}
QLabel#EmptyHintLabel {
    color: #7E889B;
    font-size: 13px;
    padding: 24px;
}
QFrame#ThinkingCard {
    background-color: #1F222A;
    border: 1px solid #2E3440;
    border-radius: 10px;
}
QLabel#ThinkingLabel {
    color: #9FB4CC;
    font-size: 12px;
}
QFrame#ComposerFrame {
    background-color: #1F222A;
    border-top: 1px solid #2E3440;
}
QPlainTextEdit#ChatInput {
    background-color: #181A20;
    color: #EEF1F6;
    border: 1px solid #2E3440;
    border-radius: 8px;
    padding: 8px 10px;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
    selection-background-color: #3A5A80;
}
QPlainTextEdit#ChatInput:focus {
    border-color: #5FA5E1;
}
QPushButton {
    background-color: #262A34;
    color: #CBD3E1;
    border: 1px solid #353B48;
    border-radius: 6px;
    padding: 5px 10px;
    font-family: "Segoe UI", sans-serif;
    font-size: 11px;
    font-weight: 500;
}
QPushButton:hover:enabled {
    background-color: #2F3542;
    border-color: #5FA5E1;
    color: #EEF1F6;
}
QPushButton:checked {
    background-color: #1A2B3D;
    color: #EEF1F6;
    border-color: #5FA5E1;
}
QPushButton#ChillToggleBtn:checked {
    background-color: #1D352C;
    border-color: #82AF9B;
    color: #DDF3E8;
}
QPushButton#PrivacyToggleBtn:checked {
    background-color: #3A2E1A;
    border-color: #D7A85A;
    color: #F7E4C0;
}
QPushButton#PrimaryButton {
    background-color: #264B6E;
    border-color: #5FA5E1;
    color: #EEF1F6;
    font-weight: 600;
    padding: 6px 14px;
}
QPushButton#PrimaryButton:hover:enabled {
    background-color: #305E8A;
}
QPushButton#DangerButton {
    background-color: #3E2224;
    border-color: #8F4A44;
    color: #F4CCC8;
}
QPushButton#DangerButton:hover:enabled {
    background-color: #522A2D;
    border-color: #D76E5F;
}
QPushButton#CopyBtn {
    background-color: #232731;
    border: 1px solid #343A47;
    border-radius: 5px;
    padding: 2px 8px;
    font-size: 11px;
    color: #AEB8C8;
}
QPushButton#CopyBtn:hover {
    background-color: #2D3340;
    border-color: #5FA5E1;
    color: #EEF1F6;
}
QPushButton#CopyBtn[copied="true"] {
    background-color: #1B3326;
    border-color: #69C391;
    color: #69C391;
}
QFrame#CodeBlockFrame {
    background-color: #14171D;
    border: 1px solid #2A303B;
    border-radius: 7px;
}
QFrame#CodeBlockHeader {
    background-color: #1B1F27;
    border-bottom: 1px solid #2A303B;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}
QLabel#CodeLangLabel {
    color: #8FA0B8;
    font-size: 11px;
    font-family: "Cascadia Mono", "Consolas", monospace;
}
QLabel#CodeBodyLabel {
    color: #DCE4F0;
    font-family: "Cascadia Mono", "Consolas", monospace;
    font-size: 12px;
    padding: 8px 10px;
}
QScrollBar:vertical {
    background: #181A20;
    width: 9px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #303643;
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background: #434C5E;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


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
                '<code style="background-color:#262B36; color:#9FD3FF; '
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
    chat_message_received = Signal(dict)
    chat_history_received = Signal(dict)
    chat_status_received = Signal(dict)
    chat_cleared_received = Signal(dict)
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
                        elif mtype == "chat_message":
                            self.chat_message_received.emit(msg)
                        elif mtype == "chat_history":
                            self.chat_history_received.emit(msg)
                        elif mtype == "chat_status":
                            self.chat_status_received.emit(msg)
                        elif mtype == "chat_cleared":
                            self.chat_cleared_received.emit(msg)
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

    def __init__(self, msg: dict[str, Any], parent: QWidget | None = None) -> None:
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
            bg = "#21344A"
            border = "#3A5A80"
        else:
            bg = "#1F222A"
            border = _MOOD_HEX_COLORS.get(self.mood, "#6E8CAF")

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
            sender_color = "#B7D5F5"
        else:
            mood_tag = self.mood if is_valid_pose(self.mood) else "chill"
            sender_text = f"Desktop Friend · {mood_tag}"
            sender_color = _MOOD_HEX_COLORS.get(mood_tag, "#9FB4CC")

        sender_lbl = QLabel(sender_text, self)
        sender_lbl.setStyleSheet(f"color: {sender_color}; font-size: 11px; font-weight: 600;")
        header.addWidget(sender_lbl)

        time_str = _format_msg_time(msg.get("ts"))
        if time_str:
            ts_lbl = QLabel(time_str, self)
            ts_lbl.setStyleSheet("color: #7D8798; font-size: 11px;")
            header.addWidget(ts_lbl)

        if self.used_vision:
            vis_badge = QLabel("Screen", self)
            vis_badge.setStyleSheet(
                "background-color: #1A2B3D; color: #7EB8F0; border: 1px solid #35577A; "
                "border-radius: 4px; padding: 0px 5px; font-size: 10px;"
            )
            header.addWidget(vis_badge)

        if self.role == "assistant" and self.provider == "ollama":
            loc_badge = QLabel("Local Ollama", self)
            loc_badge.setStyleSheet(
                "background-color: #362B1A; color: #D7A85A; border: 1px solid #6E552C; "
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
                lbl.setStyleSheet("color: #EEF1F6; font-size: 13px; line-height: 1.35;")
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


class ChatInputEdit(QPlainTextEdit):
    """Multi-line chat composer: Enter sends, Shift+Enter inserts a newline."""

    send_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ChatInput")
        self.setPlaceholderText("Message Desktop Friend... (Enter to send, Shift+Enter for newline)")
        self.setTabChangesFocus(True)
        self.setFixedHeight(44)
        self.textChanged.connect(self._adjust_height)

    def _adjust_height(self) -> None:
        doc = self.document()
        lines = max(1, int(doc.lineCount()))
        target = max(44, min(130, 18 + lines * 20))
        if self.height() != target:
            self.setFixedHeight(target)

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
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ws_worker = ws_worker
        self._pose = initial_pose if is_valid_pose(initial_pose) else "chill"
        self._connected = False
        self._snark_locked = False
        self._privacy_mode = False
        self._focus_goal: str | None = None
        self._pinned = False
        self._thinking = False
        self._thinking_base_text = "Thinking"
        self._thinking_dots = 0
        self._message_cards: list[ChatMessageCard] = []
        self._card_rows: list[QWidget] = []
        self._rendered_keys: set[tuple[Any, ...]] = set()

        self.setWindowTitle(CHAT_WINDOW_TITLE)
        ico_path = ASSETS_DIR / "desktop_friend.ico"
        fallback_icon = ASSETS_DIR / "chill.png"
        if ico_path.is_file():
            self.setWindowIcon(QIcon(str(ico_path)))
        elif fallback_icon.is_file():
            self.setWindowIcon(QIcon(str(fallback_icon)))
        self.resize(540, 720)
        self.setMinimumSize(420, 480)
        self.setStyleSheet(_CHAT_STYLESHEET)

        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header
        header = QFrame(central)
        header.setObjectName("ChatHeader")
        hlayout = QHBoxLayout(header)
        hlayout.setContentsMargins(12, 10, 12, 10)
        hlayout.setSpacing(10)

        self._avatar_label = QLabel(header)
        self._avatar_label.setFixedSize(36, 36)
        self._avatar_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hlayout.addWidget(self._avatar_label)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(1)
        self._title_label = QLabel("Desktop Friend", header)
        self._title_label.setObjectName("HeaderTitle")
        self._status_label = QLabel("Connecting...", header)
        self._status_label.setObjectName("HeaderStatus")
        title_col.addWidget(self._title_label)
        title_col.addWidget(self._status_label)
        hlayout.addLayout(title_col, 1)

        self._snark_btn = QPushButton("Chill", header)
        self._snark_btn.setObjectName("ChillToggleBtn")
        self._snark_btn.setCheckable(True)
        self._snark_btn.setToolTip("Toggle Rough Day / Chill Mode (0% Snark)")
        self._snark_btn.clicked.connect(self._on_snark_toggled)
        hlayout.addWidget(self._snark_btn)

        self._privacy_btn = QPushButton("Local Only", header)
        self._privacy_btn.setObjectName("PrivacyToggleBtn")
        self._privacy_btn.setCheckable(True)
        self._privacy_btn.setToolTip("Toggle Privacy Mode (Local Ollama only)")
        self._privacy_btn.clicked.connect(self._on_privacy_toggled)
        hlayout.addWidget(self._privacy_btn)

        self._pin_btn = QPushButton("Pin", header)
        self._pin_btn.setCheckable(True)
        self._pin_btn.setToolTip("Keep chat window on top")
        self._pin_btn.clicked.connect(self._on_pin_toggled)
        hlayout.addWidget(self._pin_btn)

        self._clear_btn = QPushButton("Clear", header)
        self._clear_btn.setToolTip("Clear chat history")
        self._clear_btn.clicked.connect(self._on_clear_clicked)
        hlayout.addWidget(self._clear_btn)

        root.addWidget(header)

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
            "Start a conversation with Desktop Friend.\n"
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
        composer = QFrame(central)
        composer.setObjectName("ComposerFrame")
        clayout = QVBoxLayout(composer)
        clayout.setContentsMargins(12, 10, 12, 12)
        clayout.setSpacing(8)

        self._input = ChatInputEdit(composer)
        self._input.send_requested.connect(self.send_current_input)
        clayout.addWidget(self._input)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)

        self._vision_btn = QPushButton("Screen", composer)
        self._vision_btn.setCheckable(True)
        self._vision_btn.setToolTip("Include active window/screen snapshot with this message")
        btn_row.addWidget(self._vision_btn)

        self._tutor_btn = QPushButton("Deep Tutor", composer)
        self._tutor_btn.setCheckable(True)
        self._tutor_btn.setToolTip("Force deep tutor reasoning mode")
        btn_row.addWidget(self._tutor_btn)

        btn_row.addStretch(1)

        self._send_btn = QPushButton("Send", composer)
        self._send_btn.setObjectName("PrimaryButton")
        self._send_btn.clicked.connect(self.send_current_input)
        btn_row.addWidget(self._send_btn)
        clayout.addLayout(btn_row)

        root.addWidget(composer)

        self._thinking_timer = QTimer(self)
        self._thinking_timer.setInterval(350)
        self._thinking_timer.timeout.connect(self._on_thinking_tick)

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
        worker.chat_message_received.connect(self._on_chat_message_msg)
        worker.chat_history_received.connect(self._on_chat_history_msg)
        worker.chat_status_received.connect(self._on_chat_status_msg)
        worker.chat_cleared_received.connect(self._on_chat_cleared_msg)
        worker.shutdown_received.connect(self._on_shutdown_msg)

    def _update_avatar_pixmap(self) -> None:
        path = ASSETS_DIR / f"{self._pose}.png"
        if path.is_file():
            pm = QPixmap(str(path))
            if not pm.isNull():
                scaled = pm.scaled(
                    36,
                    36,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                self._avatar_label.setPixmap(scaled)
                return
        self._avatar_label.clear()

    def _update_status_label(self) -> None:
        parts = ["Connected" if self._connected else "Connecting...", self._pose]
        if self._snark_locked:
            parts.append("0% snark")
        if self._privacy_mode:
            parts.append("local Ollama")
        if self._focus_goal:
            parts.append(f"focus: {self._focus_goal}")
        self._status_label.setText("  ·  ".join(parts))

    def _update_input_placeholder(self) -> None:
        if self._privacy_mode:
            self._input.setPlaceholderText(
                "Message Desktop Friend (Local Ollama only)... (Enter to send, Shift+Enter for newline)"
            )
        else:
            self._input.setPlaceholderText(
                "Message Desktop Friend... (Enter to send, Shift+Enter for newline)"
            )

    def _scroll_to_bottom(self) -> None:
        QTimer.singleShot(0, self._apply_scroll_bottom)

    def _apply_scroll_bottom(self) -> None:
        sb = self._scroll.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def _clear_cards_only(self) -> None:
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

        card = ChatMessageCard(msg, parent=row_widget)
        row_layout.addWidget(card)
        self._card_rows.append(row_widget)
        self._message_cards.append(card)
        # Insert right before the trailing stretch + thinking card.
        insert_idx = max(1, self._transcript_layout.count() - 2)
        self._transcript_layout.insertWidget(insert_idx, row_widget)
        self._scroll_to_bottom()
        return card

    def set_thinking_status(self, status: str, detail: str = "") -> None:
        norm = str(status or "idle").strip().lower()
        if norm == "thinking":
            clean_detail = str(detail or "Thinking...").strip() or "Thinking..."
            self._thinking_base_text = clean_detail.rstrip(".")
            self._thinking = True
            self._thinking_dots = 0
            self._thinking_label.setText(f"{self._thinking_base_text}...")
            self._thinking_frame.show()
            if not self._thinking_timer.isActive():
                self._thinking_timer.start()
            self._scroll_to_bottom()
        else:
            self._thinking = False
            self._thinking_timer.stop()
            self._thinking_frame.hide()

    def _on_thinking_tick(self) -> None:
        if not self._thinking:
            self._thinking_timer.stop()
            return
        self._thinking_dots = (self._thinking_dots % 3) + 1
        self._thinking_label.setText(f"{self._thinking_base_text}{'.' * self._thinking_dots}")

    def send_current_input(self) -> bool:
        text = self._input.toPlainText().strip()
        if not text:
            return False
        include_vision = self._vision_btn.isChecked()
        mode = "tutor" if self._tutor_btn.isChecked() else "auto"
        if self._ws_worker is not None:
            sent = self._ws_worker.send(
                msg_chat_send(
                    text=text,
                    include_vision=include_vision,
                    mode=mode,
                )
            )
            if not sent:
                self._status_label.setText("Not connected yet — message not sent")
                return False
        self._input.clear()
        self._vision_btn.setChecked(False)
        return True

    def _on_snark_toggled(self, checked: bool) -> None:
        self._snark_locked = bool(checked)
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
        self._update_status_label()

    def _on_sync_msg(self, msg: dict[str, Any]) -> None:
        pose = str(msg.get("pose", self._pose))
        if is_valid_pose(pose) and pose != self._pose:
            self._pose = pose
            self._update_avatar_pixmap()
        if "snark_locked" in msg:
            self._snark_locked = bool(msg["snark_locked"])
            self._snark_btn.setChecked(self._snark_locked)
        if "privacy_mode" in msg:
            self._privacy_mode = bool(msg["privacy_mode"])
            self._privacy_btn.setChecked(self._privacy_mode)
            self._update_input_placeholder()
        if "active_contract" in msg:
            contract = msg["active_contract"]
            self._focus_goal = str(contract.get("goal", "")).strip() if isinstance(contract, dict) else None
            if not self._focus_goal:
                self._focus_goal = None
        self._update_status_label()

    def _on_pose_msg(self, msg: dict[str, Any]) -> None:
        pose = str(msg.get("pose", ""))
        if is_valid_pose(pose) and pose != self._pose:
            self._pose = pose
            self._update_avatar_pixmap()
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
            self._update_avatar_pixmap()
            self._update_status_label()
        self.append_message_card(msg)

    def _on_chat_status_msg(self, msg: dict[str, Any]) -> None:
        self.set_thinking_status(str(msg.get("status", "idle")), str(msg.get("detail", "")))

    def _on_chat_cleared_msg(self, msg: dict[str, Any]) -> None:
        del msg
        self._clear_cards_only()
        self.set_thinking_status("idle", "")

    def _on_shutdown_msg(self) -> None:
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._thinking_timer.stop()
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
    window = DedicatedChatWindow(ws_worker=worker, initial_pose=initial_pose)
    window.show()
    worker.start()

    try:
        return int(app.exec()) if created_app or isinstance(app, QApplication) else 0
    finally:
        worker.stop(timeout=1.0)


if __name__ == "__main__":
    raise SystemExit(main())
