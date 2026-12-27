"""Deterministic tests for the git velocity thrash router hook synapse."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from core.bus import Event, Priority
from core import router_intel
from core.synapses import git_velocity_router_hook as hook
from plugins.senses.git_velocity_sense import GitVelocitySense


class _SpyBus:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit_nowait(self, event: Event) -> None:
        self.events.append(event)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return (proc.stdout or "").strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev Tester")
    (repo / "app.py").write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial commit")


@pytest.fixture(autouse=True)
def _clean_hook_state() -> Any:
    hook._reset_hook_state()
    yield
    hook._reset_hook_state()


def test_high_churn_emits_structured_thrash_event(tmp_path: Path) -> None:
    bus = _SpyBus()
    sense = GitVelocitySense(clock=lambda: 100.0)
    snap = {
        "ok": True,
        "is_git_repo": True,
        "workspace": str(tmp_path / "demo_repo"),
        "dirty_files": ["core/app.py"],
        "file_churn": {"core/app.py": 135},
        "total_churn": 135,
        "commit_touch_counts": {"core/app.py": 4},
        "revert_commit_count": 1,
        "revert_subjects": ["Revert bad patch"],
        "skipped_secret_files": 0,
        "signature": "sig1",
    }

    res = hook.emit_thrash_signal(
        tmp_path / "demo_repo",
        task_kind="debugging",
        bus=bus,
        sense_instance=sense,
        snapshot=snap,
        now=100.0,
    )

    assert res["emitted"] is True
    assert res["high_churn"] is True
    assert res["alert_level"] == "critical"
    assert res["routing_hint"] == "pause_and_stabilize"
    assert res["read_only"] is True
    assert len(bus.events) == 1
    ev = bus.events[0]
    assert ev.topic == hook.EVENT_TOPIC
    assert ev.priority == Priority.HIGH
    assert ev.payload["workspace"] == "demo_repo"
    assert ev.payload["alert_message"]
    assert len(hook._get_recent_signals()) == 1


def test_low_churn_does_not_emit_event(tmp_path: Path) -> None:
    bus = _SpyBus()
    sense = GitVelocitySense(clock=lambda: 50.0)
    snap = {
        "ok": True,
        "is_git_repo": True,
        "workspace": str(tmp_path / "quiet_repo"),
        "dirty_files": ["README.md"],
        "file_churn": {"README.md": 3},
        "total_churn": 3,
        "commit_touch_counts": {},
        "revert_commit_count": 0,
        "revert_subjects": [],
        "skipped_secret_files": 0,
        "signature": "quiet1",
    }

    res = hook.emit_thrash_signal(
        tmp_path / "quiet_repo",
        task_kind="coding",
        bus=bus,
        sense_instance=sense,
        snapshot=snap,
        now=50.0,
    )

    assert res["emitted"] is False
    assert res["alert_level"] == "none"
    assert res["routing_hint"] == "normal"
    assert res["alert_message"] == ""
    assert bus.events == []
    assert hook._get_recent_signals() == []


def test_emitted_event_redacts_secret_paths_and_tokens(tmp_path: Path) -> None:
    bus = _SpyBus()
    secret_assessment = {
        "ok": True,
        "workspace": str(tmp_path / "sec_repo"),
        "thrashing": True,
        "thrash_score": 0.82,
        "edit_churn": 160,
        "max_revisit_streak": 4,
        "revert_indicators": 2,
        "failure_streak": 3,
        "hot_files": [
            {"path": ".env", "revisits": 5, "churn": 50, "commit_touches": 2},
            {"path": "config/.env.local", "revisits": 4, "churn": 30, "commit_touches": 1},
            {"path": "credentials.json", "revisits": 3, "churn": 20, "commit_touches": 1},
            {"path": "secrets/id_rsa", "revisits": 3, "churn": 15, "commit_touches": 1},
            {"path": "server.pem", "revisits": 2, "churn": 10, "commit_touches": 1},
            {"path": "src/service.py", "revisits": 2, "churn": 45, "commit_touches": 1},
        ],
        "dirty_files": [".env", "credentials.json", "src/service.py"],
        "reasons": [
            "revert_loop: Bearer superSecretBearer123",
            "token sk-abc123456789xyz leaked",
            "cfg API_KEY=topsecretvalue99",
            "touched config/.env.local",
        ],
        "skipped_secret_files": 4,
    }

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(hook, "assess_workspace_velocity", lambda *_a, **_kw: secret_assessment)
        res = hook.emit_thrash_signal(tmp_path / "sec_repo", task_kind="debugging", bus=bus, now=10.0, force=True)

    assert res["emitted"] is True
    assert len(bus.events) == 1
    serialized = json.dumps(bus.events[0].payload)
    for forbidden in (
        ".env",
        ".env.local",
        "credentials.json",
        "id_rsa",
        "server.pem",
        "superSecretBearer123",
        "sk-abc123456789xyz",
        "topsecretvalue99",
    ):
        assert forbidden not in serialized
    assert "src/service.py" in serialized


def test_classify_task_kind_wires_hot_path_and_skips_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Path | str, str]] = []

    def _spy(workspace: Path | str, *, task_kind: str = "", **_kwargs: Any) -> dict[str, Any]:
        calls.append((workspace, task_kind))
        return {"emitted": False}

    monkeypatch.setattr(hook, "emit_thrash_signal", _spy)

    assert router_intel.classify_task_kind("fix pytest traceback in app.py") == "debugging"
    assert calls[-1] == (router_intel.PROJECT_ROOT, "debugging")

    # Non-code chat prompt passes task_kind='chat' and the real hook skips live git probing.
    monkeypatch.setattr(hook, "emit_thrash_signal", _ORIG_EMIT)
    assert router_intel.classify_task_kind("hello world") == "chat"


_ORIG_EMIT = hook.emit_thrash_signal


def test_cooldown_throttles_duplicate_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bus = _SpyBus()
    probe_count = 0

    def _fake_assess(workspace: Path | str, **_kw: Any) -> dict[str, Any]:
        nonlocal probe_count
        probe_count += 1
        return {
            "ok": True,
            "workspace": str(workspace),
            "thrashing": True,
            "thrash_score": 0.65,
            "edit_churn": 95,
            "max_revisit_streak": 3,
            "revert_indicators": 0,
            "failure_streak": 1,
            "hot_files": [{"path": "core/a.py", "revisits": 3, "churn": 95, "commit_touches": 1}],
            "dirty_files": ["core/a.py"],
            "reasons": ["high_churn:95"],
            "skipped_secret_files": 0,
        }

    monkeypatch.setattr(hook, "assess_workspace_velocity", _fake_assess)
    ws = tmp_path / "cool_repo"
    hook.configure_hook(bus=bus, cooldown_s=20.0)

    first = hook.emit_thrash_signal(ws, task_kind="coding", now=100.0)
    second = hook.emit_thrash_signal(ws, task_kind="coding", now=105.0)
    third = hook.emit_thrash_signal(ws, task_kind="coding", now=125.0)

    assert first["emitted"] is True
    assert second["cached"] is True
    assert second["emitted"] is False
    assert third["emitted"] is True
    assert probe_count == 2
    assert len(bus.events) == 2


def test_end_to_end_temp_repo_read_only(tmp_path: Path) -> None:
    repo = tmp_path / "e2e_repo"
    _init_repo(repo)
    (repo / "app.py").write_text("\n".join(f"line_{i} = {i}" for i in range(110)) + "\n", encoding="utf-8")
    head_before = _git(repo, "rev-parse", "HEAD")
    status_before = _git(repo, "status", "--porcelain")

    bus = _SpyBus()
    sense = GitVelocitySense(clock=lambda: 200.0)
    res = hook.emit_thrash_signal(repo, task_kind="coding", bus=bus, sense_instance=sense, now=200.0, force=True)

    assert res["emitted"] is True
    assert res["high_churn"] is True
    assert res["hot_files"][0]["path"] == "app.py"
    assert len(bus.events) == 1
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "status", "--porcelain") == status_before


def test_telemetry_engine_wires_bus_via_configure_hook(tmp_path: Path) -> None:
    bus = _SpyBus()
    engine = router_intel.RoutingTelemetryEngine(":memory:", bus=bus)
    try:
        sense = GitVelocitySense(clock=lambda: 300.0)
        snap = {
            "ok": True,
            "is_git_repo": True,
            "workspace": str(tmp_path / "wired_repo"),
            "dirty_files": ["core/router_intel.py"],
            "file_churn": {"core/router_intel.py": 120},
            "total_churn": 120,
            "commit_touch_counts": {"core/router_intel.py": 3},
            "revert_commit_count": 0,
            "revert_subjects": [],
            "skipped_secret_files": 0,
            "signature": "wired1",
        }
        res = hook.emit_thrash_signal(
            tmp_path / "wired_repo",
            task_kind="coding",
            sense_instance=sense,
            snapshot=snap,
            now=300.0,
        )
        assert res["emitted"] is True
        assert len(bus.events) == 1
        assert bus.events[0].topic == hook.EVENT_TOPIC
    finally:
        engine.close()
