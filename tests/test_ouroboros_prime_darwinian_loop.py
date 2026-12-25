from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.celestia_parliament import CelestiaParliamentEngine
from core.memory import MemoryStore
from core.ouroboros import OuroborosEngine
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import HeavenlyPrinciples
from core.tools.registry import ToolRegistry
from core.tools.rsi_tools import register_rsi_tools
from core.web_server import WorkbenchContext, build_workbench_app
from starlette.testclient import TestClient


class _StubOrchestrator:
    def __init__(self, deployer: Any = None) -> None:
        self.deployer = deployer
        self.started_goals: list[str | None] = []
        self._busy = False

    def is_busy(self) -> bool:
        return self._busy

    async def start_background_run(
        self,
        *,
        trigger_source: str = "user_request",
        user_goal: str | None = None,
        thread_id: str = "default",
    ) -> dict[str, Any]:
        self.started_goals.append(user_goal)
        return {"ok": True, "run_id": 77, "goal": user_goal or "self-diagnosis", "trigger_source": trigger_source, "thread_id": thread_id}


class _StubDeployer:
    def __init__(self, memory: MemoryStore, diffs: dict[int, dict[str, Any]]) -> None:
        self._memory = memory
        self._diffs = diffs
        self.merged_ids: list[int] = []

    async def check_merge_preconditions(self, run_id: int) -> dict[str, Any]:
        return {"ok": True, "run_id": run_id}

    async def read_run_diff(self, run_id: int, **_kw: Any) -> dict[str, Any]:
        return dict(self._diffs[run_id])

    async def merge_and_activate(self, run_id: int, **_kw: Any) -> dict[str, Any]:
        self.merged_ids.append(run_id)
        self._memory.update_rsi_run(run_id, status="merged", merge_commit_sha="deadbeef1234")
        return {"ok": True, "run_id": run_id, "merged_sha": "deadbeef1234"}


class _StubArena:
    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self._runs = list(runs)

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._runs[:limit]


def _make_stack(
    tmp_path: Path,
    *,
    memory: MemoryStore | None = None,
    rsi_orchestrator: Any = None,
    rsi_deployer: Any = None,
    arena: Any = None,
    indexer: Any = None,
    user_twin: Any = None,
    auto_merge_verified_rsi: bool = True,
    political_conclave_cooldown_s: float = 1200.0,
    spymaster_alert_cooldown_s: float = 1200.0,
) -> tuple[HeavenlyPrinciples, ShadeConclaveManager, CelestiaParliamentEngine, CelestiaAutonomyEngine, ToolRegistry, EventBus]:
    bus = EventBus()
    reg = ToolRegistry()
    hp = HeavenlyPrinciples(state_path=tmp_path / "shades.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus)
    parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json", event_bus=bus)
    state = SimpleNamespace(active_workspace_path="", trust_mode="full_auto")
    auto = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        tool_registry=reg,
        bus=bus,
        state=state,
        memory=memory,
        rsi_orchestrator=rsi_orchestrator,
        rsi_deployer=rsi_deployer,
        simulation_arena=arena,
        indexer=indexer,
        user_twin=user_twin,
        repo_root=tmp_path,
        auto_merge_verified_rsi=auto_merge_verified_rsi,
        political_conclave_cooldown_s=political_conclave_cooldown_s,
        spymaster_alert_cooldown_s=spymaster_alert_cooldown_s,
    )
    register_shades_tools(reg, hp, conclave, autonomy=auto, parliament=parliament)
    register_rsi_tools(reg)
    return hp, conclave, parliament, auto, reg, bus


@pytest.mark.asyncio
async def test_autonomy_tool_ctx_wires_rsi_memory_and_repo_root_fallback(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    try:
        stub_deployer = _StubDeployer(mem, {})
        stub_orch = _StubOrchestrator(deployer=stub_deployer)
        hp, _conclave, _parl, auto, reg, _bus = _make_stack(
            tmp_path,
            memory=mem,
            rsi_orchestrator=stub_orch,
            rsi_deployer=stub_deployer,
        )

        # Even with empty active_workspace_path on state, _build_tool_ctx wires memory, rsi_orchestrator,
        # rsi_deployer, and falls back active_workspace_path to repo_root!
        ctx = auto._build_tool_ctx()
        assert ctx.memory is mem
        assert ctx.rsi_orchestrator is stub_orch
        assert ctx.rsi_deployer is stub_deployer
        assert Path(ctx.active_workspace_path).resolve() == tmp_path.resolve()

        # Logos (reason) has rsi_backlog & rsi_inspect wired through scoped registry
        logos_reg = hp.build_scoped_registry("reason", reg, execution_source="autonomous_pulse")
        add_res = await logos_reg.execute(
            "rsi_backlog",
            {
                "action": "add",
                "title": "Fix WAL checkpoint stall in core/immune_system.py",
                "problem_statement": "Immune WAL verification false-green under busy lock.",
                "priority": 8,
                "suggested_files": ["core/immune_system.py"],
            },
            ctx,
        )
        assert add_res.ok is True, add_res.output
        assert "unavailable" not in add_res.output.lower()
        open_items = mem.list_rsi_backlog(status="open")
        assert len(open_items) == 1
        assert "WAL checkpoint stall" in open_items[0]["title"]

        # Naberius (life) can launch rsi_run without hitting 'unavailable'
        life_reg = hp.build_scoped_registry("life", reg, execution_source="autonomous_pulse")
        run_res = await life_reg.execute(
            "rsi_run",
            {"goal": "Harden WAL check in core/immune_system.py", "max_upgrades": 1},
            ctx,
        )
        assert run_res.ok is True, run_res.output
        assert "unavailable" not in run_res.output.lower()
        assert stub_orch.started_goals == ["Harden WAL check in core/immune_system.py"]

        # Ronova (death), Asmoday (space), and Gremory (economy) can inspect RSI runs
        for sid in ("death", "space", "economy"):
            s_reg = hp.build_scoped_registry(sid, reg, execution_source="autonomous_pulse")
            insp = await s_reg.execute("rsi_inspect", {"action": "list"}, ctx)
            assert insp.ok is True, f"{sid} failed rsi_inspect: {insp.output}"
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_darwinian_signals_outrank_gossip_and_spymaster_cooldown_stops_60s_loop(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    try:
        # Seed open RSI backlog item + ready_to_merge RSI run + Arena VULNERABLE finding
        mem.upsert_rsi_backlog_item(
            fingerprint="fp_wal_fix",
            title="Harden WAL verifier in core/immune_system.py",
            problem_statement="WAL verifier skips busy timeout checks.",
            source="arena_probe",
            priority=8,
            suggested_files=["core/immune_system.py"],
        )
        ready_run = mem.create_rsi_run(
            slug="harden-wal",
            title="Harden WAL verifier",
            trigger_source="self_diagnosis",
            proposal={"goal": "Harden WAL verifier"},
            branch_name="rsi/harden-wal",
            base_sha="abc1234",
            status="ready_to_merge",
        )
        mem.update_rsi_run(ready_run["id"], verification={"all_passed": True, "summary": "pytest 12 passed"})
        arena = _StubArena(
            [
                {
                    "id": "ar_001",
                    "target": "core/token_optimizer.py",
                    "verdict": "VULNERABLE",
                    "probe_passed": False,
                    "vulnerabilities": ["Unbounded cache growth under bursty keys"],
                }
            ]
        )
        indexer = SimpleNamespace(get_status=lambda: {"total_chunks": 0, "total_files": 0})
        user_twin = SimpleNamespace(get_status=lambda: {"survival_rate": 0.6, "stats": {"user_corrections": 2, "clean_wins": 3}})

        hp, _conclave, _parl, auto, _reg, _bus = _make_stack(
            tmp_path,
            memory=mem,
            rsi_orchestrator=_StubOrchestrator(),
            arena=arena,
            indexer=indexer,
            user_twin=user_twin,
            spymaster_alert_cooldown_s=1200.0,
        )

        # Simulate live heavy usage across peers: median is 1,300K, Logos is sub-median at 600K,
        # while Naberius is a genuine statistical outlier at 2,500K (>= 1.8x median)!
        burns = {
            "reason": 600_000,   # sub-median -> MUST NOT trigger spymaster_oligarch_alert
            "space": 1_200_000,
            "time": 1_300_000,   # median
            "death": 1_400_000,
            "life": 2_500_000,   # true outlier (> 1.8 * 1.3M = 2.34M)
        }
        for sid, tok in burns.items():
            hp.record_shade_token_usage(
                sid,
                input_tokens=tok,
                cached_tokens=0,
                output_tokens=0,
                execution_source="autonomous_pulse",
                task="Stress",
            )

        sigs = auto.collect_domain_signals()

        # Verify Darwinian signals are emitted with high priority (74-90)
        death_by_kind = {s["kind"]: s for s in sigs["death"]}
        life_by_kind = {s["kind"]: s for s in sigs["life"]}
        reason_by_kind = {s["kind"]: s for s in sigs["reason"]}
        space_by_kind = {s["kind"]: s for s in sigs["space"]}
        time_by_kind = {s["kind"]: s for s in sigs["time"]}
        econ_by_kind = {s["kind"]: s for s in sigs["economy"]}

        assert death_by_kind["rsi_review_gate"]["score"] == 96
        assert death_by_kind["rsi_review_gate"]["run_id"] == ready_run["id"]
        assert death_by_kind["user_twin_friction_autopsy"]["score"] == 92
        assert life_by_kind["execute_open_rsi_upgrade"]["score"] == 95
        assert reason_by_kind["architect_rsi_from_arena_or_fault"]["score"] == 94
        assert space_by_kind["verify_workspace_and_rsi_diff"]["score"] == 89
        assert time_by_kind["self_rag_bootstrap"]["score"] == 86
        assert econ_by_kind["audit_rsi_token_roi"]["score"] == 88

        # Verify spymaster_oligarch_alert NEVER fires on sub-median Logos (600K vs 1.3M median),
        # DOES fire on true outlier Naberius (2.5M), and scores <= 44 (strictly below Darwinian work!)
        spy_alerts = [s for s in sigs["economy"] if s["kind"] == "spymaster_oligarch_alert"]
        assert len(spy_alerts) == 1
        assert spy_alerts[0]["target_shade_id"] == "life"
        assert spy_alerts[0]["score"] <= 44
        assert econ_by_kind["audit_rsi_token_roi"]["score"] > spy_alerts[0]["score"]

        # Running Gremory's pulse stamps the 20-minute per-target spymaster cooldown -> stops 60s repeat spam!
        res = await auto.run_shade_autonomy_tick(
            force=True,
            shade_id="economy",
            runner=lambda *_a: '<shade-stance stance="accept"/>Audited RSI ROI and logged dossier.',
        )
        assert res["ok"] is True
        sigs_after = auto.collect_domain_signals()
        spy_after = [s for s in sigs_after["economy"] if s["kind"] == "spymaster_oligarch_alert"]
        assert spy_after == []
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_idle_conclave_sleeps_at_zero_tokens_and_prioritizes_rsi_war_rooms(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    try:
        hp, conclave, _parl, auto, _reg, _bus = _make_stack(
            tmp_path,
            memory=mem,
            political_conclave_cooldown_s=1200.0,
        )

        # 1. Clean idle stack (no backlog, no ready RSI runs, no open blackboard, no rivalry):
        #    non-forced autonomous conclave MUST sleep at 0 tokens instead of running idle_reflection!
        called = {"count": 0}

        def _counting_runner(sid: str, *_a: Any) -> str:
            called["count"] += 1
            return f'<shade-stance stance="accept"/>Note from {sid}.'

        # Mark periodic arch scout cooldown active so system is genuinely quiet
        auto._last_arch_scout_mono = 1e18
        idle_res = await auto.run_autonomous_conclave_tick(force=False, runner=_counting_runner)
        assert idle_res["ok"] is True
        assert idle_res["skipped"] is True
        assert idle_res["reason"] == "quiet_work_focus"
        assert idle_res.get("tokens_burned") == 0
        assert called["count"] == 0

        # 2. Rivalry friction is rate-limited by political_conclave_cooldown_s + Earn-Your-Drama!
        with hp._lock:
            hp._shades["life"]["bonds"]["economy"] = -75
            hp._shades["economy"]["bonds"]["life"] = -75
            hp._persist_locked()

        first_riv = await auto.run_autonomous_conclave_tick(force=False, runner=_counting_runner)
        assert first_riv["ok"] is True and first_riv["skipped"] is False
        assert first_riv["event_kind"] == "rivalry_friction"

        # Immediately trying again MUST sleep at 0 tokens (cooldown active + 0 work pulses since political conclave)!
        before_cnt = called["count"]
        second_riv = await auto.run_autonomous_conclave_tick(force=False, runner=_counting_runner)
        assert second_riv["ok"] is True
        assert second_riv["skipped"] is True
        assert second_riv["reason"] == "quiet_work_focus"
        assert called["count"] == before_cnt

        # 3. Seeding a ready_to_merge RSI run immediately convenes an rsi_merge_tribunal war-room
        #    with The Heavenly Principles in the room (bypassing political cooldown)!
        mem.create_rsi_run(
            slug="fast-cache-trim",
            title="Bound cache size in core/token_optimizer.py",
            trigger_source="self_diagnosis",
            proposal={"goal": "Bound cache size"},
            branch_name="rsi/fast-cache-trim",
            base_sha="abc1234",
            status="ready_to_merge",
        )
        war_res = await auto.run_autonomous_conclave_tick(force=False, runner=_counting_runner)
        assert war_res["ok"] is True and war_res["skipped"] is False
        assert war_res["event_kind"] == "rsi_merge_tribunal"
        mtg = conclave.get_meeting(war_res["meeting_id"])
        assert mtg is not None
        assert "heavenly_principles" in (mtg.get("attendees") or [])
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_royal_merge_tribunal_and_evolutionary_fitness_rewards(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    try:
        # Create two ready_to_merge runs:
        #   - Run 1: Bloated / restricted (touches launcher.py and >350 LOC) -> Gremory anti-bloat gate HOLDS it
        #   - Run 2: Clean & bounded (2 files, +12 LOC in core/) -> Royal Merge Tribunal MERGES it!
        bloated_run = mem.create_rsi_run(
            slug="bloated-rewrite",
            title="Massive risky rewrite touching launcher.py",
            trigger_source="self_diagnosis",
            proposal={"goal": "Massive risky rewrite"},
            branch_name="rsi/bloated-rewrite",
            base_sha="abc1234",
            status="ready_to_merge",
        )
        mem.update_rsi_run(bloated_run["id"], verification={"all_passed": True, "summary": "ok"})
        clean_run = mem.create_rsi_run(
            slug="lean-fix",
            title="Fix edge-case bounds in core/token_optimizer.py",
            trigger_source="self_diagnosis",
            proposal={"goal": "Fix edge-case bounds"},
            branch_name="rsi/lean-fix",
            base_sha="abc1234",
            status="ready_to_merge",
        )
        mem.update_rsi_run(clean_run["id"], verification={"all_passed": True, "summary": "pytest 15 passed"})

        big_diff = "\n".join(f"+line_{i}" for i in range(400))
        small_diff = "+++ b/core/token_optimizer.py\n+max_entries = 256\n+return min(limit, max_entries)\n"
        deployer = _StubDeployer(
            mem,
            diffs={
                bloated_run["id"]: {
                    "changed_files": ["launcher.py", "core/brain.py"],
                    "diff": big_diff,
                },
                clean_run["id"]: {
                    "changed_files": ["core/token_optimizer.py", "tests/test_token_optimizer.py"],
                    "diff": small_diff,
                },
            },
        )
        orch = _StubOrchestrator(deployer=deployer)
        hp, _conclave, parl, auto, _reg, bus = _make_stack(
            tmp_path,
            memory=mem,
            rsi_orchestrator=orch,
            rsi_deployer=deployer,
            auto_merge_verified_rsi=True,
        )

        # Lower initial Merit/Credibility below 100 so boosts & penalties are cleanly observable
        with hp._lock:
            hp._shades["life"]["merit_score"] = 60
            hp._shades["reason"]["merit_score"] = 60
            hp._shades["death"]["merit_score"] = 60
            hp._shades["economy"]["merit_score"] = 60
            hp._persist_locked()
        with parl._lock:
            parl._ensure_political_profile_locked("life")["credibility"] = 70
            parl._ensure_political_profile_locked("reason")["credibility"] = 70
            parl._persist_locked()

        # Run Sovereign Oversight -> Phase 3d Royal Merge Tribunal
        report = await auto.run_sovereign_oversight_cycle(trigger="test_tribunal")
        tribunal = report.get("rsi_tribunal") or []
        by_id = {t["run_id"]: t for t in tribunal}

        # Bloated run held by Gremory; clean run merged by Royal Assent!
        assert by_id[bloated_run["id"]]["decision"] == "held_by_gremory_anti_bloat"
        assert by_id[clean_run["id"]]["decision"] == "merged_by_royal_assent"
        assert deployer.merged_ids == [clean_run["id"]]
        assert mem.get_rsi_run(clean_run["id"])["status"] == "merged"
        assert mem.get_rsi_run(bloated_run["id"])["status"] == "ready_to_merge"

        # Verify Gremory & builders gained Merit/Credibility from real engineering outcomes
        assert hp.get_shade("economy")["merit_score"] > 60
        assert hp.get_shade("life")["merit_score"] > 60
        assert hp.get_shade("reason")["merit_score"] > 60
        assert parl._political_profiles["life"]["credibility"] > 70

        # Simulate a FAILED RSI run on the EventBus -> penalizes builder, rewards Ronova, NEVER adds backlog churn!
        backlog_before = len(mem.list_rsi_backlog(status="open"))
        life_merit_before = hp.get_shade("life")["merit_score"]
        death_merit_before = hp.get_shade("death")["merit_score"]
        await bus.publish(
            Event(
                topic="rsi.run.finished",
                payload={"run_id": 999, "title": "Sloppy broken patch", "status": "failed"},
                source="rsi_orchestrator",
            )
        )
        await bus.drain()
        assert hp.get_shade("life")["merit_score"] < life_merit_before
        assert hp.get_shade("death")["merit_score"] > death_merit_before
        assert len(mem.list_rsi_backlog(status="open")) == backlog_before

        # Simulate Arena VULNERABLE event on bus -> rewards Ronova
        death_merit_mid = hp.get_shade("death")["merit_score"]
        await bus.publish(
            Event(
                topic="celestia.arena.finished",
                payload={"target": "core/steward.py", "verdict": "VULNERABLE", "probe_passed": False},
                source="celestia_arena",
            )
        )
        await bus.drain()
        assert hp.get_shade("death")["merit_score"] > death_merit_mid

        # Verify OuroborosEngine Phase 5 bridges Arena VULNERABLE findings into rsi_backlog & renders rsi_backlog.md
        arena_stub = _StubArena(
            [
                {
                    "id": "ar_900",
                    "target": "core/steward.py",
                    "verdict": "VULNERABLE",
                    "probe_passed": False,
                    "vulnerabilities": ["Unhandled permission error during quarantine"],
                }
            ]
        )
        ouro = OuroborosEngine(
            cycles_path=tmp_path / "ouroboros_cycles.json",
            memory_store=mem,
            simulation_arena=arena_stub,
            repo_root=tmp_path,
        )
        cyc = await ouro.run_cycle(trigger="test_darwinian")
        assert cyc["ok"] is True
        p5 = cyc["phases"]["darwinian_backlog_sync"]
        assert p5["backlog_enqueued"] >= 1
        bl_items = mem.list_rsi_backlog(status="open")
        assert any("core/steward.py" in it["title"] for it in bl_items)
        assert (tmp_path / "rsi_backlog.md").is_file()
    finally:
        mem.close()


def test_ouroboros_overview_api_surfaces_darwinian_telemetry(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    try:
        mem.upsert_rsi_backlog_item(
            fingerprint="fp_api_check",
            title="Optimize token cache eviction",
            problem_statement="Trim stale keys.",
            source="code_audit",
            priority=7,
        )
        mem.create_rsi_run(
            slug="opt-cache",
            title="Optimize token cache eviction",
            trigger_source="self_diagnosis",
            proposal={"goal": "Optimize cache"},
            branch_name="rsi/opt-cache",
            base_sha="abc1234",
            status="ready_to_merge",
        )
        arena = _StubArena(
            [
                {
                    "id": "ar_api",
                    "target": "core/brain.py",
                    "verdict": "HARDENED",
                    "probe_passed": True,
                    "confidence": 92,
                }
            ]
        )
        bus = EventBus()
        state = SimpleNamespace(active_workspace_path="", trust_mode="full_auto")
        wctx = WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            tools=ToolRegistry(),
            simulation_arena=arena,
            repo_root=tmp_path,
        )
        app = build_workbench_app(wctx)
        client = TestClient(app)
        resp = client.get("/api/ouroboros/overview")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        darw = data.get("darwinian") or {}
        assert darw["open_backlog_count"] == 1
        assert len(darw["open_backlog"]) == 1
        assert len(darw["recent_rsi_runs"]) == 1
        assert len(darw["recent_arena"]) == 1
        assert darw["recent_arena"][0]["verdict"] == "HARDENED"
        assert darw["auto_merge_verified_rsi"] is True
    finally:
        mem.close()
