from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sys
from typing import Any

import psutil

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import hidden_window_creationflags, resolve_console_python

_PROTECTED_PIDS: frozenset[int] = frozenset({0, 4})
_PROTECTED_PROCESS_NAMES: frozenset[str] = frozenset(
    {"system", "smss.exe", "csrss.exe", "wininit.exe", "services.exe", "lsass.exe", "winlogon.exe", "svchost.exe"}
)


async def _run_argv(argv: list[str], *, timeout_s: float = 90.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **hidden_window_creationflags(),
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except (ProcessLookupError, TimeoutError):
            pass
        return -1, "", f"Command timed out after {timeout_s}s"
    return (
        int(proc.returncode if proc.returncode is not None else -1),
        (out_b or b"").decode("utf-8", errors="replace"),
        (err_b or b"").decode("utf-8", errors="replace"),
    )


async def _handle_pkg_manage(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    manager = str(args.get("manager") or "pip").strip().lower()
    action = str(args.get("action") or "list").strip().lower()
    package = str(args.get("package") or "").strip()

    if manager not in ("winget", "pip", "npm", "uv"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unsupported manager: {manager}"}), summary="invalid manager")
    if action not in ("list", "search", "install", "upgrade", "uninstall"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unsupported action: {action}"}), summary="invalid action")
    if action != "list" and not package:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"package is required for {action}"}), summary="missing package")

    argv: list[str]
    if manager == "pip":
        base = [resolve_console_python(), "-m", "pip"]
        if action == "list":
            argv = [*base, "list", "--format=columns"]
        elif action == "search":
            argv = [*base, "index", "versions", package]
        elif action == "install":
            argv = [*base, "install", package]
        elif action == "upgrade":
            argv = [*base, "install", "--upgrade", package]
        else:
            argv = [*base, "uninstall", "-y", package]
    elif manager == "uv":
        uv_bin = shutil.which("uv") or "uv"
        if action == "list":
            argv = [uv_bin, "pip", "list"]
        elif action == "install":
            argv = [uv_bin, "pip", "install", package]
        elif action == "upgrade":
            argv = [uv_bin, "pip", "install", "--upgrade", package]
        elif action == "uninstall":
            argv = [uv_bin, "pip", "uninstall", package]
        else:
            argv = [uv_bin, "pip", "show", package]
    elif manager == "npm":
        npm_cmd = ["cmd.exe", "/c", "npm"] if sys.platform == "win32" else ["npm"]
        if action == "list":
            argv = [*npm_cmd, "list", "-g", "--depth=0"]
        elif action == "search":
            argv = [*npm_cmd, "search", package]
        elif action == "install":
            argv = [*npm_cmd, "install", "-g", package]
        elif action == "upgrade":
            argv = [*npm_cmd, "update", "-g", package]
        else:
            argv = [*npm_cmd, "uninstall", "-g", package]
    else:  # winget
        if action == "list":
            argv = ["winget", "list", "--disable-interactivity"]
        elif action == "search":
            argv = ["winget", "search", package, "--disable-interactivity"]
        elif action == "install":
            argv = ["winget", "install", "--id", package, "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]
        elif action == "upgrade":
            argv = ["winget", "upgrade", "--id", package, "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]
        else:
            argv = ["winget", "uninstall", "--id", package, "--disable-interactivity"]

    rc, out, err = await _run_argv(argv, timeout_s=120.0)
    ok = rc == 0
    return ToolResult(
        ok=ok,
        output=json.dumps({"ok": ok, "manager": manager, "action": action, "exit_code": rc, "stdout": out[:12000], "stderr": err[:4000]}, ensure_ascii=False),
        summary=f"{manager} {action} {package or ''} (rc={rc})".strip(),
    )


def _list_listening_ports(port_filter: int | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for conn in psutil.net_connections(kind="inet"):
        if conn.status != psutil.CONN_LISTEN:
            continue
        laddr = conn.laddr
        if not laddr:
            continue
        p = int(laddr.port)
        if port_filter is not None and p != port_filter:
            continue
        pid = int(conn.pid or 0)
        pname = ""
        exe = ""
        if pid > 0:
            try:
                proc = psutil.Process(pid)
                pname = proc.name()
                exe = proc.exe()
            except Exception:
                pass
        rows.append({"port": p, "ip": str(laddr.ip), "pid": pid, "process": pname, "exe": exe})
    rows.sort(key=lambda r: (r["port"], r["pid"]))
    return rows


def _validate_optional_port(raw_port: Any) -> tuple[int | None, str | None]:
    if raw_port is None:
        return None, None
    if isinstance(raw_port, bool) or not isinstance(raw_port, int):
        return None, "port must be an integer between 1 and 65535."
    if not (1 <= raw_port <= 65535):
        return None, f"port must be between 1 and 65535 (got {raw_port})."
    return raw_port, None


def _validate_pid(raw_pid: Any) -> int | None:
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 0:
        return None
    return raw_pid


async def _handle_port_process_doctor(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "list_ports").strip().lower()
    raw_port = args.get("port")
    raw_pid = args.get("pid")

    if action == "list_ports":
        p_filter, port_err = _validate_optional_port(raw_port)
        if port_err is not None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": port_err}), summary="invalid port")
        rows = await asyncio.to_thread(_list_listening_ports, p_filter)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(rows), "ports": rows[:100]}, ensure_ascii=False),
            summary=f"{len(rows)} listening port(s)",
        )

    if action == "kill_pid":
        pid = _validate_pid(raw_pid)
        if pid is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Valid positive pid is required."}), summary="invalid pid")
        if pid in _PROTECTED_PIDS or pid == os.getpid():
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Refusing to kill protected PID {pid}."}), summary="protected pid")
        try:
            proc = psutil.Process(pid)
            name = proc.name().lower()
            if name in _PROTECTED_PROCESS_NAMES:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Refusing to kill critical OS process {name}."}), summary="protected process")
            proc.terminate()
            return ToolResult(ok=True, output=json.dumps({"ok": True, "pid": pid, "process": name, "action": "terminated"}), summary=f"terminated {name} ({pid})")
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"kill failed: {exc}")

    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown action: {action}"}), summary="unknown action")


async def _handle_system_admin(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "network_info").strip().lower()
    target = str(args.get("target") or "").strip()

    if action == "network_info":
        hostname = socket.gethostname()
        addrs: dict[str, list[str]] = {}
        for nic, snics in psutil.net_if_addrs().items():
            ips = [s.address for s in snics if s.family in (socket.AF_INET, socket.AF_INET6)]
            if ips:
                addrs[nic] = ips
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "hostname": hostname, "interfaces": addrs}, ensure_ascii=False),
            summary=f"network info ({len(addrs)} interfaces)",
        )

    if action == "dns_lookup":
        if not target:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "target hostname required"}), summary="missing target")
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, target, None)
            ips = sorted({str(item[4][0]) for item in infos})
            return ToolResult(ok=True, output=json.dumps({"ok": True, "host": target, "ips": ips}), summary=f"dns {target}: {len(ips)} ip(s)")
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"dns error: {exc}")

    if action == "env_get":
        if target:
            # Redact obvious secret keys
            is_secret = any(tok in target.upper() for tok in ("KEY", "SECRET", "TOKEN", "PASSWORD"))
            val = os.environ.get(target)
            shown = "[REDACTED]" if (val and is_secret) else val
            return ToolResult(ok=True, output=json.dumps({"ok": True, "key": target, "value": shown}), summary=f"env {target}")
        keys = sorted(os.environ.keys())
        return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(keys), "keys": keys[:120]}), summary=f"{len(keys)} env vars")

    if action == "services":
        if sys.platform != "win32":
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Windows services only supported on win32"}), summary="unsupported")
        flt = target.replace("'", "''")
        ps = (
            f"Get-Service | Where-Object {{ $_.Name -like '*{flt}*' -or $_.DisplayName -like '*{flt}*' }} "
            "| Select-Object -First 40 Name,Status,DisplayName | ConvertTo-Json -Compress"
        )
        rc, out, err = await _run_argv(["powershell.exe", "-NoProfile", "-Command", ps], timeout_s=15.0)
        return ToolResult(ok=(rc == 0), output=json.dumps({"ok": rc == 0, "services_json": out[:8000], "stderr": err[:1000]}), summary=f"services query rc={rc}")

    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown system_admin action: {action}"}), summary="unknown action")


def register_admin_tools(registry: ToolRegistry) -> None:
    """Register Pack 3 System & Package Admin tools."""
    registry.register(
        ToolSpec(
            name="pkg_manage",
            description="Manage packages via winget, pip, npm, or uv (list, search, install, upgrade, uninstall).",
            parameters={
                "type": "object",
                "properties": {
                    "manager": {"type": "string", "enum": ["winget", "pip", "npm", "uv"]},
                    "action": {"type": "string", "enum": ["list", "search", "install", "upgrade", "uninstall"]},
                    "package": {"type": ["string", "null"], "description": "Package name or winget ID (null for list)."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_pkg_manage,
            mutating=True,
            worker_allowed=False,
            source="admin",
        )
    )
    registry.register(
        ToolSpec(
            name="port_process_doctor",
            description="Inspect listening TCP/UDP ports with owning PID/process, or terminate a non-system process by PID.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list_ports", "kill_pid"]},
                    "port": {"type": ["integer", "null"], "description": "Optional port number filter for list_ports."},
                    "pid": {"type": ["integer", "null"], "description": "PID to terminate for kill_pid."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_port_process_doctor,
            mutating=True,
            worker_allowed=False,
            source="admin",
        )
    )
    registry.register(
        ToolSpec(
            name="system_admin",
            description="Inspect Windows services, network interfaces, DNS resolution, or environment variables.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["network_info", "dns_lookup", "env_get", "services"]},
                    "target": {"type": ["string", "null"], "description": "Hostname, env var name, or service filter."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_system_admin,
            mutating=False,
            worker_allowed=True,
            source="admin",
        )
    )
