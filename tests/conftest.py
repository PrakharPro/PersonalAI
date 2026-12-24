from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_live_workbench_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any pytest run from signaling or mutating live Kiri Workbench host state or leaking ambient cloud keys."""
    monkeypatch.setenv("KIRI_WORKBENCH_IPC_PATH", str(tmp_path / "workbench_host_ipc.json"))
    monkeypatch.setenv("KIRI_WORKBENCH_WINDOW_STATE_PATH", str(tmp_path / "workbench_window.json"))
    monkeypatch.setenv("KIRI_WORKBENCH_LOG_PATH", str(tmp_path / "workbench_host.log"))
    for env_key in (
        "NVIDIA_API_KEY",
        "NVIDIA_API_KEY_2",
        "NVIDIA_API_KEYS",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "CUSTOM_LLM_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)
