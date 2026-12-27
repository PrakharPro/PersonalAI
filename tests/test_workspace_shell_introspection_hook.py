from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

from core.tools import project_tools, shell_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.workspace_shell_introspection_hook import (
    _HISTORY_LOCK,
    _RECENT_COMMANDS,
    record_shell_command,
    shell_session_snapshot,
)


def _clear_history() -> None:
    with _HISTORY_LOCK:
        _RECENT_COMMANDS.clear()


def test_shell_session_snapshot_returns_live_process_metadata() -> None:
    snap = shell_session_snapshot()
    assert snap["ok"] is True
    assert snap["host_pid"] == os.getpid()
    assert snap["platform"]
    assert snap["python_executable"]
    assert isinstance(snap["sessions"], list)
    assert isinstance(snap["background_jobs"], list)
    assert isinstance(snap["recent_commands"], list)
    assert "persistent_session_count" in snap["summary"]
    assert "running_bg_job_count" in snap["summary"]


def test_record_shell_command_filters_and_redacts_secrets(tmp_path: Path) -> None:
    _clear_history()
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    try:
        record_shell_command(
            command="curl -H 'Authorization: Bearer supersecret_token_value_12345' https://example.com",
            shell="powershell",
            cwd=str(ws_a),
            thread_id="t1",
            exit_code=0,
            duration_ms=42,
        )
        record_shell_command(
            command="echo sk-1234567890abcdefghijklmnop",
            shell="cmd",
            cwd=str(ws_b),
            thread_id="t2",
            exit_code=1,
            duration_ms=15,
        )

        snap_a = shell_session_snapshot(workspace_root=ws_a, thread_id="t1", include_bg_jobs=False)
        assert snap_a["summary"]["recent_command_count"] == 1
        cmd_a = snap_a["recent_commands"][0]["command"]
        assert "supersecret_token_value_12345" not in cmd_a
        assert "[REDACTED]" in cmd_a

        snap_b = shell_session_snapshot(workspace_root=ws_b, thread_id="t2", include_bg_jobs=False)
        assert snap_b["summary"]["recent_command_count"] == 1
        cmd_b = snap_b["recent_commands"][0]["command"]
        assert "sk-1234567890abcdefghijklmnop" not in cmd_b
        assert "[REDACTED]" in cmd_b
    finally:
        _clear_history()


def test_snapshot_captures_live_sessions_and_bg_jobs(tmp_path: Path) -> None:
    tid = "__test_introspect_tid__"
    job_id = "__test_introspect_job__"
    fake_sess = SimpleNamespace(
        exe="pwsh.exe",
        cwd=str(tmp_path),
        alive=True,
        _active_token="tok_busy",
        proc=SimpleNamespace(pid=42424, returncode=None),
    )
    fake_job = SimpleNamespace(
        task_id=job_id,
        proc=SimpleNamespace(pid=51515, returncode=None),
        shell="python",
        command="python -m http.server",
        cwd=str(tmp_path),
        thread_id=tid,
        _kill_requested=False,
        exit_code=None,
        started_at=1.0,
        finished_at=None,
        lines=["ready"],
        stdout_tail=lambda _n=2000: "ready",
        stderr_tail=lambda _n=2000: "",
    )

    shell_tools._PERSISTENT_SHELLS._sessions[tid] = fake_sess  # type: ignore[assignment]
    shell_tools._BG_MANAGER._entries[job_id] = fake_job  # type: ignore[assignment]
    try:
        snap = shell_session_snapshot(workspace_root=tmp_path, thread_id=tid, include_recent_commands=False)
        assert snap["summary"]["persistent_session_count"] == 1
        assert snap["summary"]["alive_session_count"] == 1
        assert snap["sessions"][0]["pid"] == 42424
        assert snap["sessions"][0]["busy"] is True
        assert snap["summary"]["bg_job_count"] == 1
        assert snap["summary"]["running_bg_job_count"] == 1
        assert snap["background_jobs"][0]["pid"] == 51515
    finally:
        shell_tools._PERSISTENT_SHELLS._sessions.pop(tid, None)
        shell_tools._BG_MANAGER._entries.pop(job_id, None)


def test_registered_via_shell_and_project_tools() -> None:
    reg_shell = ToolRegistry()
    shell_tools.register_shell_tools(reg_shell)
    spec_s = reg_shell.get("shell_session_snapshot")
    assert spec_s is not None
    assert spec_s.tier == ToolTier.READ_ONLY

    reg_proj = ToolRegistry()
    project_tools.register_project_tools(reg_proj)
    spec_p = reg_proj.get("shell_session_snapshot")
    assert spec_p is not None
    assert spec_p.tier == ToolTier.READ_ONLY

    res = asyncio.run(spec_p.handler({"include_bg_jobs": False}, ToolContext()))
    assert res.ok is True
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["host_pid"] == os.getpid()
