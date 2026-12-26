from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.rsi import builder_verifier_hook
from core.rsi.builder_verifier_hook import PreBuildInspectionResult, format_prebuild_rejection
from core.rsi.native_builder import NativeWorktreeBuilder


class _StubBrain:
    def __init__(self) -> None:
        self.calls = 0

    async def respond_with_tools(self, prompt: str, **_kwargs: Any) -> SimpleNamespace:
        _ = prompt
        self.calls += 1
        return SimpleNamespace(bubble="ok", raw_text="ok", error=None)


def test_format_prebuild_rejection_empty_and_multiple() -> None:
    empty = PreBuildInspectionResult(
        safety_ok=False,
        touches_overlay=False,
        changed_files=(),
        violations=(),
        diff_stat="",
    )
    assert format_prebuild_rejection(empty) == "Pre-build worktree safety inspection failed."

    multi = PreBuildInspectionResult(
        safety_ok=False,
        touches_overlay=False,
        changed_files=(".env", "launcher.py"),
        violations=("Forbidden secret file: .env", "Protected path modified:\nlauncher.py"),
        diff_stat="",
    )
    msg = format_prebuild_rejection(multi)
    assert msg.startswith("Pre-build worktree safety inspection failed: ")
    assert ".env" in msg
    assert "launcher.py" in msg
    assert "\n" not in msg


def test_native_builder_forwards_default_and_override_base_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_refs: list[str] = []

    def _fake_inspect(
        worktree_path: Path,
        *,
        base_ref: str = "HEAD",
        rsi_mode: bool = True,
        allow_clean_worktree: bool = True,
    ) -> PreBuildInspectionResult:
        _ = (worktree_path, rsi_mode, allow_clean_worktree)
        seen_refs.append(base_ref)
        return PreBuildInspectionResult(
            safety_ok=True,
            touches_overlay=False,
            changed_files=(),
            violations=(),
            diff_stat="",
        )

    monkeypatch.setattr(builder_verifier_hook, "inspect_before_build", _fake_inspect)
    brain = _StubBrain()
    builder = NativeWorktreeBuilder(cwd=tmp_path, brain=brain, rsi_mode=True, base_ref="origin/main")

    res_default = asyncio.run(builder.build("first turn"))
    res_override = asyncio.run(builder.build("second turn", base_ref="custom/base"))

    assert res_default.status == "success"
    assert res_override.status == "success"
    assert seen_refs == ["origin/main", "custom/base"]
    assert brain.calls == 2
