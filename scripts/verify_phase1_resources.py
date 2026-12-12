from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import psutil
from websockets.sync.client import connect

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _find_leaf_process(parent_pid: int, script_marker: str, timeout_s: float = 10.0) -> psutil.Process:
    """Find the deepest descendant (or self) running script_marker, skipping venv launcher shims."""
    deadline = time.monotonic() + timeout_s
    root = psutil.Process(parent_pid)
    marker = script_marker.lower()
    while time.monotonic() < deadline:
        candidates = [root, *root.children(recursive=True)]
        matches: list[psutil.Process] = []
        for proc in candidates:
            try:
                cmdline = " ".join(proc.cmdline()).lower()
                if marker in cmdline:
                    matches.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if matches:
            # Prefer the process whose direct children do not also run the same script (leaf worker).
            leaves = []
            for m in matches:
                try:
                    has_same_child = any(
                        marker in " ".join(c.cmdline()).lower() for c in m.children()
                    )
                    if not has_same_child:
                        leaves.append(m)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            if leaves:
                # If multiple leaves exist, pick highest RSS (real Python interpreter over stub).
                leaves.sort(key=lambda p: p.memory_info().rss, reverse=True)
                return leaves[0]
        time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for leaf process running {script_marker}")


def _toml_basic_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _is_loopback_port_free(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((host, int(port)))
        return True
    except OSError:
        return False


def _alloc_unused_loopback_port(host: str = "127.0.0.1", *, exclude: set[int] | None = None) -> int:
    blocked = exclude or set()
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    for _ in range(16):
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.bind((host, 0))
            port = int(sock.getsockname()[1])
        if port > 0 and port not in blocked:
            return port
    raise RuntimeError(f"Could not allocate an unused loopback port on {host}")


def build_isolated_plugins_config(
    source_config_path: Path,
    temp_dir: Path,
    *,
    ws_port: int | None = None,
    browser_bridge_port: int | None = None,
) -> Path:
    """Copy plugins.toml into temp_dir, rewriting [memory].db_path and [rules.idle_return].state_path (plus optional ports)."""
    raw_text = source_config_path.read_text(encoding="utf-8")
    temp_db_path = (temp_dir / "memory.db").resolve()
    temp_state_path = (temp_dir / "presence_state.json").resolve()

    lines = raw_text.splitlines(keepends=True)
    out_lines: list[str] = []
    current_section = ""
    replaced_db = False
    replaced_state = False
    replaced_ws_port = ws_port is None
    replaced_avatar_ws_port = ws_port is None
    replaced_browser_port = browser_bridge_port is None

    def _flush_missing_key(section: str) -> None:
        nonlocal replaced_db, replaced_state, replaced_ws_port, replaced_avatar_ws_port, replaced_browser_port
        if section == "memory" and not replaced_db:
            out_lines.append(f"db_path = {_toml_basic_string(str(temp_db_path))}\n")
            replaced_db = True
        elif section == "rules.idle_return" and not replaced_state:
            out_lines.append(f"state_path = {_toml_basic_string(str(temp_state_path))}\n")
            replaced_state = True
        elif section == "ws" and not replaced_ws_port:
            out_lines.append(f"port = {int(ws_port)}\n")
            replaced_ws_port = True
        elif section == "reactions.avatar_ws" and not replaced_avatar_ws_port:
            out_lines.append(f"port = {int(ws_port)}\n")
            replaced_avatar_ws_port = True
        elif section == "senses.browser_bridge" and not replaced_browser_port:
            out_lines.append(f"port = {int(browser_bridge_port)}\n")
            replaced_browser_port = True

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and not stripped.startswith("[["):
            end_idx = stripped.find("]")
            if end_idx > 1:
                _flush_missing_key(current_section)
                current_section = stripped[1:end_idx].strip()
                out_lines.append(line)
                continue

        if current_section == "memory" and re.match(r"^\s*db_path\s*=", line):
            out_lines.append(f"db_path = {_toml_basic_string(str(temp_db_path))}\n")
            replaced_db = True
            continue
        if current_section == "rules.idle_return" and re.match(r"^\s*state_path\s*=", line):
            out_lines.append(f"state_path = {_toml_basic_string(str(temp_state_path))}\n")
            replaced_state = True
            continue
        if ws_port is not None and current_section == "ws" and re.match(r"^\s*port\s*=", line):
            out_lines.append(f"port = {int(ws_port)}\n")
            replaced_ws_port = True
            continue
        if ws_port is not None and current_section == "reactions.avatar_ws" and re.match(r"^\s*port\s*=", line):
            out_lines.append(f"port = {int(ws_port)}\n")
            replaced_avatar_ws_port = True
            continue
        if browser_bridge_port is not None and current_section == "senses.browser_bridge" and re.match(r"^\s*port\s*=", line):
            out_lines.append(f"port = {int(browser_bridge_port)}\n")
            replaced_browser_port = True
            continue

        out_lines.append(line)

    _flush_missing_key(current_section)

    if not replaced_db:
        out_lines.append(f"\n[memory]\ndb_path = {_toml_basic_string(str(temp_db_path))}\n")
    if not replaced_state:
        out_lines.append(f"\n[rules.idle_return]\nstate_path = {_toml_basic_string(str(temp_state_path))}\n")
    if not replaced_ws_port:
        out_lines.append(f"\n[ws]\nport = {int(ws_port)}\n")
    if not replaced_avatar_ws_port:
        out_lines.append(f"\n[reactions.avatar_ws]\nport = {int(ws_port)}\n")
    if not replaced_browser_port:
        out_lines.append(f"\n[senses.browser_bridge]\nport = {int(browser_bridge_port)}\n")

    isolated_path = temp_dir / "plugins.toml"
    isolated_path.write_text("".join(out_lines), encoding="utf-8")
    return isolated_path


def main() -> int:
    source_config_path = PROJECT_ROOT / "plugins.toml"
    with source_config_path.open("rb") as fh:
        source_cfg = tomllib.load(fh)
    ws_cfg = source_cfg.get("ws", {})
    ws_host = str(ws_cfg.get("host", "127.0.0.1") or "127.0.0.1")
    bb_cfg = source_cfg.get("senses", {}).get("browser_bridge", {})
    bb_host = str(bb_cfg.get("host", "127.0.0.1") or "127.0.0.1")

    ws_port: int | None = None
    env_ws_port = str(os.environ.get("DESKTOP_FRIEND_WS_PORT", "") or "").strip()
    if env_ws_port:
        try:
            parsed_port = int(env_ws_port)
            if 1 <= parsed_port <= 65535 and _is_loopback_port_free(ws_host, parsed_port):
                ws_port = parsed_port
        except ValueError:
            pass
    if ws_port is None:
        ws_port = _alloc_unused_loopback_port(ws_host)
    browser_bridge_port = _alloc_unused_loopback_port(bb_host, exclude={ws_port})

    with tempfile.TemporaryDirectory(prefix="df_phase1_res_") as tmp_dir_str:
        config_path = build_isolated_plugins_config(
            source_config_path,
            Path(tmp_dir_str),
            ws_port=ws_port,
            browser_bridge_port=browser_bridge_port,
        )
        with config_path.open("rb") as fh:
            cfg = tomllib.load(fh)
        ws_cfg = cfg.get("ws", {})
        ws_port = int(ws_cfg.get("port", ws_port))
        ws_url = f"ws://{ws_cfg.get('host', '127.0.0.1')}:{ws_port}"

        child_env = os.environ.copy()
        child_env["DESKTOP_FRIEND_WS_PORT"] = str(ws_port)

        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "main.py"),
            "--config",
            str(config_path),
        ]
        backend_subproc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT), env=child_env)
        overlay_pid: int | None = None

        try:
            # Allow venv shims, Qt window creation, and WebSocket handshake to settle first.
            time.sleep(2.5)
            backend_proc = _find_leaf_process(backend_subproc.pid, "main.py", timeout_s=10.0)
            overlay_proc = _find_leaf_process(backend_subproc.pid, "overlay.py", timeout_s=10.0)
            overlay_pid = overlay_proc.pid

            # Prime cpu_percent counters, then measure steady-state idle over 10 seconds.
            cpu_count = psutil.cpu_count(logical=True) or 1
            backend_proc.cpu_percent(interval=None)
            overlay_proc.cpu_percent(interval=None)
            time.sleep(10.0)

            overlay_cpu_raw = overlay_proc.cpu_percent(interval=None)
            backend_cpu_raw = backend_proc.cpu_percent(interval=None)
            overlay_cpu_norm = overlay_cpu_raw / cpu_count
            backend_cpu_norm = backend_cpu_raw / cpu_count

            overlay_rss_mb = overlay_proc.memory_info().rss / (1024 * 1024)
            backend_rss_mb = backend_proc.memory_info().rss / (1024 * 1024)

            print("=== Phase 1 Steady-State Resource Report ===")
            print(f"Logical CPUs         : {cpu_count}")
            print(f"Overlay PID          : {overlay_pid}")
            print(f"Overlay RSS          : {overlay_rss_mb:.2f} MB (target < 60.00 MB)")
            print(f"Overlay CPU (1-core) : {overlay_cpu_raw:.2f}% | System-normalized: {overlay_cpu_norm:.3f}% (target < 1.0%)")
            print(f"Backend PID          : {backend_proc.pid} (launcher {backend_subproc.pid})")
            print(f"Backend RSS          : {backend_rss_mb:.2f} MB")
            print(f"Backend CPU (1-core) : {backend_cpu_raw:.2f}% | System-normalized: {backend_cpu_norm:.3f}% (target < 1.0%)")

            # Trigger clean shutdown via quit_app WebSocket message (verifies Adjustment #4).
            with connect(ws_url, open_timeout=5.0, proxy=None) as ws:
                initial_sync = ws.recv()
                print(f"WS sync check        : {initial_sync}")
                ws.send(json.dumps({"type": "quit_app"}))

            backend_rc = backend_subproc.wait(timeout=6.0)
            overlay_alive = psutil.pid_exists(overlay_pid)
            if overlay_alive:
                # Give overlay a moment to finish draining after WS shutdown frame.
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and psutil.pid_exists(overlay_pid):
                    time.sleep(0.1)
                overlay_alive = psutil.pid_exists(overlay_pid)

            print(f"Backend exit code    : {backend_rc}")
            print(f"Overlay orphan alive : {overlay_alive}")

            passed = (
                overlay_rss_mb < 60.0
                and overlay_cpu_norm < 1.0
                and backend_cpu_norm < 1.0
                and backend_rc == 0
                and not overlay_alive
            )
            print(f"Result               : {'PASS' if passed else 'FAIL'}")
            return 0 if passed else 1
        finally:
            if overlay_pid is not None and psutil.pid_exists(overlay_pid):
                try:
                    psutil.Process(overlay_pid).kill()
                except psutil.NoSuchProcess:
                    pass
            if backend_subproc.poll() is None:
                backend_subproc.terminate()
                try:
                    backend_subproc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    backend_subproc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
