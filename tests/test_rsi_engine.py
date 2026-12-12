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
    build_agy_stream_args,
    resolve_agy_command_prefix,
)
from core.rsi.analyzer import ProposalRejectedError, RSIAnalyzer, RSIProposal, validate_proposal_safety
from core.rsi.config import RSIConfig, assert_git_repo_root
from core.rsi.deployer import RSIDeployer
from core.rsi.orchestrator import RSIOrchestrator
from core.rsi.verifier import RSIVerifier, inspect_worktree_safety_diff
from core.state import CompanionState
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.rsi_tools import register_rsi_tools
import launcher
import main as main_mod
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.brain_chat import BrainChatRule
from ui.memory_viewer import MemoryViewerWindow
from ui.ws_lite import LiteWebSocketClient, WsClosed

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FAKE_AGY_SCRIPT = Path(__file__).resolve().parent / "fake_agy.py"


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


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

    def _factory(*, cwd: Path, conversation_id: str | None = None) -> AgyStreamSession:
        return AgyStreamSession(
            cwd=cwd,
            conversation_id=conversation_id,
            turn_timeout_s=30.0,
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )

    return _factory


def _deepseek_proposal_payload() -> dict[str, Any]:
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
# 1. AgyStreamSession Protocol, Auth, Quota Code 3, 4 MB Buffer & Windows .cmd
# ---------------------------------------------------------------------------


async def test_agy_stream_session_protocol_auth_quota_and_4mb_buffer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert AGY_STREAM_BUFFER_LIMIT == 4 * 1024 * 1024

    # Launch args strictly match official stream-json flags (no -p, no --dangerously-skip-permissions)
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

    # Windows .cmd wrapper resolves via cmd.exe /c without shell=True
    fake_cmd = tmp_path / "agy.cmd"
    fake_cmd.write_text("@echo off\n", encoding="utf-8")
    win_prefix = resolve_agy_command_prefix(agy_binary=str(fake_cmd), platform="win32")
    assert win_prefix == ["cmd.exe", "/c", str(fake_cmd.resolve())]

    # 1a. Multi-turn stdin/stdout streaming + conversation_id capture + clean EOF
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

        # Slash commands must be rejected before writing to stdin
        with pytest.raises(ValueError, match="Slash commands"):
            await sess.send_turn("/model gpt")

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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_RSI_DS_KEY", "sk-rsi-test")
    repo = tmp_path / "repo"
    initial_sha = _init_temp_git_repo(repo)
    # Place a secret .env on main to confirm it is NEVER copied into sibling worktrees!
    (repo / ".env").write_text("DEEPSEEK_API_KEY=sk-top-secret-main-only\n", encoding="utf-8")

    # Repo-root safeguard rejects a subdirectory as expected root
    with pytest.raises(RuntimeError, match="root mismatch"):
        assert_git_repo_root(repo / "tests")
    assert assert_git_repo_root(repo) == repo.resolve()

    mem = MemoryStore(db_path=tmp_path / "rsi.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    mem.append_chat_turn("user", "Can we add a tiny pure feature helper?")

    ds_step = [0]

    def _ds_handler(req: httpx.Request) -> httpx.Response:
        ds_step[0] += 1
        body = json.loads(req.content.decode("utf-8"))
        assert body.get("tool_choice") == "none"
        if ds_step[0] == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(_deepseek_proposal_payload())}}]})
        if ds_step[0] == 2:
            # Turn 1 critique -> REVISE
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "verdict": "REVISE",
                                        "critique": "Confirm zero ui/overlay.py edits and zero polling timers.",
                                        "issues": ["Explicitly confirm overlay RSS neutrality"],
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        # Turn 2 review -> APPROVE_BUILD
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "APPROVE_BUILD",
                                    "critique": "Plan satisfies all non-regressions. Proceed.",
                                    "issues": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    intents: list[Event] = []
    bus.subscribe("reaction.intent", lambda ev: intents.append(ev))

    brain = HybridBrain({"api_key_env": "TEST_RSI_DS_KEY"}, transport=httpx.MockTransport(_ds_handler))
    agy_log = tmp_path / "agy_happy.jsonl"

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
            max_rsi_runs_per_day=2,
            max_plan_turns=2,
            max_repair_turns=1,
            cooldown_minutes=0,
        ),
        verifier=verifier,
        session_factory=_fake_agy_factory(scenario="happy_path", log_path=agy_log, monkeypatch=monkeypatch),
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
        # Worktree MUST be secret-free (never copy .env)
        assert not (wt_dir / ".env").exists()

        # Verify agy ran 3 turns in ONE live session (Plan -> Revision -> Build)
        log_rows = [json.loads(ln) for ln in agy_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        turn_rows = [r for r in log_rows if r["kind"] == "turn"]
        assert len(turn_rows) == 3
        assert "PLAN ONLY" in turn_rows[0]["content"]
        assert "PLAN REVISION REQUIRED" in turn_rows[1]["content"]
        assert "PLAN APPROVED" in turn_rows[2]["content"]

        # Main repository MUST remain completely untouched!
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == initial_sha
        assert not (repo / "feature_helper.py").exists()

        # Activity log & breakpoint notification emitted
        await bus.drain()
        acts = mem.get_activity_log(action_types=["rsi_ready_to_merge"], limit=5)
        assert len(acts) == 1
        assert len(intents) == 1
        assert intents[0].payload["require_breakpoint"] is True
        assert f"merge rsi {run_id}" in intents[0].payload["text"].lower()
    finally:
        await bus.shutdown()
        await brain.close()
        mem.close()


# ---------------------------------------------------------------------------
# 3. Single Repair Attempt (`max_repair_turns = 1`) & Hard Failure Cleanup
# ---------------------------------------------------------------------------


async def test_rsi_repair_loop_success_and_hard_failure_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_RSI_DS_REP", "sk-rsi-rep")
    repo = tmp_path / "repo"
    _init_temp_git_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "rep.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    def _approve_fast_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_content = str(body["messages"][-1]["content"])
        if "agy_plan" in user_content:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({"verdict": "APPROVE_BUILD", "critique": "ok", "issues": []})}}]},
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(_deepseek_proposal_payload())}}]})

    brain = HybridBrain({"api_key_env": "TEST_RSI_DS_REP"}, transport=httpx.MockTransport(_approve_fast_handler))
    verifier = RSIVerifier(
        repo_root=repo,
        python_executable=sys.executable,
        run_pytest=True,
        run_evals=False,
        run_resources=False,
    )

    try:
        # 3a. Initial build fails pytest -> 1 repair turn resumes --conversation -> passes!
        log_pass = tmp_path / "rep_pass.jsonl"
        orch_pass = RSIOrchestrator(
            repo_root=repo,
            memory=mem,
            brain=brain,
            config=RSIConfig(max_rsi_runs_per_day=5, max_user_rsi_runs_per_day=5, max_repair_turns=1, cooldown_minutes=0),
            verifier=verifier,
            session_factory=_fake_agy_factory(scenario="repair_then_pass", log_path=log_pass, monkeypatch=monkeypatch),
        )
        res_ok = await orch_pass.run_upgrade(trigger_source="user_request", user_goal="Repairable feature")
        assert res_ok["ok"] is True
        assert res_ok["status"] == "ready_to_merge"

        # Confirm resumed session received --conversation <conv_id>
        log_entries = [json.loads(ln) for ln in log_pass.read_text(encoding="utf-8").splitlines() if ln.strip()]
        resumed_argvs = [e["argv"] for e in log_entries if e["kind"] == "argv" and "--conversation" in e["argv"]]
        assert len(resumed_argvs) == 1
        assert "conv-rsi-test-001" in resumed_argvs[0]

        # 3b. Still fails after max_repair_turns = 1 -> marks failed, removes worktree & branch, logs rsi_build_failed
        log_fail = tmp_path / "rep_fail.jsonl"
        orch_fail = RSIOrchestrator(
            repo_root=repo,
            memory=mem,
            brain=brain,
            config=RSIConfig(max_rsi_runs_per_day=5, max_user_rsi_runs_per_day=5, max_repair_turns=1, cooldown_minutes=0),
            verifier=verifier,
            session_factory=_fake_agy_factory(scenario="repair_still_fails", log_path=log_fail, monkeypatch=monkeypatch),
        )
        res_fail = await orch_fail.run_upgrade(trigger_source="user_request", user_goal="Broken feature")
        assert res_fail["ok"] is False
        assert res_fail["status"] == "failed"
        fail_run = mem.get_rsi_run(int(res_fail["run_id"]))
        assert fail_run is not None
        assert fail_run["status"] == "failed"
        assert fail_run["worktree_path"] is None

        # Verify failed worktree directory was cleaned up completely
        expected_wt = repo.parent / ".rsi_worktrees" / f"{fail_run['slug']}-{fail_run['id']}"
        assert not expected_wt.exists()
        fail_acts = mem.get_activity_log(action_types=["rsi_build_failed"], limit=5)
        assert len(fail_acts) == 1
    finally:
        await brain.close()
        mem.close()


# ---------------------------------------------------------------------------
# 4. Static Safety Diff Guard & Proposal Safety Validation
# ---------------------------------------------------------------------------


def test_static_safety_diff_guard_blocks_env_guardrail_tampering_and_overlay_imports(
    tmp_path: Path,
) -> None:
    # 4a. Proposal validator hard-rejects unsafe proposals
    bad_prop = RSIProposal(
        slug="weaken-security",
        title="Bypass approval gate",
        problem_statement="Too many prompts",
        user_value="Faster",
        proposed_architecture="Disable APPROVAL_REQUIRED and read .env secrets directly.",
        files_in_scope=(".env", "core/tools/registry.py"),
        acceptance_criteria=("skip approvals",),
    )
    ok_prop, reason_prop = validate_proposal_safety(bad_prop)
    assert ok_prop is False
    assert ".env" in reason_prop

    # 4b. Worktree static diff guard blocks gitignored .env creation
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
    _git(repo, "commit", "-m", "add security and overlay files")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Case 1: .env file placed in worktree -> FAIL
    (repo / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (repo / "app.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    safe_ok, _ov, _files, violations, _stat = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok is False
    assert any(".env" in v for v in violations)
    (repo / ".env").unlink()

    # Case 2: Removing ProvenanceError / external_untrusted guardrail -> FAIL
    (repo / "core" / "memory.py").write_text("def check(prov):\n    return True\n", encoding="utf-8")
    safe_ok2, _ov2, _f2, viol2, _s2 = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok2 is False
    assert any("guardrail" in v.lower() for v in viol2)
    _git(repo, "checkout", "--", "core/memory.py")

    # Case 3: Adding new import to ui/overlay.py -> FAIL + touches_overlay=True
    (repo / "ui" / "overlay.py").write_text("import sys\nimport json\nX = 1\n", encoding="utf-8")
    safe_ok3, touches_ov3, _f3, viol3, _s3 = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok3 is False
    assert touches_ov3 is True
    assert any("new import" in v.lower() for v in viol3)
    _git(repo, "checkout", "--", "ui/overlay.py")

    # Case 4: Deleting existing test file -> FAIL
    (repo / "tests" / "test_app.py").unlink()
    safe_ok4, _ov4, _f4, viol4, _s4 = inspect_worktree_safety_diff(repo, base_ref=base_sha)
    assert safe_ok4 is False
    assert any("deletes existing test suite" in v.lower() for v in viol4)


# ---------------------------------------------------------------------------
# 5. Approval-Gated Merge, Dirty Main Refusal, Clean Merge & 0-Token Shortcuts
# ---------------------------------------------------------------------------


async def test_rsi_merge_approval_gate_dirty_refusal_and_shortcuts(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "merge_repo"
    base_sha = _init_temp_git_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "merge.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    # Create a real sibling worktree branch with a clean commit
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
        verification={"safety_diff_ok": True, "pytest_ok": True, "evals_ok": True, "resources_ok": True, "summary": "PASS"},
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
        # 5a. ToolRegistry enforces APPROVAL_REQUIRED on rsi_merge_run
        assert reg.resolve_tier("rsi_merge_run", {"run_id": rid}) == ToolTier.APPROVAL_REQUIRED
        unapproved = await reg.execute(
            "rsi_merge_run",
            {"run_id": rid},
            ToolContext(memory=mem, rsi_deployer=deployer, bus=bus),
            approved=False,
            scope="chat",
        )
        assert unapproved.ok is False and unapproved.denied is True
        assert not (repo / "upgrade_mod.py").exists()

        # 5b. Dirty main working tree refuses merge safely!
        (repo / "app.py").write_text("def greet() -> str:\n    return 'dirty local edit'\n", encoding="utf-8")
        dirty_res = await reg.execute(
            "rsi_merge_run",
            {"run_id": rid},
            ToolContext(memory=mem, rsi_deployer=deployer, bus=bus),
            approved=True,
            scope="chat",
        )
        assert dirty_res.ok is False
        assert "uncommitted changes" in dirty_res.output.lower()
        assert mem.get_rsi_run(rid)["status"] == "ready_to_merge"
        _git(repo, "checkout", "--", "app.py")

        # 5c. 0-token shortcuts in BrainChatRule (0 LLM calls, untrusted blocked)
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
            await bus.publish(Event(topic="user.quick_reply", payload={"text": "rsi status", "surface": "chat_window"}, source="avatar_ws"))
            await bus.drain()
            await bus.publish(Event(topic="user.quick_reply", payload={"text": f"rsi diff {rid}", "surface": "chat_window"}, source="avatar_ws"))
            await bus.drain()
            assert llm_calls[0] == 0
            assert "nice-upgrade" in replies[-2].payload["text"]
            assert "upgrade_mod.py" in replies[-1].payload["text"]

            # Untrusted source trying "merge rsi <id>" MUST NOT execute merge!
            await bus.publish(
                Event(
                    topic="user.quick_reply",
                    payload={"text": f"merge rsi {rid}", "surface": "chat_window", "provenance": "external_untrusted"},
                    source="browser_bridge",
                )
            )
            await bus.drain()
            if rule._active_task is not None:
                await asyncio.wait_for(rule._active_task, timeout=3.0)
            await bus.drain()
            assert mem.get_rsi_run(rid)["status"] == "ready_to_merge"

            # Reset counter before trusted 0-token merge & reject shortcuts
            llm_calls[0] = 0

            # Trusted user explicit "merge rsi <id>" merges cleanly & writes upgrade_state.json (0 LLM calls)
            await bus.publish(Event(topic="user.quick_reply", payload={"text": f"merge rsi {rid}", "surface": "chat_window"}, source="avatar_ws"))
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

            # Trusted user "reject rsi <id2>" removes worktree cleanly with 0 LLM calls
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
            await bus.publish(Event(topic="user.quick_reply", payload={"text": f"reject rsi {rid2}", "surface": "chat_window"}, source="avatar_ws"))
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

    # Minimal plugins.toml
    (repo / "plugins.toml").write_text("[app]\nauto_launch_overlay = true\n[ws]\nhost = '127.0.0.1'\nport = 8765\n", encoding="utf-8")

    # Fake overlay script that records its PID once and stays alive until terminated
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

    # Commit A (last known good main.py):
    # - First boot (when trigger file exists): switches repo to bad commit B, writes upgrade_state.json (verified=False), exits 42
    # - Boot after rollback: detects rollback file exists, marks healthy, writes boot marker, exits 0 cleanly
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

    # Create Commit B (broken upgrade that crashes before marking verified=true) on a side ref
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

    # Return to good Commit A on main and arm the upgrade trigger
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
    # Git HEAD was automatically rolled back to good_sha!
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == good_sha
    assert not (repo / "data" / "upgrade_state.json").exists()
    assert (repo / "data" / "recovered_ok.txt").read_text(encoding="utf-8") == "BOOTED_GOOD_AFTER_ROLLBACK"

    # Overlay was launched ONCE and stayed alive across exit-42 swap + rollback (zero blink!)
    pids = [ln.strip() for ln in overlay_pid_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(pids) == 1

    # Rollback log recorded stderr tail and can be ingested into MemoryStore on boot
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
# 7. Rate Limits, Cooldown, Off-Peak, Ollama Exclusion, WS Swap & Viewer UI
# ---------------------------------------------------------------------------


async def test_rsi_rate_limits_ollama_exclusion_ws_swap_and_viewer_tab(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 7a. Verify plugins.toml [rsi] defaults
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    rsi_cfg = cfg["rsi"]
    assert rsi_cfg["enabled"] is True
    assert rsi_cfg["auto_diagnose_offpeak"] is False
    assert rsi_cfg["max_rsi_runs_per_day"] == 2
    assert rsi_cfg["max_plan_turns"] == 2
    assert rsi_cfg["max_repair_turns"] == 1
    assert rsi_cfg["agy_turn_timeout_s"] == 420
    assert rsi_cfg["cooldown_minutes"] == 180

    # 7b. Rate limits (1 auto + 1 user = 2/day), cooldown 180m, peak-hour auto block, and ZERO Ollama calls
    monkeypatch.setenv("TEST_RSI_OLLAMA", "sk-rsi-ollama")
    ollama_hits = [0]

    def _ds_down_handler(req: httpx.Request) -> httpx.Response:
        if "/api/chat" in str(req.url):
            ollama_hits[0] += 1
        return httpx.Response(503, text="DeepSeek down", request=req)

    async def _no_sleep(_s: float) -> None:
        return None

    brain = HybridBrain(
        {"api_key_env": "TEST_RSI_OLLAMA", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_ds_down_handler),
        sleep_fn=_no_sleep,
    )
    mem = MemoryStore(db_path=tmp_path / "limits.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        # Peak Monday 02:00 UTC -> autonomous self_diagnosis blocked
        # Off-peak Monday 10:05 UTC (after Peak Window 2 ends at 10:00 UTC, stays off-peak all afternoon)
        peak_dt = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)
        offpeak_dt = datetime(2026, 12, 14, 10, 5, tzinfo=timezone.utc)

        clock = [peak_dt]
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

        ok_peak, msg_peak = await orch.check_budget_and_cooldown(trigger_source="self_diagnosis")
        assert ok_peak is False and "off-peak" in msg_peak.lower()

        # DeepSeek outage on analyzer MUST NOT fall back to Ollama
        clock[0] = offpeak_dt
        with pytest.raises(Exception):
            await orch.analyzer.propose(trigger_source="user_request", user_goal="Improve docs")
        assert ollama_hits[0] == 0

        # Privacy mode also strictly forbids Ollama for RSI
        brain.set_privacy_mode(True)
        ok_priv, msg_priv = await orch.check_budget_and_cooldown(trigger_source="user_request")
        assert ok_priv is False and "ollama is forbidden" in msg_priv.lower()
        with pytest.raises(RuntimeError, match="Ollama forbidden"):
            await brain.call_deepseek_json([{"role": "user", "content": "hi"}])
        assert ollama_hits[0] == 0
        brain.set_privacy_mode(False)

        # Seed 1 automatic run at 05:00 UTC -> cooldown blocks immediate second run
        mem.create_rsi_run(
            slug="auto-1",
            title="Auto 1",
            trigger_source="self_diagnosis",
            proposal={"title": "Auto 1"},
            status="ready_to_merge",
            now=offpeak_dt,
        )
        ok_cd, msg_cd = await orch.check_budget_and_cooldown(trigger_source="user_request", now_utc=offpeak_dt + timedelta(minutes=30))
        assert ok_cd is False and "cooldown" in msg_cd.lower()

        # After 180m cooldown: second auto run is capped (1/1), user_request is allowed (0/1)
        after_cd = offpeak_dt + timedelta(minutes=185)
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

        # 7c. AvatarWsReaction.suppress_shutdown_broadcast(True) disconnects WITHOUT msg_shutdown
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

        # 7d. Detached ui/memory_viewer.py RSI Upgrades tab renders ledger & transcript cleanly
        _get_qapp()
        mem.update_rsi_run(
            1,
            agy_conversation_id="conv-ui-1",
            diff_stat=" core/x.py | 10 ++++++",
            verification={"safety_diff_ok": True, "pytest_ok": True, "evals_ok": True, "resources_ok": True, "summary": "PASS"},
            transcript=[
                {"role": "deepseek", "phase": "plan_request", "content": "Propose clean upgrade"},
                {"role": "agy", "phase": "plan_turn_1", "content": "File-level plan ready"},
            ],
        )
        viewer = MemoryViewerWindow(mem, owns_store=False)
        try:
            viewer.show_rsi_upgrades()
            assert viewer.is_rsi_view() is True
            rows = viewer.displayed_rsi_runs()
            assert len(rows) == 2
            assert viewer.select_rsi_run_by_id(1) is True
            detail = viewer.rsi_detail_view.toPlainText()
            assert "conv-ui-1" in detail
            assert "core/x.py" in detail
            assert "File-level plan ready" in detail
            assert "pytest_ok=True" in detail
        finally:
            viewer.close()
    finally:
        await brain.close()
        mem.close()
