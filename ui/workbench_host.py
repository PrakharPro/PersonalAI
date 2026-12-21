from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import hmac
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl
import webbrowser
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Guard against pythonw.exe having sys.stdout / sys.stderr set to None
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

from ui.protocol import WORKBENCH_WINDOW_TITLE

_DEFAULT_LOG_PATH = PROJECT_ROOT / "data" / "workbench_host.log"
_DEFAULT_WINDOW_STATE_PATH = PROJECT_ROOT / "data" / "workbench_window.json"
_DEFAULT_IPC_STATE_PATH = PROJECT_ROOT / "data" / "workbench_host_ipc.json"
_LOG_PATH = _DEFAULT_LOG_PATH
_WINDOW_STATE_PATH = _DEFAULT_WINDOW_STATE_PATH
_IPC_STATE_PATH = _DEFAULT_IPC_STATE_PATH


def _resolve_log_path() -> Path:
    if _LOG_PATH != _DEFAULT_LOG_PATH:
        return _LOG_PATH
    env_override = str(os.environ.get("KIRI_WORKBENCH_LOG_PATH") or "").strip()
    return Path(env_override) if env_override else _LOG_PATH


def _resolve_window_state_path() -> Path:
    if _WINDOW_STATE_PATH != _DEFAULT_WINDOW_STATE_PATH:
        return _WINDOW_STATE_PATH
    env_override = str(os.environ.get("KIRI_WORKBENCH_WINDOW_STATE_PATH") or "").strip()
    return Path(env_override) if env_override else _WINDOW_STATE_PATH


def _resolve_ipc_state_path() -> Path:
    if _IPC_STATE_PATH != _DEFAULT_IPC_STATE_PATH:
        return _IPC_STATE_PATH
    env_override = str(os.environ.get("KIRI_WORKBENCH_IPC_PATH") or "").strip()
    return Path(env_override) if env_override else _IPC_STATE_PATH
_ICON_PATH = Path(__file__).resolve().parent / "assets" / "desktop_friend.ico"

_IGNORED_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "windows.internal.shell.tabproxywindow",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "progman",
        "workerw",
        "applicationframewindow",
    }
)
_IGNORED_PROCESS_NAMES: frozenset[str] = frozenset({"explorer.exe"})

_DWMWA_CLOAKED = 14
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_BORDER_COLOR = 34
_DWMWA_SYSTEMBACKDROP_TYPE = 38
_DWMWCP_ROUND = 2
_DWMSBT_MAINWINDOW = 2

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SW_HIDE = 0
_SW_SHOW = 5
_SW_MAXIMIZE = 3
_SW_MINIMIZE = 6
_SW_RESTORE = 9

_WM_SETICON = 0x0080
_WM_NCLBUTTONDOWN = 0x00A1
_ICON_SMALL = 0
_ICON_BIG = 1
_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x0010
_LR_DEFAULTSIZE = 0x0040

_HTCAPTION = 2
_VALID_RESIZE_HT: frozenset[int] = frozenset({10, 11, 12, 13, 14, 15, 16, 17})

_HWND_TOPMOST = ctypes.c_void_p(-1)
_HWND_NOTOPMOST = ctypes.c_void_p(-2)
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040

_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79

_ASFW_ANY = 0xFFFFFFFF

_win32_user32: Any = None
_win32_dwmapi: Any = None
_win32_kernel32: Any = None
_loaded_icons: list[Any] = []


def _enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        if hasattr(u32, "SetProcessDpiAwarenessContext"):
            u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            u32.SetProcessDpiAwarenessContext.restype = wt.BOOL
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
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


def _get_win32_libs() -> tuple[Any, Any, Any]:
    """Return private WinDLL instances so argtypes never collide with overlay.py or pywebview."""
    global _win32_user32, _win32_dwmapi, _win32_kernel32
    if _win32_user32 is None:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.IsWindow.argtypes = [wt.HWND]
        u32.IsWindow.restype = wt.BOOL
        u32.IsWindowVisible.argtypes = [wt.HWND]
        u32.IsWindowVisible.restype = wt.BOOL
        u32.IsIconic.argtypes = [wt.HWND]
        u32.IsIconic.restype = wt.BOOL
        u32.IsZoomed.argtypes = [wt.HWND]
        u32.IsZoomed.restype = wt.BOOL
        u32.GetWindowTextLengthW.argtypes = [wt.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u32.GetWindowThreadProcessId.restype = wt.DWORD
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u32.GetWindowRect.restype = wt.BOOL
        u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wt.BOOL
        u32.BringWindowToTop.argtypes = [wt.HWND]
        u32.BringWindowToTop.restype = wt.BOOL
        u32.SetForegroundWindow.argtypes = [wt.HWND]
        u32.SetForegroundWindow.restype = wt.BOOL
        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wt.HWND
        u32.AllowSetForegroundWindow.argtypes = [wt.DWORD]
        u32.AllowSetForegroundWindow.restype = wt.BOOL
        u32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
        u32.AttachThreadInput.restype = wt.BOOL
        u32.SetWindowPos.argtypes = [
            wt.HWND,
            wt.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wt.UINT,
        ]
        u32.SetWindowPos.restype = wt.BOOL
        u32.ReleaseCapture.argtypes = []
        u32.ReleaseCapture.restype = wt.BOOL
        u32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u32.PostMessageW.restype = wt.BOOL
        u32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u32.SendMessageW.restype = ctypes.c_ssize_t
        u32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
        u32.LoadImageW.restype = wt.HANDLE
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int
        _win32_user32 = u32
    if _win32_dwmapi is None:
        try:
            dwm = ctypes.WinDLL("dwmapi")
            dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
            dwm.DwmGetWindowAttribute.restype = ctypes.c_long
            dwm.DwmSetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
            dwm.DwmSetWindowAttribute.restype = ctypes.c_long
            _win32_dwmapi = dwm
        except Exception:
            _win32_dwmapi = False
    if _win32_kernel32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        k32.GetCurrentThreadId.argtypes = []
        k32.GetCurrentThreadId.restype = wt.DWORD
        _win32_kernel32 = k32
    return _win32_user32, (_win32_dwmapi if _win32_dwmapi is not False else None), _win32_kernel32


def _is_valid_workbench_window(
    *,
    title: str,
    target_title: str,
    class_name: str,
    visible: bool,
    iconic: bool,
    cloaked: bool,
    pid: int,
    process_name: str,
    width: int,
    height: int,
    target_pid: int | None = None,
    exclude_pid: int | None = None,
) -> bool:
    """Return True only for a genuine top-level Kiri Workbench window (rejecting shell/tab proxies)."""
    if not visible or cloaked:
        return False
    if str(title) != str(target_title):
        return False
    cls_norm = str(class_name or "").strip().lower()
    if cls_norm in _IGNORED_WINDOW_CLASSES or cls_norm.startswith("windows.internal.shell."):
        return False
    if exclude_pid is not None and int(pid) == int(exclude_pid):
        return False
    if target_pid is not None:
        if int(pid) != int(target_pid):
            return False
    else:
        proc_norm = str(process_name or "").strip().lower()
        if proc_norm in _IGNORED_PROCESS_NAMES:
            return False
    if not iconic and (int(width) < 200 or int(height) < 150):
        return False
    return True


def _get_process_basename(pid: int) -> str:
    if sys.platform != "win32" or int(pid) <= 0:
        return ""
    _, _, k32 = _get_win32_libs()
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf_len = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return ""
        return Path(buf.value).name.lower()
    except Exception:
        return ""
    finally:
        try:
            k32.CloseHandle(handle)
        except Exception:
            pass


def _is_window_cloaked(hwnd: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    _, dwm, _ = _get_win32_libs()
    if dwm is None:
        return False
    try:
        cloaked = ctypes.c_int(0)
        hr = dwm.DwmGetWindowAttribute(
            wt.HWND(hwnd),
            wt.DWORD(_DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            wt.DWORD(ctypes.sizeof(cloaked)),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def find_real_window_by_title(
    title: str = WORKBENCH_WINDOW_TITLE,
    *,
    target_pid: int | None = None,
    exclude_pid: int | None = None,
    include_hidden_owned: bool = False,
) -> int:
    """Locate a genuine top-level window matching `title` via EnumWindows (never FindWindowW)."""
    if sys.platform != "win32" or not title:
        return 0
    try:
        u32, _, _ = _get_win32_libs()
        target_str = str(title)
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not hwnd:
                return True
            is_vis = bool(u32.IsWindowVisible(hwnd))
            if not is_vis and not (include_hidden_owned and target_pid is not None):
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
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            iconic = bool(u32.IsIconic(hwnd))
            rect = wt.RECT()
            width = 0
            height = 0
            if u32.GetWindowRect(hwnd, ctypes.byref(rect)):
                width = int(rect.right - rect.left)
                height = int(rect.bottom - rect.top)
            cloaked = _is_window_cloaked(int(hwnd)) if is_vis else False
            proc_name = _get_process_basename(int(pid.value)) if target_pid is None else ""
            if _is_valid_workbench_window(
                title=tbuf.value,
                target_title=target_str,
                class_name=cbuf.value,
                visible=True if (include_hidden_owned and target_pid is not None) else is_vis,
                iconic=iconic,
                cloaked=cloaked,
                pid=int(pid.value),
                process_name=proc_name,
                width=max(width, 900) if not is_vis else width,
                height=max(height, 600) if not is_vis else height,
                target_pid=target_pid,
                exclude_pid=exclude_pid,
            ):
                found.append(int(hwnd))
                return False
            return True

        u32.EnumWindows(_enum_cb, 0)
        return found[0] if found else 0
    except Exception:
        return 0


def _log_error(msg: str) -> None:
    try:
        log_path = _resolve_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def allow_foreground_activation(target_pid: int | None = None) -> None:
    """Grant Win32 foreground activation permission to `target_pid` (or any process)."""
    if sys.platform != "win32":
        return
    try:
        u32, _, _ = _get_win32_libs()
        pid_val = _ASFW_ANY if target_pid is None else int(target_pid)
        u32.AllowSetForegroundWindow(wt.DWORD(pid_val))
    except Exception:
        pass


def _force_foreground_hwnd(hwnd: int) -> bool:
    """Reliably restore and foreground `hwnd` on Windows 11 using AttachThreadInput fallback."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        u32, _, k32 = _get_win32_libs()
        h = wt.HWND(hwnd)
        cmd = _SW_RESTORE if bool(u32.IsIconic(h)) else _SW_SHOW
        u32.ShowWindow(h, cmd)
        u32.BringWindowToTop(h)
        if bool(u32.SetForegroundWindow(h)):
            return True

        fg_hwnd = u32.GetForegroundWindow()
        fg_tid = int(u32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
        cur_tid = int(k32.GetCurrentThreadId())
        attached = False
        if fg_tid and cur_tid and fg_tid != cur_tid:
            attached = bool(u32.AttachThreadInput(wt.DWORD(fg_tid), wt.DWORD(cur_tid), True))
        try:
            u32.BringWindowToTop(h)
            ok = bool(u32.SetForegroundWindow(h))
        finally:
            if attached:
                u32.AttachThreadInput(wt.DWORD(fg_tid), wt.DWORD(cur_tid), False)
        return ok
    except Exception:
        return False


def focus_existing_workbench_window(
    title: str = WORKBENCH_WINDOW_TITLE,
    *,
    target_pid: int | None = None,
    exclude_pid: int | None = None,
) -> bool:
    """Bring an already-open Kiri Workbench native window to the foreground on Windows."""
    if sys.platform != "win32":
        return False
    try:
        hwnd = find_real_window_by_title(title, target_pid=target_pid, exclude_pid=exclude_pid)
        if not hwnd:
            return False
        return _force_foreground_hwnd(hwnd)
    except Exception:
        return False


def _apply_windows_modern_chrome(
    hwnd: int,
    *,
    frameless: bool = True,
    always_on_top: bool = False,
) -> None:
    """Apply Windows 11 dark mode, rounded corners + hardware shadow, dark border, and app icon."""
    if sys.platform != "win32" or not hwnd:
        return
    u32, dwm, _ = _get_win32_libs()
    h = wt.HWND(hwnd)

    if dwm is not None:
        try:
            dark = ctypes.c_int(1)
            dwm.DwmSetWindowAttribute(
                h,
                wt.DWORD(_DWMWA_USE_IMMERSIVE_DARK_MODE),
                ctypes.byref(dark),
                wt.DWORD(ctypes.sizeof(dark)),
            )
        except Exception:
            pass
        try:
            corner = ctypes.c_int(_DWMWCP_ROUND)
            dwm.DwmSetWindowAttribute(
                h,
                wt.DWORD(_DWMWA_WINDOW_CORNER_PREFERENCE),
                ctypes.byref(corner),
                wt.DWORD(ctypes.sizeof(corner)),
            )
        except Exception:
            pass
        if frameless:
            try:
                # COLORREF 0x00BBGGRR -> #1A1E2B -> 0x002B1E1A
                border_col = wt.DWORD(0x002B1E1A)
                dwm.DwmSetWindowAttribute(
                    h,
                    wt.DWORD(_DWMWA_BORDER_COLOR),
                    ctypes.byref(border_col),
                    wt.DWORD(ctypes.sizeof(border_col)),
                )
            except Exception:
                pass
        try:
            backdrop = ctypes.c_int(_DWMSBT_MAINWINDOW)
            dwm.DwmSetWindowAttribute(
                h,
                wt.DWORD(_DWMWA_SYSTEMBACKDROP_TYPE),
                ctypes.byref(backdrop),
                wt.DWORD(ctypes.sizeof(backdrop)),
            )
        except Exception:
            pass

    if _ICON_PATH.is_file():
        try:
            ico_str = str(_ICON_PATH)
            hicon_sm = u32.LoadImageW(None, ico_str, _IMAGE_ICON, 16, 16, _LR_LOADFROMFILE)
            hicon_lg = u32.LoadImageW(None, ico_str, _IMAGE_ICON, 32, 32, _LR_LOADFROMFILE | _LR_DEFAULTSIZE)
            if hicon_sm:
                _loaded_icons.append(hicon_sm)
                u32.SendMessageW(h, _WM_SETICON, _ICON_SMALL, hicon_sm)
            if hicon_lg:
                _loaded_icons.append(hicon_lg)
                u32.SendMessageW(h, _WM_SETICON, _ICON_BIG, hicon_lg)
        except Exception:
            pass

    if always_on_top:
        try:
            u32.SetWindowPos(
                h,
                _HWND_TOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
            )
        except Exception:
            pass


def _apply_windows_dark_titlebar(title: str = WORKBENCH_WINDOW_TITLE) -> None:
    if sys.platform != "win32":
        return
    hwnd = find_real_window_by_title(title, target_pid=os.getpid(), include_hidden_owned=True)
    if hwnd:
        _apply_windows_modern_chrome(hwnd, frameless=True)


def _virtual_screen_bounds() -> tuple[int, int, int, int]:
    if sys.platform != "win32":
        return (-10000, -10000, 30000, 30000)
    try:
        u32, _, _ = _get_win32_libs()
        vx = int(u32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
        vy = int(u32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
        vw = int(u32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
        vh = int(u32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
        if vw > 0 and vh > 0:
            return (vx, vy, vw, vh)
    except Exception:
        pass
    return (0, 0, 1920, 1080)


def _load_window_state(default_w: int, default_h: int) -> dict[str, Any]:
    state: dict[str, Any] = {
        "x": None,
        "y": None,
        "width": max(900, int(default_w)),
        "height": max(600, int(default_h)),
        "maximized": False,
        "pinned": False,
    }
    state_path = _resolve_window_state_path()
    if not state_path.is_file():
        return state
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return state
        w = max(900, min(6000, int(raw.get("width", state["width"]))))
        h = max(600, min(4000, int(raw.get("height", state["height"]))))
        state["width"] = w
        state["height"] = h
        state["maximized"] = bool(raw.get("maximized", False))
        state["pinned"] = bool(raw.get("pinned", False))
        rx, ry = raw.get("x"), raw.get("y")
        if isinstance(rx, int) and isinstance(ry, int):
            vx, vy, vw, vh = _virtual_screen_bounds()
            # Ensure at least 160x80 of the saved window lies inside connected monitors
            if (vx - w + 160) <= rx <= (vx + vw - 160) and (vy - 20) <= ry <= (vy + vh - 80):
                state["x"] = rx
                state["y"] = ry
    except Exception:
        pass
    return state


def _save_window_state(hwnd: int, *, pinned: bool) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        u32, _, _ = _get_win32_libs()
        h = wt.HWND(hwnd)
        if bool(u32.IsIconic(h)):
            return
        zoomed = bool(u32.IsZoomed(h))
        state_path = _resolve_window_state_path()
        existing: dict[str, Any] = {}
        if state_path.is_file():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        payload: dict[str, Any] = {
            **existing,
            "maximized": zoomed,
            "pinned": bool(pinned),
        }
        if not zoomed:
            rc = wt.RECT()
            if u32.GetWindowRect(h, ctypes.byref(rc)):
                w = int(rc.right - rc.left)
                ht = int(rc.bottom - rc.top)
                if w >= 600 and ht >= 400:
                    payload["x"] = int(rc.left)
                    payload["y"] = int(rc.top)
                    payload["width"] = w
                    payload["height"] = ht
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, state_path)
    except Exception:
        pass


def _build_initial_url(base_url: str, *, route: str = "", thread_id: str = "") -> str:
    clean_route = str(route or "").strip().lower()
    clean_tid = str(thread_id or "").strip()
    if not clean_route and not clean_tid:
        return base_url
    parsed = urlparse(base_url)
    q = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if clean_route:
        q["route"] = clean_route
    if clean_tid:
        q["thread"] = clean_tid
    return urlunparse(parsed._replace(query=urlencode(q)))


_RESIZE_EDGE_INJECTION_JS = r"""
(function() {
  if (window.__kiriFramelessEdgesInstalled) return;
  window.__kiriFramelessEdgesInstalled = true;
  const B = 6;
  // [left, top, right, bottom, cursor, hitCode]
  const EDGES = [
    ['0', '0', '', '', B+'px', B+'px', 'nwse-resize', 13],
    ['', '0', '0', '', B+'px', B+'px', 'nesw-resize', 14],
    ['0', '', '', '0', B+'px', B+'px', 'nesw-resize', 16],
    ['', '', '0', '0', B+'px', B+'px', 'nwse-resize', 17],
    ['0', B+'px', '', B+'px', B+'px', '', 'ew-resize', 10],
    ['', B+'px', '0', B+'px', B+'px', '', 'ew-resize', 11],
    [B+'px', '0', B+'px', '', '', B+'px', 'ns-resize', 12],
    [B+'px', '', B+'px', '0', '', B+'px', 'ns-resize', 15],
  ];
  for (const [l, t, r, b, w, h, cur, ht] of EDGES) {
    const el = document.createElement('div');
    el.style.cssText = 'position:fixed;z-index:2147483647;background:transparent;-webkit-app-region:no-drag;' +
      (l ? 'left:'+l+';' : '') + (t ? 'top:'+t+';' : '') +
      (r ? 'right:'+r+';' : '') + (b ? 'bottom:'+b+';' : '') +
      (w ? 'width:'+w+';' : '') + (h ? 'height:'+h+';' : '') +
      'cursor:' + cur + ';';
    el.addEventListener('mousedown', function(e) {
      if (e.button === 0 && window.pywebview && window.pywebview.api && window.pywebview.api.begin_resize) {
        e.preventDefault();
        e.stopPropagation();
        window.pywebview.api.begin_resize(ht);
      }
    });
    document.documentElement.appendChild(el);
  }
})();
"""


class WorkbenchJsApi:
    """Native window bridge exposed to React via `window.pywebview.api`."""

    def __init__(self, controller: "_WorkbenchHostController") -> None:
        self._ctrl = controller

    def is_frameless(self) -> bool:
        return bool(self._ctrl.frameless)

    def get_window_state(self) -> dict[str, Any]:
        return self._ctrl.get_window_state()

    def minimize(self) -> bool:
        return self._ctrl.minimize()

    def toggle_maximize(self) -> dict[str, Any]:
        return self._ctrl.toggle_maximize()

    def close_or_hide(self) -> bool:
        return self._ctrl.hide_to_tray()

    def hide_to_tray(self) -> bool:
        return self._ctrl.hide_to_tray()

    def close(self) -> bool:
        return self._ctrl.hide_to_tray()

    def quit_host(self) -> bool:
        return self._ctrl.quit_now()

    def toggle_always_on_top(self, pinned: bool | None = None) -> dict[str, Any]:
        return self._ctrl.toggle_always_on_top(pinned)

    def start_drag(self) -> bool:
        return self._ctrl.begin_nc_drag(_HTCAPTION)

    def begin_resize(self, hit_code: int) -> bool:
        code = int(hit_code)
        if code not in _VALID_RESIZE_HT:
            return False
        return self._ctrl.begin_nc_drag(code)


class _WorkbenchHostController:
    def __init__(self, *, frameless: bool, pinned: bool, smoke_test: bool) -> None:
        self.frameless = bool(frameless)
        self.pinned = bool(pinned)
        self.smoke_test = bool(smoke_test)
        self.force_quit = bool(smoke_test)
        self.win: Any = None
        self.hwnd: int = 0
        self._ipc_sock: socket.socket | None = None
        self._ipc_token: str = secrets.token_hex(16)

    def resolve_hwnd(self) -> int:
        if self.hwnd and sys.platform == "win32":
            u32, _, _ = _get_win32_libs()
            if bool(u32.IsWindow(wt.HWND(self.hwnd))):
                return self.hwnd
        self.hwnd = find_real_window_by_title(
            WORKBENCH_WINDOW_TITLE,
            target_pid=os.getpid(),
            include_hidden_owned=True,
        )
        return self.hwnd

    def get_window_state(self) -> dict[str, Any]:
        maximized = False
        hwnd = self.resolve_hwnd()
        if sys.platform == "win32" and hwnd:
            u32, _, _ = _get_win32_libs()
            maximized = bool(u32.IsZoomed(wt.HWND(hwnd)))
        return {
            "frameless": self.frameless,
            "maximized": maximized,
            "pinned": self.pinned,
        }

    def minimize(self) -> bool:
        hwnd = self.resolve_hwnd()
        if sys.platform == "win32" and hwnd:
            u32, _, _ = _get_win32_libs()
            u32.ShowWindow(wt.HWND(hwnd), _SW_MINIMIZE)
            return True
        if self.win is not None:
            try:
                self.win.minimize()
                return True
            except Exception:
                pass
        return False

    def toggle_maximize(self) -> dict[str, Any]:
        hwnd = self.resolve_hwnd()
        if sys.platform == "win32" and hwnd:
            u32, _, _ = _get_win32_libs()
            h = wt.HWND(hwnd)
            if bool(u32.IsZoomed(h)):
                u32.ShowWindow(h, _SW_RESTORE)
                return {"maximized": False}
            u32.ShowWindow(h, _SW_MAXIMIZE)
            return {"maximized": True}
        return self.get_window_state()

    def toggle_always_on_top(self, pinned: bool | None = None) -> dict[str, Any]:
        self.pinned = (not self.pinned) if pinned is None else bool(pinned)
        hwnd = self.resolve_hwnd()
        if sys.platform == "win32" and hwnd:
            u32, _, _ = _get_win32_libs()
            u32.SetWindowPos(
                wt.HWND(hwnd),
                _HWND_TOPMOST if self.pinned else _HWND_NOTOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
            )
            _save_window_state(hwnd, pinned=self.pinned)
        return {"pinned": self.pinned}

    def begin_nc_drag(self, hit_code: int) -> bool:
        hwnd = self.resolve_hwnd()
        if sys.platform != "win32" or not hwnd:
            return False
        u32, _, _ = _get_win32_libs()
        h = wt.HWND(hwnd)
        if hit_code in _VALID_RESIZE_HT and bool(u32.IsZoomed(h)):
            return False
        u32.ReleaseCapture()
        u32.PostMessageW(h, _WM_NCLBUTTONDOWN, int(hit_code), 0)
        return True

    def hide_to_tray(self) -> bool:
        hwnd = self.resolve_hwnd()
        if hwnd:
            _save_window_state(hwnd, pinned=self.pinned)
        if self.win is not None:
            try:
                self.win.hide()
                return True
            except Exception:
                pass
        if sys.platform == "win32" and hwnd:
            u32, _, _ = _get_win32_libs()
            u32.ShowWindow(wt.HWND(hwnd), _SW_HIDE)
            return True
        return False

    def wake_and_navigate(self, *, route: str = "", thread_id: str = "") -> None:
        if self.win is not None:
            try:
                self.win.show()
            except Exception:
                pass
        hwnd = self.resolve_hwnd()
        if hwnd:
            _apply_windows_modern_chrome(hwnd, frameless=self.frameless, always_on_top=self.pinned)
            _force_foreground_hwnd(hwnd)
        if (route or thread_id) and self.win is not None:
            payload = json.dumps(
                {
                    "type": "workbench_navigate",
                    "route": str(route or "chat").strip().lower() or "chat",
                    "thread_id": str(thread_id or "").strip(),
                }
            )
            js = (
                f"window.dispatchEvent(new CustomEvent('kiri:workbench-navigate', {{ detail: {payload} }}));"
            )
            try:
                self.win.evaluate_js(js)
            except Exception:
                pass

    def quit_now(self, *, reason: str = "direct") -> bool:
        if not self.smoke_test:
            _log_error(f"Workbench host quitting (reason={reason!r})")
        self.force_quit = True
        hwnd = self.resolve_hwnd()
        if hwnd:
            _save_window_state(hwnd, pinned=self.pinned)
        self.stop_ipc()
        if self.win is not None:
            try:
                self.win.destroy()
                return True
            except Exception:
                pass
        return False

    def start_ipc(self) -> None:
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(8)
            port = int(srv.getsockname()[1])
            self._ipc_sock = srv
            ipc_path = _resolve_ipc_state_path()
            ipc_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = ipc_path.with_name(f".{ipc_path.name}.{os.getpid()}.tmp")
            tmp.write_text(
                json.dumps({"pid": os.getpid(), "port": port, "token": self._ipc_token}),
                encoding="utf-8",
            )
            os.replace(tmp, ipc_path)
            threading.Thread(target=self._ipc_loop, args=(srv,), name="workbench-ipc", daemon=True).start()
        except Exception as exc:
            _log_error(f"Workbench IPC listener failed: {exc}")

    def _ipc_loop(self, srv: socket.socket) -> None:
        while not self.force_quit:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(1.0)
                    raw = conn.recv(4096)
                    if not raw:
                        continue
                    msg = json.loads(raw.decode("utf-8"))
                    if not isinstance(msg, dict):
                        conn.sendall(b'{"ok":false,"error":"invalid_payload"}')
                        continue
                    cmd = str(msg.get("cmd") or "wake").strip().lower()
                    if cmd == "quit":
                        supplied_token = str(msg.get("token") or "")
                        reason = str(msg.get("reason") or "unspecified")
                        if not (
                            self._ipc_token
                            and supplied_token
                            and hmac.compare_digest(supplied_token, self._ipc_token)
                        ):
                            _log_error(f"Rejected unauthorized IPC quit request (reason={reason!r})")
                            conn.sendall(b'{"ok":false,"error":"unauthorized"}')
                            continue
                        _log_error(f"Accepted authorized IPC quit request (reason={reason!r})")
                        conn.sendall(b'{"ok":true}')
                        self.quit_now(reason=f"ipc:{reason}")
                        return
                    if cmd == "wake":
                        self.wake_and_navigate(
                            route=str(msg.get("route") or ""),
                            thread_id=str(msg.get("thread_id") or ""),
                        )
                        conn.sendall(b'{"ok":true}')
                        continue
                    conn.sendall(b'{"ok":false,"error":"unknown_cmd"}')
                except Exception:
                    pass

    def stop_ipc(self) -> None:
        sock = self._ipc_sock
        self._ipc_sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        try:
            ipc_path = _resolve_ipc_state_path()
            if ipc_path.is_file():
                data = json.loads(ipc_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and int(data.get("pid", -1)) == os.getpid():
                    ipc_path.unlink(missing_ok=True)
        except Exception:
            pass


def send_workbench_ipc_command(
    *,
    cmd: str = "wake",
    route: str = "",
    thread_id: str = "",
    reason: str = "",
    exclude_pid: int | None = None,
) -> bool:
    """Wake, navigate, or quit an already-running warm Kiri Workbench host in <15ms."""
    ipc_path = _resolve_ipc_state_path()
    if not ipc_path.is_file():
        return False
    try:
        info = json.loads(ipc_path.read_text(encoding="utf-8"))
        if not isinstance(info, dict):
            return False
        pid = int(info.get("pid") or 0)
        port = int(info.get("port") or 0)
        token = str(info.get("token") or "")
        if pid <= 0 or port <= 0 or (exclude_pid is not None and pid == int(exclude_pid)):
            return False
        if sys.platform == "win32":
            proc_base = _get_process_basename(pid)
            if not proc_base or "python" not in proc_base:
                return False
            allow_foreground_activation(pid)
        payload = json.dumps(
            {
                "cmd": cmd,
                "route": route,
                "thread_id": thread_id,
                "token": token,
                "reason": reason or ("cli_quit" if cmd == "quit" else "ipc_wake"),
            }
        ).encode("utf-8")
        with socket.create_connection(("127.0.0.1", port), timeout=0.6) as sock:
            sock.sendall(payload)
            resp = sock.recv(256)
            return b'"ok":true' in resp
    except Exception:
        return False


def _find_chromium_app_browser() -> str | None:
    """Locate Microsoft Edge or Google Chrome executable for chromeless --app= fallback."""
    candidates = [
        shutil.which("msedge"),
        shutil.which("chrome"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def _launch_app_mode_fallback(url: str, *, width: int = 1280, height: int = 820) -> bool:
    exe = _find_chromium_app_browser()
    if not exe:
        return False
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        subprocess.Popen(
            [exe, f"--app={url}", f"--window-size={width},{height}"],
            cwd=str(PROJECT_ROOT),
            creationflags=flags,
        )
        return True
    except Exception as exc:
        _log_error(f"App-mode browser fallback failed ({exe}): {exc}")
        return False


def launch_workbench(
    url: str = "http://127.0.0.1:8768",
    *,
    width: int = 1280,
    height: int = 820,
    route: str = "",
    thread_id: str = "",
    frameless: bool = True,
    preload_hidden: bool = False,
    quit_existing: bool = False,
    smoke_test: bool = False,
) -> int:
    """Open Kiri Workbench in a frameless Windows 11 Edge WebView2 host (or wake warm host in <15ms)."""
    _enable_dpi_awareness()

    if quit_existing:
        send_workbench_ipc_command(cmd="quit", reason="cli_quit", exclude_pid=os.getpid())
        return 0

    if not smoke_test:
        if send_workbench_ipc_command(cmd="wake", route=route, thread_id=thread_id, exclude_pid=os.getpid()):
            return 0
        if focus_existing_workbench_window(WORKBENCH_WINDOW_TITLE, exclude_pid=os.getpid()):
            return 0

    target_url = _build_initial_url(url, route=route, thread_id=thread_id)

    try:
        import webview  # type: ignore[import-untyped]
    except Exception as exc:
        _log_error(f"pywebview import failed: {exc}")
        if smoke_test:
            return 1
        if not preload_hidden and not _launch_app_mode_fallback(target_url, width=width, height=height):
            webbrowser.open(target_url)
        return 0

    saved = _load_window_state(width, height)
    ctrl = _WorkbenchHostController(
        frameless=frameless,
        pinned=bool(saved.get("pinned", False)),
        smoke_test=smoke_test,
    )
    js_api = WorkbenchJsApi(ctrl)

    try:
        win_kwargs: dict[str, Any] = {
            "width": int(saved["width"]),
            "height": int(saved["height"]),
            "min_size": (900, 600),
            "resizable": True,
            "frameless": bool(frameless),
            "easy_drag": False,
            "hidden": bool(preload_hidden),
            "on_top": bool(saved.get("pinned", False)),
            "background_color": "#090A0F",
            "text_select": True,
            "js_api": js_api,
        }
        if saved.get("x") is not None and saved.get("y") is not None:
            win_kwargs["x"] = int(saved["x"])
            win_kwargs["y"] = int(saved["y"])

        win = webview.create_window(WORKBENCH_WINDOW_TITLE, target_url, **win_kwargs)
        ctrl.win = win
        if not smoke_test:
            ctrl.start_ipc()

        def _on_shown(*_args: Any) -> None:
            hwnd = ctrl.resolve_hwnd()
            if hwnd:
                _apply_windows_modern_chrome(hwnd, frameless=frameless, always_on_top=ctrl.pinned)
                if saved.get("maximized") and not preload_hidden and sys.platform == "win32":
                    u32, _, _ = _get_win32_libs()
                    u32.ShowWindow(wt.HWND(hwnd), _SW_MAXIMIZE)
            if smoke_test:
                def _close_soon() -> None:
                    time.sleep(0.6)
                    ctrl.quit_now()

                threading.Thread(target=_close_soon, daemon=True).start()

        def _on_loaded(*_args: Any) -> None:
            if frameless:
                try:
                    win.evaluate_js(_RESIZE_EDGE_INJECTION_JS)
                except Exception:
                    pass

        def _on_closing(*_args: Any) -> bool:
            if ctrl.force_quit or smoke_test:
                hwnd = ctrl.resolve_hwnd()
                if hwnd:
                    _save_window_state(hwnd, pinned=ctrl.pinned)
                ctrl.stop_ipc()
                return True
            ctrl.hide_to_tray()
            return False

        try:
            win.events.shown += _on_shown
            win.events.loaded += _on_loaded
            win.events.closing += _on_closing
        except Exception:
            pass

        try:
            webview.start(gui="edgechromium" if sys.platform == "win32" else None)
        finally:
            ctrl.stop_ipc()
        return 0
    except Exception as exc:
        ctrl.stop_ipc()
        _log_error(f"pywebview start failed: {type(exc).__name__}: {exc}")
        if smoke_test:
            return 1
        if not preload_hidden and not _launch_app_mode_fallback(target_url, width=width, height=height):
            webbrowser.open(target_url)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kiri Workbench frameless Windows 11 Edge WebView2 host")
    parser.add_argument("--url", default="http://127.0.0.1:8768", help="Workbench HTTP URL")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=820)
    parser.add_argument("--route", default="", help="Initial Workbench view/modal route (chat, runs, capabilities, memory, studio)")
    parser.add_argument("--thread", default="", help="Initial thread_id to focus")
    parser.add_argument("--framed", action="store_true", help="Use native OS titlebar instead of frameless mode")
    parser.add_argument("--preload-hidden", action="store_true", help="Warm-start hidden in background")
    parser.add_argument("--quit", action="store_true", help="Terminate warm running Workbench host")
    parser.add_argument("--smoke-test", action="store_true", help="Open window briefly, verify shown, then close.")
    args = parser.parse_args(argv)
    return launch_workbench(
        args.url,
        width=args.width,
        height=args.height,
        route=str(args.route or ""),
        thread_id=str(args.thread or ""),
        frameless=not bool(args.framed),
        preload_hidden=bool(args.preload_hidden),
        quit_existing=bool(args.quit),
        smoke_test=bool(args.smoke_test),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(main())
