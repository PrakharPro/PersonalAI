from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Iterable
import ctypes
import ctypes.wintypes as wt
import gc
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import QObject, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QGuiApplication,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPixmapCache,
)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from ui.protocol import (
    CHAT_WINDOW_TITLE,
    OVERLAY_WINDOW_TITLE,
    VALID_POSES,
    decode_message,
    encode_message,
    is_valid_pose,
    msg_avatar_clicked,
    msg_avatar_moved,
    msg_avatar_poked,
    msg_hello,
    msg_quick_reply,
    msg_quit_app,
    msg_request_pose,
    msg_set_contract,
    msg_toggle_privacy_mode,
    msg_toggle_screen_peek,
    msg_toggle_snark_lock,
    msg_trigger_test_bubble,
    normalize_props,
)
from ui.ws_lite import LiteWebSocketClient, WsClosed

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
DEFAULT_PREFS_PATH = PROJECT_ROOT / "data" / "overlay_prefs.json"

_DRAG_THRESHOLD_PX = 8
_POKE_WINDOW_S = 4.0
_POKE_THRESHOLD = 3


def play_micro_sfx(
    name: str,
    *,
    enabled: bool = True,
    assets_dir: Path | None = None,
) -> bool:
    """Play a soft local .wav cue asynchronously via stdlib winsound (0 MB idle overhead)."""
    if not enabled or sys.platform != "win32":
        return False
    wav_path = (assets_dir or ASSETS_DIR) / "sfx" / f"{name}.wav"
    if not wav_path.is_file():
        return False
    try:
        import winsound

        flags = winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT
        return bool(winsound.PlaySound(str(wav_path), flags))
    except Exception:
        return False


def classify_edge(
    x: int,
    y: int,
    w: int,
    h: int,
    avail_rect: tuple[int, int, int, int],
    *,
    margin: int = 48,
) -> str:
    """Classify which screen edge/corner the avatar is resting near."""
    vx, vy, vw, vh = avail_rect
    left = x <= vx + margin
    right = (x + w) >= (vx + vw - margin)
    top = y <= vy + margin
    bottom = (y + h) >= (vy + vh - margin)
    if top and left:
        return "top-left"
    if top and right:
        return "top-right"
    if bottom and left:
        return "bottom-left"
    if bottom and right:
        return "bottom-right"
    if left:
        return "left"
    if right:
        return "right"
    if top:
        return "top"
    if bottom:
        return "bottom"
    return "center"


def _load_overlay_prefs(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_overlay_prefs(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass

_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_WIN = 0x0008
_MOD_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312

_MODIFIER_TOKENS: dict[str, int] = {
    "alt": _MOD_ALT,
    "ctrl": _MOD_CONTROL,
    "control": _MOD_CONTROL,
    "shift": _MOD_SHIFT,
    "win": _MOD_WIN,
}

_SPECIAL_VK_CODES: dict[str, int] = {
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "grave": 0xC0,
    "~": 0xC0,
    "`": 0xC0,
}


def parse_win32_hotkey(spec: str) -> tuple[int, int] | None:
    """Parse a hotkey spec like 'ctrl+alt+space' into (modifiers | MOD_NOREPEAT, vk_code)."""
    raw = str(spec or "").strip().lower()
    if not raw or raw in {"none", "off", "disabled"}:
        return None
    parts = [part.strip() for part in raw.split("+") if part.strip()]
    if not parts:
        return None

    modifiers = 0
    vk_code: int | None = None
    for token in parts:
        if token in _MODIFIER_TOKENS:
            modifiers |= _MODIFIER_TOKENS[token]
            continue
        if vk_code is not None:
            return None
        if token in _SPECIAL_VK_CODES:
            vk_code = _SPECIAL_VK_CODES[token]
        elif len(token) == 1 and "a" <= token <= "z":
            vk_code = ord(token.upper())
        elif len(token) == 1 and "0" <= token <= "9":
            vk_code = ord(token)
        elif token.startswith("f") and token[1:].isdigit():
            fn = int(token[1:])
            if 1 <= fn <= 12:
                vk_code = 0x70 + (fn - 1)
            else:
                return None
        else:
            return None

    if modifiers == 0 or vk_code is None:
        return None
    return (modifiers | _MOD_NOREPEAT, vk_code)

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _LONG_PTR = ctypes.c_ssize_t
    _HWND = ctypes.c_void_p
    _user32.GetWindowLongPtrW.argtypes = [_HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = _LONG_PTR
    _user32.SetWindowLongPtrW.argtypes = [_HWND, ctypes.c_int, _LONG_PTR]
    _user32.SetWindowLongPtrW.restype = _LONG_PTR
    _user32.SetWindowPos.argtypes = [
        _HWND,
        _HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    _user32.SetWindowPos.restype = ctypes.c_int

    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wt.DWORD),
            ("biWidth", wt.LONG),
            ("biHeight", wt.LONG),
            ("biPlanes", wt.WORD),
            ("biBitCount", wt.WORD),
            ("biCompression", wt.DWORD),
            ("biSizeImage", wt.DWORD),
            ("biXPelsPerMeter", wt.LONG),
            ("biYPelsPerMeter", wt.LONG),
            ("biClrUsed", wt.DWORD),
            ("biClrImportant", wt.DWORD),
        ]

    _gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    _gdi32.CreateCompatibleDC.restype = wt.HDC
    _gdi32.CreateDIBSection.argtypes = [
        wt.HDC,
        ctypes.POINTER(_BITMAPINFOHEADER),
        wt.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wt.HANDLE,
        wt.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = wt.HBITMAP
    _gdi32.CreateFontW.argtypes = [ctypes.c_int] * 5 + [wt.DWORD] * 8 + [wt.LPCWSTR]
    _gdi32.CreateFontW.restype = wt.HFONT
    _gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    _gdi32.SelectObject.restype = wt.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    _gdi32.DeleteObject.restype = wt.BOOL
    _gdi32.DeleteDC.argtypes = [wt.HDC]
    _gdi32.DeleteDC.restype = wt.BOOL
    _gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
    _gdi32.SetBkMode.restype = ctypes.c_int
    _gdi32.SetTextColor.argtypes = [wt.HDC, wt.COLORREF]
    _gdi32.SetTextColor.restype = wt.COLORREF
    _user32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT]
    _user32.DrawTextW.restype = ctypes.c_int
    _user32.RegisterHotKey.argtypes = [_HWND, ctypes.c_int, wt.UINT, wt.UINT]
    _user32.RegisterHotKey.restype = wt.BOOL
    _user32.UnregisterHotKey.argtypes = [_HWND, ctypes.c_int]
    _user32.UnregisterHotKey.restype = wt.BOOL
    _user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    _user32.FindWindowW.restype = _HWND
    _user32.ShowWindow.argtypes = [_HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wt.BOOL
    _user32.SetForegroundWindow.argtypes = [_HWND]
    _user32.SetForegroundWindow.restype = wt.BOOL
else:  # pragma: no cover
    _user32 = None
    _gdi32 = None


def _focus_window_by_title(title: str) -> bool:
    """Restore and focus an existing top-level window matching `title` on Windows."""
    if sys.platform != "win32" or _user32 is None or not title:
        return False
    try:
        hwnd = _user32.FindWindowW(None, str(title))
        if not hwnd:
            return False
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        return bool(_user32.SetForegroundWindow(hwnd))
    except Exception:
        return False


def _apply_overlay_ex_styles(hwnd: int, *, click_through_full: bool) -> bool:
    """Toggle WS_EX_TRANSPARENT and ensure WS_EX_NOACTIVATE in-place via SetWindowLongPtrW."""
    if sys.platform != "win32" or _user32 is None or not hwnd:
        return False
    h = ctypes.c_void_p(hwnd)
    ex_style = int(_user32.GetWindowLongPtrW(h, _GWL_EXSTYLE))
    new_style = ex_style | _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW
    if click_through_full:
        new_style |= _WS_EX_TRANSPARENT
    else:
        new_style &= ~_WS_EX_TRANSPARENT
    _user32.SetWindowLongPtrW(h, _GWL_EXSTYLE, _LONG_PTR(new_style))
    return bool(
        _user32.SetWindowPos(
            h,
            None,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
        )
    )


class WsClientWorker(QObject):
    """Lightweight WebSocket sync client on a daemon thread with 0-polling blocking recv."""

    connected = Signal()
    disconnected = Signal()
    sync_received = Signal(dict)
    pose_received = Signal(dict)
    props_received = Signal(dict)
    visibility_received = Signal(dict)
    bubble_show_received = Signal(dict)
    bubble_clear_received = Signal(dict)
    shutdown_received = Signal()

    def __init__(self, ws_url: str, initial_pose: str = "chill") -> None:
        super().__init__()
        self._ws_url = ws_url
        self._initial_pose = initial_pose
        self._stop_event = threading.Event()
        self._ws_lock = threading.Lock()
        self._ws: LiteWebSocketClient | None = None
        self._thread: threading.Thread | None = None

    @property
    def ws_url(self) -> str:
        return self._ws_url

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="overlay-ws-client", daemon=True)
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
                    ws.send_text(encode_message(msg_hello(pid=os.getpid(), pose=self._initial_pose)))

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
                        elif mtype == "set_visibility":
                            self.visibility_received.emit(msg)
                        elif mtype == "show_bubble":
                            self.bubble_show_received.emit(msg)
                        elif mtype == "clear_bubble":
                            self.bubble_clear_received.emit(msg)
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


_MOOD_BORDER_COLORS: dict[str, tuple[int, int, int]] = {
    "chill": (110, 140, 175),
    "copilot": (95, 165, 225),
    "side_eye": (215, 168, 90),
    "exasperated": (215, 110, 95),
    "hype": (105, 195, 145),
    "grounded": (130, 175, 155),
    "sleepy": (145, 130, 195),
}

FOCUS_SESSION_PRESETS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "Deep Work / Coding",
        ("code", "python", "docs", "github", "stackoverflow", "terminal"),
        ("code.exe", "cursor.exe", "wt.exe"),
    ),
    (
        "Study / Reading",
        ("study", "lecture", "paper", "pdf", "notes", "course", "docs"),
        ("acrobat.exe",),
    ),
    (
        "Writing / Research",
        ("write", "draft", "doc", "markdown", "research", "notes"),
        ("winword.exe", "obsidian.exe", "notion.exe"),
    ),
)


def clamp_bubble_position(
    avatar_rect: tuple[int, int, int, int],
    avail_rect: tuple[int, int, int, int],
    bubble_size: tuple[int, int],
    *,
    gap_px: int = 8,
    edge_padding: int = 6,
) -> tuple[int, int, int]:
    """Compute (x, y, tail_x) anchored above the avatar and clamped inside available screen bounds."""
    ax, ay, aw, _ah = avatar_rect
    vx, vy, vw, vh = avail_rect
    bw, bh = bubble_size

    min_x = vx + edge_padding
    max_x = max(min_x, vx + vw - bw - edge_padding)
    raw_x = (ax + aw) - bw
    x = max(min_x, min(raw_x, max_x))

    min_y = vy + edge_padding
    max_y = max(min_y, vy + vh - bh - edge_padding)
    raw_y = ay - bh - gap_px
    y = max(min_y, min(raw_y, max_y))

    avatar_center_x = ax + (aw // 2)
    tail_margin = 18
    max_tail = max(tail_margin, bw - tail_margin)
    tail_x = max(tail_margin, min(avatar_center_x - x, max_tail))
    return int(x), int(y), int(tail_x)


def _render_bubble_text_win32(
    text: str,
    max_logical_width: int,
    *,
    font_px: int = 12,
    dpr: int = 2,
) -> tuple[QPixmap, int, int]:
    """Render wrapped bubble text via Win32 GDI DrawTextW to avoid Qt's +5.5 MB DirectWrite load."""
    if sys.platform != "win32" or _gdi32 is None or _user32 is None:  # pragma: no cover
        from PySide6.QtGui import QFont, QFontMetrics

        font = QFont("Segoe UI", 9)
        fm = QFontMetrics(font)
        rect = fm.boundingRect(QRect(0, 0, max_logical_width, 400), Qt.TextFlag.TextWordWrap, text)
        lw, lh = max(1, rect.width()), max(1, rect.height())
        pm = QPixmap(lw * dpr, lh * dpr)
        pm.fill(Qt.GlobalColor.transparent)
        pm.setDevicePixelRatio(float(dpr))
        p = QPainter(pm)
        p.setFont(font)
        p.setPen(QColor(238, 241, 246))
        p.drawText(QRect(0, 0, lw, lh), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.TextWordWrap, text)
        p.end()
        return pm, lw, lh

    scale = max(1, int(dpr))
    max_px_w = max(40, int(max_logical_width) * scale)
    hdc = _gdi32.CreateCompatibleDC(None)
    if not hdc:
        raise RuntimeError("CreateCompatibleDC failed")
    hfont = None
    old_font = None
    hbmp = None
    old_bmp = None
    try:
        # 4 = ANTIALIASED_QUALITY (grayscale coverage without ClearType color fringes)
        hfont = _gdi32.CreateFontW(-int(font_px) * scale, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, "Segoe UI")
        old_font = _gdi32.SelectObject(hdc, hfont)

        # DT_CALCRECT (0x0400) | DT_WORDBREAK (0x0010) | DT_NOPREFIX (0x0800)
        measure_rc = wt.RECT(0, 0, max_px_w, 800 * scale)
        _user32.DrawTextW(hdc, text, -1, ctypes.byref(measure_rc), 0x0C10)
        tw = max(1, min(max_px_w, int(measure_rc.right)))
        th = max(1, int(measure_rc.bottom))

        bmi = _BITMAPINFOHEADER(
            ctypes.sizeof(_BITMAPINFOHEADER),
            tw,
            -th,
            1,
            32,
            0,
            0,
            0,
            0,
            0,
            0,
        )
        bits = ctypes.c_void_p()
        hbmp = _gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            raise RuntimeError("CreateDIBSection failed")
        old_bmp = _gdi32.SelectObject(hdc, hbmp)

        _gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
        _gdi32.SetTextColor(hdc, 0x00FFFFFF)
        draw_rc = wt.RECT(0, 0, tw, th)
        _user32.DrawTextW(hdc, text, -1, ctypes.byref(draw_rc), 0x0810)
        raw = ctypes.string_at(bits.value, tw * th * 4)
    finally:
        if old_bmp is not None:
            _gdi32.SelectObject(hdc, old_bmp)
        if hbmp:
            _gdi32.DeleteObject(hbmp)
        if old_font is not None:
            _gdi32.SelectObject(hdc, old_font)
        if hfont:
            _gdi32.DeleteObject(hfont)
        _gdi32.DeleteDC(hdc)

    alpha = raw[1::4]
    alpha_img = QImage(alpha, tw, th, tw, QImage.Format.Format_Alpha8)
    tinted = QImage(tw, th, QImage.Format.Format_ARGB32_Premultiplied)
    tinted.fill(Qt.GlobalColor.transparent)
    p = QPainter(tinted)
    p.drawImage(0, 0, alpha_img)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    p.fillRect(0, 0, tw, th, QColor(238, 241, 246))
    p.end()

    pm = QPixmap.fromImage(tinted)
    pm.setDevicePixelRatio(float(scale))
    return pm, math.ceil(tw / scale), math.ceil(th / scale)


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


class SpeechBubbleWindow(QWidget):
    """Lightweight, non-activating speech bubble painted with QPainter + one-click Copy."""

    copied = Signal(str)
    open_chat_requested = Signal()

    _TAIL_HEIGHT = 7
    _PAD_X = 12
    _PAD_Y = 9
    _RADIUS = 10
    _COPY_BTN_SIZE = 20
    _COPY_BTN_GAP = 6

    def __init__(
        self,
        *,
        max_width: int = 240,
        fade_in_ms: int = 160,
        fade_out_ms: int = 240,
        gap_px: int = 8,
        fps: int = 30,
        click_through_full: bool = False,
    ) -> None:
        super().__init__(None)
        self._max_width = max(140, int(max_width))
        self._fade_in_ms = max(0, int(fade_in_ms))
        self._fade_out_ms = max(0, int(fade_out_ms))
        self._gap_px = max(2, int(gap_px))
        self._click_through_full = bool(click_through_full)

        self.setWindowTitle(OVERLAY_WINDOW_TITLE)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)

        self._text_pixmap: QPixmap | None = None
        self._text = ""
        self._mood = "chill"
        self._opacity = 0.0
        self._tail_x = 120
        self._hold_ms = 5500
        self._remaining_hold_ms = 0
        self._hold_started_ts = 0.0
        self._hovered = False
        self._hover_copy = False
        self._copied_feedback = False
        self._menu_open = False

        self._phase = "idle"  # idle | fade_in | hold | fade_out
        self._phase_start_ts = 0.0

        interval_ms = max(16, int(round(1000 / max(1, int(fps)))))
        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(interval_ms)
        self._fade_timer.timeout.connect(self._on_fade_tick)

        self._hold_timer = QTimer(self)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.timeout.connect(self._start_fade_out)

        self._copied_timer = QTimer(self)
        self._copied_timer.setSingleShot(True)
        self._copied_timer.timeout.connect(self._on_copied_feedback_done)

        self.set_click_through(self._click_through_full)

    def set_click_through(self, full: bool) -> None:
        self._click_through_full = bool(full)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._click_through_full)
        if self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)

    def _copy_btn_rect(self) -> QRect:
        x = max(self._PAD_X, self.width() - self._PAD_X - self._COPY_BTN_SIZE + 2)
        y = max(4, self._PAD_Y - 1)
        return QRect(x, y, self._COPY_BTN_SIZE, self._COPY_BTN_SIZE)

    def _start_hold_timer(self, duration_ms: int) -> None:
        dur = max(250, int(duration_ms))
        self._remaining_hold_ms = dur
        self._hold_started_ts = time.monotonic()
        self._hold_timer.start(dur)

    def _on_copied_feedback_done(self) -> None:
        self._copied_feedback = False
        if self.isVisible():
            self.update()

    def copy_text(self) -> bool:
        """Copy the current bubble text to the system clipboard without stealing focus."""
        if not self._text:
            return False
        if not _copy_to_clipboard(self._text):
            return False
        self._copied_feedback = True
        self._copied_timer.start(1400)
        if not self._hovered and self._phase in ("hold", "fade_out"):
            self._fade_timer.stop()
            self._opacity = 1.0
            self._phase = "hold"
            self._start_hold_timer(max(1800, self._remaining_hold_ms))
        self.copied.emit(self._text)
        if self.isVisible():
            self.update()
        return True

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)

    def reposition(
        self,
        avatar_rect: tuple[int, int, int, int],
        avail_rect: tuple[int, int, int, int],
    ) -> None:
        if not self._text:
            return
        x, y, tail_x = clamp_bubble_position(
            avatar_rect,
            avail_rect,
            (self.width(), self.height()),
            gap_px=self._gap_px,
        )
        self._tail_x = tail_x
        self.move(x, y)

    def show_message(
        self,
        *,
        text: str,
        mood: str,
        duration_ms: int,
        avatar_rect: tuple[int, int, int, int],
        avail_rect: tuple[int, int, int, int],
    ) -> None:
        clean = text.strip()
        if not clean:
            return
        self._fade_timer.stop()
        self._hold_timer.stop()
        self._copied_timer.stop()
        self._copied_feedback = False
        self._hover_copy = False
        self._remaining_hold_ms = 0

        inner_max = max(80, self._max_width - (self._PAD_X * 2) - self._COPY_BTN_SIZE - self._COPY_BTN_GAP)
        text_pm, text_w, text_h = _render_bubble_text_win32(clean, inner_max)
        self._text_pixmap = text_pm
        self._text = clean
        self._mood = mood if is_valid_pose(mood) else "chill"
        self._hold_ms = max(500, int(duration_ms))

        bw = max(96, min(self._max_width, text_w + self._PAD_X * 2 + self._COPY_BTN_SIZE + self._COPY_BTN_GAP + 2))
        bh = max(34, max(text_h, self._COPY_BTN_SIZE) + self._PAD_Y * 2 + self._TAIL_HEIGHT)
        self.resize(bw, bh)
        self.reposition(avatar_rect, avail_rect)

        if self._fade_in_ms <= 0:
            self._opacity = 1.0
            self._phase = "hold"
            self.show()
            _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)
            self.update()
            if not self._hovered:
                self._start_hold_timer(self._hold_ms)
            else:
                self._remaining_hold_ms = self._hold_ms
            return

        self._opacity = 0.0
        self._phase = "fade_in"
        self._phase_start_ts = time.monotonic()
        self.show()
        _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)
        self.update()
        self._fade_timer.start()

    def clear_immediately(self) -> None:
        self._fade_timer.stop()
        self._hold_timer.stop()
        self._copied_timer.stop()
        self._phase = "idle"
        self._opacity = 0.0
        self._text = ""
        self._text_pixmap = None
        self._hovered = False
        self._hover_copy = False
        self._copied_feedback = False
        self._remaining_hold_ms = 0
        self.unsetCursor()
        if self.isVisible():
            self.hide()

    def _start_fade_out(self) -> None:
        if self._hovered or self._menu_open:
            self._remaining_hold_ms = max(self._remaining_hold_ms, 1500)
            return
        if not self.isVisible():
            self._phase = "idle"
            return
        if self._fade_out_ms <= 0:
            self.clear_immediately()
            return
        self._phase = "fade_out"
        self._phase_start_ts = time.monotonic()
        if not self._fade_timer.isActive():
            self._fade_timer.start()

    def _on_fade_tick(self) -> None:
        elapsed_ms = (time.monotonic() - self._phase_start_ts) * 1000.0
        if self._phase == "fade_in":
            t = min(1.0, elapsed_ms / max(1.0, float(self._fade_in_ms)))
            self._opacity = 1.0 - (1.0 - t) ** 2
            self.update()
            if t >= 1.0:
                self._fade_timer.stop()
                self._opacity = 1.0
                self._phase = "hold"
                if not self._hovered and not self._menu_open:
                    self._start_hold_timer(self._hold_ms)
                else:
                    self._remaining_hold_ms = self._hold_ms
            return
        if self._phase == "fade_out":
            if self._hovered or self._menu_open:
                self._fade_timer.stop()
                self._opacity = 1.0
                self._phase = "hold"
                self._remaining_hold_ms = max(self._remaining_hold_ms, 1500)
                self.update()
                return
            t = min(1.0, elapsed_ms / max(1.0, float(self._fade_out_ms)))
            self._opacity = max(0.0, 1.0 - t ** 2)
            self.update()
            if t >= 1.0:
                self.clear_immediately()
            return
        self._fade_timer.stop()

    def enterEvent(self, event: Any) -> None:
        self._hovered = True
        if self._hold_timer.isActive():
            elapsed_ms = int(round((time.monotonic() - self._hold_started_ts) * 1000.0))
            self._remaining_hold_ms = max(1500, self._remaining_hold_ms - elapsed_ms)
            self._hold_timer.stop()
        if self._phase == "fade_out":
            self._fade_timer.stop()
            self._opacity = 1.0
            self._phase = "hold"
            self._remaining_hold_ms = max(1500, self._remaining_hold_ms)
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hovered = False
        self._hover_copy = False
        self.unsetCursor()
        if self._phase == "hold" and not self._menu_open and self.isVisible():
            self._start_hold_timer(max(1500, self._remaining_hold_ms or self._hold_ms))
        self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._click_through_full:
            event.ignore()
            return
        pos = event.position().toPoint() if hasattr(event, "position") else QPoint(-1, -1)
        over_copy = self._copy_btn_rect().contains(pos)
        if over_copy != self._hover_copy:
            self._hover_copy = over_copy
            if over_copy:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                self.setToolTip("Copied!" if self._copied_feedback else "Copy message")
            else:
                self.unsetCursor()
                self.setToolTip("")
            self.update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event: Any) -> None:
        if self._click_through_full:
            event.ignore()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else QPoint(-1, -1)
            if self._copy_btn_rect().contains(pos):
                self.copy_text()
                self.setToolTip("Copied!")
                event.accept()
                return
        elif event.button() == Qt.MouseButton.RightButton and self._text:
            self._menu_open = True
            self._hold_timer.stop()
            menu = QMenu(self)
            copy_act = menu.addAction("Copy Message")
            chat_act = menu.addAction("Open Chat Window...")
            menu.addSeparator()
            dismiss_act = menu.addAction("Dismiss")
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self.mapToGlobal(QPoint(0, 0))
            chosen = menu.exec(gpos)
            self._menu_open = False
            if chosen == copy_act:
                self.copy_text()
            elif chosen == chat_act:
                self.open_chat_requested.emit()
            elif chosen == dismiss_act:
                self.clear_immediately()
            elif not self._hovered and self._phase == "hold" and self.isVisible():
                self._start_hold_timer(max(1500, self._remaining_hold_ms or self._hold_ms))
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event: Any) -> None:
        del event
        if self._text_pixmap is None or self._opacity <= 0.005:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setOpacity(self._opacity)

        body_h = float(self.height() - self._TAIL_HEIGHT)
        w = float(self.width())
        r_rad = float(self._RADIUS)
        tx = float(max(16, min(self._tail_x, self.width() - 16)))

        # Single continuous outline path (rounded bubble + pointer tail) without .united()
        path = QPainterPath()
        path.moveTo(0.5 + r_rad, 0.5)
        path.lineTo(w - 0.5 - r_rad, 0.5)
        path.arcTo(w - 0.5 - 2 * r_rad, 0.5, 2 * r_rad, 2 * r_rad, 90.0, -90.0)
        path.lineTo(w - 0.5, body_h - r_rad)
        path.arcTo(w - 0.5 - 2 * r_rad, body_h - 2 * r_rad, 2 * r_rad, 2 * r_rad, 0.0, -90.0)
        path.lineTo(tx + 6.0, body_h)
        path.lineTo(tx, float(self.height()) - 0.5)
        path.lineTo(tx - 6.0, body_h)
        path.lineTo(0.5 + r_rad, body_h)
        path.arcTo(0.5, body_h - 2 * r_rad, 2 * r_rad, 2 * r_rad, 270.0, -90.0)
        path.lineTo(0.5, 0.5 + r_rad)
        path.arcTo(0.5, 0.5, 2 * r_rad, 2 * r_rad, 180.0, -90.0)
        path.closeSubpath()

        r, g, b = _MOOD_BORDER_COLORS.get(self._mood, (110, 140, 175))
        painter.setBrush(QColor(24, 26, 32, 232))
        painter.setPen(QPen(QColor(r, g, b, 170), 1.0))
        painter.drawPath(path)

        painter.drawPixmap(self._PAD_X, self._PAD_Y, self._text_pixmap)

        if not self._click_through_full:
            btn_rc = self._copy_btn_rect()
            if self._copied_feedback:
                bg = QColor(27, 51, 38, 225)
                border = QColor(105, 195, 145, 220)
                fg = QColor(105, 195, 145, 255)
            elif self._hover_copy:
                bg = QColor(47, 53, 66, 230)
                border = QColor(95, 165, 225, 220)
                fg = QColor(238, 241, 246, 255)
            elif self._hovered:
                bg = QColor(34, 38, 48, 200)
                border = QColor(68, 76, 92, 180)
                fg = QColor(203, 211, 225, 225)
            else:
                bg = QColor(30, 34, 42, 130)
                border = QColor(62, 70, 84, 110)
                fg = QColor(174, 184, 200, 165)

            painter.setBrush(bg)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(QRectF(btn_rc), 5.0, 5.0)

            icon_pen = QPen(fg, 1.35)
            icon_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            icon_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(icon_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            cx = float(btn_rc.x())
            cy = float(btn_rc.y())
            if self._copied_feedback:
                check_path = QPainterPath()
                check_path.moveTo(cx + 5.5, cy + 10.5)
                check_path.lineTo(cx + 8.6, cy + 13.5)
                check_path.lineTo(cx + 14.5, cy + 6.8)
                painter.drawPath(check_path)
            else:
                # Two overlapping document sheets drawn purely with QPainter
                painter.drawRoundedRect(QRectF(cx + 7.5, cy + 4.5, 7.5, 9.0), 1.3, 1.3)
                painter.setBrush(bg)
                painter.drawRoundedRect(QRectF(cx + 4.8, cy + 6.8, 7.5, 9.0), 1.3, 1.3)


class AvatarOverlay(QWidget):
    """Frameless transparent bottom-right 2D sprite overlay (0 FPS idle, 30 FPS transition)."""

    def __init__(
        self,
        *,
        ws_worker: WsClientWorker,
        config_path: Path | None = None,
        logical_size: int = 128,
        margin_right: int = 16,
        margin_bottom: int = 0,
        transition_ms: int = 220,
        transition_fps: int = 30,
        default_pose: str = "chill",
        click_through_mode: str = "alpha",
        bubble_max_width: int = 240,
        bubble_duration_ms: int = 5500,
        bubble_fade_in_ms: int = 160,
        bubble_fade_out_ms: int = 240,
        bubble_gap_px: int = 8,
        quick_reply_hotkey: str = "ctrl+alt+space",
        quick_reply_width: int = 310,
        chat_window_hotkey: str = "ctrl+alt+c",
        blink_enabled: bool = True,
        blink_min_interval_ms: int = 5000,
        blink_max_interval_ms: int = 10000,
        blink_duration_ms: int = 130,
        sfx_enabled: bool = True,
        allow_assistant_peek: bool = True,
        prefs_path: Path | None = None,
    ) -> None:
        super().__init__(None)
        self._ws_worker = ws_worker
        self._config_path = Path(config_path).resolve() if config_path is not None else (PROJECT_ROOT / "plugins.toml")
        self._prefs_path = Path(prefs_path).resolve() if prefs_path is not None else DEFAULT_PREFS_PATH
        self._viewer_proc: subprocess.Popen[bytes] | None = None
        self._chat_proc: subprocess.Popen[bytes] | None = None
        self._last_bubble_text: str = ""
        self._logical_size = max(48, int(logical_size))
        self._margin_right = int(margin_right)
        self._margin_bottom = int(margin_bottom)
        self._default_transition_ms = max(0, int(transition_ms))
        self._transition_fps = max(1, int(transition_fps))
        self._click_through_mode = "full" if click_through_mode == "full" else "alpha"

        self._bubble_max_width = max(140, int(bubble_max_width))
        self._default_bubble_duration_ms = max(500, int(bubble_duration_ms))
        self._bubble_fade_in_ms = max(0, int(bubble_fade_in_ms))
        self._bubble_fade_out_ms = max(0, int(bubble_fade_out_ms))
        self._bubble_gap_px = max(2, int(bubble_gap_px))

        self._pose = default_pose if is_valid_pose(default_pose) else "chill"
        self._manual_hidden = False
        self._fullscreen_hidden = False
        self._quitting = False
        self._snark_locked = False
        self._privacy_mode = False
        self._allow_assistant_peek = bool(allow_assistant_peek)
        self._active_contract_goal: str | None = None
        self._quick_reply_hotkey = str(quick_reply_hotkey)
        self._quick_reply_width = max(240, int(quick_reply_width))
        self._chat_window_hotkey = str(chat_window_hotkey)
        self._quick_reply: Any = None
        self._hotkey_registered = False
        self._hotkey_id = 0xDF01
        self._chat_hotkey_registered = False
        self._chat_hotkey_id = 0xDF02

        prefs = _load_overlay_prefs(self._prefs_path)
        raw_offset = prefs.get("custom_offset")
        self._custom_offset: tuple[int, int] | None = (
            (int(raw_offset[0]), int(raw_offset[1]))
            if isinstance(raw_offset, (list, tuple)) and len(raw_offset) == 2
            else None
        )
        self._sfx_enabled: bool = bool(prefs.get("sfx_enabled", sfx_enabled))

        self._blink_enabled = bool(blink_enabled)
        self._blink_min_ms = max(500, int(blink_min_interval_ms))
        self._blink_max_ms = max(self._blink_min_ms, int(blink_max_interval_ms))
        self._blink_duration_ms = max(50, int(blink_duration_ms))
        self._is_blinking = False

        self._active_props: list[str] = []
        self._prop_pixmaps: dict[str, QPixmap] = {}

        self._press_global_pos: QPoint | None = None
        self._press_window_pos: QPoint | None = None
        self._last_drag_x: int = 0
        self._dragging: bool = False
        self._drag_tilt_deg: float = 0.0
        self._drag_visual_pixmap: QPixmap | None = None
        self._poke_timestamps: deque[float] = deque(maxlen=16)

        self._bubble: SpeechBubbleWindow | None = None
        self._pending_bubble: tuple[str, str, int] | None = None
        self._bubble_delay_timer = QTimer(self)
        self._bubble_delay_timer.setSingleShot(True)
        self._bubble_delay_timer.timeout.connect(self._on_bubble_delay_ready)

        # Set window flags and attributes ONCE so HWND is never recreated later.
        self.setWindowTitle(OVERLAY_WINDOW_TITLE)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(self._logical_size, self._logical_size)

        self._current_pixmap = self._load_pose_pixmap(self._pose)
        self._blink_pixmap: QPixmap | None = self._load_blink_pixmap(self._pose)
        self._prev_pixmap: QPixmap | None = None
        self._next_pixmap: QPixmap | None = None
        self._anim_progress = 1.0
        self._anim_start_ts = 0.0
        self._anim_duration_s = 0.22

        interval_ms = max(16, int(round(1000 / max(1, int(transition_fps)))))
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(interval_ms)
        self._anim_timer.timeout.connect(self._on_anim_tick)

        self._blink_wait_timer = QTimer(self)
        self._blink_wait_timer.setSingleShot(True)
        self._blink_wait_timer.timeout.connect(self._on_blink_start)

        self._blink_close_timer = QTimer(self)
        self._blink_close_timer.setSingleShot(True)
        self._blink_close_timer.timeout.connect(self._on_blink_end)

        self._screen_connected: Any = None
        self._connect_screen_signals()
        self.reanchor()

        self._tray = self._create_tray_icon()

        # Connect WebSocket worker signals
        self._ws_worker.connected.connect(self._on_ws_connected)
        self._ws_worker.disconnected.connect(self._on_ws_disconnected)
        self._ws_worker.sync_received.connect(self._on_sync_msg)
        self._ws_worker.pose_received.connect(self._on_pose_msg)
        self._ws_worker.props_received.connect(self._on_props_msg)
        self._ws_worker.visibility_received.connect(self._on_visibility_msg)
        self._ws_worker.bubble_show_received.connect(self._on_bubble_show_msg)
        self._ws_worker.bubble_clear_received.connect(self._on_bubble_clear_msg)
        self._ws_worker.shutdown_received.connect(self._on_shutdown_msg)

    def _load_pose_pixmap(self, pose: str) -> QPixmap:
        path = ASSETS_DIR / f"{pose}.png"
        pm = QPixmap(str(path)) if path.exists() else QPixmap()
        if pm.isNull():
            pm = QPixmap(self._logical_size * 2, self._logical_size * 2)
            pm.fill(Qt.GlobalColor.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setBrush(QColor(66, 133, 244, 230))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(24, 24, pm.width() - 48, pm.height() - 48)
            p.end()
        pm.setDevicePixelRatio(2.0)
        return pm

    def _load_blink_pixmap(self, pose: str) -> QPixmap | None:
        path = ASSETS_DIR / f"{pose}_blink.png"
        if not path.is_file():
            return None
        pm = QPixmap(str(path))
        if pm.isNull():
            return None
        pm.setDevicePixelRatio(2.0)
        return pm

    def _load_prop_pixmap(self, prop: str) -> QPixmap | None:
        path = ASSETS_DIR / "props" / f"{prop}.png"
        if not path.is_file():
            return None
        pm = QPixmap(str(path))
        if pm.isNull():
            return None
        pm.setDevicePixelRatio(2.0)
        return pm

    def _load_drag_pixmap(self) -> QPixmap:
        surprised_path = ASSETS_DIR / "surprised.png"
        if surprised_path.is_file():
            pm = QPixmap(str(surprised_path))
            if not pm.isNull():
                pm.setDevicePixelRatio(2.0)
                return pm
        return self._load_pose_pixmap("exasperated")

    def _save_prefs(self) -> None:
        _save_overlay_prefs(
            self._prefs_path,
            {
                "custom_offset": list(self._custom_offset) if self._custom_offset is not None else None,
                "sfx_enabled": bool(self._sfx_enabled),
            },
        )

    def _connect_screen_signals(self) -> None:
        app = QGuiApplication.instance()
        if app is not None:
            app.primaryScreenChanged.connect(self._on_primary_screen_changed)
        self._hook_primary_screen(QGuiApplication.primaryScreen())

    def _hook_primary_screen(self, screen: Any) -> None:
        if self._screen_connected is not None:
            try:
                self._screen_connected.availableGeometryChanged.disconnect(self.reanchor)
            except Exception:
                pass
        self._screen_connected = screen
        if screen is not None:
            screen.availableGeometryChanged.connect(self.reanchor)

    def _on_primary_screen_changed(self, screen: Any) -> None:
        self._hook_primary_screen(screen)
        self.reanchor()

    def _screen_available_rect(self) -> tuple[int, int, int, int]:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return (0, 0, 1920, 1080)
        avail = screen.availableGeometry()
        return (avail.x(), avail.y(), avail.width(), avail.height())

    def _avatar_rect_tuple(self) -> tuple[int, int, int, int]:
        g = self.geometry()
        return (g.x(), g.y(), g.width(), g.height())

    def reanchor(self, _rect: QRect | None = None) -> None:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        if self._custom_offset is not None:
            ox, oy = self._custom_offset
            raw_x = avail.x() + ox
            raw_y = avail.y() + oy
            max_x = max(avail.left(), avail.right() - self.width() + 1)
            max_y = max(avail.top(), avail.bottom() - self.height() + 1)
            x = max(avail.left(), min(raw_x, max_x))
            y = max(avail.top(), min(raw_y, max_y))
        else:
            x = avail.right() - self.width() + 1 - self._margin_right
            y = avail.bottom() - self.height() + 1 - self._margin_bottom
        self.move(x, y)
        if self._bubble is not None and self._bubble.isVisible():
            self._bubble.reposition(self._avatar_rect_tuple(), self._screen_available_rect())
        if self._quick_reply is not None and self._quick_reply.isVisible():
            self._quick_reply.reposition(self._avatar_rect_tuple(), self._screen_available_rect())

    def reset_position(self) -> None:
        """Snap avatar back to the default bottom-right anchor and clear saved offset."""
        self._custom_offset = None
        self._save_prefs()
        self.reanchor()

    def _ensure_win32_styles(self) -> None:
        _apply_overlay_ex_styles(
            int(self.winId()),
            click_through_full=(self._click_through_mode == "full"),
        )

    def _register_hotkey(self) -> None:
        if sys.platform != "win32" or _user32 is None:
            return
        hwnd = int(self.winId())
        if not hwnd:
            return
        if not self._hotkey_registered:
            parsed = parse_win32_hotkey(self._quick_reply_hotkey)
            if parsed is not None:
                mods, vk = parsed
                if _user32.RegisterHotKey(ctypes.c_void_p(hwnd), self._hotkey_id, mods, vk):
                    self._hotkey_registered = True
        if not self._chat_hotkey_registered:
            parsed_chat = parse_win32_hotkey(self._chat_window_hotkey)
            if parsed_chat is not None:
                mods, vk = parsed_chat
                if _user32.RegisterHotKey(ctypes.c_void_p(hwnd), self._chat_hotkey_id, mods, vk):
                    self._chat_hotkey_registered = True

    def _unregister_hotkey(self) -> None:
        if sys.platform != "win32" or _user32 is None:
            return
        hwnd = int(self.winId())
        if self._hotkey_registered and hwnd:
            _user32.UnregisterHotKey(ctypes.c_void_p(hwnd), self._hotkey_id)
        self._hotkey_registered = False
        if self._chat_hotkey_registered and hwnd:
            _user32.UnregisterHotKey(ctypes.c_void_p(hwnd), self._chat_hotkey_id)
        self._chat_hotkey_registered = False

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._ensure_win32_styles()
        self._register_hotkey()
        self._schedule_next_blink()

    def closeEvent(self, event: Any) -> None:
        self._pause_blinking()
        self._unregister_hotkey()
        super().closeEvent(event)

    def nativeEvent(self, eventType: Any, message: Any) -> tuple[bool, int]:
        if sys.platform == "win32" and eventType == b"windows_generic_MSG" and message is not None:
            try:
                win_msg = wt.MSG.from_address(int(message))
                if win_msg.message == _WM_HOTKEY:
                    wp = int(win_msg.wParam)
                    if wp == self._hotkey_id:
                        if not self._fullscreen_hidden and not self._manual_hidden:
                            self.toggle_quick_reply()
                        return True, 0
                    if wp == self._chat_hotkey_id:
                        if not self._fullscreen_hidden:
                            self.open_chat_window()
                        return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def set_click_through_mode(self, mode: str) -> None:
        self._click_through_mode = "full" if mode == "full" else "alpha"
        self._ensure_win32_styles()
        if self._bubble is not None:
            self._bubble.set_click_through(self._click_through_mode == "full")
        if hasattr(self, "_alpha_action") and hasattr(self, "_full_action"):
            self._alpha_action.setChecked(self._click_through_mode == "alpha")
            self._full_action.setChecked(self._click_through_mode == "full")

    def _pause_blinking(self) -> None:
        self._blink_wait_timer.stop()
        self._blink_close_timer.stop()
        if self._is_blinking:
            self._is_blinking = False
            if self.isVisible():
                self.update()

    def _schedule_next_blink(self) -> None:
        self._blink_wait_timer.stop()
        if (
            not self._blink_enabled
            or self._fullscreen_hidden
            or self._manual_hidden
            or self._dragging
            or not self.isVisible()
            or self._blink_pixmap is None
        ):
            return
        wait_ms = random.randint(self._blink_min_ms, self._blink_max_ms)
        self._blink_wait_timer.start(wait_ms)

    def _on_blink_start(self) -> None:
        if (
            not self._blink_enabled
            or self._fullscreen_hidden
            or self._manual_hidden
            or self._dragging
            or not self.isVisible()
            or self._blink_pixmap is None
        ):
            self._is_blinking = False
            return
        self._is_blinking = True
        self.update()
        self._blink_close_timer.start(self._blink_duration_ms)

    def _on_blink_end(self) -> None:
        self._is_blinking = False
        if self.isVisible():
            self.update()
        self._schedule_next_blink()

    def set_pose(self, pose: str, transition_ms: int | None = None) -> None:
        if not is_valid_pose(pose):
            return
        if pose == self._pose and self._next_pixmap is None:
            return
        self._pose = pose
        if pose in getattr(self, "_pose_actions", {}):
            self._pose_actions[pose].setChecked(True)

        self._pause_blinking()
        target_pm = self._load_pose_pixmap(pose)
        self._blink_pixmap = self._load_blink_pixmap(pose)
        dur_ms = self._default_transition_ms if transition_ms is None else max(0, int(transition_ms))
        if dur_ms <= 0 or not self.isVisible():
            self._anim_timer.stop()
            self._prev_pixmap = None
            self._next_pixmap = None
            self._anim_progress = 1.0
            self._current_pixmap = target_pm
            if self.isVisible():
                self.update()
            self._schedule_next_blink()
            return

        self._prev_pixmap = self._current_pixmap
        self._next_pixmap = target_pm
        self._anim_progress = 0.0
        self._anim_start_ts = time.monotonic()
        self._anim_duration_s = dur_ms / 1000.0
        if not self._anim_timer.isActive():
            self._anim_timer.start()
        self._schedule_next_blink()

    def set_props(self, props: Iterable[str]) -> None:
        """Update active layered prop PNGs, keeping only currently active props in RAM."""
        normalized = normalize_props(props)
        if normalized == self._active_props:
            return
        self._active_props = normalized
        keep = set(normalized)
        for existing in list(self._prop_pixmaps):
            if existing not in keep:
                del self._prop_pixmaps[existing]
        for prop in normalized:
            if prop not in self._prop_pixmaps:
                pm = self._load_prop_pixmap(prop)
                if pm is not None:
                    self._prop_pixmaps[prop] = pm
        if self.isVisible():
            self.update()

    def reload_sprites(self) -> None:
        """Clear Qt pixmap cache and reload ui/assets/*.png (including blinks & props) live."""
        QPixmapCache.clear()
        self._anim_timer.stop()
        self._pause_blinking()
        self._prev_pixmap = None
        self._next_pixmap = None
        self._anim_progress = 1.0
        self._current_pixmap = self._load_pose_pixmap(self._pose)
        self._blink_pixmap = self._load_blink_pixmap(self._pose)
        self._prop_pixmaps.clear()
        for prop in self._active_props:
            pm = self._load_prop_pixmap(prop)
            if pm is not None:
                self._prop_pixmaps[prop] = pm
        icon_path = ASSETS_DIR / "chill.png"
        if icon_path.exists():
            self._tray.setIcon(QIcon(str(icon_path)))
        if self.isVisible():
            self.update()
        self._schedule_next_blink()

    def _on_anim_tick(self) -> None:
        elapsed = time.monotonic() - self._anim_start_ts
        raw_t = min(1.0, elapsed / max(0.001, self._anim_duration_s))
        if raw_t >= 1.0:
            self._anim_timer.stop()
            if self._next_pixmap is not None:
                self._current_pixmap = self._next_pixmap
            self._prev_pixmap = None
            self._next_pixmap = None
            self._anim_progress = 1.0
            self.update()
            return
        self._anim_progress = 1.0 - (1.0 - raw_t) ** 3
        self.update()

    def _draw_active_props(self, painter: QPainter, target: QRect) -> None:
        for prop in self._active_props:
            pm = self._prop_pixmaps.get(prop)
            if pm is not None:
                painter.drawPixmap(target, pm)

    def paintEvent(self, event: Any) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        target = QRect(0, 0, self.width(), self.height())

        if self._dragging and self._drag_visual_pixmap is not None:
            painter.save()
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            painter.translate(cx, cy)
            painter.rotate(self._drag_tilt_deg)
            painter.translate(-cx, -cy)
            painter.drawPixmap(target, self._drag_visual_pixmap)
            self._draw_active_props(painter, target)
            painter.restore()
            return

        if self._prev_pixmap is not None and self._next_pixmap is not None and self._anim_progress < 1.0:
            p = self._anim_progress
            settle_y = int(round((1.0 - p) * 3.0))
            painter.setOpacity(1.0 - p)
            painter.drawPixmap(target, self._prev_pixmap)
            painter.setOpacity(p)
            shifted = target.translated(0, settle_y)
            painter.drawPixmap(shifted, self._next_pixmap)
            self._draw_active_props(painter, shifted)
        else:
            base_pm = (
                self._blink_pixmap
                if (self._is_blinking and self._blink_pixmap is not None)
                else self._current_pixmap
            )
            painter.drawPixmap(target, base_pm)
            self._draw_active_props(painter, target)

    def apply_visibility(self, *, visible: bool, suspend_render: bool) -> None:
        if not visible or suspend_render:
            self._anim_timer.stop()
            self._pause_blinking()
            self._clear_bubble()
            if self._quick_reply is not None and self._quick_reply.isVisible():
                self._quick_reply.hide()
            self._prev_pixmap = None
            self._next_pixmap = None
            self._anim_progress = 1.0
            if self.isVisible():
                self.hide()
        else:
            self.reanchor()
            if not self.isVisible():
                self.show()
            # Re-ensure WS_EX_NOACTIVATE and WS_EX_TRANSPARENT after restore.
            self._ensure_win32_styles()
            self._schedule_next_blink()

    def mousePressEvent(self, event: Any) -> None:
        if self._click_through_mode == "full":
            event.ignore()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self.pos()
            self._press_global_pos = gpos
            self._press_window_pos = self.pos()
            self._last_drag_x = gpos.x()
            self._dragging = False
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._ws_worker.send(msg_avatar_clicked("right"))
            pos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else QPoint(0, 0)
            self._context_menu.popup(pos)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._click_through_mode == "full":
            event.ignore()
            return
        if (
            self._press_global_pos is None
            or self._press_window_pos is None
            or not (event.buttons() & Qt.MouseButton.LeftButton)
        ):
            super().mouseMoveEvent(event)
            return

        gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self._press_global_pos
        dx_total = gpos.x() - self._press_global_pos.x()
        dy_total = gpos.y() - self._press_global_pos.y()
        if not self._dragging:
            if (dx_total * dx_total + dy_total * dy_total) <= (_DRAG_THRESHOLD_PX * _DRAG_THRESHOLD_PX):
                event.accept()
                return
            self._dragging = True
            self._pause_blinking()
            self._drag_visual_pixmap = self._load_drag_pixmap()
            self._drag_tilt_deg = -6.0
            if self._quick_reply is not None and self._quick_reply.isVisible():
                self._quick_reply.dismiss()

        screen = QGuiApplication.screenAt(gpos) or self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            vx, vy, vw, vh = avail.x(), avail.y(), avail.width(), avail.height()
        else:
            vx, vy, vw, vh = self._screen_available_rect()

        raw_x = self._press_window_pos.x() + dx_total
        raw_y = self._press_window_pos.y() + dy_total
        max_x = max(vx, vx + vw - self.width())
        max_y = max(vy, vy + vh - self.height())
        nx = max(vx, min(raw_x, max_x))
        ny = max(vy, min(raw_y, max_y))

        step_dx = gpos.x() - self._last_drag_x
        self._last_drag_x = gpos.x()
        if step_dx != 0:
            self._drag_tilt_deg = max(-10.0, min(10.0, float(step_dx) * 0.8))

        self.move(nx, ny)
        if self._bubble is not None and self._bubble.isVisible():
            self._bubble.reposition(self._avatar_rect_tuple(), (vx, vy, vw, vh))
        self.update()
        event.accept()

    def mouseReleaseEvent(self, event: Any) -> None:
        if self._click_through_mode == "full":
            event.ignore()
            return
        if event.button() != Qt.MouseButton.LeftButton or self._press_global_pos is None:
            super().mouseReleaseEvent(event)
            return

        was_dragging = self._dragging
        self._press_global_pos = None
        self._press_window_pos = None
        self._dragging = False
        self._drag_tilt_deg = 0.0
        self._drag_visual_pixmap = None

        if was_dragging:
            self._ensure_win32_styles()
            avail = self._screen_available_rect()
            ox = self.x() - avail[0]
            oy = self.y() - avail[1]
            self._custom_offset = (ox, oy)
            self._save_prefs()
            edge = classify_edge(self.x(), self.y(), self.width(), self.height(), avail)
            play_micro_sfx("drop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
            self._ws_worker.send(
                msg_avatar_moved(
                    x=self.x(),
                    y=self.y(),
                    edge=edge,
                    offset_x=ox,
                    offset_y=oy,
                )
            )
            self.update()
            self._schedule_next_blink()
            event.accept()
            return

        now = time.monotonic()
        while self._poke_timestamps and (now - self._poke_timestamps[0]) > _POKE_WINDOW_S:
            self._poke_timestamps.popleft()
        self._poke_timestamps.append(now)

        if len(self._poke_timestamps) >= _POKE_THRESHOLD:
            if self._quick_reply is not None and self._quick_reply.isVisible():
                self._quick_reply.dismiss()
            play_micro_sfx("poke", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
            self._ws_worker.send(msg_avatar_poked(poke_count=len(self._poke_timestamps)))
            event.accept()
            return

        self._ws_worker.send(msg_avatar_clicked("left"))
        self.toggle_quick_reply()
        event.accept()

    def _create_tray_icon(self) -> QSystemTrayIcon:
        icon_path = ASSETS_DIR / "chill.png"
        icon = QIcon(str(icon_path)) if icon_path.exists() else QIcon()
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("Desktop Friend (Connecting...)")

        menu = QMenu()
        self._status_action = QAction("Status: Connecting...", menu)
        self._status_action.setEnabled(False)
        menu.addAction(self._status_action)
        menu.addSeparator()

        self._quick_reply_action = QAction("Quick Reply...", menu)
        self._quick_reply_action.triggered.connect(self.open_quick_reply)
        menu.addAction(self._quick_reply_action)

        self._open_chat_action = QAction("Open Chat Window...", menu)
        self._open_chat_action.triggered.connect(self.open_chat_window)
        menu.addAction(self._open_chat_action)

        self._copy_last_action = QAction("Copy Last Message", menu)
        self._copy_last_action.setEnabled(False)
        self._copy_last_action.triggered.connect(self.copy_last_bubble_text)
        menu.addAction(self._copy_last_action)

        pose_menu = menu.addMenu("Pose")
        pose_group = QActionGroup(pose_menu)
        pose_group.setExclusive(True)
        self._pose_actions: dict[str, QAction] = {}
        for pose in VALID_POSES:
            act = QAction(pose, pose_menu, checkable=True)
            act.setChecked(pose == self._pose)
            act.triggered.connect(lambda checked=False, p=pose: self._on_tray_pose(p))
            pose_group.addAction(act)
            pose_menu.addAction(act)
            self._pose_actions[pose] = act

        ct_menu = menu.addMenu("Click-Through Mode")
        ct_group = QActionGroup(ct_menu)
        ct_group.setExclusive(True)
        self._alpha_action = QAction("Alpha (Clickable Sprite)", ct_menu, checkable=True)
        self._full_action = QAction("Full Click-Through", ct_menu, checkable=True)
        self._alpha_action.setChecked(self._click_through_mode == "alpha")
        self._full_action.setChecked(self._click_through_mode == "full")
        self._alpha_action.triggered.connect(lambda: self.set_click_through_mode("alpha"))
        self._full_action.triggered.connect(lambda: self.set_click_through_mode("full"))
        ct_group.addAction(self._alpha_action)
        ct_group.addAction(self._full_action)
        ct_menu.addAction(self._alpha_action)
        ct_menu.addAction(self._full_action)

        self._toggle_hide_action = QAction("Hide Avatar", menu)
        self._toggle_hide_action.triggered.connect(self._on_toggle_manual_hide)
        menu.addAction(self._toggle_hide_action)

        focus_menu = menu.addMenu("Focus Session")
        self._focus_status_action = QAction("Active: None", focus_menu)
        self._focus_status_action.setEnabled(False)
        focus_menu.addAction(self._focus_status_action)
        focus_menu.addSeparator()

        for goal_label, keywords, processes in FOCUS_SESSION_PRESETS:
            preset_act = QAction(f"Start: {goal_label}", focus_menu)
            preset_act.triggered.connect(
                lambda checked=False, g=goal_label, kw=list(keywords), pr=list(processes): self._on_start_focus_session(g, kw, pr)
            )
            focus_menu.addAction(preset_act)

        custom_focus = QAction("Custom Focus Goal...", focus_menu)
        custom_focus.triggered.connect(self._on_custom_focus_session)
        focus_menu.addAction(custom_focus)
        focus_menu.addSeparator()

        self._complete_focus_action = QAction("Complete Focus Session", focus_menu)
        self._complete_focus_action.setEnabled(False)
        self._complete_focus_action.triggered.connect(lambda: self._on_end_focus_session(completed=True))
        focus_menu.addAction(self._complete_focus_action)

        self._cancel_focus_action = QAction("Cancel Focus Session", focus_menu)
        self._cancel_focus_action.setEnabled(False)
        self._cancel_focus_action.triggered.connect(lambda: self._on_end_focus_session(completed=False))
        focus_menu.addAction(self._cancel_focus_action)

        self._snark_lock_action = QAction("Rough Day / Chill Mode (0% Snark)", menu, checkable=True)
        self._snark_lock_action.setChecked(self._snark_locked)
        self._snark_lock_action.triggered.connect(self._on_toggle_snark_lock)
        menu.addAction(self._snark_lock_action)

        self._privacy_mode_action = QAction("Privacy Mode (Local Ollama Only)", menu, checkable=True)
        self._privacy_mode_action.setChecked(self._privacy_mode)
        self._privacy_mode_action.triggered.connect(self._on_toggle_privacy_mode)
        menu.addAction(self._privacy_mode_action)

        self._screen_peek_action = QAction("Allow Screen Peek", menu, checkable=True)
        self._screen_peek_action.setChecked(self._allow_assistant_peek)
        self._screen_peek_action.triggered.connect(self._on_toggle_screen_peek)
        menu.addAction(self._screen_peek_action)

        self._mute_sfx_action = QAction("Mute Micro-SFX", menu, checkable=True)
        self._mute_sfx_action.setChecked(not self._sfx_enabled)
        self._mute_sfx_action.triggered.connect(self._on_toggle_mute_sfx)
        menu.addAction(self._mute_sfx_action)

        self._reset_pos_action = QAction("Reset Avatar Position", menu)
        self._reset_pos_action.triggered.connect(self.reset_position)
        menu.addAction(self._reset_pos_action)

        self._test_bubble_action = QAction("Trigger Test Bubble", menu)
        self._test_bubble_action.triggered.connect(self._on_trigger_test_bubble)
        menu.addAction(self._test_bubble_action)

        self._memory_viewer_action = QAction("View / Edit Memories...", menu)
        self._memory_viewer_action.triggered.connect(self._on_open_memory_viewer)
        menu.addAction(self._memory_viewer_action)

        self._reload_sprites_action = QAction("Reload Sprites", menu)
        self._reload_sprites_action.triggered.connect(self.reload_sprites)
        menu.addAction(self._reload_sprites_action)
        menu.addSeparator()

        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self._on_quit_requested)
        menu.addAction(quit_action)

        self._context_menu = menu
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        return tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.open_chat_window()

    def _update_focus_menu_state(self, goal: str | None) -> None:
        self._active_contract_goal = goal
        if goal:
            self._focus_status_action.setText(f"Active: {goal}")
            self._complete_focus_action.setEnabled(True)
            self._cancel_focus_action.setEnabled(True)
        else:
            self._focus_status_action.setText("Active: None")
            self._complete_focus_action.setEnabled(False)
            self._cancel_focus_action.setEnabled(False)

    def _on_start_focus_session(self, goal: str, keywords: list[str], processes: list[str]) -> None:
        self._update_focus_menu_state(goal)
        self._ws_worker.send(msg_set_contract(goal=goal, keywords=keywords, processes=processes))

    def _on_custom_focus_session(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        goal, ok = QInputDialog.getText(
            None,
            "Desktop Friend - Focus Session",
            "What are you focusing on?",
        )
        clean = goal.strip()
        if ok and clean:
            self._on_start_focus_session(clean, [w.lower() for w in clean.split() if len(w) >= 3], [])

    def _on_end_focus_session(self, *, completed: bool) -> None:
        self._update_focus_menu_state(None)
        self._ws_worker.send(msg_set_contract(clear=True, completed=completed))

    def _on_toggle_snark_lock(self, checked: bool) -> None:
        self._snark_locked = bool(checked)
        if self._snark_locked:
            self.set_pose("grounded")
        self._ws_worker.send(msg_toggle_snark_lock(locked=self._snark_locked, reason="tray_toggle"))

    def _on_toggle_privacy_mode(self, checked: bool) -> None:
        self._privacy_mode = bool(checked)
        self._ws_worker.send(msg_toggle_privacy_mode(enabled=self._privacy_mode, reason="tray_toggle"))

    def _on_toggle_screen_peek(self, checked: bool) -> None:
        self._allow_assistant_peek = bool(checked)
        self._ws_worker.send(msg_toggle_screen_peek(enabled=self._allow_assistant_peek, reason="tray_toggle"))

    def _on_toggle_mute_sfx(self, checked: bool) -> None:
        self._sfx_enabled = not bool(checked)
        self._save_prefs()

    def _on_trigger_test_bubble(self) -> None:
        if not self._ws_worker.send(msg_trigger_test_bubble()):
            self._on_bubble_show_msg(
                {
                    "text": "Standing by. Local bubble check looks good.",
                    "pose": "grounded" if self._snark_locked else "side_eye",
                    "mood": "grounded" if self._snark_locked else "side_eye",
                    "delay_seconds": 0.4,
                    "duration_ms": self._default_bubble_duration_ms,
                }
            )

    def _on_tray_pose(self, pose: str) -> None:
        if not self._ws_worker.send(msg_request_pose(pose)):
            self.set_pose(pose)

    def _on_toggle_manual_hide(self) -> None:
        self._manual_hidden = not self._manual_hidden
        self._toggle_hide_action.setText("Show Avatar" if self._manual_hidden else "Hide Avatar")
        if self._manual_hidden:
            self.apply_visibility(visible=False, suspend_render=True)
        elif not self._fullscreen_hidden:
            self.apply_visibility(visible=True, suspend_render=False)

    def _on_ws_connected(self) -> None:
        self._status_action.setText("Status: Connected")
        self._tray.setToolTip("Desktop Friend (Connected)")

    def _on_ws_disconnected(self) -> None:
        self._status_action.setText("Status: Reconnecting...")
        self._tray.setToolTip("Desktop Friend (Reconnecting...)")

    def _on_sync_msg(self, msg: dict[str, Any]) -> None:
        pose = str(msg.get("pose", self._pose))
        if is_valid_pose(pose):
            self.set_pose(pose, transition_ms=0)
        if "snark_locked" in msg:
            self._snark_locked = bool(msg["snark_locked"])
            self._snark_lock_action.setChecked(self._snark_locked)
        if "privacy_mode" in msg:
            self._privacy_mode = bool(msg["privacy_mode"])
            self._privacy_mode_action.setChecked(self._privacy_mode)
        if "allow_assistant_peek" in msg:
            self._allow_assistant_peek = bool(msg["allow_assistant_peek"])
            self._screen_peek_action.setChecked(self._allow_assistant_peek)
        if "active_contract" in msg:
            contract = msg["active_contract"]
            goal = str(contract.get("goal", "")) if isinstance(contract, dict) else ""
            self._update_focus_menu_state(goal or None)
        if "props" in msg and isinstance(msg["props"], list):
            self.set_props(msg["props"])
        visible = bool(msg.get("visible", True))
        suspend = bool(msg.get("suspend_render", not visible))
        self._fullscreen_hidden = not visible
        self.apply_visibility(
            visible=visible and not self._manual_hidden,
            suspend_render=suspend or self._manual_hidden,
        )

    def _on_pose_msg(self, msg: dict[str, Any]) -> None:
        pose = str(msg.get("pose", ""))
        transition_ms = msg.get("transition_ms", self._default_transition_ms)
        self.set_pose(pose, transition_ms=int(transition_ms))

    def _on_props_msg(self, msg: dict[str, Any]) -> None:
        raw = msg.get("props", [])
        if isinstance(raw, list):
            self.set_props(raw)

    def _on_visibility_msg(self, msg: dict[str, Any]) -> None:
        visible = bool(msg.get("visible", True))
        suspend = bool(msg.get("suspend_render", not visible))
        reason = str(msg.get("reason", ""))
        if reason == "fullscreen_entered":
            self._fullscreen_hidden = True
        elif reason == "fullscreen_exited":
            self._fullscreen_hidden = False
        self.apply_visibility(
            visible=visible and not self._manual_hidden,
            suspend_render=suspend or self._manual_hidden,
        )

    def _ensure_quick_reply(self) -> Any:
        if self._quick_reply is None:
            from ui.quick_reply import QuickReplyBar

            bar = QuickReplyBar(width=self._quick_reply_width, gap_px=self._bubble_gap_px)
            bar.submitted.connect(self._on_quick_reply_submitted)
            bar.open_chat_requested.connect(self.open_chat_window)
            self._quick_reply = bar
        return self._quick_reply

    def _on_quick_reply_submitted(self, text: str, include_vision: bool) -> None:
        self._ws_worker.send(msg_quick_reply(text=text, include_vision=include_vision))

    def open_quick_reply(self) -> None:
        if self._fullscreen_hidden or self._manual_hidden:
            return
        self.reanchor()
        bar = self._ensure_quick_reply()
        bar.show_anchored(
            self._avatar_rect_tuple(),
            self._screen_available_rect(),
            privacy_mode=self._privacy_mode,
            snark_locked=self._snark_locked,
        )

    def toggle_quick_reply(self) -> None:
        if self._quick_reply is not None and self._quick_reply.isVisible():
            self._quick_reply.dismiss()
            return
        self.open_quick_reply()

    def _ensure_bubble(self) -> SpeechBubbleWindow:
        if self._bubble is None:
            self._bubble = SpeechBubbleWindow(
                max_width=self._bubble_max_width,
                fade_in_ms=self._bubble_fade_in_ms,
                fade_out_ms=self._bubble_fade_out_ms,
                gap_px=self._bubble_gap_px,
                fps=self._transition_fps,
                click_through_full=(self._click_through_mode == "full"),
            )
            self._bubble.open_chat_requested.connect(self.open_chat_window)
        return self._bubble

    def _clear_bubble(self) -> None:
        self._bubble_delay_timer.stop()
        self._pending_bubble = None
        if self._bubble is not None:
            self._bubble.clear_immediately()

    def _on_bubble_show_msg(self, msg: dict[str, Any]) -> None:
        if self._manual_hidden or self._fullscreen_hidden:
            return
        text = str(msg.get("text", "")).strip()
        if not text:
            return
        pose = msg.get("pose")
        if isinstance(pose, str) and is_valid_pose(pose):
            self.set_pose(pose)
        mood = str(msg.get("mood") or (pose if isinstance(pose, str) else self._pose))
        if not is_valid_pose(mood):
            mood = self._pose
        duration_ms = int(msg.get("duration_ms", self._default_bubble_duration_ms))
        delay_s = max(0.0, float(msg.get("delay_seconds", 0.0)))

        self._bubble_delay_timer.stop()
        self._pending_bubble = (text, mood, duration_ms)
        if delay_s > 0.0:
            self._bubble_delay_timer.start(int(round(delay_s * 1000.0)))
        else:
            self._on_bubble_delay_ready()

    def _on_bubble_delay_ready(self) -> None:
        pending = self._pending_bubble
        self._pending_bubble = None
        if pending is None or self._manual_hidden or self._fullscreen_hidden:
            return
        text, mood, duration_ms = pending
        self._last_bubble_text = text
        if hasattr(self, "_copy_last_action"):
            self._copy_last_action.setEnabled(bool(text))
        self.reanchor()
        bubble = self._ensure_bubble()
        play_micro_sfx("pop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
        bubble.show_message(
            text=text,
            mood=mood,
            duration_ms=duration_ms,
            avatar_rect=self._avatar_rect_tuple(),
            avail_rect=self._screen_available_rect(),
        )

    def _on_bubble_clear_msg(self, msg: dict[str, Any]) -> None:
        del msg
        self._clear_bubble()

    def copy_last_bubble_text(self) -> bool:
        """Copy the most recent assistant speech-bubble text to the clipboard."""
        if not self._last_bubble_text:
            return False
        return _copy_to_clipboard(self._last_bubble_text)

    def open_chat_window(self) -> None:
        if self._chat_proc is not None and self._chat_proc.poll() is None:
            _focus_window_by_title(CHAT_WINDOW_TITLE)
            return
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "ui" / "chat_window.py"),
            "--ws-url",
            self._ws_worker.ws_url,
            "--config",
            str(self._config_path),
        ]
        self._chat_proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT))

    def _terminate_chat_window(self) -> None:
        if self._chat_proc is not None:
            if self._chat_proc.poll() is None:
                self._chat_proc.terminate()
                try:
                    self._chat_proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self._chat_proc.kill()
                    try:
                        self._chat_proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            self._chat_proc = None

    def _on_open_memory_viewer(self) -> None:
        if self._viewer_proc is not None and self._viewer_proc.poll() is None:
            return
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "ui" / "memory_viewer.py"),
            "--config",
            str(self._config_path),
        ]
        self._viewer_proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT))

    def _terminate_viewer(self) -> None:
        if self._viewer_proc is not None:
            if self._viewer_proc.poll() is None:
                self._viewer_proc.terminate()
                try:
                    self._viewer_proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self._viewer_proc.kill()
                    try:
                        self._viewer_proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            self._viewer_proc = None

    def _on_shutdown_msg(self) -> None:
        self._shutdown_local()

    def _on_quit_requested(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        sent = self._ws_worker.send(msg_quit_app())
        if sent:
            QTimer.singleShot(60, self._shutdown_local)
        else:
            self._shutdown_local()

    def _shutdown_local(self) -> None:
        self._unregister_hotkey()
        self._anim_timer.stop()
        self._pause_blinking()
        self._clear_bubble()
        if self._quick_reply is not None and self._quick_reply.isVisible():
            self._quick_reply.hide()
        self._terminate_chat_window()
        self._terminate_viewer()
        self._ws_worker.stop(timeout=1.0)
        self._tray.hide()
        self.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()


def _load_overlay_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    with config_path.open("rb") as fh:
        return tomllib.load(fh)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Desktop Friend PySide6 Overlay")
    parser.add_argument("--ws-url", default=None, help="WebSocket server URL")
    parser.add_argument("--config", default=str(PROJECT_ROOT / "plugins.toml"), help="Path to plugins.toml")
    parser.add_argument("--pose", default=None, help="Initial pose")
    args = parser.parse_args(argv)

    config_path = Path(args.config).resolve()
    cfg = _load_overlay_config(config_path)
    app_cfg = cfg.get("app", {})
    ws_cfg = cfg.get("ws", {})
    overlay_cfg = cfg.get("overlay", {})
    vision_cfg = cfg.get("vision", {})

    ws_url = args.ws_url or f"ws://{ws_cfg.get('host', '127.0.0.1')}:{int(ws_cfg.get('port', 8765))}"
    initial_pose = args.pose or str(app_cfg.get("default_pose", "chill"))

    app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    app.setQuitOnLastWindowClosed(False)
    QPixmapCache.setCacheLimit(512)

    worker = WsClientWorker(ws_url=ws_url, initial_pose=initial_pose)
    overlay = AvatarOverlay(
        ws_worker=worker,
        config_path=config_path,
        logical_size=int(overlay_cfg.get("logical_size", 128)),
        margin_right=int(overlay_cfg.get("margin_right", 16)),
        margin_bottom=int(overlay_cfg.get("margin_bottom", 0)),
        transition_ms=int(overlay_cfg.get("transition_ms", 220)),
        transition_fps=int(overlay_cfg.get("transition_fps", 30)),
        default_pose=initial_pose,
        click_through_mode=str(overlay_cfg.get("click_through_mode", "alpha")),
        bubble_max_width=int(overlay_cfg.get("bubble_max_width", 240)),
        bubble_duration_ms=int(overlay_cfg.get("bubble_duration_ms", 5500)),
        bubble_fade_in_ms=int(overlay_cfg.get("bubble_fade_in_ms", 160)),
        bubble_fade_out_ms=int(overlay_cfg.get("bubble_fade_out_ms", 240)),
        bubble_gap_px=int(overlay_cfg.get("bubble_gap_px", 8)),
        quick_reply_hotkey=str(overlay_cfg.get("quick_reply_hotkey", "ctrl+alt+space")),
        quick_reply_width=int(overlay_cfg.get("quick_reply_width", 310)),
        chat_window_hotkey=str(overlay_cfg.get("chat_window_hotkey", "ctrl+alt+c")),
        blink_enabled=bool(overlay_cfg.get("blink_enabled", True)),
        blink_min_interval_ms=int(overlay_cfg.get("blink_min_interval_ms", 5000)),
        blink_max_interval_ms=int(overlay_cfg.get("blink_max_interval_ms", 10000)),
        blink_duration_ms=int(overlay_cfg.get("blink_duration_ms", 130)),
        sfx_enabled=bool(overlay_cfg.get("sfx_enabled", True)),
        allow_assistant_peek=bool(vision_cfg.get("allow_assistant_peek", True)),
    )
    overlay.show()
    gc.collect()
    worker.start()

    try:
        return int(app.exec())
    finally:
        overlay._terminate_chat_window()
        overlay._terminate_viewer()
        worker.stop()


if __name__ == "__main__":
    raise SystemExit(main())
