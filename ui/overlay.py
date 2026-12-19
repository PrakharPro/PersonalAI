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
    QRadialGradient,
)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

import ui.protocol as _proto
from ui.protocol import (
    CHAT_WINDOW_TITLE,
    WORKBENCH_WINDOW_TITLE,
    DEFAULT_OUTFIT,
    DEFAULT_PERSONALITY,
    OVERLAY_WINDOW_TITLE,
    PERSONALITY_LABELS,
    VALID_PERSONALITIES,
    VALID_POSES,
    decode_message,
    encode_message,
    is_valid_personality,
    is_valid_pose,
    msg_avatar_clicked,
    msg_avatar_moved,
    msg_avatar_poked,
    msg_avatar_touched,
    msg_bubble_action_click,
    msg_hello,
    msg_quick_reply,
    msg_quit_app,
    msg_request_outfit,
    msg_request_personality,
    msg_request_pose,
    msg_set_contract,
    msg_toggle_privacy_mode,
    msg_toggle_screen_peek,
    msg_toggle_snark_lock,
    msg_trigger_test_bubble,
    normalize_props,
    sanitize_outfit_id,
)
from ui.ws_lite import LiteWebSocketClient, WsClosed

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
DEFAULT_MANIFEST_PATH = PROJECT_ROOT / "assets" / "kiri" / "manifest.json"
DEFAULT_PREFS_PATH = PROJECT_ROOT / "data" / "overlay_prefs.json"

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
        return bool(winsound.PlaySound(str(wav_path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT))
    except Exception:
        return False


def classify_edge(x: int, y: int, w: int, h: int, avail_rect: tuple[int, int, int, int], *, margin: int = 48) -> str:
    vx, vy, vw, vh = avail_rect
    left, right, top, bottom = x <= vx + margin, (x + w) >= (vx + vw - margin), y <= vy + margin, (y + h) >= (vy + vh - margin)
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
    _LONG_PTR, _HWND = ctypes.c_ssize_t, ctypes.c_void_p
    for fn, args, res in (
        ("GetWindowLongPtrW", [_HWND, ctypes.c_int], _LONG_PTR),
        ("SetWindowLongPtrW", [_HWND, ctypes.c_int, _LONG_PTR], _LONG_PTR),
        ("SetWindowPos", [_HWND, _HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint], ctypes.c_int),
        ("RegisterHotKey", [_HWND, ctypes.c_int, wt.UINT, wt.UINT], wt.BOOL),
        ("UnregisterHotKey", [_HWND, ctypes.c_int], wt.BOOL),
        ("FindWindowW", [wt.LPCWSTR, wt.LPCWSTR], _HWND),
        ("ShowWindow", [_HWND, ctypes.c_int], wt.BOOL),
        ("SetForegroundWindow", [_HWND], wt.BOOL),
    ):
        f = getattr(_user32, fn)
        f.argtypes, f.restype = args, res
else:  # pragma: no cover
    _user32 = None

_gdi32_cache: Any = None
_k32_cache: Any = None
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


def phys_rect_to_dip(rect_phys: Any, mon_rc_phys: Any, screen_geo_dip: tuple[int, int, int, int], dpr: float) -> tuple[float, float, float, float]:
    scale = max(0.5, float(dpr))
    sx, sy, _sw, _sh = screen_geo_dip
    px0, py0, px1, py1 = (int(rect_phys[0]), int(rect_phys[1]), int(rect_phys[2]), int(rect_phys[3]))
    mx0, my0 = int(mon_rc_phys[0]), int(mon_rc_phys[1])
    return (sx + (px0 - mx0) / scale, sy + (py0 - my0) / scale, max(0.0, (px1 - px0) / scale), max(0.0, (py1 - py0) / scale))


def compute_spatial_target(
    requested_mode: str, *, avatar_size: tuple[int, int], avail_rect: tuple[int, int, int, int],
    win_rect_dip: tuple[float, float, float, float] | None = None, is_maximized: bool = False,
    is_shell: bool = False, custom_offset: tuple[int, int] | None = None, margin_right: int = 16,
    margin_bottom: int = 0, hovered: bool = False, idle_s: float = 0.0, auto_perch: bool = True,
) -> tuple[str, int, int, float]:
    aw, ah = max(1, int(avatar_size[0])), max(1, int(avatar_size[1]))
    vx, vy, vw, vh = avail_rect
    max_x, max_y = max(vx, vx + vw - aw), max(vy, vy + vh - ah)
    if requested_mode == "free_pinned" and custom_offset is not None:
        return ("free_pinned", max(vx, min(vx + int(custom_offset[0]), max_x)), max(vy, min(vy + int(custom_offset[1]), max_y)), 0.0)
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
    if mode == "perched_window" and win_rect_dip is not None and not is_shell and win_rect_dip[2] >= 240.0 and (win_rect_dip[1] - vy) >= 96.0:
        wx, wy, ww, _ = win_rect_dip
        cap_lim = wx + ww - _CAPTION_EXCLUSION_DIP - aw
        raw_x = wx + (ww * 0.68) - (aw * 0.5)
        px = max(wx + 8.0, min(raw_x, cap_lim)) if cap_lim >= wx + 8.0 else max(wx + 4.0, min(raw_x, wx + ww - _CAPTION_EXCLUSION_DIP))
        return ("perched_window", int(round(max(float(vx), min(px, float(max_x))))), int(round(max(float(vy), min(wy - ah + 2.0, float(max_y))))), 0.0)
    if mode == "edge_peek":
        px = max(vx, max_x - 4) if hovered else max(vx, vx + vw - int(round(aw * 0.38)))
        return ("edge_peek", int(px), max(vy + 48, min(max_y - 24, int(round(vy + vh * 0.35)))), 0.0 if hovered else -12.0)
    if mode == "free_pinned" and custom_offset is not None:
        return ("free_pinned", max(vx, min(vx + int(custom_offset[0]), max_x)), max(vy, min(vy + int(custom_offset[1]), max_y)), 0.0)
    return ("taskbar_dock", max(vx, min(vx + vw - aw - int(margin_right), max_x)), max(vy, min(vy + vh - ah - int(margin_bottom), max_y)), 0.0)


def _load_manifest_pose_layers(manifest_path: Path, pose: str) -> dict[str, Any] | None:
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
        items = [(r, str(raw_layers[r])) for r in ("hair_back", "torso", "base", "head_base", "eye_sclera", "iris_pair", "eyelid_closed", "mouth_brow", "hair_front") if raw_layers.get(r)]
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
        pm.setDevicePixelRatio(2.0)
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

        dwm: Any = None
        try:
            dwm = ctypes.WinDLL("dwmapi")
            dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
            dwm.DwmGetWindowAttribute.restype = ctypes.c_long
        except Exception:
            dwm = None

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes, k32.OpenProcess.restype = [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wt.BOOL
        k32.CloseHandle.argtypes, k32.CloseHandle.restype = [wt.HANDLE], wt.BOOL

        target_str = str(title)
        found: list[int] = []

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
                if dwm.DwmGetWindowAttribute(wt.HWND(hwnd), wt.DWORD(14), ctypes.byref(cloaked), wt.DWORD(ctypes.sizeof(cloaked))) == 0 and cloaked.value != 0:
                    return True
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if target_pid is not None:
                if int(pid.value) != int(target_pid):
                    return True
            else:
                handle = k32.OpenProcess(0x1000, False, int(pid.value))
                if handle:
                    try:
                        blen = wt.DWORD(1024)
                        bbuf = ctypes.create_unicode_buffer(blen.value)
                        if k32.QueryFullProcessImageNameW(handle, 0, bbuf, ctypes.byref(blen)):
                            if Path(bbuf.value).name.lower() == "explorer.exe":
                                return True
                    finally:
                        k32.CloseHandle(handle)
            iconic = bool(u32.IsIconic(hwnd))
            if not iconic:
                rect = wt.RECT()
                if not u32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                if (rect.right - rect.left) < 200 or (rect.bottom - rect.top) < 150:
                    return True
            found.append(int(hwnd))
            return False

        u32.EnumWindows(_enum_cb, 0)
        if not found:
            return False
        hwnd = found[0]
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
                        sig_map = {"sync": self.sync_received, "set_pose": self.pose_received, "set_props": self.props_received, "set_visibility": self.visibility_received, "show_bubble": self.bubble_show_received, "clear_bubble": self.bubble_clear_received, "set_outfit": self.outfit_received, "set_personality": self.personality_received}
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
                            "voice_state",
                            "set_overlay_compact",
                            "set_trust_mode",
                            "subagent_update",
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
    avatar_rect: tuple[int, int, int, int], avail_rect: tuple[int, int, int, int],
    bubble_size: tuple[int, int], *, gap_px: int = 8, edge_padding: int = 6,
) -> tuple[int, int, int]:
    ax, ay, aw, _ = avatar_rect
    vx, vy, vw, vh = avail_rect
    bw, bh = bubble_size
    min_x, min_y = vx + edge_padding, vy + edge_padding
    x = max(min_x, min((ax + aw) - bw, max(min_x, vx + vw - bw - edge_padding)))
    y = max(min_y, min(ay - bh - gap_px, max(min_y, vy + vh - bh - edge_padding)))
    tail_x = max(18, min(ax + (aw // 2) - x, max(18, bw - 18)))
    return int(x), int(y), int(tail_x)


def _render_bubble_text_win32(text: str, max_logical_width: int, *, font_px: int = 12, dpr: int = 2) -> tuple[QPixmap, int, int]:
    global _gdi32_cache
    if sys.platform != "win32" or _user32 is None:  # pragma: no cover
        from PySide6.QtGui import QFont, QFontMetrics
        font = QFont("Segoe UI", 9)
        rect = QFontMetrics(font).boundingRect(QRect(0, 0, max_logical_width, 400), Qt.TextFlag.TextWordWrap, text)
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
    if _gdi32_cache is None:
        gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        class _BMI(ctypes.Structure):
            _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]
        _user32.DrawTextW.argtypes, _user32.DrawTextW.restype = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT], ctypes.c_int
        for fn, args, res in (("CreateCompatibleDC", [wt.HDC], wt.HDC), ("CreateDIBSection", [wt.HDC, ctypes.POINTER(_BMI), wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD], wt.HBITMAP), ("CreateFontW", [ctypes.c_int] * 5 + [wt.DWORD] * 8 + [wt.LPCWSTR], wt.HFONT), ("SelectObject", [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ), ("DeleteObject", [wt.HGDIOBJ], wt.BOOL), ("DeleteDC", [wt.HDC], wt.BOOL), ("SetBkMode", [wt.HDC, ctypes.c_int], ctypes.c_int), ("SetTextColor", [wt.HDC, wt.COLORREF], wt.COLORREF)):
            f = getattr(gdi, fn)
            f.argtypes, f.restype = args, res
        _gdi32_cache = (gdi, _BMI)
    gdi, bmi_cls = _gdi32_cache
    scale = max(1, int(dpr))
    max_px_w = max(40, int(max_logical_width) * scale)
    hdc = gdi.CreateCompatibleDC(None)
    if not hdc:
        raise RuntimeError("CreateCompatibleDC failed")
    hfont = old_font = hbmp = old_bmp = None
    try:
        hfont = gdi.CreateFontW(-int(font_px) * scale, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, "Segoe UI")
        old_font = gdi.SelectObject(hdc, hfont)
        measure_rc = wt.RECT(0, 0, max_px_w, 800 * scale)
        _user32.DrawTextW(hdc, text, -1, ctypes.byref(measure_rc), 0x0C10)
        tw, th = max(1, min(max_px_w, int(measure_rc.right))), max(1, int(measure_rc.bottom))
        bmi = bmi_cls(ctypes.sizeof(bmi_cls), tw, -th, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        hbmp = gdi.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            raise RuntimeError("CreateDIBSection failed")
        old_bmp = gdi.SelectObject(hdc, hbmp)
        gdi.SetBkMode(hdc, 1)
        gdi.SetTextColor(hdc, 0x00FFFFFF)
        draw_rc = wt.RECT(0, 0, tw, th)
        _user32.DrawTextW(hdc, text, -1, ctypes.byref(draw_rc), 0x0810)
        raw = ctypes.string_at(bits.value, tw * th * 4)
    finally:
        if old_bmp is not None:
            gdi.SelectObject(hdc, old_bmp)
        if hbmp:
            gdi.DeleteObject(hbmp)
        if old_font is not None:
            gdi.SelectObject(hdc, old_font)
        if hfont:
            gdi.DeleteObject(hfont)
        gdi.DeleteDC(hdc)
    alpha_img = QImage(raw[1::4], tw, th, tw, QImage.Format.Format_Alpha8)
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
    action_clicked = Signal(dict)

    _TAIL_HEIGHT, _PAD_X, _PAD_Y, _RADIUS, _COPY_BTN_SIZE, _COPY_BTN_GAP = 7, 12, 9, 10, 20, 6
    _ACTION_ROW_H = 26

    def __init__(self, *, max_width: int = 240, fade_in_ms: int = 160, fade_out_ms: int = 240, gap_px: int = 8, fps: int = 30, click_through_full: bool = False) -> None:
        super().__init__(None)
        self._max_width, self._fade_in_ms, self._fade_out_ms, self._gap_px = max(140, int(max_width)), max(0, int(fade_in_ms)), max(0, int(fade_out_ms)), max(2, int(gap_px))
        self._click_through_full = bool(click_through_full)
        self.setWindowTitle(OVERLAY_WINDOW_TITLE)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self._text_pixmap = None
        self._text, self._mood, self._opacity, self._tail_x = "", "chill", 0.0, 120
        self._actions: list[dict[str, str]] = []
        self._action_rects: list[tuple[QRect, dict[str, str]]] = []
        self._hold_ms = self._rem_ms = 0
        self._hold_ms = 5500
        self._hold_ts = self._phase_ts = 0.0
        self._hovered = self._hover_copy = self._copied_feedback = self._menu_open = False
        self._phase = "idle"
        self._fade_timer, self._hold_timer, self._copied_timer = QTimer(self), QTimer(self), QTimer(self)
        self._fade_timer.setInterval(max(16, int(round(1000 / max(1, int(fps))))))
        self._fade_timer.timeout.connect(self._on_fade_tick)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.timeout.connect(self._start_fade_out)
        self._copied_timer.setSingleShot(True)
        self._copied_timer.timeout.connect(lambda: (setattr(self, "_copied_feedback", False), self.update() if self.isVisible() else None))
        self.set_click_through(self._click_through_full)

    def set_click_through(self, full: bool) -> None:
        self._click_through_full = bool(full)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, self._click_through_full)
        if self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)

    def _copy_btn_rect(self) -> QRect:
        return QRect(max(self._PAD_X, self.width() - self._PAD_X - self._COPY_BTN_SIZE + 2), max(4, self._PAD_Y - 1), self._COPY_BTN_SIZE, self._COPY_BTN_SIZE)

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
            x, y, self._tail_x = clamp_bubble_position(avatar_rect, avail_rect, (self.width(), self.height()), gap_px=self._gap_px)
            self.move(x, y)

    def show_message(self, *, text: str, mood: str, duration_ms: int, avatar_rect: tuple[int, int, int, int], avail_rect: tuple[int, int, int, int], actions: list[dict[str, str]] | None = None) -> None:
        clean = text.strip()
        if not clean:
            return
        for t in (self._fade_timer, self._hold_timer, self._copied_timer):
            t.stop()
        self._copied_feedback = self._hover_copy = False
        self._rem_ms = 0
        self._actions = [dict(a) for a in (actions or []) if isinstance(a, dict) and str(a.get("label") or "").strip()][:3]
        self._action_rects = []
        self._text_pixmap, tw, th = _render_bubble_text_win32(clean, max(80, self._max_width - self._PAD_X * 2 - self._COPY_BTN_SIZE - self._COPY_BTN_GAP))
        self._text, self._mood, self._hold_ms = clean, mood if is_valid_pose(mood) else "chill", max(500, int(duration_ms))
        extra_h = (self._ACTION_ROW_H + 4) if self._actions else 0
        box_w = max(96, min(self._max_width, tw + self._PAD_X * 2 + self._COPY_BTN_SIZE + self._COPY_BTN_GAP + 2))
        if self._actions:
            box_w = max(box_w, min(self._max_width, 196))
        box_h = max(34, max(th, self._COPY_BTN_SIZE) + self._PAD_Y * 2 + self._TAIL_HEIGHT + extra_h)
        self.resize(box_w, box_h)
        self.reposition(avatar_rect, avail_rect)
        if self._fade_in_ms <= 0:
            self._opacity, self._phase = 1.0, "hold"
            self.show()
            _apply_overlay_ex_styles(int(self.winId()), click_through_full=self._click_through_full)
            self.update()
            self._start_hold_timer(self._hold_ms) if not self._hovered else setattr(self, "_rem_ms", self._hold_ms)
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
        self._hovered = self._hover_copy = self._copied_feedback = False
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
                self._start_hold_timer(self._hold_ms) if (not self._hovered and not self._menu_open) else setattr(self, "_rem_ms", self._hold_ms)
        elif self._phase == "fade_out":
            if self._hovered or self._menu_open:
                self._fade_timer.stop()
                self._opacity, self._phase, self._rem_ms = 1.0, "hold", max(self._rem_ms, 1500)
                self.update()
                return
            t = min(1.0, em / max(1.0, float(self._fade_out_ms)))
            self._opacity = max(0.0, 1.0 - t ** 2)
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
        self._hovered = self._hover_copy = False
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
        over = self._copy_btn_rect().contains(pos)
        if over != self._hover_copy:
            self._hover_copy = over
            self.setCursor(Qt.CursorShape.PointingHandCursor) if over else self.unsetCursor()
            self.setToolTip(("Copied!" if self._copied_feedback else "Copy message") if over else "")
            self.update()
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
            if self._copy_btn_rect().contains(pt):
                self.copy_text()
                self.setToolTip("Copied!")
                event.accept()
                return
        if event.button() == Qt.MouseButton.RightButton and self._text:
            self._menu_open = True
            self._hold_timer.stop()
            menu = QMenu(self)
            c_act, ch_act = menu.addAction("Copy Message"), menu.addAction("Open Chat Window...")
            menu.addSeparator()
            d_act = menu.addAction("Dismiss")
            chosen = menu.exec(event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self.mapToGlobal(QPoint(0, 0)))
            self._menu_open = False
            if chosen == c_act:
                self.copy_text()
            elif chosen == ch_act:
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
        tx = float(max(16, min(self._tail_x, self.width() - 16)))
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
        mr, mg, mb = _MOOD_BORDER_COLORS.get(self._mood, (110, 140, 175))
        p.setBrush(QColor(24, 26, 32, 232))
        p.setPen(QPen(QColor(mr, mg, mb, 170), 1.0))
        p.drawPath(path)
        p.drawPixmap(self._PAD_X, self._PAD_Y, self._text_pixmap)
        if self._actions and not self._click_through_full:
            self._action_rects = []
            py = int(bh) - self._ACTION_ROW_H - 4
            px = self._PAD_X
            for act in self._actions:
                lbl = str(act.get("label") or "")[:18]
                pw = max(54, min(110, len(lbl) * 6 + 16))
                if px + pw > self.width() - self._PAD_X:
                    break
                rc_a = QRect(px, py, pw, 20)
                self._action_rects.append((rc_a, act))
                p.setBrush(QColor(124, 108, 255, 52))
                p.setPen(QPen(QColor(124, 108, 255, 190), 1.0))
                p.drawRoundedRect(QRectF(rc_a), 9.0, 9.0)
                p.setPen(QColor(238, 242, 255, 245))
                p.drawText(rc_a, Qt.AlignmentFlag.AlignCenter, lbl)
                px += pw + 6
        if not self._click_through_full:
            rc = self._copy_btn_rect()
            bg, bd, fg = ((27, 51, 38, 225), (105, 195, 145, 220), (105, 195, 145, 255)) if self._copied_feedback else (
                ((47, 53, 66, 230), (95, 165, 225, 220), (238, 241, 246, 255)) if self._hover_copy else (
                    ((34, 38, 48, 200), (68, 76, 92, 180), (203, 211, 225, 225)) if self._hovered else ((30, 34, 42, 130), (62, 70, 84, 110), (174, 184, 200, 165))))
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


class AvatarOverlay(QWidget):
    """Frameless transparent Option A 2.5D puppet overlay (adaptive 30/10/0 FPS scheduler)."""

    def __init__(
        self, *, ws_worker: WsClientWorker, config_path: Path | None = None, logical_size: int = 128,
        margin_right: int = 16, margin_bottom: int = 0, transition_ms: int = 220, transition_fps: int = 30,
        default_pose: str = "chill", click_through_mode: str = "alpha", bubble_max_width: int = 240,
        bubble_duration_ms: int = 5500, bubble_fade_in_ms: int = 160, bubble_fade_out_ms: int = 240,
        bubble_gap_px: int = 8, quick_reply_hotkey: str = "ctrl+alt+space", quick_reply_width: int = 310,
        chat_window_hotkey: str = "ctrl+alt+c", blink_enabled: bool = True, blink_min_interval_ms: int = 5000,
        blink_max_interval_ms: int = 10000, blink_duration_ms: int = 130, sfx_enabled: bool = True,
        allow_assistant_peek: bool = True, prefs_path: Path | None = None, idle_seconds_provider: Any = None,
        cursor_pos_provider: Any = None, clock: Any = None, manifest_path: Path | None = None, auto_perch: bool = True,
    ) -> None:
        super().__init__(None)
        self._ws_worker = ws_worker
        self._config_path = Path(config_path).resolve() if config_path else (PROJECT_ROOT / "plugins.toml")
        self._prefs_path = Path(prefs_path).resolve() if prefs_path else DEFAULT_PREFS_PATH
        self._manifest_path = Path(manifest_path).resolve() if manifest_path else DEFAULT_MANIFEST_PATH
        self._idle_seconds_provider = idle_seconds_provider or get_desktop_idle_seconds
        self._clock = clock or time.monotonic
        self._cursor_pos_provider = cursor_pos_provider or (lambda: (self.cursor().pos().x(), self.cursor().pos().y()))
        self._viewer_proc = self._chat_proc = self._quick_reply = self._bubble = self._pending_bubble = None
        self._last_bubble_text = ""
        self._logical_size, self._margin_right, self._margin_bottom = max(48, int(logical_size)), int(margin_right), int(margin_bottom)
        self._default_transition_ms, self._transition_fps = max(0, int(transition_ms)), max(1, int(transition_fps))
        self._click_through_mode = "full" if click_through_mode == "full" else "alpha"
        self._bubble_max_width, self._default_bubble_duration_ms = max(140, int(bubble_max_width)), max(500, int(bubble_duration_ms))
        self._bubble_fade_in_ms, self._bubble_fade_out_ms, self._bubble_gap_px = max(0, int(bubble_fade_in_ms)), max(0, int(bubble_fade_out_ms)), max(2, int(bubble_gap_px))
        self._pose = default_pose if is_valid_pose(default_pose) else "chill"
        self._manual_hidden = self._fullscreen_hidden = self._quitting = self._snark_locked = self._auto_grounded = self._privacy_mode = False
        self._voice_state: str = "idle"
        self._voice_level: float = 0.0
        self._active_subagents: int = 0
        self._compact_mode: bool = False
        self._trust_mode: str = "full_auto"
        self._workbench_url: str = os.environ.get("DESKTOP_FRIEND_WORKBENCH_URL", "http://127.0.0.1:8768")
        self.setAcceptDrops(True)
        self._allow_assistant_peek = bool(allow_assistant_peek)
        self._active_contract_goal = None
        self._quick_reply_hotkey, self._quick_reply_width, self._chat_window_hotkey = str(quick_reply_hotkey), max(240, int(quick_reply_width)), str(chat_window_hotkey)
        self._hotkey_registered, self._hotkey_id, self._chat_hotkey_registered, self._chat_hotkey_id = False, 0xDF01, False, 0xDF02
        prefs = _load_overlay_prefs(self._prefs_path)
        ro = prefs.get("custom_offset")
        self._custom_offset = (int(ro[0]), int(ro[1])) if isinstance(ro, (list, tuple)) and len(ro) == 2 else None
        self._sfx_enabled, self._auto_perch = bool(prefs.get("sfx_enabled", sfx_enabled)), bool(prefs.get("auto_perch", auto_perch))
        self._blink_enabled, self._blink_min_ms = bool(blink_enabled), max(500, int(blink_min_interval_ms))
        self._blink_max_ms, self._blink_duration_ms = max(self._blink_min_ms, int(blink_max_interval_ms)), max(50, int(blink_duration_ms))
        self._is_blinking, self._blink_stage = False, "open"
        self._active_props, self._prop_pixmaps = [], {}
        self._breath_period_ms, self._breath_phase, self._cadence_bpm, self._effective_cadence_bpm, self._cadence_phase = 4048, 0.0, 0, 0, 0.0
        self._tint_name, self._tint_hex, self._tint_alpha, self._lamp_mode, self._posture_hint, self._tinkering_active = "daylight_neutral", "#000000", 0.0, "off", "normal", False
        self._shadow_pixmap = self._tp_pm = self._tp_key = None
        self._tp_alpha = 0.0
        self._ml_cache = _load_manifest_pose_layers(self._manifest_path, self._pose)
        now0 = float(self._clock())
        self._paint_count, self._anim_fps, self._last_tick_ts, self._last_cursor_move_ts, self._show_idle_base = 0, 0, now0, now0, 0.0
        self._lp_pos, self._prox, self._c_lean, self._c_iris, self._hovered = None, False, 0.0, (0.0, 0.0), False
        self._spatial_mode = "free_pinned" if self._custom_offset is not None else "taskbar_dock"
        self._requested_spatial_mode = "free_pinned" if self._custom_offset is not None else "auto"
        self._win_rect_dip, self._win_is_maximized, self._win_is_shell, self._spatial_tilt_deg = None, False, False, 0.0
        self._se_on, self._se_s, self._se_t, self._se_ts, self._se_d = False, (0, 0), (0, 0), 0.0, 0.25
        self._lc_sample, self._dodge_offset_x, self._d_until, self._d_yield, self._dodge_restore_timer = None, 0, 0.0, False, None
        self._press_gpos = self._press_wpos = self._drag_visual_pixmap = None
        self._last_drag_x, self._dragging, self._drag_tilt_deg = 0, False, 0.0
        self._drag_samples, self._poke_timestamps, self._pat_samples = deque(maxlen=4), deque(maxlen=16), deque(maxlen=24)
        self._physics_active, self._phys_x, self._phys_y, self._vx, self._vy, self._bounced = False, 0.0, 0.0, 0.0, 0.0, False
        self._recoil_active, self._recoil_ts, self._recoil_dur = False, 0.0, 0.15
        self._recoil_dx = self._recoil_tilt = self._rp_dx = self._rp_tilt = 0.0
        self._recoil_sx = self._recoil_scale_y = self._rp_sx = self._rp_sy = 1.0
        self._last_recoil_seq = 0
        self._last_pat_ts, self._pat_active, self._pat_until, self._pat_lean = -100.0, False, 0.0, 0.0
        self._tickle_samples, self._last_tickle_ts, self._tickle_active, self._tickle_ts, self._tickle_until, self._tickle_tilt = deque(maxlen=24), -100.0, False, 0.0, 0.0, 0.0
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
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setFixedSize(self._logical_w, self._logical_h)
        self._current_pixmap = self._load_pose_pixmap(self._pose)
        self._blink_path = self._resolve_blink_path(self._pose)
        self._has_blink_asset = self._blink_path.is_file()
        self._blink_pixmap = None
        self._prev_pixmap = self._next_pixmap = None
        self._anim_progress, self._anim_start_ts, self._anim_duration_s = 1.0, 0.0, 0.22
        iv = max(16, int(round(1000 / max(1, int(transition_fps)))))
        self._tier3_interval_ms, self._tier2_interval_ms = iv, 100
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(iv)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._blink_wait_timer, self._blink_close_timer = QTimer(self), QTimer(self)
        for bt, bfn in ((self._blink_wait_timer, self._on_blink_start), (self._blink_close_timer, self._on_blink_stage_tick)):
            bt.setSingleShot(True)
            bt.timeout.connect(bfn)
        self._screen_connected = None
        if (app := QGuiApplication.instance()) is not None:
            app.primaryScreenChanged.connect(self._on_primary_screen_changed)
        self._hook_primary_screen(QGuiApplication.primaryScreen())
        self.reanchor()
        self._tray = self._create_tray_icon()
        for sig, slot in (
            (self._ws_worker.connected, lambda: (self._status_action.setText("Status: Connected"), self._tray.setToolTip("Desktop Friend (Connected)"))),
            (self._ws_worker.disconnected, lambda: (self._status_action.setText("Status: Reconnecting..."), self._tray.setToolTip("Desktop Friend (Reconnecting...)"))),
            (self._ws_worker.sync_received, self._on_sync_msg),
            (self._ws_worker.pose_received, lambda m: self.set_pose(str(m.get("pose", "")), transition_ms=int(m.get("transition_ms", self._default_transition_ms)))),
            (self._ws_worker.props_received, lambda m: self.set_props(m["props"]) if isinstance(m.get("props"), list) else None),
            (self._ws_worker.visibility_received, self._on_visibility_msg),
            (self._ws_worker.bubble_show_received, self._on_bubble_show_msg),
            (self._ws_worker.bubble_clear_received, lambda _m: self._clear_bubble()),
            (self._ws_worker.outfit_received, self._on_outfit_msg),
            (self._ws_worker.personality_received, self._on_personality_msg),
            (self._ws_worker.v2_msg_received, self._on_v2_msg),
            (self._ws_worker.shutdown_received, self._shutdown_local),
        ):
            sig.connect(slot)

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
        if (nw, nh) != (self._logical_w, self._logical_h):
            self._logical_w, self._logical_h = nw, nh
            self.setFixedSize(self._logical_w, self._logical_h)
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

    def _scale_pixmap_if_needed(self, pm: QPixmap) -> QPixmap:
        max_w, max_h = self._logical_w * 2, self._logical_h * 2
        if pm.width() > max_w or pm.height() > max_h:
            pm = pm.scaled(max_w, max_h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        pm.setDevicePixelRatio(2.0)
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
        pm = QPixmap(self._logical_w * 2, self._logical_h * 2)
        pm.fill(Qt.GlobalColor.transparent)
        pm.setDevicePixelRatio(2.0)
        return pm

    def _load_opt_pixmap(self, path: Path) -> QPixmap | None:
        if not path.is_file():
            return None
        pm = QPixmap(str(path))
        if pm.isNull():
            return None
        return self._scale_pixmap_if_needed(pm)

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
        self._hook_primary_screen(screen)
        self.reanchor()

    def _screen_available_rect(self) -> tuple[int, int, int, int]:
        scr = self.screen() or QGuiApplication.primaryScreen()
        if scr is None:
            return (0, 0, 1920, 1080)
        a = scr.availableGeometry()
        return (a.x(), a.y(), a.width(), a.height())

    def _emit_spatial_event(self, event_name: str, *, x: int | None = None, y: int | None = None, edge: str = "") -> None:
        fn = getattr(_proto, "msg_avatar_spatial_event", None)
        ax, ay = (self.x() if x is None else int(x)), (self.y() if y is None else int(y))
        self._ws_worker.send(fn(event=event_name, x=ax, y=ay, edge=edge) if callable(fn) else {"type": "avatar_spatial_event", "event": str(event_name), "x": ax, "y": ay, "edge": str(edge), "ts": time.time()})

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
        req = "free_pinned" if (self._custom_offset is not None and (self._requested_spatial_mode == "free_pinned" or not self._auto_perch)) else self._requested_spatial_mode
        eff, tx, ty, tilt = compute_spatial_target(req, avatar_size=(self.width(), self.height()), avail_rect=avail, win_rect_dip=self._win_rect_dip, is_maximized=self._win_is_maximized, is_shell=self._win_is_shell, custom_offset=self._custom_offset, margin_right=self._margin_right, margin_bottom=self._margin_bottom, hovered=self._hovered, idle_s=idle_s, auto_perch=self._auto_perch)
        if eff == "perched_window" and self._dodge_offset_x:
            tx = max(avail[0], min(tx + self._dodge_offset_x, avail[0] + avail[2] - self.width()))
        self._spatial_mode, self._spatial_tilt_deg = eff, tilt
        if eff != "taskbar_dock" or self._custom_offset is not None:
            self._walked_x = None
        if eff != prev_mode:
            self._stop_walking(schedule_next=True, now=float(self._clock()))
            if self.isVisible() and eff in ("perched_window", "edge_peek", "taskbar_dock"):
                self._emit_spatial_event({"perched_window": "perched", "edge_peek": "peeking", "taskbar_dock": "docked"}[eff], x=tx, y=ty)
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
        scr = self.screen() or QGuiApplication.primaryScreen()
        if scr is None:
            return
        a = scr.availableGeometry()
        if self._win_rect_dip is not None and self._auto_perch and self._requested_spatial_mode != "free_pinned" and self._spatial_mode != "free_pinned":
            self._apply_spatial_placement(animate=False)
            return
        if self._custom_offset is not None:
            x = max(a.left(), min(a.x() + self._custom_offset[0], max(a.left(), a.right() - self.width() + 1)))
            y = max(a.top(), min(a.y() + self._custom_offset[1], max(a.top(), a.bottom() - self.height() + 1)))
        elif self._walked_x is not None and self._spatial_mode == "taskbar_dock":
            x = max(a.left(), min(self._walked_x, max(a.left(), a.right() - self.width() + 1)))
            y = a.bottom() - self.height() + 1 - self._margin_bottom
        else:
            x, y = a.right() - self.width() + 1 - self._margin_right, a.bottom() - self.height() + 1 - self._margin_bottom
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
        for flag_attr, hid, spec in (("_hotkey_registered", self._hotkey_id, self._quick_reply_hotkey), ("_chat_hotkey_registered", self._chat_hotkey_id, self._chat_window_hotkey)):
            if not getattr(self, flag_attr) and (parsed := parse_win32_hotkey(spec)) is not None:
                if _user32.RegisterHotKey(ctypes.c_void_p(hwnd), hid, parsed[0], parsed[1]):
                    setattr(self, flag_attr, True)

    def _unregister_hotkey(self) -> None:
        if sys.platform != "win32" or _user32 is None:
            return
        hwnd = int(self.winId())
        for flag_attr, hid in (("_hotkey_registered", self._hotkey_id), ("_chat_hotkey_registered", self._chat_hotkey_id)):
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
        if self._spatial_mode == "edge_peek":
            self._apply_spatial_placement(animate=True)
        self._schedule_next_blink()
        self._update_scheduler(now=now)
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hovered = self._prox = False
        self._c_lean, self._c_iris = 0.0, (0.0, 0.0)
        if self._spatial_mode == "edge_peek":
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
                    if wp == self._hotkey_id and not self._fullscreen_hidden and not self._manual_hidden:
                        self.toggle_quick_reply()
                        return True, 0
                    if wp == self._chat_hotkey_id and not self._fullscreen_hidden:
                        self.open_chat_window()
                        return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def set_click_through_mode(self, mode: str) -> None:
        self._click_through_mode = "full" if mode == "full" else "alpha"
        _apply_overlay_ex_styles(int(self.winId()), click_through_full=(self._click_through_mode == "full"))
        if self._bubble is not None:
            self._bubble.set_click_through(self._click_through_mode == "full")
        if hasattr(self, "_alpha_action"):
            self._alpha_action.setChecked(self._click_through_mode == "alpha")
            self._full_action.setChecked(self._click_through_mode == "full")

    def _can_blink(self) -> bool:
        return self._blink_enabled and not self._fullscreen_hidden and not self._manual_hidden and not self._dragging and self.isVisible() and (self._blink_pixmap is not None or self._has_blink_asset)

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
        if self._fullscreen_hidden or self._manual_hidden or self._dragging or not self.isVisible():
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
        if pose in getattr(self, "_pose_actions", {}):
            self._pose_actions[pose].setChecked(True)

        self._pause_blinking()
        target_pm = self._load_pose_pixmap(pose)
        self._blink_path = self._resolve_blink_path(pose)
        self._blink_pixmap = self._load_opt_pixmap(self._blink_path)
        self._has_blink_asset = self._blink_pixmap is not None
        self._ml_cache = _load_manifest_pose_layers(self._manifest_path, pose)
        self._tp_key = None
        dur_ms = self._default_transition_ms if transition_ms is None else max(0, int(transition_ms))
        if dur_ms <= 0 or not self.isVisible():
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
        self._sync_outfit_menu_checks()
        self.reload_sprites()

    def set_personality(self, personality_id: str) -> None:
        clean = str(personality_id or "").strip().lower()
        if not is_valid_personality(clean):
            return
        self._personality = clean
        if clean in getattr(self, "_personality_actions", {}):
            self._personality_actions[clean].setChecked(True)

    def set_avatar_scale(self, scale: float) -> None:
        clamped = max(0.6, min(1.5, float(scale)))
        if abs(clamped - self._avatar_scale) < 0.01:
            return
        self._avatar_scale = clamped
        for sc, act in getattr(self, "_scale_actions", {}).items():
            act.setChecked(abs(self._avatar_scale - sc) < 0.05)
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
        for p in norm:
            if p not in self._prop_pixmaps and (pm := self._load_opt_pixmap(ASSETS_DIR / "props" / f"{p}.png")) is not None:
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
        self._ml_cache = _load_manifest_pose_layers(self._manifest_path, self._pose)
        self._prop_pixmaps.clear()
        for p in self._active_props:
            if (pm := self._load_opt_pixmap(ASSETS_DIR / "props" / f"{p}.png")) is not None:
                self._prop_pixmaps[p] = pm
        if hasattr(self, "_outfit_menu"):
            self._rebuild_outfit_menu()
        self._tray.setIcon(self._build_tray_icon())
        if self.isVisible():
            self.update()
        self._schedule_next_blink()
        self._update_scheduler(now=float(self._clock()))

    def _trigger_recoil(self, *, dx: float = 0.0, scale_x: float = 1.0, scale_y: float = 1.0, tilt_deg: float = 0.0, duration_s: float = 0.16) -> None:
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
        avail = self._screen_available_rect()
        vx, _vy, vw, _vh = avail
        aw = self.width()
        if self._spatial_mode == "perched_window" and self._win_rect_dip is not None and not self._win_is_maximized and not self._win_is_shell:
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
        if not self._walk_enabled or self._dragging or self._physics_active or self._hovered or self._se_on:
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
        if self._dragging or self._physics_active or self._recoil_active or cross or self._se_on or self._pat_active or self._tickle_active or self._walk_state == "walking" or (self._prox and stat_s <= 1.2):
            self._effective_cadence_bpm = self._cadence_bpm
            return 30
        self._effective_cadence_bpm = self._cadence_bpm
        return 10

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
            self._blink_pixmap = self._shadow_pixmap = self._tp_pm = self._tp_key = None
            if prev != 0:
                QPixmapCache.clear()
                gc.collect()
                if self.isVisible():
                    self.update()
            return 0
        iv = self._tier3_interval_ms if fps >= 30 else self._tier2_interval_ms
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
        max_x, floor_y = float(max(vx0, vx0 + vw - aw)), float(max(vy0, vy0 + vh - ah - self._margin_bottom))
        if self._auto_perch and self._win_rect_dip is not None and not self._win_is_maximized and not self._win_is_shell:
            wx, wy, ww, _ = self._win_rect_dip
            if ww >= 240.0 and (wy - vy0) >= 96.0 and (wx <= self._phys_x + aw * 0.5 <= wx + ww - _CAPTION_EXCLUSION_DIP) and self._phys_y <= (wy - ah + 14.0):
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
            self.move(int(round(self._se_s[0] + (self._se_t[0] - self._se_s[0]) * e)), int(round(self._se_s[1] + (self._se_t[1] - self._se_s[1]) * e)))
            self._reposition_attachments()
            if t_e >= 1.0:
                self._se_on = False
        if self._recoil_active:
            t_r = min(1.0, (now - self._recoil_ts) / self._recoil_dur)
            if t_r >= 1.0:
                self._recoil_active, self._recoil_dx, self._recoil_sx, self._recoil_scale_y, self._recoil_tilt = False, 0.0, 1.0, 1.0, 0.0
            else:
                d = (1.0 - t_r) ** 2 * math.cos(t_r * math.pi * 0.75)
                self._recoil_dx, self._recoil_sx, self._recoil_scale_y, self._recoil_tilt = self._rp_dx * d, 1.0 + (self._rp_sx - 1.0) * d, 1.0 + (self._rp_sy - 1.0) * d, self._rp_tilt * d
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
        elif self._walk_enabled and now >= self._next_walk_ts:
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
        self._cadence_phase = (self._cadence_phase + 2.0 * math.pi * (self._effective_cadence_bpm / 60.0) * dt) % (2.0 * math.pi) if self._effective_cadence_bpm > 0 else 0.0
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

    def paintEvent(self, event: Any) -> None:
        del event
        self._paint_count += 1
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        if self._compact_mode:
            orb_d = min(w, h, 58.0)
            ox = (w - orb_d) * 0.5
            oy = h - orb_d - 4.0
            mr, mg, mb = _MOOD_BORDER_COLORS.get(self._pose, (124, 108, 255))
            if self._voice_state in ("speaking", "listening"):
                painter.setPen(QPen(QColor(124, 108, 255, 200), 3.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(QRectF(ox - 4.0, oy - 4.0, orb_d + 8.0, orb_d + 8.0))
            painter.setBrush(QColor(14, 18, 28, 238))
            painter.setPen(QPen(QColor(mr, mg, mb, 220), 2.0))
            painter.drawEllipse(QRectF(ox, oy, orb_d, orb_d))
            painter.setBrush(QColor(mr, mg, mb, 255))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(ox + orb_d * 0.34, oy + orb_d * 0.34, orb_d * 0.32, orb_d * 0.32))
            if self._active_subagents > 0:
                painter.setBrush(QColor(124, 108, 255, 240))
                brc = QRect(int(ox + orb_d - 16), int(oy - 2), 18, 18)
                painter.drawEllipse(brc)
                painter.setPen(QColor(255, 255, 255))
                painter.drawText(brc, Qt.AlignmentFlag.AlignCenter, str(min(9, self._active_subagents)))
            return
        if self._voice_state in ("speaking", "listening"):
            ring_col = QColor(124, 108, 255, 165) if self._voice_state == "speaking" else QColor(52, 211, 153, 165)
            painter.setPen(QPen(ring_col, 2.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QRectF(6.0, 6.0, w - 12.0, h - 12.0))
        if self._active_subagents > 0:
            painter.setBrush(QColor(124, 108, 255, 230))
            painter.setPen(Qt.PenStyle.NoPen)
            brc = QRect(max(0, int(w) - 24), 4, 20, 20)
            painter.drawEllipse(brc)
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(brc, Qt.AlignmentFlag.AlignCenter, str(min(9, self._active_subagents)))
        target = QRect(0, 0, self.width(), self.height())
        def _props(rc: QRect) -> None:
            for prop in self._active_props:
                if (pm := self._prop_pixmaps.get(prop)) is not None:
                    painter.drawPixmap(rc, pm)
        if self._dragging and self._drag_visual_pixmap is not None:
            painter.save()
            painter.translate(w * 0.5, h * 0.5)
            painter.rotate(self._drag_tilt_deg)
            painter.translate(-w * 0.5, -h * 0.5)
            painter.drawPixmap(target, self._drag_visual_pixmap)
            _props(target)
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
                painter.drawPixmap(QRectF(w * 0.5 + self._recoil_dx - sw * 0.5, h - 8.0, sw, 9.0), self._shadow_pixmap, QRectF(0.0, 0.0, 80.0, 14.0))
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
            _props(target)
        elif self._prev_pixmap is not None and self._next_pixmap is not None and self._anim_progress < 1.0:
            p = self._anim_progress
            shifted = target.translated(0, int(round((1.0 - p) * 3.0)))
            painter.setOpacity(1.0 - p)
            painter.drawPixmap(target, self._get_tinted_pixmap(self._prev_pixmap, is_blink=False))
            painter.setOpacity(p)
            painter.drawPixmap(shifted, self._get_tinted_pixmap(self._next_pixmap, is_blink=False))
            _props(shifted)
        else:
            show_pat = self._pat_active and self._blink_pixmap is not None
            blinking = bool((self._is_blinking or show_pat) and self._blink_pixmap is not None)
            if (pack := self._ml_cache):
                idx, idy = self._c_iris
                for e in pack["layers"]:
                    r, pm = e["role"], e["pixmap"]
                    if not ((r == "eyelid_closed" and not blinking) or (r in ("eye_sclera", "iris_pair") and blinking)):
                        painter.drawPixmap(target.translated(int(round(idx)), int(round(idy))) if r == "iris_pair" else target, pm)
            elif show_pat or (self._is_blinking and self._blink_stage == "closed" and self._blink_pixmap is not None):
                painter.drawPixmap(target, self._get_tinted_pixmap(self._blink_pixmap, is_blink=True))
            elif self._is_blinking and self._blink_stage in ("closing", "opening") and self._blink_pixmap is not None:
                painter.drawPixmap(target, self._get_tinted_pixmap(self._current_pixmap, is_blink=False))
                painter.setOpacity(0.45)
                painter.drawPixmap(target, self._get_tinted_pixmap(self._blink_pixmap, is_blink=True))
                painter.setOpacity(1.0)
            else:
                painter.drawPixmap(target, self._get_tinted_pixmap(self._current_pixmap, is_blink=False))
            _props(target)
        painter.restore()

    def apply_visibility(self, *, visible: bool, suspend_render: bool) -> None:
        if not visible or suspend_render:
            self._anim_timer.stop()
            self._anim_fps = self._effective_cadence_bpm = 0
            self._pause_blinking()
            self._clear_bubble()
            if self._quick_reply is not None and self._quick_reply.isVisible():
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
            speed, hvx = math.hypot(cursor_x - self._lc_sample[0], cursor_y - self._lc_sample[1]) / dt, (cursor_x - self._lc_sample[0]) / dt
        self._lc_sample = (cursor_x, cursor_y, cur)
        in_prox = dist_c < _CURSOR_PROXIMITY_DIP
        self._prox = in_prox
        if in_prox:
            nx_p, ny_p = max(-1.0, min(1.0, (cursor_x - cx) / _CURSOR_PROXIMITY_DIP)), max(-1.0, min(1.0, (cursor_y - cy) / _CURSOR_PROXIMITY_DIP))
            self._c_lean, self._c_iris = nx_p * 2.5, (nx_p * 2.5, ny_p * 1.5)
        else:
            self._c_lean, self._c_iris = 0.0, (0.0, 0.0)
        dodged = False
        if self._spatial_mode == "perched_window" and not self._dragging and not self._physics_active and self._press_gpos is None:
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
        return {"in_proximity": in_prox, "dist_box": dist_box, "speed": speed, "dodged": dodged, "dodge_offset_x": self._dodge_offset_x}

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
            self._ws_worker.send(fn(pat_count=1, duration_s=dur) if callable(fn) else {"type": "avatar_patted", "pat_count": 1, "duration_s": dur, "ts": time.time()})
            self._update_scheduler(now=cur)
            return True
        return False

    def mousePressEvent(self, event: Any) -> None:
        if self._click_through_mode == "full":
            event.ignore()
            return
        if event.button() == Qt.MouseButton.LeftButton:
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
            self._context_menu.popup(event.globalPosition().toPoint() if hasattr(event, "globalPosition") else QPoint(0, 0))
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
            lx, ly = (float(event.position().x()), float(event.position().y())) if hasattr(event, "position") else (float(gp.x() - self.x()), float(gp.y() - self.y()))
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
            odir = self._outfit_dir()
            drag_path = (odir / "surprised.png") if odir is not None else (ASSETS_DIR / "surprised.png")
            self._drag_visual_pixmap = self._load_opt_pixmap(drag_path) or self._load_pose_pixmap("exasperated")
            self._drag_tilt_deg = -6.0
            if self._quick_reply is not None and self._quick_reply.isVisible():
                self._quick_reply.dismiss()
            self._update_scheduler(now=now)
        scr = QGuiApplication.screenAt(gp) or self.screen() or QGuiApplication.primaryScreen()
        vx, vy, vw, vh = (scr.availableGeometry().x(), scr.availableGeometry().y(), scr.availableGeometry().width(), scr.availableGeometry().height()) if scr is not None else self._screen_available_rect()
        nx = max(vx, min(self._press_wpos.x() + dxt, max(vx, vx + vw - self.width())))
        ny = max(vy, min(self._press_wpos.y() + dyt, max(vy, vy + vh - self.height())))
        sdx, self._last_drag_x = gp.x() - self._last_drag_x, gp.x()
        if sdx:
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
            if self._auto_perch and self._win_rect_dip is not None and not self._win_is_maximized and not self._win_is_shell:
                wx, wy, ww, _ = self._win_rect_dip
                if ww >= 240.0 and (wy - avail[1]) >= 96.0 and abs(self.y() + self.height() - wy) <= 40.0 and (wx <= self.x() + self.width() * 0.5 <= wx + ww - _CAPTION_EXCLUSION_DIP):
                    self._custom_offset, self._requested_spatial_mode = None, "auto"
                    self._save_prefs()
                    self._apply_spatial_placement(animate=True)
                    self._trigger_recoil(scale_x=1.10, scale_y=0.90, duration_s=0.16)
                    play_micro_sfx("drop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
                    self._emit_spatial_event("perched", x=self.x(), y=self.y())
                    self._schedule_next_blink()
                    event.accept()
                    return
            if math.hypot(vx, vy) >= 220.0:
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
        base = self._current_pixmap if self._pose == "chill" else self._load_pose_pixmap("chill")
        if isinstance(self._outfit_meta, dict) and base.height() > base.width() * 1.2:
            raw_crop = self._outfit_meta.get("head_crop_rect")
            crop_rc = None
            if isinstance(raw_crop, (list, tuple)) and len(raw_crop) == 4:
                cx0, cy0, cw, ch = (float(raw_crop[0]), float(raw_crop[1]), float(raw_crop[2]), float(raw_crop[3]))
                if 0.0 <= cx0 <= 1.0 and 0.0 <= cy0 <= 1.0 and 0.0 < cw <= 1.0 and 0.0 < ch <= 1.0:
                    crop_rc = QRect(int(round(cx0 * base.width())), int(round(cy0 * base.height())), max(1, int(round(cw * base.width()))), max(1, int(round(ch * base.height()))))
                elif cw > 1.0 and ch > 1.0:
                    crop_rc = QRect(int(round(cx0)), int(round(cy0)), int(round(cw)), int(round(ch)))
            if crop_rc is None:
                side = min(base.width(), int(round(base.height() * 0.34)))
                crop_rc = QRect(max(0, (base.width() - side) // 2), max(0, int(round(base.height() * 0.02))), side, side)
            base = base.copy(crop_rc.intersected(base.rect()))
        return QIcon(base.scaled(32, 32, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def _sync_outfit_menu_checks(self) -> None:
        for oid, act in getattr(self, "_outfit_actions", {}).items():
            act.setChecked(oid == self._outfit)

    def _rebuild_outfit_menu(self) -> None:
        if not hasattr(self, "_outfit_menu"):
            return
        self._outfit_menu.clear()
        self._outfit_group = QActionGroup(self._outfit_menu)
        self._outfit_group.setExclusive(True)
        self._outfit_actions: dict[str, QAction] = {}
        outfits = self._available_outfits or discover_outfit_packs(ASSETS_DIR)
        for item in outfits:
            oid = sanitize_outfit_id(str(item.get("id", "")))
            label = str(item.get("label", oid.replace("_", " ").title())).strip()
            act = QAction(label, self._outfit_menu, checkable=True)
            act.setChecked(oid == self._outfit)
            act.triggered.connect(lambda checked=False, o=oid: self._on_tray_outfit(o))
            self._outfit_group.addAction(act)
            self._outfit_menu.addAction(act)
            self._outfit_actions[oid] = act

    def _create_tray_icon(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(self._build_tray_icon(), self)
        tray.setToolTip("Desktop Friend (Connecting...)")
        menu = QMenu()
        self._status_action = menu.addAction("Status: Connecting...")
        self._status_action.setEnabled(False)
        menu.addSeparator()
        self._quick_reply_action = menu.addAction("Quick Reply...", self.open_quick_reply)
        self._open_chat_action = menu.addAction("Open Chat Window...", self.open_chat_window)
        self._copy_last_action = menu.addAction("Copy Last Message", self.copy_last_bubble_text)
        self._copy_last_action.setEnabled(False)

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

        self._outfit_menu = menu.addMenu("Outfit")
        self._rebuild_outfit_menu()

        pers_menu = menu.addMenu("Personality")
        pers_group = QActionGroup(pers_menu)
        pers_group.setExclusive(True)
        self._personality_actions: dict[str, QAction] = {}
        for pid in VALID_PERSONALITIES:
            act = QAction(PERSONALITY_LABELS.get(pid, pid.title()), pers_menu, checkable=True)
            act.setChecked(pid == self._personality)
            act.triggered.connect(lambda checked=False, p=pid: self._on_tray_personality(p))
            pers_group.addAction(act)
            pers_menu.addAction(act)
            self._personality_actions[pid] = act

        scale_menu = menu.addMenu("Avatar Scale")
        scale_group = QActionGroup(scale_menu)
        scale_group.setExclusive(True)
        self._scale_actions: dict[float, QAction] = {}
        for label, sc in (("Compact (85%)", 0.85), ("Standard (100%)", 1.0), ("Large (125%)", 1.25)):
            act = QAction(label, scale_menu, checkable=True)
            act.setChecked(abs(self._avatar_scale - sc) < 0.05)
            act.triggered.connect(lambda checked=False, s=sc: self.set_avatar_scale(s))
            scale_group.addAction(act)
            scale_menu.addAction(act)
            self._scale_actions[sc] = act

        ct_menu = menu.addMenu("Click-Through Mode")
        ct_group = QActionGroup(ct_menu)
        ct_group.setExclusive(True)
        self._alpha_action = QAction("Alpha (Clickable Sprite)", ct_menu, checkable=True)
        self._full_action = QAction("Full Click-Through", ct_menu, checkable=True)
        self._alpha_action.setChecked(self._click_through_mode == "alpha")
        self._full_action.setChecked(self._click_through_mode == "full")
        self._alpha_action.triggered.connect(lambda: self.set_click_through_mode("alpha"))
        self._full_action.triggered.connect(lambda: self.set_click_through_mode("full"))
        for a in (self._alpha_action, self._full_action):
            ct_group.addAction(a)
            ct_menu.addAction(a)

        self._toggle_hide_action = menu.addAction("Hide Avatar", self._on_toggle_manual_hide)
        focus_menu = menu.addMenu("Focus Session")
        self._focus_status_action = focus_menu.addAction("Active: None")
        self._focus_status_action.setEnabled(False)
        focus_menu.addSeparator()
        for goal_label, keywords, processes in FOCUS_SESSION_PRESETS:
            focus_menu.addAction(f"Start: {goal_label}", lambda checked=False, g=goal_label, kw=list(keywords), pr=list(processes): (self._update_focus_menu_state(g), self._ws_worker.send(msg_set_contract(goal=g, keywords=kw, processes=pr))))
        focus_menu.addAction("Custom Focus Goal...", self._on_custom_focus_session)
        focus_menu.addSeparator()
        self._complete_focus_action = focus_menu.addAction("Complete Focus Session", lambda: (self._update_focus_menu_state(None), self._ws_worker.send(msg_set_contract(clear=True, completed=True))))
        self._cancel_focus_action = focus_menu.addAction("Cancel Focus Session", lambda: (self._update_focus_menu_state(None), self._ws_worker.send(msg_set_contract(clear=True, completed=False))))
        self._complete_focus_action.setEnabled(False)
        self._cancel_focus_action.setEnabled(False)

        def _chk(label: str, state: bool, slot: Any) -> QAction:
            a = QAction(label, menu, checkable=True)
            a.setChecked(state)
            a.triggered.connect(slot)
            menu.addAction(a)
            return a

        self._snark_lock_action = _chk("Rough Day / Chill Mode (0% Snark)", self._snark_locked, self._on_toggle_snark_lock)
        self._privacy_mode_action = _chk("Privacy Mode (Local Ollama Only)", self._privacy_mode, lambda c: (setattr(self, "_privacy_mode", bool(c)), self._ws_worker.send(msg_toggle_privacy_mode(enabled=self._privacy_mode, reason="tray_toggle"))))
        self._screen_peek_action = _chk("Allow Screen Peek", self._allow_assistant_peek, lambda c: (setattr(self, "_allow_assistant_peek", bool(c)), self._ws_worker.send(msg_toggle_screen_peek(enabled=self._allow_assistant_peek, reason="tray_toggle"))))
        self._mute_sfx_action = _chk("Mute Micro-SFX", not self._sfx_enabled, lambda c: (setattr(self, "_sfx_enabled", not bool(c)), self._save_prefs()))
        self._auto_perch_action = _chk("Auto-Perch on Windows", self._auto_perch, self._on_toggle_auto_perch)
        self._walk_action = _chk("Autonomous Walking", self._walk_enabled, self._on_toggle_walk)
        self._interact_action = _chk("Interact Mode (Click to Touch)", self._interact_mode, self._on_toggle_interact_mode)
        self._reset_pos_action = menu.addAction("Reset Avatar Position", self.reset_position)
        self._test_bubble_action = menu.addAction("Trigger Test Bubble", self._on_trigger_test_bubble)
        self._memory_viewer_action = menu.addAction("View / Edit Memories...", self._on_open_memory_viewer)
        self._settings_studio_action = menu.addAction("Persona & Agent Settings Studio...", self._on_open_settings_studio)
        self._reload_sprites_action = menu.addAction("Reload Sprites", self.reload_sprites)
        menu.addSeparator()
        menu.addAction("Quit", self._on_quit_requested)
        self._context_menu = menu
        tray.setContextMenu(menu)
        tray.activated.connect(lambda r: self.open_chat_window() if r == QSystemTrayIcon.ActivationReason.DoubleClick else None)
        tray.show()
        return tray

    def _update_focus_menu_state(self, goal: str | None) -> None:
        self._active_contract_goal = goal
        self._focus_status_action.setText(f"Active: {goal}" if goal else "Active: None")
        self._complete_focus_action.setEnabled(bool(goal))
        self._cancel_focus_action.setEnabled(bool(goal))

    def _on_custom_focus_session(self) -> None:
        from PySide6.QtWidgets import QInputDialog
        goal, ok = QInputDialog.getText(None, "Desktop Friend - Focus Session", "What are you focusing on?")
        clean = goal.strip()
        if ok and clean:
            self._update_focus_menu_state(clean)
            self._ws_worker.send(msg_set_contract(goal=clean, keywords=[w.lower() for w in clean.split() if len(w) >= 3], processes=[]))

    def _on_toggle_snark_lock(self, checked: bool) -> None:
        self._snark_locked = bool(checked)
        if self._snark_locked:
            self.set_pose("grounded")
        self._ws_worker.send(msg_toggle_snark_lock(locked=self._snark_locked, reason="tray_toggle"))

    def _on_toggle_auto_perch(self, checked: bool) -> None:
        self._auto_perch = bool(checked)
        if not self._auto_perch:
            self._dodge_offset_x = 0
        elif self._requested_spatial_mode == "free_pinned" and self._custom_offset is None:
            self._requested_spatial_mode = "auto"
        self._save_prefs()
        self._apply_spatial_placement(animate=self.isVisible())

    def _on_trigger_test_bubble(self) -> None:
        if not self._ws_worker.send(msg_trigger_test_bubble()):
            pose = "grounded" if self._snark_locked else "side_eye"
            self._on_bubble_show_msg({"text": "Standing by. Local bubble check looks good.", "pose": pose, "mood": pose, "delay_seconds": 0.4, "duration_ms": self._default_bubble_duration_ms})

    def _on_tray_pose(self, pose: str) -> None:
        if not self._ws_worker.send(msg_request_pose(pose)):
            self.set_pose(pose)

    def _on_tray_outfit(self, outfit: str) -> None:
        self.set_outfit(outfit)
        self._ws_worker.send(msg_request_outfit(outfit, reason="tray"))

    def _on_tray_personality(self, personality: str) -> None:
        self.set_personality(personality)
        self._ws_worker.send(msg_request_personality(personality, reason="tray"))

    def _on_toggle_walk(self, checked: bool) -> None:
        self._walk_enabled = bool(checked)
        if not self._walk_enabled:
            self._stop_walking(schedule_next=False, now=float(self._clock()))
        self._save_prefs()

    def _on_toggle_interact_mode(self, checked: bool) -> None:
        self._interact_mode = bool(checked)
        self._save_prefs()

    def _on_outfit_msg(self, msg: dict[str, Any]) -> None:
        if isinstance(msg.get("available_outfits"), list) and msg["available_outfits"]:
            self._available_outfits = [dict(x) for x in msg["available_outfits"] if isinstance(x, dict)]
            self._rebuild_outfit_menu()
        if "outfit" in msg:
            self.set_outfit(str(msg.get("outfit", DEFAULT_OUTFIT)))

    def _on_personality_msg(self, msg: dict[str, Any]) -> None:
        raw_p = str(msg.get("personality", DEFAULT_PERSONALITY) or DEFAULT_PERSONALITY).strip().lower()
        if is_valid_personality(raw_p):
            self.set_personality(raw_p)

    def _on_toggle_manual_hide(self) -> None:
        self._manual_hidden = not self._manual_hidden
        self._toggle_hide_action.setText("Show Avatar" if self._manual_hidden else "Hide Avatar")
        if self._manual_hidden:
            self.apply_visibility(visible=False, suspend_render=True)
        elif not self._fullscreen_hidden:
            self.apply_visibility(visible=True, suspend_render=False)

    def _on_sync_msg(self, msg: dict[str, Any]) -> None:
        pose = str(msg.get("pose", self._pose))
        if is_valid_pose(pose):
            self.set_pose(pose, transition_ms=0)
        for key, attr, act in (("snark_locked", "_snark_locked", self._snark_lock_action), ("privacy_mode", "_privacy_mode", self._privacy_mode_action), ("allow_assistant_peek", "_allow_assistant_peek", self._screen_peek_action)):
            if key in msg:
                setattr(self, attr, bool(msg[key]))
                act.setChecked(bool(msg[key]))
        if "auto_grounded" in msg:
            self._auto_grounded = bool(msg["auto_grounded"])
        if "active_contract" in msg:
            c = msg["active_contract"]
            self._update_focus_menu_state(str(c.get("goal", "")) or None if isinstance(c, dict) else None)
        if isinstance(msg.get("props"), list):
            self.set_props(msg["props"])
        if isinstance(msg.get("state_vector"), dict):
            self._on_v2_msg({"type": "set_inner_state", **msg["state_vector"]})
        if isinstance(msg.get("ambient_env"), dict):
            self._on_ambient_env_msg(msg["ambient_env"])
        if isinstance(msg.get("spatial_mode"), str) and msg["spatial_mode"] in VALID_SPATIAL_MODES and (self._custom_offset is None or msg["spatial_mode"] == "free_pinned"):
            self._requested_spatial_mode = msg["spatial_mode"]
        if isinstance(msg.get("available_outfits"), list) and msg["available_outfits"]:
            self._available_outfits = [dict(x) for x in msg["available_outfits"] if isinstance(x, dict)]
            self._rebuild_outfit_menu()
        if "outfit" in msg:
            self.set_outfit(str(msg.get("outfit", DEFAULT_OUTFIT)))
        if "personality" in msg:
            self.set_personality(str(msg.get("personality", DEFAULT_PERSONALITY)))
        visible = bool(msg.get("visible", True))
        self._fullscreen_hidden = not visible
        self.apply_visibility(visible=visible and not self._manual_hidden, suspend_render=bool(msg.get("suspend_render", not visible)) or self._manual_hidden)

    def _on_visibility_msg(self, msg: dict[str, Any]) -> None:
        visible = bool(msg.get("visible", True))
        suspend = bool(msg.get("suspend_render", not visible))
        reason = str(msg.get("reason", ""))
        if reason == "fullscreen_entered":
            self._fullscreen_hidden = True
        elif reason == "fullscreen_exited":
            self._fullscreen_hidden = False
        self.apply_visibility(visible=visible and not self._manual_hidden, suspend_render=suspend or self._manual_hidden)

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
            self._voice_level = float(msg.get("level") or 0.0)
            self.update()
        elif mtype == "set_overlay_compact":
            self.set_compact_mode(bool(msg.get("compact", False)))
        elif mtype == "set_trust_mode":
            self._trust_mode = str(msg.get("trust_mode") or "full_auto")
            if self._quick_reply is not None and hasattr(self._quick_reply, "set_trust_mode"):
                self._quick_reply.set_trust_mode(self._trust_mode)
        elif mtype == "chat_stream_start":
            if self._quick_reply is not None and self._quick_reply.isVisible() and hasattr(self._quick_reply, "clear_stream"):
                self._quick_reply.clear_stream()
        elif mtype == "chat_stream_delta":
            if self._quick_reply is not None and self._quick_reply.isVisible() and hasattr(self._quick_reply, "append_stream_delta"):
                self._quick_reply.append_stream_delta(str(msg.get("delta") or ""))
        elif mtype == "chat_stream_end":
            if self._quick_reply is not None and self._quick_reply.isVisible() and hasattr(self._quick_reply, "finish_stream"):
                self._quick_reply.finish_stream(str(msg.get("text") or ""))
        elif mtype == "subagent_update":
            sub = msg.get("subagent")
            if isinstance(sub, dict):
                st_val = str(sub.get("status") or "")
                if st_val == "running":
                    self._active_subagents += 1
                elif self._active_subagents > 0:
                    self._active_subagents = max(0, self._active_subagents - 1)
                self.update()

    def set_compact_mode(self, compact: bool) -> None:
        self._compact_mode = bool(compact)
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
        attachments: list[dict[str, str]] = []
        for url in md.urls():
            lp = url.toLocalFile()
            if lp:
                p = Path(lp)
                kind = "image" if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif") else "file"
                attachments.append({"kind": kind, "path": str(p), "name": p.name})
        if attachments:
            self._ws_worker.send(
                {
                    "type": "chat_send",
                    "text": f"Inspect these dropped file(s): {', '.join(a['name'] for a in attachments)}",
                    "attachments": attachments,
                    "stream_mode": True,
                }
            )
            event.acceptProposedAction()

    def _on_open_settings_studio(self) -> None:
        proc = getattr(self, "_settings_proc", None)
        if proc is not None and proc.poll() is None:
            return
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "ui" / "settings_studio.py"),
            "--ws-url",
            self._ws_worker.ws_url,
        ]
        try:
            self._settings_proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT))
        except OSError:
            self._settings_proc = None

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
        mon_rc = msg.get("mon_rc_phys") if isinstance(msg.get("mon_rc_phys"), (list, tuple)) and len(msg.get("mon_rc_phys")) == 4 else rect_phys
        screens = QGuiApplication.screens()
        scr = None
        if screens:
            mw, mh = max(1, int(mon_rc[2]) - int(mon_rc[0])), max(1, int(mon_rc[3]) - int(mon_rc[1]))
            scr = min(screens, key=lambda s: abs(s.geometry().width() * max(0.5, float(s.devicePixelRatio())) - mw) + abs(s.geometry().height() * max(0.5, float(s.devicePixelRatio())) - mh) - (50.0 if int(mon_rc[0]) == 0 and s.geometry().x() == 0 else 0.0))
        scr = scr or self.screen() or QGuiApplication.primaryScreen()
        geo = scr.geometry() if scr is not None else QRect(0, 0, 1920, 1080)
        dpr = max(0.5, float(scr.devicePixelRatio())) if scr is not None else 1.0
        self._win_rect_dip = phys_rect_to_dip(rect_phys, mon_rc, (geo.x(), geo.y(), geo.width(), geo.height()), dpr)
        self._win_is_maximized = bool(msg.get("is_maximized", False))
        self._win_is_shell = bool(msg.get("is_shell", False))
        if self._requested_spatial_mode != "free_pinned" and self._auto_perch:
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
            payload = builder(paint_count=int(self._paint_count), active_timers=active_timers, anim_fps=int(self._anim_fps), request_id=str(req_id) if req_id is not None else None)
        else:
            payload = {"type": "perf_stats", "paint_count": int(self._paint_count), "active_timers": active_timers, "anim_fps": int(self._anim_fps), "ts": time.time()}
            if req_id is not None:
                payload["request_id"] = req_id
        self._ws_worker.send(payload)

    def _ensure_quick_reply(self) -> Any:
        if self._quick_reply is None:
            from ui.quick_reply import QuickReplyBar
            bar = QuickReplyBar(width=self._quick_reply_width, gap_px=self._bubble_gap_px)
            bar.submitted.connect(lambda t, v: self._ws_worker.send(msg_quick_reply(text=t, include_vision=v)))
            bar.open_chat_requested.connect(self.open_chat_window)
            self._quick_reply = bar
        return self._quick_reply

    def open_quick_reply(self) -> None:
        if self._fullscreen_hidden or self._manual_hidden:
            return
        self.reanchor()
        g = self.geometry()
        self._ensure_quick_reply().show_anchored((g.x(), g.y(), g.width(), g.height()), self._screen_available_rect(), privacy_mode=self._privacy_mode, snark_locked=self._snark_locked)

    def toggle_quick_reply(self) -> None:
        if self._quick_reply is not None and self._quick_reply.isVisible():
            self._quick_reply.dismiss()
        else:
            self.open_quick_reply()

    def _ensure_bubble(self) -> SpeechBubbleWindow:
        if self._bubble is None:
            self._bubble = SpeechBubbleWindow(max_width=self._bubble_max_width, fade_in_ms=self._bubble_fade_in_ms, fade_out_ms=self._bubble_fade_out_ms, gap_px=self._bubble_gap_px, fps=self._transition_fps, click_through_full=(self._click_through_mode == "full"))
            self._bubble.open_chat_requested.connect(self.open_chat_window)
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
        if self._manual_hidden or self._fullscreen_hidden:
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
        self._pending_bubble = (text, mood, int(msg.get("duration_ms", self._default_bubble_duration_ms)), actions_list)
        delay_s = max(0.0, float(msg.get("delay_seconds", 0.0)))
        if delay_s > 0.0:
            self._bubble_delay_timer.start(int(round(delay_s * 1000.0)))
        else:
            self._on_bubble_delay_ready()

    def _on_bubble_delay_ready(self) -> None:
        pending, self._pending_bubble = self._pending_bubble, None
        if pending is None or self._manual_hidden or self._fullscreen_hidden:
            return
        text, mood, duration_ms, actions_list = pending
        self._last_bubble_text = text
        if hasattr(self, "_copy_last_action"):
            self._copy_last_action.setEnabled(bool(text))
        self.reanchor()
        bubble = self._ensure_bubble()
        play_micro_sfx("pop", enabled=self._sfx_enabled, assets_dir=ASSETS_DIR)
        g = self.geometry()
        bubble.show_message(text=text, mood=mood, duration_ms=duration_ms, avatar_rect=(g.x(), g.y(), g.width(), g.height()), avail_rect=self._screen_available_rect(), actions=actions_list)

    def copy_last_bubble_text(self) -> bool:
        return _copy_to_clipboard(self._last_bubble_text) if self._last_bubble_text else False

    def open_chat_window(self) -> None:
        if self._chat_proc is not None and self._chat_proc.poll() is None:
            child_pid = getattr(self._chat_proc, "pid", None)
            if not _focus_window_by_title(WORKBENCH_WINDOW_TITLE, target_pid=child_pid):
                if not _focus_window_by_title(WORKBENCH_WINDOW_TITLE):
                    if not _focus_window_by_title(CHAT_WINDOW_TITLE, target_pid=child_pid):
                        _focus_window_by_title(CHAT_WINDOW_TITLE)
            return
        wb_host = PROJECT_ROOT / "ui" / "workbench_host.py"
        if wb_host.is_file():
            self._chat_proc = subprocess.Popen(
                [sys.executable, str(wb_host), "--url", self._workbench_url],
                cwd=str(PROJECT_ROOT),
            )
            return
        self._chat_proc = subprocess.Popen([sys.executable, str(PROJECT_ROOT / "ui" / "chat_window.py"), "--ws-url", self._ws_worker.ws_url, "--config", str(self._config_path)], cwd=str(PROJECT_ROOT))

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

    def _terminate_chat_window(self) -> None:
        self._terminate_proc("_chat_proc")

    def _on_open_memory_viewer(self) -> None:
        if self._viewer_proc is not None and self._viewer_proc.poll() is None:
            return
        self._viewer_proc = subprocess.Popen([sys.executable, str(PROJECT_ROOT / "ui" / "memory_viewer.py"), "--config", str(self._config_path)], cwd=str(PROJECT_ROOT))

    def _terminate_viewer(self) -> None:
        self._terminate_proc("_viewer_proc")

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
        self._anim_fps = 0
        if self._dodge_restore_timer is not None:
            self._dodge_restore_timer.stop()
        self._pause_blinking()
        self._clear_bubble()
        if self._quick_reply is not None and self._quick_reply.isVisible():
            self._quick_reply.hide()
        self._terminate_chat_window()
        self._terminate_viewer()
        sproc = getattr(self, "_settings_proc", None)
        if sproc is not None and sproc.poll() is None:
            try:
                sproc.terminate()
            except Exception:
                pass
        self._settings_proc = None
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
    ap = argparse.ArgumentParser(description="Desktop Friend PySide6 Overlay")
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
    QPixmapCache.setCacheLimit(128)
    wk = WsClientWorker(ws_url=args.ws_url or f"ws://{wc.get('host', '127.0.0.1')}:{int(wc.get('port', 8765))}", initial_pose=pose0)
    kw = {k: ov[k] for k in ("logical_size", "margin_right", "margin_bottom", "transition_ms", "transition_fps", "click_through_mode", "bubble_max_width", "bubble_duration_ms", "bubble_fade_in_ms", "bubble_fade_out_ms", "bubble_gap_px", "quick_reply_hotkey", "quick_reply_width", "chat_window_hotkey", "blink_enabled", "blink_min_interval_ms", "blink_max_interval_ms", "blink_duration_ms", "sfx_enabled") if k in ov}
    o = AvatarOverlay(ws_worker=wk, config_path=cp, default_pose=pose0, allow_assistant_peek=bool(vc.get("allow_assistant_peek", True)), **kw)
    del cfg, ac, wc, ov, vc, kw
    o.show()
    gc.collect()
    _trim_process_working_set()
    wk.start()
    try:
        return int(app.exec())
    finally:
        o._terminate_chat_window()
        o._terminate_viewer()
        wk.stop()


if __name__ == "__main__":
    raise SystemExit(main())
