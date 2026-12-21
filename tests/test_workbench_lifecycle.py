from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp() -> Any:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_conftest_isolates_live_workbench_paths(tmp_path: Path) -> None:
    from ui import overlay as overlay_mod
    from ui import workbench_host

    live_data_dir = (PROJECT_ROOT / "data").resolve()

    resolved_paths = [
        overlay_mod._resolve_workbench_ipc_path().resolve(),
        workbench_host._resolve_ipc_state_path().resolve(),
        workbench_host._resolve_window_state_path().resolve(),
        workbench_host._resolve_log_path().resolve(),
    ]
    for path in resolved_paths:
        assert path.is_relative_to(tmp_path.resolve()), f"Expected path under tmp_path, got {path}"
        assert not path.is_relative_to(live_data_dir), f"Path leaked into live data dir: {path}"


def test_workbench_ipc_rejects_unauthenticated_quit_and_accepts_authorized_quit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ui import workbench_host

    ipc_path = tmp_path / "ipc.json"
    log_path = tmp_path / "wb.log"
    monkeypatch.setattr(workbench_host, "_IPC_STATE_PATH", ipc_path)
    monkeypatch.setattr(workbench_host, "_LOG_PATH", log_path)

    wakes: list[tuple[str, str]] = []
    quits: list[str] = []

    ctrl = workbench_host._WorkbenchHostController(frameless=True, pinned=False, smoke_test=False)
    monkeypatch.setattr(
        ctrl,
        "wake_and_navigate",
        lambda *, route="", thread_id="": wakes.append((route, thread_id)),
    )

    def _fake_quit(*, reason: str = "direct") -> bool:
        quits.append(reason)
        ctrl.force_quit = True
        ctrl.stop_ipc()
        return True

    monkeypatch.setattr(ctrl, "quit_now", _fake_quit)

    ctrl.start_ipc()
    try:
        assert ipc_path.is_file()
        info = json.loads(ipc_path.read_text(encoding="utf-8"))
        assert int(info["pid"]) == os.getpid()
        port = int(info["port"])
        assert port > 0
        token = str(info["token"])
        assert len(token) >= 16

        # 1. Empty TCP probe must be ignored (no wake, no quit)
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            sock.shutdown(socket.SHUT_WR)
            _ = sock.recv(256)
        time.sleep(0.05)
        assert wakes == []
        assert quits == []

        # 2. Unauthenticated quit (no token) must be rejected
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            sock.sendall(json.dumps({"cmd": "quit"}).encode("utf-8"))
            resp = json.loads(sock.recv(256).decode("utf-8"))
        assert resp == {"ok": False, "error": "unauthorized"}
        assert quits == []

        # 3. Wrong-token quit must be rejected
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            sock.sendall(json.dumps({"cmd": "quit", "token": "wrong-token"}).encode("utf-8"))
            resp = json.loads(sock.recv(256).decode("utf-8"))
        assert resp == {"ok": False, "error": "unauthorized"}
        assert quits == []

        # 4. Wake without token stays compatible with pre-fix overlay instances
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            sock.sendall(json.dumps({"cmd": "wake", "route": "runs"}).encode("utf-8"))
            resp = json.loads(sock.recv(256).decode("utf-8"))
        assert resp == {"ok": True}
        assert wakes == [("runs", "")]
        assert quits == []

        # 5. Authorized quit via send_workbench_ipc_command reads token and succeeds
        assert workbench_host.send_workbench_ipc_command(cmd="quit", reason="test_done") is True
        deadline = time.monotonic() + 1.0
        while not quits and time.monotonic() < deadline:
            time.sleep(0.01)
        assert quits == ["ipc:test_done"]
    finally:
        ctrl.stop_ipc()


def test_overlay_terminate_chat_window_does_not_kill_warm_host_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtWidgets import QApplication
    from ui import overlay as overlay_mod

    app = _get_qapp()
    received: list[dict[str, Any]] = []
    stop_ev = threading.Event()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(0.1)
    port = int(srv.getsockname()[1])

    def _serve() -> None:
        while not stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    raw = conn.recv(4096)
                    if raw:
                        received.append(json.loads(raw.decode("utf-8")))
                        conn.sendall(b'{"ok":true}')
                except Exception:
                    pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    ipc_path = tmp_path / "workbench_host_ipc.json"
    token = "tok_test_overlay_guard_1234"
    ipc_path.write_text(
        json.dumps({"pid": os.getpid(), "port": port, "token": token}),
        encoding="utf-8",
    )
    monkeypatch.setattr(overlay_mod, "WORKBENCH_IPC_PATH", ipc_path)

    worker = overlay_mod.WsClientWorker(ws_url="ws://127.0.0.1:0")
    overlay = overlay_mod.AvatarOverlay(
        ws_worker=worker,
        prefs_path=tmp_path / "prefs.json",
    )
    try:
        # Default call (e.g. overlay crash/respawn finally block) must NOT send IPC quit
        overlay._terminate_chat_window()
        time.sleep(0.1)
        assert received == []

        # Explicit shutdown sends authorized IPC quit with token and reason
        overlay._terminate_chat_window(quit_warm_host=True)
        deadline = time.monotonic() + 1.0
        while not received and time.monotonic() < deadline:
            time.sleep(0.01)
        assert received == [{"cmd": "quit", "token": token, "reason": "overlay_shutdown"}]

        # _shutdown_local sets _quitting = True even when invoked directly (e.g. backend msg_shutdown)
        received.clear()
        quit_calls: list[bool] = []
        monkeypatch.setattr(QApplication, "quit", lambda *_a: quit_calls.append(True))
        overlay._shutdown_local()
        assert overlay._quitting is True
        assert quit_calls == [True]
        deadline = time.monotonic() + 1.0
        while not received and time.monotonic() < deadline:
            time.sleep(0.01)
        assert received == [{"cmd": "quit", "token": token, "reason": "overlay_shutdown"}]
    finally:
        stop_ev.set()
        srv.close()
        thread.join(timeout=1.0)
        overlay._tray.hide()
        overlay.close()
        app.processEvents()
