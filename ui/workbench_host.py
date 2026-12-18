from __future__ import annotations

import argparse
import ctypes
import sys
import webbrowser
from typing import Any

from ui.protocol import WORKBENCH_WINDOW_TITLE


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


def launch_workbench(url: str = "http://127.0.0.1:8768", *, width: int = 1280, height: int = 820) -> int:
    """Open Kiri Workbench in a native Edge WebView2 window (or focus existing, with browser fallback)."""
    if focus_existing_workbench_window(WORKBENCH_WINDOW_TITLE):
        return 0

    try:
        import webview  # type: ignore[import-untyped]
    except Exception:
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

        try:
            win.events.shown += _on_shown
        except Exception:
            pass

        webview.start(gui="edgechromium" if sys.platform == "win32" else None)
        return 0
    except Exception:
        webbrowser.open(url)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kiri Workbench native Edge WebView2 host")
    parser.add_argument("--url", default="http://127.0.0.1:8768", help="Workbench HTTP URL")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=820)
    args = parser.parse_args(argv)
    return launch_workbench(args.url, width=args.width, height=args.height)


if __name__ == "__main__":
    raise SystemExit(main())
