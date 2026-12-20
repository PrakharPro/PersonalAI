from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from typing import Any

import httpx
import pytest

from core.brain import HybridBrain
from core.bus import Event, EventBus
from core.memory import HashingEmbedder, MemoryStore
from core.rsi.agy_session import AgyQuotaExhaustedError, AgyTurnResult
from core.rsi.analyzer import RSIProposal
from core.rsi.autonomous import AutonomousRSIDaemon
from core.rsi.config import RSIConfig
from core.rsi.deployer import RSIDeployer
from core.rsi.merge_queue import LocalMergeQueue
from core.rsi.orchestrator import RSIOrchestrator
from core.rsi.verifier import VerificationReport
from core.state import CompanionState


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}"
    return proc


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "rsi-test@example.com")
    _git(repo, "config", "user.name", "RSI Parallel Test")
    (repo / "shared.py").write_text("HEADER = 'base'\nVALUE = 0\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_shared.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


class _FastTwoStageVerifier:
    def __init__(self) -> None:
        self.fast_calls = 0
        self.full_calls = 0

    async def verify_fast(self, wt: Path, *, base_ref: str = "HEAD") -> VerificationReport:
        self.fast_calls += 1
        return VerificationReport(
            safety_diff_ok=True, pytest_ok=True, evals_ok=True, resources_ok=True,
            touches_overlay=False, changed_files=("mod.py",), diff_stat="1 file changed",
            safety_violations=(), summary="stage1 fast ok",
        )

    async def verify_full(self, wt: Path, *, base_ref: str = "HEAD") -> VerificationReport:
        self.full_calls += 1
        return VerificationReport(
            safety_diff_ok=True, pytest_ok=True, evals_ok=True, resources_ok=True,
            touches_overlay=False, changed_files=("mod.py",), diff_stat="1 file changed",
            safety_violations=(), summary="stage2 full ok",
        )

    async def verify(self, wt: Path, *, base_ref: str = "HEAD") -> VerificationReport:
        return await self.verify_full(wt, base_ref=base_ref)


def _unlimited_cfg(**overrides: Any) -> RSIConfig:
    base: dict[str, Any] = {
        "enabled": True,
        "pipeline_mode": "legacy_hybrid",
        "max_concurrent_runs": 5,
        "max_parallel_verifiers": 2,
        "max_rsi_runs_per_day": -1,
        "max_auto_rsi_runs_per_day": -1,
        "max_user_rsi_runs_per_day": -1,
        "max_diagnosis_attempts_per_day": -1,
        "max_daily_rsi_tokens": -1,
        "max_daily_rsi_cost_usd": -1.0,
        "cooldown_minutes": 0,
        "land_user_requests_on_target_branch": True,
        "land_autonomous_runs_on_target_branch": True,
        "allow_untracked_files": True,
        "require_offpeak_for_self_diagnosis": False,
        "enable_native_fallback": True,
        "autonomous_idle_enabled": True,
        "idle_autonomous_trigger_s": 600.0,
        "autonomous_batch_size": 3,
        "autonomous_cooldown_minutes": 0,
    }
    base.update(overrides)
    return RSIConfig(**base)


async def test_five_way_parallel_campaign_conflict_repair_and_batched_hotswap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_RSI_PAR_KEY", "sk-rsi-par")
    monkeypatch.setenv("DESKTOP_FRIEND_EXTERNAL_OVERLAY", "1")
    repo = tmp_path / "repo"
    pre_batch_sha = _init_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "par.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    restarts: list[Event] = []
    bus.subscribe("system.upgrade_restart_requested", lambda ev: restarts.append(ev))

    active_builds = [0]
    peak_builds = [0]
    conflict_repairs = [0]

    class _ParallelMockSession:
        def __init__(self, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = conversation_id or f"agy_{self.cwd.name}"
            self.last_exit_code = 0

        async def __aenter__(self) -> "_ParallelMockSession":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            if "MERGE CONFLICT RESOLUTION" in prompt:
                conflict_repairs[0] += 1
                (self.cwd / "shared.py").write_text("HEADER = 'merged_both'\nVALUE = 12\n", encoding="utf-8")
                return AgyTurnResult(status="success", response="Resolved conflict cleanly.", conversation_id=self.conversation_id)
            active_builds[0] += 1
            peak_builds[0] = max(peak_builds[0], active_builds[0])
            try:
                await asyncio.sleep(0.08)
                name = self.cwd.name
                if "bug-1" in name:
                    (self.cwd / "shared.py").write_text("HEADER = 'from_bug_1'\nVALUE = 1\n", encoding="utf-8")
                elif "bug-2" in name:
                    (self.cwd / "shared.py").write_text("HEADER = 'from_bug_2'\nVALUE = 2\n", encoding="utf-8")
                else:
                    tag = name.replace("-", "_")
                    (self.cwd / f"fix_{tag}.py").write_text(f"OK = '{tag}'\n", encoding="utf-8")
            finally:
                active_builds[0] -= 1
            return AgyTurnResult(status="success", response="Implemented.", conversation_id=self.conversation_id)

    def _review_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"verdict": "APPROVE_BUILD", "critique": "ok", "issues": []})}}]})

    brain = HybridBrain({"api_key_env": "TEST_RSI_PAR_KEY"}, transport=httpx.MockTransport(_review_handler))
    verifier = _FastTwoStageVerifier()
    deployer = RSIDeployer(
        repo_root=repo,
        memory=mem,
        bus=bus,
        upgrade_state_path=repo / "data" / "upgrade_state.json",
        expected_target_branch="main",
        allow_untracked_files=True,
    )
    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=brain,
        bus=bus,
        config=_unlimited_cfg(),
        verifier=verifier,  # type: ignore[arg-type]
        session_factory=lambda cwd, **kw: _ParallelMockSession(cwd, **kw),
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

    proposals = [
        RSIProposal(
            slug=f"bug-{i}",
            title=f"Fix bug {i}",
            problem_statement=f"Bug {i} in codebase",
            user_value=f"Resolves bug {i}",
            proposed_architecture=f"Fix bug {i} cleanly.",
            files_in_scope=("shared.py" if i in (1, 2) else f"fix_bug_{i}.py",),
            acceptance_criteria=("passes",),
        )
        for i in range(1, 6)
    ]

    try:
        started = await orch.start_campaign(
            goal="Find 5 bugs and fix them in parallel",
            max_items=5,
            trigger_source="user_request",
            precomputed_proposals=proposals,
        )
        assert started["ok"] is True
        cid = int(started["campaign_id"])
        task = orch._active_campaigns.get(cid)
        assert task is not None
        res = await asyncio.wait_for(task, timeout=30.0)
        await asyncio.sleep(0.35)
        await bus.drain()

        assert res["ok"] is True
        assert res["merged_runs"] == 5
        assert res["failed_runs"] == 0
        assert peak_builds[0] >= 2, f"Expected parallel execution (peak >= 2), got {peak_builds[0]}"
        assert conflict_repairs[0] >= 1, "Expected overlapping shared.py conflict to trigger AI conflict repair"
        assert verifier.fast_calls >= 9, f"Expected 5 Stage-1 + 4 rebased targeted checks, got {verifier.fast_calls}"
        assert verifier.full_calls == 0, f"Expected 0 slow verify_full sweeps in targeted merge mode, got {verifier.full_calls}"

        # All 5 fixes landed locally on main with merged conflict content preserved
        assert "merged_both" in (repo / "shared.py").read_text(encoding="utf-8")
        assert len(restarts) == 1, f"Expected exactly 1 batched hot-swap restart, got {len(restarts)}"

        up_state = json.loads((repo / "data" / "upgrade_state.json").read_text(encoding="utf-8"))
        assert up_state["rollback_sha"] == pre_batch_sha
        assert len(up_state["merged_run_ids"]) == 5
    finally:
        await mq.stop()
        await orch.stop()
        await brain.close()
        mem.close()


async def test_hybrid_agy_quota_fallback_to_native_worktree_builder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_RSI_FB_KEY", "sk-rsi-fb")
    repo = tmp_path / "fb_repo"
    _init_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "fb.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    class _QuotaFailingAgy:
        def __init__(self, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = conversation_id
            self.last_exit_code = 3

        async def __aenter__(self) -> "_QuotaFailingAgy":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def send_turn(self, _prompt: str, **_kw: Any) -> AgyTurnResult:
            raise AgyQuotaExhaustedError("agy CLI quota exhausted (exit code 3).")

    class _FakeNativeBuilder:
        def __init__(self, cwd: Path, conversation_id: str | None = None, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = conversation_id or "native_test123"
            self.last_exit_code = 0

        async def __aenter__(self) -> "_FakeNativeBuilder":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            if "PLAN APPROVED" in prompt:
                (self.cwd / "native_fix.py").write_text("NATIVE_OK = True\n", encoding="utf-8")
            return AgyTurnResult(status="success", response="Done via native builder.", conversation_id=self.conversation_id)

    def _review_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"verdict": "APPROVE_BUILD", "critique": "ok", "issues": []})}}]})

    brain = HybridBrain({"api_key_env": "TEST_RSI_FB_KEY"}, transport=httpx.MockTransport(_review_handler))
    verifier = _FastTwoStageVerifier()
    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=brain,
        config=_unlimited_cfg(enable_native_fallback=True, land_user_requests_on_target_branch=False),
        verifier=verifier,  # type: ignore[arg-type]
        session_factory=lambda cwd, **kw: _QuotaFailingAgy(cwd, **kw),
    )
    orch._create_native_builder = lambda cwd, conversation_id=None: _FakeNativeBuilder(cwd, conversation_id=conversation_id)  # type: ignore[method-assign]

    prop = RSIProposal(
        slug="native-fallback-fix",
        title="Native fallback fix",
        problem_statement="Need fix when agy quota is exhausted",
        user_value="Resilient RSI",
        proposed_architecture="Write native_fix.py cleanly.",
        files_in_scope=("native_fix.py",),
        acceptance_criteria=("passes",),
    )
    try:
        res = await orch.run_upgrade(
            trigger_source="user_request",
            user_goal="Fix via fallback",
            precomputed_proposal=prop,
        )
        assert res["ok"] is True
        assert res["status"] == "ready_to_merge"
        assert res["builder_backend"] == "native"
        row = mem.get_rsi_run(int(res["run_id"]))
        assert row is not None
        assert row["builder_backend"] == "native"
    finally:
        await orch.stop()
        await brain.close()
        mem.close()


async def test_autonomous_rsi_daemon_captures_friction_rollback_and_idle_trigger(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "auto_repo"
    (repo / "data").mkdir(parents=True, exist_ok=True)
    rollback_path = repo / "data" / "rsi_last_rollback.json"
    rollback_path.write_text(
        json.dumps(
            {
                "run_id": 42,
                "rolled_back_at": "2026-12-19T05:00:00Z",
                "reason": "boot_timeout",
                "stderr_tail": "ImportError: cannot import foo",
            }
        ),
        encoding="utf-8",
    )

    mem = MemoryStore(db_path=tmp_path / "auto.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()

    triggered_campaigns: list[dict[str, Any]] = []

    class _StubOrch:
        def is_busy(self) -> bool:
            return False

        async def check_budget_and_cooldown(self, **_kw: Any) -> tuple[bool, str]:
            return True, "ok"

        async def start_campaign(self, **kw: Any) -> dict[str, Any]:
            triggered_campaigns.append(kw)
            return {"ok": True, "campaign_id": 1}

    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    daemon = AutonomousRSIDaemon(
        repo_root=repo,
        memory=mem,
        orchestrator=_StubOrch(),
        bus=bus,
        state=state,
        config=_unlimited_cfg(autonomous_idle_enabled=True, idle_autonomous_trigger_s=600.0, autonomous_cooldown_minutes=0),
        now_utc_provider=lambda: t0,
    )
    try:
        await daemon.start()
        # Rollback autopsy ingested into backlog + markdown synced
        items = mem.list_rsi_backlog(status="open")
        assert len(items) == 1
        assert items[0]["source"] == "rollback_autopsy"
        assert (repo / "data" / "rsi_backlog.md").is_file()

        # Transient runtime error (timeout) is filtered; recurring non-transient error promotes after 3 occurrences
        await bus.publish(Event(topic="tool.error", payload={"tool_name": "code_search", "error": "regex timeout"}, source="tools"))
        await bus.drain()
        assert len(mem.list_rsi_backlog(status="open")) == 1

        for _ in range(3):
            await bus.publish(
                Event(
                    topic="tool.error",
                    payload={"tool_name": "code_search", "error": "ValueError: malformed json line in rg output"},
                    source="tools",
                )
            )
        await bus.drain()
        items2 = mem.list_rsi_backlog(status="open")
        assert len(items2) == 2

        # Privacy mode blocks autonomous idle trigger
        state.set_privacy_mode(True)
        await bus.publish(Event(topic="sense.idle.threshold", payload={"idle_seconds": 650.0, "threshold_seconds": 600}, source="idle_hook"))
        await bus.drain()
        assert len(triggered_campaigns) == 0

        # Healthy idle state triggers autonomous campaign with open backlog items
        state.set_privacy_mode(False)
        await bus.publish(Event(topic="sense.idle.threshold", payload={"idle_seconds": 650.0, "threshold_seconds": 600}, source="idle_hook"))
        await bus.drain()
        assert len(triggered_campaigns) == 1
        assert triggered_campaigns[0]["trigger_source"] == "self_diagnosis"
        assert len(triggered_campaigns[0]["backlog_items"]) == 2
    finally:
        await daemon.stop()
        mem.close()
