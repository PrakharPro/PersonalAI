from __future__ import annotations

from typing import Any

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLineEdit, QPushButton, QWidget

from ui.protocol import QUICK_REPLY_WINDOW_TITLE

_DEFAULT_PLACEHOLDER = "Ask or nudge..."
_PRIVACY_PLACEHOLDER = "Local Ollama only..."


def clamp_quick_reply_position(
    avatar_rect: tuple[int, int, int, int],
    avail_rect: tuple[int, int, int, int],
    bar_size: tuple[int, int],
    *,
    gap_px: int = 8,
    edge_padding: int = 6,
) -> tuple[int, int]:
    """Compute (x, y) anchored above the avatar and clamped inside available screen bounds."""
    ax, ay, aw, _ah = avatar_rect
    vx, vy, vw, vh = avail_rect
    bw, bh = bar_size

    min_x = vx + edge_padding
    max_x = max(min_x, vx + vw - bw - edge_padding)
    raw_x = (ax + aw) - bw
    x = max(min_x, min(raw_x, max_x))

    min_y = vy + edge_padding
    max_y = max(min_y, vy + vh - bh - edge_padding)
    raw_y = ay - bh - gap_px
    y = max(min_y, min(raw_y, max_y))
    return int(x), int(y)


class QuickReplyBar(QWidget):
    """Compact floating 1-line dark-slate quick-reply bar anchored above the avatar."""

    submitted = Signal(str, bool)
    dismissed = Signal()
    open_chat_requested = Signal()

    def __init__(
        self,
        *,
        width: int = 310,
        gap_px: int = 8,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._bar_width = max(240, int(width))
        self._gap_px = max(2, int(gap_px))
        self._privacy_mode = False
        self._snark_locked = False
        self._dismissing = False

        self.setWindowTitle(QUICK_REPLY_WINDOW_TITLE)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._container = QFrame(self)
        self._container.setObjectName("QuickReplyContainer")
        row = QHBoxLayout(self._container)
        row.setContentsMargins(8, 6, 8, 6)
        row.setSpacing(6)

        self._input = QLineEdit(self._container)
        self._input.setObjectName("QuickReplyInput")
        self._input.setPlaceholderText(_DEFAULT_PLACEHOLDER)
        self._input.setToolTip("Shortcuts: 'rough day', 'focus: ...', 'explain this'")
        self._input.returnPressed.connect(self._on_submit)
        self._input.installEventFilter(self)

        self._vision_btn = QPushButton("Screen", self._container)
        self._vision_btn.setObjectName("VisionToggleButton")
        self._vision_btn.setCheckable(True)
        self._vision_btn.setChecked(False)
        self._vision_btn.setToolTip("Include active window/screen snapshot with this message")
        self._vision_btn.installEventFilter(self)

        self._send_btn = QPushButton("Send", self._container)
        self._send_btn.setObjectName("PrimaryButton")
        self._send_btn.clicked.connect(self._on_submit)
        self._send_btn.installEventFilter(self)

        self._chat_btn = QPushButton("Chat", self._container)
        self._chat_btn.setObjectName("ChatOpenButton")
        self._chat_btn.setToolTip("Open dedicated chat window")
        self._chat_btn.clicked.connect(self._on_open_chat)
        self._chat_btn.installEventFilter(self)

        row.addWidget(self._input, 1)
        row.addWidget(self._vision_btn, 0)
        row.addWidget(self._chat_btn, 0)
        row.addWidget(self._send_btn, 0)
        outer.addWidget(self._container)

        self.setFixedWidth(self._bar_width)
        self._apply_status_style()
        self.adjustSize()

    def _apply_status_style(self) -> None:
        if self._snark_locked:
            container_border = "#82AF9B"
            focus_border = "#82AF9B"
        elif self._privacy_mode:
            container_border = "#D7A85A"
            focus_border = "#D7A85A"
        else:
            container_border = "#2E3440"
            focus_border = "#5FA5E1"

        if self._privacy_mode:
            self._input.setPlaceholderText(_PRIVACY_PLACEHOLDER)
            self._container.setToolTip("Privacy Mode active (Local Ollama only)")
            send_bg = "#4A3A1E"
            send_border = "#D7A85A"
            send_hover = "#5C4825"
        elif self._snark_locked:
            self._input.setPlaceholderText(_DEFAULT_PLACEHOLDER)
            self._container.setToolTip("Grounded 0%-snark mode active")
            send_bg = "#254438"
            send_border = "#82AF9B"
            send_hover = "#2E5647"
        else:
            self._input.setPlaceholderText(_DEFAULT_PLACEHOLDER)
            self._container.setToolTip("")
            send_bg = "#264B6E"
            send_border = "#5FA5E1"
            send_hover = "#305E8A"

        self.setStyleSheet(
            f"""
            QFrame#QuickReplyContainer {{
                background-color: #181A20;
                border: 1px solid {container_border};
                border-radius: 10px;
            }}
            QLineEdit#QuickReplyInput {{
                background-color: #1F222A;
                color: #EEF1F6;
                border: 1px solid #2E3440;
                border-radius: 6px;
                padding: 5px 8px;
                font-family: "Segoe UI", sans-serif;
                font-size: 12px;
                selection-background-color: #3A5A80;
            }}
            QLineEdit#QuickReplyInput:focus {{
                border-color: {focus_border};
            }}
            QPushButton#VisionToggleButton {{
                background-color: #262A34;
                color: #CBD3E1;
                border: 1px solid #353B48;
                border-radius: 6px;
                padding: 5px 8px;
                font-family: "Segoe UI", sans-serif;
                font-size: 11px;
                font-weight: 500;
            }}
            QPushButton#VisionToggleButton:hover {{
                background-color: #2F3542;
                border-color: #5FA5E1;
            }}
            QPushButton#VisionToggleButton:checked {{
                background-color: #1A2B3D;
                color: #EEF1F6;
                border-color: #5FA5E1;
            }}
            QPushButton#ChatOpenButton {{
                background-color: #262A34;
                color: #CBD3E1;
                border: 1px solid #353B48;
                border-radius: 6px;
                padding: 5px 7px;
                font-family: "Segoe UI", sans-serif;
                font-size: 11px;
                font-weight: 500;
            }}
            QPushButton#ChatOpenButton:hover {{
                background-color: #2F3542;
                border-color: #5FA5E1;
                color: #EEF1F6;
            }}
            QPushButton#PrimaryButton {{
                background-color: {send_bg};
                color: #EEF1F6;
                border: 1px solid {send_border};
                border-radius: 6px;
                padding: 5px 10px;
                font-family: "Segoe UI", sans-serif;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton#PrimaryButton:hover {{
                background-color: {send_hover};
            }}
            """
        )

    def reposition(
        self,
        avatar_rect: tuple[int, int, int, int],
        avail_rect: tuple[int, int, int, int],
    ) -> None:
        self.adjustSize()
        x, y = clamp_quick_reply_position(
            avatar_rect,
            avail_rect,
            (self.width(), self.height()),
            gap_px=self._gap_px,
        )
        self.move(x, y)

    def show_anchored(
        self,
        avatar_rect: tuple[int, int, int, int],
        avail_rect: tuple[int, int, int, int],
        *,
        privacy_mode: bool = False,
        snark_locked: bool = False,
    ) -> None:
        self._privacy_mode = bool(privacy_mode)
        self._snark_locked = bool(snark_locked)
        self._apply_status_style()
        self._input.clear()
        self._vision_btn.setChecked(False)
        self.reposition(avatar_rect, avail_rect)
        self.show()
        self.raise_()
        self.activateWindow()
        self._input.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def dismiss(self) -> None:
        if self._dismissing:
            return
        self._dismissing = True
        try:
            self._input.clear()
            self._vision_btn.setChecked(False)
            if self.isVisible():
                self.hide()
            self.dismissed.emit()
        finally:
            self._dismissing = False

    def _on_submit(self) -> None:
        text = self._input.text().strip()
        if not text:
            return
        include_vision = self._vision_btn.isChecked()
        self._input.clear()
        self._vision_btn.setChecked(False)
        self.hide()
        self.submitted.emit(text, include_vision)

    def _on_open_chat(self) -> None:
        self.dismiss()
        self.open_chat_requested.emit()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.dismiss()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.WindowDeactivate and self.isVisible() and not self._dismissing:
            self.dismiss()
        super().changeEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress:
            key_event = event  # type: ignore[assignment]
            if isinstance(key_event, QKeyEvent) and key_event.key() == Qt.Key.Key_Escape:
                key_event.accept()
                self.dismiss()
                return True
        return super().eventFilter(watched, event)
