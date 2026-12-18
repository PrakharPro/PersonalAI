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
from core.vision import capture_screen_on_demand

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
    "printscreen": 0x2C,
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
            logger.debug("Ctrl+Alt+Esc global kill-switch hotkey could not be registered (may already be bound).")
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
    k = str(key_name or "").strip().lower()
    if k in _VK_MAP:
        return _VK_MAP[k]
    if len(k) == 1:
        if "a" <= k <= "z":
            return ord(k.upper())
        if "0" <= k <= "9":
            return ord(k)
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
                output=json.dumps({"ok": False, "error": f"Unknown som_id={som_id}. Call gui_annotated_screenshot or gui_find_elements first."}),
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
        await asyncio.sleep(0.04)

        def _do_mouse() -> dict[str, Any]:
            if x is not None and y is not None:
                ax, ay = _to_abs_virtual_coords(int(x), int(y))
                _send_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)
                time.sleep(0.02)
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
                time.sleep(0.05)
                tx, ty = _to_abs_virtual_coords(int(to_x), int(to_y))
                _send_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, tx, ty)
                time.sleep(0.05)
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
        interval_s = max(0.0, min(0.2, int(args.get("interval_ms") or 10) / 1000.0))
    except (TypeError, ValueError):
        interval_s = 0.01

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
            time.sleep(0.03)
            for vk in reversed(vks):
                _send_key_vk(vk, key_up=True)
            return {"ok": True, "action": "hotkey", "keys": keys}

        return {"ok": False, "error": f"Invalid keyboard action: {action!r}"}

    payload = await asyncio.to_thread(_do_kb)
    return ToolResult(ok=bool(payload.get("ok")), output=json.dumps(payload), summary=f"gui_keyboard {action}")


async def _handle_gui_inspect_tree(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only UIA tool."}), summary="unsupported OS")
    raw_hwnd = args.get("hwnd")
    try:
        max_depth = max(1, min(8, int(args.get("max_depth") or 4)))
    except (TypeError, ValueError):
        max_depth = 4
    try:
        max_nodes = max(10, min(250, int(args.get("max_nodes") or 100)))
    except (TypeError, ValueError):
        max_nodes = 100

    hwnd_expr = f"[IntPtr]({int(raw_hwnd)})" if isinstance(raw_hwnd, int) and raw_hwnd > 0 else "[IntPtr]::Zero"
    ps = (
        "Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes; "
        "$ae = [System.Windows.Automation.AutomationElement]; "
        f"$h = {hwnd_expr}; "
        "if ($h -ne [IntPtr]::Zero) { $root = $ae::FromHandle($h) } else { "
        "Add-Type -MemberDefinition '[DllImport(\"user32.dll\")] public static extern IntPtr GetForegroundWindow();' -Name U32 -Namespace Kiri; "
        "$root = $ae::FromHandle([Kiri.U32]::GetForegroundWindow()) }; "
        "$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker; "
        "$out = New-Object System.Collections.ArrayList; "
        "function Walk($el, $d) { "
        f"  if ($null -eq $el -or $d -gt {max_depth} -or $out.Count -ge {max_nodes}) {{ return }}; "
        "  try { "
        "    $r = $el.Current.BoundingRectangle; "
        "    if ($r.Width -gt 0 -and $r.Height -gt 0 -and -not [double]::IsInfinity($r.X)) { "
        "      $cx = [int]($r.X + $r.Width/2); $cy = [int]($r.Y + $r.Height/2); "
        "      [void]$out.Add([pscustomobject]@{ "
        "        name=$el.Current.Name; "
        "        control_type=$el.Current.ControlType.ProgrammaticName -replace '^ControlType\\.',''; "
        "        automation_id=$el.Current.AutomationId; "
        "        bbox=@([int]$r.X,[int]$r.Y,[int]$r.Width,[int]$r.Height); "
        "        center=@($cx,$cy); "
        "        enabled=$el.Current.IsEnabled "
        "      }) "
        "    } "
        "    $child = $walker.GetFirstChild($el); "
        "    while ($null -ne $child -and $out.Count -lt " + str(max_nodes) + ") { "
        "      Walk $child ($d + 1); $child = $walker.GetNextSibling($child) "
        "    } "
        "  } catch {} "
        "}; "
        "Walk $root 0; "
        "$out | ConvertTo-Json -Compress -Depth 4"
    )
    proc = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        ps,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=12.0)
    except TimeoutError:
        proc.kill()
        await proc.communicate()
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "UI Automation inspection timed out."}), summary="UIA timeout")

    raw_json = (out_b or b"").decode("utf-8", errors="replace").strip()
    if not raw_json:
        err_s = (err_b or b"").decode("utf-8", errors="replace").strip()
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": err_s or "No UI elements returned."}), summary="UIA empty")
    try:
        parsed = json.loads(raw_json)
        nodes = parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Failed parsing UIA JSON."}), summary="UIA parse err")

    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(nodes), "elements": nodes}, ensure_ascii=False),
        summary=f"inspected {len(nodes)} UI element(s)",
    )


async def _handle_gui_screenshot(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    raw_hwnd = args.get("hwnd")
    full_screen = bool(args.get("full_screen", True))
    hwnd = None if full_screen else (int(raw_hwnd) if isinstance(raw_hwnd, int) and raw_hwnd > 0 else None)
    try:
        cap = await asyncio.to_thread(capture_screen_on_demand, target_hwnd=hwnd)
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"screenshot failed: {exc}")
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "scope": cap.capture_scope,
                "width": cap.width,
                "height": cap.height,
                "bytes": cap.byte_size,
            },
            ensure_ascii=True,
        ),
        summary=f"captured {cap.capture_scope} ({cap.width}x{cap.height})",
        image_b64=cap.b64_jpeg,
    )


async def _handle_gui_find_elements(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    from core.vision_som import enumerate_uia_elements

    query = str(args.get("query") or "").strip()
    max_el = int(args.get("max_elements") or 40)
    elements = await enumerate_uia_elements(query=query, max_elements=max_el)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(elements), "elements": [e.to_dict() for e in elements]}, ensure_ascii=False),
        summary=f"found {len(elements)} UI element(s)",
    )


async def _handle_gui_click_element(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    from core.vision_som import enumerate_uia_elements, get_last_som_element

    som_id = args.get("som_id")
    name = str(args.get("name") or "").strip()
    target = get_last_som_element(int(som_id)) if som_id is not None else None
    if target is None and name:
        found = await enumerate_uia_elements(query=name, max_elements=15)
        target = found[0] if found else None
    if target is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Element not found. Pass som_id or matching name."}),
            summary="element not found",
        )
    click_type = str(args.get("click_type") or "click").strip().lower()
    if click_type not in ("click", "double_click", "right_click"):
        click_type = "click"
    return await _handle_gui_mouse({"action": click_type, "x": target.center_x, "y": target.center_y}, ctx)


async def _handle_gui_set_value(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    text = str(args.get("text") or "")
    click_res = await _handle_gui_click_element(
        {"som_id": args.get("som_id"), "name": args.get("name"), "click_type": "click"},
        ctx,
    )
    if not click_res.ok:
        return click_res
    if bool(args.get("clear", True)):
        await _handle_gui_keyboard({"action": "hotkey", "keys": ["ctrl", "a"]}, ctx)
        await _handle_gui_keyboard({"action": "press", "keys": ["backspace"]}, ctx)
    return await _handle_gui_keyboard({"action": "type", "text": text}, ctx)


async def _handle_gui_annotated_screenshot(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    import base64
    from core.vision import capture_active_screen_jpeg
    from core.vision_som import enumerate_uia_elements, render_som_overlay

    elements = await enumerate_uia_elements(
        query=str(args.get("query") or "").strip(),
        max_elements=int(args.get("max_elements") or 40),
    )
    raw_b64 = await asyncio.to_thread(capture_active_screen_jpeg)
    if not raw_b64:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Screenshot capture failed."}), summary="screenshot failed")
    raw_bytes = base64.b64decode(raw_b64)
    annotated_b64 = await asyncio.to_thread(render_som_overlay, raw_bytes, elements)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(elements), "elements": [e.to_dict() for e in elements]}, ensure_ascii=False),
        summary=f"annotated screenshot ({len(elements)} marks)",
        image_b64=annotated_b64,
    )


def register_gui_tools(registry: ToolRegistry) -> None:
    """Register live Windows GUI / Computer-Use automation tools."""
    registry.register(
        ToolSpec(
            name="gui_inspect_tree",
            description="Inspect the Windows UI Automation accessibility tree of the foreground or target window (returns buttons/inputs/menus with exact screen center coordinates).",
            parameters={
                "type": "object",
                "properties": {
                    "hwnd": {"type": ["integer", "null"]},
                    "max_depth": {"type": ["integer", "null"]},
                    "max_nodes": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_gui_inspect_tree,
            mutating=False,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_mouse",
            description="Control the physical mouse cursor (move, click, double_click, right_click, drag, scroll). Automatically ghosts Kiri's overlay during clicks; Ctrl+Alt+Esc or top-left corner slam aborts.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["move", "click", "double_click", "right_click", "drag", "scroll"]},
                    "x": {"type": ["integer", "null"]},
                    "y": {"type": ["integer", "null"]},
                    "som_id": {"type": ["integer", "null"], "description": "Optional Set-of-Mark ID from gui_annotated_screenshot or gui_find_elements."},
                    "to_x": {"type": ["integer", "null"]},
                    "to_y": {"type": ["integer", "null"]},
                    "scroll_delta": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_gui_mouse,
            mutating=True,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_keyboard",
            description="Type Unicode text, press keys, or send chord hotkeys (e.g. ['ctrl', 's']) to the active Windows application.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["type", "press", "hotkey"]},
                    "text": {"type": ["string", "null"]},
                    "keys": {"type": ["array", "null"], "items": {"type": "string"}},
                    "interval_ms": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_gui_keyboard,
            mutating=True,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_screenshot",
            description="Capture a screenshot of the full screen or a specific window HWND for visual verification.",
            parameters={
                "type": "object",
                "properties": {
                    "hwnd": {"type": ["integer", "null"]},
                    "full_screen": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_gui_screenshot,
            mutating=False,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_find_elements",
            description="Find interactive Windows UI Automation elements in the foreground window with numbered som_id tags and coordinates.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": ["string", "null"], "description": "Optional substring filter by name, automation_id, or control_type."},
                    "max_elements": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_gui_find_elements,
            mutating=False,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_click_element",
            description="Precision-click a Windows UI element by som_id (from gui_find_elements / gui_annotated_screenshot) or accessible name.",
            parameters={
                "type": "object",
                "properties": {
                    "som_id": {"type": ["integer", "null"]},
                    "name": {"type": ["string", "null"]},
                    "click_type": {"type": ["string", "null"], "enum": ["click", "double_click", "right_click", None]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_gui_click_element,
            mutating=True,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_set_value",
            description="Focus a Windows UI input element by som_id or name, optionally clear it, and type text.",
            parameters={
                "type": "object",
                "properties": {
                    "som_id": {"type": ["integer", "null"]},
                    "name": {"type": ["string", "null"]},
                    "text": {"type": "string"},
                    "clear": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_gui_set_value,
            mutating=True,
            worker_allowed=False,
            source="gui",
        )
    )
    registry.register(
        ToolSpec(
            name="gui_annotated_screenshot",
            description="Capture a Set-of-Mark screenshot annotated with numbered bounding boxes on interactive Windows UI elements.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": ["string", "null"]},
                    "max_elements": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_gui_annotated_screenshot,
            mutating=False,
            worker_allowed=False,
            source="gui",
        )
    )
