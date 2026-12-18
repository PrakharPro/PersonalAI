from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)


def _find_start_menu_shortcut(query: str) -> Path | None:
    q = query.strip().lower()
    if not q:
        return None
    roots: list[Path] = []
    for env_k in ("APPDATA", "PROGRAMDATA"):
        val = os.environ.get(env_k, "").strip()
        if val:
            cand = Path(val) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            if cand.is_dir():
                roots.append(cand)
    best: Path | None = None
    for root in roots:
        for lnk in root.rglob("*.lnk"):
            stem = lnk.stem.lower()
            if stem == q:
                return lnk
            if q in stem and best is None:
                best = lnk
    return best


async def _handle_app_launch(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    target = str(args.get("target") or "").strip()
    if not target:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "target must not be empty."}), summary="empty target")
    extra_args = [str(a) for a in (args.get("args") or []) if a is not None]
    cwd_raw = args.get("cwd")
    cwd = str(Path(os.path.expandvars(os.path.expanduser(str(cwd_raw)))).resolve(strict=False)) if isinstance(cwd_raw, str) and cwd_raw.strip() else None

    def _launch() -> dict[str, Any]:
        # URLs or URI schemes (https://, ms-settings:, spotify:, etc.)
        if "://" in target or (":" in target and not (len(target) >= 2 and target[1] == ":") and " " not in target):
            os.startfile(target)  # type: ignore[attr-defined]
            return {"ok": True, "launched": target, "method": "startfile_uri"}

        expanded = Path(os.path.expandvars(os.path.expanduser(target)))
        if expanded.exists():
            if extra_args and expanded.suffix.lower() in (".exe", ".bat", ".cmd", ".com"):
                proc = subprocess.Popen([str(expanded), *extra_args], cwd=cwd)
                return {"ok": True, "launched": str(expanded), "pid": proc.pid, "method": "popen"}
            os.startfile(str(expanded))  # type: ignore[attr-defined]
            return {"ok": True, "launched": str(expanded), "method": "startfile_path"}

        resolved_bin = shutil.which(target)
        if resolved_bin:
            proc = subprocess.Popen([resolved_bin, *extra_args], cwd=cwd)
            return {"ok": True, "launched": resolved_bin, "pid": proc.pid, "method": "path_bin"}

        shortcut = _find_start_menu_shortcut(target)
        if shortcut is not None:
            os.startfile(str(shortcut))  # type: ignore[attr-defined]
            return {"ok": True, "launched": str(shortcut), "method": "start_menu_shortcut"}

        # Final fallback: Windows shell Start-Process
        os.startfile(target)  # type: ignore[attr-defined]
        return {"ok": True, "launched": target, "method": "startfile_fallback"}

    try:
        payload = await asyncio.to_thread(_launch)
        return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=False), summary=f"launched {target}")
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"launch failed: {exc}")


def _enumerate_windows_win32(include_minimized: bool = True) -> list[dict[str, Any]]:
    if sys.platform != "win32":
        return []
    import ctypes.wintypes as wt

    user32 = ctypes.windll.user32
    fg_hwnd = int(user32.GetForegroundWindow() or 0)
    results: list[dict[str, Any]] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    class RECT(ctypes.Structure):
        _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        is_min = bool(user32.IsIconic(hwnd))
        if is_min and not include_minimized:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        try:
            proc_name = psutil.Process(int(pid.value)).name()
        except Exception:
            pass
        rc = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rc))
        results.append(
            {
                "hwnd": int(hwnd),
                "pid": int(pid.value),
                "process": proc_name,
                "title": title[:200],
                "rect": [int(rc.left), int(rc.top), int(rc.right - rc.left), int(rc.bottom - rc.top)],
                "is_minimized": is_min,
                "is_maximized": bool(user32.IsZoomed(hwnd)),
                "is_foreground": int(hwnd) == fg_hwnd,
            }
        )
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return results


async def _handle_window_list(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    include_min = bool(args.get("include_minimized", True))
    wins = await asyncio.to_thread(_enumerate_windows_win32, include_min)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(wins), "windows": wins}, ensure_ascii=False),
        summary=f"listed {len(wins)} window(s)",
    )


async def _handle_window_control(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only tool."}), summary="unsupported OS")
    action = str(args.get("action") or "").strip().lower()
    if action not in ("focus", "minimize", "maximize", "restore", "close", "move_resize"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Invalid action: {action!r}"}), summary="invalid action")

    raw_hwnd = args.get("hwnd")
    title_q = str(args.get("title_contains") or "").strip().lower()
    proc_q = str(args.get("process") or "").strip().lower()

    def _exec() -> dict[str, Any]:
        user32 = ctypes.windll.user32
        target_hwnd: int | None = int(raw_hwnd) if isinstance(raw_hwnd, int) and raw_hwnd > 0 else None
        matched_title = ""
        if target_hwnd is None:
            for w in _enumerate_windows_win32(True):
                if title_q and title_q not in w["title"].lower():
                    continue
                if proc_q and proc_q not in w["process"].lower():
                    continue
                if title_q or proc_q:
                    target_hwnd = int(w["hwnd"])
                    matched_title = w["title"]
                    break
        if target_hwnd is None:
            return {"ok": False, "error": "No matching window found."}

        SW_MINIMIZE = 6
        SW_MAXIMIZE = 3
        SW_RESTORE = 9
        WM_CLOSE = 0x0010

        if action == "minimize":
            user32.ShowWindow(target_hwnd, SW_MINIMIZE)
        elif action == "maximize":
            user32.ShowWindow(target_hwnd, SW_MAXIMIZE)
        elif action == "restore":
            user32.ShowWindow(target_hwnd, SW_RESTORE)
        elif action == "focus":
            if user32.IsIconic(target_hwnd):
                user32.ShowWindow(target_hwnd, SW_RESTORE)
            user32.BringWindowToTop(target_hwnd)
            user32.SetForegroundWindow(target_hwnd)
        elif action == "close":
            user32.PostMessageW(target_hwnd, WM_CLOSE, 0, 0)
        elif action == "move_resize":
            x = int(args.get("x") or 0)
            y = int(args.get("y") or 0)
            w_px = max(100, int(args.get("width") or 800))
            h_px = max(100, int(args.get("height") or 600))
            if user32.IsIconic(target_hwnd) or user32.IsZoomed(target_hwnd):
                user32.ShowWindow(target_hwnd, SW_RESTORE)
            user32.MoveWindow(target_hwnd, x, y, w_px, h_px, True)
        return {"ok": True, "action": action, "hwnd": target_hwnd, "title": matched_title}

    payload = await asyncio.to_thread(_exec)
    return ToolResult(ok=bool(payload.get("ok")), output=json.dumps(payload, ensure_ascii=False), summary=f"window {action}")


async def _handle_process_list(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    name_filter = str(args.get("name_filter") or "").strip().lower()
    sort_by = str(args.get("sort_by") or "memory").strip().lower()
    try:
        limit = max(1, min(100, int(args.get("limit") or 30)))
    except (TypeError, ValueError):
        limit = 30

    def _scan() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
            try:
                info = p.info
                pname = str(info.get("name") or "")
                if name_filter and name_filter not in pname.lower():
                    continue
                mem_mb = round((info["memory_info"].rss / (1024 * 1024)) if info.get("memory_info") else 0.0, 1)
                rows.append(
                    {
                        "pid": int(info["pid"]),
                        "name": pname,
                        "cpu_pct": round(float(info.get("cpu_percent") or 0.0), 1),
                        "ram_mb": mem_mb,
                    }
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if sort_by == "cpu":
            rows.sort(key=lambda r: r["cpu_pct"], reverse=True)
        elif sort_by == "name":
            rows.sort(key=lambda r: r["name"].lower())
        else:
            rows.sort(key=lambda r: r["ram_mb"], reverse=True)
        return rows[:limit]

    items = await asyncio.to_thread(_scan)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(items), "processes": items}, ensure_ascii=False),
        summary=f"listed {len(items)} process(es)",
    )


async def _handle_process_kill(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    raw_pid = args.get("pid")
    name_q = str(args.get("name") or "").strip().lower()
    force = bool(args.get("force", False))
    protected_pids = {os.getpid(), os.getppid()}

    def _kill() -> dict[str, Any]:
        targets: list[psutil.Process] = []
        if isinstance(raw_pid, int) and raw_pid > 0:
            if raw_pid in protected_pids:
                return {"ok": False, "error": "Refusing to terminate Kiri's own running process."}
            try:
                targets.append(psutil.Process(raw_pid))
            except psutil.NoSuchProcess:
                return {"ok": False, "error": f"No process found with PID {raw_pid}."}
        elif name_q:
            for p in psutil.process_iter(["pid", "name"]):
                try:
                    if p.info["pid"] in protected_pids:
                        continue
                    pname = str(p.info.get("name") or "").lower()
                    if pname == name_q or pname == f"{name_q}.exe":
                        targets.append(p)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        else:
            return {"ok": False, "error": "Provide pid or name."}

        if not targets:
            return {"ok": False, "error": f"No matching processes found for {name_q or raw_pid}."}

        killed: list[int] = []
        errors: list[str] = []
        for p in targets:
            try:
                if force:
                    p.kill()
                else:
                    p.terminate()
                killed.append(p.pid)
            except Exception as exc:
                errors.append(f"pid {p.pid}: {exc}")
        return {"ok": bool(killed), "killed_pids": killed, "errors": errors}

    payload = await asyncio.to_thread(_kill)
    return ToolResult(
        ok=bool(payload.get("ok")),
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"terminated {len(payload.get('killed_pids', []))} process(es)",
    )


async def _handle_clipboard_read(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only tool."}), summary="unsupported OS")

    def _read() -> dict[str, Any]:
        import win32clipboard
        import win32con

        for _ in range(3):
            try:
                win32clipboard.OpenClipboard()
                break
            except Exception:
                time.sleep(0.05)
        else:
            return {"ok": False, "error": "Clipboard is locked by another application."}
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                return {"ok": True, "kind": "text", "text": str(text or "")}
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_HDROP):
                files = list(win32clipboard.GetClipboardData(win32con.CF_HDROP) or ())
                return {"ok": True, "kind": "files", "files": files}
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_DIB):
                return {"ok": True, "kind": "image_dib"}
            return {"ok": True, "kind": "empty", "text": ""}
        finally:
            win32clipboard.CloseClipboard()

    payload = await asyncio.to_thread(_read)
    img_b64: str | None = None
    if payload.get("kind") == "image_dib":
        def _grab_img() -> tuple[str | None, int, int]:
            import base64 as _b64
            import io as _io
            from PIL import Image, ImageGrab

            grabbed = ImageGrab.grabclipboard()
            if isinstance(grabbed, Image.Image):
                buf = _io.BytesIO()
                grabbed.convert("RGB").save(buf, format="JPEG", quality=82)
                return _b64.b64encode(buf.getvalue()).decode("ascii"), grabbed.width, grabbed.height
            return None, 0, 0

        img_b64, iw, ih = await asyncio.to_thread(_grab_img)
        if img_b64:
            payload = {"ok": True, "kind": "image", "width": iw, "height": ih}
    return ToolResult(
        ok=bool(payload.get("ok")),
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"read clipboard ({payload.get('kind', 'err')})",
        image_b64=img_b64,
    )


async def _handle_clipboard_write(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only tool."}), summary="unsupported OS")
    text = str(args.get("text") if args.get("text") is not None else "")

    def _write() -> dict[str, Any]:
        import win32clipboard
        import win32con

        for _ in range(3):
            try:
                win32clipboard.OpenClipboard()
                break
            except Exception:
                time.sleep(0.05)
        else:
            return {"ok": False, "error": "Clipboard is locked by another application."}
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
            return {"ok": True, "chars": len(text)}
        finally:
            win32clipboard.CloseClipboard()

    payload = await asyncio.to_thread(_write)
    return ToolResult(ok=bool(payload.get("ok")), output=json.dumps(payload, ensure_ascii=False), summary=f"copied {len(text)} chars to clipboard")


def _send_vk_key(vk: int) -> None:
    if sys.platform != "win32":
        return
    KEYEVENTF_KEYUP = 0x0002
    ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
    ctypes.windll.user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


async def _handle_system_control(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "").strip().lower()
    value = args.get("value")

    if action == "telemetry":
        def _tele() -> dict[str, Any]:
            vm = psutil.virtual_memory()
            batt = psutil.sensors_battery()
            disks = []
            for part in psutil.disk_partitions(all=False):
                try:
                    u = psutil.disk_usage(part.mountpoint)
                    disks.append(
                        {
                            "mount": part.mountpoint,
                            "free_gb": round(u.free / (1024**3), 2),
                            "total_gb": round(u.total / (1024**3), 2),
                            "used_pct": u.percent,
                        }
                    )
                except OSError:
                    continue
            return {
                "ok": True,
                "cpu_pct": psutil.cpu_percent(interval=0.1),
                "ram_used_pct": vm.percent,
                "ram_avail_gb": round(vm.available / (1024**3), 2),
                "ram_total_gb": round(vm.total / (1024**3), 2),
                "battery": (
                    {"percent": round(batt.percent, 1), "plugged": bool(batt.power_plugged)}
                    if batt is not None
                    else None
                ),
                "disks": disks,
            }

        payload = await asyncio.to_thread(_tele)
        return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=True), summary="system telemetry")

    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only system control."}), summary="unsupported OS")

    if action == "media_key":
        key_map = {
            "play_pause": 0xB3,
            "play": 0xB3,
            "pause": 0xB3,
            "next": 0xB0,
            "prev": 0xB1,
            "previous": 0xB1,
            "stop": 0xB2,
            "vol_up": 0xAF,
            "vol_down": 0xAE,
            "mute": 0xAD,
        }
        vk = key_map.get(str(value or "").strip().lower())
        if vk is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown media key: {value!r}"}), summary="invalid media key")
        await asyncio.to_thread(_send_vk_key, vk)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "action": action, "key": str(value)}), summary=f"media key {value}")

    if action == "volume_mute":
        await asyncio.to_thread(_send_vk_key, 0xAD)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "action": "volume_mute"}), summary="toggled mute")

    if action == "volume_set":
        try:
            pct = max(0, min(100, int(value)))
        except (TypeError, ValueError):
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "value must be integer 0..100"}), summary="invalid volume")
        # Reset to 0 via 50 vol-down steps, then step up (2% per VK_VOLUME_UP step)
        def _set_vol() -> None:
            for _ in range(50):
                _send_vk_key(0xAE)
            for _ in range(pct // 2):
                _send_vk_key(0xAF)

        await asyncio.to_thread(_set_vol)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "volume_pct": pct}), summary=f"set volume ~{pct}%")

    if action == "brightness_set":
        try:
            pct = max(0, min(100, int(value)))
        except (TypeError, ValueError):
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "value must be integer 0..100"}), summary="invalid brightness")
        cmd = f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1,{pct})"
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, err_b = await proc.communicate()
        ok = proc.returncode == 0
        return ToolResult(
            ok=ok,
            output=json.dumps({"ok": ok, "brightness_pct": pct, "error": err_b.decode("utf-8", errors="replace").strip() if not ok else ""}),
            summary=f"brightness -> {pct}%",
        )

    if action == "notify":
        title = str(args.get("title") or "Kiri").replace("'", "''")
        msg = str(args.get("message") or value or "").replace("'", "''")
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
            "$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
            f"$nodes = $tpl.GetElementsByTagName('text'); $nodes.Item(0).AppendChild($tpl.CreateTextNode('{title}')) > $null; "
            f"$nodes.Item(1).AppendChild($tpl.CreateTextNode('{msg}')) > $null;"
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl);"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Desktop Friend').Show($toast)"
        )
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()
        return ToolResult(ok=True, output=json.dumps({"ok": True, "notified": True, "title": title}), summary=f"sent toast '{title}'")

    if action == "lock":
        await asyncio.to_thread(ctypes.windll.user32.LockWorkStation)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "action": "lock"}), summary="locked workstation")

    if action == "sleep":
        await asyncio.to_thread(ctypes.windll.powrprof.SetSuspendState, False, True, False)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "action": "sleep"}), summary="suspended PC")

    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown system_control action: {action!r}"}), summary="invalid action")


def register_os_tools(registry: ToolRegistry) -> None:
    """Register Windows OS, app, window, process, clipboard, and system control tools."""
    registry.register(
        ToolSpec(
            name="app_launch",
            description="Launch any Windows application (by name, Start Menu shortcut, executable path), open any file with its default app, or open a URL/URI.",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "App name, executable path, file path, or URL."},
                    "args": {"type": ["array", "null"], "items": {"type": "string"}},
                    "cwd": {"type": ["string", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_app_launch,
            mutating=True,
            worker_allowed=False,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="window_list",
            description="List all visible Windows top-level windows with HWND, PID, process name, title, and bounds.",
            parameters={
                "type": "object",
                "properties": {
                    "include_minimized": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_window_list,
            mutating=False,
            worker_allowed=True,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="window_control",
            description="Focus, minimize, maximize, restore, close, or move/resize a Windows window by HWND, title substring, or process name.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["focus", "minimize", "maximize", "restore", "close", "move_resize"]},
                    "hwnd": {"type": ["integer", "null"]},
                    "title_contains": {"type": ["string", "null"]},
                    "process": {"type": ["string", "null"]},
                    "x": {"type": ["integer", "null"]},
                    "y": {"type": ["integer", "null"]},
                    "width": {"type": ["integer", "null"]},
                    "height": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_window_control,
            mutating=True,
            worker_allowed=False,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="process_list",
            description="List running Windows processes with PID, CPU%, and RAM usage.",
            parameters={
                "type": "object",
                "properties": {
                    "name_filter": {"type": ["string", "null"]},
                    "sort_by": {"type": ["string", "null"], "enum": ["cpu", "memory", "name", None]},
                    "limit": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_process_list,
            mutating=False,
            worker_allowed=True,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="process_kill",
            description="Terminate a running process by PID or process name.",
            parameters={
                "type": "object",
                "properties": {
                    "pid": {"type": ["integer", "null"]},
                    "name": {"type": ["string", "null"]},
                    "force": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_process_kill,
            mutating=True,
            worker_allowed=False,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="clipboard_read",
            description="Read current text or copied file paths from the Windows clipboard.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_clipboard_read,
            mutating=False,
            worker_allowed=False,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="clipboard_write",
            description="Write text to the Windows clipboard.",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_clipboard_write,
            mutating=True,
            worker_allowed=False,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="system_control",
            description="Control system volume, media keys, display brightness, Windows toast notifications, lock/sleep, or query CPU/RAM/disk/battery telemetry.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["volume_set", "volume_mute", "media_key", "brightness_set", "notify", "telemetry", "lock", "sleep"],
                    },
                    "value": {"type": ["string", "integer", "null"]},
                    "title": {"type": ["string", "null"]},
                    "message": {"type": ["string", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_system_control,
            mutating=True,
            worker_allowed=False,
            source="os",
        )
    )
