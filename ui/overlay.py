from __future__ import annotations

import argparse
import ctypes
import gc
import os
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QGuiApplication,
    QIcon,
    QPainter,
    QPixmap,
    QPixmapCache,
)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

from ui.protocol import (
    OVERLAY_WINDOW_TITLE,
    VALID_POSES,
    decode_message,
    encode_message,
    is_valid_pose,
    msg_avatar_clicked,
    msg_hello,
    msg_quit_app,
    msg_request_pose,
)
from ui.ws_lite import LiteWebSocketClient, WsClosed

ASSETS_DIR = Path(__file__).resolve().parent / "assets"

_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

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
else:  # pragma: no cover
    _user32 = None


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
    visibility_received = Signal(dict)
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
                        elif mtype == "set_visibility":
                            self.visibility_received.emit(msg)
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


class AvatarOverlay(QWidget):
    """Frameless transparent bottom-right 2D sprite overlay (0 FPS idle, 30 FPS transition)."""

    def __init__(
        self,
        *,
        ws_worker: WsClientWorker,
        logical_size: int = 128,
        margin_right: int = 16,
        margin_bottom: int = 0,
        transition_ms: int = 220,
        transition_fps: int = 30,
        default_pose: str = "chill",
        click_through_mode: str = "alpha",
    ) -> None:
        super().__init__(None)
        self._ws_worker = ws_worker
        self._logical_size = max(48, int(logical_size))
        self._margin_right = int(margin_right)
        self._margin_bottom = int(margin_bottom)
        self._default_transition_ms = max(0, int(transition_ms))
        self._click_through_mode = "full" if click_through_mode == "full" else "alpha"

        self._pose = default_pose if is_valid_pose(default_pose) else "chill"
        self._manual_hidden = False
        self._fullscreen_hidden = False
        self._quitting = False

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
        self._prev_pixmap: QPixmap | None = None
        self._next_pixmap: QPixmap | None = None
        self._anim_progress = 1.0
        self._anim_start_ts = 0.0
        self._anim_duration_s = 0.22

        interval_ms = max(16, int(round(1000 / max(1, int(transition_fps)))))
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(interval_ms)
        self._anim_timer.timeout.connect(self._on_anim_tick)

        self._screen_connected: Any = None
        self._connect_screen_signals()
        self.reanchor()

        self._tray = self._create_tray_icon()

        # Connect WebSocket worker signals
        self._ws_worker.connected.connect(self._on_ws_connected)
        self._ws_worker.disconnected.connect(self._on_ws_disconnected)
        self._ws_worker.sync_received.connect(self._on_sync_msg)
        self._ws_worker.pose_received.connect(self._on_pose_msg)
        self._ws_worker.visibility_received.connect(self._on_visibility_msg)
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

    def reanchor(self, _rect: QRect | None = None) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = avail.right() - self.width() + 1 - self._margin_right
        y = avail.bottom() - self.height() + 1 - self._margin_bottom
        self.move(x, y)

    def _ensure_win32_styles(self) -> None:
        _apply_overlay_ex_styles(
            int(self.winId()),
            click_through_full=(self._click_through_mode == "full"),
        )

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._ensure_win32_styles()

    def set_click_through_mode(self, mode: str) -> None:
        self._click_through_mode = "full" if mode == "full" else "alpha"
        self._ensure_win32_styles()
        if hasattr(self, "_alpha_action") and hasattr(self, "_full_action"):
            self._alpha_action.setChecked(self._click_through_mode == "alpha")
            self._full_action.setChecked(self._click_through_mode == "full")

    def set_pose(self, pose: str, transition_ms: int | None = None) -> None:
        if not is_valid_pose(pose):
            return
        if pose == self._pose and self._next_pixmap is None:
            return
        self._pose = pose
        if pose in getattr(self, "_pose_actions", {}):
            self._pose_actions[pose].setChecked(True)

        target_pm = self._load_pose_pixmap(pose)
        dur_ms = self._default_transition_ms if transition_ms is None else max(0, int(transition_ms))
        if dur_ms <= 0 or not self.isVisible():
            self._anim_timer.stop()
            self._prev_pixmap = None
            self._next_pixmap = None
            self._anim_progress = 1.0
            self._current_pixmap = target_pm
            if self.isVisible():
                self.update()
            return

        self._prev_pixmap = self._current_pixmap
        self._next_pixmap = target_pm
        self._anim_progress = 0.0
        self._anim_start_ts = time.monotonic()
        self._anim_duration_s = dur_ms / 1000.0
        if not self._anim_timer.isActive():
            self._anim_timer.start()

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

    def paintEvent(self, event: Any) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        target = QRect(0, 0, self.width(), self.height())

        if self._prev_pixmap is not None and self._next_pixmap is not None and self._anim_progress < 1.0:
            p = self._anim_progress
            settle_y = int(round((1.0 - p) * 3.0))
            painter.setOpacity(1.0 - p)
            painter.drawPixmap(target, self._prev_pixmap)
            painter.setOpacity(p)
            painter.drawPixmap(target.translated(0, settle_y), self._next_pixmap)
        else:
            painter.drawPixmap(target, self._current_pixmap)

    def apply_visibility(self, *, visible: bool, suspend_render: bool) -> None:
        if not visible or suspend_render:
            self._anim_timer.stop()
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

    def mousePressEvent(self, event: Any) -> None:
        if self._click_through_mode == "full":
            event.ignore()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._ws_worker.send(msg_avatar_clicked("left"))
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._ws_worker.send(msg_avatar_clicked("right"))
            pos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else QPoint(0, 0)
            self._context_menu.popup(pos)
            event.accept()
        else:
            super().mousePressEvent(event)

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
        menu.addSeparator()

        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self._on_quit_requested)
        menu.addAction(quit_action)

        self._context_menu = menu
        tray.setContextMenu(menu)
        tray.show()
        return tray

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
        self._anim_timer.stop()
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

    cfg = _load_overlay_config(Path(args.config))
    app_cfg = cfg.get("app", {})
    ws_cfg = cfg.get("ws", {})
    overlay_cfg = cfg.get("overlay", {})

    ws_url = args.ws_url or f"ws://{ws_cfg.get('host', '127.0.0.1')}:{int(ws_cfg.get('port', 8765))}"
    initial_pose = args.pose or str(app_cfg.get("default_pose", "chill"))

    app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    app.setQuitOnLastWindowClosed(False)
    QPixmapCache.setCacheLimit(512)

    worker = WsClientWorker(ws_url=ws_url, initial_pose=initial_pose)
    overlay = AvatarOverlay(
        ws_worker=worker,
        logical_size=int(overlay_cfg.get("logical_size", 128)),
        margin_right=int(overlay_cfg.get("margin_right", 16)),
        margin_bottom=int(overlay_cfg.get("margin_bottom", 0)),
        transition_ms=int(overlay_cfg.get("transition_ms", 220)),
        transition_fps=int(overlay_cfg.get("transition_fps", 30)),
        default_pose=initial_pose,
        click_through_mode=str(overlay_cfg.get("click_through_mode", "alpha")),
    )
    overlay.show()
    gc.collect()
    worker.start()

    try:
        return int(app.exec())
    finally:
        worker.stop()


if __name__ == "__main__":
    raise SystemExit(main())
