from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import html
import math
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QEvent,
    QIODevice,
    QObject,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.protocol import QUICK_REPLY_WINDOW_TITLE, SNIP_OVERLAY_WINDOW_TITLE

_DEFAULT_PLACEHOLDER = "Ask Kiri anything, paste an image, or type /command..."
_FOLLOWUP_PLACEHOLDER = "Ask a follow-up... (Ctrl+Enter to expand in Workbench)"
_PRIVACY_PLACEHOLDER = "Ask Kiri (Local Ollama only)..."

_SLASH_HINTS: tuple[tuple[str, str], ...] = (
    ("/snip", "Capture a screen region"),
    ("/voice", "Toggle voice push-to-talk"),
    ("/new", "Start a fresh Spotlight thread"),
    ("/focus ", "Start a deep-work focus goal"),
    ("/memory", "Open Memory & Journal in Workbench"),
    ("/studio", "Open Settings & Persona Studio"),
)

_INLINE_MD_RE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*)")

if sys.platform == "win32":
    _u32_qr = ctypes.WinDLL("user32", use_last_error=True)
    _k32_qr = ctypes.WinDLL("kernel32", use_last_error=True)
    _u32_qr.GetForegroundWindow.argtypes = []
    _u32_qr.GetForegroundWindow.restype = wt.HWND
    _u32_qr.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _u32_qr.GetWindowThreadProcessId.restype = wt.DWORD
    _u32_qr.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    _u32_qr.AttachThreadInput.restype = wt.BOOL
    _u32_qr.BringWindowToTop.argtypes = [wt.HWND]
    _u32_qr.BringWindowToTop.restype = wt.BOOL
    _u32_qr.SetForegroundWindow.argtypes = [wt.HWND]
    _u32_qr.SetForegroundWindow.restype = wt.BOOL
    _k32_qr.GetCurrentThreadId.argtypes = []
    _k32_qr.GetCurrentThreadId.restype = wt.DWORD
else:  # pragma: no cover
    _u32_qr = None
    _k32_qr = None


def _force_win32_focus(hwnd: int) -> None:
    if sys.platform != "win32" or _u32_qr is None or _k32_qr is None or not hwnd:
        return
    try:
        h = wt.HWND(hwnd)
        if bool(_u32_qr.SetForegroundWindow(h)):
            return
        fg = _u32_qr.GetForegroundWindow()
        fg_tid = int(_u32_qr.GetWindowThreadProcessId(fg, None)) if fg else 0
        cur_tid = int(_k32_qr.GetCurrentThreadId())
        attached = False
        if fg_tid and cur_tid and fg_tid != cur_tid:
            attached = bool(_u32_qr.AttachThreadInput(wt.DWORD(fg_tid), wt.DWORD(cur_tid), True))
        try:
            _u32_qr.BringWindowToTop(h)
            _u32_qr.SetForegroundWindow(h)
        finally:
            if attached:
                _u32_qr.AttachThreadInput(wt.DWORD(fg_tid), wt.DWORD(cur_tid), False)
    except Exception:
        pass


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


def compute_spotlight_position(
    avail_rect: tuple[int, int, int, int],
    bar_size: tuple[int, int],
    *,
    y_ratio: float = 0.20,
    edge_padding: int = 14,
) -> tuple[int, int]:
    """Compute eye-level Raycast/Spotlight position (centered horizontally at 20% screen height)."""
    vx, vy, vw, vh = avail_rect
    bw, bh = bar_size
    min_x = vx + edge_padding
    max_x = max(min_x, vx + vw - bw - edge_padding)
    x = max(min_x, min(vx + (vw - bw) // 2, max_x))

    min_y = vy + edge_padding
    max_y = max(min_y, vy + vh - bh - edge_padding)
    anchor_y = vy + int(round(vh * max(0.08, min(0.45, float(y_ratio)))))
    y = max(min_y, min(anchor_y, max_y))
    return int(x), int(y)


def _pixmap_to_png_b64(pm: QPixmap) -> str:
    if pm.isNull():
        return ""
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    pm.save(buf, "PNG")
    buf.close()
    return base64.b64encode(bytes(ba.data())).decode("ascii")


def _split_markdown_blocks(raw_text: str) -> list[tuple[str, str, str]]:
    """Split streaming markdown into ('prose', '', text) and ('code', lang, code) blocks."""
    text = str(raw_text or "").replace("\r\n", "\n")
    if not text.strip():
        return []
    blocks: list[tuple[str, str, str]] = []
    prose_lines: list[str] = []
    code_lines: list[str] = []
    in_code = False
    lang = ""
    for line in text.split("\n"):
        stripped = line.lstrip()
        if not in_code:
            if stripped.startswith("```"):
                if prose_lines:
                    chunk = "\n".join(prose_lines).strip("\n")
                    if chunk.strip():
                        blocks.append(("prose", "", chunk))
                    prose_lines.clear()
                lang = stripped[3:].strip()
                in_code = True
            else:
                prose_lines.append(line)
        else:
            if stripped.startswith("```"):
                blocks.append(("code", lang, "\n".join(code_lines)))
                code_lines.clear()
                lang = ""
                in_code = False
            else:
                code_lines.append(line)
    if in_code:
        blocks.append(("code", lang, "\n".join(code_lines)))
    elif prose_lines:
        chunk = "\n".join(prose_lines).strip("\n")
        if chunk.strip():
            blocks.append(("prose", "", chunk))
    return blocks


def _format_inline_md(escaped_line: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if tok.startswith("`") and tok.endswith("`") and len(tok) >= 2:
            return (
                '<span style="background-color:#1E2436;color:#C4B5FD;'
                "font-family:'Cascadia Code','Consolas',monospace;font-size:12px;"
                'padding:1px 5px;border-radius:4px;">'
                f"{tok[1:-1]}</span>"
            )
        if tok.startswith("**") and tok.endswith("**") and len(tok) >= 4:
            return f'<b style="color:#F8FAFC;">{tok[2:-2]}</b>'
        if tok.startswith("*") and tok.endswith("*") and len(tok) >= 2:
            return f"<i>{tok[1:-1]}</i>"
        return tok

    return _INLINE_MD_RE.sub(_repl, escaped_line)


def render_spotlight_prose_html(prose: str) -> str:
    """Render clean, readable HTML for headings, bullet/numbered lists, bold, and inline code."""
    lines = str(prose or "").split("\n")
    out: list[str] = []
    for raw_line in lines:
        esc = html.escape(raw_line, quote=True)
        s = esc.lstrip()
        if s.startswith("### "):
            out.append(
                f'<div style="color:#F1F5F9;font-weight:700;font-size:13px;margin-top:6px;">{_format_inline_md(s[4:])}</div>'
            )
        elif s.startswith("## ") or s.startswith("# "):
            hdr = s[3:] if s.startswith("## ") else s[2:]
            out.append(
                f'<div style="color:#F8FAFC;font-weight:700;font-size:14px;margin-top:7px;">{_format_inline_md(hdr)}</div>'
            )
        elif s.startswith("- ") or s.startswith("* "):
            out.append(
                f'<div style="margin-left:8px;margin-top:2px;"><span style="color:#8B7CFF;">•</span> {_format_inline_md(s[2:])}</div>'
            )
        elif re.match(r"^\d+\.\s+", s):
            m = re.match(r"^(\d+\.)\s+(.*)$", s)
            if m:
                out.append(
                    f'<div style="margin-left:8px;margin-top:2px;"><span style="color:#8B7CFF;font-weight:600;">{m.group(1)}</span> {_format_inline_md(m.group(2))}</div>'
                )
            else:
                out.append(f"<div>{_format_inline_md(esc)}</div>")
        elif not s:
            out.append('<div style="height:5px;"></div>')
        else:
            out.append(f'<div style="line-height:1.42;">{_format_inline_md(esc)}</div>')
    return "".join(out)


class ScreenSnipOverlay(QWidget):
    """Multi-monitor translucent crosshair region-snip overlay (0 external dependencies)."""

    snip_captured = Signal(QPixmap, dict)
    snip_cancelled = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowTitle(SNIP_OVERLAY_WINDOW_TITLE)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setMouseTracking(True)
        self._desktop_pm = QPixmap()
        self._virt_rect = QRect(0, 0, 1920, 1080)
        self._origin: QPoint | None = None
        self._current: QPoint | None = None

    def start_capture(self) -> None:
        screens = QGuiApplication.screens()
        if not screens:
            self.snip_cancelled.emit()
            return
        virt = QRect()
        for s in screens:
            virt = virt.united(s.geometry())
        self._virt_rect = virt

        # Composite each monitor at native physical scale onto logical virtual canvas
        max_dpr = max(float(s.devicePixelRatio()) for s in screens)
        max_dpr = max(1.0, max_dpr)
        canvas = QPixmap(
            max(1, int(round(virt.width() * max_dpr))),
            max(1, int(round(virt.height() * max_dpr))),
        )
        canvas.fill(Qt.GlobalColor.black)
        canvas.setDevicePixelRatio(max_dpr)

        p = QPainter(canvas)
        for s in screens:
            sg = s.geometry()
            grab = s.grabWindow(0)
            if not grab.isNull():
                p.drawPixmap(QRect(sg.x() - virt.x(), sg.y() - virt.y(), sg.width(), sg.height()), grab)
        p.end()

        self._desktop_pm = canvas
        self._origin = None
        self._current = None
        self.setGeometry(virt)
        self.show()
        self.raise_()
        self.activateWindow()
        _force_win32_focus(int(self.winId()))

    def _selection_rect(self) -> QRect:
        if self._origin is None or self._current is None:
            return QRect()
        return QRect(self._origin, self._current).normalized()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pt = event.position().toPoint()
            self._origin = pt
            self._current = pt
            self.update()
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.hide()
            self.snip_cancelled.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._origin is not None:
            self._current = event.position().toPoint()
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._origin is not None:
            self._current = event.position().toPoint()
            sel = self._selection_rect()
            self._origin = None
            self._current = None
            self.hide()
            if sel.width() >= 8 and sel.height() >= 8 and not self._desktop_pm.isNull():
                dpr = max(1.0, float(self._desktop_pm.devicePixelRatio()))
                phys_rc = QRect(
                    int(round(sel.x() * dpr)),
                    int(round(sel.y() * dpr)),
                    max(1, int(round(sel.width() * dpr))),
                    max(1, int(round(sel.height() * dpr))),
                ).intersected(self._desktop_pm.rect())
                cropped = self._desktop_pm.copy(phys_rc)
                cropped.setDevicePixelRatio(1.0)
                meta = {
                    "x": int(self._virt_rect.x() + sel.x()),
                    "y": int(self._virt_rect.y() + sel.y()),
                    "width": int(cropped.width()),
                    "height": int(cropped.height()),
                }
                self.snip_captured.emit(cropped, meta)
            else:
                self.snip_cancelled.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._origin = None
            self._current = None
            self.hide()
            self.snip_cancelled.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self._desktop_pm.isNull():
            p.drawPixmap(QRect(0, 0, self.width(), self.height()), self._desktop_pm)
        p.fillRect(self.rect(), QColor(8, 10, 16, 132))

        sel = self._selection_rect()
        if not sel.isNull() and sel.width() > 1 and sel.height() > 1:
            if not self._desktop_pm.isNull():
                dpr = max(1.0, float(self._desktop_pm.devicePixelRatio()))
                src_rc = QRectF(sel.x() * dpr, sel.y() * dpr, sel.width() * dpr, sel.height() * dpr)
                p.drawPixmap(QRectF(sel), self._desktop_pm, src_rc)
            p.setPen(QPen(QColor("#7C6CFF"), 1.8))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(QRectF(sel))

            # Dimension badge
            badge_txt = f"{sel.width()} × {sel.height()}"
            bw = max(68, len(badge_txt) * 7 + 16)
            bx = max(8, min(sel.x(), self.width() - bw - 8))
            by = sel.y() - 26 if sel.y() >= 32 else min(self.height() - 26, sel.bottom() + 6)
            brc = QRectF(bx, by, bw, 22)
            p.setBrush(QColor(13, 16, 24, 236))
            p.setPen(QPen(QColor(124, 108, 255, 190), 1.0))
            p.drawRoundedRect(brc, 6.0, 6.0)
            p.setPen(QColor("#EEF2FF"))
            p.drawText(brc, Qt.AlignmentFlag.AlignCenter, badge_txt)
        else:
            # Subtle instruction pill at top center
            hint = "Drag to snip screen region · Esc to cancel"
            hw = 280
            hrc = QRectF((self.width() - hw) * 0.5, 28.0, hw, 30.0)
            p.setBrush(QColor(13, 16, 24, 228))
            p.setPen(QPen(QColor(124, 108, 255, 160), 1.0))
            p.drawRoundedRect(hrc, 10.0, 10.0)
            p.setPen(QColor("#E2E8F0"))
            p.drawText(hrc, Qt.AlignmentFlag.AlignCenter, hint)
        p.end()


class _VectorIconButton(QPushButton):
    """Crisp QPainter vector icon button with zero external icon dependencies."""

    def __init__(self, kind: str, tooltip: str, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self._kind = kind
        self._hovered = False
        self._active = False
        self._voice_state = "idle"
        self._voice_level = 0.0
        self._phase = 0.0
        self.setFixedSize(32, 32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tooltip)

    def set_kind(self, kind: str, tooltip: str | None = None) -> None:
        if self._kind != kind:
            self._kind = kind
            self.update()
        if tooltip is not None:
            self.setToolTip(tooltip)

    def set_active_highlight(self, active: bool) -> None:
        if self._active != bool(active):
            self._active = bool(active)
            self.update()

    def set_voice_visual(self, state: str, level: float, phase: float = 0.0) -> None:
        self._voice_state = str(state or "idle")
        self._voice_level = max(0.0, min(1.0, float(level)))
        self._phase = float(phase)
        self.update()

    def enterEvent(self, event: Any) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rc = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)

        if self._kind == "send":
            bg = QColor("#7C6CFF") if self._hovered else QColor("#6C5CE7")
            bd = QColor("#9B8CFF")
            fg = QColor("#FFFFFF")
        elif self._kind == "stop":
            bg = QColor(220, 68, 68, 220) if self._hovered else QColor(185, 48, 48, 210)
            bd = QColor("#F87171")
            fg = QColor("#FFFFFF")
        elif self._kind == "voice" and self._voice_state in ("listening", "speaking"):
            is_listen = self._voice_state == "listening"
            bg = QColor(16, 185, 129, 48) if is_listen else QColor(124, 108, 255, 52)
            bd = QColor("#34D399") if is_listen else QColor("#8B7CFF")
            fg = QColor("#6EE7B7") if is_listen else QColor("#DDD6FE")
        elif self._active or self.isChecked():
            bg = QColor(124, 108, 255, 58)
            bd = QColor("#8B7CFF")
            fg = QColor("#EEF2FF")
        elif self._hovered:
            bg = QColor(42, 50, 72, 235)
            bd = QColor(124, 108, 255, 190)
            fg = QColor("#F8FAFC")
        else:
            bg = QColor(26, 31, 46, 200)
            bd = QColor(148, 163, 184, 48)
            fg = QColor("#CBD5E1")

        p.setBrush(bg)
        p.setPen(QPen(bd, 1.0))
        p.drawRoundedRect(rc, 8.0, 8.0)

        pen = QPen(fg, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        cx, cy = self.width() * 0.5, self.height() * 0.5
        if self._kind == "snip":
            # Corner crop viewfinder + center dot
            for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
                x0 = cx + dx * 7.0
                y0 = cy + dy * 7.0
                p.drawLine(QPointF_f(x0, y0), QPointF_f(x0 - dx * 4.2, y0))
                p.drawLine(QPointF_f(x0, y0), QPointF_f(x0, y0 - dy * 4.2))
            p.setBrush(fg)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QRectF(cx - 1.5, cy - 1.5, 3.0, 3.0))
        elif self._kind == "voice":
            if self._voice_state in ("listening", "speaking"):
                # Live 5-bar audio-reactive waveform
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(fg)
                lvl = max(0.18, self._voice_level)
                offsets = (-6.0, -3.0, 0.0, 3.0, 6.0)
                weights = (0.55, 0.85, 1.0, 0.80, 0.50)
                for idx, (ox, wt_mul) in enumerate(zip(offsets, weights)):
                    wave = 0.65 + 0.35 * math.sin(self._phase + idx * 1.1)
                    bh = max(3.5, min(16.0, 16.0 * lvl * wt_mul * wave))
                    p.drawRoundedRect(QRectF(cx + ox - 1.0, cy - bh * 0.5, 2.0, bh), 1.0, 1.0)
            else:
                # Crisp microphone capsule + stand
                p.drawRoundedRect(QRectF(cx - 2.6, cy - 7.0, 5.2, 8.8), 2.6, 2.6)
                arc_path = QPainterPath()
                arc_path.arcMoveTo(QRectF(cx - 5.5, cy - 5.0, 11.0, 9.5), 180.0)
                arc_path.arcTo(QRectF(cx - 5.5, cy - 5.0, 11.0, 9.5), 180.0, 180.0)
                p.drawPath(arc_path)
                p.drawLine(QPointF_f(cx, cy + 4.6), QPointF_f(cx, cy + 7.2))
                p.drawLine(QPointF_f(cx - 3.0, cy + 7.2), QPointF_f(cx + 3.0, cy + 7.2))
        elif self._kind == "workbench":
            # Expand-to-window northeast arrow inside rounded frame
            p.drawRoundedRect(QRectF(cx - 6.8, cy - 6.8, 13.6, 13.6), 3.0, 3.0)
            p.drawLine(QPointF_f(cx - 2.5, cy + 2.5), QPointF_f(cx + 3.5, cy - 3.5))
            p.drawLine(QPointF_f(cx - 0.5, cy - 3.5), QPointF_f(cx + 3.5, cy - 3.5))
            p.drawLine(QPointF_f(cx + 3.5, cy - 3.5), QPointF_f(cx + 3.5, cy + 0.5))
        elif self._kind == "send":
            # Crisp upward arrow
            p.drawLine(QPointF_f(cx, cy + 5.8), QPointF_f(cx, cy - 5.5))
            p.drawLine(QPointF_f(cx - 4.5, cy - 1.2), QPointF_f(cx, cy - 5.8))
            p.drawLine(QPointF_f(cx + 4.5, cy - 1.2), QPointF_f(cx, cy - 5.8))
        elif self._kind == "stop":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fg)
            p.drawRoundedRect(QRectF(cx - 4.5, cy - 4.5, 9.0, 9.0), 2.0, 2.0)
        p.end()


def QPointF_f(x: float, y: float) -> Any:
    from PySide6.QtCore import QPointF

    return QPointF(float(x), float(y))


class SpotlightInput(QPlainTextEdit):
    """Auto-expanding 1-to-5-line Spotlight input with Enter submit, Shift+Enter newline, and Ctrl+V image paste."""

    submit_pressed = Signal()
    expand_workbench_pressed = Signal()
    escape_pressed = Signal()
    snip_shortcut_pressed = Signal()
    voice_shortcut_pressed = Signal()
    window_chip_shortcut_pressed = Signal()
    new_thread_shortcut_pressed = Signal()
    copy_answer_shortcut_pressed = Signal()
    recall_previous_pressed = Signal()
    image_pasted = Signal(QPixmap)
    files_pasted = Signal(list)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QuickReplyInput")
        self.setTabChangesFocus(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(36)
        self.textChanged.connect(self._recompute_height)

    # Backward-compatible QLineEdit-style helpers for tests & callers
    def text(self) -> str:
        return self.toPlainText()

    def setText(self, value: str) -> None:  # noqa: N802
        self.setPlainText(str(value or ""))
        cursor = self.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.setTextCursor(cursor)

    def _recompute_height(self) -> None:
        txt = self.toPlainText()
        explicit_lines = txt.count("\n") + 1
        approx_wrapped = max(1, math.ceil(max(1, len(txt)) / 58)) if txt else 1
        lines = min(5, max(explicit_lines, approx_wrapped))
        target_h = 36 if lines <= 1 else min(116, 18 + lines * 20)
        if self.height() != target_h:
            self.setFixedHeight(target_h)
            p = self.parentWidget()
            if p is not None:
                gp = p.parentWidget()
                if gp is not None and hasattr(gp, "_reflow_geometry"):
                    gp._reflow_geometry()  # type: ignore[attr-defined]

    def insertFromMimeData(self, source: Any) -> None:  # noqa: N802
        if source is not None:
            if source.hasImage():
                img = source.imageData()
                pm = QPixmap()
                if isinstance(img, QImage) and not img.isNull():
                    pm = QPixmap.fromImage(img)
                elif isinstance(img, QPixmap) and not img.isNull():
                    pm = img
                else:
                    cb = QGuiApplication.clipboard()
                    if cb is not None:
                        pm = cb.pixmap()
                if not pm.isNull():
                    self.image_pasted.emit(pm)
                    return
            if source.hasUrls():
                local_files = [u.toLocalFile() for u in source.urls() if u.isLocalFile() and u.toLocalFile()]
                if local_files:
                    self.files_pasted.emit(local_files)
                    return
        super().insertFromMimeData(source)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)

        if key == Qt.Key.Key_Escape:
            event.accept()
            self.escape_pressed.emit()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if ctrl:
                event.accept()
                self.expand_workbench_pressed.emit()
                return
            if not shift:
                event.accept()
                self.submit_pressed.emit()
                return
        if alt and not ctrl:
            if key == Qt.Key.Key_S:
                event.accept()
                self.snip_shortcut_pressed.emit()
                return
            if key == Qt.Key.Key_V:
                event.accept()
                self.voice_shortcut_pressed.emit()
                return
            if key == Qt.Key.Key_W:
                event.accept()
                self.window_chip_shortcut_pressed.emit()
                return
        if ctrl and not alt:
            if key == Qt.Key.Key_N:
                event.accept()
                self.new_thread_shortcut_pressed.emit()
                return
            if shift and key == Qt.Key.Key_C:
                event.accept()
                self.copy_answer_shortcut_pressed.emit()
                return
        if key == Qt.Key.Key_Up and not self.toPlainText().strip():
            event.accept()
            self.recall_previous_pressed.emit()
            return
        super().keyPressEvent(event)


class _CodeSegmentCard(QFrame):
    """Dark monospace code block inside the Spotlight streaming drawer with 1-click Copy."""

    def __init__(self, lang: str, code: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SpotlightCodeCard")
        self._code = code
        vbox = QVBoxLayout(self)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        hdr = QFrame(self)
        hdr.setObjectName("SpotlightCodeHeader")
        hrow = QHBoxLayout(hdr)
        hrow.setContentsMargins(10, 4, 8, 4)
        hrow.setSpacing(6)
        lang_lbl = QLabel(lang or "code", hdr)
        lang_lbl.setStyleSheet(
            "color:#94A3B8;font-size:10px;font-family:'Cascadia Code','Consolas',monospace;font-weight:600;"
        )
        hrow.addWidget(lang_lbl)
        hrow.addStretch(1)

        self._copy_btn = QPushButton("Copy", hdr)
        self._copy_btn.setObjectName("SpotlightMiniBtn")
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.clicked.connect(self._copy)
        hrow.addWidget(self._copy_btn)
        vbox.addWidget(hdr)

        body = QLabel(code, self)
        body.setTextFormat(Qt.TextFormat.PlainText)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.setStyleSheet(
            "color:#E2E8F0;font-family:'Cascadia Code','Consolas',monospace;font-size:12px;padding:8px 10px;"
        )
        vbox.addWidget(body)

    def _copy(self) -> None:
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(self._code)
            self._copy_btn.setText("Copied ✓")
            QTimer.singleShot(1300, lambda: self._copy_btn.setText("Copy"))


class QuickReplyBar(QWidget):
    """Raycast-grade Obsidian-Glass Spotlight Command Pill with live streaming drawer, region snip, and voice."""

    submitted = Signal(str, bool)
    spotlight_submitted = Signal(dict)
    cancel_stream_requested = Signal(str, str)
    dismissed = Signal()
    open_chat_requested = Signal()
    expand_workbench_requested = Signal(str, str)
    voice_toggle_requested = Signal()

    def __init__(
        self,
        *,
        width: int = 620,
        gap_px: int = 8,
        spotlight_centered: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._bar_width = max(280, int(width))
        self._gap_px = max(2, int(gap_px))
        self._spotlight_centered = bool(spotlight_centered)
        self._privacy_mode = False
        self._snark_locked = False
        self._trust_mode = "full_auto"
        self._dismissing = False
        self._snip_in_progress = False
        self._is_streaming = False
        self._shown_at_ts = 0.0
        self._stream_buffer = ""
        self._thinking_buffer = ""
        self._active_stream_id = ""
        self._thread_id = self._new_thread_id()
        self._last_submitted_query = ""
        self._last_user_query = ""
        self._active_win_title = ""
        self._active_win_process = ""
        self._active_win_hwnd = 0
        self._attachments: list[dict[str, Any]] = []
        self._snip_seq = 0
        self._snip_overlay: ScreenSnipOverlay | None = None
        self._voice_state = "idle"
        self._voice_level = 0.0
        self._voice_phase = 0.0
        self._current_avail_rect: tuple[int, int, int, int] | None = None
        self._last_avatar_rect: tuple[int, int, int, int] = (0, 0, 140, 260)

        self.setWindowTitle(QUICK_REPLY_WINDOW_TITLE)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._container = QFrame(self)
        self._container.setObjectName("QuickReplyContainer")
        vbox = QVBoxLayout(self._container)
        vbox.setContentsMargins(14, 11, 14, 11)
        vbox.setSpacing(8)

        # 1. Top Context Strip: Trust Badge + Active-Window Context Chip + Thumbnail Attachments
        ctx_row = QHBoxLayout()
        ctx_row.setContentsMargins(0, 0, 0, 0)
        ctx_row.setSpacing(6)

        self._trust_label = QLabel("AUTO", self._container)
        self._trust_label.setObjectName("TrustBadge")
        ctx_row.addWidget(self._trust_label, 0)

        self._vision_btn = QPushButton("🖥 Active Screen", self._container)
        self._vision_btn.setObjectName("VisionToggleButton")
        self._vision_btn.setCheckable(True)
        self._vision_btn.setChecked(False)
        self._vision_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._vision_btn.setToolTip("Attach active window context & screenshot (Alt+W)")
        ctx_row.addWidget(self._vision_btn, 0)

        self._thumbs_host = QWidget(self._container)
        self._thumbs_layout = QHBoxLayout(self._thumbs_host)
        self._thumbs_layout.setContentsMargins(0, 0, 0, 0)
        self._thumbs_layout.setSpacing(5)
        self._thumbs_host.hide()
        ctx_row.addWidget(self._thumbs_host, 0)

        ctx_row.addStretch(1)

        self._shortcut_hint = QLabel("Alt+S Snip · Alt+V Voice · Ctrl+↵ Workbench", self._container)
        self._shortcut_hint.setObjectName("SpotlightHintLabel")
        if self._bar_width < 460:
            self._shortcut_hint.hide()
        ctx_row.addWidget(self._shortcut_hint, 0)
        vbox.addLayout(ctx_row)

        # 2. Main Composer Row: Multi-line Input + Vector Action Buttons
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        self._input = SpotlightInput(self._container)
        self._input.setPlaceholderText(_DEFAULT_PLACEHOLDER)
        self._input.submit_pressed.connect(self._on_submit)
        self._input.expand_workbench_pressed.connect(self._on_expand_in_workbench)
        self._input.escape_pressed.connect(self._on_escape_action)
        self._input.snip_shortcut_pressed.connect(self.trigger_screen_snip)
        self._input.voice_shortcut_pressed.connect(self._on_voice_clicked)
        self._input.window_chip_shortcut_pressed.connect(self._vision_btn.toggle)
        self._input.new_thread_shortcut_pressed.connect(self.reset_thread)
        self._input.copy_answer_shortcut_pressed.connect(self.copy_stream_answer)
        self._input.recall_previous_pressed.connect(self._recall_last_query)
        self._input.image_pasted.connect(self._on_image_pasted)
        self._input.files_pasted.connect(self.add_file_attachments)
        self._input.textChanged.connect(self._on_input_text_changed)

        self._snip_btn = _VectorIconButton("snip", "Snip screen region (Alt+S)", self._container)
        self._snip_btn.clicked.connect(self.trigger_screen_snip)

        self._voice_btn = _VectorIconButton("voice", "Voice Push-to-Talk (Alt+V)", self._container)
        self._voice_btn.clicked.connect(self._on_voice_clicked)

        self._chat_btn = _VectorIconButton("workbench", "Expand in Kiri Workbench (Ctrl+Enter)", self._container)
        self._chat_btn.clicked.connect(self._on_expand_in_workbench)

        self._send_btn = _VectorIconButton("send", "Ask Kiri (Enter)", self._container)
        self._send_btn.clicked.connect(self._on_send_or_stop_clicked)

        row.addWidget(self._input, 1)
        row.addWidget(self._snip_btn, 0, Qt.AlignmentFlag.AlignBottom)
        row.addWidget(self._voice_btn, 0, Qt.AlignmentFlag.AlignBottom)
        row.addWidget(self._chat_btn, 0, Qt.AlignmentFlag.AlignBottom)
        row.addWidget(self._send_btn, 0, Qt.AlignmentFlag.AlignBottom)
        vbox.addLayout(row)

        # 3. Slash Command Suggestions Strip (shown only when input starts with '/')
        self._slash_strip = QWidget(self._container)
        slash_layout = QHBoxLayout(self._slash_strip)
        slash_layout.setContentsMargins(0, 0, 0, 0)
        slash_layout.setSpacing(5)
        self._slash_buttons: list[tuple[str, QPushButton]] = []
        for cmd_tok, desc in _SLASH_HINTS:
            btn = QPushButton(cmd_tok.strip(), self._slash_strip)
            btn.setObjectName("SpotlightChip")
            btn.setToolTip(desc)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, tok=cmd_tok: self._apply_slash_command(tok))
            slash_layout.addWidget(btn, 0)
            self._slash_buttons.append((cmd_tok, btn))
        slash_layout.addStretch(1)
        self._slash_strip.hide()
        vbox.addWidget(self._slash_strip)

        # 4. Live Thinking / Tool Execution Status Pill
        self._status_pill = QLabel("", self._container)
        self._status_pill.setObjectName("SpotlightStatusPill")
        self._status_pill.setWordWrap(True)
        self._status_pill.hide()
        vbox.addWidget(self._status_pill)

        # 5. Scrollable Rich Streaming Answer Stage (clamped to max 360px)
        self._answer_scroll = QScrollArea(self._container)
        self._answer_scroll.setObjectName("SpotlightAnswerScroll")
        self._answer_scroll.setWidgetResizable(True)
        self._answer_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._answer_scroll.setMaximumHeight(360)

        self._answer_host = QWidget(self._answer_scroll)
        self._answer_host.setObjectName("SpotlightAnswerHost")
        self._answer_layout = QVBoxLayout(self._answer_host)
        self._answer_layout.setContentsMargins(10, 8, 10, 8)
        self._answer_layout.setSpacing(6)

        self._query_header_lbl = QLabel("", self._answer_host)
        self._query_header_lbl.setObjectName("SpotlightQueryHeader")
        self._query_header_lbl.setWordWrap(True)
        self._query_header_lbl.hide()
        self._answer_layout.addWidget(self._query_header_lbl)

        # Primary prose/preview label (kept accessible as self._preview_label for compatibility)
        self._preview_label = QLabel("", self._answer_host)
        self._preview_label.setObjectName("SpotlightPreview")
        self._preview_label.setWordWrap(True)
        self._preview_label.setTextFormat(Qt.TextFormat.RichText)
        self._preview_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._answer_layout.addWidget(self._preview_label)

        self._segments_host = QWidget(self._answer_host)
        self._segments_layout = QVBoxLayout(self._segments_host)
        self._segments_layout.setContentsMargins(0, 0, 0, 0)
        self._segments_layout.setSpacing(6)
        self._segments_host.hide()
        self._answer_layout.addWidget(self._segments_host)

        self._answer_scroll.setWidget(self._answer_host)
        self._answer_scroll.hide()
        vbox.addWidget(self._answer_scroll)

        # 6. Answer Footer Bar: Copy Answer | New Thread | Expand in Workbench
        self._footer_bar = QWidget(self._container)
        footer_row = QHBoxLayout(self._footer_bar)
        footer_row.setContentsMargins(0, 2, 0, 0)
        footer_row.setSpacing(6)

        self._copy_ans_btn = QPushButton("Copy Answer", self._footer_bar)
        self._copy_ans_btn.setObjectName("SpotlightMiniBtn")
        self._copy_ans_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_ans_btn.clicked.connect(self.copy_stream_answer)
        footer_row.addWidget(self._copy_ans_btn, 0)

        self._new_thread_btn = QPushButton("New", self._footer_bar)
        self._new_thread_btn.setObjectName("SpotlightMiniBtn")
        self._new_thread_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._new_thread_btn.setToolTip("Clear & start a fresh Spotlight thread (Ctrl+N)")
        self._new_thread_btn.clicked.connect(self.reset_thread)
        footer_row.addWidget(self._new_thread_btn, 0)

        footer_row.addStretch(1)

        self._expand_wb_btn = QPushButton("↗ Expand in Workbench", self._footer_bar)
        self._expand_wb_btn.setObjectName("SpotlightExpandBtn")
        self._expand_wb_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._expand_wb_btn.setToolTip("Continue this exact conversation in Kiri Workbench (Ctrl+Enter)")
        self._expand_wb_btn.clicked.connect(self._on_expand_in_workbench)
        footer_row.addWidget(self._expand_wb_btn, 0)

        self._footer_bar.hide()
        vbox.addWidget(self._footer_bar)

        outer.addWidget(self._container)

        self._voice_anim_timer = QTimer(self)
        self._voice_anim_timer.setInterval(50)
        self._voice_anim_timer.timeout.connect(self._tick_voice_waveform)

        self.setFixedWidth(self._bar_width)
        self._apply_status_style()
        self.adjustSize()

    @staticmethod
    def _new_thread_id() -> str:
        return f"spot_{uuid.uuid4().hex[:10]}"

    @property
    def thread_id(self) -> str:
        return self._thread_id

    @property
    def is_streaming(self) -> bool:
        return self._is_streaming

    def set_trust_mode(self, trust_mode: str) -> None:
        clean = str(trust_mode or "full_auto").strip().lower()
        self._trust_mode = clean
        label_map = {"plan": "PLAN", "supervised": "SUPERVISED", "full_auto": "AUTO"}
        self._trust_label.setText(label_map.get(clean, "AUTO"))

    def set_active_window_context(self, title: str, process: str = "", hwnd: int = 0) -> None:
        t_clean = " ".join(str(title or "").split()).strip()
        p_clean = str(process or "").strip()
        self._active_win_title = t_clean
        self._active_win_process = p_clean
        self._active_win_hwnd = int(hwnd or 0)
        if not t_clean and not p_clean:
            self._vision_btn.setText("🖥 Active Screen")
            self._vision_btn.setToolTip("Attach active window context & screenshot (Alt+W)")
            return
        proc_short = Path(p_clean).stem if p_clean else ""
        display = f"{proc_short} · {t_clean}" if (proc_short and t_clean) else (t_clean or proc_short)
        if len(display) > 36:
            display = display[:35].rstrip() + "…"
        self._vision_btn.setText(f"🖥 {display}")
        self._vision_btn.setToolTip(f"Attach active window ({p_clean}: {t_clean}) — Alt+W")

    def set_voice_state(self, state: str, level: float = 0.0) -> None:
        self._voice_state = str(state or "idle").strip().lower()
        self._voice_level = max(0.0, min(1.0, float(level or 0.0)))
        if self._voice_state in ("listening", "speaking"):
            if not self._voice_anim_timer.isActive():
                self._voice_anim_timer.start()
            if self._voice_state == "listening":
                self._status_pill.setText("🎙 Listening... speak now (press Alt+V to finish)")
                self._status_pill.show()
                self._reflow_geometry()
        else:
            self._voice_anim_timer.stop()
            if self._status_pill.text().startswith("🎙"):
                self._status_pill.hide()
                self._reflow_geometry()
        self._voice_btn.set_voice_visual(self._voice_state, self._voice_level, self._voice_phase)

    def _tick_voice_waveform(self) -> None:
        self._voice_phase = (self._voice_phase + 0.45) % (2.0 * math.pi)
        self._voice_btn.set_voice_visual(self._voice_state, self._voice_level, self._voice_phase)

    # ------------------------------------------------------------------
    # Live Streaming & Tool Status Lifecycle
    # ------------------------------------------------------------------
    def start_stream(self, stream_id: str = "") -> None:
        self._active_stream_id = str(stream_id or "")
        self._is_streaming = True
        self._stream_buffer = ""
        self._thinking_buffer = ""
        self._clear_rendered_segments()
        self._preview_label.clear()
        self._preview_label.show()
        self._status_pill.setText("✦ Thinking...")
        self._status_pill.show()
        self._footer_bar.show()
        self._send_btn.set_kind("stop", "Stop generation (Esc)")
        self._reflow_geometry()

    def append_thinking_delta(self, delta: str) -> None:
        if not delta:
            return
        self._thinking_buffer += str(delta)
        snippet = " ".join(self._thinking_buffer.split())[-110:]
        self._status_pill.setText(f"✦ {snippet}" if snippet else "✦ Thinking...")
        if not self._status_pill.isVisible():
            self._status_pill.show()
            self._reflow_geometry()

    def set_tool_status(self, tool_name: str, status: str = "running", summary: str = "") -> None:
        tname = str(tool_name or "tool").strip()
        st = str(status or "running").strip().lower()
        detail = str(summary or "").strip()
        if st in ("done", "completed") and self._stream_buffer:
            self._status_pill.hide()
        else:
            prefix = "⚙" if st == "running" else ("✓" if st in ("done", "completed") else "⚠")
            txt = f"{prefix} {tname}: {detail}" if detail else f"{prefix} {tname} ({st})"
            self._status_pill.setText(txt[:120])
            self._status_pill.show()
        self._reflow_geometry()

    def append_stream_delta(self, delta: str) -> None:
        if not delta:
            return
        self._is_streaming = True
        self._stream_buffer += str(delta)
        if self._status_pill.isVisible() and self._status_pill.text().startswith("✦"):
            self._status_pill.hide()
        self._preview_label.setText(render_spotlight_prose_html(self._stream_buffer[-4000:]))
        self._preview_label.show()
        self._segments_host.hide()
        if not self._answer_scroll.isVisible():
            self._answer_scroll.show()
        if not self._footer_bar.isVisible():
            self._footer_bar.show()
        self._send_btn.set_kind("stop", "Stop generation (Esc)")
        self._reflow_geometry()
        self._scroll_answer_to_bottom()

    def finish_stream(self, final_text: str = "", *, cancelled: bool = False) -> None:
        self._is_streaming = False
        self._send_btn.set_kind("send", "Ask Kiri (Enter)")
        if final_text:
            self._stream_buffer = str(final_text)
        if cancelled:
            self._status_pill.setText("⏹ Generation stopped")
            self._status_pill.show()
        else:
            self._status_pill.hide()

        if self._stream_buffer.strip():
            self._render_final_segments(self._stream_buffer)
            self._answer_scroll.show()
            self._footer_bar.show()
            self._input.setPlaceholderText(_FOLLOWUP_PLACEHOLDER)
        self._reflow_geometry()

    def clear_stream(self) -> None:
        self._is_streaming = False
        self._active_stream_id = ""
        self._stream_buffer = ""
        self._thinking_buffer = ""
        self._preview_label.clear()
        self._query_header_lbl.clear()
        self._query_header_lbl.hide()
        self._clear_rendered_segments()
        self._status_pill.clear()
        self._status_pill.hide()
        self._answer_scroll.hide()
        self._footer_bar.hide()
        self._send_btn.set_kind("send", "Ask Kiri (Enter)")
        self._reflow_geometry()

    def _clear_rendered_segments(self) -> None:
        while self._segments_layout.count():
            item = self._segments_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._segments_host.hide()

    def _render_final_segments(self, full_text: str) -> None:
        self._clear_rendered_segments()
        blocks = _split_markdown_blocks(full_text)
        has_code = any(kind == "code" for kind, _, _ in blocks)
        if not has_code:
            self._preview_label.setText(render_spotlight_prose_html(full_text))
            self._preview_label.show()
            return

        # Keep full text in hidden _preview_label for programmatic inspection while showing rich blocks
        self._preview_label.setText(render_spotlight_prose_html(full_text))
        self._preview_label.hide()
        for kind, lang, body in blocks:
            if kind == "code":
                self._segments_layout.addWidget(_CodeSegmentCard(lang, body, self._segments_host))
            else:
                lbl = QLabel(render_spotlight_prose_html(body), self._segments_host)
                lbl.setWordWrap(True)
                lbl.setTextFormat(Qt.TextFormat.RichText)
                lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                lbl.setStyleSheet("color:#E2E8F0;font-size:13px;background:transparent;border:none;")
                self._segments_layout.addWidget(lbl)
        self._segments_host.show()

    def _scroll_answer_to_bottom(self) -> None:
        sb = self._answer_scroll.verticalScrollBar()
        if sb is not None:
            QTimer.singleShot(0, lambda: sb.setValue(sb.maximum()))

    def copy_stream_answer(self) -> bool:
        if not self._stream_buffer.strip():
            return False
        cb = QGuiApplication.clipboard()
        if cb is None:
            return False
        cb.setText(self._stream_buffer)
        self._copy_ans_btn.setText("Copied ✓")
        QTimer.singleShot(1300, lambda: self._copy_ans_btn.setText("Copy Answer"))
        return True

    def reset_thread(self) -> None:
        self._thread_id = self._new_thread_id()
        self._last_user_query = ""
        self.clear_attachments()
        self.clear_stream()
        self._apply_status_style()
        self._input.setFocus()

    # ------------------------------------------------------------------
    # Multimodal Attachments: Region Snip, Clipboard Paste, File Drop
    # ------------------------------------------------------------------
    def trigger_screen_snip(self) -> None:
        if self._snip_in_progress:
            return
        self._snip_in_progress = True
        if self._snip_overlay is None:
            ov = ScreenSnipOverlay()
            ov.snip_captured.connect(self._on_snip_captured)
            ov.snip_cancelled.connect(self._on_snip_cancelled)
            self._snip_overlay = ov
        was_vis = self.isVisible()
        if was_vis:
            self.hide()
        QTimer.singleShot(70, self._snip_overlay.start_capture)

    def _on_snip_captured(self, pm: QPixmap, meta: dict[str, Any]) -> None:
        self._snip_in_progress = False
        self._add_pixmap_attachment(pm, prefix="snip", meta=meta)
        self._restore_after_snip()

    def _on_snip_cancelled(self) -> None:
        self._snip_in_progress = False
        self._restore_after_snip()

    def _restore_after_snip(self) -> None:
        self._shown_at_ts = time.monotonic()
        self.show()
        self.raise_()
        self.activateWindow()
        _force_win32_focus(int(self.winId()))
        self._input.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self._reflow_geometry()

    def _on_image_pasted(self, pm: QPixmap) -> None:
        self._add_pixmap_attachment(pm, prefix="clipboard")

    def _add_pixmap_attachment(
        self,
        pm: QPixmap,
        *,
        prefix: str = "snip",
        meta: dict[str, Any] | None = None,
    ) -> None:
        b64 = _pixmap_to_png_b64(pm)
        if not b64:
            return
        self._snip_seq += 1
        att_id = f"{prefix}_{self._snip_seq}"
        thumb = pm.scaled(36, 24, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        if thumb.width() > 36 or thumb.height() > 24:
            thumb = thumb.copy(max(0, (thumb.width() - 36) // 2), max(0, (thumb.height() - 24) // 2), 36, 24)
        entry: dict[str, Any] = {
            "id": att_id,
            "kind": "image",
            "name": f"{att_id}.png",
            "mime": "image/png",
            "data_b64": b64,
            "width": int(pm.width()),
            "height": int(pm.height()),
            "thumb": thumb,
        }
        if meta:
            entry["region"] = dict(meta)
        self._attachments.append(entry)
        self._rebuild_attachment_chips()

    def add_file_attachments(self, paths: list[str]) -> None:
        added = False
        for raw in paths:
            p_str = str(raw or "").strip()
            if not p_str:
                continue
            p = Path(p_str)
            if not p.exists():
                continue
            ext = p.suffix.lower()
            is_img = ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
            thumb = QPixmap(str(p)).scaled(36, 24, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation) if is_img else QPixmap()
            self._snip_seq += 1
            self._attachments.append(
                {
                    "id": f"file_{self._snip_seq}",
                    "kind": "image" if is_img else "file",
                    "path": str(p),
                    "name": p.name,
                    "thumb": thumb,
                }
            )
            added = True
        if added:
            self._rebuild_attachment_chips()

    def remove_attachment(self, att_id: str) -> None:
        self._attachments = [a for a in self._attachments if a.get("id") != att_id]
        self._rebuild_attachment_chips()

    def clear_attachments(self) -> None:
        self._attachments.clear()
        self._rebuild_attachment_chips()

    def _rebuild_attachment_chips(self) -> None:
        while self._thumbs_layout.count():
            item = self._thumbs_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not self._attachments:
            self._thumbs_host.hide()
            self._snip_btn.set_active_highlight(False)
            self._reflow_geometry()
            return

        self._snip_btn.set_active_highlight(True)
        for att in self._attachments[:5]:
            att_id = str(att["id"])
            chip = QFrame(self._thumbs_host)
            chip.setObjectName("SpotlightThumbChip")
            crow = QHBoxLayout(chip)
            crow.setContentsMargins(3, 2, 4, 2)
            crow.setSpacing(4)

            thumb: QPixmap = att.get("thumb", QPixmap())
            if isinstance(thumb, QPixmap) and not thumb.isNull():
                img_lbl = QLabel(chip)
                img_lbl.setPixmap(thumb)
                img_lbl.setFixedSize(36, 24)
                crow.addWidget(img_lbl)
            else:
                name_lbl = QLabel(str(att.get("name", "file"))[:16], chip)
                name_lbl.setStyleSheet("color:#E2E8F0;font-size:10px;")
                crow.addWidget(name_lbl)

            rm_btn = QPushButton("×", chip)
            rm_btn.setFixedSize(16, 16)
            rm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            rm_btn.setStyleSheet(
                "QPushButton{background:transparent;border:none;color:#94A3B8;font-size:12px;font-weight:700;padding:0;}"
                "QPushButton:hover{color:#F87171;}"
            )
            rm_btn.clicked.connect(lambda _c=False, aid=att_id: self.remove_attachment(aid))
            crow.addWidget(rm_btn)
            self._thumbs_layout.addWidget(chip)

        self._thumbs_host.show()
        self._reflow_geometry()

    def dragEnterEvent(self, event: Any) -> None:
        md = event.mimeData() if hasattr(event, "mimeData") else None
        if md is not None and (md.hasUrls() or md.hasImage()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: Any) -> None:
        md = event.mimeData() if hasattr(event, "mimeData") else None
        if md is not None:
            if md.hasImage():
                img = md.imageData()
                if isinstance(img, QImage) and not img.isNull():
                    self._add_pixmap_attachment(QPixmap.fromImage(img), prefix="drop")
                    event.acceptProposedAction()
                    return
            if md.hasUrls():
                files = [u.toLocalFile() for u in md.urls() if u.isLocalFile() and u.toLocalFile()]
                if files:
                    self.add_file_attachments(files)
                    event.acceptProposedAction()
                    return
        super().dropEvent(event)

    # ------------------------------------------------------------------
    # Styling, Positioning & Submit Actions
    # ------------------------------------------------------------------
    def _apply_status_style(self) -> None:
        if self._snark_locked:
            container_border = "rgba(130, 175, 155, 0.72)"
            focus_border = "#82AF9B"
        elif self._privacy_mode:
            container_border = "rgba(215, 168, 90, 0.78)"
            focus_border = "#D7A85A"
        else:
            container_border = "rgba(124, 108, 255, 0.52)"
            focus_border = "#8B7CFF"

        if self._privacy_mode:
            self._input.setPlaceholderText(_PRIVACY_PLACEHOLDER)
            self._container.setToolTip("Privacy Mode active (Local Ollama only)")
        else:
            has_ans = bool(self._stream_buffer.strip())
            self._input.setPlaceholderText(_FOLLOWUP_PLACEHOLDER if has_ans else _DEFAULT_PLACEHOLDER)
            self._container.setToolTip("")

        self.setStyleSheet(
            f"""
            QFrame#QuickReplyContainer {{
                background-color: rgba(11, 14, 22, 246);
                border: 1.2px solid {container_border};
                border-radius: 16px;
            }}
            QPlainTextEdit#QuickReplyInput {{
                background-color: rgba(20, 25, 38, 232);
                color: #F1F5F9;
                border: 1px solid rgba(148, 163, 184, 0.22);
                border-radius: 10px;
                padding: 6px 10px;
                font-family: "Segoe UI Variable Text", "Segoe UI", sans-serif;
                font-size: 14px;
                selection-background-color: #7C6CFF;
            }}
            QPlainTextEdit#QuickReplyInput:focus {{
                border-color: {focus_border};
                background-color: rgba(24, 30, 46, 245);
            }}
            QPushButton#VisionToggleButton {{
                background-color: rgba(24, 30, 45, 210);
                color: #94A3B8;
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 8px;
                padding: 3px 9px;
                font-family: "Segoe UI", sans-serif;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton#VisionToggleButton:hover {{
                background-color: rgba(38, 46, 68, 235);
                border-color: rgba(124, 108, 255, 0.65);
                color: #EEF2FF;
            }}
            QPushButton#VisionToggleButton:checked {{
                background-color: rgba(124, 108, 255, 0.24);
                color: #EEF2FF;
                border-color: #8B7CFF;
            }}
            QLabel#TrustBadge {{
                background-color: rgba(124, 108, 255, 0.20);
                color: #C4B5FD;
                border: 1px solid rgba(124, 108, 255, 0.35);
                border-radius: 6px;
                padding: 2px 7px;
                font-size: 10px;
                font-weight: 700;
            }}
            QLabel#SpotlightHintLabel {{
                color: #64748B;
                font-size: 10px;
            }}
            QFrame#SpotlightThumbChip {{
                background-color: rgba(26, 32, 48, 235);
                border: 1px solid rgba(124, 108, 255, 0.45);
                border-radius: 6px;
            }}
            QPushButton#SpotlightChip {{
                background-color: rgba(26, 32, 48, 195);
                color: #CBD5E1;
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 8px;
                padding: 3px 9px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton#SpotlightChip:hover {{
                color: #FFFFFF;
                border-color: #8B7CFF;
                background-color: rgba(124, 108, 255, 0.22);
            }}
            QLabel#SpotlightStatusPill {{
                background-color: rgba(22, 27, 42, 220);
                color: #A5B4FC;
                border: 1px solid rgba(124, 108, 255, 0.28);
                border-radius: 8px;
                padding: 5px 10px;
                font-size: 11px;
                font-weight: 600;
            }}
            QScrollArea#SpotlightAnswerScroll {{
                background-color: rgba(16, 20, 31, 228);
                border: 1px solid rgba(148, 163, 184, 0.16);
                border-radius: 10px;
            }}
            QWidget#SpotlightAnswerHost {{
                background: transparent;
            }}
            QLabel#SpotlightQueryHeader {{
                color: #94A3B8;
                font-size: 11px;
                font-weight: 600;
                padding-bottom: 4px;
                border-bottom: 1px solid rgba(148, 163, 184, 0.12);
            }}
            QLabel#SpotlightPreview {{
                background: transparent;
                color: #E2E8F0;
                font-size: 13px;
            }}
            QFrame#SpotlightCodeCard {{
                background-color: #0B0E16;
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 8px;
            }}
            QFrame#SpotlightCodeHeader {{
                background-color: rgba(24, 30, 45, 200);
                border-bottom: 1px solid rgba(148, 163, 184, 0.14);
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
            }}
            QPushButton#SpotlightMiniBtn {{
                background-color: rgba(28, 34, 50, 210);
                color: #CBD5E1;
                border: 1px solid rgba(148, 163, 184, 0.20);
                border-radius: 7px;
                padding: 3px 9px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton#SpotlightMiniBtn:hover {{
                background-color: rgba(45, 54, 78, 240);
                border-color: #8B7CFF;
                color: #FFFFFF;
            }}
            QPushButton#SpotlightExpandBtn {{
                background-color: rgba(124, 108, 255, 0.22);
                color: #DDD6FE;
                border: 1px solid rgba(139, 124, 255, 0.55);
                border-radius: 7px;
                padding: 4px 11px;
                font-size: 11px;
                font-weight: 700;
            }}
            QPushButton#SpotlightExpandBtn:hover {{
                background-color: #7C6CFF;
                color: #FFFFFF;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 7px;
                margin: 2px;
            }}
            QScrollBar::handle:vertical {{
                background: rgba(148, 163, 184, 0.28);
                border-radius: 3px;
                min-height: 20px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            """
        )

    def _active_monitor_avail_rect(
        self,
        fallback_avail: tuple[int, int, int, int] | None = None,
    ) -> tuple[int, int, int, int]:
        scr = QGuiApplication.screenAt(QCursor.pos()) or self.screen() or QGuiApplication.primaryScreen()
        if scr is not None:
            g = scr.availableGeometry()
            return (g.x(), g.y(), g.width(), g.height())
        if fallback_avail is not None:
            return fallback_avail
        return (0, 0, 1920, 1080)

    def _reflow_geometry(self) -> None:
        self.setFixedWidth(self._bar_width)
        if self._answer_scroll.isVisible():
            content_h = min(360, max(72, self._answer_host.sizeHint().height() + 12))
            self._answer_scroll.setMinimumHeight(min(140, content_h))
            self._answer_scroll.setMaximumHeight(360)
        self.adjustSize()
        avail = self._current_avail_rect or self._active_monitor_avail_rect()
        if self._spotlight_centered:
            x, y = compute_spotlight_position(avail, (self.width(), self.height()))
        else:
            x, y = clamp_quick_reply_position(
                self._last_avatar_rect,
                avail,
                (self.width(), self.height()),
                gap_px=self._gap_px,
            )
        self.move(x, y)

    def reposition(
        self,
        avatar_rect: tuple[int, int, int, int],
        avail_rect: tuple[int, int, int, int],
    ) -> None:
        self._last_avatar_rect = avatar_rect
        self._current_avail_rect = self._active_monitor_avail_rect(avail_rect) if self._spotlight_centered else avail_rect
        self._reflow_geometry()

    def show_anchored(
        self,
        avatar_rect: tuple[int, int, int, int],
        avail_rect: tuple[int, int, int, int],
        *,
        privacy_mode: bool = False,
        snark_locked: bool = False,
        preserve_state: bool = False,
    ) -> None:
        self._privacy_mode = bool(privacy_mode)
        self._snark_locked = bool(snark_locked)
        self._last_avatar_rect = avatar_rect
        self._current_avail_rect = self._active_monitor_avail_rect(avail_rect) if self._spotlight_centered else avail_rect
        self._apply_status_style()
        if not preserve_state and not self._is_streaming:
            self._input.clear()
            self._slash_strip.hide()
            if not self._stream_buffer:
                self._vision_btn.setChecked(False)
                self.clear_attachments()
                self.clear_stream()
        self._shown_at_ts = time.monotonic()
        self._reflow_geometry()
        self.show()
        self.raise_()
        self.activateWindow()
        _force_win32_focus(int(self.winId()))
        self._input.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def dismiss(self, *, force_clear: bool = True) -> None:
        if self._dismissing:
            return
        self._dismissing = True
        try:
            if force_clear:
                self._input.clear()
                self._slash_strip.hide()
                self._vision_btn.setChecked(False)
                self.clear_attachments()
                self.clear_stream()
            if self.isVisible():
                self.hide()
            self.dismissed.emit()
        finally:
            self._dismissing = False

    def _on_input_text_changed(self) -> None:
        txt = self._input.toPlainText().lstrip()
        show_slash = txt.startswith("/") and "\n" not in txt and len(txt) <= 18
        if show_slash != self._slash_strip.isVisible():
            self._slash_strip.setVisible(show_slash)
            self._reflow_geometry()

    def _apply_slash_command(self, cmd_tok: str) -> None:
        clean = cmd_tok.strip().lower()
        if clean == "/snip":
            self._input.clear()
            self.trigger_screen_snip()
            return
        if clean == "/voice":
            self._input.clear()
            self._on_voice_clicked()
            return
        if clean == "/new":
            self._input.clear()
            self.reset_thread()
            return
        if clean == "/memory":
            self._input.clear()
            self.dismiss()
            self.expand_workbench_requested.emit("memory", "")
            return
        if clean == "/studio":
            self._input.clear()
            self.dismiss()
            self.expand_workbench_requested.emit("studio", "")
            return
        self._input.setText(cmd_tok)
        self._input.setFocus()

    def _recall_last_query(self) -> None:
        if self._last_submitted_query:
            self._input.setText(self._last_submitted_query)

    def _on_voice_clicked(self) -> None:
        self.voice_toggle_requested.emit()

    def _on_send_or_stop_clicked(self) -> None:
        if self._is_streaming:
            self.cancel_stream_requested.emit(self._thread_id, self._active_stream_id)
            self.finish_stream(cancelled=True)
            return
        self._on_submit()

    def _submit_direct(self, text: str, include_vision: bool) -> None:
        clean = str(text or "").strip()
        if not clean and not self._attachments:
            return
        if not clean and self._attachments:
            clean = "Analyze this screen snip and help me with it."

        # Slash command direct intercepts
        low = clean.lower()
        if low == "/snip":
            self._input.clear()
            self.trigger_screen_snip()
            return
        if low == "/voice":
            self._input.clear()
            self._on_voice_clicked()
            return
        if low == "/new":
            self._input.clear()
            self.reset_thread()
            return
        if low in ("/memory", "/studio", "/runs", "/capabilities"):
            route = low[1:]
            self._input.clear()
            self.dismiss()
            self.expand_workbench_requested.emit(route, "")
            return

        self._last_submitted_query = clean
        self._last_user_query = clean

        wire_attachments: list[dict[str, Any]] = []
        for a in self._attachments:
            item = {k: v for k, v in a.items() if k not in ("thumb", "id")}
            wire_attachments.append(item)

        context_refs: list[dict[str, Any]] = []
        active_win: dict[str, Any] = {}
        if include_vision and (self._active_win_title or self._active_win_process):
            active_win = {
                "title": self._active_win_title,
                "process": self._active_win_process,
                "hwnd": self._active_win_hwnd,
            }
            context_refs.append(
                {
                    "kind": "window",
                    "title": self._active_win_title,
                    "process": self._active_win_process,
                    "hwnd": self._active_win_hwnd,
                }
            )

        payload = {
            "text": clean,
            "include_vision": bool(include_vision),
            "thread_id": self._thread_id,
            "attachments": wire_attachments,
            "context_refs": context_refs,
            "active_window": active_win,
            "stream_mode": True,
            "surface": "spotlight",
        }

        self._input.clear()
        self._slash_strip.hide()
        self._vision_btn.setChecked(False)
        self.clear_attachments()

        # Stay open and transition directly into the live-streaming answer drawer!
        self._query_header_lbl.setText(f"You: {clean[:140]}")
        self._query_header_lbl.show()
        self.start_stream()

        self.spotlight_submitted.emit(payload)
        self.submitted.emit(clean, bool(include_vision))

    def _on_submit(self) -> None:
        text = self._input.toPlainText().strip()
        if not text and not self._attachments:
            return
        include_vision = self._vision_btn.isChecked()
        self._submit_direct(text, include_vision)

    def _on_open_chat(self) -> None:
        self._on_expand_in_workbench()

    def _on_expand_in_workbench(self) -> None:
        tid = self._thread_id if (self._last_user_query or self._stream_buffer) else ""
        self.hide()
        self.expand_workbench_requested.emit("chat", tid)
        self.open_chat_requested.emit()

    def _on_escape_action(self) -> None:
        if self._is_streaming:
            self.cancel_stream_requested.emit(self._thread_id, self._active_stream_id)
            self.finish_stream(cancelled=True)
            return
        self.dismiss()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self._on_escape_action()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.WindowDeactivate and self.isVisible() and not self._dismissing:
            # Never wipe an active snip, an in-flight stream, an on-screen answer, or a typed draft!
            grace_active = (time.monotonic() - self._shown_at_ts) < 0.30
            has_content = bool(
                self._input.toPlainText().strip()
                or self._attachments
                or self._stream_buffer.strip()
            )
            if not (self._snip_in_progress or self._is_streaming or grace_active or has_content):
                self.dismiss()
        super().changeEvent(event)
