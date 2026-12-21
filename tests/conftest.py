from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_live_workbench_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any pytest run from signaling or mutating live Kiri Workbench host state."""
    monkeypatch.setenv("KIRI_WORKBENCH_IPC_PATH", str(tmp_path / "workbench_host_ipc.json"))
    monkeypatch.setenv("KIRI_WORKBENCH_WINDOW_STATE_PATH", str(tmp_path / "workbench_window.json"))
    monkeypatch.setenv("KIRI_WORKBENCH_LOG_PATH", str(tmp_path / "workbench_host.log"))
