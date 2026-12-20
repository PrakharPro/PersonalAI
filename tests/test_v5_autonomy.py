from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from core.brain import HybridBrain
from core.bus import Event, EventBus
from core.memory import HashingEmbedder, MemoryStore
from core.projects.config import ProjectsConfig
from core.projects.jail import ProjectJail
from core.projects.orchestrator import ProjectOrchestrator
from core.rsi.agy_session import AgyTurnResult
from core.rsi.analyzer import RSIProposal
from core.rsi.autonomous import AutonomousRSIDaemon
from core.rsi.config import RSIConfig
from core.rsi.orchestrator import RSIOrchestrator, _ActiveRunHandle
from core.rsi.scout import match_proposal_backlog_id, select_disjoint_proposals
from core.rsi.verifier import RSIVerifier
from core.state import CompanionState
from core.tools.project_tools import register_project_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.rsi_tools import register_rsi_tools

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FAKE_AGY_SCRIPT = Path(__file__).resolve().parent / "fake_agy.py"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "v5@example.com")
    _git(repo, "config", "user.name", "V5 Test")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_app.py").write_text(
        "from app import VALUE\n\ndef test_val():\n    assert VALUE >= 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. Direct-Path Project Adoption & Consolidated project_run/inspect/cancel
# ---------------------------------------------------------------------------


async def test_v5_direct_path_project_adoption_and_parallel_worktree_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_happy")

    direct_repo = tmp_path / "arbitrary_direct_repo"
    _init_git_repo(direct_repo)

    mem = MemoryStore(db_path=tmp_path / "v5_proj.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = ProjectsConfig.from_global_config(
            {"projects": {"enabled": True, "roots": {}, "auto_verify": False}},
            project_root=PROJECT_ROOT,
        )
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        reg = ToolRegistry()
        register_project_tools(reg, orchestrator=orch, config=cfg)

        # Consolidated visible LLM surface is strictly 3 tools
        visible_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
        assert visible_names == {"project_run", "project_inspect", "project_cancel"}

        ctx = ToolContext(memory=mem, registry=reg, trigger_source="user_chat")
        res = await reg.execute(
            "project_run",
            {"project": str(direct_repo), "task": "Inspect repository", "mode": "plan"},
            ctx,
        )
        assert res.ok is True, res.output
        payload = json.loads(res.output)
        pid = int(payload["project_id"])
        assert pid > 0

        # Auto-adopted into projects table under root_alias='direct' with git_initialized=True
        adopted = mem.get_project(pid)
        assert adopted is not None
        assert adopted["root_alias"] == "direct"
        assert bool(adopted["git_initialized"]) is True

        # Wait for run completion
        await orch.stop(timeout_s=5.0)

        # Parallel worktree gate: while project is marked active, isolate_worktree=False hits BUSY,
        # whereas isolate_worktree=True passes the per-project BUSY gate!
        orch._starting.add(pid)
        try:
            busy_non_iso = await reg.check_preconditions(
                "project_run_task",
                {"project": f"project_{pid}", "task": "edit", "mode": "plan", "isolate_worktree": False},
                ctx,
            )
            assert busy_non_iso is not None and busy_non_iso.metadata.get("error_code") == "BUSY"

            ok_iso = await reg.check_preconditions(
                "project_run_task",
                {"project": f"project_{pid}", "task": "edit", "mode": "plan", "isolate_worktree": True},
                ctx,
            )
            assert ok_iso is None
        finally:
            orch._starting.discard(pid)
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 2. Dependency-Aware DAG `start_plan` & Guaranteed Worktree Cleanup on Failure
# ---------------------------------------------------------------------------


async def test_v5_project_dag_start_plan_ordering_and_failure_worktree_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    repo = tmp_path / "dag_repo"
    _init_git_repo(repo)

    mem = MemoryStore(db_path=tmp_path / "dag.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    exec_order: list[str] = []

    class _DagSession:
        def __init__(self, cwd: Path, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = f"conv_{self.cwd.name}"
            self.last_exit_code = 0
            self.is_running = True

        async def start(self) -> None:
            return None

        async def close(self, *, force: bool = False) -> None:
            _ = force
            self.is_running = False

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            if "STEP_FAIL" in prompt:
                raise RuntimeError("Simulated mid-run crash")
            if "STEP_A" in prompt:
                await asyncio.sleep(0.05)
                (self.cwd / "step_a.txt").write_text("A\n", encoding="utf-8")
                exec_order.append("A")
            elif "STEP_B" in prompt:
                assert (self.cwd / "step_a.txt").is_file(), "B must see merged output from dependency A!"
                (self.cwd / "step_b.txt").write_text("B\n", encoding="utf-8")
                exec_order.append("B")
            return AgyTurnResult(status="success", response="done", conversation_id=self.conversation_id)

    try:
        cfg = ProjectsConfig.from_global_config(
            {"projects": {"enabled": True, "roots": {"dev": str(tmp_path)}, "auto_verify": False, "max_concurrent_runs": 4}},
            project_root=PROJECT_ROOT,
        )
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            bus=bus,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
            session_factory=lambda **kw: _DagSession(kw["cwd"]),
        )
        proj = mem.create_project(root_alias="dev", slug="dag_repo", abs_path=str(repo), git_initialized=True)
        pid = int(proj["id"])

        plan_res = await orch.start_plan(
            project_id=pid,
            tasks=[
                {"id": "step_a", "task": "STEP_A create file A"},
                {"id": "step_b", "task": "STEP_B create file B", "depends_on": ["step_a"]},
            ],
            mode="auto",
            auto_merge=True,
        )
        assert plan_res["ok"] is True

        # Wait for both DAG tasks to complete
        deadline = asyncio.get_running_loop().time() + 15.0
        while asyncio.get_running_loop().time() < deadline:
            if not orch.active_run_ids() and len(exec_order) >= 2:
                break
            await asyncio.sleep(0.05)

        assert exec_order == ["A", "B"]
        assert (repo / "step_a.txt").is_file()
        assert (repo / "step_b.txt").is_file()

        # Isolated worktree run that crashes MUST clean up its sibling worktree directory & branch
        wt_root = tmp_path / "data" / "project_worktrees"
        fail_start = await orch.start_run(
            project_id=pid,
            task="STEP_FAIL crash deliberately",
            mode="auto",
            isolate_worktree=True,
        )
        assert fail_start["ok"] is True
        fail_rid = int(fail_start["run_id"])

        deadline = asyncio.get_running_loop().time() + 10.0
        while asyncio.get_running_loop().time() < deadline:
            row = mem.get_project_run(fail_rid)
            if row and row["status"] in ("failed", "cancelled", "timed_out"):
                break
            await asyncio.sleep(0.05)

        fail_row = mem.get_project_run(fail_rid)
        assert fail_row is not None and fail_row["status"] == "failed"
        leftover_wts = [p for p in wt_root.glob(f"*_{fail_rid}") if p.exists()] if wt_root.exists() else []
        assert leftover_wts == [], f"Failed isolated worktree leaked: {leftover_wts}"
        branches = _git(repo, "branch", "--list", f"kiri/run-{fail_rid}*")
        assert branches == "", f"Failed isolated branch leaked: {branches}"
    finally:
        await bus.shutdown()
        mem.close()


# ---------------------------------------------------------------------------
# 3. Warm-Session Self-Repair (Zero Cold-Start Respawn) in RSI
# ---------------------------------------------------------------------------


async def test_v5_rsi_open_session_self_repair_and_active_run_ids(tmp_path: Path) -> None:
    repo = tmp_path / "repair_repo"
    _init_git_repo(repo)
    mem = MemoryStore(db_path=tmp_path / "v5_rsi.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    session_instances: list[Any] = []

    class _WarmRepairSession:
        def __init__(self, cwd: Path, **_kw: Any) -> None:
            self.cwd = Path(cwd)
            self.conversation_id = "conv-warm-1"
            self.last_exit_code = 0
            self.is_running = True
            self.turn_count = 0
            session_instances.append(self)

        async def start(self) -> None:
            return None

        async def close(self, *, force: bool = False) -> None:
            _ = force
            self.is_running = False

        async def send_turn(self, prompt: str, **_kw: Any) -> AgyTurnResult:
            _ = prompt
            self.turn_count += 1
            if self.turn_count == 1:
                (self.cwd / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
                return AgyTurnResult(status="success", response="Broke VALUE", conversation_id=self.conversation_id)
            (self.cwd / "app.py").write_text("VALUE = 10\n", encoding="utf-8")
            return AgyTurnResult(status="success", response="Fixed VALUE=10", conversation_id=self.conversation_id)

    brain = HybridBrain({"api_key_env": "MISSING"})
    verifier = RSIVerifier(repo_root=repo, python_executable=sys.executable, run_pytest=True, run_evals=False, run_resources=False)
    orch = RSIOrchestrator(
        repo_root=repo,
        memory=mem,
        brain=brain,
        config=RSIConfig(
            pipeline_mode="agy_unified",
            max_repair_turns=2,
            cooldown_minutes=0,
            land_user_requests_on_target_branch=False,
        ),
        verifier=verifier,
        session_factory=lambda cwd, **kw: _WarmRepairSession(cwd, **kw),
    )
    try:
        res = await orch.run_upgrade(trigger_source="user_request", user_goal="Bump VALUE to 10")
        assert res["ok"] is True
        assert res["status"] == "ready_to_merge"
        assert len(session_instances) == 1, "Repair must reuse the warm open session!"
        assert session_instances[0].turn_count == 2

        # Verify rsi_inspect_run accurately reports is_active across concurrent runs via active_run_ids()
        r_a = mem.create_rsi_run(slug="act-a", title="A", trigger_source="user_request", proposal={}, status="building")
        r_b = mem.create_rsi_run(slug="act-b", title="B", trigger_source="user_request", proposal={}, status="verifying")
        id_a, id_b = int(r_a["id"]), int(r_b["id"])
        orch._active_runs[id_a] = _ActiveRunHandle(run_id=id_a, title="A", slug="act-a", placeholder={}, task=None, stage="building")
        orch._active_runs[id_b] = _ActiveRunHandle(run_id=id_b, title="B", slug="act-b", placeholder={}, task=None, stage="verifying")
        assert set(orch.active_run_ids()) == {id_a, id_b}

        reg = ToolRegistry()
        register_rsi_tools(reg)
        visible_rsi = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
        assert visible_rsi == {"rsi_run", "rsi_inspect", "rsi_decide", "rsi_backlog"}

        insp_b = await reg.execute(
            "rsi_inspect",
            {"action": "inspect", "run_id": id_b},
            ToolContext(memory=mem, rsi_orchestrator=orch),
        )
        assert insp_b.ok is True
        run_b = json.loads(insp_b.output)["run"]
        assert run_b["is_active"] is True
        assert run_b["active_stage"] == "verifying"
    finally:
        orch._active_runs.clear()
        await brain.close()
        mem.close()


# ---------------------------------------------------------------------------
# 4. Autonomous Error-Clustering (No Transient/Failed-Run Noise) & Disjoint Scout
# ---------------------------------------------------------------------------


async def test_v5_autonomous_error_clustering_and_disjoint_proposal_selection(tmp_path: Path) -> None:
    repo = tmp_path / "auto_repo"
    repo.mkdir()
    mem = MemoryStore(db_path=tmp_path / "v5_auto.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    triggered: list[dict[str, Any]] = []

    class _StubOrch:
        def is_busy(self) -> bool:
            return False

        async def check_budget_and_cooldown(self, **_kw: Any) -> tuple[bool, str]:
            return True, "ok"

        async def start_campaign(self, **kw: Any) -> dict[str, Any]:
            triggered.append(kw)
            return {"ok": True, "campaign_id": 1}

    daemon = AutonomousRSIDaemon(
        repo_root=repo,
        memory=mem,
        orchestrator=_StubOrch(),
        bus=bus,
        state=state,
        config=RSIConfig(autonomous_idle_enabled=True, idle_autonomous_trigger_s=60.0, autonomous_cooldown_minutes=0),
        now_utc_provider=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )
    try:
        await daemon.start()

        # 1. Empty backlog -> idle event does NOT launch speculative fishing campaign
        await bus.publish(Event(topic="sense.idle.threshold", payload={"idle_seconds": 120.0}, source="idle"))
        await bus.drain()
        assert len(triggered) == 0

        # 2. Failed RSI run does NOT recursively enqueue into backlog
        await bus.publish(Event(topic="rsi.run.finished", payload={"run_id": 1, "status": "failed", "error": "compile fail"}, source="rsi"))
        await bus.drain()
        assert len(mem.list_rsi_backlog(status="open")) == 0

        # 3. Transient errors (429/timeout) ignored even if repeated 5x
        for _ in range(5):
            await bus.publish(Event(topic="tool.error", payload={"tool_name": "web_fetch", "error": "HTTP 429 rate limit timeout"}, source="tools"))
        await bus.drain()
        assert len(mem.list_rsi_backlog(status="open")) == 0

        # 4. Deterministic recurring error requires >= 3 occurrences to promote
        for _ in range(2):
            await bus.publish(Event(topic="tool.error", payload={"tool_name": "fs_edit", "error": "KeyError: 'encoding' at line 42"}, source="tools"))
        await bus.drain()
        assert len(mem.list_rsi_backlog(status="open")) == 0

        await bus.publish(Event(topic="tool.error", payload={"tool_name": "fs_edit", "error": "KeyError: 'encoding' at line 99"}, source="tools"))
        await bus.drain()
        open_items = mem.list_rsi_backlog(status="open")
        assert len(open_items) == 1
        assert "fs_edit" in open_items[0]["title"]
    finally:
        await daemon.stop()
        await bus.shutdown()
        mem.close()

    # 5. Python-enforced disjoint files_in_scope selection + exact backlog_id matching
    p1 = RSIProposal(slug="fix-a", title="Fix A", problem_statement="p", user_value="v", proposed_architecture="a", files_in_scope=("core/a.py",), acceptance_criteria=("ok",), backlog_id=10)
    p2 = RSIProposal(slug="fix-a-overlap", title="Overlap A", problem_statement="p", user_value="v", proposed_architecture="a", files_in_scope=("core/a.py", "core/b.py"), acceptance_criteria=("ok",))
    p3 = RSIProposal(slug="fix-c", title="Fix C", problem_statement="p", user_value="v", proposed_architecture="a", files_in_scope=("core/c.py",), acceptance_criteria=("ok",))
    disjoint = select_disjoint_proposals([p1, p2, p3], max_items=5)
    assert [p.slug for p in disjoint] == ["fix-a", "fix-c"]

    matched = match_proposal_backlog_id(
        p3,
        [{"id": 42, "title": "Fix C", "suggested_files": ["core/c.py"]}],
    )
    assert matched.backlog_id == 42
