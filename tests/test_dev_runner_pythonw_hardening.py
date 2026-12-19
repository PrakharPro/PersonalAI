from __future__ import annotations

import ast
import asyncio
import json
import logging
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from core.tools import admin_tools, code_intel_tools, dev_runner, dev_tools
from core.tools.dev_runner import (
    DevCheckPreset,
    _handle_dev_run_check,
    default_dev_presets,
    load_dev_presets,
    register_dev_runner_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.workspace import WorkspaceManager, resolve_console_python

_EXPECTED_NO_WINDOW = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
_REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeAsyncProc:
    def __init__(self, stdout: bytes = b"ok\n", stderr: bytes = b"", returncode: int = 0) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode: int | None = returncode
        self.pid = 7777

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    async def wait(self) -> int:
        return int(self.returncode or 0)

    def kill(self) -> None:
        self.returncode = -9


def test_resolve_console_python_handles_sibling_fallback_and_bare_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    py_exe = scripts_dir / "python.exe"
    pyw_exe = scripts_dir / "pythonw.exe"
    py_exe.write_bytes(b"MZ")
    pyw_exe.write_bytes(b"MZ")

    # Sibling python.exe exists -> upgraded to console python.exe
    assert resolve_console_python(pyw_exe) == str(py_exe)
    assert resolve_console_python(str(scripts_dir / "PYTHONW.EXE")) == str(py_exe)

    # Default (None) reads sys.executable dynamically
    monkeypatch.setattr(sys, "executable", str(pyw_exe))
    assert resolve_console_python() == str(py_exe)

    # Sibling python.exe missing -> falls back cleanly to pythonw.exe path
    lonely_dir = tmp_path / "lonely"
    lonely_dir.mkdir()
    lonely_pyw = lonely_dir / "pythonw.exe"
    lonely_pyw.write_bytes(b"MZ")
    assert resolve_console_python(lonely_pyw) == str(lonely_pyw)

    # Bare executable names never resolve to an untrusted file in CWD
    untrusted_cwd = tmp_path / "cwd_trap"
    untrusted_cwd.mkdir()
    (untrusted_cwd / "python.exe").write_bytes(b"TRAP")
    monkeypatch.chdir(untrusted_cwd)
    assert resolve_console_python("pythonw.exe") == "python.exe"
    assert resolve_console_python("pythonw") == "python"
    assert resolve_console_python("pythonw3.exe") == "python3.exe"

    # Non-pythonw paths pass through untouched
    assert resolve_console_python(py_exe) == str(py_exe)


def test_load_dev_presets_under_pythonw_preserves_config_without_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    py_exe = scripts_dir / "python.exe"
    pyw_exe = scripts_dir / "pythonw.exe"
    py_exe.write_bytes(b"MZ")
    pyw_exe.write_bytes(b"MZ")

    monkeypatch.setattr(sys, "executable", str(pyw_exe))
    cfg = {
        "agent": {
            "dev_checks": {
                "pytest": {
                    "read_only": False,
                    "auto_approve": False,
                    "supports_target": True,
                    "timeout_s": 42.0,
                },
                "python_syntax": {
                    "read_only": True,
                    "auto_approve": True,
                    "supports_target": True,
                },
                "custom_pyw": {
                    "command": [str(pyw_exe), "-m", "py_compile"],
                    "read_only": True,
                    "auto_approve": True,
                    "supports_target": True,
                },
                "blocked_shell": {
                    "command": ["powershell.exe", "-Command", "whoami"],
                    "read_only": True,
                    "auto_approve": True,
                },
            }
        }
    }

    with caplog.at_level(logging.WARNING):
        presets = load_dev_presets(cfg)

    assert presets["pytest"].argv[0] == str(py_exe)
    assert presets["pytest"].timeout_s == 42.0
    assert presets["python_syntax"].argv[0] == str(py_exe)
    assert presets["python_syntax"].auto_approve is True
    assert presets["custom_pyw"].argv[0] == str(py_exe)
    assert "blocked_shell" not in presets

    # Only blocked_shell should have triggered a warning, never pytest/python_syntax/custom_pyw
    warned_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "blocked_shell" in warned_text
    assert "pytest" not in warned_text
    assert "python_syntax" not in warned_text
    assert "custom_pyw" not in warned_text


async def test_dev_run_check_succeeds_when_sys_executable_is_pythonw_with_or_without_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    (ws_root / "ok_mod.py").write_text("VALUE = 21 * 2\n", encoding="utf-8")

    # 1. Real execution when sys.executable is simulated as sibling pythonw.exe next to real python
    real_py = Path(sys.executable)
    real_pyw = real_py.with_name("pythonw.exe")
    if real_pyw.is_file():
        monkeypatch.setattr(sys, "executable", str(real_pyw))
        mgr = WorkspaceManager({"repo": str(ws_root)}, default_workspace="repo")
        reg = ToolRegistry()
        register_dev_runner_tools(reg, {})
        assert reg.resolve_tier("dev_run_check", {"preset": "python_syntax"}) == ToolTier.READ_ONLY

        res = await reg.execute(
            "dev_run_check",
            {"workspace": "repo", "preset": "python_syntax", "target": "ok_mod.py"},
            ToolContext(workspace_manager=mgr),
        )
        assert res.ok is True, res.output
        payload = json.loads(res.output)
        assert payload["exit_code"] == 0

    # 2. Standalone pythonw.exe path with no sibling python.exe still passes allowlist and runs cleanly
    captured_argv: list[tuple[Any, ...]] = []

    async def _fake_exec(*args: Any, **_kwargs: Any) -> _FakeAsyncProc:
        captured_argv.append(args)
        return _FakeAsyncProc(stdout=b"1 passed\n", stderr=b"", returncode=0)

    lonely_pyw = tmp_path / "isolated_venv" / "Scripts" / "pythonw.exe"
    monkeypatch.setattr(sys, "executable", str(lonely_pyw))
    monkeypatch.setattr(dev_runner.asyncio, "create_subprocess_exec", _fake_exec)

    defaults = default_dev_presets()
    assert defaults["pytest"].argv[0] == str(lonely_pyw)

    mgr = WorkspaceManager({"repo": str(ws_root)}, default_workspace="repo")
    reg = ToolRegistry()
    register_dev_runner_tools(reg, {})
    res_lonely = await reg.execute(
        "dev_run_check",
        {"workspace": "repo", "preset": "pytest", "target": "ok_mod.py"},
        ToolContext(workspace_manager=mgr),
        approved=True,
    )
    assert res_lonely.ok is True
    assert captured_argv[-1][0] == str(lonely_pyw)


async def test_dev_run_check_returns_structured_error_on_disallowed_or_missing_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_root = tmp_path / "repo"
    ws_root.mkdir()
    mgr = WorkspaceManager({"repo": str(ws_root)}, default_workspace="repo")
    ctx = ToolContext(workspace_manager=mgr)

    # Disallowed shell preset returns structured ToolResult(ok=False) instead of raising ValueError
    bad_presets = {
        "bad": DevCheckPreset(
            name="bad",
            argv=("powershell.exe", "-Command", "echo nope"),
            supports_target=False,
        )
    }
    res_bad = await _handle_dev_run_check({"workspace": "repo", "preset": "bad"}, ctx, presets=bad_presets)
    assert res_bad.ok is False
    assert "not in the non-shell dev_checks allowlist" in json.loads(res_bad.output)["error"]

    # Missing executable on host raises FileNotFoundError -> structured ToolResult(ok=False)
    async def _raise_fnf(*_args: Any, **_kwargs: Any) -> _FakeAsyncProc:
        raise FileNotFoundError("godot.exe not found")

    monkeypatch.setattr(dev_runner.asyncio, "create_subprocess_exec", _raise_fnf)
    missing_presets = {
        "godot_check": DevCheckPreset(
            name="godot_check",
            argv=("godot.exe", "--headless", "--quit"),
            supports_target=False,
        )
    }
    res_missing = await _handle_dev_run_check(
        {"workspace": "repo", "preset": "godot_check"},
        ctx,
        presets=missing_presets,
    )
    assert res_missing.ok is False
    assert "godot.exe not found" in json.loads(res_missing.output)["error"]


@pytest.mark.parametrize("platform", ["win32", "linux"])
async def test_dev_and_admin_tools_forward_hidden_window_flags_and_console_python(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)

    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    py_exe = scripts_dir / "python.exe"
    pyw_exe = scripts_dir / "pythonw.exe"
    py_exe.write_bytes(b"MZ")
    pyw_exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "executable", str(pyw_exe))

    ws_root = tmp_path / "target_ws"
    ws_root.mkdir()
    (ws_root / "sample.py").write_text("X = 1\n", encoding="utf-8")
    mgr = WorkspaceManager({"target_ws": str(ws_root)}, default_workspace="target_ws")
    ctx = ToolContext(workspace_manager=mgr)

    captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def _fake_exec(*args: Any, **kwargs: Any) -> _FakeAsyncProc:
        captured.append((args, dict(kwargs)))
        return _FakeAsyncProc(stdout=b"", stderr=b"", returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(code_intel_tools.shutil, "which", lambda _name: None)

    # 1. dev_runner._handle_dev_run_check
    reg = ToolRegistry()
    register_dev_runner_tools(reg, {})
    r1 = await reg.execute(
        "dev_run_check",
        {"workspace": "target_ws", "preset": "python_syntax", "target": "sample.py"},
        ctx,
    )
    assert r1.ok is True
    assert captured[-1][0][0] == str(py_exe)

    # 2. dev_tools._run_exec
    rc, _out, _err, timed_out = await dev_tools._run_exec(["git", "status"], cwd=ws_root)
    assert rc == 0 and timed_out is False

    # 3. code_intel_tools._handle_code_diagnostics(run_tests=True)
    r3 = await code_intel_tools._handle_code_diagnostics(
        {"workspace": "target_ws", "paths": ["sample.py"], "run_tests": True},
        ctx,
    )
    assert r3.ok is True
    assert captured[-1][0][0] == str(py_exe)

    # 4. admin_tools._handle_pkg_manage(manager="pip", action="list")
    admin_reg = ToolRegistry()
    admin_tools.register_admin_tools(admin_reg)
    r4 = await admin_reg.execute("pkg_manage", {"manager": "pip", "action": "list", "package": None}, ctx)
    assert r4.ok is True
    assert captured[-1][0][0] == str(py_exe)

    assert len(captured) == 4
    for _args, kwargs in captured:
        if platform == "win32":
            assert kwargs.get("creationflags") == _EXPECTED_NO_WINDOW
        else:
            assert "creationflags" not in kwargs


def test_dev_and_admin_tool_modules_unpack_hidden_window_creationflags_in_ast() -> None:
    expected_counts = {
        "core/tools/dev_runner.py": 1,
        "core/tools/dev_tools.py": 1,
        "core/tools/admin_tools.py": 1,
    }
    for rel_path, expected_count in expected_counts.items():
        fpath = _REPO_ROOT / rel_path
        tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and f"{node.func.value.id}.{node.func.attr}" == "asyncio.create_subprocess_exec"
        ]
        assert len(calls) == expected_count, f"{rel_path}: expected {expected_count}, got {len(calls)}"
        for call in calls:
            has_unpack = any(
                kw.arg is None
                and isinstance(kw.value, ast.Call)
                and (
                    (isinstance(kw.value.func, ast.Name) and kw.value.func.id == "hidden_window_creationflags")
                    or (isinstance(kw.value.func, ast.Attribute) and kw.value.func.attr == "hidden_window_creationflags")
                )
                for kw in call.keywords
            )
            assert has_unpack, f"{rel_path}:{call.lineno} missing **hidden_window_creationflags()"
