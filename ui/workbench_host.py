from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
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

_LOG_PATH = PROJECT_ROOT / "data" / "workbench_host.log"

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
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SW_SHOW = 5
_SW_RESTORE = 9

_win32_user32: Any = None
_win32_dwmapi: Any = None
_win32_kernel32: Any = None


def _get_win32_libs() -> tuple[Any, Any, Any]:
    """Return private WinDLL instances so argtypes never collide with overlay.py or pywebview."""
    global _win32_user32, _win32_dwmapi, _win32_kernel32
    if _win32_user32 is None:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.IsWindowVisible.argtypes = [wt.HWND]
        u32.IsWindowVisible.restype = wt.BOOL
        u32.IsIconic.argtypes = [wt.HWND]
        u32.IsIconic.restype = wt.BOOL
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
) -> int:
    """Locate a genuine visible top-level window matching `title` via EnumWindows (never FindWindowW)."""
    if sys.platform != "win32" or not title:
        return 0
    try:
        u32, _, _ = _get_win32_libs()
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
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            iconic = bool(u32.IsIconic(hwnd))
            rect = wt.RECT()
            width = 0
            height = 0
            if u32.GetWindowRect(hwnd, ctypes.byref(rect)):
                width = int(rect.right - rect.left)
                height = int(rect.bottom - rect.top)
            cloaked = _is_window_cloaked(int(hwnd))
            proc_name = _get_process_basename(int(pid.value)) if target_pid is None else ""
            if _is_valid_workbench_window(
                title=tbuf.value,
                target_title=target_str,
                class_name=cbuf.value,
                visible=True,
                iconic=iconic,
                cloaked=cloaked,
                pid=int(pid.value),
                process_name=proc_name,
                width=width,
                height=height,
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
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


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
        u32, _, _ = _get_win32_libs()
        cmd = _SW_RESTORE if bool(u32.IsIconic(wt.HWND(hwnd))) else _SW_SHOW
        u32.ShowWindow(wt.HWND(hwnd), cmd)
        u32.BringWindowToTop(wt.HWND(hwnd))
        u32.SetForegroundWindow(wt.HWND(hwnd))
        return True
    except Exception:
        return False


def _apply_windows_dark_titlebar(title: str = WORKBENCH_WINDOW_TITLE) -> None:
    if sys.platform != "win32":
        return
    try:
        hwnd = find_real_window_by_title(title, target_pid=os.getpid())
        if not hwnd:
            return
        _, dwm, _ = _get_win32_libs()
        if dwm is None:
            return
        value = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Windows 10 2004+ / Windows 11)
        dwm.DwmSetWindowAttribute(
            wt.HWND(hwnd),
            wt.DWORD(_DWMWA_USE_IMMERSIVE_DARK_MODE),
            ctypes.byref(value),
            wt.DWORD(ctypes.sizeof(value)),
        )
    except Exception:
        pass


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
        subprocess.Popen(
            [exe, f"--app={url}", f"--window-size={width},{height}"],
            cwd=str(PROJECT_ROOT),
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
    smoke_test: bool = False,
) -> int:
    """Open Kiri Workbench in a native Edge WebView2 window (or focus existing, with app-mode/browser fallback)."""
    if not smoke_test and focus_existing_workbench_window(WORKBENCH_WINDOW_TITLE, exclude_pid=os.getpid()):
        return 0

    try:
        import webview  # type: ignore[import-untyped]
    except Exception as exc:
        _log_error(f"pywebview import failed: {exc}")
        if smoke_test:
            return 1
        if not _launch_app_mode_fallback(url, width=width, height=height):
            webbrowser.open(url)
        return 0

    try:
        win = webview.create_window(
            WORKBENCH_WINDOW_TITLE,
            url,
            width=max(800, int(width)),
            height=max(560, int(height)),
            min_size=(840, 560),
            background_color="#0b0d13",
            text_select=True,
        )

        def _on_shown(*_args: Any) -> None:
            _apply_windows_dark_titlebar(WORKBENCH_WINDOW_TITLE)
            if smoke_test:
                def _close_soon() -> None:
                    time.sleep(0.6)
                    try:
                        win.destroy()
                    except Exception:
                        pass

                threading.Thread(target=_close_soon, daemon=True).start()

        try:
            win.events.shown += _on_shown
        except Exception:
            pass

        webview.start(gui="edgechromium" if sys.platform == "win32" else None)
        return 0
    except Exception as exc:
        _log_error(f"pywebview start failed: {type(exc).__name__}: {exc}")
        if smoke_test:
            return 1
        if not _launch_app_mode_fallback(url, width=width, height=height):
            webbrowser.open(url)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kiri Workbench native Edge WebView2 host")
    parser.add_argument("--url", default="http://127.0.0.1:8768", help="Workbench HTTP URL")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=820)
    parser.add_argument("--smoke-test", action="store_true", help="Open window briefly, verify shown, then close.")
    args = parser.parse_args(argv)
    return launch_workbench(args.url, width=args.width, height=args.height, smoke_test=bool(args.smoke_test))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(main())
