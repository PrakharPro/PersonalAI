from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import logging
import os
import shutil
import socket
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


_WINDOWS_APP_CANDIDATES: dict[str, tuple[str, tuple[str, ...]]] = {
    "chrome": (
        "chrome.exe",
        (
            r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
            r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
            r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
        ),
    ),
    "edge": (
        "msedge.exe",
        (
            r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
            r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        ),
    ),
    "brave": (
        "brave.exe",
        (
            r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe",
        ),
    ),
    "firefox": (
        "firefox.exe",
        (
            r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
            r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
        ),
    ),
    "code": (
        "Code.exe",
        (
            r"%LocalAppData%\Programs\Microsoft VS Code\Code.exe",
            r"%ProgramFiles%\Microsoft VS Code\Code.exe",
        ),
    ),
}

_APP_ALIAS_MAP: dict[str, str] = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "chrome.exe": "chrome",
    "edge": "edge",
    "msedge": "edge",
    "microsoft edge": "edge",
    "msedge.exe": "edge",
    "brave": "brave",
    "brave browser": "brave",
    "brave.exe": "brave",
    "firefox": "firefox",
    "mozilla firefox": "firefox",
    "firefox.exe": "firefox",
    "vscode": "code",
    "vs code": "code",
    "code": "code",
}


def resolve_desktop_app_executable(target: str) -> Path | None:
    """Resolve a known desktop app (chrome/edge/brave/firefox/vscode) to its real executable path."""
    raw = str(target or "").strip()
    if not raw:
        return None
    alias = _APP_ALIAS_MAP.get(raw.lower())
    entry = _WINDOWS_APP_CANDIDATES.get(alias) if alias else None
    exe_names: list[str] = []
    if entry:
        exe_names.append(entry[0])
        for cand_tmpl in entry[1]:
            cand = Path(os.path.expandvars(cand_tmpl))
            if cand.is_file():
                return cand
    else:
        exe_names.append(raw if raw.lower().endswith(".exe") else f"{raw}.exe")

    if sys.platform == "win32":
        try:
            import winreg

            for reg_root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for ename in exe_names:
                    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{ename}"
                    try:
                        with winreg.OpenKey(reg_root, subkey) as k:
                            val, _ = winreg.QueryValueEx(k, "")
                            if val:
                                p = Path(str(val).strip('"'))
                                if p.is_file():
                                    return p
                    except OSError:
                        continue
        except Exception:
            pass

    for ename in exe_names:
        found = shutil.which(ename)
        if found:
            return Path(found)
    return None


async def _handle_app_launch(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    target = str(args.get("target") or "").strip()
    if not target:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "target must not be empty."}), summary="empty target")
    extra_args = [str(a) for a in (args.get("args") or []) if a is not None]
    cwd_raw = args.get("cwd")
    cwd = str(Path(os.path.expandvars(os.path.expanduser(str(cwd_raw)))).resolve(strict=False)) if isinstance(cwd_raw, str) and cwd_raw.strip() else None

    def _launch() -> dict[str, Any]:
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

        resolved_app = resolve_desktop_app_executable(target)
        if resolved_app is not None:
            proc = subprocess.Popen([str(resolved_app), *extra_args], cwd=cwd)
            return {"ok": True, "launched": str(resolved_app), "pid": proc.pid, "method": "resolved_app_exe"}

        resolved_bin = shutil.which(target)
        if resolved_bin:
            proc = subprocess.Popen([resolved_bin, *extra_args], cwd=cwd)
            return {"ok": True, "launched": resolved_bin, "pid": proc.pid, "method": "path_bin"}

        shortcut = _find_start_menu_shortcut(target)
        if shortcut is not None:
            os.startfile(str(shortcut))  # type: ignore[attr-defined]
            return {"ok": True, "launched": str(shortcut), "method": "start_menu_shortcut"}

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


def _force_foreground_win32(hwnd: int) -> bool:
    """Reliable Windows 10/11 SetForegroundWindow using AttachThreadInput unlock."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    SW_RESTORE = 9
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)

    fg = user32.GetForegroundWindow()
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)

    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
            attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
        user32.BringWindowToTop(hwnd)
        ok = bool(user32.SetForegroundWindow(hwnd))
        if not ok:
            # Brief Alt tap satisfies Windows foreground lock fallback.
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 0x0002, 0)
            ok = bool(user32.SetForegroundWindow(hwnd))
        if not ok:
            try:
                user32.SwitchToThisWindow(hwnd, True)
                ok = True
            except Exception:
                pass
        return ok
    finally:
        if attached_tgt:
            user32.AttachThreadInput(cur_tid, tgt_tid, False)
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)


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
    if action == "list":
        return await _handle_window_list(args, _ctx)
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

        focused_ok = True
        if action == "minimize":
            user32.ShowWindow(target_hwnd, SW_MINIMIZE)
        elif action == "maximize":
            user32.ShowWindow(target_hwnd, SW_MAXIMIZE)
        elif action == "restore":
            user32.ShowWindow(target_hwnd, SW_RESTORE)
        elif action == "focus":
            focused_ok = _force_foreground_win32(target_hwnd)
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
        return {"ok": focused_ok, "action": action, "hwnd": target_hwnd, "title": matched_title}

    payload = await asyncio.to_thread(_exec)
    return ToolResult(ok=bool(payload.get("ok")), output=json.dumps(payload, ensure_ascii=False), summary=f"window {action}")


async def _handle_process_list(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    name_filter = str(args.get("name_filter") or "").strip().lower()
    sort_by = str(args.get("sort_by") or "memory").strip().lower()
    try:
        limit = max(1, min(120, int(args.get("limit") or 30)))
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


def _list_ports_sync(port_filter: int | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[tuple[int, int | None, str]] = set()
    for conn in psutil.net_connections(kind="inet"):
        if not conn.laddr:
            continue
        if conn.status != psutil.CONN_LISTEN and conn.type != socket.SOCK_DGRAM:
            continue
        port = int(conn.laddr.port)
        if port_filter is not None and port != port_filter:
            continue
        key = (port, conn.pid, str(conn.type))
        if key in seen:
            continue
        seen.add(key)
        pname = ""
        cmdline = ""
        if conn.pid:
            try:
                proc = psutil.Process(conn.pid)
                pname = proc.name()
                cmdline = " ".join(proc.cmdline())[:180]
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        rows.append(
            {
                "port": port,
                "addr": str(conn.laddr.ip),
                "proto": "tcp" if conn.type == socket.SOCK_STREAM else "udp",
                "pid": conn.pid,
                "process": pname,
                "cmdline": cmdline,
            }
        )
    rows.sort(key=lambda r: r["port"])
    return rows


async def _handle_process_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        return await _handle_process_list(args, ctx)
    if action == "kill":
        return await _handle_process_kill(args, ctx)
    if action == "list_ports":
        pf = int(args["port"]) if isinstance(args.get("port"), int) else None
        rows = await asyncio.to_thread(_list_ports_sync, pf)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(rows), "ports": rows[:150]}, ensure_ascii=False),
            summary=f"listed {len(rows)} listening port(s)",
        )
    if action == "kill_port":
        try:
            port = int(args.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if port <= 0:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Provide valid integer port."}), summary="invalid port")
        rows = await asyncio.to_thread(_list_ports_sync, port)
        pids = sorted({int(r["pid"]) for r in rows if r.get("pid")})
        if not pids:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"No process listening on port {port}."}), summary=f"port {port} idle")
        killed: list[int] = []
        errors: list[str] = []
        force = bool(args.get("force", True))
        protected = {os.getpid(), os.getppid()}
        for pid in pids:
            if pid in protected:
                errors.append(f"Refusing to kill Kiri PID {pid}")
                continue
            try:
                p = psutil.Process(pid)
                p.kill() if force else p.terminate()
                killed.append(pid)
            except Exception as exc:
                errors.append(f"pid {pid}: {exc}")
        return ToolResult(
            ok=bool(killed),
            output=json.dumps({"ok": bool(killed), "port": port, "killed_pids": killed, "errors": errors}),
            summary=f"killed {len(killed)} proc(s) on port {port}",
        )
    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown process_manage action: {action!r}"}), summary="invalid action")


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
            from PIL import Image, ImageGrab

            grabbed = ImageGrab.grabclipboard()
            if isinstance(grabbed, Image.Image):
                buf = io.BytesIO()
                grabbed.convert("RGB").save(buf, format="JPEG", quality=85)
                return base64.b64encode(buf.getvalue()).decode("ascii"), grabbed.width, grabbed.height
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
    image_path = str(args.get("image_path") or "").strip()
    if image_path:
        def _write_img() -> dict[str, Any]:
            import win32clipboard
            import win32con
            from PIL import Image

            p = Path(os.path.expandvars(os.path.expanduser(image_path)))
            if not p.is_file():
                return {"ok": False, "error": f"Image not found: {p}"}
            with Image.open(p) as im:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "BMP")
                dib = buf.getvalue()[14:]  # Strip 14-byte BMP header -> CF_DIB
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_DIB, dib)
            finally:
                win32clipboard.CloseClipboard()
            return {"ok": True, "kind": "image", "path": str(p)}

        payload = await asyncio.to_thread(_write_img)
        return ToolResult(ok=bool(payload.get("ok")), output=json.dumps(payload, ensure_ascii=False), summary="copied image to clipboard")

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
            return {"ok": True, "kind": "text", "chars": len(text)}
        finally:
            win32clipboard.CloseClipboard()

    payload = await asyncio.to_thread(_write)
    return ToolResult(ok=bool(payload.get("ok")), output=json.dumps(payload, ensure_ascii=False), summary=f"copied {len(text)} chars to clipboard")


async def _handle_clipboard(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "read").strip().lower()
    if action == "write":
        return await _handle_clipboard_write(args, ctx)
    return await _handle_clipboard_read(args, ctx)


def _send_vk_key(vk: int) -> None:
    if sys.platform != "win32":
        return
    KEYEVENTF_KEYUP = 0x0002
    ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
    ctypes.windll.user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


def _set_volume_coreaudio(pct: int) -> bool:
    """Instant exact CoreAudio IAudioEndpointVolume::SetMasterVolumeLevelScalar via ctypes/comtypes."""
    scalar = max(0.0, min(1.0, pct / 100.0))
    # First try pycaw if installed
    try:
        from pycaw.pycaw import AudioUtilities  # type: ignore[import-not-found]

        devices = AudioUtilities.GetSpeakers()
        endpoint = getattr(devices, "EndpointVolume", None)
        if endpoint is not None:
            endpoint.SetMasterVolumeLevelScalar(scalar, None)
            return True
    except Exception:
        pass

    # Pure ctypes COM fallback (works on stock Windows without extra packages)
    try:
        import uuid

        ole32 = ctypes.oledll.ole32
        ole32.CoInitialize(None)
        try:
            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_ulong),
                    ("Data2", ctypes.c_ushort),
                    ("Data3", ctypes.c_ushort),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

                @classmethod
                def from_str(cls, s: str) -> GUID:
                    u = uuid.UUID(s)
                    return cls.from_buffer_copy(u.bytes_le)

            CLSID_MMDeviceEnumerator = GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
            IID_IMMDeviceEnumerator = GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            IID_IAudioEndpointVolume = GUID.from_str("{5CDF2C82-841E-4546-9722-0CF74078229A}")

            enum_ptr = ctypes.c_void_p()
            hr = ole32.CoCreateInstance(
                ctypes.byref(CLSID_MMDeviceEnumerator),
                None,
                1,  # CLSCTX_INPROC_SERVER
                ctypes.byref(IID_IMMDeviceEnumerator),
                ctypes.byref(enum_ptr),
            )
            if hr != 0 or not enum_ptr.value:
                return False

            # IMMDeviceEnumerator::GetDefaultAudioEndpoint (vtable index 4)
            vtable = ctypes.cast(enum_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            get_default = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
            )(vtable[4])
            dev_ptr = ctypes.c_void_p()
            hr = get_default(enum_ptr, 0, 1, ctypes.byref(dev_ptr))  # eRender=0, eMultimedia=1
            if hr != 0 or not dev_ptr.value:
                return False

            # IMMDevice::Activate (vtable index 3)
            dvtable = ctypes.cast(dev_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            activate = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
            )(dvtable[3])
            vol_ptr = ctypes.c_void_p()
            hr = activate(dev_ptr, ctypes.byref(IID_IAudioEndpointVolume), 1, None, ctypes.byref(vol_ptr))
            if hr != 0 or not vol_ptr.value:
                return False

            # IAudioEndpointVolume::SetMasterVolumeLevelScalar (vtable index 7)
            vvtable = ctypes.cast(vol_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            set_scalar = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p
            )(vvtable[7])
            hr = set_scalar(vol_ptr, ctypes.c_float(scalar), None)

            # Release COM objects cleanly (vtable index 2)
            for ptr in (vol_ptr, dev_ptr, enum_ptr):
                if ptr.value:
                    pt = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                    ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(pt[2])(ptr)
            return hr == 0
        finally:
            ole32.CoUninitialize()
    except Exception:
        return False


def _pc_usage_summary_sync(limit: int = 8) -> dict[str, Any]:
    """Compact foreground window + top apps summary (replaces deleted pc_awareness.py)."""
    wins = _enumerate_windows_win32(include_minimized=False)
    fg = next((w for w in wins if w.get("is_foreground")), None)
    top_procs: list[dict[str, Any]] = []
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            mi = p.info.get("memory_info")
            top_procs.append(
                {
                    "pid": int(p.info["pid"]),
                    "name": str(p.info.get("name") or ""),
                    "ram_mb": round((mi.rss / (1024 * 1024)) if mi else 0.0, 1),
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    top_procs.sort(key=lambda r: r["ram_mb"], reverse=True)
    return {
        "ok": True,
        "foreground": fg,
        "open_windows": len(wins),
        "window_titles": [f"{w['process']}: {w['title'][:60]}" for w in wins[:limit]],
        "top_memory_processes": top_procs[:limit],
    }


async def _handle_pc_usage_summary(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    limit = max(3, min(25, int(args.get("limit") or 8)))
    payload = await asyncio.to_thread(_pc_usage_summary_sync, limit)
    return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=False), summary="pc usage summary")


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

    if action == "usage_summary":
        return await _handle_pc_usage_summary(args, _ctx)

    if action == "network_info":
        def _net() -> dict[str, Any]:
            ifaces: dict[str, list[str]] = {}
            for name, addrs in psutil.net_if_addrs().items():
                ifaces[name] = [f"{a.address}" for a in addrs if getattr(a, "address", None)]
            counters = psutil.net_io_counters()
            return {
                "ok": True,
                "hostname": socket.gethostname(),
                "interfaces": ifaces,
                "bytes_sent_mb": round(counters.bytes_sent / (1024 * 1024), 2) if counters else 0.0,
                "bytes_recv_mb": round(counters.bytes_recv / (1024 * 1024), 2) if counters else 0.0,
            }

        payload = await asyncio.to_thread(_net)
        return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=False), summary="network info")

    if action == "dns_lookup":
        host = str(value or args.get("host") or "").strip()
        if not host:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Provide domain/hostname in value."}), summary="missing host")
        def _dns() -> dict[str, Any]:
            infos = socket.getaddrinfo(host, None)
            ips = sorted({str(i[4][0]) for i in infos if i[4]})
            return {"ok": True, "host": host, "addresses": ips}

        try:
            payload = await asyncio.to_thread(_dns)
            return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=False), summary=f"dns {host}")
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "host": host, "error": str(exc)}), summary="dns failed")

    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows-only system control."}), summary="unsupported OS")

    if action == "services":
        flt = str(value or "").strip().lower()
        def _svcs() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for svc in psutil.win_service_iter():  # type: ignore[attr-defined]
                try:
                    info = svc.as_dict()
                    if flt and flt not in str(info.get("name", "")).lower() and flt not in str(info.get("display_name", "")).lower():
                        continue
                    out.append({"name": info.get("name"), "display_name": info.get("display_name"), "status": info.get("status")})
                except Exception:
                    continue
                if len(out) >= 80:
                    break
            return out

        svcs = await asyncio.to_thread(_svcs)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(svcs), "services": svcs}, ensure_ascii=False), summary=f"{len(svcs)} services")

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
        def _set_vol() -> str:
            if _set_volume_coreaudio(pct):
                return "coreaudio"
            for _ in range(50):
                _send_vk_key(0xAE)
            for _ in range(pct // 2):
                _send_vk_key(0xAF)
            return "vk_fallback"

        method = await asyncio.to_thread(_set_vol)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "volume_pct": pct, "method": method}), summary=f"set volume {pct}%")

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
    """Register consolidated Windows OS tools (5 visible tools + legacy hidden aliases)."""
    registry.register(
        ToolSpec(
            name="app_launch",
            description="Launch any Windows application (name, Start Menu shortcut, executable path), open any file with its default app, or open a URL/URI.",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "args": {"type": ["array", "null"], "items": {"type": "string"}},
                    "cwd": {"type": ["string", "null"]},
                },
                "required": ["target"],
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
            name="window_manage",
            description="List, focus (with AttachThreadInput unlock), minimize, maximize, restore, close, or move/resize Windows top-level windows.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "focus", "minimize", "maximize", "restore", "close", "move_resize"]},
                    "include_minimized": {"type": ["boolean", "null"]},
                    "hwnd": {"type": ["integer", "null"]},
                    "title_contains": {"type": ["string", "null"]},
                    "process": {"type": ["string", "null"]},
                    "x": {"type": ["integer", "null"]},
                    "y": {"type": ["integer", "null"]},
                    "width": {"type": ["integer", "null"]},
                    "height": {"type": ["integer", "null"]},
                },
                "required": ["action"],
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
            name="process_manage",
            description="List/kill processes, list listening TCP/UDP ports, or kill the process owning a port.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "kill", "list_ports", "kill_port"]},
                    "pid": {"type": ["integer", "null"]},
                    "name": {"type": ["string", "null"]},
                    "name_filter": {"type": ["string", "null"]},
                    "port": {"type": ["integer", "null"]},
                    "sort_by": {"type": ["string", "null"], "enum": ["cpu", "memory", "name", None]},
                    "limit": {"type": ["integer", "null"]},
                    "force": {"type": ["boolean", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_process_manage,
            mutating=True,
            worker_allowed=False,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="clipboard",
            description="Read (text, images, file paths) or write (text or image_path) the Windows clipboard.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["read", "write"]},
                    "text": {"type": ["string", "null"]},
                    "image_path": {"type": ["string", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_clipboard,
            mutating=True,
            worker_allowed=False,
            source="os",
        )
    )
    registry.register(
        ToolSpec(
            name="system_control",
            description="Exact CoreAudio volume, mute, media keys, brightness, toast notify, telemetry, lock/sleep, network_info, dns_lookup, Windows services, and usage_summary.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "volume_set", "volume_mute", "media_key", "brightness_set",
                            "notify", "telemetry", "lock", "sleep",
                            "network_info", "dns_lookup", "services", "usage_summary",
                        ],
                    },
                    "value": {"type": ["string", "integer", "null"]},
                    "title": {"type": ["string", "null"]},
                    "message": {"type": ["string", "null"]},
                    "limit": {"type": ["integer", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_system_control,
            mutating=True,
            worker_allowed=False,
            source="os",
        )
    )

    # ── Backward-compatible hidden aliases ────────────────────────────────────
    for alias_name, fn, tier, mut in (
        ("window_list", _handle_window_list, ToolTier.READ_ONLY, False),
        ("window_control", _handle_window_control, ToolTier.SAFE_WRITE, True),
        ("process_list", _handle_process_list, ToolTier.READ_ONLY, False),
        ("process_kill", _handle_process_kill, ToolTier.SAFE_WRITE, True),
        ("clipboard_read", _handle_clipboard_read, ToolTier.READ_ONLY, False),
        ("clipboard_write", _handle_clipboard_write, ToolTier.SAFE_WRITE, True),
        ("pc_usage_summary", _handle_pc_usage_summary, ToolTier.READ_ONLY, False),
    ):
        registry.register(
            ToolSpec(
                name=alias_name,
                description=f"Legacy alias for {alias_name}.",
                parameters={"type": "object", "properties": {}},
                tier=tier,
                handler=fn,
                mutating=mut,
                worker_allowed=(tier == ToolTier.READ_ONLY),
                source="os",
                hidden_from_llm=True,
            )
        )
