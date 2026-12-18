from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ui.protocol import QUICK_REPLY_WINDOW_TITLE

_DEFAULT_PLACEHOLDER = "Ask Kiri anything or type /command..."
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
    """Raycast-style Obsidian-Glass Spotlight bar with quick chips, trust badge, and live streaming preview."""

    submitted = Signal(str, bool)
    dismissed = Signal()
    open_chat_requested = Signal()

    def __init__(
        self,
        *,
        width: int = 440,
        gap_px: int = 8,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._bar_width = max(240, int(width))
        self._gap_px = max(2, int(gap_px))
        self._privacy_mode = False
        self._snark_locked = False
        self._trust_mode = "full_auto"
        self._dismissing = False
        self._stream_buffer = ""

        self.setWindowTitle(QUICK_REPLY_WINDOW_TITLE)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._container = QFrame(self)
        self._container.setObjectName("QuickReplyContainer")
        vbox = QVBoxLayout(self._container)
        vbox.setContentsMargins(10, 8, 10, 8)
        vbox.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        self._input = QLineEdit(self._container)
        self._input.setObjectName("QuickReplyInput")
        self._input.setPlaceholderText(_DEFAULT_PLACEHOLDER)
        self._input.setToolTip("Shortcuts: 'focus: ...', 'git diff', 'inspect screen', or press Enter")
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

        self._chat_btn = QPushButton("Workbench", self._container)
        self._chat_btn.setObjectName("ChatOpenButton")
        self._chat_btn.setToolTip("Open Kiri Workbench (Ctrl+Alt+C)")
        self._chat_btn.clicked.connect(self._on_open_chat)
        self._chat_btn.installEventFilter(self)

        row.addWidget(self._input, 1)
        row.addWidget(self._vision_btn, 0)
        row.addWidget(self._chat_btn, 0)
        row.addWidget(self._send_btn, 0)
        vbox.addLayout(row)

        # Quick action chips + trust badge row
        chips_row = QHBoxLayout()
        chips_row.setContentsMargins(0, 0, 0, 0)
        chips_row.setSpacing(5)

        self._trust_label = QLabel("AUTO", self._container)
        self._trust_label.setObjectName("TrustBadge")
        chips_row.addWidget(self._trust_label, 0)

        for label, prompt, with_vis in (
            ("Inspect Screen", "What is on my screen right now and how can you help?", True),
            ("Git Diff", "Check git status and summarize the current diff.", False),
            ("Focus", "focus: deep work session", False),
        ):
            chip = QPushButton(label, self._container)
            chip.setObjectName("SpotlightChip")
            chip.clicked.connect(
                lambda _checked=False, p=prompt, v=with_vis: self._submit_direct(p, v)
            )
            chip.installEventFilter(self)
            chips_row.addWidget(chip, 0)
        chips_row.addStretch(1)
        vbox.addLayout(chips_row)

        # Expandable live streaming preview label (hidden when idle)
        self._preview_label = QLabel("", self._container)
        self._preview_label.setObjectName("SpotlightPreview")
        self._preview_label.setWordWrap(True)
        self._preview_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._preview_label.hide()
        vbox.addWidget(self._preview_label)

        outer.addWidget(self._container)
        self.setFixedWidth(self._bar_width)
        self._apply_status_style()
        self.adjustSize()

    def set_trust_mode(self, trust_mode: str) -> None:
        clean = str(trust_mode or "full_auto").strip().lower()
        self._trust_mode = clean
        label_map = {"plan": "PLAN", "supervised": "SUPERVISED", "full_auto": "AUTO"}
        self._trust_label.setText(label_map.get(clean, "AUTO"))

    def append_stream_delta(self, delta: str) -> None:
        if not delta:
            return
        self._stream_buffer += str(delta)
        self._preview_label.setText(self._stream_buffer[-800:])
        if not self._preview_label.isVisible():
            self._preview_label.show()
        self.adjustSize()

    def finish_stream(self, final_text: str = "") -> None:
        if final_text:
            self._stream_buffer = str(final_text)
            self._preview_label.setText(self._stream_buffer[-800:])
            self._preview_label.show()
            self.adjustSize()

    def clear_stream(self) -> None:
        self._stream_buffer = ""
        self._preview_label.clear()
        self._preview_label.hide()
        self.adjustSize()

    def _apply_status_style(self) -> None:
        if self._snark_locked:
            container_border = "#82AF9B"
            focus_border = "#82AF9B"
        elif self._privacy_mode:
            container_border = "#D7A85A"
            focus_border = "#D7A85A"
        else:
            container_border = "rgba(124, 108, 255, 0.45)"
            focus_border = "#7C6CFF"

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
            send_bg = "#6C5CE7"
            send_border = "#7C6CFF"
            send_hover = "#7C6CFF"

        self.setStyleSheet(
            f"""
            QFrame#QuickReplyContainer {{
                background-color: rgba(13, 16, 24, 242);
                border: 1px solid {container_border};
                border-radius: 14px;
            }}
            QLineEdit#QuickReplyInput {{
                background-color: rgba(24, 29, 42, 230);
                color: #EEF2FF;
                border: 1px solid rgba(148, 163, 184, 0.2);
                border-radius: 8px;
                padding: 6px 10px;
                font-family: "Segoe UI", sans-serif;
                font-size: 13px;
                selection-background-color: #7C6CFF;
            }}
            QLineEdit#QuickReplyInput:focus {{
                border-color: {focus_border};
            }}
            QPushButton#VisionToggleButton, QPushButton#ChatOpenButton {{
                background-color: rgba(30, 36, 52, 220);
                color: #CBD5E1;
                border: 1px solid rgba(148, 163, 184, 0.2);
                border-radius: 8px;
                padding: 6px 8px;
                font-family: "Segoe UI", sans-serif;
                font-size: 11px;
                font-weight: 500;
            }}
            QPushButton#VisionToggleButton:hover, QPushButton#ChatOpenButton:hover {{
                background-color: rgba(45, 54, 76, 240);
                border-color: #7C6CFF;
                color: #EEF2FF;
            }}
            QPushButton#VisionToggleButton:checked {{
                background-color: rgba(124, 108, 255, 0.25);
                color: #EEF2FF;
                border-color: #7C6CFF;
            }}
            QPushButton#PrimaryButton {{
                background-color: {send_bg};
                color: #FFFFFF;
                border: 1px solid {send_border};
                border-radius: 8px;
                padding: 6px 12px;
                font-family: "Segoe UI", sans-serif;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton#PrimaryButton:hover {{
                background-color: {send_hover};
            }}
            QLabel#TrustBadge {{
                background-color: rgba(124, 108, 255, 0.22);
                color: #C4B5FD;
                border-radius: 6px;
                padding: 2px 6px;
                font-size: 10px;
                font-weight: 700;
            }}
            QPushButton#SpotlightChip {{
                background-color: rgba(30, 36, 52, 180);
                color: #94A3B8;
                border: 1px solid rgba(148, 163, 184, 0.16);
                border-radius: 10px;
                padding: 2px 8px;
                font-size: 10px;
            }}
            QPushButton#SpotlightChip:hover {{
                color: #EEF2FF;
                border-color: #7C6CFF;
            }}
            QLabel#SpotlightPreview {{
                background-color: rgba(18, 22, 32, 220);
                color: #E2E8F0;
                border: 1px solid rgba(148, 163, 184, 0.14);
                border-radius: 8px;
                padding: 8px;
                font-size: 12px;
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
        self.clear_stream()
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
            self.clear_stream()
            if self.isVisible():
                self.hide()
            self.dismissed.emit()
        finally:
            self._dismissing = False

    def _submit_direct(self, text: str, include_vision: bool) -> None:
        self._input.clear()
        self._vision_btn.setChecked(False)
        self.hide()
        self.submitted.emit(text, include_vision)

    def _on_submit(self) -> None:
        text = self._input.text().strip()
        if not text:
            return
        include_vision = self._vision_btn.isChecked()
        self._submit_direct(text, include_vision)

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
