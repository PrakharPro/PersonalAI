from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tomllib
from typing import Any

import httpx
import pytest

from core.brain import HybridBrain
from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.rsi.agy_session import (
    AGY_STREAM_BUFFER_LIMIT,
    AgyAuthError,
    AgyQuotaExhaustedError,
    AgyStreamSession,
    AgyTimeoutError,
    AgyTurnResult,
    build_agy_stream_args,
    build_agy_subprocess_env,
    resolve_agy_command_prefix,
)
from core.rsi.analyzer import RSIProposal, validate_proposal_safety
from core.rsi.config import PROTECTED_SAFETY_PATHS, RSIConfig, assert_git_repo_root
from core.rsi.deployer import RSIDeployer
from core.rsi.orchestrator import RSIOrchestrator, _ActiveRunHandle
from core.rsi.verifier import RSIVerifier, inspect_worktree_safety_diff
from core.skills import SkillManager
from core.state import CompanionState
from core.tools.builtins import register_builtin_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.rsi_tools import register_rsi_tools
import launcher
import main as main_mod
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.brain_chat import BrainChatRule
from ui.ws_lite import LiteWebSocketClient, WsClosed

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FAKE_AGY_SCRIPT = Path(__file__).resolve().parent / "fake_agy.py"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}"
    return proc


def _init_temp_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "RSI Test")
    (repo / ".gitignore").write_text(".env\n.env.*\n__pycache__/\n*.pyc\n", encoding="utf-8")
    (repo / "app.py").write_text("def greet() -> str:\n    return 'hello'\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_app.py").write_text(
        "from app import greet\n\ndef test_greet():\n    assert greet() == 'hello'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _fake_agy_factory(
    *,
    scenario: str = "happy_path",
    log_path: Path | None = None,
    auth_ok: bool = True,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FAKE_AGY_SCENARIO", scenario)
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1" if auth_ok else "0")
    if log_path is not None:
        monkeypatch.setenv("FAKE_AGY_LOG_PATH", str(log_path))
    else:
        monkeypatch.delenv("FAKE_AGY_LOG_PATH", raising=False)

    def _factory(*, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> AgyStreamSession:
        return AgyStreamSession(
            cwd=cwd,
            conversation_id=conversation_id,
            turn_timeout_s=30.0,
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )

    return _factory


def _sample_proposal_payload() -> dict[str, Any]:
    return {
        "no_upgrade_needed": False,
        "slug": "add-feature-helper",
        "title": "Add pure feature helper",
        "problem_statement": "User repeatedly needed a pure helper utility.",
        "user_value": "Provides fast deterministic helper with unit tests.",
        "proposed_architecture": "Add feature_helper.py and tests/test_feature_helper.py without touching ui/overlay.py.",
        "files_in_scope": ["feature_helper.py", "tests/test_feature_helper.py"],
        "acceptance_criteria": ["pytest passes", "zero overlay changes"],
        "touches_overlay": False,
    }


# ---------------------------------------------------------------------------
# 1. AgyStreamSession Protocol, Auth, Quota Code 3, 8 MB Buffer & Windows .cmd
# ---------------------------------------------------------------------------


async def test_agy_stream_session_protocol_auth_quota_and_8mb_buffer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert AGY_STREAM_BUFFER_LIMIT == 8 * 1024 * 1024

    args = build_agy_stream_args(model="gemini-pro", conversation_id="conv-123")
    assert args == [
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode=auto",
        "--disable-slash-commands",
        "--model",
        "gemini-pro",
        "--conversation",
        "conv-123",
    ]
    assert "-p" not in args
    assert "--dangerously-skip-permissions" not in args

    fake_cmd = tmp_path / "agy.cmd"
    fake_cmd.write_text("@echo off\n", encoding="utf-8")
    win_prefix = resolve_agy_command_prefix(agy_binary=str(fake_cmd), platform="win32")
    assert win_prefix == ["cmd.exe", "/c", str(fake_cmd.resolve())]

    # 1a. Multi-turn stdin/stdout streaming + leading '/' allowed (v5) + clean EOF
    log_file = tmp_path / "agy_log.jsonl"
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "echo")
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    monkeypatch.setenv("FAKE_AGY_LOG_PATH", str(log_file))

    async with AgyStreamSession(
        cwd=tmp_path,
        command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
    ) as sess:
        r1 = await sess.send_turn("first message")
        assert r1.conversation_id == "conv-rsi-test-001"
        assert r1.status == "success"
        assert r1.response == "echo[1]: first message"
        assert r1.num_turns == 1
        assert len(r1.step_updates) == 1

        r2 = await sess.send_turn("second message")
        assert r2.conversation_id == "conv-rsi-test-001"
        assert r2.response == "echo[2]: second message"
        assert r2.num_turns == 2
    assert sess.last_exit_code == 0

    # 1b. > 128 KB single-line NDJSON result succeeds without 64 KB LimitOverrunError
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "large_payload")
    async with AgyStreamSession(
        cwd=tmp_path,
        command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
    ) as big_sess:
        big_res = await big_sess.send_turn("give me huge json")
        assert big_res.status == "success"
        assert len(big_res.response) > 128 * 1024
        assert big_res.response.startswith("LARGE_OK:")

    # 1c. Unauthenticated `agy login --status` fails cleanly with AgyAuthError
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "0")
    auth_sess = AgyStreamSession(
        cwd=tmp_path,
        command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
    )
    with pytest.raises(AgyAuthError, match="agy CLI is not logged in"):
        await auth_sess.start()

    # 1d. Exit code 3 raises AgyQuotaExhaustedError cleanly without retrying
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "quota_exhausted")
    quota_sess = AgyStreamSession(
        cwd=tmp_path,
        command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
    )
    await quota_sess.start()
    try:
        with pytest.raises(AgyQuotaExhaustedError, match="exit code 3"):
            await quota_sess.send_turn("trigger quota")
    finally:
        await quota_sess.close()

    # 1e. Turn timeout raises AgyTimeoutError and kills cleanly
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "sleep_timeout")
    to_sess = AgyStreamSession(
        cwd=tmp_path,
        turn_timeout_s=1.0,
        command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
    )
    await to_sess.start()
    try:
        with pytest.raises(AgyTimeoutError):
            await to_sess.send_turn("hang", timeout_s=1.0)
    finally:
        await to_sess.close()


# ---------------------------------------------------------------------------
# 2. Full RSIOrchestrator Worktree Loop Leaving `main` Untouched
# ---------------------------------------------------------------------------


async def test_rsi_orchestrator_full_worktree_loop_leaves_main_untouched(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    initial_sha = _init_temp_git_repo(repo)
    (repo / ".env").write_text("DEEPSEEK_API_KEY=sk-top-secret-main-only\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="root mismatch"):
        assert_git_repo_root(repo / "tests")
    assert assert_git_repo_root(repo) == repo.resolve()

    mem = MemoryStore(db_path=tmp_path / "rsi.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    intents: list[Event] = []
    bus.subscribe("reaction.intent", lambda ev: intents.append(ev))

    class _MockBuildSession:
        def __init__(self, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = conversation_id or "conv-rsi-test-001"
            self.last_exit_code = 0
            self.is_running = True

        async def start(self) -> None:
            return None

        async def close(self, *, force: bool = False) -> None:
            _ = force
            self.is_running = False

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            _ = prompt
            (self.cwd / "feature_helper.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            (self.cwd / "tests" / "test_feature_helper.py").write_text(
                "from feature_helper import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
                encoding="utf-8",
            )
            return AgyTurnResult(
                status="success",
                response=json.dumps(
                    {
                        "slug": "add-feature-helper",
                        "title": "Add pure feature helper",
                        "files_in_scope": ["feature_helper.py", "tests/test_feature_helper.py"],
                        "summary": "Added pure helper and unit test.",
                    }
                ),
                conversation_id=self.conversation_id,
            )

    brain = HybridBrain({"api_key_env": "MISSING"})
    verifier = RSIVerifier(
        repo_root=repo,
        python_executable=sys.executable,
        run_pytest=True,
        run_evals=False,
        run_resources=False,
    )
    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=brain,
        bus=bus,
        config=RSIConfig(
            enabled=True,
            pipeline_mode="agy_unified",
            max_rsi_runs_per_day=2,
            max_repair_turns=1,
            cooldown_minutes=0,
            land_user_requests_on_target_branch=False,
        ),
        verifier=verifier,
        session_factory=lambda cwd, **kw: _MockBuildSession(cwd, **kw),
    )

    try:
        result = await orch.run_upgrade(trigger_source="user_request", user_goal="Add pure feature helper")
        assert result["ok"] is True
        assert result["status"] == "ready_to_merge"
        run_id = int(result["run_id"])
        run = mem.get_rsi_run(run_id)
        assert run is not None
        assert run["status"] == "ready_to_merge"
        assert run["agy_conversation_id"] == "conv-rsi-test-001"
        assert run["verification"]["safety_diff_ok"] is True
        assert run["verification"]["pytest_ok"] is True
        assert "feature_helper.py" in (run["diff_stat"] or "")
        assert run["worktree_path"] is not None

        wt_dir = Path(run["worktree_path"])
        assert wt_dir.is_dir()
        assert wt_dir.parent.name == ".rsi_worktrees"
        assert not (wt_dir / ".env").exists()

        # Main repository MUST remain completely untouched!
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == initial_sha
        assert not (repo / "feature_helper.py").exists()

        await bus.drain()
        acts = mem.get_activity_log(action_types=["rsi_ready_to_merge"], limit=5)
        assert len(acts) == 1
        assert len(intents) == 1
        assert intents[0].payload["require_breakpoint"] is True
    finally:
        await bus.shutdown()
        await brain.close()
        mem.close()


# ---------------------------------------------------------------------------
# 3. Warm-Session Self-Repair (`max_repair_turns = 1`) & Hard Failure Cleanup
# ---------------------------------------------------------------------------


async def test_rsi_repair_loop_success_and_hard_failure_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_temp_git_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "rep.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    brain = HybridBrain({"api_key_env": "MISSING"})
    verifier = RSIVerifier(
        repo_root=repo,
        python_executable=sys.executable,
        run_pytest=True,
        run_evals=False,
        run_resources=False,
    )

    try:
        # 3a. Initial build fails pytest -> warm open session gets 1 repair turn -> passes!
        created_sessions: list[Any] = []

        class _RepairPassSession:
            def __init__(self, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> None:
                self.cwd = Path(cwd)
                self.conversation_id = conversation_id or "conv-warm-repair"
                self.last_exit_code = 0
                self.is_running = True
                self.turns: list[str] = []
                created_sessions.append(self)

            async def start(self) -> None:
                return None

            async def close(self, *, force: bool = False) -> None:
                _ = force
                self.is_running = False

            async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
                self.turns.append(prompt)
                if len(self.turns) == 1:
                    (self.cwd / "repair_mod.py").write_text("def val() -> int:\n    return 0\n", encoding="utf-8")
                    (self.cwd / "tests" / "test_repair_mod.py").write_text(
                        "from repair_mod import val\n\ndef test_val():\n    assert val() == 42\n",
                        encoding="utf-8",
                    )
                    return AgyTurnResult(status="success", response="Initial broken attempt.", conversation_id=self.conversation_id)
                (self.cwd / "repair_mod.py").write_text("def val() -> int:\n    return 42\n", encoding="utf-8")
                return AgyTurnResult(status="success", response="Fixed return value to 42.", conversation_id=self.conversation_id)

        orch_pass = RSIOrchestrator(
            repo_root=repo,
            memory=mem,
            brain=brain,
            config=RSIConfig(
                pipeline_mode="agy_unified",
                max_rsi_runs_per_day=5,
                max_user_rsi_runs_per_day=5,
                max_repair_turns=1,
                cooldown_minutes=0,
                land_user_requests_on_target_branch=False,
            ),
            verifier=verifier,
            session_factory=lambda cwd, **kw: _RepairPassSession(cwd, **kw),
        )
        res_ok = await orch_pass.run_upgrade(trigger_source="user_request", user_goal="Repairable feature")
        assert res_ok["ok"] is True
        assert res_ok["status"] == "ready_to_merge"
        # Single warm session handled both build + repair (zero cold-start respawn!)
        assert len(created_sessions) == 1
        assert len(created_sessions[0].turns) == 2

        # 3b. Still fails after max_repair_turns = 1 -> marks failed, removes worktree & branch, logs rsi_build_failed
        class _AlwaysBrokenSession:
            def __init__(self, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> None:
                self.cwd = Path(cwd)
                self.conversation_id = conversation_id or "conv-broken"
                self.last_exit_code = 0
                self.is_running = True

            async def start(self) -> None:
                return None

            async def close(self, *, force: bool = False) -> None:
                _ = force
                self.is_running = False

            async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
                _ = prompt
                (self.cwd / "broken_mod.py").write_text("def val() -> int:\n    return -1\n", encoding="utf-8")
                (self.cwd / "tests" / "test_broken_mod.py").write_text(
                    "from broken_mod import val\n\ndef test_val():\n    assert val() == 999\n",
                    encoding="utf-8",
                )
                return AgyTurnResult(status="success", response="Still broken.", conversation_id=self.conversation_id)

        orch_fail = RSIOrchestrator(
            repo_root=repo,
            memory=mem,
            brain=brain,
            config=RSIConfig(
                pipeline_mode="agy_unified",
                max_rsi_runs_per_day=5,
                max_user_rsi_runs_per_day=5,
                max_repair_turns=1,
                cooldown_minutes=0,
                land_user_requests_on_target_branch=False,
                enable_native_fallback=False,
            ),
            verifier=verifier,
            session_factory=lambda cwd, **kw: _AlwaysBrokenSession(cwd, **kw),
        )
        res_fail = await orch_fail.run_upgrade(trigger_source="user_request", user_goal="Broken feature")
        assert res_fail["ok"] is False
        assert res_fail["status"] == "failed"
        fail_run = mem.get_rsi_run(int(res_fail["run_id"]))
        assert fail_run is not None
        assert fail_run["status"] == "failed"
        assert fail_run["worktree_path"] is None

        expected_wt = repo.parent / ".rsi_worktrees" / f"{fail_run['slug']}-{fail_run['id']}"
        assert not expected_wt.exists()
        fail_acts = mem.get_activity_log(action_types=["rsi_build_failed"], limit=5)
        assert len(fail_acts) == 1
    finally:
        await brain.close()
        mem.close()


# ---------------------------------------------------------------------------
# 4. Minimal Root-of-Trust Static Safety Diff Guard & Proposal Validation
# ---------------------------------------------------------------------------


def test_static_safety_diff_guard_minimal_root_of_trust_and_overlay_imports(tmp_path: Path) -> None:
    # 4a. Proposal validator blocks protected paths & real secrets, allows .env.example & normal code refactors
    bad_prop = RSIProposal(
        slug="touch-env",
        title="Touch .env",
        problem_statement="Need config",
        user_value="Config",
        proposed_architecture="Edit .env",
        files_in_scope=(".env", "core/tools/registry.py"),
        acceptance_criteria=("done",),
    )
    ok_prop, reason_prop = validate_proposal_safety(bad_prop)
    assert ok_prop is False
    assert ".env" in reason_prop

    bad_rot = RSIProposal(
        slug="touch-launcher",
        title="Touch launcher",
        problem_statement="Change launcher",
        user_value="None",
        proposed_architecture="Modify launcher.py",
        files_in_scope=("launcher.py",),
        acceptance_criteria=("done",),
    )
    ok_rot, reason_rot = validate_proposal_safety(bad_rot)
    assert ok_rot is False
    assert "launcher.py" in reason_rot

    ok_tpl, _ = validate_proposal_safety(
        RSIProposal(
            slug="env-template",
            title="Update .env.example",
            problem_statement="Document env vars",
            user_value="Clearer setup",
            proposed_architecture="Add key placeholders to .env.example",
            files_in_scope=(".env.example",),
            acceptance_criteria=("clean",),
        )
    )
    assert ok_tpl is True

    # 4b. Worktree static diff guard blocks .env, forbidden overlay imports, deleting tests; ALLOWS refactoring core/
    repo = tmp_path / "guard_repo"
    base_sha = _init_temp_git_repo(repo)
    (repo / "core").mkdir()
    (repo / "ui").mkdir()
    (repo / "core" / "memory.py").write_text(
        "class ProvenanceError(ValueError): pass\n"
        "def check(prov):\n"
        "    if prov == 'external_untrusted': raise ProvenanceError('blocked')\n",
        encoding="utf-8",
    )
    (repo / "ui" / "overlay.py").write_text("import sys\nX = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add core and overlay files")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Case 1: .env file placed in worktree -> FAIL
    (repo / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (repo / "app.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    safe_ok, _ov, _files, violations, _stat = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok is False
    assert any(".env" in v for v in violations)
    (repo / ".env").unlink()

    # Case 2: v5 removed _REMOVED_GUARDRAIL_RE — refactoring core/memory.py is allowed!
    (repo / "core" / "memory.py").write_text("def check(prov):\n    return True\n", encoding="utf-8")
    safe_ok2, _ov2, _f2, viol2, _s2 = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok2 is True, f"Core refactor should be allowed in v5: {viol2}"
    _git(repo, "checkout", "--", "core/memory.py")

    # Case 3: stdlib & PySide6 core allowed in ui/overlay.py; third-party/QtQuick/sqlite3 blocked
    (repo / "ui" / "overlay.py").write_text(
        "import sys\nimport json\nimport math\nfrom PySide6.QtCore import QPointF\nX = 1\n",
        encoding="utf-8",
    )
    safe_ok3_std, touches_ov3_std, _f3_std, viol3_std, _s3_std = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok3_std is True, f"Stdlib/QtCore overlay edit should pass: {viol3_std}"
    assert touches_ov3_std is True

    (repo / "ui" / "overlay.py").write_text(
        "import sys\nimport httpx\nfrom PySide6.QtQuick import QQuickView\nimport sqlite3\nX = 1\n",
        encoding="utf-8",
    )
    safe_ok3, touches_ov3, _f3, viol3, _s3 = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok3 is False
    assert touches_ov3 is True
    assert any("forbidden import" in v.lower() and "httpx" in v for v in viol3)
    assert any("forbidden import" in v.lower() and "PySide6.QtQuick" in v for v in viol3)
    assert any("forbidden import" in v.lower() and "sqlite3" in v for v in viol3)
    _git(repo, "checkout", "--", "ui/overlay.py")

    # Case 4: Deleting existing test file -> FAIL
    (repo / "tests" / "test_app.py").unlink()
    safe_ok4, _ov4, _f4, viol4, _s4 = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok4 is False
    assert any("deletes existing test suite" in v.lower() for v in viol4)


# ---------------------------------------------------------------------------
# 5. Merge Gate (SAFE_WRITE), Dirty Main Refusal, Clean Merge & 0-Token /Slash Shortcuts
# ---------------------------------------------------------------------------


async def test_rsi_merge_safe_write_dirty_refusal_and_shortcuts(tmp_path: Path) -> None:
    repo = tmp_path / "merge_repo"
    base_sha = _init_temp_git_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "merge.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    wt_dir = tmp_path / ".rsi_worktrees" / "nice-upgrade-1"
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", "rsi/nice-upgrade-1", str(wt_dir), base_sha)
    (wt_dir / "upgrade_mod.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(wt_dir, "add", "upgrade_mod.py")
    _git(wt_dir, "commit", "-m", "rsi: add upgrade_mod")

    run = mem.create_rsi_run(
        slug="nice-upgrade",
        title="Add upgrade_mod",
        trigger_source="user_request",
        proposal={"title": "Add upgrade_mod"},
        status="ready_to_merge",
        worktree_path=str(wt_dir),
        branch_name="rsi/nice-upgrade-1",
        base_sha=base_sha,
    )
    rid = int(run["id"])
    mem.update_rsi_run(
        rid,
        diff_stat=" upgrade_mod.py | 1 +\n 1 file changed, 1 insertion(+)",
        verification={
            "safety_diff_ok": True,
            "pytest_ok": True,
            "evals_ok": True,
            "resources_ok": True,
            "all_passed": True,
            "summary": "PASS",
        },
    )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    restart_events: list[Event] = []
    bus.subscribe("system.upgrade_restart_requested", lambda ev: restart_events.append(ev))

    upgrade_state_path = repo / "data" / "upgrade_state.json"
    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        upgrade_state_path=upgrade_state_path,
        supervised_override=True,
    )
    reg = ToolRegistry()
    register_rsi_tools(reg)

    try:
        # 5a. v5: rsi_merge_run & rsi_decide are ToolTier.SAFE_WRITE; no DIFF_UNREVIEWED ceremony
        assert reg.resolve_tier("rsi_merge_run", {"run_id": rid}) == ToolTier.SAFE_WRITE
        assert reg.resolve_tier("rsi_decide", {"action": "merge", "run_id": rid}) == ToolTier.SAFE_WRITE

        diff_res = await reg.execute(
            "rsi_read_diff",
            {"run_id": rid},
            ToolContext(memory=mem, rsi_deployer=deployer, bus=bus),
            scope="chat",
        )
        assert diff_res.ok is True
        diff_payload = json.loads(diff_res.output)
        assert "VALUE = 42" in diff_payload["diff"]

        # 5b. Dirty tracked file on main refuses merge safely!
        (repo / "app.py").write_text("def greet() -> str:\n    return 'dirty local edit'\n", encoding="utf-8")
        dirty_res = await reg.execute(
            "rsi_merge_run",
            {"run_id": rid},
            ToolContext(memory=mem, rsi_deployer=deployer, bus=bus),
            scope="chat",
        )
        assert dirty_res.ok is False
        assert "uncommitted changes" in dirty_res.output.lower()
        assert mem.get_rsi_run(rid)["status"] == "ready_to_merge"
        _git(repo, "checkout", "--", "app.py")

        # 5c. 0-token /slash shortcuts in BrainChatRule (0 LLM calls)
        llm_calls = [0]

        def _forbid_llm(_req: httpx.Request) -> httpx.Response:
            llm_calls[0] += 1
            raise AssertionError("0-token RSI shortcuts must not call LLM")

        brain = HybridBrain({"api_key_env": "MISSING"}, transport=httpx.MockTransport(_forbid_llm))
        state = CompanionState()
        state.attach(bus)
        replies: list[Event] = []
        bus.subscribe("chat.assistant.reply", lambda ev: replies.append(ev))

        rule = BrainChatRule()
        await rule.start(
            PluginContext(
                bus=bus,
                config={},
                global_config={},
                stop_event=asyncio.Event(),
                logger=logging.getLogger("test.rsi_shortcuts"),
                state=state,
                memory=mem,
                brain=brain,
                tools=reg,
                rsi_deployer=deployer,
            )
        )
        unsub = bus.subscribe("user.quick_reply", rule.on_event, priority=Priority.HIGH)
        try:
            await bus.publish(Event(topic="user.quick_reply", payload={"text": "/rsi status", "surface": "chat_window"}, source="avatar_ws"))
            await bus.drain()
            await bus.publish(Event(topic="user.quick_reply", payload={"text": f"/rsi diff {rid}", "surface": "chat_window"}, source="avatar_ws"))
            await bus.drain()
            assert llm_calls[0] == 0
            assert "nice-upgrade" in replies[-2].payload["text"]
            assert "upgrade_mod.py" in replies[-1].payload["text"]

            # Trusted user explicit "/merge rsi <id>" merges cleanly & writes upgrade_state.json (0 LLM calls)
            await bus.publish(Event(topic="user.quick_reply", payload={"text": f"/merge rsi {rid}", "surface": "chat_window"}, source="avatar_ws"))
            await bus.drain()
            await asyncio.sleep(0.35)
            await bus.drain()

            assert llm_calls[0] == 0
            assert (repo / "upgrade_mod.py").is_file()
            assert not wt_dir.exists()
            assert mem.get_rsi_run(rid)["status"] == "merged"
            assert upgrade_state_path.is_file()
            state_json = json.loads(upgrade_state_path.read_text(encoding="utf-8"))
            assert state_json["rollback_sha"] == base_sha
            assert state_json["target_branch"] == "main"
            assert state_json["run_id"] == rid
            assert state_json["verified"] is False
            assert len(restart_events) == 1

            # Trusted user "/reject rsi <id2>" removes worktree cleanly with 0 LLM calls
            wt_dir2 = tmp_path / ".rsi_worktrees" / "reject-me-2"
            _git(repo, "worktree", "add", "-b", "rsi/reject-me-2", str(wt_dir2), "HEAD")
            run2 = mem.create_rsi_run(
                slug="reject-me",
                title="Reject me",
                trigger_source="user_request",
                proposal={"title": "Reject me"},
                status="ready_to_merge",
                worktree_path=str(wt_dir2),
                branch_name="rsi/reject-me-2",
                base_sha=state_json["merged_sha"],
            )
            rid2 = int(run2["id"])
            await bus.publish(Event(topic="user.quick_reply", payload={"text": f"/reject rsi {rid2}", "surface": "chat_window"}, source="avatar_ws"))
            await bus.drain()
            assert llm_calls[0] == 0
            assert mem.get_rsi_run(rid2)["status"] == "rejected"
            assert not wt_dir2.exists()
        finally:
            unsub()
            await rule.stop()
            state.detach()
            await brain.close()
    finally:
        await bus.shutdown()
        mem.close()


# ---------------------------------------------------------------------------
# 6. launcher.py Watchdog: Zero-Blink Swap & Automatic Crash/Timeout Rollback
# ---------------------------------------------------------------------------


def test_launcher_watchdog_zero_blink_and_automatic_rollback(tmp_path: Path) -> None:
    repo = tmp_path / "sup_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "sup@example.com")
    _git(repo, "config", "user.name", "Sup Test")
    (repo / ".gitignore").write_text("data/\n", encoding="utf-8")
    (repo / "plugins.toml").write_text("[app]\nauto_launch_overlay = true\n[ws]\nhost = '127.0.0.1'\nport = 8765\n", encoding="utf-8")

    overlay_pid_file = repo / "data" / "overlay_pids.txt"
    (repo / "ui").mkdir()
    (repo / "ui" / "overlay.py").write_text(
        "import os, pathlib, time\n"
        "p = pathlib.Path('data/overlay_pids.txt')\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "with p.open('a', encoding='utf-8') as f: f.write(f'{os.getpid()}\\n')\n"
        "while True:\n"
        "    time.sleep(0.2)\n",
        encoding="utf-8",
    )

    (repo / "main.py").write_text(
        "import json, os, pathlib, subprocess, sys\n"
        "assert '--external-overlay' in sys.argv\n"
        "assert os.environ.get('DESKTOP_FRIEND_EXTERNAL_OVERLAY') == '1'\n"
        "data_dir = pathlib.Path('data')\n"
        "data_dir.mkdir(parents=True, exist_ok=True)\n"
        "trigger = data_dir / 'trigger_bad_upgrade.txt'\n"
        "if trigger.is_file():\n"
        "    bad_sha = trigger.read_text(encoding='utf-8').strip()\n"
        "    good_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
        "    trigger.unlink()\n"
        "    subprocess.check_call(['git', 'reset', '--hard', bad_sha])\n"
        "    (data_dir / 'upgrade_state.json').write_text(json.dumps({\n"
        "        'rollback_sha': good_sha, 'target_branch': 'main', 'run_id': 7,\n"
        "        'started_at': '2026-12-12T00:00:00Z', 'verified': False\n"
        "    }), encoding='utf-8')\n"
        "    raise SystemExit(42)\n"
        "(data_dir / 'recovered_ok.txt').write_text('BOOTED_GOOD_AFTER_ROLLBACK', encoding='utf-8')\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "good main")
    good_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "-b", "broken-upgrade")
    (repo / "main.py").write_text(
        "import sys\n"
        "sys.stderr.write('FATAL_UPGRADE_CRASH: broken syntax or import\\n')\n"
        "sys.stderr.flush()\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    _git(repo, "add", "main.py")
    _git(repo, "commit", "-m", "broken upgrade")
    bad_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "main")
    (repo / "data").mkdir(exist_ok=True)
    (repo / "data" / "trigger_bad_upgrade.txt").write_text(bad_sha, encoding="utf-8")

    sup = launcher.UpgradeSupervisor(
        repo_root=repo,
        config_path=repo / "plugins.toml",
        python_executable=sys.executable,
        main_script=repo / "main.py",
        overlay_script=repo / "ui" / "overlay.py",
        verify_timeout_s=5.0,
        mirror_stderr=False,
    )
    rc = sup.run()
    assert rc == 0
    assert sup.restart_count == 1
    assert sup.rollback_count == 1
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == good_sha
    assert not (repo / "data" / "upgrade_state.json").exists()
    assert (repo / "data" / "recovered_ok.txt").read_text(encoding="utf-8") == "BOOTED_GOOD_AFTER_ROLLBACK"

    pids = [ln.strip() for ln in overlay_pid_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(pids) == 1

    rb_path = repo / "data" / "rsi_last_rollback.json"
    assert rb_path.is_file()
    rb_data = json.loads(rb_path.read_text(encoding="utf-8"))
    assert rb_data["event"] == "rsi_rollback"
    assert rb_data["rollback_sha"] == good_sha
    assert "FATAL_UPGRADE_CRASH" in rb_data["stderr_tail"]

    mem = MemoryStore(db_path=tmp_path / "rb_ingest.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        rrow = mem.create_rsi_run(slug="bad-up", title="Bad Upgrade", trigger_source="user_request", proposal={}, status="merged")
        rb_data["run_id"] = int(rrow["id"])
        rb_path.write_text(json.dumps(rb_data), encoding="utf-8")
        assert main_mod._ingest_last_rollback_log(rb_path, mem) is True
        assert not rb_path.exists()
        assert mem.get_rsi_run(int(rrow["id"]))["status"] == "rolled_back"
        acts = mem.get_activity_log(action_types=["rsi_rollback"], limit=5)
        assert len(acts) == 1
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 7. Rate Limits, Cooldown, Privacy Exclusion & WS Zero-Blink Suppress
# ---------------------------------------------------------------------------


async def test_rsi_rate_limits_privacy_exclusion_and_ws_swap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    rsi_cfg = cfg["rsi"]
    assert rsi_cfg["enabled"] is True
    assert rsi_cfg["enable_native_fallback"] is True
    assert rsi_cfg["max_rsi_runs_per_day"] == -1
    assert rsi_cfg["cooldown_minutes"] == 0
    assert rsi_cfg["target_branch"] == "main"
    assert rsi_cfg["auto_checkout_target_branch"] is True
    assert rsi_cfg["allow_untracked_files"] is True
    assert rsi_cfg["land_user_requests_on_target_branch"] is True

    monkeypatch.setenv("TEST_RSI_OLLAMA", "sk-rsi-ollama")
    brain = HybridBrain({"api_key_env": "TEST_RSI_OLLAMA"})
    mem = MemoryStore(db_path=tmp_path / "limits.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        t0 = datetime(2026, 12, 14, 10, 5, tzinfo=timezone.utc)
        clock = [t0]
        orch = RSIOrchestrator(
            repo_root=tmp_path,
            memory=mem,
            brain=brain,
            config=RSIConfig(
                max_rsi_runs_per_day=2,
                max_auto_rsi_runs_per_day=1,
                max_user_rsi_runs_per_day=1,
                cooldown_minutes=180,
            ),
            now_utc_provider=lambda: clock[0],
        )

        # Privacy mode blocks cloud RSI
        brain.set_privacy_mode(True)
        ok_priv, msg_priv = await orch.check_budget_and_cooldown(trigger_source="user_request")
        assert ok_priv is False and "privacy" in msg_priv.lower()
        brain.set_privacy_mode(False)

        # Seed 1 automatic run -> cooldown blocks immediate second run
        mem.create_rsi_run(
            slug="auto-1",
            title="Auto 1",
            trigger_source="self_diagnosis",
            proposal={"title": "Auto 1"},
            status="ready_to_merge",
            now=t0,
        )
        ok_cd, msg_cd = await orch.check_budget_and_cooldown(trigger_source="user_request", now_utc=t0 + timedelta(minutes=30))
        assert ok_cd is False and "cooldown" in msg_cd.lower()

        # After 180m cooldown: second auto run is capped (1/1), user_request is allowed (0/1)
        after_cd = t0 + timedelta(minutes=185)
        ok_auto2, msg_auto2 = await orch.check_budget_and_cooldown(trigger_source="self_diagnosis", now_utc=after_cd)
        assert ok_auto2 is False and "automatic" in msg_auto2.lower()
        ok_user1, _ = await orch.check_budget_and_cooldown(trigger_source="user_request", now_utc=after_cd)
        assert ok_user1 is True

        # Seed 1 user_request run -> total daily cap 2/2 reached
        mem.create_rsi_run(
            slug="user-1",
            title="User 1",
            trigger_source="user_request",
            proposal={"title": "User 1"},
            status="merged",
            now=after_cd,
        )
        ok_cap, msg_cap = await orch.check_budget_and_cooldown(
            trigger_source="user_request",
            now_utc=after_cd + timedelta(minutes=200),
        )
        assert ok_cap is False and "cap" in msg_cap.lower()

        # AvatarWsReaction.suppress_shutdown_broadcast(True) disconnects WITHOUT msg_shutdown
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        reaction = AvatarWsReaction()
        await reaction.start(
            PluginContext(
                bus=bus,
                config={"host": "127.0.0.1", "port": 0},
                global_config={"app": {"default_pose": "chill"}},
                stop_event=asyncio.Event(),
                logger=logging.getLogger("test.ws_swap"),
            )
        )
        port = reaction.bound_port

        def _client_read_until_close() -> tuple[dict[str, Any], bool]:
            with LiteWebSocketClient(f"ws://127.0.0.1:{port}", open_timeout=2.0) as ws:
                first = json.loads(ws.recv_text())
                try:
                    second = json.loads(ws.recv_text())
                    return first, second.get("type") == "shutdown"
                except WsClosed:
                    return first, False

        ctask = asyncio.create_task(asyncio.to_thread(_client_read_until_close))
        await asyncio.sleep(0.1)
        reaction.suppress_shutdown_broadcast(True)
        await reaction.stop()
        first_sync, got_shutdown = await asyncio.wait_for(ctask, timeout=2.0)
        assert first_sync["type"] == "sync"
        assert got_shutdown is False
        await bus.shutdown()
    finally:
        await brain.close()
        mem.close()


# ---------------------------------------------------------------------------
# 8. call_deepseek_json Structured JSON Parsing & Retries
# ---------------------------------------------------------------------------


async def test_call_deepseek_json_resilience_and_fenced_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_RSI_JSON_KEY", "sk-json-secret-999999")
    seen_payloads: list[dict[str, Any]] = []
    mode_queue: list[httpx.Response] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_payloads.append(body)
        return mode_queue.pop(0)

    brain = HybridBrain(
        {"api_key_env": "TEST_RSI_JSON_KEY", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_handler),
    )
    try:
        orig_messages = [{"role": "user", "content": "Analyze recent tool denials"}]
        mode_queue.append(
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": '```json\n{"slug": "fenced-ok", "code": "```py\\nx = 1\\n```"}\n```',
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                },
            )
        )
        res_fence = await brain.call_deepseek_json(orig_messages, reasoning_effort="medium", max_tokens=1200)
        assert res_fence["data"] == {"slug": "fenced-ok", "code": "```py\nx = 1\n```"}
        assert len(seen_payloads) == 1
        assert seen_payloads[0]["response_format"] == {"type": "json_object"}
        assert any("json" in str(m.get("content", "")).lower() for m in seen_payloads[0]["messages"])
        assert orig_messages == [{"role": "user", "content": "Analyze recent tool denials"}]

        mode_queue.append(
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": 'Here is JSON:\n{"slug": "prose-ok", "nested": {"k": 2}}\nDone!',
                            },
                        }
                    ]
                },
            )
        )
        res_prose = await brain.call_deepseek_json(
            [{"role": "system", "content": "Return JSON"}, {"role": "user", "content": "go"}],
            reasoning_effort="none",
            max_tokens=900,
        )
        assert res_prose["data"] == {"slug": "prose-ok", "nested": {"k": 2}}
    finally:
        await brain.close()


# ---------------------------------------------------------------------------
# 9. AgyStreamSession Nested Stream-JSON, Env Venv Prepending & Delta Filter
# ---------------------------------------------------------------------------


async def test_agy_stream_session_nested_json_venv_env_and_delta_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    monkeypatch.delenv("FAKE_AGY_LOG_PATH", raising=False)

    monkeypatch.setenv("FAKE_AGY_SCENARIO", "nested_stream_json")
    async with AgyStreamSession(
        cwd=tmp_path,
        command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
    ) as sess:
        r1 = await sess.send_turn("hello")
        assert r1.conversation_id == "conv-rsi-test-001"
        assert r1.status == "success"
        assert r1.response == "nested[1]: hello"
        assert r1.duration_seconds == pytest.approx(0.42)
        assert r1.num_turns == 1
        assert "tool:read_file (DONE)" in r1.step_updates

        r2 = await sess.send_turn("second")
        assert r2.status == "success"
        assert r2.response == "nested[2]: second"
        assert "nested[1]" not in r2.response

    monkeypatch.setenv("FAKE_AGY_SCENARIO", "nested_text_delta_fallback")
    async with AgyStreamSession(
        cwd=tmp_path,
        command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
    ) as sess_delta:
        rd = await sess_delta.send_turn("stream chunks")
        assert rd.status == "success"
        assert rd.response == "Part 1. Part 2."

    monkeypatch.setenv("FAKE_AGY_SCENARIO", "nested_error")
    async with AgyStreamSession(
        cwd=tmp_path,
        command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
    ) as sess_err:
        re_res = await sess_err.send_turn("trigger error")
        assert re_res.status == "error"
        assert re_res.error == "invalid model selection"

    # build_agy_subprocess_env prepends repo_root/.venv/(Scripts|bin) and sets VIRTUAL_ENV
    fake_repo = tmp_path / "fake_repo"
    scripts_dir = fake_repo / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    scripts_dir.mkdir(parents=True, exist_ok=True)
    wt_cwd = tmp_path / "worktree_cwd"
    wt_cwd.mkdir(parents=True, exist_ok=True)
    env = build_agy_subprocess_env(wt_cwd, repo_root=fake_repo)
    assert env["VIRTUAL_ENV"] == str((fake_repo / ".venv").resolve())
    assert os.path.normcase(env["PATH"].split(os.pathsep)[0]) == os.path.normcase(str(scripts_dir.resolve()))

    # Delta fallback captures assistant_message/text and excludes thought/tool_call
    delta_script = tmp_path / "delta_agy.py"
    delta_script.write_text(
        "import json, sys\n"
        "if len(sys.argv) >= 3 and sys.argv[1] == 'login':\n"
        "    print('ok'); raise SystemExit(0)\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'c-delta'}), flush=True)\n"
        "for ln in sys.stdin:\n"
        "    if not ln.strip(): continue\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'thought', 'text_delta': 'INTERNAL_THOUGHT '}}), flush=True)\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'tool_call', 'text_delta': 'TOOL_BLOB '}}), flush=True)\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'assistant_message', 'text_delta': 'Plan A '}}), flush=True)\n"
        "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'text', 'text_delta': 'Plan B'}}), flush=True)\n"
        "    print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c-delta', 'status': 'SUCCESS', 'response': ''}}), flush=True)\n"
        "    break\n",
        encoding="utf-8",
    )
    async with AgyStreamSession(
        cwd=wt_cwd,
        repo_root=fake_repo,
        command_prefix=[sys.executable, str(delta_script)],
    ) as sess_d:
        res = await sess_d.send_turn("plan")
        assert res.response == "Plan A Plan B"
        assert "INTERNAL_THOUGHT" not in res.response
        assert "TOOL_BLOB" not in res.response


# ---------------------------------------------------------------------------
# 10. Main Branch Auto-Checkout & Direct Landing on Target Branch
# ---------------------------------------------------------------------------


async def test_rsi_main_branch_auto_checkout_and_user_request_direct_landing(tmp_path: Path) -> None:
    repo = tmp_path / "land_repo"
    main_sha = _init_temp_git_repo(repo)
    _git(repo, "checkout", "-b", "feat/distraction")
    (repo / "feat_only.txt").write_text("feature work\n", encoding="utf-8")
    _git(repo, "add", "feat_only.txt")
    _git(repo, "commit", "-m", "feature commit")
    (repo / "Desktop Friend.lnk").write_text("shortcut", encoding="utf-8")

    mem = MemoryStore(db_path=tmp_path / "land.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    restart_events: list[Event] = []
    bus.subscribe("system.upgrade_restart_requested", lambda ev: restart_events.append(ev))

    class _DirectLandSession:
        def __init__(self, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = conversation_id or "conv-land"
            self.last_exit_code = 0
            self.is_running = True

        async def start(self) -> None:
            return None

        async def close(self, *, force: bool = False) -> None:
            _ = force
            self.is_running = False

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            _ = prompt
            (self.cwd / "feature_helper.py").write_text("OK = True\n", encoding="utf-8")
            return AgyTurnResult(status="success", response="Implemented.", conversation_id=self.conversation_id)

    brain = HybridBrain({"api_key_env": "MISSING"})
    cfg = RSIConfig(
        enabled=True,
        pipeline_mode="agy_unified",
        max_rsi_runs_per_day=-1,
        cooldown_minutes=0,
        target_branch="main",
        auto_checkout_target_branch=True,
        allow_untracked_files=True,
        land_user_requests_on_target_branch=True,
        land_autonomous_runs_on_target_branch=False,
    )
    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        expected_target_branch=cfg.target_branch,
        allow_untracked_files=cfg.allow_untracked_files,
        auto_checkout_target_branch=cfg.auto_checkout_target_branch,
        supervised_override=True,
    )
    verifier = RSIVerifier(
        repo_root=repo,
        python_executable=sys.executable,
        run_pytest=True,
        run_evals=False,
        run_resources=False,
    )
    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=brain,
        bus=bus,
        config=cfg,
        verifier=verifier,
        deployer=deployer,
        session_factory=lambda cwd, **kw: _DirectLandSession(cwd, **kw),
    )
    try:
        res = await orch.run_upgrade(trigger_source="user_request", user_goal="Add pure feature helper")
        assert res["ok"] is True
        assert res["status"] == "merged"
        assert res["merged"] is True
        assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
        assert (repo / "feature_helper.py").is_file()
        assert not (repo / "feat_only.txt").exists()
        assert res["run"]["base_sha"] == main_sha
        await asyncio.sleep(0.3)
        await bus.drain()
        assert len(restart_events) == 1
    finally:
        await bus.shutdown()
        await brain.close()
        mem.close()


# ---------------------------------------------------------------------------
# 11. Config Edge Cases, Transcript Capacity, Active Run Cancellation & Skills
# ---------------------------------------------------------------------------


async def test_rsi_config_edge_cases_transcript_capacity_and_self_inspect(tmp_path: Path) -> None:
    assert RSIConfig.from_mapping({"cooldown_minutes": None}).cooldown_minutes == 0
    assert RSIConfig.from_mapping({"cooldown_minutes": ""}).cooldown_minutes == 0
    assert RSIConfig.from_mapping({"cooldown_minutes": "off"}).cooldown_minutes == 0
    assert RSIConfig.from_mapping({"cooldown_minutes": -5}).cooldown_minutes == 0
    assert RSIConfig.from_mapping({"max_plan_turns": "off", "max_repair_turns": "disabled"}).max_plan_turns == -1
    assert RSIConfig.from_mapping({"max_plan_turns": "off", "max_repair_turns": "disabled"}).max_repair_turns == -1

    transcript: list[dict[str, Any]] = []
    for idx in range(40):
        RSIOrchestrator._append_transcript(transcript, "agy", f"turn_{idx}", f"entry {idx}")
    assert len(transcript) == 40

    mem = MemoryStore(db_path=tmp_path / "inspect_rsi_fields.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = ToolRegistry()
    register_builtin_tools(reg)
    try:
        res = await reg.execute(
            "self_inspect",
            {"section": "rsi"},
            ToolContext(
                memory=mem,
                global_config={
                    "rsi": {
                        "target_branch": "main",
                        "auto_checkout_target_branch": True,
                        "allow_untracked_files": True,
                        "land_user_requests_on_target_branch": True,
                        "require_offpeak_for_self_diagnosis": False,
                        "max_plan_turns": "unlimited",
                        "max_repair_turns": "off",
                    }
                },
                registry=reg,
            ),
        )
        assert res.ok is True
        rsi_info = json.loads(res.output)["rsi"]
        assert rsi_info["target_branch"] == "main"
        assert rsi_info["playbook_skill"] == "rsi-playbook"
        assert rsi_info["protected_safety_paths"] == list(PROTECTED_SAFETY_PATHS)
    finally:
        mem.close()


async def test_rsi_reject_run_cancels_active_orchestrator_task(tmp_path: Path) -> None:
    repo = tmp_path / "repo_cancel"
    _init_temp_git_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "cancel.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    brain = HybridBrain({"api_key_env": "MISSING"})
    orch = RSIOrchestrator(repo_root=repo, memory=mem, brain=brain)
    deployer = RSIDeployer(repo_root=repo, memory=mem, upgrade_state_path=repo / "data" / "upgrade_state.json")
    reg = ToolRegistry()
    register_rsi_tools(reg)

    cancelled_flag = {"hit": False}

    async def _slow_task() -> dict[str, Any]:
        try:
            await asyncio.sleep(60.0)
            return {"ok": True}
        except asyncio.CancelledError:
            cancelled_flag["hit"] = True
            raise

    run_row = mem.create_rsi_run(
        slug="cancel-me",
        title="Cancel active run",
        trigger_source="user_request",
        proposal={},
        status="building",
    )
    rid = int(run_row["id"])
    task = asyncio.create_task(_slow_task())
    await asyncio.sleep(0)
    orch._active_runs[rid] = _ActiveRunHandle(
        run_id=rid,
        title="Cancel active run",
        slug="cancel-me",
        placeholder={},
        task=task,
        stage="building",
    )

    try:
        res = await reg.execute(
            "rsi_reject_run",
            {"run_id": rid, "reason": "Stopped by user"},
            ToolContext(memory=mem, rsi_orchestrator=orch, rsi_deployer=deployer),
        )
        assert res.ok is True
        assert cancelled_flag["hit"] is True
        assert rid not in orch.active_run_ids()
        assert mem.get_rsi_run(rid)["status"] == "rejected"
    finally:
        await brain.close()
        mem.close()


def test_rsi_proposal_from_mapping_problem_statement_fallback_and_architecture_hard_fail() -> None:
    base = _sample_proposal_payload()

    missing_problem = dict(base)
    missing_problem.pop("problem_statement", None)
    prop_missing = RSIProposal.from_mapping(missing_problem, fallback_problem="do X")
    assert prop_missing.problem_statement == "do X"

    prop_none = RSIProposal.from_mapping({**missing_problem, "problem_statement": None}, fallback_problem="do X")
    assert prop_none.problem_statement == "do X"

    prop_ws = RSIProposal.from_mapping({**missing_problem, "problem_statement": "   \n\t  "}, fallback_problem="do X")
    assert prop_ws.problem_statement == "do X"

    with pytest.raises(TypeError):
        RSIProposal.from_mapping(missing_problem, "do X")  # type: ignore[misc]

    with pytest.raises(ValueError) as exc_both:
        RSIProposal.from_mapping(missing_problem)
    assert "problem_statement" in str(exc_both.value)

    with_both = dict(base)
    with_both["problem_statement"] = "Observed friction in worker."
    prop_real = RSIProposal.from_mapping(with_both, fallback_problem="do X")
    assert prop_real.problem_statement == "Observed friction in worker."

    missing_arch = dict(base)
    missing_arch.pop("proposed_architecture", None)
    with pytest.raises(ValueError) as exc_arch:
        RSIProposal.from_mapping(missing_arch, fallback_problem="do X")
    assert "proposed_architecture" in str(exc_arch.value)


async def test_launcher_verify_timeout_config_and_kiri_rsi_playbook_skill(tmp_path: Path) -> None:
    assert launcher.DEFAULT_VERIFY_TIMEOUT_S == pytest.approx(45.0)
    cfg_rsi = tmp_path / "rsi_timeout.toml"
    cfg_rsi.write_text("[rsi]\nverify_timeout_s = 60.0\n", encoding="utf-8")
    sup_rsi = launcher.UpgradeSupervisor(repo_root=tmp_path, config_path=cfg_rsi)
    assert sup_rsi.verify_timeout_s == pytest.approx(60.0)

    sup_override = launcher.UpgradeSupervisor(repo_root=tmp_path, config_path=cfg_rsi, verify_timeout_s=12.5)
    assert sup_override.verify_timeout_s == pytest.approx(12.5)

    cfg_app = tmp_path / "app_timeout.toml"
    cfg_app.write_text("[app]\nverify_timeout_s = 35.0\n", encoding="utf-8")
    sup_app = launcher.UpgradeSupervisor(repo_root=tmp_path, config_path=cfg_app)
    assert sup_app.verify_timeout_s == pytest.approx(35.0)

    cfg_empty = tmp_path / "empty.toml"
    cfg_empty.write_text("[app]\nlog_level = 'INFO'\n", encoding="utf-8")
    sup_default = launcher.UpgradeSupervisor(repo_root=tmp_path, config_path=cfg_empty)
    assert sup_default.verify_timeout_s == pytest.approx(45.0)

    mgr = SkillManager()
    summary = mgr.build_prompt_summary()
    assert "rsi-playbook" in summary
    skill = mgr.read_skill("rsi-playbook")
    assert skill is not None
    assert skill["builtin"] is True
    assert "launcher.py" in skill["instructions"]
    assert "ui/overlay.py" in skill["instructions"]
    assert mgr.delete_skill("rsi-playbook") is False
    assert (PROJECT_ROOT / "skills" / "rsi-playbook" / "SKILL.md").is_file()

    mem = MemoryStore(db_path=tmp_path / "pb_inspect.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = ToolRegistry()
    register_builtin_tools(reg)
    try:
        res = await reg.execute(
            "self_inspect",
            {"section": "rsi"},
            ToolContext(
                memory=mem,
                global_config={"rsi": {"verify_timeout_s": 50.0}},
                registry=reg,
            ),
        )
        assert res.ok is True
        rsi_info = json.loads(res.output)["rsi"]
        assert rsi_info["target_branch"] == "main"
        assert rsi_info["playbook_skill"] == "rsi-playbook"
        assert rsi_info["protected_safety_paths"] == list(PROTECTED_SAFETY_PATHS)
    finally:
        mem.close()
