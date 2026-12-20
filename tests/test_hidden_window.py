from __future__ import annotations

import ast
import asyncio
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

from core.rsi import agy_session, config as rsi_config, deployer, merge_queue, native_builder, orchestrator, verifier
from core.tools import code_intel_tools
from core.tools.registry import ToolContext
from core.tools.workspace import WorkspaceManager, hidden_window_creationflags

_EXPECTED_NO_WINDOW = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
_REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeStreamReader:
    async def readline(self) -> bytes:
        return b""


class _FakeStreamWriter:
    def __init__(self) -> None:
        self._closed = False

    def is_closing(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True

    async def wait_closed(self) -> None:
        return None


class _FakeAsyncProcess:
    def __init__(self, stdout: bytes = b"[]", stderr: bytes = b"", returncode: int = 0) -> None:
        self._stdout_bytes = stdout
        self._stderr_bytes = stderr
        self.returncode: int | None = returncode
        self.pid = 4242
        self.stdin = _FakeStreamWriter()
        self.stdout = _FakeStreamReader()
        self.stderr = _FakeStreamReader()

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout_bytes, self._stderr_bytes

    async def wait(self) -> int:
        return int(self.returncode or 0)

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9


def test_hidden_window_creationflags_win32_returns_create_no_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    flags = hidden_window_creationflags()
    assert flags == {"creationflags": _EXPECTED_NO_WINDOW}

    # Mutating the returned dict must not leak to subsequent calls.
    flags["creationflags"] = 0
    assert hidden_window_creationflags() == {"creationflags": _EXPECTED_NO_WINDOW}


def test_hidden_window_creationflags_win32_fallback_when_attr_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(subprocess, "CREATE_NO_WINDOW", raising=False)
    assert hidden_window_creationflags() == {"creationflags": 0x08000000}


@pytest.mark.parametrize("platform", ["linux", "darwin", "freebsd13"])
def test_hidden_window_creationflags_non_win32_returns_empty_dict(
    platform: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    assert hidden_window_creationflags() == {}


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_sync_rsi_subprocess_run_forwards_hidden_window_flags(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    captured: list[dict[str, Any]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(dict(kwargs))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=str(tmp_path) + "\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    rsi_config.assert_git_repo_root(tmp_path)
    deployer.run_git_sync(tmp_path, ["status"])
    merge_queue.run_git_sync(tmp_path, ["status"])
    orchestrator.run_git_sync(tmp_path, ["status"])
    verifier.run_git_sync(tmp_path, ["status"])

    assert len(captured) == 5
    for kwargs in captured:
        if platform == "win32":
            assert kwargs.get("creationflags") == _EXPECTED_NO_WINDOW
        else:
            assert "creationflags" not in kwargs


@pytest.mark.parametrize("platform", ["win32", "linux"])
async def test_async_rsi_and_code_intel_subprocesses_forward_hidden_window_flags(
    platform: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def _fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> _FakeAsyncProcess:
        captured.append((args, dict(kwargs)))
        return _FakeAsyncProcess(stdout=b"", stderr=b"", returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    # 1. core/rsi/verifier.py -> RSIVerifier._run_check_subprocess_with_rc
    ver = verifier.RSIVerifier(repo_root=tmp_path)
    rc, _tail = await ver._run_check_subprocess_with_rc([sys.executable, "-V"], cwd=tmp_path)
    assert rc == 0

    # 2. core/rsi/native_builder.py -> run_worktree_check
    builder = native_builder.NativeWorktreeBuilder(cwd=tmp_path, brain=None, repo_root=tmp_path)
    check_spec = builder._registry.get("run_worktree_check")
    assert check_spec is not None
    ws_mgr = WorkspaceManager({"wt": tmp_path}, default_workspace="wt", project_root=tmp_path)
    ctx = ToolContext(workspace_manager=ws_mgr, active_workspace_path=str(tmp_path))
    check_res = await check_spec.handler({"argv": ["python", "-V"]}, ctx)
    assert check_res.ok is True

    # 3. core/rsi/agy_session.py -> check_agy_login_status
    auth_ok, _auth_msg = await agy_session.check_agy_login_status(cwd=tmp_path, command_prefix=["fake-agy"])
    assert auth_ok is True

    # 4. core/rsi/agy_session.py -> AgyStreamSession.start
    sess = agy_session.AgyStreamSession(cwd=tmp_path, command_prefix=["fake-agy"], skip_auth_preflight=True)
    await sess.start()
    await sess.close()

    # 5. core/tools/code_intel_tools.py -> _run_rg_search
    sample_py = tmp_path / "sample.py"
    sample_py.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/{name}" if name in ("rg", "ruff") else None)
    rg_hits = await code_intel_tools._run_rg_search(
        tmp_path,
        pattern="x",
        file_glob=None,
        fixed_strings=True,
        case_sensitive=False,
        context_lines=0,
        output_mode="content",
        max_hits=10,
    )
    assert rg_hits == []

    # 6 & 7. core/tools/code_intel_tools.py -> _handle_code_diagnostics (ruff + pytest)
    diag_res = await code_intel_tools._handle_code_diagnostics(
        {"workspace": "wt", "paths": ["sample.py"], "run_tests": True},
        ctx,
    )
    assert diag_res.ok is True

    assert len(captured) == 7
    for _args, kwargs in captured:
        if platform == "win32":
            assert kwargs.get("creationflags") == _EXPECTED_NO_WINDOW
        else:
            assert "creationflags" not in kwargs


def _call_target_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        return f"{node.func.value.id}.{node.func.attr}"
    return ""


def _has_hidden_window_kwarg_unpack(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Call):
            fn = kw.value.func
            if isinstance(fn, ast.Name) and fn.id == "hidden_window_creationflags":
                return True
            if isinstance(fn, ast.Attribute) and fn.attr == "hidden_window_creationflags":
                return True
    return False


def test_all_targeted_modules_unpack_hidden_window_creationflags_in_ast() -> None:
    expected_counts = {
        "core/rsi/config.py": 1,
        "core/rsi/deployer.py": 0,
        "core/rsi/merge_queue.py": 0,
        "core/rsi/orchestrator.py": 0,
        "core/rsi/verifier.py": 1,
        "core/rsi/native_builder.py": 1,
        "core/rsi/agy_session.py": 2,
        "core/tools/code_intel_tools.py": 3,
    }
    target_calls = {"subprocess.run", "asyncio.create_subprocess_exec"}

    for rel_path, expected_count in expected_counts.items():
        file_path = _REPO_ROOT / rel_path
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        spawn_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _call_target_name(node) in target_calls
        ]
        assert len(spawn_calls) == expected_count, (
            f"{rel_path}: expected {expected_count} subprocess call(s), found {len(spawn_calls)}"
        )
        for call in spawn_calls:
            assert _has_hidden_window_kwarg_unpack(call), (
                f"{rel_path}:{call.lineno} missing **hidden_window_creationflags()"
            )
