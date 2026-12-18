from __future__ import annotations

import argparse
import ctypes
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


def _log_error(msg: str) -> None:
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def focus_existing_workbench_window(title: str = WORKBENCH_WINDOW_TITLE) -> bool:
    """Bring an already-open Kiri Workbench native window to the foreground on Windows."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, str(title))
        if not hwnd:
            return False
        SW_RESTORE = 9
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _apply_windows_dark_titlebar(title: str = WORKBENCH_WINDOW_TITLE) -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        hwnd = user32.FindWindowW(None, str(title))
        if not hwnd:
            return
        value = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Windows 10 2004+ / Windows 11)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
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
    if not smoke_test and focus_existing_workbench_window(WORKBENCH_WINDOW_TITLE):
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
