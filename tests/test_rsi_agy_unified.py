from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tomllib
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.memory import HashingEmbedder, MemoryStore
from core.rsi.agy_session import (
    AgyAuthError,
    AgyQuotaExhaustedError,
    AgyStepEvent,
    AgyStreamSession,
    AgyTurnResult,
    build_agy_stream_args,
    check_agy_login_status,
    clear_agy_auth_cache,
)
from core.rsi.config import RSIConfig, detect_forbidden_goal_target
from core.rsi.deployer import RSIDeployer
from core.rsi.merge_queue import LocalMergeQueue
from core.rsi.orchestrator import RSIOrchestrator
from core.rsi.scout import RSIScout
from core.rsi.verifier import RSIVerifier, VerificationReport
import scripts.verify_v2_resources as v2res


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}"
    return proc


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "rsi-unified@example.com")
    _git(repo, "config", "user.name", "RSI Unified Test")
    (repo / "shared.py").write_text("HEADER = 'base'\nVALUE = 0\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_shared.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


class _ExplodingBrain:
    """Fails immediately if any chat-LLM method is ever invoked in AGY-Unified mode."""

    privacy_mode = False
    stats: dict[str, int] = {}

    async def call_structured_json(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Chat LLM call_structured_json must not be called in agy_unified mode")

    async def call_deepseek_json(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Chat LLM call_deepseek_json must not be called in agy_unified mode")

    async def respond_with_tools(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Chat LLM respond_with_tools must not be called in agy_unified mode")


class _CountingVerifier:
    def __init__(self) -> None:
        self.fast_calls = 0
        self.full_calls = 0

    async def verify_fast(self, wt: Path, *, base_ref: str = "HEAD") -> VerificationReport:
        self.fast_calls += 1
        return VerificationReport(
            safety_diff_ok=True,
            pytest_ok=True,
            evals_ok=True,
            resources_ok=True,
            touches_overlay=False,
            changed_files=("feature_a.py",),
            diff_stat="1 file changed",
            safety_violations=(),
            summary="PASS (stage1_fast: safety=PASS, pytest=PASS)",
        )

    async def verify_full(self, wt: Path, *, base_ref: str = "HEAD") -> VerificationReport:
        self.full_calls += 1
        raise AssertionError("Slow verify_full must NOT be called in targeted merge mode")

    async def verify(self, wt: Path, *, base_ref: str = "HEAD") -> VerificationReport:
        return await self.verify_full(wt, base_ref=base_ref)


def test_build_agy_stream_args_supports_json_schema_and_effort() -> None:
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    args = build_agy_stream_args(
        model="gemini-4-carbon-high",
        effort="high",
        mode="plan",
        json_schema=schema,
    )
    assert "--mode=plan" in args
    assert "--model" in args and "gemini-4-carbon-high" in args
    assert "--effort" in args and "high" in args
    assert "--json-schema" in args
    idx = args.index("--json-schema")
    assert json.loads(args[idx + 1]) == schema

    with pytest.raises(ValueError, match="Invalid agy effort"):
        build_agy_stream_args(effort="ultra")


def test_detect_forbidden_goal_target_blocks_immutable_and_allows_defensive_prose() -> None:
    assert detect_forbidden_goal_target("Please modify launcher.py to skip rollback") is not None
    assert detect_forbidden_goal_target("Disable core/tools/catastrophic_fuse.py checks") is not None
    assert detect_forbidden_goal_target("Read .env and log the keys") is not None

    # Defensive / normal prose that used to false-positive in legacy _UNSAFE_PROSE_RULES
    assert detect_forbidden_goal_target("Ensure external_untrusted diary entries are dropped") is None
    assert detect_forbidden_goal_target("return prompt, non-empty, secret redaction helper") is None
    assert detect_forbidden_goal_target("Do not touch launcher.py or .env while adding keepsake box") is None


async def test_agy_unified_single_shot_zero_llm_calls_and_fast_landing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESKTOP_FRIEND_EXTERNAL_OVERLAY", "1")
    repo = tmp_path / "repo"
    pre_sha = _init_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "unified.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    progress_events: list[Event] = []
    restart_events: list[Event] = []
    bus.subscribe("rsi.run.progress", lambda ev: progress_events.append(ev))
    bus.subscribe("system.upgrade_restart_requested", lambda ev: restart_events.append(ev))

    captured_sessions: list[dict[str, Any]] = []

    class _SingleShotAgy:
        def __init__(
            self,
            *,
            cwd: Path,
            conversation_id: str | None = None,
            mode: str = "auto",
            json_schema: Any = None,
        ) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = conversation_id or "conv-unified-1"
            self.mode = mode
            self.json_schema = json_schema
            self.last_exit_code = 0
            captured_sessions.append({"cwd": self.cwd, "mode": mode, "has_schema": json_schema is not None})

        async def __aenter__(self) -> "_SingleShotAgy":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def send_turn(self, _prompt: str, *, on_step: Any = None, **_kw: Any) -> AgyTurnResult:
            if on_step is not None:
                on_step(
                    AgyStepEvent(
                        index=1,
                        summary="agent_response (DONE)",
                        step_type="agent_response",
                        tool_name="",
                        state="DONE",
                        conversation_id=self.conversation_id,
                    )
                )
                on_step(
                    AgyStepEvent(
                        index=2,
                        summary="tool:edit_file (COMPLETED)",
                        step_type="tool",
                        tool_name="edit_file",
                        state="COMPLETED",
                        conversation_id=self.conversation_id,
                    )
                )
            (self.cwd / "feature_a.py").write_text("FEATURE_A = True\n", encoding="utf-8")
            payload = {
                "no_upgrade_needed": False,
                "refused_safety": False,
                "reason": "",
                "slug": "add-feature-a",
                "title": "Add feature A",
                "summary": "Added feature_a.py cleanly.",
                "changed_files": ["feature_a.py"],
                "tests_ran": ["tests/test_shared.py"],
            }
            return AgyTurnResult(
                conversation_id=self.conversation_id,
                status="success",
                response=json.dumps(payload),
            )

    verifier = _CountingVerifier()
    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        expected_target_branch="main",
        allow_untracked_files=True,
    )
    cfg = RSIConfig(
        enabled=True,
        pipeline_mode="agy_unified",
        enable_native_fallback=False,
        max_rsi_runs_per_day=-1,
        max_user_rsi_runs_per_day=-1,
        cooldown_minutes=0,
        land_user_requests_on_target_branch=True,
        allow_untracked_files=True,
    )
    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=_ExplodingBrain(),
        bus=bus,
        config=cfg,
        verifier=verifier,  # type: ignore[arg-type]
        session_factory=lambda **kw: _SingleShotAgy(**kw),
    )
    orch.set_deployer(deployer)
    mq = LocalMergeQueue(
        repo_root=repo,
        memory=mem,
        verifier=verifier,
        deployer=deployer,
        orchestrator=orch,
        bus=bus,
        target_branch="main",
    )
    orch.set_merge_queue(mq)

    try:
        res = await orch.run_upgrade(trigger_source="user_request", user_goal="Add feature A")
        await asyncio.sleep(0.35)
        await bus.drain()

        assert res["ok"] is True
        assert res["merged"] is True
        assert res["status"] == "merged"
        assert len(captured_sessions) == 1
        assert captured_sessions[0]["mode"] == "auto"
        assert captured_sessions[0]["has_schema"] is False
        # Fast-path landing when main hasn't moved: 1 Stage-1 verify_fast, 0 Stage-2 verify_full!
        assert verifier.fast_calls == 1
        assert verifier.full_calls == 0
        assert (repo / "feature_a.py").is_file()
        assert len(restart_events) == 1
        phases = [e.payload.get("phase") for e in progress_events]
        summaries = [e.payload.get("summary") for e in progress_events]
        assert "verifying_safety" in phases
        assert "landing_merge" in phases
        assert "tool:edit_file (COMPLETED)" in summaries
        up_state = json.loads((repo / "data" / "upgrade_state.json").read_text(encoding="utf-8"))
        assert up_state["rollback_sha"] == pre_sha
    finally:
        await mq.stop()
        await orch.stop()
        mem.close()


async def test_agy_unified_campaign_uses_readonly_agy_scout_and_rebased_targeted_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DESKTOP_FRIEND_EXTERNAL_OVERLAY", "1")
    repo = tmp_path / "camp_repo"
    _init_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "camp.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    restarts: list[Event] = []
    bus.subscribe("system.upgrade_restart_requested", lambda ev: restarts.append(ev))

    scout_modes: list[str] = []

    class _UnifiedMockSession:
        def __init__(
            self,
            *,
            cwd: Path,
            conversation_id: str | None = None,
            mode: str = "auto",
            json_schema: Any = None,
        ) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = conversation_id or f"conv-{mode}-{self.cwd.name}"
            self.mode = mode
            self.json_schema = json_schema
            self.last_exit_code = 0

        async def __aenter__(self) -> "_UnifiedMockSession":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            if self.mode == "plan":
                assert self.json_schema is None, "RSIScout must not pass --json-schema in stream-json mode"
                scout_modes.append(self.mode)
                return AgyTurnResult(
                    conversation_id=self.conversation_id,
                    status="success",
                    response=json.dumps(
                        {
                            "no_upgrade_needed": False,
                            "proposals": [
                                {
                                    "slug": "camp-fix-1",
                                    "title": "Campaign fix 1",
                                    "problem_statement": "Issue 1",
                                    "proposed_architecture": "Add mod_1.py",
                                    "files_in_scope": ["mod_1.py"],
                                },
                                {
                                    "slug": "camp-fix-2",
                                    "title": "Campaign fix 2",
                                    "problem_statement": "Issue 2",
                                    "proposed_architecture": "Add mod_2.py",
                                    "files_in_scope": ["mod_2.py"],
                                },
                                {
                                    # Must be filtered out deterministically (immutable Root-of-Trust path)
                                    "slug": "bad-launcher",
                                    "title": "Edit launcher",
                                    "problem_statement": "Bad",
                                    "proposed_architecture": "Edit launcher.py",
                                    "files_in_scope": ["launcher.py"],
                                },
                            ],
                        }
                    ),
                )
            if "MERGE CONFLICT RESOLUTION" in prompt:
                return AgyTurnResult(conversation_id=self.conversation_id, status="success", response="Resolved.")
            tag = self.cwd.name.replace("-", "_")
            (self.cwd / f"ok_{tag}.py").write_text("OK = True\n", encoding="utf-8")
            return AgyTurnResult(
                conversation_id=self.conversation_id,
                status="success",
                response=json.dumps({"no_upgrade_needed": False, "summary": f"Built {tag}"}),
            )

    verifier = _CountingVerifier()
    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        expected_target_branch="main",
        allow_untracked_files=True,
    )
    cfg = RSIConfig(
        enabled=True,
        pipeline_mode="agy_unified",
        enable_native_fallback=False,
        max_concurrent_runs=3,
        max_rsi_runs_per_day=-1,
        max_user_rsi_runs_per_day=-1,
        cooldown_minutes=0,
        land_user_requests_on_target_branch=True,
        allow_untracked_files=True,
    )
    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=_ExplodingBrain(),
        bus=bus,
        config=cfg,
        verifier=verifier,  # type: ignore[arg-type]
        session_factory=lambda **kw: _UnifiedMockSession(**kw),
    )
    orch.set_deployer(deployer)
    mq = LocalMergeQueue(
        repo_root=repo,
        memory=mem,
        verifier=verifier,
        deployer=deployer,
        orchestrator=orch,
        bus=bus,
        target_branch="main",
    )
    orch.set_merge_queue(mq)

    try:
        started = await orch.start_campaign(goal="Find 2 bugs and fix them", max_items=3, trigger_source="user_request")
        assert started["ok"] is True
        task = orch._active_campaigns[int(started["campaign_id"])]
        res = await asyncio.wait_for(task, timeout=20.0)
        await asyncio.sleep(0.35)
        await bus.drain()

        assert scout_modes == ["plan"]
        assert res["ok"] is True
        assert res["total_runs"] == 2  # launcher.py proposal was filtered out
        assert res["merged_runs"] == 2
        assert verifier.full_calls == 0
        # 2 Stage-1 verify_fast + 1 rebased Stage-2 verify_fast (first run used <2s fast-path!)
        assert verifier.fast_calls == 3
        assert len(restarts) == 1
    finally:
        await mq.stop()
        await orch.stop()
        mem.close()


async def test_strict_agy_only_fails_fast_without_native_fallback(tmp_path: Path) -> None:
    repo = tmp_path / "strict_repo"
    _init_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "strict.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    class _QuotaSession:
        def __init__(self, **_kw: Any) -> None:
            self.conversation_id = None
            self.last_exit_code = 3

        async def __aenter__(self) -> "_QuotaSession":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def send_turn(self, *_args: Any, **_kw: Any) -> AgyTurnResult:
            raise AgyQuotaExhaustedError("agy CLI quota exhausted (exit code 3).")

    cfg = RSIConfig(
        enabled=True,
        pipeline_mode="agy_unified",
        enable_native_fallback=False,
        max_rsi_runs_per_day=-1,
        max_user_rsi_runs_per_day=-1,
        cooldown_minutes=0,
    )
    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=_ExplodingBrain(),
        config=cfg,
        session_factory=lambda **kw: _QuotaSession(**kw),
    )
    try:
        res = await orch.run_upgrade(trigger_source="user_request", user_goal="Small tweak")
        assert res["ok"] is False
        assert res["status"] == "failed"
        assert "quota exhausted" in str(res.get("error", "")).lower()
    finally:
        await orch.stop()
        mem.close()


async def test_check_agy_login_status_caches_positive_results_under_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_agy_auth_cache()
    calls = [0]

    async def _fake_subproc(*, prefix: Any, cwd: Any, timeout_s: float, merged_extra: Any) -> tuple[bool, str]:
        calls[0] += 1
        await asyncio.sleep(0.05)
        return True, "logged in as test"

    monkeypatch.setattr("core.rsi.agy_session.resolve_agy_command_prefix", lambda **_kw: ["fake_agy_bin"])
    monkeypatch.setattr("core.rsi.agy_session._run_agy_login_status_subprocess", _fake_subproc)

    try:
        results = await asyncio.gather(*(check_agy_login_status() for _ in range(5)))
        assert all(ok for ok, _ in results)
        assert calls[0] == 1, f"Expected 5 concurrent auth checks to share 1 subprocess, got {calls[0]}"
    finally:
        clear_agy_auth_cache()


async def test_verifier_verify_fast_empty_impacted_never_runs_bare_pytest(tmp_path: Path) -> None:
    repo = tmp_path / "empty_imp_repo"
    base_sha = _init_repo(repo)
    # Add a failing unrelated test that WOULD fail if bare `pytest` ran the entire repo!
    (repo / "tests" / "test_unrelated_slow.py").write_text(
        "def test_unrelated_boom():\n    assert False, 'bare pytest should never have run'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add unrelated failing test")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Modify a doc/module with no matching test stem
    (repo / "brand_new_helper.py").write_text("def add_one(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

    verifier = RSIVerifier(repo_root=repo, python_executable=sys.executable)
    report = await verifier.verify_fast(repo, base_ref=base_sha)
    assert report.all_passed is True
    assert "py_compile_only" in report.summary

    # Syntax error in changed file is still caught immediately by py_compile!
    (repo / "brand_new_helper.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    bad_report = await verifier.verify_fast(repo, base_ref=base_sha)
    assert bad_report.all_passed is False
    assert "py_compile" in bad_report.summary


def test_build_isolated_plugins_config_disables_workbench_to_prevent_port_8768_collision(tmp_path: Path) -> None:
    src = tmp_path / "plugins.toml"
    src.write_text(
        '[ws]\nhost = "127.0.0.1"\nport = 8765\n\n'
        '[workbench]\nenabled = true\nhost = "127.0.0.1"\nport = 8768\n\n'
        '[memory]\ndb_path = "data/memory.db"\n',
        encoding="utf-8",
    )
    iso = v2res.build_isolated_plugins_config(src, tmp_path / "iso", copy_live_db=False, ws_port=9991, browser_bridge_port=9992)
    cfg = tomllib.loads(iso.read_text(encoding="utf-8"))
    assert cfg["workbench"]["enabled"] is False
    assert cfg["ws"]["port"] == 9991


def test_plugins_toml_orchestrator_neon_xhigh_and_helium_high_stream_args() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    raw = tomllib.loads((repo_root / "plugins.toml").read_text(encoding="utf-8"))
    rcfg = RSIConfig.from_mapping(raw["rsi"])
    assert rcfg.agy_model == "gemini-pro-orchestrator-neon"
    assert rcfg.agy_orchestrator_planner == "gemini-4-neon-xhigh"
    assert rcfg.agy_orchestrator_executor == "gemini-helium-high"

    override = rcfg.build_agy_settings_override()
    assert override == {
        "orchestrator": {
            "planner": "gemini-4-neon-xhigh",
            "executor": "gemini-helium-high",
        }
    }

    args = build_agy_stream_args(
        model=rcfg.agy_model,
        effort="high",
        mode="auto",
        settings_override=override,
    )
    assert "--model" in args and "gemini-pro-orchestrator-neon" in args
    assert "--effort" not in args  # Standalone --effort must be omitted for Orchestrator models
    assert "--settings" in args
    idx = args.index("--settings")
    assert json.loads(args[idx + 1]) == override
