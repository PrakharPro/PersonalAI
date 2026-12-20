from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import json
import logging
import sys
import threading
import time
from typing import Any, Final

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.vision import (
    capture_annotated_som,
    capture_region,
    capture_screen_on_demand,
    extract_screen_ocr,
)

logger = logging.getLogger(__name__)

_gui_abort_event = threading.Event()
_hotkey_thread: threading.Thread | None = None
_hotkey_stop = threading.Event()
_hotkey_tid: int = 0

_VK_MAP: Final[dict[str, int]] = {
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "meta": 0x5B,
    "cmd": 0x5B,
    "capslock": 0x14,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "pause": 0x13,
    "printscreen": 0x2C,
    # OEM / punctuation keys (US layout VK codes)
    ";": 0xBA,
    "semicolon": 0xBA,
    "=": 0xBB,
    "equals": 0xBB,
    "equal": 0xBB,
    ",": 0xBC,
    "comma": 0xBC,
    "-": 0xBD,
    "minus": 0xBD,
    ".": 0xBE,
    "period": 0xBE,
    "/": 0xBF,
    "slash": 0xBF,
    "`": 0xC0,
    "backtick": 0xC0,
    "grave": 0xC0,
    "[": 0xDB,
    "bracketleft": 0xDB,
    "\\": 0xDC,
    "backslash": 0xDC,
    "]": 0xDD,
    "bracketright": 0xDD,
    "'": 0xDE,
    "quote": 0xDE,
    "apostrophe": 0xDE,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}


def abort_active_gui() -> None:
    """Signal all active GUI automation actions to abort immediately."""
    _gui_abort_event.set()


def reset_gui_abort() -> None:
    """Clear the GUI abort flag at the start of a fresh user turn."""
    _gui_abort_event.clear()


def is_gui_aborted() -> bool:
    return _gui_abort_event.is_set()


def _check_corner_slam() -> bool:
    """Return True if the physical cursor is slammed into the top-left (0..2, 0..2) fail-safe corner."""
    if sys.platform != "win32":
        return False
    pt = wt.POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x) <= 2 and int(pt.y) <= 2
    return False


def check_gui_abort() -> str | None:
    if _gui_abort_event.is_set():
        return "GUI automation aborted by user emergency stop (Ctrl+Alt+Esc / Stop)."
    if _check_corner_slam():
        _gui_abort_event.set()
        return "GUI automation aborted by top-left corner-slam fail-safe."
    return None


def start_gui_kill_hotkey(bus: Any = None) -> None:
    """Register global Windows hotkey Ctrl+Alt+Esc to abort GUI/agent loops immediately."""
    global _hotkey_thread, _hotkey_tid
    if sys.platform != "win32":
        return
    if _hotkey_thread is not None and _hotkey_thread.is_alive():
        return
    _hotkey_stop.clear()

    def _runner() -> None:
        global _hotkey_tid
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        _hotkey_tid = int(kernel32.GetCurrentThreadId())
        MOD_ALT = 0x0001
        MOD_CONTROL = 0x0002
        VK_ESCAPE = 0x1B
        HOTKEY_ID = 0xDF01
        WM_HOTKEY = 0x0312
        if not user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_ALT, VK_ESCAPE):
            logger.debug("Ctrl+Alt+Esc global kill-switch hotkey could not be registered.")
            return
        try:
            msg = wt.MSG()
            while not _hotkey_stop.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    abort_active_gui()
                    logger.warning("Global Ctrl+Alt+Esc kill-switch triggered!")
                    if bus is not None:
                        try:
                            bus.emit_nowait(
                                Event(
                                    topic="chat.cancel",
                                    payload={"reason": "global_kill_hotkey"},
                                    source="gui_kill_hotkey",
                                    priority=Priority.CRITICAL,
                                )
                            )
                        except Exception:
                            pass
        finally:
            user32.UnregisterHotKey(None, HOTKEY_ID)

    _hotkey_thread = threading.Thread(target=_runner, name="kiri-gui-kill-hotkey", daemon=True)
    _hotkey_thread.start()


def stop_gui_kill_hotkey() -> None:
    global _hotkey_thread, _hotkey_tid
    _hotkey_stop.set()
    if sys.platform == "win32" and _hotkey_tid:
        try:
            ctypes.windll.user32.PostThreadMessageW(_hotkey_tid, 0x0012, 0, 0)  # WM_QUIT
        except Exception:
            pass
    _hotkey_tid = 0
    _hotkey_thread = None


def _emit_gui_ghost(ctx: ToolContext, ghosted: bool) -> None:
    if ctx.bus is not None:
        try:
            ctx.bus.emit_nowait(
                Event(
                    topic="overlay.gui_ghost.set",
                    payload={"ghosted": bool(ghosted)},
                    source="gui_tools",
                    priority=Priority.HIGH,
                )
            )
        except Exception:
            pass


if sys.platform == "win32":
    ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wt.LONG),
            ("dy", wt.LONG),
            ("mouseData", wt.DWORD),
            ("dwFlags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wt.WORD),
            ("wScan", wt.WORD),
            ("dwFlags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", wt.DWORD), ("u", _INPUT_UNION)]


def _to_abs_virtual_coords(x: int, y: int) -> tuple[int, int]:
    user32 = ctypes.windll.user32
    vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    vw = max(1, int(user32.GetSystemMetrics(78)))  # SM_CXVIRTUALSCREEN
    vh = max(1, int(user32.GetSystemMetrics(79)))  # SM_CYVIRTUALSCREEN
    nx = int(round(((x - vx) * 65535) / max(1, vw - 1)))
    ny = int(round(((y - vy) * 65535) / max(1, vh - 1)))
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def _send_mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
    inp = _INPUT()
    inp.type = 0  # INPUT_MOUSE
    inp.u.mi = _MOUSEINPUT(dx=dx, dy=dy, mouseData=data & 0xFFFFFFFF, dwFlags=flags, time=0, dwExtraInfo=0)
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_key_vk(vk: int, *, key_up: bool = False) -> None:
    KEYEVENTF_KEYUP = 0x0002
    inp = _INPUT()
    inp.type = 1  # INPUT_KEYBOARD
    inp.u.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=(KEYEVENTF_KEYUP if key_up else 0), time=0, dwExtraInfo=0)
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_unicode_char(ch: str) -> None:
    KEYEVENTF_UNICODE = 0x0004
    KEYEVENTF_KEYUP = 0x0002
    code = ord(ch)
    for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
        inp = _INPUT()
        inp.type = 1
        inp.u.ki = _KEYBDINPUT(wVk=0, wScan=code, dwFlags=flags, time=0, dwExtraInfo=0)
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _resolve_vk(key_name: str) -> int | None:
    raw = str(key_name or "").strip()
    k = raw.lower()
    if k in _VK_MAP:
        return _VK_MAP[k]
    if raw in _VK_MAP:
        return _VK_MAP[raw]
    if len(k) == 1:
        if "a" <= k <= "z":
            return ord(k.upper())
        if "0" <= k <= "9":
            return ord(k)
        # Fallback to Win32 VkKeyScanW for any remaining keyboard symbol
        if sys.platform == "win32":
            res = ctypes.windll.user32.VkKeyScanW(ord(raw))
            if res != -1:
                return int(res & 0xFF)
    return None


def _parse_region(raw: Any) -> tuple[int, int, int, int] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return (int(raw[0]), int(raw[1]), max(8, int(raw[2])), max(8, int(raw[3])))
        except (TypeError, ValueError):
            return None
    return None


async def _handle_gui_mouse(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only GUI tool."}), summary="unsupported OS")
    abort_reason = check_gui_abort()
    if abort_reason:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": abort_reason}), summary="gui aborted")

    action = str(args.get("action") or "").strip().lower()
    if action not in ("move", "click", "double_click", "right_click", "drag", "scroll"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Invalid mouse action: {action!r}"}), summary="invalid mouse action")

    x = args.get("x")
    y = args.get("y")
    som_id = args.get("som_id")
    if som_id is not None and (x is None or y is None):
        from core.vision_som import get_last_som_element

        el = get_last_som_element(int(som_id))
        if el is None:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Unknown som_id={som_id}. Call screen_capture(annotate=true) or gui_inspect first."}),
                summary=f"unknown som_id {som_id}",
            )
        x, y = el.center_x, el.center_y
    to_x = args.get("to_x")
    to_y = args.get("to_y")
    scroll_delta = int(args.get("scroll_delta") or 0)

    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    MOUSEEVENTF_WHEEL = 0x0800
    MOUSEEVENTF_VIRTUALDESK = 0x4000
    MOUSEEVENTF_ABSOLUTE = 0x8000

    _emit_gui_ghost(ctx, True)
    try:
        await asyncio.sleep(0.03)

        def _do_mouse() -> dict[str, Any]:
            if x is not None and y is not None:
                ax, ay = _to_abs_virtual_coords(int(x), int(y))
                _send_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)
                time.sleep(0.015)
            if action == "click":
                _send_mouse_input(MOUSEEVENTF_LEFTDOWN)
                _send_mouse_input(MOUSEEVENTF_LEFTUP)
            elif action == "double_click":
                for _ in range(2):
                    _send_mouse_input(MOUSEEVENTF_LEFTDOWN)
                    _send_mouse_input(MOUSEEVENTF_LEFTUP)
                    time.sleep(0.04)
            elif action == "right_click":
                _send_mouse_input(MOUSEEVENTF_RIGHTDOWN)
                _send_mouse_input(MOUSEEVENTF_RIGHTUP)
            elif action == "drag":
                if to_x is None or to_y is None:
                    return {"ok": False, "error": "drag requires to_x and to_y."}
                _send_mouse_input(MOUSEEVENTF_LEFTDOWN)
                time.sleep(0.04)
                tx, ty = _to_abs_virtual_coords(int(to_x), int(to_y))
                _send_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, tx, ty)
                time.sleep(0.04)
                _send_mouse_input(MOUSEEVENTF_LEFTUP)
            elif action == "scroll":
                _send_mouse_input(MOUSEEVENTF_WHEEL, data=scroll_delta or -120)
            return {"ok": True, "action": action, "x": x, "y": y}

        payload = await asyncio.to_thread(_do_mouse)
        return ToolResult(ok=bool(payload.get("ok")), output=json.dumps(payload), summary=f"gui_mouse {action} ({x},{y})")
    finally:
        _emit_gui_ghost(ctx, False)


async def _handle_gui_keyboard(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only GUI tool."}), summary="unsupported OS")
    abort_reason = check_gui_abort()
    if abort_reason:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": abort_reason}), summary="gui aborted")

    action = str(args.get("action") or "").strip().lower()
    text = str(args.get("text") or "")
    keys = [str(k) for k in (args.get("keys") or []) if str(k).strip()]
    try:
        interval_s = max(0.0, min(0.2, int(args.get("interval_ms") or 6) / 1000.0))
    except (TypeError, ValueError):
        interval_s = 0.006

    def _do_kb() -> dict[str, Any]:
        if action == "type":
            for ch in text:
                if check_gui_abort():
                    return {"ok": False, "error": "GUI typing aborted by user."}
                if ch == "\n":
                    _send_key_vk(0x0D)
                    _send_key_vk(0x0D, key_up=True)
                elif ch == "\t":
                    _send_key_vk(0x09)
                    _send_key_vk(0x09, key_up=True)
                else:
                    _send_unicode_char(ch)
                if interval_s > 0:
                    time.sleep(interval_s)
            return {"ok": True, "action": "type", "chars": len(text)}

        if action == "press":
            for k in keys:
                vk = _resolve_vk(k)
                if vk is None:
                    return {"ok": False, "error": f"Unknown key: {k!r}"}
                _send_key_vk(vk)
                _send_key_vk(vk, key_up=True)
                if interval_s > 0:
                    time.sleep(interval_s)
            return {"ok": True, "action": "press", "keys": keys}

        if action == "hotkey":
            vks: list[int] = []
            for k in keys:
                vk = _resolve_vk(k)
                if vk is None:
                    return {"ok": False, "error": f"Unknown hotkey key: {k!r}"}
                vks.append(vk)
            for vk in vks:
                _send_key_vk(vk)
            time.sleep(0.025)
            for vk in reversed(vks):
                _send_key_vk(vk, key_up=True)
            return {"ok": True, "action": "hotkey", "keys": keys}

        return {"ok": False, "error": f"Invalid keyboard action: {action!r}"}

    payload = await asyncio.to_thread(_do_kb)
    return ToolResult(ok=bool(payload.get("ok")), output=json.dumps(payload), summary=f"gui_keyboard {action}")


async def _handle_gui_inspect(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    """Fast warm-daemon UIA inspection (replaces slow cold PowerShell spawns)."""
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only UIA tool."}), summary="unsupported OS")
    from core.vision_som import enumerate_uia_elements

    raw_hwnd = args.get("hwnd")
    target_hwnd = int(raw_hwnd) if isinstance(raw_hwnd, int) and raw_hwnd > 0 else None
    query = str(args.get("query") or "").strip()
    max_el = int(args.get("max_elements") or args.get("max_nodes") or 80)
    elements = await enumerate_uia_elements(query=query, max_elements=max_el, target_hwnd=target_hwnd)
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "count": len(elements),
                "hwnd": target_hwnd,
                "elements": [e.to_dict() for e in elements],
            },
            ensure_ascii=False,
        ),
        summary=f"inspected {len(elements)} UI element(s)",
    )


async def _handle_screen_capture(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    """Unified high-res screenshot tool: full screen, window HWND, region, optional Set-of-Mark & OCR."""
    raw_hwnd = args.get("hwnd")
    has_hwnd = isinstance(raw_hwnd, int) and raw_hwnd > 0
    full_screen_arg = args.get("full_screen")
    # Fix hwnd precedence: passing hwnd captures that window unless full_screen is explicitly True.
    if has_hwnd and full_screen_arg is not True:
        target_hwnd: int | None = int(raw_hwnd)
    else:
        target_hwnd = None if (full_screen_arg is True or not has_hwnd) else int(raw_hwnd)

    region = _parse_region(args.get("region"))
    annotate = bool(args.get("annotate", False))
    do_ocr = bool(args.get("ocr", False))
    query = str(args.get("query") or "").strip()
    max_elements = int(args.get("max_elements") or 80)

    try:
        if annotate:
            cap, elements, annotated_b64 = await capture_annotated_som(
                target_hwnd=target_hwnd,
                region=region,
                query=query,
                max_elements=max_elements,
            )
            payload: dict[str, Any] = {
                "ok": True,
                "scope": cap.capture_scope,
                "annotated": True,
                "width": cap.width,
                "height": cap.height,
                "origin": [cap.origin_x, cap.origin_y],
                "scale": [round(cap.scale_x, 4), round(cap.scale_y, 4)],
                "hwnd": cap.hwnd,
                "process": cap.process,
                "element_count": len(elements),
                "elements": [e.to_dict() for e in elements],
            }
            if do_ocr:
                ocr_res = await extract_screen_ocr(cap.raw_bytes or cap.b64_jpeg)
                payload["ocr"] = ocr_res
            return ToolResult(
                ok=True,
                output=json.dumps(payload, ensure_ascii=False),
                summary=f"captured SoM {cap.capture_scope} ({len(elements)} marks)",
                image_b64=annotated_b64,
            )

        if region is not None:
            cap = await asyncio.to_thread(capture_region, region[0], region[1], region[2], region[3])
        else:
            cap = await asyncio.to_thread(capture_screen_on_demand, target_hwnd=target_hwnd)

        payload = {
            "ok": True,
            "scope": cap.capture_scope,
            "width": cap.width,
            "height": cap.height,
            "origin": [cap.origin_x, cap.origin_y],
            "scale": [round(cap.scale_x, 4), round(cap.scale_y, 4)],
            "hwnd": cap.hwnd,
            "process": cap.process,
            "bytes": cap.byte_size,
        }
        if do_ocr:
            payload["ocr"] = await extract_screen_ocr(cap.raw_bytes or cap.b64_jpeg)
        return ToolResult(
            ok=True,
            output=json.dumps(payload, ensure_ascii=False),
            summary=f"captured {cap.capture_scope} ({cap.width}x{cap.height})",
            image_b64=cap.b64_jpeg,
        )
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"screen_capture failed: {exc}")


async def _handle_gui_click_element(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    from core.vision_som import enumerate_uia_elements, get_last_som_element

    som_id = args.get("som_id")
    name = str(args.get("name") or "").strip()
    raw_hwnd = args.get("hwnd")
    target_hwnd = int(raw_hwnd) if isinstance(raw_hwnd, int) and raw_hwnd > 0 else None
    target = get_last_som_element(int(som_id)) if som_id is not None else None
    if target is None and name:
        found = await enumerate_uia_elements(query=name, max_elements=20, target_hwnd=target_hwnd)
        target = found[0] if found else None
    if target is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Element not found. Pass som_id, matching name, or x/y coordinates."}),
            summary="element not found",
        )
    click_type = str(args.get("click_type") or args.get("action") or "click").strip().lower()
    if click_type not in ("click", "double_click", "right_click"):
        click_type = "click"
    return await _handle_gui_mouse({"action": click_type, "x": target.center_x, "y": target.center_y}, ctx)


async def _handle_gui_set_value(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    text = str(args.get("text") or "")
    if args.get("som_id") is not None or args.get("name"):
        click_res = await _handle_gui_click_element(
            {"som_id": args.get("som_id"), "name": args.get("name"), "hwnd": args.get("hwnd"), "click_type": "click"},
            ctx,
        )
        if not click_res.ok:
            return click_res
    elif args.get("x") is not None and args.get("y") is not None:
        click_res = await _handle_gui_mouse({"action": "click", "x": args["x"], "y": args["y"]}, ctx)
        if not click_res.ok:
            return click_res
    if bool(args.get("clear", True)):
        await _handle_gui_keyboard({"action": "hotkey", "keys": ["ctrl", "a"]}, ctx)
        await _handle_gui_keyboard({"action": "press", "keys": ["backspace"]}, ctx)
    res = await _handle_gui_keyboard({"action": "type", "text": text}, ctx)
    if res.ok and bool(args.get("submit", False)):
        await _handle_gui_keyboard({"action": "press", "keys": ["enter"]}, ctx)
    return res


async def _handle_gui_act(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "").strip().lower()
    if action in ("click", "double_click", "right_click"):
        if args.get("x") is not None and args.get("y") is not None:
            return await _handle_gui_mouse(args, ctx)
        if args.get("som_id") is not None or args.get("name"):
            return await _handle_gui_click_element({**args, "click_type": action}, ctx)
        return await _handle_gui_mouse(args, ctx)
    if action in ("move", "drag", "scroll"):
        return await _handle_gui_mouse(args, ctx)
    if action in ("type", "press", "hotkey"):
        return await _handle_gui_keyboard(args, ctx)
    if action == "set_value":
        return await _handle_gui_set_value(args, ctx)
    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown gui_act action: {action!r}"}), summary="invalid gui_act action")


async def _handle_gui_annotated_screenshot(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _handle_screen_capture({**args, "annotate": True}, ctx)


def register_gui_tools(registry: ToolRegistry) -> None:
    """Register consolidated live Windows GUI / Computer-Use automation tools (3 visible tools)."""
    registry.register(
        ToolSpec(
            name="screen_capture",
            description="Capture a crisp screenshot of the full screen, a specific window (hwnd), or a region [x,y,w,h]. Supports annotate=true (Set-of-Mark numbered UI badges) and ocr=true (WinRT OCR text + word boxes).",
            parameters={
                "type": "object",
                "properties": {
                    "hwnd": {"type": ["integer", "null"]},
                    "full_screen": {"type": ["boolean", "null"]},
                    "region": {"type": ["array", "null"], "items": {"type": "integer"}, "description": "Optional [x, y, width, height] rectangle."},
                    "annotate": {"type": ["boolean", "null"], "description": "Overlay numbered Set-of-Mark badges on interactive UI elements."},
                    "ocr": {"type": ["boolean", "null"], "description": "Also run WinRT OCR returning text and word bounding boxes."},
                    "query": {"type": ["string", "null"], "description": "Optional UI element filter when annotate=true."},
                    "max_elements": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_screen_capture,
            mutating=False,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_inspect",
            description="Fast UI Automation inspection via warm daemon returning interactive buttons, inputs, tabs, and menus with som_id tags, bounding boxes, and screen center coordinates.",
            parameters={
                "type": "object",
                "properties": {
                    "hwnd": {"type": ["integer", "null"]},
                    "query": {"type": ["string", "null"], "description": "Optional substring filter by name, automation_id, or control_type."},
                    "max_elements": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_gui_inspect,
            mutating=False,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_act",
            description="Act on the Windows desktop: click, double_click, right_click, move, drag, scroll, type, press, hotkey, or set_value. Target by som_id, accessible name, or (x,y). Ctrl+Alt+Esc or top-left corner slam aborts.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["click", "double_click", "right_click", "move", "drag", "scroll", "type", "press", "hotkey", "set_value"],
                    },
                    "x": {"type": ["integer", "null"]},
                    "y": {"type": ["integer", "null"]},
                    "to_x": {"type": ["integer", "null"]},
                    "to_y": {"type": ["integer", "null"]},
                    "som_id": {"type": ["integer", "null"]},
                    "name": {"type": ["string", "null"]},
                    "hwnd": {"type": ["integer", "null"]},
                    "text": {"type": ["string", "null"]},
                    "keys": {"type": ["array", "null"], "items": {"type": "string"}},
                    "scroll_delta": {"type": ["integer", "null"]},
                    "clear": {"type": ["boolean", "null"]},
                    "submit": {"type": ["boolean", "null"]},
                    "interval_ms": {"type": ["integer", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_gui_act,
            mutating=True,
            worker_allowed=False,
            source="gui",
        )
    )

    # ── Backward-compatible hidden aliases ────────────────────────────────────
    for alias_name, fn, tier, mut in (
        ("gui_inspect_tree", _handle_gui_inspect, ToolTier.READ_ONLY, False),
        ("gui_find_elements", _handle_gui_inspect, ToolTier.READ_ONLY, False),
        ("gui_mouse", _handle_gui_mouse, ToolTier.SAFE_WRITE, True),
        ("gui_keyboard", _handle_gui_keyboard, ToolTier.SAFE_WRITE, True),
        ("gui_screenshot", _handle_screen_capture, ToolTier.READ_ONLY, False),
        ("gui_click_element", _handle_gui_click_element, ToolTier.SAFE_WRITE, True),
        ("gui_set_value", _handle_gui_set_value, ToolTier.SAFE_WRITE, True),
        ("gui_annotated_screenshot", _handle_gui_annotated_screenshot, ToolTier.READ_ONLY, False),
    ):
        registry.register(
            ToolSpec(
                name=alias_name,
                description=f"Legacy alias for {alias_name}.",
                parameters={"type": "object", "properties": {}},
                tier=tier,
                handler=fn,
                mutating=mut,
                worker_allowed=False,
                source="gui",
                hidden_from_llm=True,
            )
        )
