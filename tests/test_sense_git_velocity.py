"""Behavioral tests for Git Edit-Thrash & Test-Failure Velocity Sense."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.loader import PluginContext
from core.state import CompanionState
from plugins.rules.debug_spiral import DebugSpiralRule
from plugins.senses import git_velocity_sense
from plugins.senses.git_velocity_sense import (
    GitVelocitySense,
    assess_workspace_velocity,
    collect_git_snapshot,
    is_blocked_secret_path,
)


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
    (repo / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py", "helper.py")
    _git(repo, "commit", "-m", "initial commit")


def _make_ctx(bus: EventBus, *, config: dict[str, Any], state: CompanionState) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config,
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.git_velocity"),
        state=state,
    )


def test_is_blocked_secret_path_blocks_env_and_credentials() -> None:
    assert is_blocked_secret_path(".env") is True
    assert is_blocked_secret_path("config/.env.local") is True
    assert is_blocked_secret_path(".env.production/vars") is True
    assert is_blocked_secret_path("credentials.json") is True
    assert is_blocked_secret_path("secrets/server.pem") is True
    assert is_blocked_secret_path("keys/id_ed25519") is True
    assert is_blocked_secret_path("plugins/rules/debug_spiral.py") is False
    assert is_blocked_secret_path("src/environment.py") is False


def test_hot_file_churn_and_revisit_streak_are_read_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo_churn"
    _init_repo(repo)

    lines = "\n".join(f"x_{i} = {i}" for i in range(45)) + "\n"
    (repo / "app.py").write_text(lines, encoding="utf-8")

    head_before = _git(repo, "rev-parse", "HEAD")
    status_before = _git(repo, "status", "--porcelain")

    now = [100.0]
    sense = GitVelocitySense(clock=lambda: now[0])

    first = assess_workspace_velocity(repo, sense_instance=sense, now=now[0])
    assert first["ok"] is True
    assert first["read_only"] is True
    assert first["mutating"] is False
    assert first["edit_churn"] >= 40
    assert first["hot_files"][0]["path"] == "app.py"

    # Revisit the same hot file with growing churn across multiple snapshots
    now[0] += 10.0
    (repo / "app.py").write_text(lines + "\n".join(f"y_{i} = {i}" for i in range(25)) + "\n", encoding="utf-8")
    second = assess_workspace_velocity(repo, sense_instance=sense, now=now[0])

    now[0] += 10.0
    third = assess_workspace_velocity(repo, sense_instance=sense, now=now[0])

    assert third["max_revisit_streak"] >= 3
    assert third["edit_churn"] > first["edit_churn"]
    assert third["thrash_score"] > first["thrash_score"]
    assert second["thrash_score"] >= first["thrash_score"]

    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "status", "--porcelain") == status_before


def test_detects_revert_commits_and_state_oscillation(tmp_path: Path) -> None:
    repo = tmp_path / "repo_revert"
    _init_repo(repo)

    # Commit-subject revert loop
    (repo / "app.py").write_text("def compute(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "try multiply")
    _git(repo, "revert", "--no-edit", "HEAD")

    snap = collect_git_snapshot(repo)
    assert snap["ok"] is True
    assert snap["revert_commit_count"] >= 1

    # Working-tree A -> B -> A oscillation
    sense = GitVelocitySense()
    snap_a = {
        "ok": True, "is_git_repo": True, "workspace": str(repo),
        "dirty_files": ["app.py"], "file_churn": {"app.py": 8}, "total_churn": 8,
        "commit_touch_counts": {}, "revert_commit_count": 0, "revert_subjects": [],
        "skipped_secret_files": 0, "signature": "sig_state_a", "read_only": True, "mutating": False,
    }
    snap_b = {
        "ok": True, "is_git_repo": True, "workspace": str(repo),
        "dirty_files": ["app.py"], "file_churn": {"app.py": 16}, "total_churn": 16,
        "commit_touch_counts": {}, "revert_commit_count": 0, "revert_subjects": [],
        "skipped_secret_files": 0, "signature": "sig_state_b", "read_only": True, "mutating": False,
    }
    assess_workspace_velocity(repo, sense_instance=sense, now=10.0, snapshot=snap_a)
    assess_workspace_velocity(repo, sense_instance=sense, now=20.0, snapshot=snap_b)
    osc = assess_workspace_velocity(repo, sense_instance=sense, now=30.0, snapshot=snap_a)

    assert osc["revert_indicators"] >= 1
    assert any(r.startswith("revert_loop:") for r in osc["reasons"])


def test_failure_streak_amplifies_thrash_score(tmp_path: Path) -> None:
    repo = tmp_path / "repo_fail"
    _init_repo(repo)
    (repo / "app.py").write_text("def compute(x: int) -> int:\n    return x - 1\n", encoding="utf-8")

    sense = GitVelocitySense()
    calm = assess_workspace_velocity(repo, sense_instance=sense, now=100.0)
    assert calm["failure_streak"] == 0
    assert calm["thrashing"] is False

    for idx in range(4):
        sense.record_failure(repo, source="test.run.failed", signature=f"AssertionError#{idx}", file_path="app.py", now=105.0 + idx)

    hot = assess_workspace_velocity(repo, sense_instance=sense, now=115.0)
    assert hot["failure_streak"] == 4
    assert hot["thrash_score"] > calm["thrash_score"]
    assert hot["thrashing"] is True
    assert hot["severity"] in ("elevated", "high")
    assert any(r.startswith("failure_streak:") for r in hot["reasons"])


def test_never_reads_or_leaks_secret_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo_secrets"
    _init_repo(repo)

    secret_token = "sk-live-SUPERSECRET12345"
    (repo / ".env").write_text(f"OPENAI_API_KEY={secret_token}\n", encoding="utf-8")
    (repo / ".env.local").write_text(f"DB_PASS={secret_token}\n", encoding="utf-8")
    (repo / "credentials.json").write_text(json.dumps({"token": secret_token}), encoding="utf-8")
    (repo / "server.pem").write_text(f"-----BEGIN PRIVATE KEY-----\n{secret_token}\n", encoding="utf-8")
    (repo / "app.py").write_text("def compute(x: int) -> int:\n    return x + 42\n", encoding="utf-8")

    snap = collect_git_snapshot(repo)
    assert snap["ok"] is True
    assert snap["skipped_secret_files"] >= 4
    assert snap["dirty_files"] == ["app.py"]

    res = assess_workspace_velocity(repo, sense_instance=GitVelocitySense(), now=100.0)
    dumped = json.dumps({"snap": snap, "res": res})
    assert secret_token not in dumped
    assert ".env" not in dumped
    assert "credentials.json" not in dumped
    assert "server.pem" not in dumped


def test_graceful_degradation_on_non_git_and_missing_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain_dir = tmp_path / "not_a_repo"
    plain_dir.mkdir()
    missing_dir = tmp_path / "does_not_exist"
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(plain_dir.parent))

    for path in (plain_dir, missing_dir):
        res = assess_workspace_velocity(path, sense_instance=GitVelocitySense(), now=100.0)
        assert res["ok"] is False
        assert res["thrashing"] is False
        assert res["thrash_score"] == 0.0
        assert res["read_only"] is True
        assert res["mutating"] is False


@pytest.mark.asyncio
async def test_debug_spiral_rule_triggers_early_on_git_thrashing(tmp_path: Path) -> None:
    repo = tmp_path / "repo_rule"
    _init_repo(repo)
    (repo / "app.py").write_text(
        "\n".join(f"line_{i} = {i}" for i in range(60)) + "\n",
        encoding="utf-8",
    )

    now = [200.0]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)

    spiral_events: list[Event] = []
    bus.subscribe("sense.work.debug_spiral", lambda ev: spiral_events.append(ev))

    sense = GitVelocitySense(clock=lambda: now[0])
    rule = DebugSpiralRule(
        clock=lambda: now[0],
        workspace_path=repo,
        velocity_sense=sense,
    )
    await rule.start(
        _make_ctx(
            bus,
            config={
                "window_s": 120.0,
                "min_alternations": 14,
                "cooldown_s": 600.0,
                "diagnostic_capture_enabled": False,
                "git_velocity_threshold": 0.45,
            },
            state=state,
        )
    )
    bus.subscribe("sense.window.changed", rule.on_event)
    bus.subscribe("sense.dev_log.traceback", rule.on_event)
    bus.subscribe("test.run.failed", rule.on_event)

    try:
        # Build failure streak + revisits with zero window alternations
        for idx in range(3):
            now[0] += 2.0
            await bus.publish(
                Event(
                    topic="sense.dev_log.traceback",
                    payload={"exception_type": "AssertionError", "top_frame": "app.py:12"},
                )
            )
            await bus.drain()

        assert len(spiral_events) >= 1
        ev_payload = spiral_events[0].payload
        assert ev_payload["trigger_reason"] == "git_velocity_thrash"
        assert ev_payload["alternations"] < 14
        assert ev_payload["git_velocity"]["thrashing"] is True
        assert state.has_fact("copilot.git_velocity")
        assert any(a.get("id") == "inspect_hot_files" for a in ev_payload["actions"])

        # Cooldown suppresses duplicate spiral emission
        count_after = len(spiral_events)
        now[0] += 2.0
        await bus.publish(
            Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "app.py"})
        )
        await bus.drain()
        assert len(spiral_events) == count_after
    finally:
        await rule.stop()
        state.detach()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_debug_spiral_rule_auto_constructs_and_injects_velocity_sense(tmp_path: Path) -> None:
    repo = tmp_path / "repo_autowire"
    _init_repo(repo)
    (repo / "app.py").write_text("\n".join(f"v_{i} = {i}" for i in range(60)) + "\n", encoding="utf-8")

    now = [300.0]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)

    thrash_events: list[Event] = []
    spiral_events: list[Event] = []
    bus.subscribe("sense.git.velocity_thrash", lambda ev: thrash_events.append(ev))
    bus.subscribe("sense.work.debug_spiral", lambda ev: spiral_events.append(ev))

    # 1. Auto-construction from config (no velocity_sense or workspace_path ctor args)
    rule = DebugSpiralRule(clock=lambda: now[0])
    await rule.start(
        _make_ctx(
            bus,
            config={
                "workspace_path": str(repo),
                "cooldown_s": 600.0,
                "diagnostic_capture_enabled": False,
                "git_velocity_threshold": 0.45,
            },
            state=state,
        )
    )
    assert isinstance(rule._velocity_sense, GitVelocitySense)
    bus.subscribe("sense.dev_log.traceback", rule.on_event)

    try:
        for _ in range(3):
            now[0] += 2.0
            await bus.publish(
                Event(
                    topic="sense.dev_log.traceback",
                    payload={"exception_type": "ValueError", "top_frame": "app.py:4"},
                )
            )
            await bus.drain()

        assert len(thrash_events) >= 1
        assert len(spiral_events) >= 1
        assert state.has_fact("copilot.git_velocity")
    finally:
        await rule.stop()
        assert rule._velocity_sense is None

    # 2. Dependency injection via PluginContext.loaded_plugins
    preloaded = GitVelocitySense(clock=lambda: now[0])
    ctx = _make_ctx(bus, config={"workspace_path": str(repo)}, state=state)
    ctx.loaded_plugins["sense.git_velocity"] = preloaded
    injected_rule = DebugSpiralRule(clock=lambda: now[0])
    await injected_rule.start(ctx)
    try:
        assert injected_rule._velocity_sense is preloaded
    finally:
        await injected_rule.stop()
        assert injected_rule._velocity_sense is preloaded
        state.detach()
        await bus.shutdown()
