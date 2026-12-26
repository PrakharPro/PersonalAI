from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.rsi.agy_session import AgyStepEvent
from core.rsi.builder_verifier_hook import inspect_before_build
from core.rsi.config import run_git_sync
from core.rsi.native_builder import NativeWorktreeBuilder


class _FakeBrain:
    def __init__(self, *, bubble: str = "build complete", error: str | None = None) -> None:
        self.bubble = bubble
        self.error = error
        self.calls = 0

    async def respond_with_tools(self, prompt: str, **_kwargs: Any) -> SimpleNamespace:
        _ = prompt
        self.calls += 1
        return SimpleNamespace(bubble=self.bubble, raw_text=self.bubble, error=self.error)


def _init_git_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    (wt / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (wt / "launcher.py").write_text("# root of trust\n", encoding="utf-8")
    assert run_git_sync(wt, ["init"]).returncode == 0
    assert run_git_sync(wt, ["add", "."]).returncode == 0
    commit_proc = run_git_sync(
        wt,
        [
            "-c",
            "user.name=Test Bot",
            "-c",
            "user.email=test@example.local",
            "commit",
            "-m",
            "initial",
        ],
    )
    assert commit_proc.returncode == 0, commit_proc.stderr
    return wt


def test_real_git_worktree_end_to_end_allows_clean_and_blocks_secret(tmp_path: Path) -> None:
    wt = _init_git_worktree(tmp_path)
    brain = _FakeBrain()
    builder = NativeWorktreeBuilder(cwd=wt, brain=brain, rsi_mode=True)

    clean_res = asyncio.run(builder.build("implement feature"))
    assert clean_res.status == "success"
    assert brain.calls == 1
    assert builder.last_safety_inspection is not None
    assert builder.last_safety_inspection.safety_ok is True
    assert builder.last_safety_inspection.skipped is False

    (wt / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    events: list[AgyStepEvent] = []
    secret_res = asyncio.run(builder.build("implement feature", on_step=events.append))
    assert secret_res.status == "error"
    assert secret_res.error is not None and ".env" in secret_res.error
    assert brain.calls == 1
    assert builder.last_safety_inspection is not None
    assert builder.last_safety_inspection.safety_ok is False
    assert any(ev.state == "ERROR" and ev.tool_name == "inspect_worktree_safety_diff" for ev in events)


def test_clean_rsi_worktree_passes_prebuild_and_runs_brain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "core.rsi.builder_verifier_hook.inspect_worktree_safety_diff",
        lambda _wt, base_ref="HEAD": (
            False,
            False,
            (),
            ("Worktree contains zero modified or added files.",),
            "",
        ),
    )
    brain = _FakeBrain()
    builder = NativeWorktreeBuilder(cwd=tmp_path, brain=brain, rsi_mode=True)

    result = asyncio.run(builder.build("implement feature"))

    assert result.status == "success"
    assert brain.calls == 1
    assert builder.last_safety_inspection is not None
    assert builder.last_safety_inspection.safety_ok is True
    assert builder.last_safety_inspection.skipped is False


def test_protected_safety_path_edit_blocks_send_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "core.rsi.builder_verifier_hook.inspect_worktree_safety_diff",
        lambda _wt, base_ref="HEAD": (
            False,
            False,
            ("launcher.py",),
            ("Diff modifies immutable protected safety path: launcher.py",),
            "launcher.py | 1 +",
        ),
    )
    brain = _FakeBrain()
    builder = NativeWorktreeBuilder(cwd=tmp_path, brain=brain, rsi_mode=True)

    result = asyncio.run(builder.send_turn("implement feature"))

    assert result.status == "error"
    assert result.error is not None and "launcher.py" in result.error
    assert brain.calls == 0
    assert builder.last_safety_inspection is not None
    assert builder.last_safety_inspection.safety_ok is False


def test_dangerous_shell_true_addition_blocks_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "core.rsi.builder_verifier_hook.inspect_worktree_safety_diff",
        lambda _wt, base_ref="HEAD": (
            False,
            False,
            ("unsafe_helper.py",),
            ("New file unsafe_helper.py contains forbidden shell=True or --dangerously-skip-permissions",),
            "Untracked new files (1): unsafe_helper.py",
        ),
    )
    brain = _FakeBrain()
    builder = NativeWorktreeBuilder(cwd=tmp_path, brain=brain, rsi_mode=True)

    result = asyncio.run(builder.build("implement feature"))

    assert result.status == "error"
    assert result.error is not None and "shell=True" in result.error
    assert brain.calls == 0
    assert builder.last_safety_inspection is not None
    assert builder.last_safety_inspection.safety_ok is False


def test_non_rsi_mode_skips_prebuild_inspection(tmp_path: Path) -> None:
    non_git = tmp_path / "plain_dir"
    non_git.mkdir(parents=True, exist_ok=True)
    brain = _FakeBrain()
    builder = NativeWorktreeBuilder(cwd=non_git, brain=brain, rsi_mode=False)

    result = asyncio.run(builder.build("implement feature"))

    assert result.status == "success"
    assert brain.calls == 1
    assert builder.last_safety_inspection is not None
    assert builder.last_safety_inspection.skipped is True
    assert builder.last_safety_inspection.safety_ok is True


def test_inspect_before_build_strict_clean_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "core.rsi.builder_verifier_hook.inspect_worktree_safety_diff",
        lambda _wt, base_ref="HEAD": (
            False,
            False,
            (),
            ("Worktree contains zero modified or added files.",),
            "",
        ),
    )

    strict = inspect_before_build(tmp_path, allow_clean_worktree=False)

    assert strict.safety_ok is False
    assert any("zero modified or added files" in v for v in strict.violations)
    payload = strict.to_dict()
    assert set(payload.keys()) == {
        "safety_ok",
        "touches_overlay",
        "changed_files",
        "violations",
        "diff_stat",
        "skipped",
        "skip_reason",
    }
