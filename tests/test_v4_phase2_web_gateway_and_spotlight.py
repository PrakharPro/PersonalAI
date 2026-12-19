from __future__ import annotations

from pathlib import Path

from starlette.testclient import TestClient

from core.brain import BrainConfig
from core.bus import EventBus
from core.memory import MemoryStore
from core.state import CompanionState
from core.subagents import SubagentManager
from core.web_server import WorkbenchContext, build_workbench_app
from ui.protocol import (
    PROTOCOL_VERSION,
    WORKBENCH_WINDOW_TITLE,
    msg_bubble_action_click,
    msg_chat_stream_delta,
    msg_chat_stream_end,
    msg_chat_stream_start,
    msg_set_dnd_mode,
    msg_set_overlay_compact,
    msg_set_trust_mode,
    msg_show_bubble,
    msg_voice_state,
)


class _DummyBrain:
    def __init__(self) -> None:
        self.config = BrainConfig.from_mapping({})


def test_v4_additive_protocol_preserves_version_2() -> None:
    assert PROTOCOL_VERSION == 2
    assert WORKBENCH_WINDOW_TITLE == "Kiri Workbench"
    assert msg_chat_stream_start(stream_id="s1")["type"] == "chat_stream_start"
    assert msg_chat_stream_delta(stream_id="s1", delta="hi")["delta"] == "hi"
    assert msg_chat_stream_end(stream_id="s1", text="hi")["text"] == "hi"
    assert msg_set_trust_mode("supervised")["trust_mode"] == "supervised"
    assert msg_set_dnd_mode(True)["enabled"] is True
    assert msg_set_overlay_compact(True)["compact"] is True
    assert msg_voice_state(state="speaking", level=0.7, live_mode=True)["live_mode"] is True
    assert msg_bubble_action_click(action_id="a1", prompt="run pytest")["prompt"] == "run pytest"
    b = msg_show_bubble(text="Stuck?", actions=[{"id": "diff", "label": "Inspect Diff", "prompt": "check git diff"}])
    assert len(b["actions"]) == 1


def test_workbench_rest_api_bootstrap_threads_trust_dnd_memory_and_spa(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "wb.db")
    mem.initialize()
    state = CompanionState()
    bus = EventBus()
    sub_mgr = SubagentManager()

    fake_dist = tmp_path / "dist"
    fake_dist.mkdir()
    (fake_dist / "index.html").write_text("<html><body>Kiri Workbench</body></html>", encoding="utf-8")

    app = build_workbench_app(
        WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            brain=_DummyBrain(),
            config={"workbench": {"theme": "obsidian"}},
            subagent_manager=sub_mgr,
            web_dist_dir=fake_dist,
        )
    )
    client = TestClient(app)

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True

    r_boot = client.get("/api/bootstrap")
    assert r_boot.status_code == 200
    boot = r_boot.json()
    assert boot["ok"] is True
    assert boot["state"]["trust_mode"] == "full_auto"
    assert len(boot["threads"]) >= 1

    # Create, update, and delete thread
    r_ct = client.post("/api/threads", json={"title": "API Overhaul", "workspace_path": str(tmp_path)})
    assert r_ct.status_code == 200
    tid = r_ct.json()["thread"]["id"]
    assert client.patch(f"/api/threads/{tid}", json={"title": "API Overhaul v2"}).json()["thread"]["title"] == "API Overhaul v2"
    assert client.get(f"/api/threads/{tid}/messages").json()["ok"] is True
    assert client.delete(f"/api/threads/{tid}").json()["ok"] is True

    # Trust mode & DND toggles
    assert client.post("/api/trust", json={"trust_mode": "supervised"}).json()["trust_mode"] == "supervised"
    assert state.trust_mode == "supervised"
    assert client.post("/api/dnd", json={"enabled": True}).json()["enabled"] is True
    assert state.dnd_mode is True
    assert client.post("/api/overlay/compact", json={"compact": True}).json()["compact"] is True
    assert state.compact_overlay_mode is True

    # Models, memory, runs, context files
    assert client.get("/api/models").json()["ok"] is True
    assert client.get("/api/memory").json()["ok"] is True
    assert client.get("/api/runs").json()["ok"] is True
    assert client.get(f"/api/context/files?dir={tmp_path}").json()["ok"] is True

    # SPA fallback serves index.html
    r_spa = client.get("/")
    assert r_spa.status_code == 200
    assert "Kiri Workbench" in r_spa.text
    mem.close()


def test_spotlight_quick_reply_streaming_preview() -> None:
    from PySide6.QtWidgets import QApplication
    from ui.quick_reply import QuickReplyBar, clamp_quick_reply_position

    app = QApplication.instance() or QApplication([])
    bar = QuickReplyBar()
    bar.set_trust_mode("supervised")
    assert bar._trust_label.text() == "SUPERVISED"
    bar.append_stream_delta("Hello ")
    bar.append_stream_delta("world!")
    assert "Hello world!" in bar._preview_label.text()
    bar.clear_stream()
    assert bar._preview_label.text() == ""
    x, y = clamp_quick_reply_position((100, 200, 150, 150), (0, 0, 1920, 1080), (440, 80))
    assert x >= 6 and y >= 6
    bar.close()
    del app


def test_workbench_host_cli_boots_as_direct_script() -> None:
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parent.parent / "ui" / "workbench_host.py"), "--help"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Kiri Workbench" in proc.stdout


def test_workbench_window_predicate_rejects_shell_tab_proxies() -> None:
    from ui.workbench_host import _is_valid_workbench_window

    # Windows 11 Edge TabProxyWindow owned by explorer.exe must never match
    assert not _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="Windows.Internal.Shell.TabProxyWindow",
        visible=True,
        iconic=False,
        cloaked=True,
        pid=22192,
        process_name="explorer.exe",
        width=133,
        height=38,
    )
    # Reject cloaked windows, explorer.exe, tiny proxy rects, invisible windows, and excluded PID
    assert not _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="WindowsForms10.Window.8.app.0.aec740_r17_ad1",
        visible=True,
        iconic=False,
        cloaked=True,
        pid=1234,
        process_name="pythonw.exe",
        width=1280,
        height=820,
    )
    assert not _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="SomeOtherClass",
        visible=True,
        iconic=False,
        cloaked=False,
        pid=22192,
        process_name="explorer.exe",
        width=1280,
        height=820,
    )
    assert not _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="WindowsForms10.Window.8.app.0.aec740_r17_ad1",
        visible=True,
        iconic=False,
        cloaked=False,
        pid=1234,
        process_name="pythonw.exe",
        width=133,
        height=38,
    )
    assert not _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="WindowsForms10.Window.8.app.0.aec740_r17_ad1",
        visible=False,
        iconic=False,
        cloaked=False,
        pid=1234,
        process_name="pythonw.exe",
        width=1280,
        height=820,
    )
    assert not _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="WindowsForms10.Window.8.app.0.aec740_r17_ad1",
        visible=True,
        iconic=False,
        cloaked=False,
        pid=1234,
        process_name="pythonw.exe",
        width=1280,
        height=820,
        exclude_pid=1234,
    )

    # Accept real pywebview and Chromium --app windows (normal and minimized/iconic)
    assert _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="WindowsForms10.Window.8.app.0.aec740_r17_ad1",
        visible=True,
        iconic=False,
        cloaked=False,
        pid=1234,
        process_name="pythonw.exe",
        width=1280,
        height=820,
    )
    assert _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="WindowsForms10.Window.8.app.0.aec740_r17_ad1",
        visible=True,
        iconic=True,
        cloaked=False,
        pid=1234,
        process_name="python.exe",
        width=160,
        height=28,
    )
    assert _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="Chrome_WidgetWin_1",
        visible=True,
        iconic=False,
        cloaked=False,
        pid=5678,
        process_name="msedge.exe",
        width=1280,
        height=820,
    )
    # target_pid enforcement
    assert _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="WindowsForms10.Window.8.app.0.aec740_r17_ad1",
        visible=True,
        iconic=False,
        cloaked=False,
        pid=1234,
        process_name="",
        width=1280,
        height=820,
        target_pid=1234,
    )
    assert not _is_valid_workbench_window(
        title="Kiri Workbench",
        target_title="Kiri Workbench",
        class_name="WindowsForms10.Window.8.app.0.aec740_r17_ad1",
        visible=True,
        iconic=False,
        cloaked=False,
        pid=9999,
        process_name="pythonw.exe",
        width=1280,
        height=820,
        target_pid=1234,
    )


def test_focus_existing_workbench_window_ignores_nonexistent_or_proxy_windows() -> None:
    import sys

    from ui.workbench_host import find_real_window_by_title, focus_existing_workbench_window

    if sys.platform == "win32":
        # Even if Windows Shell has an Edge TabProxyWindow titled "Kiri Workbench",
        # targeting an impossible PID or nonexistent title must not false-match.
        assert find_real_window_by_title("Kiri Workbench", target_pid=99999999) == 0
        assert focus_existing_workbench_window("Kiri Workbench — Nonexistent Sentinel Title") is False
