from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from core.bus import EventBus
from core.tools.catastrophic_fuse import is_catastrophic_command, is_catastrophic_delete_path
from core.tools.fs_tools import register_fs_tools
from core.tools.gui_tools import (
    abort_active_gui,
    is_gui_aborted,
    register_gui_tools,
    reset_gui_abort,
)
from core.tools.os_tools import register_os_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.self_guard import (
    is_in_self_repo,
    restore_self_file_from_backup,
    snapshot_self_file,
    verify_python_syntax,
)
from core.tools.shell_tools import register_shell_tools


def test_catastrophic_fuse_blocks_mass_wipe_and_allows_normal_work(tmp_path: Path) -> None:
    # Catastrophic shell commands MUST be blocked
    for bad_cmd in (
        "Format-Volume -DriveLetter C -Force",
        "diskpart /s wipe.txt",
        "bcdedit /deletevalue {current}",
        "reg delete HKLM /f",
        "Remove-Item -Recurse -Force C:\\Windows",
        "Remove-Item -Recurse -Force C:\\",
        "rm -rf /",
        "rmdir /s /q C:\\Users",
    ):
        is_cat, reason = is_catastrophic_command(bad_cmd)
        assert is_cat, f"Expected catastrophic block for: {bad_cmd}"
        assert reason

    # Normal developer / laptop commands MUST be allowed
    for good_cmd in (
        "git status",
        "pip install httpx",
        "taskkill /IM notepad.exe /F",
        "Get-Content .env",
        f"Remove-Item -Recurse -Force '{tmp_path / 'sub'}'",
        "python -c \"print('hello')\"",
    ):
        is_cat, reason = is_catastrophic_command(good_cmd)
        assert not is_cat, f"Unexpectedly blocked normal command {good_cmd}: {reason}"

    # Catastrophic path deletes MUST be blocked
    for bad_path in (
        Path("C:\\"),
        Path("C:\\Windows"),
        Path("C:\\Program Files"),
        Path("C:\\Users"),
        Path.home(),
    ):
        is_cat, reason = is_catastrophic_delete_path(bad_path)
        assert is_cat, f"Expected catastrophic delete block for: {bad_path}"
        assert reason

    # Normal subdirectory deletes MUST be allowed
    safe_sub = tmp_path / "scratch_folder"
    safe_sub.mkdir(parents=True, exist_ok=True)
    is_cat, _ = is_catastrophic_delete_path(safe_sub)
    assert not is_cat


def test_self_guard_snapshot_and_syntax_auto_restore(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    target = repo_root / "sample_mod.py"
    original = "def greet() -> str:\n    return 'ok'\n"
    target.write_text(original, encoding="utf-8")

    assert is_in_self_repo(target, repo_root=repo_root)
    backup_path = snapshot_self_file(target, repo_root=repo_root)
    assert backup_path is not None and backup_path.exists()

    # Corrupt syntax -> verify_python_syntax fails and restore brings original back
    target.write_text("def broken(:\n    pass\n", encoding="utf-8")
    ok, err = verify_python_syntax(target)
    assert not ok
    assert "syntax" in err.lower()
    restore_self_file_from_backup(target, backup_path)
    assert target.read_text(encoding="utf-8") == original

    # Valid edit -> verify_python_syntax passes
    updated = "def greet() -> str:\n    return 'upgraded'\n"
    target.write_text(updated, encoding="utf-8")
    ok2, err2 = verify_python_syntax(target)
    assert ok2
    assert err2 == ""
    assert target.read_text(encoding="utf-8") == updated


def test_launcher_rollback_restores_backup_without_touching_unrelated_dirty_files(tmp_path: Path) -> None:
    import launcher

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    edited = repo_root / "core_mod.py"
    edited.write_text("BROKEN = 1\n", encoding="utf-8")
    unrelated = repo_root / "user_dirty.txt"
    unrelated.write_text("keep me untouched", encoding="utf-8")

    backup_dir = tmp_path / "backup_snap"
    backup_dir.mkdir()
    (backup_dir / "core_mod.py").write_text("GOOD = 1\n", encoding="utf-8")

    marker = {"backup_dir": str(backup_dir), "files": ["core_mod.py"]}
    sup = launcher.UpgradeSupervisor(repo_root=repo_root)
    restored = sup._perform_rollback(marker, reason="test_boot_fail", stderr_tail="boom")
    assert restored is True
    assert edited.read_text(encoding="utf-8") == "GOOD = 1\n"
    assert unrelated.read_text(encoding="utf-8") == "keep me untouched"


@pytest.mark.asyncio
async def test_shell_fs_os_and_post_untrusted_mutations_allowed(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_shell_tools(reg)
    register_fs_tools(reg)
    register_os_tools(reg)

    ctx = ToolContext(
        session_tainted=True,  # Even if marked tainted, God-Mode allows mutations!
    )

    # 1. Shell exec (PowerShell + Python) + catastrophic block
    res_ps = await reg.execute("shell_exec", {"command": "Write-Output 'GODMODE_OK'", "shell": "powershell"}, ctx)
    assert res_ps.ok
    assert "GODMODE_OK" in res_ps.output

    res_py = await reg.execute("shell_exec", {"command": "print(6 * 7)", "shell": "python"}, ctx)
    assert res_py.ok
    assert "42" in res_py.output

    res_cat = await reg.execute("shell_exec", {"command": "Format-Volume -DriveLetter C -Force"}, ctx)
    assert not res_cat.ok
    assert res_cat.denied is True

    # 2. Full-disk FS CRUD + catastrophic delete block
    test_file = tmp_path / "hello.txt"
    r_write = await reg.execute("fs_write", {"path": str(test_file), "content": "line1\nline2\n"}, ctx)
    assert r_write.ok
    assert test_file.exists()

    r_read = await reg.execute("fs_read", {"path": str(test_file)}, ctx)
    assert r_read.ok
    assert "line1" in r_read.output

    r_patch = await reg.execute(
        "fs_edit",
        {"path": str(test_file), "target": "line2", "replacement": "line2_patched"},
        ctx,
    )
    assert r_patch.ok
    assert "line2_patched" in test_file.read_text(encoding="utf-8")

    r_grep = await reg.execute("fs_search", {"root": str(tmp_path), "content_query": "line2_patched"}, ctx)
    assert r_grep.ok
    assert "line2_patched" in r_grep.output

    r_bad_del = await reg.execute("fs_delete", {"path": "C:\\Windows", "permanent": True}, ctx)
    assert not r_bad_del.ok

    r_del = await reg.execute("fs_delete", {"path": str(test_file), "permanent": True}, ctx)
    assert r_del.ok
    assert not test_file.exists()

    # 3. OS tools
    r_stats = await reg.execute("system_control", {"action": "telemetry"}, ctx)
    assert r_stats.ok
    assert "cpu" in r_stats.output.lower()

    r_procs = await reg.execute("process_list", {"limit": 5}, ctx)
    assert r_procs.ok
    assert "processes" in r_procs.output.lower()


@pytest.mark.asyncio
async def test_gui_tools_kill_switch_corner_failsafe_and_self_ghosting() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    ghost_events: list[bool] = []
    bus.subscribe("overlay.gui_ghost.set", lambda ev: ghost_events.append(bool(ev.payload.get("ghosted"))))

    reg = ToolRegistry()
    register_gui_tools(reg)
    ctx = ToolContext(bus=bus)

    # 1. Kill switch blocks GUI click immediately
    abort_active_gui()
    assert is_gui_aborted() is True
    r_aborted = await reg.execute("gui_mouse", {"action": "click", "x": 200, "y": 200}, ctx)
    assert not r_aborted.ok
    assert "abort" in r_aborted.output.lower() or "stop" in r_aborted.output.lower()
    reset_gui_abort()
    assert is_gui_aborted() is False

    # 2. Corner-slam (0, 0) fail-safe blocks GUI click
    with patch("core.tools.gui_tools._check_corner_slam", return_value=True):
        r_corner = await reg.execute("gui_mouse", {"action": "click", "x": 250, "y": 250}, ctx)
        assert not r_corner.ok
        assert "fail-safe" in r_corner.output.lower() or "corner" in r_corner.output.lower() or "abort" in r_corner.output.lower()
    reset_gui_abort()

    # 3. Normal click emits overlay.gui_ghost.set True -> False around mocked SendInput
    with (
        patch("core.tools.gui_tools._check_corner_slam", return_value=False),
        patch("core.tools.gui_tools._send_mouse_input") as mock_input,
    ):
        r_ok = await reg.execute("gui_mouse", {"action": "click", "x": 300, "y": 300}, ctx)
        assert r_ok.ok
        assert mock_input.call_count >= 2
    await bus.drain()
    assert ghost_events == [True, False]
    await bus.shutdown()
