from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Iterable
import ctypes
import ctypes.wintypes as wt
import gc
import html
import json
import math
import os
import random
import re
import socket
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

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QFont,
    QGuiApplication,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPixmapCache,
    QRadialGradient,
    QTextDocument,
)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

import ui.protocol as _proto
from ui.protocol import (
    COMPANION_WINDOW_TITLES,
    DEFAULT_OUTFIT,
    DEFAULT_PERSONALITY,
    OVERLAY_WINDOW_TITLE,
    VALID_PERSONALITIES,
    VALID_POSES,
    WORKBENCH_WINDOW_TITLE,
    decode_message,
    encode_message,
    is_valid_personality,
    is_valid_pose,
    msg_avatar_clicked,
    msg_avatar_moved,
    msg_avatar_poked,
    msg_avatar_touched,
    msg_bubble_action_click,
    msg_chat_cancel,
    msg_hello,
    msg_quick_reply,
    msg_quit_app,
    msg_request_outfit,
    msg_request_persona_settings,
    msg_request_personality,
    msg_request_pose,
    msg_set_dnd_mode,
    msg_voice_ptt_toggle,
    msg_workbench_navigate,
    normalize_props,
    sanitize_outfit_id,
)
from ui.ws_lite import LiteWebSocketClient, WsClosed

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
DEFAULT_MANIFEST_PATH = PROJECT_ROOT / "assets" / "kiri" / "manifest.json"
DEFAULT_PREFS_PATH = PROJECT_ROOT / "data" / "overlay_prefs.json"
_DEFAULT_WORKBENCH_IPC_PATH = PROJECT_ROOT / "data" / "workbench_host_ipc.json"
WORKBENCH_IPC_PATH = _DEFAULT_WORKBENCH_IPC_PATH


def _resolve_workbench_ipc_path() -> Path:
    if WORKBENCH_IPC_PATH != _DEFAULT_WORKBENCH_IPC_PATH:
        return WORKBENCH_IPC_PATH
    env_override = str(os.environ.get("KIRI_WORKBENCH_IPC_PATH") or "").strip()
    return Path(env_override) if env_override else WORKBENCH_IPC_PATH

PROP_SLOTS: dict[str, tuple[int, int, int, int]] = {
    "coffee": (166, 162, 248, 248),
    "notebook": (8, 168, 92, 248),
    "zzz": (176, 6, 248, 70),
    "headphones": (10, 14, 80, 92),
    "rsi_wrench": (176, 92, 246, 160),
}

VALID_SPATIAL_MODES: tuple[str, ...] = (
    "perched_window",
    "edge_peek",
    "taskbar_dock",
    "free_pinned",
)

_COMPACT_HUD_SIZE = (164, 42)
_DRAG_THRESHOLD_PX = 8
_POKE_WINDOW_S = 4.0
_POKE_THRESHOLD = 3
_GRAVITY_DIP_S2 = 1800.0
_CAPTION_EXCLUSION_DIP = 156.0
_CURSOR_PROXIMITY_DIP = 260.0
_CURSOR_STATIONARY_IDLE_S = 4.0
_DESKTOP_IDLE_STOP_S = 20.0
_PAT_COOLDOWN_S = 6.0
_TICKLE_COOLDOWN_S = 4.0
_DEFAULT_FULL_BODY_SIZE = (140, 260)
_OUTFIT_CANONICAL_ORDER: tuple[str, ...] = (
    "casual",
    "office",
    "maid",
    "school",
    "home",
    "furry",
)
_DEFAULT_FULL_BODY_ZONES: dict[str, tuple[float, float, float, float]] = {
    "head": (0.20, 0.03, 0.80, 0.24),
    "shoulder": (0.14, 0.24, 0.86, 0.37),
    "sides": (0.14, 0.37, 0.86, 0.62),
    "body": (0.14, 0.24, 0.86, 0.96),
}
_DEFAULT_BUST_ZONES: dict[str, tuple[float, float, float, float]] = {
    "head": (0.21, 0.07, 0.79, 0.36),
    "shoulder": (0.10, 0.52, 0.90, 0.78),
    "sides": (0.10, 0.78, 0.90, 0.98),
    "body": (0.10, 0.36, 0.90, 0.98),
}

_INLINE_BUBBLE_MD_RE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*)")

_MENU_QSS = """
QMenu {
    background-color: #0E111B;
    color: #E2E8F0;
    border: 1px solid rgba(124, 108, 255, 0.42);
    border-radius: 10px;
    padding: 6px;
    font-family: "Segoe UI Variable Text", "Segoe UI", sans-serif;
    font-size: 12px;
}
QMenu::item {
    padding: 6px 22px 6px 12px;
    border-radius: 6px;
    margin: 1px 0px;
}
QMenu::item:selected {
    background-color: rgba(124, 108, 255, 0.26);
    color: #FFFFFF;
}
QMenu::item:disabled {
    color: #64748B;
}
QMenu::separator {
    height: 1px;
    background: rgba(148, 163, 184, 0.16);
    margin: 5px 8px;
}
QMenu::indicator {
    width: 14px;
    height: 14px;
    margin-left: 6px;
}
"""


def _enable_per_monitor_dpi() -> None:
    if sys.platform != "win32":
        return
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        if hasattr(u32, "SetProcessDpiAwarenessContext"):
            u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            u32.SetProcessDpiAwarenessContext.restype = wt.BOOL
            if u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


def _popen_no_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flag}
    return {}


def discover_outfit_packs(assets_dir: Path | None = None) -> list[dict[str, Any]]:
    """Discover installed outfit packs under assets_dir/outfits/*/outfit.json plus casual_bust."""
    base = assets_dir or ASSETS_DIR
    outfits_root = base / "outfits"
    found: dict[str, dict[str, Any]] = {}
    if outfits_root.is_dir():
        for entry in outfits_root.iterdir():
            if not entry.is_dir():
                continue
            manifest_path = entry / "outfit.json"
            if not manifest_path.is_file():
                continue
            oid = sanitize_outfit_id(entry.name)
            label = oid.replace("_", " ").replace("-", " ").title()
            framing = "full_body"
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    label = str(raw.get("label", label) or label).strip()
                    framing = str(raw.get("framing", framing) or framing).strip()
            except Exception:
                pass
            found[oid] = {"id": oid, "label": label, "framing": framing}

    ordered: list[dict[str, Any]] = []
    for key in _OUTFIT_CANONICAL_ORDER:
        if key in found:
            ordered.append(found.pop(key))
    for key in sorted(found):
        ordered.append(found[key])
    if (base / "chill.png").is_file() or not ordered:
        ordered.append({"id": "casual_bust", "label": "Casual (Bust)", "framing": "bust"})
    return ordered


def _load_outfit_manifest(outfit_id: str, assets_dir: Path | None = None) -> dict[str, Any] | None:
    oid = sanitize_outfit_id(outfit_id)
    if oid == "casual_bust":
        return None
    manifest_path = (assets_dir or ASSETS_DIR) / "outfits" / oid / "outfit.json"
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def play_micro_sfx(name: str, *, enabled: bool = True, assets_dir: Path | None = None) -> bool:
    if not enabled or sys.platform != "win32":
        return False
    wav_path = (assets_dir or ASSETS_DIR) / "sfx" / f"{name}.wav"
    if not wav_path.is_file():
        return False
    try:
        import winsound

        return bool(
            winsound.PlaySound(
                str(wav_path),
                winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
            )
        )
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
    vx, vy, vw, vh = avail_rect
    left, right = x <= vx + margin, (x + w) >= (vx + vw - margin)
    top, bottom = y <= vy + margin, (y + h) >= (vy + vh - margin)
    v = "top" if top else ("bottom" if bottom else "")
    hz = "left" if left else ("right" if right else "")
    return f"{v}-{hz}" if (v and hz) else (hz or v or "center")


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
        existing = _load_overlay_prefs(path)
        merged = {**existing, **data}
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(merged, indent=2), encoding="utf-8")
        os.replace(tmp, path)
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
    """Parse a hotkey spec like 'alt+space' or 'ctrl+shift+space' into (modifiers | MOD_NOREPEAT, vk_code)."""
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
    _LONG_PTR, _HWND = ctypes.c_ssize_t, ctypes.c_void_p
    for fn, args, res in (
        ("GetWindowLongPtrW", [_HWND, ctypes.c_int], _LONG_PTR),
        ("SetWindowLongPtrW", [_HWND, ctypes.c_int, _LONG_PTR], _LONG_PTR),
        ("SetWindowPos", [_HWND, _HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint], ctypes.c_int),
        ("RegisterHotKey", [_HWND, ctypes.c_int, wt.UINT, wt.UINT], wt.BOOL),
        ("UnregisterHotKey", [_HWND, ctypes.c_int], wt.BOOL),
        ("ShowWindow", [_HWND, ctypes.c_int], wt.BOOL),
        ("SetForegroundWindow", [_HWND], wt.BOOL),
        ("AllowSetForegroundWindow", [wt.DWORD], wt.BOOL),
        ("GetForegroundWindow", [], _HWND),
        ("GetWindowTextLengthW", [_HWND], ctypes.c_int),
        ("GetWindowTextW", [_HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("GetWindowThreadProcessId", [_HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
    ):
        f = getattr(_user32, fn)
        f.argtypes, f.restype = args, res
else:  # pragma: no cover
    _user32 = None

_k32_cache: Any = None
_k32_proc_cache: Any = None
_ws_trim_fn: Any = None


def _trim_process_working_set() -> None:
    """Ask Windows to shed cold startup/compiler pages from the working set on idle."""
    global _ws_trim_fn
    if sys.platform != "win32":
        return
    try:
        if _ws_trim_fn is None:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.argtypes, k32.GetCurrentProcess.restype = [], ctypes.c_void_p
            k32.SetProcessWorkingSetSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
            k32.SetProcessWorkingSetSize.restype = wt.BOOL
            _ws_trim_fn = k32
        _ws_trim_fn.SetProcessWorkingSetSize(_ws_trim_fn.GetCurrentProcess(), ctypes.c_size_t(-1), ctypes.c_size_t(-1))
    except Exception:
        pass


def get_desktop_idle_seconds() -> float:
    global _k32_cache
    if sys.platform != "win32" or _user32 is None:
        return 0.0
    try:
        if _k32_cache is None:
            class _LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetTickCount.argtypes, k32.GetTickCount.restype = [], wt.DWORD
            _user32.GetLastInputInfo.argtypes, _user32.GetLastInputInfo.restype = [ctypes.POINTER(_LASTINPUTINFO)], wt.BOOL
            _k32_cache = (k32, _LASTINPUTINFO)
        k32, lii_cls = _k32_cache
        lii = lii_cls(cbSize=ctypes.sizeof(lii_cls))
        if not _user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        return ((int(k32.GetTickCount()) - int(lii.dwTime)) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return 0.0


def _get_pid_basename(pid: int) -> str:
    global _k32_proc_cache
    if sys.platform != "win32" or pid <= 0:
        return ""
    try:
        if _k32_proc_cache is None:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes, k32.OpenProcess.restype = [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE
            k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
            k32.QueryFullProcessImageNameW.restype = wt.BOOL
            k32.CloseHandle.argtypes, k32.CloseHandle.restype = [wt.HANDLE], wt.BOOL
            _k32_proc_cache = k32
        k32 = _k32_proc_cache
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ""
        try:
            blen = wt.DWORD(1024)
            bbuf = ctypes.create_unicode_buffer(blen.value)
            if k32.QueryFullProcessImageNameW(handle, 0, bbuf, ctypes.byref(blen)):
                return Path(bbuf.value).name
        finally:
            k32.CloseHandle(handle)
    except Exception:
        pass
    return ""


def _capture_foreground_window_context() -> tuple[str, str, int]:
    """Read the user's currently focused non-companion Win32 window in <0.1ms before opening Spotlight."""
    if sys.platform != "win32" or _user32 is None:
        return ("", "", 0)
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return ("", "", 0)
        pid = wt.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) == os.getpid():
            return ("", "", 0)
        tlen = int(_user32.GetWindowTextLengthW(hwnd))
        title = ""
        if tlen > 0:
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            _user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            title = tbuf.value.strip()
        if title in COMPANION_WINDOW_TITLES:
            return ("", "", 0)
        proc_name = _get_pid_basename(int(pid.value))
        if proc_name.lower() == "explorer.exe" and not title:
            return ("", "", 0)
        return (title, proc_name, int(hwnd))
    except Exception:
        return ("", "", 0)


def phys_rect_to_dip(
    rect_phys: Any,
    mon_rc_phys: Any,
    screen_geo_dip: tuple[int, int, int, int],
    dpr: float,
) -> tuple[float, float, float, float]:
    scale = max(0.5, float(dpr))
    sx, sy, _sw, _sh = screen_geo_dip
    px0, py0, px1, py1 = (int(rect_phys[0]), int(rect_phys[1]), int(rect_phys[2]), int(rect_phys[3]))
    mx0, my0 = int(mon_rc_phys[0]), int(mon_rc_phys[1])
    return (
        sx + (px0 - mx0) / scale,
        sy + (py0 - my0) / scale,
        max(0.0, (px1 - px0) / scale),
        max(0.0, (py1 - py0) / scale),
    )


def compute_spatial_target(
    requested_mode: str,
    *,
    avatar_size: tuple[int, int],
    avail_rect: tuple[int, int, int, int],
    win_rect_dip: tuple[float, float, float, float] | None = None,
    is_maximized: bool = False,
    is_shell: bool = False,
    custom_offset: tuple[int, int] | None = None,
    margin_right: int = 16,
    margin_bottom: int = 0,
    hovered: bool = False,
    idle_s: float = 0.0,
    auto_perch: bool = True,
) -> tuple[str, int, int, float]:
    aw, ah = max(1, int(avatar_size[0])), max(1, int(avatar_size[1]))
    vx, vy, vw, vh = avail_rect
    max_x, max_y = max(vx, vx + vw - aw), max(vy, vy + vh - ah)
    if requested_mode == "free_pinned" and custom_offset is not None:
        return (
            "free_pinned",
            max(vx, min(vx + int(custom_offset[0]), max_x)),
            max(vy, min(vy + int(custom_offset[1]), max_y)),
            0.0,
        )
    mode = requested_mode if requested_mode in VALID_SPATIAL_MODES else "auto"
    if mode == "auto":
        if idle_s >= 30.0 or is_shell or win_rect_dip is None or not auto_perch:
            mode = "taskbar_dock"
        elif is_maximized or (win_rect_dip[2] >= vw * 0.90 and win_rect_dip[3] >= vh * 0.90):
            mode = "edge_peek"
        elif win_rect_dip[2] >= 240.0 and (win_rect_dip[1] - vy) >= 96.0:
            mode = "perched_window"
        else:
            mode = "taskbar_dock"
    if (
        mode == "perched_window"
        and win_rect_dip is not None
        and not is_shell
        and win_rect_dip[2] >= 240.0
        and (win_rect_dip[1] - vy) >= 96.0
    ):
        wx, wy, ww, _ = win_rect_dip
        cap_lim = wx + ww - _CAPTION_EXCLUSION_DIP - aw
        raw_x = wx + (ww * 0.68) - (aw * 0.5)
        px = (
            max(wx + 8.0, min(raw_x, cap_lim))
            if cap_lim >= wx + 8.0
            else max(wx + 4.0, min(raw_x, wx + ww - _CAPTION_EXCLUSION_DIP))
        )
        return (
            "perched_window",
            int(round(max(float(vx), min(px, float(max_x))))),
            int(round(max(float(vy), min(wy - ah + 2.0, float(max_y))))),
            0.0,
        )
    if mode == "edge_peek":
        px = max(vx, max_x - 4) if hovered else max(vx, vx + vw - int(round(aw * 0.38)))
        return (
            "edge_peek",
            int(px),
            max(vy + 48, min(max_y - 24, int(round(vy + vh * 0.35)))),
            0.0 if hovered else -12.0,
        )
    if mode == "free_pinned" and custom_offset is not None:
        return (
            "free_pinned",
            max(vx, min(vx + int(custom_offset[0]), max_x)),
            max(vy, min(vy + int(custom_offset[1]), max_y)),
            0.0,
        )
    return (
        "taskbar_dock",
        max(vx, min(vx + vw - aw - int(margin_right), max_x)),
        max(vy, min(vy + vh - ah - int(margin_bottom), max_y)),
        0.0,
    )


def _load_manifest_pose_layers(manifest_path: Path, pose: str, *, dpr: float = 2.0) -> dict[str, Any] | None:
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        poses_map = raw.get("poses") if isinstance(raw.get("poses"), dict) else raw
        pose_entry = poses_map.get(pose) if isinstance(poses_map, dict) else None
        raw_layers = pose_entry.get("layers") if isinstance(pose_entry, dict) else None
    except Exception:
        return None
    if not raw_layers:
        return None
    items: list[tuple[str, str]] = []
    if isinstance(raw_layers, dict):
        items = [
            (r, str(raw_layers[r]))
            for r in (
                "hair_back",
                "torso",
                "base",
                "head_base",
                "eye_sclera",
                "iris_pair",
                "eyelid_closed",
                "mouth_brow",
                "hair_front",
            )
            if raw_layers.get(r)
        ]
    elif isinstance(raw_layers, list):
        for it in sorted(raw_layers, key=lambda x: int(x.get("z", 0)) if isinstance(x, dict) else 0):
            if not isinstance(it, dict) or not (it.get("role") or it.get("name")) or not it.get("path"):
                return None
            items.append((str(it.get("role") or it.get("name")), str(it["path"])))
    else:
        return None
    layers: list[dict[str, Any]] = []
    for role, rel in items:
        fpath = (manifest_path.parent / rel).resolve()
        pm = QPixmap(str(fpath)) if fpath.is_file() else QPixmap()
        if pm.isNull():
            return None
        pm.setDevicePixelRatio(max(1.0, float(dpr)))
        layers.append({"role": role, "pixmap": pm})
    roles = {e["role"] for e in layers}
    if not (("base" in roles) or ("torso" in roles and "head_base" in roles)):
        return None
    return {"layers": layers, "eye_socket": pose_entry.get("eye_socket")}


_IGNORED_FOCUS_CLASSES: frozenset[str] = frozenset(
    {
        "windows.internal.shell.tabproxywindow",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "progman",
        "workerw",
        "applicationframewindow",
    }
)


def _try_wake_warm_workbench_ipc(*, route: str = "", thread_id: str = "") -> bool:
    """Wake an already-running warm Workbench host in <15ms over loopback IPC without spawning Python."""
    ipc_path = _resolve_workbench_ipc_path()
    if not ipc_path.is_file():
        return False
    try:
        info = json.loads(ipc_path.read_text(encoding="utf-8"))
        if not isinstance(info, dict):
            return False
        pid = int(info.get("pid") or 0)
        port = int(info.get("port") or 0)
        token = str(info.get("token") or "")
        if pid <= 0 or port <= 0:
            return False
        if sys.platform == "win32":
            proc_base = _get_pid_basename(pid).lower()
            if not proc_base or "python" not in proc_base:
                return False
            if _user32 is not None:
                _user32.AllowSetForegroundWindow(wt.DWORD(pid))
        payload = json.dumps(
            {"cmd": "wake", "route": route, "thread_id": thread_id, "token": token}
        ).encode("utf-8")
        with socket.create_connection(("127.0.0.1", port), timeout=0.45) as sock:
            sock.sendall(payload)
            resp = sock.recv(256)
            return b'"ok":true' in resp
    except Exception:
        return False


def _focus_window_by_title(title: str, *, target_pid: int | None = None) -> bool:
    """Restore and focus an existing genuine top-level window matching `title` on Windows."""
    if sys.platform != "win32" or not title:
        return False
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.IsWindowVisible.argtypes, u32.IsWindowVisible.restype = [wt.HWND], wt.BOOL
        u32.IsIconic.argtypes, u32.IsIconic.restype = [wt.HWND], wt.BOOL
        u32.GetWindowTextLengthW.argtypes, u32.GetWindowTextLengthW.restype = [wt.HWND], ctypes.c_int
        u32.GetWindowTextW.argtypes, u32.GetWindowTextW.restype = [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int
        u32.GetClassNameW.argtypes, u32.GetClassNameW.restype = [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int
        u32.GetWindowThreadProcessId.argtypes, u32.GetWindowThreadProcessId.restype = [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD
        u32.GetWindowRect.argtypes, u32.GetWindowRect.restype = [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL
        u32.ShowWindow.argtypes, u32.ShowWindow.restype = [wt.HWND, ctypes.c_int], wt.BOOL
        u32.BringWindowToTop.argtypes, u32.BringWindowToTop.restype = [wt.HWND], wt.BOOL
        u32.SetForegroundWindow.argtypes, u32.SetForegroundWindow.restype = [wt.HWND], wt.BOOL
        u32.AllowSetForegroundWindow.argtypes, u32.AllowSetForegroundWindow.restype = [wt.DWORD], wt.BOOL

        dwm: Any = None
        try:
            dwm = ctypes.WinDLL("dwmapi")
            dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
            dwm.DwmGetWindowAttribute.restype = ctypes.c_long
        except Exception:
            dwm = None

        target_str = str(title)
        found: list[tuple[int, int]] = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not hwnd or not bool(u32.IsWindowVisible(hwnd)):
                return True
            tlen = int(u32.GetWindowTextLengthW(hwnd))
            if tlen <= 0:
                return True
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            u32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            if tbuf.value != target_str:
                return True
            cbuf = ctypes.create_unicode_buffer(256)
            u32.GetClassNameW(hwnd, cbuf, 256)
            cls_norm = cbuf.value.strip().lower()
            if cls_norm in _IGNORED_FOCUS_CLASSES or cls_norm.startswith("windows.internal.shell."):
                return True
            if dwm is not None:
                cloaked = ctypes.c_int(0)
                if (
                    dwm.DwmGetWindowAttribute(
                        wt.HWND(hwnd),
                        wt.DWORD(14),
                        ctypes.byref(cloaked),
                        wt.DWORD(ctypes.sizeof(cloaked)),
                    )
                    == 0
                    and cloaked.value != 0
                ):
                    return True
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if target_pid is not None:
                if int(pid.value) != int(target_pid):
                    return True
            elif _get_pid_basename(int(pid.value)).lower() == "explorer.exe":
                return True
            if not bool(u32.IsIconic(hwnd)):
                rect = wt.RECT()
                if not u32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                if (rect.right - rect.left) < 200 or (rect.bottom - rect.top) < 150:
                    return True
            found.append((int(hwnd), int(pid.value)))
            return False

        u32.EnumWindows(_enum_cb, 0)
        if not found:
            return False
        hwnd, win_pid = found[0]
        if win_pid > 0:
            u32.AllowSetForegroundWindow(wt.DWORD(win_pid))
        u32.ShowWindow(wt.HWND(hwnd), 9 if bool(u32.IsIconic(wt.HWND(hwnd))) else 5)
        u32.BringWindowToTop(wt.HWND(hwnd))
        return bool(u32.SetForegroundWindow(wt.HWND(hwnd)))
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
    outfit_received = Signal(dict)
    personality_received = Signal(dict)
    v2_msg_received = Signal(dict)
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
                        sig_map = {
                            "sync": self.sync_received,
                            "set_pose": self.pose_received,
                            "set_props": self.props_received,
                            "set_visibility": self.visibility_received,
                            "show_bubble": self.bubble_show_received,
                            "clear_bubble": self.bubble_clear_received,
                            "set_outfit": self.outfit_received,
                            "set_personality": self.personality_received,
                        }
                        if mtype in sig_map:
                            sig_map[mtype].emit(msg)
                        elif mtype in (
                            "set_inner_state",
                            "set_ambient_env",
                            "window_geometry",
                            "set_spatial_mode",
                            "get_perf_stats",
                            "set_gui_ghost",
                            "chat_stream_start",
                            "chat_stream_delta",
                            "chat_stream_end",
                            "chat_stream_thinking",
                            "tool_trace",
                            "chat_message",
                            "voice_state",
                            "set_overlay_compact",
                            "set_trust_mode",
                            "set_dnd_mode",
                            "set_persona_settings",
                            "subagent_update",
                            "activity_status",
                        ):
                            self.v2_msg_received.emit(msg)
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
    ax, ay, aw, _ = avatar_rect
    vx, vy, vw, vh = avail_rect
    bw, bh = bubble_size
    min_x, min_y = vx + edge_padding, vy + edge_padding
    x = max(min_x, min((ax + aw) - bw, max(min_x, vx + vw - bw - edge_padding)))
    y = max(min_y, min(ay - bh - gap_px, max(min_y, vy + vh - bh - edge_padding)))
    tail_x = max(18, min(ax + (aw // 2) - x, max(18, bw - 18)))
    return int(x), int(y), int(tail_x)


def _bubble_text_to_rich_html(text: str) -> str:
    escaped = html.escape(str(text or "").replace("\r\n", "\n"), quote=True)

    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if tok.startswith("`") and tok.endswith("`") and len(tok) >= 2:
            return (
                '<span style="background-color:#1E2538;color:#C4B5FD;'
                "font-family:'Cascadia Code','Consolas',monospace;font-size:11px;"
                'padding:1px 4px;border-radius:3px;">'
                f"{tok[1:-1]}</span>"
            )
        if tok.startswith("**") and tok.endswith("**") and len(tok) >= 4:
            return f'<b style="color:#FFFFFF;">{tok[2:-2]}</b>'
        return tok

    formatted = _INLINE_BUBBLE_MD_RE.sub(_repl, escaped).replace("\n", "<br>")
    return f'<div style="color:#EEF2FF;line-height:1.36;">{formatted}</div>'


def _render_bubble_text_win32(
    text: str,
    max_logical_width: int,
    *,
    font_px: int = 12,
    dpr: float = 0.0,
) -> tuple[QPixmap, int, int]:
    """Render DPR-aware rich text (with full color emoji & inline code) onto a transparent QPixmap."""
    eff_dpr = float(dpr)
    if eff_dpr <= 0.1:
        scr = QGuiApplication.primaryScreen()
        eff_dpr = float(scr.devicePixelRatio()) if scr is not None else 2.0
    eff_dpr = max(1.0, min(3.5, eff_dpr))

    max_w = max(48, int(max_logical_width))
    doc = QTextDocument()
    doc.setDocumentMargin(0.0)
    font = QFont("Segoe UI", -1)
    font.setPixelSize(max(10, int(font_px)))
    doc.setDefaultFont(font)
    doc.setHtml(_bubble_text_to_rich_html(text))
    doc.setTextWidth(float(max_w))
    ideal_w = max(1, min(max_w, math.ceil(doc.idealWidth())))
    doc.setTextWidth(float(ideal_w))
    sz = doc.size()
    lw = max(1, math.ceil(sz.width()))
    lh = max(1, math.ceil(sz.height()))

    pm = QPixmap(max(1, math.ceil(lw * eff_dpr)), max(1, math.ceil(lh * eff_dpr)))
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(eff_dpr)

    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    doc.drawContents(p, QRectF(0.0, 0.0, float(lw), float(lh)))
    p.end()
    return pm, lw, lh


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
    """Crisp DPR-aware non-activating speech toast with color emoji, inline code, Copy, and 1-click Reply."""

    copied = Signal(str)
    reply_requested = Signal(str)
    open_chat_requested = Signal()
    action_clicked = Signal(dict)

    _TAIL_HEIGHT, _PAD_X, _PAD_Y, _RADIUS, _COPY_BTN_SIZE, _COPY_BTN_GAP = 7, 13, 10, 12, 20, 6
    _ACTION_ROW_H = 26

    def __init__(
        self,
        *,
        max_width: int = 300,
        fade_in_ms: int = 160,
        fade_out_ms: int = 240,
        gap_px: int = 8,
        fps: int = 30,
        click_through_full: bool = False,
    ) -> None:
        super().__init__(None)
        self._max_width = max(160, int(max_width))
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
        self._text, self._mood, self._opacity, self._tail_x = "", "chill", 0.0, 120
        self._actions: list[dict[str, str]] = []
        self._action_rects: list[tuple[QRect, dict[str, str]]] = []
        self._reply_rect = QRect()
        self._rem_ms = 0
        self._hold_ms = 5500
        self._hold_ts = self._phase_ts = 0.0
        self._hovered = self._hover_copy = self._hover_reply = self._copied_feedback = self._menu_open = False
        self._phase = "idle"
        self._fade_timer, self._hold_timer, self._copied_timer = QTimer(self), QTimer(self), QTimer(self)
        self._fade_timer.setInterval(max(16, int(round(1000 / max(1, int(fps))))))
        self._fade_timer.timeout.connect(self._on_fade_tick)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.timeout.connect(self._start_fade_out)
        self._copied_timer.setSingleShot(True)
        self._copied_timer.timeout.connect(
            lambda: (setattr(self, "_copied_feedback", False), self.update() if self.isVisible() else None)
        )
        self.set_click_through(self._click_through_full)

    def set_click_through(self, full: bool) -> None:
        self._click_through_full = bool(full)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._click_through_full)
        if self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)

    def _copy_btn_rect(self) -> QRect:
        return QRect(
            max(self._PAD_X, self.width() - self._PAD_X - self._COPY_BTN_SIZE + 2),
            max(4, self._PAD_Y - 1),
            self._COPY_BTN_SIZE,
            self._COPY_BTN_SIZE,
        )

    def _start_hold_timer(self, dur_ms: int) -> None:
        self._rem_ms, self._hold_ts = max(250, int(dur_ms)), time.monotonic()
        self._hold_timer.start(self._rem_ms)

    def copy_text(self) -> bool:
        if not self._text or not _copy_to_clipboard(self._text):
            return False
        self._copied_feedback = True
        self._copied_timer.start(1400)
        if not self._hovered and self._phase in ("hold", "fade_out"):
            self._fade_timer.stop()
            self._opacity, self._phase = 1.0, "hold"
            self._start_hold_timer(max(1800, self._rem_ms))
        self.copied.emit(self._text)
        if self.isVisible():
            self.update()
        return True

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)

    def reposition(self, avatar_rect: tuple[int, int, int, int], avail_rect: tuple[int, int, int, int]) -> None:
        if self._text:
            x, y, self._tail_x = clamp_bubble_position(
                avatar_rect,
                avail_rect,
                (self.width(), self.height()),
                gap_px=self._gap_px,
            )
            self.move(x, y)

    def show_message(
        self,
        *,
        text: str,
        mood: str,
        duration_ms: int,
        avatar_rect: tuple[int, int, int, int],
        avail_rect: tuple[int, int, int, int],
        actions: list[dict[str, str]] | None = None,
    ) -> None:
        clean = text.strip()
        if not clean:
            return
        for t in (self._fade_timer, self._hold_timer, self._copied_timer):
            t.stop()
        self._copied_feedback = self._hover_copy = self._hover_reply = False
        self._rem_ms = 0
        self._actions = [
            dict(a) for a in (actions or []) if isinstance(a, dict) and str(a.get("label") or "").strip()
        ][:3]
        self._action_rects = []
        self._reply_rect = QRect()

        scr = QGuiApplication.screenAt(QPoint(avatar_rect[0], avatar_rect[1])) or QGuiApplication.primaryScreen()
        dpr = float(scr.devicePixelRatio()) if scr is not None else 2.0

        self._text_pixmap, tw, th = _render_bubble_text_win32(
            clean,
            max(100, self._max_width - self._PAD_X * 2 - self._COPY_BTN_SIZE - self._COPY_BTN_GAP),
            font_px=12,
            dpr=dpr,
        )
        self._text = clean
        self._mood = mood if is_valid_pose(mood) else "chill"
        self._hold_ms = max(500, int(duration_ms))

        # Always include room for action pills + Reply pill when interactive
        has_footer = not self._click_through_full
        extra_h = (self._ACTION_ROW_H + 4) if (self._actions or has_footer) else 0
        box_w = max(136, min(self._max_width, tw + self._PAD_X * 2 + self._COPY_BTN_SIZE + self._COPY_BTN_GAP + 4))
        if self._actions:
            box_w = max(box_w, min(self._max_width, 224))
        box_h = max(40, max(th, self._COPY_BTN_SIZE) + self._PAD_Y * 2 + self._TAIL_HEIGHT + extra_h)
        self.resize(box_w, box_h)
        self.reposition(avatar_rect, avail_rect)
        if self._fade_in_ms <= 0:
            self._opacity, self._phase = 1.0, "hold"
            self.show()
            _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)
            self.update()
            if not self._hovered:
                self._start_hold_timer(self._hold_ms)
            else:
                self._rem_ms = self._hold_ms
            return
        self._opacity, self._phase, self._phase_ts = 0.0, "fade_in", time.monotonic()
        self.show()
        _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)
        self.update()
        self._fade_timer.start()

    def clear_immediately(self) -> None:
        for t in (self._fade_timer, self._hold_timer, self._copied_timer):
            t.stop()
        self._phase, self._opacity, self._text, self._text_pixmap, self._rem_ms = "idle", 0.0, "", None, 0
        self._hovered = self._hover_copy = self._hover_reply = self._copied_feedback = False
        self._reply_rect = QRect()
        self.unsetCursor()
        if self.isVisible():
            self.hide()

    def _start_fade_out(self) -> None:
        if self._hovered or self._menu_open:
            self._rem_ms = max(self._rem_ms, 1500)
        elif not self.isVisible():
            self._phase = "idle"
        elif self._fade_out_ms <= 0:
            self.clear_immediately()
        else:
            self._phase, self._phase_ts = "fade_out", time.monotonic()
            if not self._fade_timer.isActive():
                self._fade_timer.start()

    def _on_fade_tick(self) -> None:
        em = (time.monotonic() - self._phase_ts) * 1000.0
        if self._phase == "fade_in":
            t = min(1.0, em / max(1.0, float(self._fade_in_ms)))
            self._opacity = 1.0 - (1.0 - t) ** 2
            self.update()
            if t >= 1.0:
                self._fade_timer.stop()
                self._opacity, self._phase = 1.0, "hold"
                if not self._hovered and not self._menu_open:
                    self._start_hold_timer(self._hold_ms)
                else:
                    self._rem_ms = self._hold_ms
        elif self._phase == "fade_out":
            if self._hovered or self._menu_open:
                self._fade_timer.stop()
                self._opacity, self._phase, self._rem_ms = 1.0, "hold", max(self._rem_ms, 1500)
                self.update()
                return
            t = min(1.0, em / max(1.0, float(self._fade_out_ms)))
            self._opacity = max(0.0, 1.0 - t**2)
            self.update()
            if t >= 1.0:
                self.clear_immediately()
        else:
            self._fade_timer.stop()

    def enterEvent(self, event: Any) -> None:
        self._hovered = True
        if self._hold_timer.isActive():
            self._rem_ms = max(1500, self._rem_ms - int(round((time.monotonic() - self._hold_ts) * 1000.0)))
            self._hold_timer.stop()
        if self._phase == "fade_out":
            self._fade_timer.stop()
            self._opacity, self._phase, self._rem_ms = 1.0, "hold", max(1500, self._rem_ms)
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hovered = self._hover_copy = self._hover_reply = False
        self.unsetCursor()
        if self._phase == "hold" and not self._menu_open and self.isVisible():
            self._start_hold_timer(max(1500, self._rem_ms or self._hold_ms))
        self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._click_through_full:
            event.ignore()
            return
        pos = event.position().toPoint() if hasattr(event, "position") else QPoint(-1, -1)
        over_copy = self._copy_btn_rect().contains(pos)
        over_reply = not self._reply_rect.isNull() and self._reply_rect.contains(pos)
        over_act = any(arc.contains(pos) for arc, _ in self._action_rects)
        if over_copy != self._hover_copy or over_reply != self._hover_reply:
            self._hover_copy = over_copy
            self._hover_reply = over_reply
            self.setToolTip(
                ("Copied!" if self._copied_feedback else "Copy message")
                if over_copy
                else ("Reply in Spotlight" if over_reply else "")
            )
            self.update()
        if over_copy or over_reply or over_act:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event: Any) -> None:
        if self._click_through_full:
            event.ignore()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            pt = event.position().toPoint() if hasattr(event, "position") else QPoint(-1, -1)
            for arc, act in self._action_rects:
                if arc.contains(pt):
                    self.action_clicked.emit(act)
                    self.clear_immediately()
                    event.accept()
                    return
            if not self._reply_rect.isNull() and self._reply_rect.contains(pt):
                msg_txt = self._text
                self.clear_immediately()
                self.reply_requested.emit(msg_txt)
                event.accept()
                return
            if self._copy_btn_rect().contains(pt):
                self.copy_text()
                self.setToolTip("Copied!")
                event.accept()
                return
        if event.button() == Qt.MouseButton.RightButton and self._text:
            self._menu_open = True
            self._hold_timer.stop()
            menu = QMenu(self)
            menu.setStyleSheet(_MENU_QSS)
            r_act = menu.addAction("Reply in Spotlight...")
            c_act = menu.addAction("Copy Message")
            wb_act = menu.addAction("Open Kiri Workbench")
            menu.addSeparator()
            d_act = menu.addAction("Dismiss")
            chosen = menu.exec(
                event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self.mapToGlobal(QPoint(0, 0))
            )
            self._menu_open = False
            if chosen == r_act:
                msg_txt = self._text
                self.clear_immediately()
                self.reply_requested.emit(msg_txt)
            elif chosen == c_act:
                self.copy_text()
            elif chosen == wb_act:
                self.open_chat_requested.emit()
            elif chosen == d_act:
                self.clear_immediately()
            elif not self._hovered and self._phase == "hold" and self.isVisible():
                self._start_hold_timer(max(1500, self._rem_ms or self._hold_ms))
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event: Any) -> None:
        del event
        if self._text_pixmap is None or self._opacity <= 0.005:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setOpacity(self._opacity)
        bh, w, r = float(self.height() - self._TAIL_HEIGHT), float(self.width()), float(self._RADIUS)
        tx = float(max(18, min(self._tail_x, self.width() - 18)))
        path = QPainterPath()
        path.moveTo(0.5 + r, 0.5)
        path.lineTo(w - 0.5 - r, 0.5)
        path.arcTo(w - 0.5 - 2 * r, 0.5, 2 * r, 2 * r, 90.0, -90.0)
        path.lineTo(w - 0.5, bh - r)
        path.arcTo(w - 0.5 - 2 * r, bh - 2 * r, 2 * r, 2 * r, 0.0, -90.0)
        path.lineTo(tx + 6.0, bh)
        path.lineTo(tx, float(self.height()) - 0.5)
        path.lineTo(tx - 6.0, bh)
        path.lineTo(0.5 + r, bh)
        path.arcTo(0.5, bh - 2 * r, 2 * r, 2 * r, 270.0, -90.0)
        path.lineTo(0.5, 0.5 + r)
        path.arcTo(0.5, 0.5, 2 * r, 2 * r, 180.0, -90.0)
        path.closeSubpath()

        mr, mg, mb = _MOOD_BORDER_COLORS.get(self._mood, (124, 108, 255))
        p.setBrush(QColor(13, 16, 25, 242))
        p.setPen(QPen(QColor(mr, mg, mb, 195), 1.2))
        p.drawPath(path)

        p.drawPixmap(self._PAD_X, self._PAD_Y, self._text_pixmap)

        if not self._click_through_full:
            self._action_rects = []
            py = int(bh) - self._ACTION_ROW_H - 3
            px = self._PAD_X

            # Render explicit action pills
            for act in self._actions:
                lbl = str(act.get("label") or "")[:18]
                pw = max(54, min(116, len(lbl) * 6 + 18))
                if px + pw > self.width() - self._PAD_X - 58:
                    break
                rc_a = QRect(px, py, pw, 20)
                self._action_rects.append((rc_a, act))
                p.setBrush(QColor(124, 108, 255, 56))
                p.setPen(QPen(QColor(139, 124, 255, 200), 1.0))
                p.drawRoundedRect(QRectF(rc_a), 9.0, 9.0)
                p.setPen(QColor(238, 242, 255, 248))
                p.drawText(rc_a, Qt.AlignmentFlag.AlignCenter, lbl)
                px += pw + 6

            # Crisp 1-click Reply pill anchored bottom-right
            rw = 52
            rx = max(px, self.width() - self._PAD_X - rw)
            self._reply_rect = QRect(rx, py, rw, 20)
            r_bg = QColor(124, 108, 255, 95) if self._hover_reply else QColor(30, 36, 54, 210)
            r_bd = QColor(139, 124, 255, 230) if self._hover_reply else QColor(148, 163, 184, 70)
            p.setBrush(r_bg)
            p.setPen(QPen(r_bd, 1.0))
            p.drawRoundedRect(QRectF(self._reply_rect), 9.0, 9.0)
            p.setPen(QColor("#EEF2FF") if self._hover_reply else QColor("#CBD5E1"))
            p.drawText(self._reply_rect, Qt.AlignmentFlag.AlignCenter, "Reply")

            # Copy icon button top-right
            rc = self._copy_btn_rect()
            bg, bd, fg = (
                ((27, 51, 38, 225), (105, 195, 145, 220), (105, 195, 145, 255))
                if self._copied_feedback
                else (
                    ((47, 53, 66, 230), (124, 108, 255, 225), (238, 241, 246, 255))
                    if self._hover_copy
                    else (
                        ((34, 38, 48, 200), (68, 76, 92, 180), (203, 211, 225, 225))
                        if self._hovered
                        else ((30, 34, 42, 130), (62, 70, 84, 110), (174, 184, 200, 165))
                    )
                )
            )
            p.setBrush(QColor(*bg))
            p.setPen(QPen(QColor(*bd), 1.0))
            p.drawRoundedRect(QRectF(rc), 5.0, 5.0)
            ip = QPen(QColor(*fg), 1.35)
            ip.setCapStyle(Qt.PenCapStyle.RoundCap)
            ip.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(ip)
            p.setBrush(Qt.BrushStyle.NoBrush)
            cx, cy = float(rc.x()), float(rc.y())
            if self._copied_feedback:
                cp = QPainterPath()
                cp.moveTo(cx + 5.5, cy + 10.5)
                cp.lineTo(cx + 8.6, cy + 13.5)
                cp.lineTo(cx + 14.5, cy + 6.8)
                p.drawPath(cp)
            else:
                p.drawRoundedRect(QRectF(cx + 7.5, cy + 4.5, 7.5, 9.0), 1.3, 1.3)
                p.setBrush(QColor(*bg))
                p.drawRoundedRect(QRectF(cx + 4.8, cy + 6.8, 7.5, 9.0), 1.3, 1.3)
        p.end()


class AvatarOverlay(QWidget):
    """Frameless transparent Desktop Companion HUD + Dynamic-Island Compact Pill (adaptive 30/10/0 FPS)."""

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
        idle_fps: int = 10,
        default_pose: str = "chill",
        click_through_mode: str = "alpha",
        bubble_max_width: int = 300,
        bubble_duration_ms: int = 5500,
        bubble_fade_in_ms: int = 160,
        bubble_fade_out_ms: int = 240,
        bubble_gap_px: int = 8,
        quick_reply_hotkey: str = "alt+space",
        quick_reply_width: int = 620,
        chat_window_hotkey: str = "ctrl+alt+c",
        compact_hotkey: str = "ctrl+alt+m",
        blink_enabled: bool = True,
        blink_min_interval_ms: int = 5000,
        blink_max_interval_ms: int = 10000,
        blink_duration_ms: int = 130,
        sfx_enabled: bool = True,
        allow_assistant_peek: bool = True,
        prefs_path: Path | None = None,
        idle_seconds_provider: Any = None,
        cursor_pos_provider: Any = None,
        clock: Any = None,
        manifest_path: Path | None = None,
        auto_perch: bool = True,
    ) -> None:
        super().__init__(None)
        self._ws_worker = ws_worker
        self._config_path = Path(config_path).resolve() if config_path else (PROJECT_ROOT / "plugins.toml")
        self._prefs_path = Path(prefs_path).resolve() if prefs_path else DEFAULT_PREFS_PATH
        self._manifest_path = Path(manifest_path).resolve() if manifest_path else DEFAULT_MANIFEST_PATH
        self._has_manifest_file = self._manifest_path.is_file()
        self._idle_seconds_provider = idle_seconds_provider or get_desktop_idle_seconds
        self._clock = clock or time.monotonic
        self._cursor_pos_provider = cursor_pos_provider or (lambda: (self.cursor().pos().x(), self.cursor().pos().y()))

        self._chat_proc: subprocess.Popen[Any] | None = None
        self._quick_reply: Any = None
        self._bubble: SpeechBubbleWindow | None = None
        self._pending_bubble: Any = None
        self._last_bubble_text = ""

        self._logical_size = max(48, int(logical_size))
        self._margin_right, self._margin_bottom = int(margin_right), int(margin_bottom)
        self._default_transition_ms, self._transition_fps = max(0, int(transition_ms)), max(1, int(transition_fps))
        self._idle_fps = max(1, min(self._transition_fps, int(idle_fps)))
        self._click_through_mode = "full" if click_through_mode == "full" else "alpha"
        # Upgrade legacy 240px bubble ceiling to at least 300px for crisp readability
        self._bubble_max_width = max(300, int(bubble_max_width))
        self._default_bubble_duration_ms = max(500, int(bubble_duration_ms))
        self._bubble_fade_in_ms = max(0, int(bubble_fade_in_ms))
        self._bubble_fade_out_ms = max(0, int(bubble_fade_out_ms))
        self._bubble_gap_px = max(2, int(bubble_gap_px))
        self._pose = default_pose if is_valid_pose(default_pose) else "chill"
        self._manual_hidden = self._fullscreen_hidden = self._quitting = False
        self._snark_locked = self._auto_grounded = self._privacy_mode = False
        self._dnd_mode = False
        self._voice_enabled = False
        self._voice_state: str = "idle"
        self._voice_level: float = 0.0
        self._active_subagent_ids: set[str] = set()
        self._activity_label: str = ""
        self._trust_mode: str = "full_auto"
        self._workbench_url: str = os.environ.get("DESKTOP_FRIEND_WORKBENCH_URL", "http://127.0.0.1:8768")
        self.setAcceptDrops(True)
        self._allow_assistant_peek = bool(allow_assistant_peek)
        self._active_contract_goal: str | None = None

        # Normalize legacy 310px config width up to sleek 620px Spotlight Command Pill
        raw_qrw = int(quick_reply_width)
        self._quick_reply_width = 620 if raw_qrw <= 360 else max(420, raw_qrw)
        self._quick_reply_hotkey = str(quick_reply_hotkey or "alt+space")
        self._chat_window_hotkey = str(chat_window_hotkey or "ctrl+alt+c")
        self._compact_hotkey = str(compact_hotkey or "ctrl+alt+m")

        self._hotkey_id = 0xDF01
        self._chat_hotkey_id = 0xDF02
        self._compact_hotkey_id = 0xDF03
        self._hotkey_alt_id = 0xDF04
        self._hotkey_registered = False
        self._chat_hotkey_registered = False
        self._compact_hotkey_registered = False
        self._hotkey_alt_registered = False

        prefs = _load_overlay_prefs(self._prefs_path)
        ro = prefs.get("custom_offset")
        self._custom_offset = (int(ro[0]), int(ro[1])) if isinstance(ro, (list, tuple)) and len(ro) == 2 else None
        self._sfx_enabled = bool(prefs.get("sfx_enabled", sfx_enabled))
        self._auto_perch = bool(prefs.get("auto_perch", auto_perch))
        self._compact_mode: bool = bool(prefs.get("compact_mode", False))

        self._blink_enabled, self._blink_min_ms = bool(blink_enabled), max(500, int(blink_min_interval_ms))
        self._blink_max_ms = max(self._blink_min_ms, int(blink_max_interval_ms))
        self._blink_duration_ms = max(50, int(blink_duration_ms))
        self._is_blinking, self._blink_stage = False, "open"
        self._active_props: list[str] = []
        self._prop_pixmaps: dict[str, QPixmap] = {}
        self._breath_period_ms, self._breath_phase = 4048, 0.0
        self._cadence_bpm = self._effective_cadence_bpm = 0
        self._cadence_phase = 0.0
        self._tint_name, self._tint_hex, self._tint_alpha = "daylight_neutral", "#000000", 0.0
        self._lamp_mode, self._posture_hint, self._tinkering_active = "off", "normal", False
        self._shadow_pixmap: QPixmap | None = None
        self._tp_pm: QPixmap | None = None
        self._tp_key: Any = None
        self._tp_alpha = 0.0
        self._target_screen: Any = None
        self._ml_cache = (
            _load_manifest_pose_layers(self._manifest_path, self._pose, dpr=self._current_dpr())
            if self._has_manifest_file
            else None
        )
        now0 = float(self._clock())
        self._paint_count, self._anim_fps = 0, 0
        self._last_tick_ts = self._last_cursor_move_ts = now0
        self._show_idle_base = 0.0
        self._lp_pos: tuple[int, int] | None = None
        self._prox = self._hovered = False
        self._c_lean = 0.0
        self._c_iris = (0.0, 0.0)
        self._hover_compact_snip = False
        self._hover_compact_voice = False
        self._spatial_mode = "free_pinned" if self._custom_offset is not None else "taskbar_dock"
        self._requested_spatial_mode = "free_pinned" if self._custom_offset is not None else "auto"
        self._win_rect_dip: tuple[float, float, float, float] | None = None
        self._win_is_maximized = self._win_is_shell = False
        self._spatial_tilt_deg = 0.0
        self._se_on, self._se_s, self._se_t, self._se_ts, self._se_d = False, (0, 0), (0, 0), 0.0, 0.25
        self._lc_sample: tuple[float, float, float] | None = None
        self._dodge_offset_x, self._d_until, self._d_yield = 0, 0.0, False
        self._dodge_restore_timer: QTimer | None = None
        self._press_gpos: QPoint | None = None
        self._press_wpos: QPoint | None = None
        self._drag_visual_pixmap: QPixmap | None = None
        self._last_drag_x, self._dragging, self._drag_tilt_deg = 0, False, 0.0
        self._drag_samples: deque[tuple[float, float, float]] = deque(maxlen=4)
        self._poke_timestamps: deque[float] = deque(maxlen=16)
        self._pat_samples: deque[tuple[float, float]] = deque(maxlen=24)
        self._physics_active, self._phys_x, self._phys_y, self._vx, self._vy, self._bounced = False, 0.0, 0.0, 0.0, 0.0, False
        self._recoil_active, self._recoil_ts, self._recoil_dur = False, 0.0, 0.15
        self._recoil_dx = self._recoil_tilt = self._rp_dx = self._rp_tilt = 0.0
        self._recoil_sx = self._recoil_scale_y = self._rp_sx = self._rp_sy = 1.0
        self._last_recoil_seq = 0
        self._last_pat_ts, self._pat_active, self._pat_until, self._pat_lean = -100.0, False, 0.0, 0.0
        self._tickle_samples: deque[tuple[float, float]] = deque(maxlen=24)
        self._last_tickle_ts, self._tickle_active, self._tickle_ts, self._tickle_until, self._tickle_tilt = -100.0, False, 0.0, 0.0, 0.0
        self._last_head_tap_ts = -100.0
        self._personality: str = DEFAULT_PERSONALITY
        self._avatar_scale: float = max(0.6, min(1.5, float(prefs.get("avatar_scale", 1.0) or 1.0)))
        self._walk_enabled: bool = bool(prefs.get("walk_enabled", True))
        self._interact_mode: bool = bool(prefs.get("interact_mode", False))
        raw_pref_outfit = str(prefs.get("outfit", "") or "").strip()
        self._available_outfits: list[dict[str, Any]] = discover_outfit_packs(ASSETS_DIR)
        avail_ids = {str(item.get("id", "")) for item in self._available_outfits}
        if raw_pref_outfit and sanitize_outfit_id(raw_pref_outfit) in avail_ids:
            self._outfit = sanitize_outfit_id(raw_pref_outfit)
        elif DEFAULT_OUTFIT in avail_ids and (ASSETS_DIR / "outfits" / DEFAULT_OUTFIT / "outfit.json").is_file():
            self._outfit = DEFAULT_OUTFIT
        else:
            self._outfit = "casual_bust"
        self._outfit_meta: dict[str, Any] | None = _load_outfit_manifest(self._outfit, ASSETS_DIR)
        self._logical_w, self._logical_h = self._compute_outfit_dimensions()
        self._walk_state, self._walk_dir, self._facing_left = "idle", 1, False
        self._walk_speed_dip_s, self._walk_target_x, self._walk_end_ts = 58.0, 0.0, 0.0
        self._walked_x: int | None = None
        self._next_walk_ts = now0 + random.uniform(14.0, 28.0)
        self._walk_frame_idx, self._walk_frame_accum = 0, 0.0
        self._walk_pixmaps: list[QPixmap] = []
        self._bubble_delay_timer = QTimer(self)
        self._bubble_delay_timer.setSingleShot(True)
        self._bubble_delay_timer.timeout.connect(self._on_bubble_delay_ready)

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
        eff_w, eff_h = _COMPACT_HUD_SIZE if self._compact_mode else (self._logical_w, self._logical_h)
        self.setFixedSize(eff_w, eff_h)

        self._current_pixmap = self._load_pose_pixmap(self._pose)
        self._blink_path = self._resolve_blink_path(self._pose)
        self._has_blink_asset = self._blink_path.is_file()
        self._blink_pixmap: QPixmap | None = None
        self._prev_pixmap: QPixmap | None = None
        self._next_pixmap: QPixmap | None = None
        self._anim_progress, self._anim_start_ts, self._anim_duration_s = 1.0, 0.0, 0.22
        iv = max(16, int(round(1000 / max(1, int(transition_fps)))))
        idle_iv = max(16, int(round(1000 / max(1, int(self._idle_fps)))))
        self._tier3_interval_ms, self._tier2_interval_ms = iv, idle_iv
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(iv)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._blink_wait_timer, self._blink_close_timer = QTimer(self), QTimer(self)
        for bt, bfn in (
            (self._blink_wait_timer, self._on_blink_start),
            (self._blink_close_timer, self._on_blink_stage_tick),
        ):
            bt.setSingleShot(True)
            bt.timeout.connect(bfn)
        self._screen_connected: Any = None
        if (app := QGuiApplication.instance()) is not None:
            app.primaryScreenChanged.connect(self._on_primary_screen_changed)
        self._hook_primary_screen(QGuiApplication.primaryScreen())
        self.reanchor()
        self._tray = self._create_tray_icon()
        for sig, slot in (
            (
                self._ws_worker.connected,
                lambda: self._tray.setToolTip("Kiri (Connected)"),
            ),
            (
                self._ws_worker.disconnected,
                self._on_ws_disconnected,
            ),
            (self._ws_worker.sync_received, self._on_sync_msg),
            (
                self._ws_worker.pose_received,
                lambda m: self.set_pose(
                    str(m.get("pose", "")),
                    transition_ms=int(m.get("transition_ms", self._default_transition_ms)),
                ),
            ),
            (
                self._ws_worker.props_received,
                lambda m: self.set_props(m["props"]) if isinstance(m.get("props"), list) else None,
            ),
            (self._ws_worker.visibility_received, self._on_visibility_msg),
            (self._ws_worker.bubble_show_received, self._on_bubble_show_msg),
            (self._ws_worker.bubble_clear_received, lambda _m: self._clear_bubble()),
            (self._ws_worker.outfit_received, self._on_outfit_msg),
            (self._ws_worker.personality_received, self._on_personality_msg),
            (self._ws_worker.v2_msg_received, self._on_v2_msg),
            (self._ws_worker.shutdown_received, self._shutdown_local),
        ):
            sig.connect(slot)

    @property
    def _active_subagents(self) -> int:
        return len(self._active_subagent_ids)

    def _on_ws_disconnected(self) -> None:
        self._active_subagent_ids.clear()
        self._tray.setToolTip("Kiri (Reconnecting...)")
        if self.isVisible():
            self.update()

    def _current_dpr(self) -> float:
        scr = self._target_screen or self.screen() or QGuiApplication.primaryScreen()
        if scr is None:
            return 2.0
        return max(1.0, min(3.5, float(scr.devicePixelRatio())))

    def _compute_outfit_dimensions(self) -> tuple[int, int]:
        if isinstance(self._outfit_meta, dict):
            raw_sz = self._outfit_meta.get("logical_size")
            if isinstance(raw_sz, (list, tuple)) and len(raw_sz) == 2:
                bw = max(48, int(round(float(raw_sz[0]) * self._avatar_scale)))
                bh = max(48, int(round(float(raw_sz[1]) * self._avatar_scale)))
                return bw, bh
            if str(self._outfit_meta.get("framing", "")).strip().lower() == "full_body":
                bw = max(48, int(round(_DEFAULT_FULL_BODY_SIZE[0] * self._avatar_scale)))
                bh = max(48, int(round(_DEFAULT_FULL_BODY_SIZE[1] * self._avatar_scale)))
                return bw, bh
        sz = max(48, int(round(self._logical_size * self._avatar_scale)))
        return sz, sz

    def _apply_outfit_geometry(self) -> None:
        nw, nh = self._compute_outfit_dimensions()
        self._logical_w, self._logical_h = nw, nh
        target_w, target_h = _COMPACT_HUD_SIZE if self._compact_mode else (nw, nh)
        if (self.width(), self.height()) != (target_w, target_h):
            self.setFixedSize(target_w, target_h)
            self.reanchor()

    def _outfit_dir(self, outfit_id: str | None = None) -> Path | None:
        oid = sanitize_outfit_id(self._outfit if outfit_id is None else outfit_id)
        if oid == "casual_bust":
            return None
        cand = ASSETS_DIR / "outfits" / oid
        return cand if (cand / "outfit.json").is_file() else None

    def _resolve_blink_path(self, pose: str) -> Path:
        odir = self._outfit_dir()
        if odir is not None:
            op = odir / f"{pose}_blink.png"
            if op.is_file():
                return op
        return ASSETS_DIR / f"{pose}_blink.png"

    def _scale_pixmap_if_needed(self, pm: QPixmap, *, max_logical: tuple[int, int] | None = None) -> QPixmap:
        dpr = max(2.0, self._current_dpr())
        lw, lh = max_logical if max_logical is not None else (self._logical_w, self._logical_h)
        max_w = max(64, int(round(lw * dpr)))
        max_h = max(64, int(round(lh * dpr)))
        if pm.width() > max_w or pm.height() > max_h:
            pm = pm.scaled(
                max_w,
                max_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            pm.setDevicePixelRatio(dpr)
        else:
            pm.setDevicePixelRatio(max(1.0, pm.width() / max(1.0, float(lw))))
        return pm

    def _load_pose_pixmap(self, pose: str) -> QPixmap:
        cands: list[Path] = []
        if (odir := self._outfit_dir()) is not None:
            cands.extend((odir / f"{pose}.png", odir / "chill.png"))
        cands.extend((ASSETS_DIR / f"{pose}.png", ASSETS_DIR / "chill.png"))
        for p in cands:
            if p.is_file():
                pm = QPixmap(str(p))
                if not pm.isNull():
                    return self._scale_pixmap_if_needed(pm)
        dpr = max(2.0, self._current_dpr())
        pm = QPixmap(int(round(self._logical_w * dpr)), int(round(self._logical_h * dpr)))
        pm.fill(Qt.GlobalColor.transparent)
        pm.setDevicePixelRatio(dpr)
        return pm

    def _load_opt_pixmap(self, path: Path, *, max_logical: tuple[int, int] | None = None) -> QPixmap | None:
        if not path.is_file():
            return None
        pm = QPixmap(str(path))
        if pm.isNull():
            return None
        return self._scale_pixmap_if_needed(pm, max_logical=max_logical)

    def _save_prefs(self) -> None:
        _save_overlay_prefs(
            self._prefs_path,
            {
                "custom_offset": list(self._custom_offset) if self._custom_offset is not None else None,
                "sfx_enabled": bool(self._sfx_enabled),
                "auto_perch": bool(self._auto_perch),
                "outfit": self._outfit,
                "avatar_scale": round(self._avatar_scale, 3),
                "walk_enabled": bool(self._walk_enabled),
                "interact_mode": bool(self._interact_mode),
                "compact_mode": bool(self._compact_mode),
            },
        )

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
        self._walked_x = None
        self._target_screen = None
        self._hook_primary_screen(screen)
        self.reanchor()

    def _screen_available_rect(self) -> tuple[int, int, int, int]:
        if (
            self._target_screen is not None
            and self._auto_perch
            and self._requested_spatial_mode != "free_pinned"
            and self._custom_offset is None
        ):
            scr = self._target_screen
        else:
            scr = self.screen() or QGuiApplication.primaryScreen()
        if scr is None:
            return (0, 0, 1920, 1080)
        a = scr.availableGeometry()
        return (a.x(), a.y(), a.width(), a.height())

    def _emit_spatial_event(self, event_name: str, *, x: int | None = None, y: int | None = None, edge: str = "") -> None:
        fn = getattr(_proto, "msg_avatar_spatial_event", None)
        ax, ay = (self.x() if x is None else int(x)), (self.y() if y is None else int(y))
        self._ws_worker.send(
            fn(event=event_name, x=ax, y=ay, edge=edge)
            if callable(fn)
            else {"type": "avatar_spatial_event", "event": str(event_name), "x": ax, "y": ay, "edge": str(edge), "ts": time.time()}
        )

    def _reposition_attachments(self) -> None:
        avail = self._screen_available_rect()
        g = self.geometry()
        arect = (g.x(), g.y(), g.width(), g.height())
        if self._bubble is not None and self._bubble.isVisible():
            self._bubble.reposition(arect, avail)
        if self._quick_reply is not None and self._quick_reply.isVisible():
            self._quick_reply.reposition(arect, avail)

    def _apply_spatial_placement(self, *, animate: bool = True) -> None:
        if self._dragging or self._physics_active:
            return
        avail = self._screen_available_rect()
        try:
            raw_idle = max(0.0, float(self._idle_seconds_provider()))
            if raw_idle < self._show_idle_base:
                self._show_idle_base = 0.0
            idle_s = raw_idle - self._show_idle_base
        except Exception:
            idle_s = 0.0
        prev_mode = self._spatial_mode
        req = (
            "free_pinned"
            if (self._custom_offset is not None and (self._requested_spatial_mode == "free_pinned" or not self._auto_perch))
            else ("taskbar_dock" if self._compact_mode and self._custom_offset is None else self._requested_spatial_mode)
        )
        eff, tx, ty, tilt = compute_spatial_target(
            req,
            avatar_size=(self.width(), self.height()),
            avail_rect=avail,
            win_rect_dip=self._win_rect_dip,
            is_maximized=self._win_is_maximized,
            is_shell=self._win_is_shell,
            custom_offset=self._custom_offset,
            margin_right=self._margin_right,
            margin_bottom=(12 if self._compact_mode else self._margin_bottom),
            hovered=self._hovered,
            idle_s=idle_s,
            auto_perch=(self._auto_perch and not self._compact_mode),
        )
        if eff == "perched_window" and self._dodge_offset_x:
            tx = max(avail[0], min(tx + self._dodge_offset_x, avail[0] + avail[2] - self.width()))
        self._spatial_mode, self._spatial_tilt_deg = eff, (0.0 if self._compact_mode else tilt)
        if eff != "taskbar_dock" or self._custom_offset is not None:
            self._walked_x = None
        if eff != prev_mode:
            self._stop_walking(schedule_next=True, now=float(self._clock()))
            if self.isVisible() and eff in ("perched_window", "edge_peek", "taskbar_dock"):
                self._emit_spatial_event(
                    {"perched_window": "perched", "edge_peek": "peeking", "taskbar_dock": "docked"}[eff],
                    x=tx,
                    y=ty,
                )
        elif self._walk_state == "walking" and eff == "taskbar_dock":
            return
        elif self._walk_state == "walking" and eff == "perched_window":
            if (bounds := self._walkable_x_bounds()) is not None and bounds[0] <= self.x() <= bounds[1] and abs(self.y() - ty) <= 6:
                if self.y() != ty:
                    self.move(self.x(), ty)
                    self._reposition_attachments()
                return
        cx, cy = self.x(), self.y()
        if cx == tx and cy == ty:
            self._reposition_attachments()
            return
        if animate and self.isVisible() and (abs(tx - cx) > 2 or abs(ty - cy) > 2):
            self._se_on, self._se_s, self._se_t, self._se_ts = True, (cx, cy), (tx, ty), float(self._clock())
            self._update_scheduler(now=self._se_ts)
        else:
            self._se_on = False
            self.move(tx, ty)
            self._reposition_attachments()
            if self.isVisible():
                self.update()

    def set_spatial_mode(self, mode: str, *, reason: str = "user") -> None:
        del reason
        clean = str(mode or "").strip().lower()
        if clean in (*VALID_SPATIAL_MODES, "auto"):
            self._requested_spatial_mode = clean
            if clean != "free_pinned":
                self._dodge_offset_x = 0
            self._apply_spatial_placement(animate=self.isVisible())

    def reanchor(self, _rect: QRect | None = None) -> None:
        scr = (
            self._target_screen
            if (self._target_screen is not None and self._auto_perch and self._custom_offset is None)
            else (self.screen() or QGuiApplication.primaryScreen())
        )
        if scr is None:
            return
        a = scr.availableGeometry()
        if (
            self._win_rect_dip is not None
            and self._auto_perch
            and not self._compact_mode
            and self._requested_spatial_mode != "free_pinned"
            and self._spatial_mode != "free_pinned"
        ):
            self._apply_spatial_placement(animate=False)
            return
        eff_mb = 12 if self._compact_mode else self._margin_bottom
        if self._custom_offset is not None:
            x = max(a.left(), min(a.x() + self._custom_offset[0], max(a.left(), a.right() - self.width() + 1)))
            y = max(a.top(), min(a.y() + self._custom_offset[1], max(a.top(), a.bottom() - self.height() + 1)))
        elif self._walked_x is not None and self._spatial_mode == "taskbar_dock" and not self._compact_mode:
            x = max(a.left(), min(self._walked_x, max(a.left(), a.right() - self.width() + 1)))
            y = a.bottom() - self.height() + 1 - eff_mb
        else:
            x = a.right() - self.width() + 1 - self._margin_right
            y = a.bottom() - self.height() + 1 - eff_mb
        self.move(x, y)
        self._reposition_attachments()

    def reset_position(self) -> None:
        self._custom_offset, self._requested_spatial_mode, self._spatial_mode = None, "auto", "taskbar_dock"
        self._walked_x = None
        self._dodge_offset_x, self._physics_active, self._se_on = 0, False, False
        self._save_prefs()
        self.reanchor()

    def _register_hotkey(self) -> None:
        if sys.platform != "win32" or _user32 is None or not (hwnd := int(self.winId())):
            return
        h = ctypes.c_void_p(hwnd)

        # 1. Primary Spotlight Hotkey (Alt+Space or user-configured, falling back to Ctrl+Shift+Space if taken)
        if not self._hotkey_registered:
            primary_candidates = [self._quick_reply_hotkey, "alt+space", "ctrl+shift+space"]
            for spec in primary_candidates:
                parsed = parse_win32_hotkey(spec)
                if parsed is not None and _user32.RegisterHotKey(h, self._hotkey_id, parsed[0], parsed[1]):
                    self._hotkey_registered = True
                    break

        # 2. Secondary Spotlight Chord (Ctrl+Shift+Space alongside Alt+Space / Ctrl+Alt+Space)
        if not self._hotkey_alt_registered:
            alt_spec = "ctrl+shift+space" if self._quick_reply_hotkey.strip().lower() != "ctrl+shift+space" else "ctrl+alt+space"
            parsed_alt = parse_win32_hotkey(alt_spec)
            if parsed_alt is not None and _user32.RegisterHotKey(h, self._hotkey_alt_id, parsed_alt[0], parsed_alt[1]):
                self._hotkey_alt_registered = True

        # 3. Workbench Hotkey (Ctrl+Alt+C)
        if not self._chat_hotkey_registered and (parsed_wb := parse_win32_hotkey(self._chat_window_hotkey)) is not None:
            if _user32.RegisterHotKey(h, self._chat_hotkey_id, parsed_wb[0], parsed_wb[1]):
                self._chat_hotkey_registered = True

        # 4. Compact Dynamic-Island HUD Hotkey (Ctrl+Alt+M)
        if not self._compact_hotkey_registered and (parsed_cm := parse_win32_hotkey(self._compact_hotkey)) is not None:
            if _user32.RegisterHotKey(h, self._compact_hotkey_id, parsed_cm[0], parsed_cm[1]):
                self._compact_hotkey_registered = True

    def _unregister_hotkey(self) -> None:
        if sys.platform != "win32" or _user32 is None:
            return
        hwnd = int(self.winId())
        for flag_attr, hid in (
            ("_hotkey_registered", self._hotkey_id),
            ("_hotkey_alt_registered", self._hotkey_alt_id),
            ("_chat_hotkey_registered", self._chat_hotkey_id),
            ("_compact_hotkey_registered", self._compact_hotkey_id),
        ):
            if getattr(self, flag_attr) and hwnd:
                _user32.UnregisterHotKey(ctypes.c_void_p(hwnd), hid)
            setattr(self, flag_attr, False)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        now = float(self._clock())
        self._last_cursor_move_ts = self._last_tick_ts = now
        try:
            self._show_idle_base = max(0.0, float(self._idle_seconds_provider()))
        except Exception:
            self._show_idle_base = 0.0
        _apply_overlay_ex_styles(int(self.winId()), click_through_full=(self._click_through_mode == "full"))
        self._register_hotkey()
        if self._blink_pixmap is None and self._has_blink_asset:
            self._blink_pixmap = self._load_opt_pixmap(self._blink_path)
        self._schedule_next_blink()
        self._update_scheduler(now=now)

    def closeEvent(self, event: Any) -> None:
        if not self._quitting:
            self._quitting = True
            try:
                self._ws_worker.send(msg_quit_app())
            except Exception:
                pass
            try:
                self._terminate_chat_window(quit_warm_host=True)
            except Exception:
                pass
            try:
                self._ws_worker.stop(timeout=0.5)
            except Exception:
                pass
            try:
                self._tray.hide()
            except Exception:
                pass
        self._anim_timer.stop()
        self._anim_fps = 0
        if self._dodge_restore_timer is not None:
            self._dodge_restore_timer.stop()
        self._pause_blinking()
        self._unregister_hotkey()
        super().closeEvent(event)

    def enterEvent(self, event: Any) -> None:
        self._hovered, now = True, float(self._clock())
        self._last_cursor_move_ts = now
        if self._spatial_mode == "edge_peek" and not self._compact_mode:
            self._apply_spatial_placement(animate=True)
        self._schedule_next_blink()
        self._update_scheduler(now=now)
        if self.isVisible():
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hovered = self._prox = False
        self._hover_compact_snip = self._hover_compact_voice = False
        self.unsetCursor()
        self._c_lean, self._c_iris = 0.0, (0.0, 0.0)
        if self._spatial_mode == "edge_peek" and not self._compact_mode:
            self._apply_spatial_placement(animate=True)
        self._update_scheduler(now=float(self._clock()))
        if self.isVisible():
            self.update()
        super().leaveEvent(event)

    def nativeEvent(self, eventType: Any, message: Any) -> tuple[bool, int]:
        if sys.platform == "win32" and eventType == b"windows_generic_MSG" and message is not None:
            try:
                win_msg = wt.MSG.from_address(int(message))
                if win_msg.message == _WM_HOTKEY:
                    wp = int(win_msg.wParam)
                    # Decoupled from _manual_hidden: Spotlight ALWAYS works even when sprite is hidden!
                    if wp in (self._hotkey_id, self._hotkey_alt_id) and not (self._fullscreen_hidden and self._dnd_mode):
                        self.toggle_quick_reply()
                        return True, 0
                    if wp == self._chat_hotkey_id and not self._fullscreen_hidden:
                        self.open_workbench("chat")
                        return True, 0
                    if wp == self._compact_hotkey_id:
                        if self._manual_hidden:
                            self._on_toggle_manual_hide()
                        self.toggle_compact_mode()
                        return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def set_click_through_mode(self, mode: str) -> None:
        self._click_through_mode = "full" if mode == "full" else "alpha"
        _apply_overlay_ex_styles(int(self.winId()), click_through_full=(self._click_through_mode == "full"))
        if self._bubble is not None:
            self._bubble.set_click_through(self._click_through_mode == "full")

    def _can_blink(self) -> bool:
        return (
            self._blink_enabled
            and not self._compact_mode
            and not self._fullscreen_hidden
            and not self._manual_hidden
            and not self._dragging
            and self.isVisible()
            and (self._blink_pixmap is not None or self._has_blink_asset)
        )

    def _pause_blinking(self) -> None:
        self._blink_wait_timer.stop()
        self._blink_close_timer.stop()
        was = self._is_blinking or self._blink_stage != "open"
        self._is_blinking, self._blink_stage = False, "open"
        if was and self.isVisible():
            self.update()

    def _schedule_next_blink(self) -> None:
        self._blink_wait_timer.stop()
        if self._can_blink():
            self._blink_wait_timer.start(random.randint(self._blink_min_ms, self._blink_max_ms))

    def _on_blink_start(self) -> None:
        if not self._can_blink():
            self._is_blinking, self._blink_stage = False, "open"
            return
        if self._blink_pixmap is None and self._has_blink_asset:
            self._blink_pixmap = self._load_opt_pixmap(self._blink_path)
            if self._blink_pixmap is None:
                self._has_blink_asset = False
                self._is_blinking, self._blink_stage = False, "open"
                return
        self._is_blinking, self._blink_stage = True, "closing"
        self.update()
        self._blink_close_timer.start(33)

    def _on_blink_stage_tick(self) -> None:
        if self._fullscreen_hidden or self._manual_hidden or self._dragging or self._compact_mode or not self.isVisible():
            self._on_blink_end()
        elif self._blink_stage == "closing":
            self._blink_stage = "closed"
            self.update()
            self._blink_close_timer.start(max(40, self._blink_duration_ms - 35))
        elif self._blink_stage == "closed":
            self._blink_stage = "opening"
            self.update()
            self._blink_close_timer.start(33)
        else:
            self._on_blink_end()

    def _on_blink_end(self) -> None:
        self._blink_close_timer.stop()
        self._is_blinking, self._blink_stage = False, "open"
        if self.isVisible():
            self.update()
        self._schedule_next_blink()

    def set_pose(self, pose: str, transition_ms: int | None = None) -> None:
        if not is_valid_pose(pose):
            return
        if pose == self._pose and self._next_pixmap is None:
            return
        self._pose = pose
        self._pause_blinking()
        target_pm = self._load_pose_pixmap(pose)
        self._blink_path = self._resolve_blink_path(pose)
        self._blink_pixmap = self._load_opt_pixmap(self._blink_path)
        self._has_blink_asset = self._blink_pixmap is not None
        self._ml_cache = (
            _load_manifest_pose_layers(self._manifest_path, pose, dpr=self._current_dpr())
            if self._has_manifest_file
            else None
        )
        self._tp_key = None
        dur_ms = self._default_transition_ms if transition_ms is None else max(0, int(transition_ms))
        if dur_ms <= 0 or not self.isVisible() or self._compact_mode:
            self._prev_pixmap = self._next_pixmap = None
            self._anim_progress, self._current_pixmap = 1.0, target_pm
            if self.isVisible():
                self.update()
            self._schedule_next_blink()
            self._update_scheduler(now=float(self._clock()))
            return
        self._prev_pixmap, self._next_pixmap, self._anim_progress = self._current_pixmap, target_pm, 0.0
        self._anim_start_ts, self._anim_duration_s = float(self._clock()), dur_ms / 1000.0
        self._schedule_next_blink()
        self._update_scheduler(now=self._anim_start_ts)

    def set_outfit(self, outfit_id: str) -> None:
        clean = sanitize_outfit_id(outfit_id)
        avail_ids = {str(item.get("id", "")) for item in discover_outfit_packs(ASSETS_DIR)}
        if clean not in avail_ids and clean != "casual_bust":
            return
        if clean == self._outfit and self._outfit_meta == _load_outfit_manifest(clean, ASSETS_DIR):
            return
        self._stop_walking(schedule_next=True, now=float(self._clock()))
        self._outfit = clean
        self._outfit_meta = _load_outfit_manifest(clean, ASSETS_DIR)
        self._apply_outfit_geometry()
        self._save_prefs()
        self.reload_sprites()

    def set_personality(self, personality_id: str) -> None:
        clean = str(personality_id or "").strip().lower()
        if is_valid_personality(clean) or clean:
            self._personality = clean

    def set_avatar_scale(self, scale: float) -> None:
        clamped = max(0.6, min(1.5, float(scale)))
        if abs(clamped - self._avatar_scale) < 0.01:
            return
        self._avatar_scale = clamped
        self._apply_outfit_geometry()
        self._save_prefs()
        self.reload_sprites()

    def set_props(self, props: Iterable[str]) -> None:
        norm = normalize_props(props)
        if norm == self._active_props:
            return
        self._active_props = norm
        for k in [x for x in self._prop_pixmaps if x not in norm]:
            del self._prop_pixmaps[k]
        prop_sq = min(self._logical_w, self._logical_h)
        for p in norm:
            if p not in self._prop_pixmaps and (
                pm := self._load_opt_pixmap(ASSETS_DIR / "props" / f"{p}.png", max_logical=(prop_sq, prop_sq))
            ) is not None:
                self._prop_pixmaps[p] = pm
        if self.isVisible():
            self.update()

    def reload_sprites(self) -> None:
        QPixmapCache.clear()
        self._anim_timer.stop()
        self._anim_fps = 0
        self._pause_blinking()
        self._walk_pixmaps.clear()
        self._available_outfits = discover_outfit_packs(ASSETS_DIR)
        self._outfit_meta = _load_outfit_manifest(self._outfit, ASSETS_DIR)
        self._apply_outfit_geometry()
        self._prev_pixmap = self._next_pixmap = self._tp_pm = self._tp_key = None
        self._anim_progress = 1.0
        self._current_pixmap = self._load_pose_pixmap(self._pose)
        self._blink_path = self._resolve_blink_path(self._pose)
        self._blink_pixmap = self._load_opt_pixmap(self._blink_path)
        self._has_blink_asset = self._blink_pixmap is not None
        self._has_manifest_file = self._manifest_path.is_file()
        self._ml_cache = (
            _load_manifest_pose_layers(self._manifest_path, self._pose, dpr=self._current_dpr())
            if self._has_manifest_file
            else None
        )
        self._prop_pixmaps.clear()
        prop_sq = min(self._logical_w, self._logical_h)
        for p in self._active_props:
            if (pm := self._load_opt_pixmap(ASSETS_DIR / "props" / f"{p}.png", max_logical=(prop_sq, prop_sq))) is not None:
                self._prop_pixmaps[p] = pm
        self._tray.setIcon(self._build_tray_icon())
        if self.isVisible():
            self.update()
        self._schedule_next_blink()
        self._update_scheduler(now=float(self._clock()))

    def _trigger_recoil(
        self,
        *,
        dx: float = 0.0,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
        tilt_deg: float = 0.0,
        duration_s: float = 0.16,
    ) -> None:
        if self._compact_mode:
            return
        now = float(self._clock())
        self._recoil_active, self._recoil_ts, self._recoil_dur = True, now, max(0.05, float(duration_s))
        self._rp_dx = self._recoil_dx = float(dx)
        self._rp_sx = self._recoil_sx = float(scale_x)
        self._rp_sy = self._recoil_scale_y = float(scale_y)
        self._rp_tilt = self._recoil_tilt = float(tilt_deg)
        self._update_scheduler(now=now)

    def _load_walk_pixmaps(self) -> bool:
        if self._walk_pixmaps:
            return True
        odir = self._outfit_dir()
        if odir is None:
            return False
        names = ("walk_0.png", "walk_1.png", "walk_2.png", "walk_3.png")
        if isinstance(self._outfit_meta, dict) and isinstance(self._outfit_meta.get("walk_frames"), list):
            names = tuple(str(x) for x in self._outfit_meta["walk_frames"] if str(x).strip()) or names
        frames: list[QPixmap] = []
        for fname in names:
            pm = self._load_opt_pixmap(odir / fname)
            if pm is not None:
                frames.append(pm)
        if len(frames) >= 2:
            self._walk_pixmaps = frames
            return True
        self._walk_pixmaps.clear()
        return False

    def _walkable_x_bounds(self) -> tuple[int, int] | None:
        if self._compact_mode:
            return None
        avail = self._screen_available_rect()
        vx, _vy, vw, _vh = avail
        aw = self.width()
        if (
            self._spatial_mode == "perched_window"
            and self._win_rect_dip is not None
            and not self._win_is_maximized
            and not self._win_is_shell
        ):
            wx, _wy, ww, _wh = self._win_rect_dip
            min_x = int(round(max(float(vx), wx + 8.0)))
            max_x = int(round(min(float(vx + vw - aw), wx + ww - _CAPTION_EXCLUSION_DIP - aw)))
            if max_x - min_x >= 48:
                return min_x, max_x
            return None
        if self._spatial_mode == "taskbar_dock":
            min_x = vx + 8
            max_x = max(min_x, vx + vw - aw - self._margin_right)
            if max_x - min_x >= 48:
                return min_x, max_x
        return None

    def _can_walk(self, *, now: float, idle_s: float, stat_s: float) -> bool:
        del now
        if not self._walk_enabled or self._compact_mode or self._dragging or self._physics_active or self._hovered or self._se_on:
            return False
        if self._fullscreen_hidden or self._manual_hidden or not self.isVisible():
            return False
        if self._pat_active or self._tickle_active or self._recoil_active:
            return False
        if self._bubble is not None and self._bubble.isVisible():
            return False
        if self._quick_reply is not None and self._quick_reply.isVisible():
            return False
        if idle_s >= _DESKTOP_IDLE_STOP_S or stat_s > _CURSOR_STATIONARY_IDLE_S:
            return False
        return self._walkable_x_bounds() is not None

    def _start_walk_burst(self, *, now: float | None = None) -> bool:
        cur = float(self._clock()) if now is None else float(now)
        bounds = self._walkable_x_bounds()
        if bounds is None or not self._load_walk_pixmaps():
            self._next_walk_ts = cur + random.uniform(12.0, 24.0)
            return False
        min_x, max_x = bounds
        cur_x = self.x()
        span_left = cur_x - min_x
        span_right = max_x - cur_x
        if max(span_left, span_right) < 32:
            self._next_walk_ts = cur + random.uniform(12.0, 24.0)
            return False
        if span_left >= 60 and span_right >= 60:
            self._walk_dir = random.choice((-1, 1))
        else:
            self._walk_dir = 1 if span_right >= span_left else -1
        dist = random.uniform(60.0, min(260.0, float(span_right if self._walk_dir > 0 else span_left)))
        self._walk_target_x = float(max(min_x, min(max_x, int(round(cur_x + self._walk_dir * dist)))))
        self._facing_left = self._walk_dir < 0
        self._walk_frame_idx = 0
        self._walk_frame_accum = 0.0
        self._walk_end_ts = cur + random.uniform(2.2, 5.2)
        self._walk_state = "walking"
        self._pause_blinking()
        self._update_scheduler(now=cur)
        return True

    def _stop_walking(self, *, schedule_next: bool = True, now: float | None = None) -> None:
        was_walking = self._walk_state == "walking"
        self._walk_state = "idle"
        self._walk_frame_idx = 0
        self._walk_frame_accum = 0.0
        self._walk_pixmaps.clear()
        cur = float(self._clock()) if now is None else float(now)
        if schedule_next:
            self._next_walk_ts = cur + random.uniform(12.0, 26.0)
        if was_walking and self.isVisible():
            self._schedule_next_blink()
            self.update()

    def evaluate_scheduler_tier(self, *, now: float | None = None) -> int:
        cur = float(self._clock()) if now is None else float(now)
        if self._fullscreen_hidden or self._manual_hidden or not self.isVisible():
            self._effective_cadence_bpm = 0
            return 0
        if self._voice_state in ("listening", "speaking"):
            return self._transition_fps
        cross = self._prev_pixmap is not None and self._next_pixmap is not None and self._anim_progress < 1.0
        try:
            raw_idle = max(0.0, float(self._idle_seconds_provider()))
            if raw_idle < self._show_idle_base:
                self._show_idle_base = 0.0
            idle_s = raw_idle - self._show_idle_base
        except Exception:
            idle_s = 0.0
        stat_s = max(0.0, cur - self._last_cursor_move_ts)
        if idle_s >= _DESKTOP_IDLE_STOP_S or stat_s > _CURSOR_STATIONARY_IDLE_S:
            self._effective_cadence_bpm = 0
            return 0
        if (
            self._dragging
            or self._physics_active
            or self._recoil_active
            or cross
            or self._se_on
            or self._pat_active
            or self._tickle_active
            or self._walk_state == "walking"
            or (self._prox and stat_s <= 1.2)
        ):
            self._effective_cadence_bpm = self._cadence_bpm
            return self._transition_fps
        self._effective_cadence_bpm = self._cadence_bpm
        return self._idle_fps

    def _update_scheduler(self, *, now: float | None = None) -> int:
        cur = float(self._clock()) if now is None else float(now)
        fps = self.evaluate_scheduler_tier(now=cur)
        prev, self._anim_fps = self._anim_fps, fps
        if fps == 0:
            if self._anim_timer.isActive():
                self._anim_timer.stop()
            self._stop_walking(schedule_next=False, now=cur)
            self._breath_phase = self._cadence_phase = self._c_lean = self._tickle_tilt = 0.0
            self._tickle_active = False
            self._c_iris = (0.0, 0.0)
            self._pause_blinking()
            self._blink_pixmap = self._tp_pm = self._tp_key = None
            if prev != 0 and self.isVisible():
                self.update()
            return 0
        iv = self._tier3_interval_ms if fps >= self._transition_fps else self._tier2_interval_ms
        if self._anim_timer.interval() != iv:
            self._anim_timer.setInterval(iv)
        if not self._anim_timer.isActive():
            self._last_tick_ts = cur
            self._anim_timer.start()
        if not self._blink_wait_timer.isActive() and not self._is_blinking and self._walk_state != "walking":
            self._schedule_next_blink()
        return fps

    def _step_gravity(self, dt: float) -> None:
        if not self._physics_active:
            return
        avail = self._screen_available_rect()
        vx0, vy0, vw, vh = avail
        aw, ah = self.width(), self.height()
        eff_mb = 12 if self._compact_mode else self._margin_bottom
        max_x, floor_y = float(max(vx0, vx0 + vw - aw)), float(max(vy0, vy0 + vh - ah - eff_mb))
        if (
            self._auto_perch
            and not self._compact_mode
            and self._win_rect_dip is not None
            and not self._win_is_maximized
            and not self._win_is_shell
        ):
            wx, wy, ww, _ = self._win_rect_dip
            if (
                ww >= 240.0
                and (wy - vy0) >= 96.0
                and (wx <= self._phys_x + aw * 0.5 <= wx + ww - _CAPTION_EXCLUSION_DIP)
                and self._phys_y <= (wy - ah + 14.0)
            ):
                floor_y = min(floor_y, wy - ah + 2.0)
        self._vx *= 0.94 ** max(0.2, dt / 0.033)
        self._vy += _GRAVITY_DIP_S2 * dt
        nx, ny = self._phys_x + self._vx * dt, self._phys_y + self._vy * dt
        if nx < vx0 or nx > max_x:
            nx = float(vx0) if nx < vx0 else max_x
            self._vx = (abs(self._vx) if nx == float(vx0) else -abs(self._vx)) * 0.4
        imp = self._vy
        if ny >= floor_y:
            ny = floor_y
            if not self._bounced and abs(imp) > 160.0:
                self._vy, self._bounced, self._phys_x, self._phys_y = -0.25 * imp, True, nx, ny
                self.move(int(round(nx)), int(round(ny)))
                self._trigger_recoil(scale_x=1.14, scale_y=0.86, duration_s=0.18)
                play_micro_sfx("drop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
                self._reposition_attachments()
                return
            self._phys_x, self._phys_y, self._vx, self._vy, self._physics_active = nx, ny, 0.0, 0.0, False
            ix, iy = int(round(nx)), int(round(ny))
            self.move(ix, iy)
            if imp > 80.0:
                self._trigger_recoil(scale_x=1.14, scale_y=0.86, duration_s=0.18)
                play_micro_sfx("drop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
            ox, oy = ix - vx0, iy - vy0
            self._custom_offset, self._requested_spatial_mode, self._spatial_mode = (ox, oy), "free_pinned", "free_pinned"
            self._save_prefs()
            edge = classify_edge(ix, iy, aw, ah, avail)
            self._emit_spatial_event("dropped", x=ix, y=iy, edge=edge)
            self._ws_worker.send(msg_avatar_moved(x=ix, y=iy, edge=edge, offset_x=ox, offset_y=oy))
            self._reposition_attachments()
            self._schedule_next_blink()
            return
        self._phys_x, self._phys_y = nx, ny
        self.move(int(round(nx)), int(round(ny)))
        self._reposition_attachments()

    def drop_with_gravity(self, vx: float = 0.0, vy: float = 0.0) -> None:
        self._phys_x, self._phys_y = float(self.x()), float(self.y())
        self._vx, self._vy = max(-900.0, min(900.0, float(vx))), max(-900.0, min(900.0, float(vy)))
        self._bounced, self._physics_active, self._se_on = False, True, False
        self._update_scheduler(now=float(self._clock()))

    def _on_anim_tick(self) -> None:
        now = float(self._clock())
        dt = max(0.001, min(0.15, now - self._last_tick_ts))
        self._last_tick_ts = now
        try:
            pos = self._cursor_pos_provider()
            cpos = (int(pos[0]), int(pos[1]))
        except Exception:
            cpos = None
        if cpos is not None:
            if self._lp_pos is None:
                self._lp_pos = cpos
            elif cpos != self._lp_pos:
                self._lp_pos, self._last_cursor_move_ts = cpos, now
                self.evaluate_cursor_proximity(float(cpos[0]), float(cpos[1]), now=now)
        if self._prev_pixmap is not None and self._next_pixmap is not None and self._anim_progress < 1.0:
            raw_t = min(1.0, (now - self._anim_start_ts) / max(0.001, self._anim_duration_s))
            if raw_t >= 1.0:
                self._current_pixmap, self._prev_pixmap, self._next_pixmap, self._anim_progress = self._next_pixmap, None, None, 1.0
            else:
                self._anim_progress = 1.0 - (1.0 - raw_t) ** 3
        if self._physics_active:
            self._step_gravity(dt)
        if self._se_on:
            t_e = min(1.0, (now - self._se_ts) / self._se_d)
            e = 1.0 - (1.0 - t_e) ** 3
            self.move(
                int(round(self._se_s[0] + (self._se_t[0] - self._se_s[0]) * e)),
                int(round(self._se_s[1] + (self._se_t[1] - self._se_s[1]) * e)),
            )
            self._reposition_attachments()
            if t_e >= 1.0:
                self._se_on = False
        if self._recoil_active:
            t_r = min(1.0, (now - self._recoil_ts) / self._recoil_dur)
            if t_r >= 1.0:
                self._recoil_active, self._recoil_dx, self._recoil_sx, self._recoil_scale_y, self._recoil_tilt = False, 0.0, 1.0, 1.0, 0.0
            else:
                d = (1.0 - t_r) ** 2 * math.cos(t_r * math.pi * 0.75)
                self._recoil_dx = self._rp_dx * d
                self._recoil_sx = 1.0 + (self._rp_sx - 1.0) * d
                self._recoil_scale_y = 1.0 + (self._rp_sy - 1.0) * d
                self._recoil_tilt = self._rp_tilt * d
        if self._pat_active and now >= self._pat_until:
            self._pat_active, self._pat_lean = False, 0.0
        if self._tickle_active:
            if now >= self._tickle_until:
                self._tickle_active, self._tickle_tilt = False, 0.0
            else:
                self._tickle_tilt = 5.5 * math.sin((now - self._tickle_ts) * 32.0)
        if self._walk_state == "walking":
            bounds = self._walkable_x_bounds()
            if bounds is None or self._dragging or self._physics_active or self._hovered or self._fullscreen_hidden or self._manual_hidden:
                prev_perch = self._spatial_mode == "perched_window"
                self._stop_walking(schedule_next=True, now=now)
                if prev_perch and self._win_is_maximized is False and self._win_is_shell is False and self._win_rect_dip is None:
                    self.drop_with_gravity()
            else:
                min_x, max_x = bounds
                nx = float(self.x()) + float(self._walk_dir) * self._walk_speed_dip_s * dt
                hit_end = False
                if self._walk_dir > 0 and nx >= min(float(max_x), self._walk_target_x):
                    nx = min(float(max_x), self._walk_target_x)
                    hit_end = True
                elif self._walk_dir < 0 and nx <= max(float(min_x), self._walk_target_x):
                    nx = max(float(min_x), self._walk_target_x)
                    hit_end = True
                ix_walk = int(round(nx))
                self.move(ix_walk, self.y())
                if self._spatial_mode == "taskbar_dock" and self._custom_offset is None:
                    self._walked_x = ix_walk
                self._walk_frame_accum += dt
                if self._walk_frame_accum >= 0.125 and self._walk_pixmaps:
                    steps = int(self._walk_frame_accum / 0.125)
                    self._walk_frame_accum -= steps * 0.125
                    self._walk_frame_idx = (self._walk_frame_idx + steps) % len(self._walk_pixmaps)
                self._reposition_attachments()
                if hit_end or now >= self._walk_end_ts:
                    self._stop_walking(schedule_next=True, now=now)
        elif self._walk_enabled and not self._compact_mode and now >= self._next_walk_ts:
            try:
                raw_idle = max(0.0, float(self._idle_seconds_provider()))
                if raw_idle < self._show_idle_base:
                    self._show_idle_base = 0.0
                idle_s = raw_idle - self._show_idle_base
            except Exception:
                idle_s = 0.0
            stat_s = max(0.0, now - self._last_cursor_move_ts)
            if self._can_walk(now=now, idle_s=idle_s, stat_s=stat_s):
                self._start_walk_burst(now=now)
        self._breath_phase = (self._breath_phase + 2.0 * math.pi * dt / max(2.0, float(self._breath_period_ms) / 1000.0)) % (2.0 * math.pi)
        self._cadence_phase = (
            (self._cadence_phase + 2.0 * math.pi * (self._effective_cadence_bpm / 60.0) * dt) % (2.0 * math.pi)
            if self._effective_cadence_bpm > 0
            else 0.0
        )
        if self._update_scheduler(now=now) > 0 and self.isVisible():
            self.update()

    def _get_tinted_pixmap(self, base_pm: QPixmap, *, is_blink: bool, walk_idx: int = -1) -> QPixmap:
        alpha = max(0.0, min(0.45, float(self._tint_alpha)))
        if alpha <= 0.005 or not self._tint_hex:
            self._tp_pm = self._tp_key = None
            self._tp_alpha = 0.0
            return base_pm
        key = (self._pose, self._outfit, bool(is_blink), int(walk_idx), self._tint_hex, self._lamp_mode)
        if self._tp_pm is not None and self._tp_key == key and abs(alpha - self._tp_alpha) <= 0.02:
            return self._tp_pm
        tc = QColor(self._tint_hex)
        if not tc.isValid():
            return base_pm
        w, h = max(1, base_pm.width()), max(1, base_pm.height())
        img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.drawPixmap(0, 0, w, h, base_pm)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
        tc.setAlphaF(alpha)
        p.fillRect(0, 0, w, h, tc)
        if self._lamp_mode in ("warm_amber", "warm_room"):
            rim = QRadialGradient(0.0, 0.0, float(max(w, h)) * 0.75)
            rim.setColorAt(0.0, QColor(255, 198, 120, int(round(alpha * 255 * 0.65))))
            rim.setColorAt(1.0, QColor(255, 198, 120, 0))
            p.fillRect(0, 0, w, h, rim)
        p.end()
        cached = QPixmap.fromImage(img)
        cached.setDevicePixelRatio(base_pm.devicePixelRatio())
        self._tp_pm, self._tp_key, self._tp_alpha = cached, key, alpha
        return cached

    def _compact_snip_rect(self) -> QRect:
        return QRect(self.width() - 62, (self.height() - 26) // 2, 26, 26)

    def _compact_voice_rect(self) -> QRect:
        return QRect(self.width() - 32, (self.height() - 26) // 2, 26, 26)

    def _paint_compact_hud(self, painter: QPainter, w: float, h: float) -> None:
        """Render the 164x42 Dynamic-Island Obsidian-Glass HUD pill."""
        mr, mg, mb = _MOOD_BORDER_COLORS.get(self._pose, (124, 108, 255))
        pill_rc = QRectF(1.0, 1.0, w - 2.0, h - 2.0)

        # Glass body + mood specular rim
        painter.setBrush(QColor(11, 14, 23, 244))
        border_col = (
            QColor(52, 211, 153, 225)
            if self._voice_state == "listening"
            else (QColor(139, 124, 255, 225) if self._voice_state == "speaking" else QColor(mr, mg, mb, 190))
        )
        painter.setPen(QPen(border_col, 1.3))
        painter.drawRoundedRect(pill_rc, 20.0, 20.0)

        cy = h * 0.5
        if self._voice_state in ("listening", "speaking"):
            # Live 4-bar audio-reactive waveform driven by self._voice_level
            wf_col = QColor("#34D399") if self._voice_state == "listening" else QColor("#A78BFA")
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(wf_col)
            lvl = max(0.20, self._voice_level)
            for idx, (ox, wt_m) in enumerate(((-5.0, 0.6), (-1.7, 1.0), (1.7, 0.85), (5.0, 0.55))):
                wave = 0.65 + 0.35 * math.sin(self._breath_phase * 5.0 + idx * 1.2)
                bh = max(4.0, min(18.0, 18.0 * lvl * wt_m * wave))
                painter.drawRoundedRect(QRectF(19.0 + ox, cy - bh * 0.5, 2.2, bh), 1.1, 1.1)
        else:
            # Breathing mood indicator dot
            pulse = 0.5 + 0.5 * math.sin(self._breath_phase)
            halo_r = 6.2 + 1.8 * pulse
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(mr, mg, mb, int(55 + 45 * pulse)))
            painter.drawEllipse(QPointF(19.0, cy), halo_r, halo_r)
            painter.setBrush(QColor(mr, mg, mb, 255))
            painter.drawEllipse(QPointF(19.0, cy), 4.2, 4.2)

        # Center status ticker
        sub_cnt = len(self._active_subagent_ids)
        if self._hovered:
            status_txt = "Ask Kiri"
        elif self._voice_state == "listening":
            status_txt = "Listening..."
        elif self._voice_state == "speaking":
            status_txt = "Speaking..."
        elif sub_cnt > 0:
            status_txt = f"{sub_cnt} agent{'s' if sub_cnt > 1 else ''} active"
        elif self._active_contract_goal:
            status_txt = self._active_contract_goal[:14]
        elif self._activity_label and self._activity_label.lower() != "idle":
            status_txt = self._activity_label[:14]
        elif self._dnd_mode:
            status_txt = "Kiri · DND"
        else:
            status_txt = "Kiri · Ready"

        font = QFont("Segoe UI Variable Text", -1)
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor("#EEF2FF"))
        txt_right = (w - 66.0) if self._hovered else (w - 14.0)
        painter.drawText(
            QRectF(33.0, 0.0, max(40.0, txt_right - 33.0), h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            status_txt,
        )

        # Hover quick-trigger pills: [Snip] and [Voice]
        if self._hovered:
            for rc_btn, hovered_btn, icon_kind in (
                (self._compact_snip_rect(), self._hover_compact_snip, "snip"),
                (self._compact_voice_rect(), self._hover_compact_voice, "voice"),
            ):
                painter.setBrush(QColor(124, 108, 255, 85) if hovered_btn else QColor(28, 35, 52, 220))
                painter.setPen(QPen(QColor("#8B7CFF") if hovered_btn else QColor(148, 163, 184, 65), 1.0))
                painter.drawRoundedRect(QRectF(rc_btn), 7.0, 7.0)
                ip = QPen(QColor("#FFFFFF") if hovered_btn else QColor("#CBD5E1"), 1.4)
                ip.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(ip)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                bcx, bcy = rc_btn.center().x() + 0.5, rc_btn.center().y() + 0.5
                if icon_kind == "snip":
                    for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
                        x0, y0 = bcx + dx * 5.2, bcy + dy * 5.2
                        painter.drawLine(QPointF(x0, y0), QPointF(x0 - dx * 3.2, y0))
                        painter.drawLine(QPointF(x0, y0), QPointF(x0, y0 - dy * 3.2))
                else:
                    painter.drawRoundedRect(QRectF(bcx - 2.0, bcy - 5.5, 4.0, 6.8), 2.0, 2.0)
                    painter.drawLine(QPointF(bcx, bcy + 2.5), QPointF(bcx, bcy + 5.5))
                    painter.drawLine(QPointF(bcx - 2.5, bcy + 5.5), QPointF(bcx + 2.5, bcy + 5.5))
        elif sub_cnt > 0:
            brc = QRect(int(w) - 26, int((h - 18) * 0.5), 18, 18)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#7C6CFF"))
            painter.drawEllipse(brc)
            painter.setPen(QColor("#FFFFFF"))
            bfont = QFont("Segoe UI", -1)
            bfont.setPixelSize(10)
            bfont.setWeight(QFont.Weight.Bold)
            painter.setFont(bfont)
            painter.drawText(brc, Qt.AlignmentFlag.AlignCenter, str(min(9, sub_cnt)))

    def _draw_active_props(self, painter: QPainter, rc: QRect) -> None:
        """Draw 1:1 square props without vertical stretching on full_body (140x260) outfits."""
        if not self._active_props:
            return
        if rc.height() > int(rc.width() * 1.25):
            # Full-body framing: anchor 1:1 prop square over upper body/head so aspect ratio stays 1:1
            sq = rc.width()
            prop_rc = QRect(rc.x(), rc.y() + int(round(rc.height() * 0.02)), sq, sq)
        else:
            prop_rc = rc
        for prop in self._active_props:
            if (pm := self._prop_pixmaps.get(prop)) is not None:
                painter.drawPixmap(prop_rc, pm)

    def paintEvent(self, event: Any) -> None:
        del event
        self._paint_count += 1
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())

        if self._compact_mode:
            self._paint_compact_hud(painter, w, h)
            return

        if self._voice_state in ("speaking", "listening"):
            lvl = max(0.15, self._voice_level)
            ring_col = (
                QColor(139, 124, 255, int(130 + 95 * lvl))
                if self._voice_state == "speaking"
                else QColor(52, 211, 153, int(130 + 95 * lvl))
            )
            pen_w = 1.8 + 3.2 * lvl
            inset = 4.0 + (1.0 - lvl) * 2.5
            painter.setPen(QPen(ring_col, pen_w))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            ring_d = min(w, h) - inset * 2.0
            painter.drawEllipse(QRectF((w - ring_d) * 0.5, inset, ring_d, ring_d))

        sub_cnt = len(self._active_subagent_ids)
        if sub_cnt > 0:
            painter.setBrush(QColor(124, 108, 255, 236))
            painter.setPen(QPen(QColor(255, 255, 255, 180), 1.0))
            brc = QRect(max(0, int(w) - 24), 4, 20, 20)
            painter.drawEllipse(brc)
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(brc, Qt.AlignmentFlag.AlignCenter, str(min(9, sub_cnt)))

        target = QRect(0, 0, self.width(), self.height())
        if self._dragging and self._drag_visual_pixmap is not None:
            painter.save()
            painter.translate(w * 0.5, h * 0.5)
            painter.rotate(self._drag_tilt_deg)
            painter.translate(-w * 0.5, -h * 0.5)
            painter.drawPixmap(target, self._drag_visual_pixmap)
            self._draw_active_props(painter, target)
            painter.restore()
            return

        bs = math.sin(self._breath_phase) if self._anim_fps > 0 else 0.0
        cdy = 1.1 * math.sin(self._cadence_phase) if (self._effective_cadence_bpm > 0 and self._anim_fps > 0) else 0.0
        ctilt = 1.4 * math.sin(self._cadence_phase * 0.5) if (self._effective_cadence_bpm > 0 and self._anim_fps > 0) else 0.0

        if not self._dragging and not self._physics_active and self._spatial_mode != "edge_peek":
            sw = max(24.0, w * 0.56 * (1.0 - 0.02 * bs))
            if self._anim_fps > 0 and self._shadow_pixmap is None:
                spm = QPixmap(80, 14)
                spm.fill(Qt.GlobalColor.transparent)
                sp = QPainter(spm)
                grad = QRadialGradient(40.0, 7.0, 40.0)
                grad.setColorAt(0.0, QColor(14, 12, 11, 76))
                grad.setColorAt(0.65, QColor(14, 12, 11, 32))
                grad.setColorAt(1.0, QColor(14, 12, 11, 0))
                sp.setPen(Qt.PenStyle.NoPen)
                sp.setBrush(grad)
                sp.translate(40.0, 7.0)
                sp.scale(1.0, 7.0 / 40.0)
                sp.drawEllipse(QRectF(-40.0, -40.0, 80.0, 80.0))
                sp.end()
                self._shadow_pixmap = spm
            if self._shadow_pixmap is not None:
                painter.drawPixmap(
                    QRectF(w * 0.5 + self._recoil_dx - sw * 0.5, h - 8.0, sw, 9.0),
                    self._shadow_pixmap,
                    QRectF(0.0, 0.0, 80.0, 14.0),
                )
            else:
                painter.save()
                grad = QRadialGradient(0.0, 0.0, 40.0)
                grad.setColorAt(0.0, QColor(14, 12, 11, 76))
                grad.setColorAt(0.65, QColor(14, 12, 11, 32))
                grad.setColorAt(1.0, QColor(14, 12, 11, 0))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(grad)
                painter.translate(w * 0.5 + self._recoil_dx, h - 3.5)
                painter.scale(sw / 80.0, 9.0 / 80.0)
                painter.drawEllipse(QRectF(-40.0, -40.0, 80.0, 80.0))
                painter.restore()

        tsx, tsy = self._recoil_sx * (1.0 - 0.004 * bs), self._recoil_scale_y * (1.0 + 0.008 * bs)
        ttilt = self._spatial_tilt_deg + self._recoil_tilt + self._pat_lean + self._tickle_tilt + self._c_lean + ctilt
        painter.save()
        painter.translate(w * 0.5 + self._recoil_dx, h + 1.4 * bs + cdy)
        if abs(ttilt) > 0.01:
            painter.rotate(ttilt)
        if abs(tsx - 1.0) > 0.0005 or abs(tsy - 1.0) > 0.0005:
            painter.scale(tsx, tsy)
        painter.translate(-w * 0.5, -h)

        if self._walk_state == "walking" and self._walk_pixmaps:
            idx = self._walk_frame_idx % len(self._walk_pixmaps)
            wpm = self._get_tinted_pixmap(self._walk_pixmaps[idx], is_blink=False, walk_idx=idx)
            if self._facing_left:
                painter.save()
                painter.translate(w * 0.5, 0.0)
                painter.scale(-1.0, 1.0)
                painter.translate(-w * 0.5, 0.0)
                painter.drawPixmap(target, wpm)
                painter.restore()
            else:
                painter.drawPixmap(target, wpm)
            self._draw_active_props(painter, target)
        elif self._prev_pixmap is not None and self._next_pixmap is not None and self._anim_progress < 1.0:
            p = self._anim_progress
            shifted = target.translated(0, int(round((1.0 - p) * 3.0)))
            painter.setOpacity(1.0 - p)
            painter.drawPixmap(target, self._get_tinted_pixmap(self._prev_pixmap, is_blink=False))
            painter.setOpacity(p)
            painter.drawPixmap(shifted, self._get_tinted_pixmap(self._next_pixmap, is_blink=False))
            self._draw_active_props(painter, shifted)
        else:
            show_pat = self._pat_active and self._blink_pixmap is not None
            blinking = bool((self._is_blinking or show_pat) and self._blink_pixmap is not None)
            if (pack := self._ml_cache) is not None:
                idx, idy = self._c_iris
                for e in pack["layers"]:
                    r, pm = e["role"], e["pixmap"]
                    if not ((r == "eyelid_closed" and not blinking) or (r in ("eye_sclera", "iris_pair") and blinking)):
                        painter.drawPixmap(
                            target.translated(int(round(idx)), int(round(idy))) if r == "iris_pair" else target,
                            pm,
                        )
            elif show_pat or (self._is_blinking and self._blink_stage == "closed" and self._blink_pixmap is not None):
                painter.drawPixmap(target, self._get_tinted_pixmap(self._blink_pixmap, is_blink=True))
            elif self._is_blinking and self._blink_stage in ("closing", "opening") and self._blink_pixmap is not None:
                painter.drawPixmap(target, self._get_tinted_pixmap(self._current_pixmap, is_blink=False))
                painter.setOpacity(0.45)
                painter.drawPixmap(target, self._get_tinted_pixmap(self._blink_pixmap, is_blink=True))
                painter.setOpacity(1.0)
            else:
                painter.drawPixmap(target, self._get_tinted_pixmap(self._current_pixmap, is_blink=False))
            self._draw_active_props(painter, target)
        painter.restore()

    def apply_visibility(self, *, visible: bool, suspend_render: bool) -> None:
        if not visible or suspend_render:
            self._anim_timer.stop()
            self._anim_fps = self._effective_cadence_bpm = 0
            self._pause_blinking()
            self._clear_bubble()
            # Keep global hotkeys registered on the hidden HWND; only hide Spotlight on fullscreen game entry
            if self._fullscreen_hidden and self._quick_reply is not None and self._quick_reply.isVisible():
                self._quick_reply.hide()
            self._prev_pixmap = self._next_pixmap = None
            self._anim_progress = 1.0
            if self.isVisible():
                self.hide()
            return
        now = float(self._clock())
        self._last_cursor_move_ts = now
        self.reanchor()
        if not self.isVisible():
            self.show()
        _apply_overlay_ex_styles(int(self.winId()), click_through_full=(self._click_through_mode == "full"))
        self._schedule_next_blink()
        self._update_scheduler(now=now)

    def _on_dodge_restore(self) -> None:
        had = self._dodge_offset_x != 0 or self._d_yield
        self._dodge_offset_x = 0
        if self._d_yield:
            self._d_yield = False
            self.setWindowOpacity(1.0)
            _apply_overlay_ex_styles(int(self.winId()), click_through_full=(self._click_through_mode == "full"))
        if had:
            self._apply_spatial_placement(animate=True)

    def evaluate_cursor_proximity(self, cursor_x: float, cursor_y: float, *, now: float | None = None) -> dict[str, Any]:
        cur = float(self._clock()) if now is None else float(now)
        wx, wy, ww, wh = float(self.x()), float(self.y()), float(self.width()), float(self.height())
        cx, cy = wx + ww * 0.5, wy + wh * 0.5
        dist_box = math.hypot(max(wx - cursor_x, 0.0, cursor_x - (wx + ww)), max(wy - cursor_y, 0.0, cursor_y - (wy + wh)))
        dist_c = math.hypot(cursor_x - cx, cursor_y - cy)
        speed = hvx = 0.0
        if self._lc_sample is not None and (dt := cur - self._lc_sample[2]) > 0.001:
            speed = math.hypot(cursor_x - self._lc_sample[0], cursor_y - self._lc_sample[1]) / dt
            hvx = (cursor_x - self._lc_sample[0]) / dt
        self._lc_sample = (cursor_x, cursor_y, cur)
        in_prox = dist_c < _CURSOR_PROXIMITY_DIP
        self._prox = in_prox
        if in_prox and not self._compact_mode:
            nx_p = max(-1.0, min(1.0, (cursor_x - cx) / _CURSOR_PROXIMITY_DIP))
            ny_p = max(-1.0, min(1.0, (cursor_y - cy) / _CURSOR_PROXIMITY_DIP))
            self._c_lean = nx_p * 2.5
            self._c_iris = (nx_p * 2.5, ny_p * 1.5) if self._ml_cache is not None else (0.0, 0.0)
        else:
            self._c_lean, self._c_iris = 0.0, (0.0, 0.0)
        dodged = False
        if (
            self._spatial_mode == "perched_window"
            and not self._compact_mode
            and not self._dragging
            and not self._physics_active
            and self._press_gpos is None
        ):
            in_chrome = self._win_rect_dip is not None and (self._win_rect_dip[1] - 6.0 <= cursor_y <= self._win_rect_dip[1] + 48.0)
            if dist_box <= 24.0 and (speed > 120.0 or (in_chrome and abs(hvx) > 40.0)) and self._dodge_offset_x == 0 and not self._d_yield:
                hop, avail = (44 if cursor_x <= cx else -44), self._screen_available_rect()
                if avail[0] <= self.x() + hop <= avail[0] + avail[2] - self.width():
                    self._dodge_offset_x = hop
                    self._apply_spatial_placement(animate=True)
                else:
                    self._d_yield = True
                    self.setWindowOpacity(0.35)
                    if self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
                        _apply_overlay_ex_styles(int(self.winId()), click_through_full=True)
                self._d_until = cur + 1.2
                if self._dodge_restore_timer is None:
                    self._dodge_restore_timer = QTimer(self)
                    self._dodge_restore_timer.setSingleShot(True)
                    self._dodge_restore_timer.timeout.connect(self._on_dodge_restore)
                self._dodge_restore_timer.start(1200)
                self._emit_spatial_event("dodged", x=self.x(), y=self.y())
                dodged = True
            elif (self._dodge_offset_x or self._d_yield) and dist_box > 60.0 and cur >= self._d_until:
                if self._dodge_restore_timer is not None:
                    self._dodge_restore_timer.stop()
                self._on_dodge_restore()
        self._update_scheduler(now=cur)
        return {
            "in_proximity": in_prox,
            "dist_box": dist_box,
            "speed": speed,
            "dodged": dodged,
            "dodge_offset_x": self._dodge_offset_x,
        }

    def _resolved_zones(self) -> dict[str, tuple[float, float, float, float]]:
        is_full = isinstance(self._outfit_meta, dict) and str(self._outfit_meta.get("framing", "")).strip().lower() == "full_body"
        base = dict(_DEFAULT_FULL_BODY_ZONES if is_full else _DEFAULT_BUST_ZONES)
        if isinstance(self._outfit_meta, dict) and isinstance(self._outfit_meta.get("zones"), dict):
            for k, raw_rect in self._outfit_meta["zones"].items():
                if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
                    try:
                        base[str(k).strip().lower()] = (
                            float(raw_rect[0]),
                            float(raw_rect[1]),
                            float(raw_rect[2]),
                            float(raw_rect[3]),
                        )
                    except (TypeError, ValueError):
                        pass
        return base

    def classify_touch_zone(self, local_x: float, local_y: float) -> str:
        w, h = max(1.0, float(self.width())), max(1.0, float(self.height()))
        nx = max(0.0, min(1.0, float(local_x) / w))
        ny = max(0.0, min(1.0, float(local_y) / h))
        if self._facing_left:
            nx = 1.0 - nx
        zones = self._resolved_zones()
        for zone_name in ("head", "shoulder", "sides", "body"):
            rect = zones.get(zone_name)
            if rect is not None and rect[0] <= nx <= rect[2] and rect[1] <= ny <= rect[3]:
                return zone_name
        return "body"

    def _trigger_tickle_reaction(self, *, now: float | None = None, intensity: int = 1) -> None:
        cur = float(self._clock()) if now is None else float(now)
        self._last_tickle_ts, self._tickle_active, self._tickle_ts, self._tickle_until = cur, True, cur, cur + 0.75
        self._tickle_tilt = 5.5
        self._trigger_recoil(scale_x=1.04, scale_y=0.95, tilt_deg=4.5, duration_s=0.18)
        play_micro_sfx("pop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
        self._ws_worker.send(msg_avatar_touched(zone="sides", gesture="tickle", intensity=intensity))
        self._update_scheduler(now=cur)

    def _process_side_tickle(self, local_x: float, local_y: float, *, now: float | None = None) -> bool:
        if self._compact_mode:
            return False
        cur = float(self._clock()) if now is None else float(now)
        if self.classify_touch_zone(local_x, local_y) != "sides":
            return False
        self._tickle_samples.append((local_x, cur))
        while self._tickle_samples and (cur - self._tickle_samples[0][1]) > 1.5:
            self._tickle_samples.popleft()
        if len(self._tickle_samples) < 2:
            return False
        tot = rev = ldir = 0
        px = self._tickle_samples[0][0]
        for sx, _ in list(self._tickle_samples)[1:]:
            dx, px = sx - px, sx
            tot += abs(dx)
            if abs(dx) >= 4.0:
                cd = 1 if dx > 0 else -1
                if ldir and cd != ldir:
                    rev += 1
                ldir = cd
        if tot >= 75.0 and rev >= 3 and (cur - self._last_tickle_ts) >= _TICKLE_COOLDOWN_S:
            self._tickle_samples.clear()
            self._trigger_tickle_reaction(now=cur, intensity=1)
            return True
        return False

    def _process_crown_pat(self, local_x: float, local_y: float, *, now: float | None = None) -> bool:
        if self._compact_mode:
            return False
        cur = float(self._clock()) if now is None else float(now)
        w, h = max(1.0, float(self.width())), max(1.0, float(self.height()))
        hx0, hy0, hx1, hy1 = self._resolved_zones().get("head", (0.21, 0.07, 0.79, 0.36))
        nx, ny = float(local_x) / w, float(local_y) / h
        if self._facing_left:
            nx = 1.0 - nx
        if not (hx0 <= nx <= hx1 and hy0 <= ny <= hy1):
            return False
        self._pat_samples.append((local_x, cur))
        while self._pat_samples and (cur - self._pat_samples[0][1]) > 2.0:
            self._pat_samples.popleft()
        if len(self._pat_samples) < 2:
            return False
        tot = rev = ldir = 0
        px = self._pat_samples[0][0]
        for sx, _ in list(self._pat_samples)[1:]:
            dx, px = sx - px, sx
            tot += abs(dx)
            if abs(dx) >= 4.0:
                cd = 1 if dx > 0 else -1
                if ldir and cd != ldir:
                    rev += 1
                ldir = cd
        if tot >= 90.0 and rev >= 2 and (cur - self._last_pat_ts) >= _PAT_COOLDOWN_S:
            dur = round(max(0.1, cur - self._pat_samples[0][1]), 2)
            self._last_pat_ts, self._pat_active, self._pat_until = cur, True, cur + 0.9
            if self._blink_pixmap is None and self._has_blink_asset:
                self._blink_pixmap = self._load_opt_pixmap(self._blink_path)
            self._pat_samples.clear()
            self._pat_lean = 3.0 if ldir >= 0 else -3.0
            self._trigger_recoil(scale_x=1.03, scale_y=0.96, tilt_deg=self._pat_lean, duration_s=0.22)
            fn = getattr(_proto, "msg_avatar_patted", None)
            self._ws_worker.send(
                fn(pat_count=1, duration_s=dur)
                if callable(fn)
                else {"type": "avatar_patted", "pat_count": 1, "duration_s": dur, "ts": time.time()}
            )
            self._update_scheduler(now=cur)
            return True
        return False

    def mouseDoubleClickEvent(self, event: Any) -> None:
        if self._click_through_mode != "full" and event.button() == Qt.MouseButton.LeftButton:
            self.open_workbench("chat")
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: Any) -> None:
        if self._click_through_mode == "full":
            event.ignore()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            if self._compact_mode:
                pt = event.position().toPoint() if hasattr(event, "position") else QPoint(-1, -1)
                if self._compact_snip_rect().contains(pt):
                    self.open_spotlight_snip()
                    event.accept()
                    return
                if self._compact_voice_rect().contains(pt):
                    self._ws_worker.send(msg_voice_ptt_toggle(reason="compact_hud"))
                    event.accept()
                    return
            gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self.pos()
            now = float(self._clock())
            self._stop_walking(schedule_next=True, now=now)
            self._press_gpos, self._press_wpos, self._last_drag_x, self._last_cursor_move_ts = gp, self.pos(), gp.x(), now
            self._dragging = self._physics_active = False
            self._drag_samples.clear()
            self._drag_samples.append((float(gp.x()), float(gp.y()), now))
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._ws_worker.send(msg_avatar_clicked("right"))
            self._context_menu.popup(
                event.globalPosition().toPoint() if hasattr(event, "globalPosition") else QPoint(0, 0)
            )
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._click_through_mode == "full":
            event.ignore()
            return
        now = float(self._clock())
        self._last_cursor_move_ts = now
        if self._press_gpos is None or self._press_wpos is None or not (event.buttons() & Qt.MouseButton.LeftButton):
            gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else QPoint(self.x(), self.y())
            lx, ly = (
                (float(event.position().x()), float(event.position().y()))
                if hasattr(event, "position")
                else (float(gp.x() - self.x()), float(gp.y() - self.y()))
            )
            if self._compact_mode:
                pt = QPoint(int(lx), int(ly))
                over_s = self._compact_snip_rect().contains(pt)
                over_v = self._compact_voice_rect().contains(pt)
                if over_s != self._hover_compact_snip or over_v != self._hover_compact_voice:
                    self._hover_compact_snip, self._hover_compact_voice = over_s, over_v
                    self.setCursor(Qt.CursorShape.PointingHandCursor if (over_s or over_v) else Qt.CursorShape.ArrowCursor)
                    self.setToolTip("Snip screen region" if over_s else ("Toggle Voice PTT" if over_v else ""))
                    self.update()
            else:
                if not self._process_crown_pat(lx, ly, now=now):
                    self._process_side_tickle(lx, ly, now=now)
                self.evaluate_cursor_proximity(float(gp.x()), float(gp.y()), now=now)
            super().mouseMoveEvent(event)
            return

        gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self._press_gpos
        self._drag_samples.append((float(gp.x()), float(gp.y()), now))
        dxt, dyt = gp.x() - self._press_gpos.x(), gp.y() - self._press_gpos.y()
        if not self._dragging:
            if (dxt * dxt + dyt * dyt) <= (_DRAG_THRESHOLD_PX * _DRAG_THRESHOLD_PX):
                event.accept()
                return
            self._dragging, self._se_on, self._dodge_offset_x = True, False, 0
            self._walked_x = None
            self._pause_blinking()
            if not self._compact_mode:
                self._drag_visual_pixmap = self._load_pose_pixmap("exasperated")
                self._drag_tilt_deg = -6.0
            self._update_scheduler(now=now)
        scr = QGuiApplication.screenAt(gp) or self.screen() or QGuiApplication.primaryScreen()
        vx, vy, vw, vh = (
            (scr.availableGeometry().x(), scr.availableGeometry().y(), scr.availableGeometry().width(), scr.availableGeometry().height())
            if scr is not None
            else self._screen_available_rect()
        )
        nx = max(vx, min(self._press_wpos.x() + dxt, max(vx, vx + vw - self.width())))
        ny = max(vy, min(self._press_wpos.y() + dyt, max(vy, vy + vh - self.height())))
        sdx, self._last_drag_x = gp.x() - self._last_drag_x, gp.x()
        if sdx and not self._compact_mode:
            self._drag_tilt_deg = max(-10.0, min(10.0, float(sdx) * 0.8))
        self.move(nx, ny)
        if self._bubble is not None and self._bubble.isVisible():
            self._bubble.reposition((nx, ny, self.width(), self.height()), (vx, vy, vw, vh))
        self.update()
        event.accept()

    def mouseReleaseEvent(self, event: Any) -> None:
        if self._click_through_mode == "full":
            event.ignore()
            return
        if event.button() != Qt.MouseButton.LeftButton or self._press_gpos is None:
            super().mouseReleaseEvent(event)
            return
        now, was_drag = float(self._clock()), self._dragging
        self._last_cursor_move_ts, self._press_gpos, self._press_wpos, self._drag_visual_pixmap = now, None, None, None
        self._dragging, self._drag_tilt_deg = False, 0.0
        if was_drag:
            _apply_overlay_ex_styles(int(self.winId()), click_through_full=(self._click_through_mode == "full"))
            avail = self._screen_available_rect()
            vx = vy = 0.0
            if len(self._drag_samples) >= 3 and (dt := self._drag_samples[-1][2] - self._drag_samples[0][2]) >= 0.015:
                vx = max(-900.0, min(900.0, (self._drag_samples[-1][0] - self._drag_samples[0][0]) / dt))
                vy = max(-900.0, min(900.0, (self._drag_samples[-1][1] - self._drag_samples[0][1]) / dt))
            if (
                self._auto_perch
                and not self._compact_mode
                and self._win_rect_dip is not None
                and not self._win_is_maximized
                and not self._win_is_shell
            ):
                wx, wy, ww, _ = self._win_rect_dip
                if (
                    ww >= 240.0
                    and (wy - avail[1]) >= 96.0
                    and abs(self.y() + self.height() - wy) <= 40.0
                    and (wx <= self.x() + self.width() * 0.5 <= wx + ww - _CAPTION_EXCLUSION_DIP)
                ):
                    self._custom_offset, self._requested_spatial_mode = None, "auto"
                    self._save_prefs()
                    self._apply_spatial_placement(animate=True)
                    self._trigger_recoil(scale_x=1.10, scale_y=0.90, duration_s=0.16)
                    play_micro_sfx("drop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
                    self._emit_spatial_event("perched", x=self.x(), y=self.y())
                    self._schedule_next_blink()
                    event.accept()
                    return
            if not self._compact_mode and math.hypot(vx, vy) >= 220.0:
                self.drop_with_gravity(vx=vx, vy=vy)
                event.accept()
                return
            ox, oy = self.x() - avail[0], self.y() - avail[1]
            self._custom_offset, self._requested_spatial_mode, self._spatial_mode = (ox, oy), "free_pinned", "free_pinned"
            self._save_prefs()
            edge = classify_edge(self.x(), self.y(), self.width(), self.height(), avail)
            self._trigger_recoil(scale_x=1.08, scale_y=0.92, duration_s=0.14)
            play_micro_sfx("drop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
            self._emit_spatial_event("dropped", x=self.x(), y=self.y(), edge=edge)
            self._ws_worker.send(msg_avatar_moved(x=self.x(), y=self.y(), edge=edge, offset_x=ox, offset_y=oy))
            self.update()
            self._schedule_next_blink()
            event.accept()
            return

        if self._compact_mode:
            self.toggle_quick_reply()
            event.accept()
            return

        lx = float(event.position().x()) if hasattr(event, "position") else (self.width() * 0.5)
        ly = float(event.position().y()) if hasattr(event, "position") else (self.height() * 0.5)
        away = 1.0 if lx < (self.width() * 0.5) else -1.0
        if self._interact_mode:
            zone = self.classify_touch_zone(lx, ly)
            if zone == "head":
                is_bonk = (now - self._last_head_tap_ts) <= 0.8
                self._last_head_tap_ts = now
                if is_bonk:
                    self._trigger_recoil(dx=4.0 * away, scale_x=1.10, scale_y=0.88, tilt_deg=8.0 * away, duration_s=0.16)
                    play_micro_sfx("poke", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
                    self._ws_worker.send(msg_avatar_touched(zone="head", gesture="bonk", intensity=2))
                else:
                    self._pat_active, self._pat_until = True, now + 0.7
                    self._pat_lean = 3.0 * away
                    self._trigger_recoil(scale_x=1.03, scale_y=0.96, tilt_deg=self._pat_lean, duration_s=0.20)
                    play_micro_sfx("pop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
                    self._ws_worker.send(msg_avatar_touched(zone="head", gesture="pat", intensity=1))
            elif zone == "shoulder":
                self._trigger_recoil(dx=3.0 * away, scale_x=0.98, scale_y=1.02, tilt_deg=4.0 * away, duration_s=0.16)
                play_micro_sfx("pop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
                self._ws_worker.send(msg_avatar_touched(zone="shoulder", gesture="tap", intensity=1))
            elif zone == "sides":
                self._trigger_tickle_reaction(now=now, intensity=1)
            else:
                self._trigger_recoil(dx=5.0 * away, scale_x=1.06, scale_y=0.92, tilt_deg=6.0 * away, duration_s=0.14)
                play_micro_sfx("poke", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
                self._ws_worker.send(msg_avatar_touched(zone="body", gesture="poke", intensity=1))
            event.accept()
            return

        while self._poke_timestamps and (now - self._poke_timestamps[0]) > _POKE_WINDOW_S:
            self._poke_timestamps.popleft()
        self._poke_timestamps.append(now)
        self._trigger_recoil(dx=5.0 * away, scale_x=1.06, scale_y=0.92, tilt_deg=6.0 * away, duration_s=0.14)
        if len(self._poke_timestamps) >= _POKE_THRESHOLD:
            if self._quick_reply is not None and self._quick_reply.isVisible():
                self._quick_reply.dismiss()
            play_micro_sfx("poke", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
            self._ws_worker.send(msg_avatar_poked(poke_count=len(self._poke_timestamps)))
        else:
            self._ws_worker.send(msg_avatar_clicked("left"))
            self.toggle_quick_reply()
        event.accept()

    def _build_tray_icon(self) -> QIcon:
        ico_path = ASSETS_DIR / "desktop_friend.ico"
        if ico_path.is_file():
            ico = QIcon(str(ico_path))
            if not ico.isNull():
                return ico
        base = self._current_pixmap if self._pose == "chill" else self._load_pose_pixmap("chill")
        if isinstance(self._outfit_meta, dict) and base.height() > base.width() * 1.2:
            raw_crop = self._outfit_meta.get("head_crop_rect")
            crop_rc = None
            if isinstance(raw_crop, (list, tuple)) and len(raw_crop) == 4:
                cx0, cy0, cw, ch = (float(raw_crop[0]), float(raw_crop[1]), float(raw_crop[2]), float(raw_crop[3]))
                if 0.0 <= cx0 <= 1.0 and 0.0 <= cy0 <= 1.0 and 0.0 < cw <= 1.0 and 0.0 < ch <= 1.0:
                    crop_rc = QRect(
                        int(round(cx0 * base.width())),
                        int(round(cy0 * base.height())),
                        max(1, int(round(cw * base.width()))),
                        max(1, int(round(ch * base.height()))),
                    )
                elif cw > 1.0 and ch > 1.0:
                    crop_rc = QRect(int(round(cx0)), int(round(cy0)), int(round(cw)), int(round(ch)))
            if crop_rc is None:
                side = min(base.width(), int(round(base.height() * 0.34)))
                crop_rc = QRect(max(0, (base.width() - side) // 2), max(0, int(round(base.height() * 0.02))), side, side)
            base = base.copy(crop_rc.intersected(base.rect()))
        return QIcon(base.scaled(32, 32, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def _create_tray_icon(self) -> QSystemTrayIcon:
        """Build the streamlined 7-action modern Obsidian-Glass tray/context menu."""
        tray = QSystemTrayIcon(self._build_tray_icon(), self)
        tray.setToolTip("Kiri (Connecting...)")
        menu = QMenu()
        menu.setStyleSheet(_MENU_QSS)

        self._quick_reply_action = menu.addAction("Ask Kiri (Spotlight)\tAlt+Space", self.open_quick_reply)
        self._open_chat_action = menu.addAction(
            "Open Kiri Workbench\tCtrl+Alt+C",
            lambda: self.open_workbench("chat"),
        )
        self._snip_action = menu.addAction("Snip Screen Region\tAlt+S", self.open_spotlight_snip)
        menu.addSeparator()

        self._compact_action = QAction("Compact HUD Mode\tCtrl+Alt+M", menu, checkable=True)
        self._compact_action.setChecked(self._compact_mode)
        self._compact_action.triggered.connect(self.set_compact_mode)
        menu.addAction(self._compact_action)

        self._voice_action = QAction("Voice Mode\tCtrl+Alt+V", menu, checkable=True)
        self._voice_action.setChecked(self._voice_enabled)
        self._voice_action.triggered.connect(self._on_toggle_voice_menu)
        menu.addAction(self._voice_action)

        self._dnd_action = QAction("Do Not Disturb", menu, checkable=True)
        self._dnd_action.setChecked(self._dnd_mode)
        self._dnd_action.triggered.connect(self._on_toggle_dnd_menu)
        menu.addAction(self._dnd_action)

        self._toggle_hide_action = QAction("Hide Companion", menu, checkable=True)
        self._toggle_hide_action.setChecked(self._manual_hidden)
        self._toggle_hide_action.triggered.connect(lambda _c: self._on_toggle_manual_hide())
        menu.addAction(self._toggle_hide_action)

        menu.addSeparator()
        self._memory_viewer_action = menu.addAction("Memory & Journal...", self._on_open_memory_viewer)
        self._settings_studio_action = menu.addAction("Studio & Settings...", self._on_open_settings_studio)
        menu.addSeparator()
        menu.addAction("Quit Kiri", self._on_quit_requested)

        self._context_menu = menu
        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda r: self.open_workbench("chat")
            if r == QSystemTrayIcon.ActivationReason.DoubleClick
            else (self.toggle_quick_reply() if r == QSystemTrayIcon.ActivationReason.Trigger else None)
        )
        tray.show()
        return tray

    def _on_toggle_voice_menu(self, checked: bool) -> None:
        self._voice_enabled = bool(checked)
        self._ws_worker.send(msg_request_persona_settings({"voice_enabled": self._voice_enabled}, reason="tray"))

    def _on_toggle_dnd_menu(self, checked: bool) -> None:
        self._dnd_mode = bool(checked)
        if self._dnd_mode:
            self._clear_bubble()
        self._ws_worker.send(msg_set_dnd_mode(self._dnd_mode))

    def _on_toggle_manual_hide(self) -> None:
        self._manual_hidden = not self._manual_hidden
        if hasattr(self, "_toggle_hide_action"):
            self._toggle_hide_action.setChecked(self._manual_hidden)
        if self._manual_hidden:
            self.apply_visibility(visible=False, suspend_render=True)
        elif not self._fullscreen_hidden:
            self.apply_visibility(visible=True, suspend_render=False)

    def _on_outfit_msg(self, msg: dict[str, Any]) -> None:
        if isinstance(msg.get("available_outfits"), list) and msg["available_outfits"]:
            self._available_outfits = [dict(x) for x in msg["available_outfits"] if isinstance(x, dict)]
        if "outfit" in msg:
            self.set_outfit(str(msg.get("outfit", DEFAULT_OUTFIT)))

    def _on_personality_msg(self, msg: dict[str, Any]) -> None:
        raw_p = str(msg.get("personality", DEFAULT_PERSONALITY) or DEFAULT_PERSONALITY).strip().lower()
        if raw_p:
            self.set_personality(raw_p)

    def _on_sync_msg(self, msg: dict[str, Any]) -> None:
        pose = str(msg.get("pose", self._pose))
        if is_valid_pose(pose):
            self.set_pose(pose, transition_ms=0)
        for key, attr in (
            ("snark_locked", "_snark_locked"),
            ("privacy_mode", "_privacy_mode"),
            ("allow_assistant_peek", "_allow_assistant_peek"),
            ("auto_grounded", "_auto_grounded"),
        ):
            if key in msg:
                setattr(self, attr, bool(msg[key]))
        if "active_contract" in msg:
            c = msg["active_contract"]
            self._active_contract_goal = (str(c.get("goal", "")).strip() or None) if isinstance(c, dict) else None
        if isinstance(msg.get("activity_status"), dict):
            self._activity_label = str(msg["activity_status"].get("label") or "")
        if isinstance(msg.get("persona_settings"), dict):
            ps = msg["persona_settings"]
            if "voice_enabled" in ps:
                self._voice_enabled = bool(ps["voice_enabled"])
                if hasattr(self, "_voice_action"):
                    self._voice_action.setChecked(self._voice_enabled)
        if isinstance(msg.get("props"), list):
            self.set_props(msg["props"])
        if isinstance(msg.get("state_vector"), dict):
            self._on_v2_msg({"type": "set_inner_state", **msg["state_vector"]})
        if isinstance(msg.get("ambient_env"), dict):
            self._on_ambient_env_msg(msg["ambient_env"])
        if (
            isinstance(msg.get("spatial_mode"), str)
            and msg["spatial_mode"] in VALID_SPATIAL_MODES
            and (self._custom_offset is None or msg["spatial_mode"] == "free_pinned")
        ):
            self._requested_spatial_mode = msg["spatial_mode"]
        if isinstance(msg.get("available_outfits"), list) and msg["available_outfits"]:
            self._available_outfits = [dict(x) for x in msg["available_outfits"] if isinstance(x, dict)]
        if "outfit" in msg:
            self.set_outfit(str(msg.get("outfit", DEFAULT_OUTFIT)))
        if "personality" in msg:
            self.set_personality(str(msg.get("personality", DEFAULT_PERSONALITY)))
        visible = bool(msg.get("visible", True))
        self._fullscreen_hidden = not visible
        self.apply_visibility(
            visible=visible and not self._manual_hidden,
            suspend_render=bool(msg.get("suspend_render", not visible)) or self._manual_hidden,
        )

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

    def _on_v2_msg(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "set_inner_state":
            now = float(self._clock())
            derived = msg.get("derived")
            triggered_recoil = False
            if isinstance(derived, dict):
                if "breath_period_ms" in derived:
                    self._breath_period_ms = max(2000, min(8000, int(derived["breath_period_ms"])))
                if "blink_interval_ms" in derived:
                    b_ms = max(2000, min(15000, int(derived["blink_interval_ms"])))
                    self._blink_min_ms = max(1500, int(round(b_ms * 0.75)))
                    self._blink_max_ms = max(self._blink_min_ms + 500, int(round(b_ms * 1.25)))
                raw_seq = derived.get("recoil_seq")
                if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0:
                    if raw_seq != self._last_recoil_seq:
                        self._last_recoil_seq = raw_seq
                        if self.evaluate_scheduler_tier(now=now) > 0:
                            recoil_kind = str(derived.get("recoil_kind", "flinch") or "flinch").strip().lower()
                            if recoil_kind == "orient":
                                self._trigger_recoil(scale_x=0.97, scale_y=1.04, tilt_deg=1.8, duration_s=0.14)
                            else:
                                self._trigger_recoil(scale_x=0.96, scale_y=1.04, tilt_deg=-1.8, duration_s=0.14)
                            triggered_recoil = True
            if not triggered_recoil:
                self._update_scheduler(now=now)
        elif mtype == "set_ambient_env":
            self._on_ambient_env_msg(msg)
        elif mtype == "window_geometry":
            self._on_window_geometry_msg(msg)
        elif mtype == "set_spatial_mode":
            self.set_spatial_mode(str(msg.get("mode", "")).strip().lower(), reason=str(msg.get("reason", "server")))
        elif mtype == "get_perf_stats":
            self._on_perf_stats_requested(msg)
        elif mtype == "set_gui_ghost":
            ghosted = bool(msg.get("ghosted", False))
            hwnd = int(self.winId())
            if ghosted:
                self.setWindowOpacity(0.30)
                _apply_overlay_ex_styles(hwnd, click_through_full=True)
            else:
                self.setWindowOpacity(1.0)
                _apply_overlay_ex_styles(hwnd, click_through_full=(self._click_through_mode == "full"))
        elif mtype == "voice_state":
            self._voice_state = str(msg.get("state") or "idle")
            self._voice_level = max(0.0, min(1.0, float(msg.get("level") or 0.0)))
            if self._quick_reply is not None and hasattr(self._quick_reply, "set_voice_state"):
                self._quick_reply.set_voice_state(self._voice_state, self._voice_level)
            self._update_scheduler(now=float(self._clock()))
            if self.isVisible():
                self.update()
        elif mtype == "set_overlay_compact":
            self.set_compact_mode(bool(msg.get("compact", False)))
        elif mtype == "set_dnd_mode":
            self._dnd_mode = bool(msg.get("enabled", False))
            if hasattr(self, "_dnd_action"):
                self._dnd_action.setChecked(self._dnd_mode)
            if self._dnd_mode:
                self._clear_bubble()
            if self.isVisible():
                self.update()
        elif mtype == "set_persona_settings":
            ps = msg.get("settings")
            if isinstance(ps, dict) and "voice_enabled" in ps:
                self._voice_enabled = bool(ps["voice_enabled"])
                if hasattr(self, "_voice_action"):
                    self._voice_action.setChecked(self._voice_enabled)
        elif mtype == "set_trust_mode":
            self._trust_mode = str(msg.get("trust_mode") or "full_auto")
            if self._quick_reply is not None and hasattr(self._quick_reply, "set_trust_mode"):
                self._quick_reply.set_trust_mode(self._trust_mode)
        elif mtype == "activity_status":
            self._activity_label = str(msg.get("label") or "")
            if self._compact_mode and self.isVisible():
                self.update()
        elif mtype in ("chat_stream_start", "chat_stream_delta", "chat_stream_end", "chat_stream_thinking", "tool_trace", "chat_message"):
            self._forward_stream_event_to_spotlight(mtype, msg)
        elif mtype == "subagent_update":
            sub = msg.get("subagent")
            if isinstance(sub, dict):
                sid = str(sub.get("id") or sub.get("subagent_id") or sub.get("name") or "subagent").strip()
                st_val = str(sub.get("status") or "").strip().lower()
                if st_val in ("running", "queued", "spawning"):
                    self._active_subagent_ids.add(sid)
                elif st_val in ("completed", "succeeded", "failed", "cancelled", "done", "error"):
                    self._active_subagent_ids.discard(sid)
                if self.isVisible():
                    self.update()

    def _forward_stream_event_to_spotlight(self, mtype: str, msg: dict[str, Any]) -> None:
        qr = self._quick_reply
        if qr is None or not qr.isVisible():
            return
        msg_tid = str(msg.get("thread_id") or "").strip()
        qr_tid = str(getattr(qr, "thread_id", "") or "").strip()
        # Accept events matching Spotlight's thread_id (or default fallback if backend omitted thread_id)
        if msg_tid and qr_tid and msg_tid != qr_tid and msg_tid != "default":
            return
        if mtype == "chat_stream_start":
            qr.start_stream(str(msg.get("stream_id") or ""))
        elif mtype == "chat_stream_thinking":
            qr.append_thinking_delta(str(msg.get("delta") or ""))
        elif mtype == "tool_trace":
            qr.set_tool_status(
                str(msg.get("tool_name") or "tool"),
                str(msg.get("status") or "running"),
                str(msg.get("summary") or ""),
            )
        elif mtype == "chat_stream_delta":
            qr.append_stream_delta(str(msg.get("delta") or ""))
        elif mtype == "chat_stream_end":
            qr.finish_stream(
                str(msg.get("text") or ""),
                cancelled=bool(msg.get("cancelled", False)),
            )
        elif mtype == "chat_message" and str(msg.get("role") or "") == "assistant":
            # Fallback if a fast non-streamed command reply arrived while Spotlight was awaiting stream
            if getattr(qr, "is_streaming", False):
                qr.finish_stream(str(msg.get("text") or ""))

    def set_compact_mode(self, compact: bool) -> None:
        target = bool(compact)
        if hasattr(self, "_compact_action"):
            self._compact_action.setChecked(target)
        if target == self._compact_mode and (
            (target and (self.width(), self.height()) == _COMPACT_HUD_SIZE)
            or (not target and (self.width(), self.height()) == (self._logical_w, self._logical_h))
        ):
            return
        self._compact_mode = target
        self._stop_walking(schedule_next=not target, now=float(self._clock()))
        if target:
            self._pause_blinking()
            self.setFixedSize(*_COMPACT_HUD_SIZE)
        else:
            self.setFixedSize(self._logical_w, self._logical_h)
            self._schedule_next_blink()
        self._save_prefs()
        self.reanchor()
        self._update_scheduler(now=float(self._clock()))
        if self.isVisible():
            self.update()

    def toggle_compact_mode(self) -> None:
        self.set_compact_mode(not self._compact_mode)

    def dragEnterEvent(self, event: Any) -> None:
        md = event.mimeData() if hasattr(event, "mimeData") else None
        if md is not None and md.hasUrls():
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event: Any) -> None:
        md = event.mimeData() if hasattr(event, "mimeData") else None
        if md is None or not md.hasUrls():
            return
        paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile() and u.toLocalFile()]
        if paths:
            self.open_quick_reply()
            if self._quick_reply is not None and hasattr(self._quick_reply, "add_file_attachments"):
                self._quick_reply.add_file_attachments(paths)
            event.acceptProposedAction()

    def _on_ambient_env_msg(self, msg: dict[str, Any]) -> None:
        if "tint_name" in msg:
            self._tint_name = str(msg.get("tint_name") or "daylight_neutral")
        if "tint_hex" in msg:
            self._tint_hex = str(msg.get("tint_hex") or "#000000")
        if "tint_alpha" in msg:
            new_alpha = max(0.0, min(0.45, float(msg["tint_alpha"])))
            if new_alpha <= 0.005:
                self._tp_pm = self._tp_key = None
                self._tp_alpha = 0.0
            self._tint_alpha = new_alpha
        if "lamp_mode" in msg:
            self._lamp_mode = str(msg.get("lamp_mode") or "off")
        if "posture_hint" in msg:
            self._posture_hint = str(msg.get("posture_hint") or "normal")
        if "cadence_bpm" in msg or "music_bpm_hint" in msg:
            self._cadence_bpm = max(0, min(240, int(msg.get("cadence_bpm", msg.get("music_bpm_hint", 0)))))
        if "tinkering_active" in msg:
            self._tinkering_active = bool(msg["tinkering_active"])
        self._update_scheduler(now=float(self._clock()))
        if self.isVisible():
            self.update()

    def _on_window_geometry_msg(self, msg: dict[str, Any]) -> None:
        rect_phys = msg.get("rect_phys")
        if not isinstance(rect_phys, (list, tuple)) or len(rect_phys) != 4:
            return
        mon_rc = (
            msg.get("mon_rc_phys")
            if isinstance(msg.get("mon_rc_phys"), (list, tuple)) and len(msg.get("mon_rc_phys")) == 4
            else rect_phys
        )
        screens = QGuiApplication.screens()
        scr = None
        if screens:
            mcx = (int(mon_rc[0]) + int(mon_rc[2])) * 0.5
            mcy = (int(mon_rc[1]) + int(mon_rc[3])) * 0.5

            def _mon_dist(s: Any) -> float:
                sg = s.geometry()
                sdpr = max(0.5, float(s.devicePixelRatio()))
                scx = (sg.x() + sg.width() * 0.5) * sdpr
                scy = (sg.y() + sg.height() * 0.5) * sdpr
                return math.hypot(scx - mcx, scy - mcy)

            scr = min(screens, key=_mon_dist)
        scr = scr or self.screen() or QGuiApplication.primaryScreen()
        self._target_screen = scr
        geo = scr.geometry() if scr is not None else QRect(0, 0, 1920, 1080)
        dpr = max(0.5, float(scr.devicePixelRatio())) if scr is not None else 1.0
        self._win_rect_dip = phys_rect_to_dip(rect_phys, mon_rc, (geo.x(), geo.y(), geo.width(), geo.height()), dpr)
        self._win_is_maximized = bool(msg.get("is_maximized", False))
        self._win_is_shell = bool(msg.get("is_shell", False))
        if self._requested_spatial_mode != "free_pinned" and self._auto_perch and not self._compact_mode:
            self._apply_spatial_placement(animate=self.isVisible())

    def _on_perf_stats_requested(self, msg: dict[str, Any]) -> None:
        timers = [self._anim_timer, self._blink_wait_timer, self._blink_close_timer, self._bubble_delay_timer]
        if self._dodge_restore_timer is not None:
            timers.append(self._dodge_restore_timer)
        if self._bubble is not None:
            timers.extend([self._bubble._fade_timer, self._bubble._hold_timer, self._bubble._copied_timer])
        active_timers = sum(1 for t in timers if t.isActive())
        builder, req_id = getattr(_proto, "msg_perf_stats", None), msg.get("request_id")
        if callable(builder):
            payload = builder(
                paint_count=int(self._paint_count),
                active_timers=active_timers,
                anim_fps=int(self._anim_fps),
                request_id=str(req_id) if req_id is not None else None,
            )
        else:
            payload = {
                "type": "perf_stats",
                "paint_count": int(self._paint_count),
                "active_timers": active_timers,
                "anim_fps": int(self._anim_fps),
                "ts": time.time(),
            }
            if req_id is not None:
                payload["request_id"] = req_id
        self._ws_worker.send(payload)

    def _on_spotlight_submitted(self, payload: dict[str, Any]) -> None:
        self._ws_worker.send(
            msg_quick_reply(
                text=str(payload.get("text") or ""),
                include_vision=bool(payload.get("include_vision", False)),
                stream_mode=bool(payload.get("stream_mode", True)),
                surface=str(payload.get("surface") or "spotlight"),
                thread_id=str(payload.get("thread_id") or "") or None,
                attachments=payload.get("attachments"),
                context_refs=payload.get("context_refs"),
                active_window=payload.get("active_window"),
            )
        )

    def _ensure_quick_reply(self) -> Any:
        if self._quick_reply is None:
            from ui.quick_reply import QuickReplyBar

            bar = QuickReplyBar(width=self._quick_reply_width, gap_px=self._bubble_gap_px)
            bar.set_trust_mode(self._trust_mode)
            bar.set_voice_state(self._voice_state, self._voice_level)
            bar.spotlight_submitted.connect(self._on_spotlight_submitted)
            bar.cancel_stream_requested.connect(
                lambda tid, sid: self._ws_worker.send(msg_chat_cancel(thread_id=tid, stream_id=sid))
            )
            bar.expand_workbench_requested.connect(self.open_workbench)
            bar.voice_toggle_requested.connect(
                lambda: self._ws_worker.send(msg_voice_ptt_toggle(reason="spotlight"))
            )
            self._quick_reply = bar
        return self._quick_reply

    def open_quick_reply(self) -> None:
        # Spotlight works even when _manual_hidden is True!
        if self._fullscreen_hidden and self._dnd_mode:
            return
        fg_title, fg_proc, fg_hwnd = _capture_foreground_window_context()
        bar = self._ensure_quick_reply()
        if fg_title or fg_proc:
            bar.set_active_window_context(fg_title, fg_proc, fg_hwnd)
        if not self._manual_hidden:
            self.reanchor()
        g = self.geometry()
        scr = QGuiApplication.screenAt(QCursor.pos()) or self.screen() or QGuiApplication.primaryScreen()
        avail = (
            (scr.availableGeometry().x(), scr.availableGeometry().y(), scr.availableGeometry().width(), scr.availableGeometry().height())
            if scr is not None
            else self._screen_available_rect()
        )
        bar.show_anchored(
            (g.x(), g.y(), g.width(), g.height()),
            avail,
            privacy_mode=self._privacy_mode,
            snark_locked=self._snark_locked,
        )

    def open_spotlight_snip(self) -> None:
        self.open_quick_reply()
        if self._quick_reply is not None and hasattr(self._quick_reply, "trigger_screen_snip"):
            self._quick_reply.trigger_screen_snip()

    def toggle_quick_reply(self) -> None:
        if self._quick_reply is not None and self._quick_reply.isVisible():
            self._quick_reply.dismiss()
        else:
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
            self._bubble.reply_requested.connect(lambda _txt: self.open_quick_reply())
            self._bubble.open_chat_requested.connect(lambda: self.open_workbench("chat"))
            self._bubble.action_clicked.connect(self._on_bubble_action_clicked)
        return self._bubble

    def _on_bubble_action_clicked(self, act: dict[str, Any]) -> None:
        self._ws_worker.send(
            msg_bubble_action_click(
                action_id=str(act.get("id") or ""),
                label=str(act.get("label") or ""),
                prompt=str(act.get("prompt") or ""),
            )
        )

    def _clear_bubble(self) -> None:
        self._bubble_delay_timer.stop()
        self._pending_bubble = None
        if self._bubble is not None:
            self._bubble.clear_immediately()

    def _on_bubble_show_msg(self, msg: dict[str, Any]) -> None:
        if self._manual_hidden or self._fullscreen_hidden or self._dnd_mode:
            return
        self._stop_walking(schedule_next=True, now=float(self._clock()))
        text = str(msg.get("text", "")).strip()
        if not text:
            return
        pose = msg.get("pose")
        if isinstance(pose, str) and is_valid_pose(pose):
            self.set_pose(pose)
        mood = str(msg.get("mood") or (pose if isinstance(pose, str) else self._pose))
        if not is_valid_pose(mood):
            mood = self._pose
        raw_actions = msg.get("actions")
        actions_list = list(raw_actions) if isinstance(raw_actions, list) else None
        self._bubble_delay_timer.stop()
        self._pending_bubble = (
            text,
            mood,
            int(msg.get("duration_ms", self._default_bubble_duration_ms)),
            actions_list,
        )
        delay_s = max(0.0, float(msg.get("delay_seconds", 0.0)))
        if delay_s > 0.0:
            self._bubble_delay_timer.start(int(round(delay_s * 1000.0)))
        else:
            self._on_bubble_delay_ready()

    def _on_bubble_delay_ready(self) -> None:
        pending, self._pending_bubble = self._pending_bubble, None
        if pending is None or self._manual_hidden or self._fullscreen_hidden or self._dnd_mode:
            return
        text, mood, duration_ms, actions_list = pending
        self._last_bubble_text = text
        self.reanchor()
        bubble = self._ensure_bubble()
        play_micro_sfx("pop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
        g = self.geometry()
        bubble.show_message(
            text=text,
            mood=mood,
            duration_ms=duration_ms,
            avatar_rect=(g.x(), g.y(), g.width(), g.height()),
            avail_rect=self._screen_available_rect(),
            actions=actions_list,
        )

    def copy_last_bubble_text(self) -> bool:
        return _copy_to_clipboard(self._last_bubble_text) if self._last_bubble_text else False

    def open_workbench(self, route: str = "chat", thread_id: str = "") -> None:
        """Open or wake Kiri Workbench (<15ms warm wake via IPC + WS deep-link navigation)."""
        clean_route = str(route or "chat").strip().lower() or "chat"
        clean_tid = str(thread_id or "").strip()

        # Notify backend/Workbench over WS for instant SPA view/thread routing
        self._ws_worker.send(msg_workbench_navigate(route=clean_route, thread_id=clean_tid))

        # 1. Fast path: wake warm hidden/visible workbench_host.py directly over loopback IPC (<15ms)
        if _try_wake_warm_workbench_ipc(route=clean_route, thread_id=clean_tid):
            return

        # 2. Existing child process check
        if self._chat_proc is not None and self._chat_proc.poll() is None:
            child_pid = getattr(self._chat_proc, "pid", None)
            if sys.platform == "win32" and _user32 is not None and child_pid:
                _user32.AllowSetForegroundWindow(wt.DWORD(int(child_pid)))
            if not _focus_window_by_title(WORKBENCH_WINDOW_TITLE, target_pid=child_pid):
                _focus_window_by_title(WORKBENCH_WINDOW_TITLE)
            return

        # 3. Cold-launch frameless Workbench host
        wb_host = PROJECT_ROOT / "ui" / "workbench_host.py"
        cmd = [sys.executable, str(wb_host), "--url", self._workbench_url]
        if clean_route and clean_route != "chat":
            cmd.extend(["--route", clean_route])
        if clean_tid:
            cmd.extend(["--thread", clean_tid])
        if sys.platform == "win32" and _user32 is not None:
            _user32.AllowSetForegroundWindow(wt.DWORD(0xFFFFFFFF))
        self._chat_proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT), **_popen_no_window_kwargs())

    def open_chat_window(self) -> None:
        self.open_workbench("chat")

    def _on_open_memory_viewer(self) -> None:
        self.open_workbench("memory")

    def _on_open_settings_studio(self) -> None:
        self.open_workbench("studio")

    def _terminate_proc(self, attr: str) -> None:
        proc = getattr(self, attr, None)
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        setattr(self, attr, None)

    def _terminate_chat_window(self, *, quit_warm_host: bool = False) -> None:
        # Tell warm workbench_host IPC listener to persist bounds & exit cleanly only during explicit shutdown
        if quit_warm_host:
            ipc_path = _resolve_workbench_ipc_path()
            if ipc_path.is_file():
                try:
                    info = json.loads(ipc_path.read_text(encoding="utf-8"))
                    if isinstance(info, dict):
                        pid = int(info.get("pid") or 0)
                        port = int(info.get("port") or 0)
                        token = str(info.get("token") or "")
                        pid_ok = pid > 0 and port > 0 and bool(token)
                        if pid_ok and sys.platform == "win32":
                            proc_base = _get_pid_basename(pid).lower()
                            pid_ok = bool(proc_base and "python" in proc_base)
                        if pid_ok:
                            payload = json.dumps(
                                {"cmd": "quit", "token": token, "reason": "overlay_shutdown"}
                            ).encode("utf-8")
                            with socket.create_connection(("127.0.0.1", port), timeout=0.3) as sock:
                                sock.sendall(payload)
                except Exception:
                    pass
        self._terminate_proc("_chat_proc")

    def _on_quit_requested(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        try:
            self.hide()
            self._tray.hide()
        except Exception:
            pass
        sent = self._ws_worker.send(msg_quit_app())
        if sent:
            QTimer.singleShot(120, self._shutdown_local)
        else:
            self._shutdown_local()

    def _shutdown_local(self) -> None:
        self._quitting = True
        self._unregister_hotkey()
        self._anim_timer.stop()
        self._anim_fps = 0
        if self._dodge_restore_timer is not None:
            self._dodge_restore_timer.stop()
        self._pause_blinking()
        self._clear_bubble()
        if self._quick_reply is not None and self._quick_reply.isVisible():
            self._quick_reply.hide()
        self._terminate_chat_window(quit_warm_host=True)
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
    _enable_per_monitor_dpi()
    ap = argparse.ArgumentParser(description="Kiri PySide6 Desktop Companion HUD")
    ap.add_argument("--ws-url", default=None)
    ap.add_argument("--config", default=str(PROJECT_ROOT / "plugins.toml"))
    ap.add_argument("--pose", default=None)
    args = ap.parse_args(argv)
    cp = Path(args.config).resolve()
    cfg = _load_overlay_config(cp)
    ac, wc, ov, vc = cfg.get("app", {}), cfg.get("ws", {}), cfg.get("overlay", {}), cfg.get("vision", {})
    pose0 = args.pose or str(ac.get("default_pose", "chill"))
    app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    app.setQuitOnLastWindowClosed(False)
    QPixmapCache.setCacheLimit(16384)
    wk = WsClientWorker(
        ws_url=args.ws_url or f"ws://{wc.get('host', '127.0.0.1')}:{int(wc.get('port', 8765))}",
        initial_pose=pose0,
    )
    kw = {
        k: ov[k]
        for k in (
            "logical_size",
            "margin_right",
            "margin_bottom",
            "transition_ms",
            "transition_fps",
            "idle_fps",
            "click_through_mode",
            "bubble_max_width",
            "bubble_duration_ms",
            "bubble_fade_in_ms",
            "bubble_fade_out_ms",
            "bubble_gap_px",
            "quick_reply_hotkey",
            "quick_reply_width",
            "chat_window_hotkey",
            "compact_hotkey",
            "blink_enabled",
            "blink_min_interval_ms",
            "blink_max_interval_ms",
            "blink_duration_ms",
            "sfx_enabled",
        )
        if k in ov
    }
    o = AvatarOverlay(
        ws_worker=wk,
        config_path=cp,
        default_pose=pose0,
        allow_assistant_peek=bool(vc.get("allow_assistant_peek", True)),
        **kw,
    )
    del cfg, ac, wc, ov, vc, kw
    o.show()
    gc.collect()
    _trim_process_working_set()
    wk.start()
    try:
        return int(app.exec())
    finally:
        if o._quitting:
            o._terminate_chat_window(quit_warm_host=True)
        wk.stop()


if __name__ == "__main__":
    raise SystemExit(main())
