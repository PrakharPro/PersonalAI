from __future__ import annotations

import json
import os
import subprocess
import sys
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


def main() -> int:
    config_path = PROJECT_ROOT / "plugins.toml"
    with config_path.open("rb") as fh:
        cfg = tomllib.load(fh)
    ws_cfg = cfg.get("ws", {})
    ws_port = int(ws_cfg.get("port", 8765))
    env_ws_port = str(os.environ.get("DESKTOP_FRIEND_WS_PORT", "") or "").strip()
    if env_ws_port:
        try:
            parsed_port = int(env_ws_port)
            if 1 <= parsed_port <= 65535:
                ws_port = parsed_port
        except ValueError:
            pass
    ws_url = f"ws://{ws_cfg.get('host', '127.0.0.1')}:{ws_port}"

    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "main.py"),
        "--config",
        str(config_path),
    ]
    backend_subproc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT))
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
