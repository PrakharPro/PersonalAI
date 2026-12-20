from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.learning import ExperienceEngine
from core.ouroboros import OuroborosEngine, register_ouroboros_tools
from core.prompt_evolver import PromptEvolverEngine
from core.recall import TemporalRecallEngine
from core.skills import SkillManager
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


@pytest.mark.asyncio
async def test_ouroboros_four_phase_metabolism_skill_synthesis_and_tools(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    progress_events: list[dict[str, Any]] = []
    finished_events: list[dict[str, Any]] = []
    bus.subscribe("ouroboros.cycle.progress", lambda ev: progress_events.append(dict(ev.payload)))
    bus.subscribe("ouroboros.cycle.finished", lambda ev: finished_events.append(dict(ev.payload)))

    recall = TemporalRecallEngine(db_path=tmp_path / "recall.db", bus=bus)
    exp = ExperienceEngine(db_path=tmp_path / "exp.db", bus=bus)
    evolver = PromptEvolverEngine(db_path=tmp_path / "evolver.db", bus=bus)
    skills = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")

    try:
        # Seed recall activity, a learned fix, and a proven playbook with success_count >= 2
        recall.record_snapshot("window", "Editing core/brain.py", app_name="Code.exe", window_title="brain.py")
        recall.record_snapshot("browser", "FastAPI docs", app_name="msedge.exe", url="https://fastapi.tiangolo.com/tutorial/")
        exp.record_error_fix(
            "sqlite3.OperationalError: database is locked",
            "Enable WAL mode and busy_timeout",
            tool_name="shell_exec",
            workspace_scope="PersonalAI",
        )
        exp.record_playbook(
            "Release Smoke Verification",
            "release smoke, pre-push check",
            ["Run compileall across core/", "Run targeted pytest suite", "Verify git status clean"],
            summary="Standard pre-release smoke SOP.",
            workspace_scope="PersonalAI",
        )
        # Second recording increments success_count to 2 -> qualifies for auto SKILL.md synthesis!
        exp.record_playbook(
            "Release Smoke Verification",
            "release smoke, pre-push check",
            ["Run compileall across core/", "Run targeted pytest suite", "Verify git status clean"],
            summary="Standard pre-release smoke SOP.",
            workspace_scope="PersonalAI",
        )

        class _FakeImmune:
            async def auto_heal(self, **_kw: Any) -> dict[str, Any]:
                return {"healed_count": 2, "actions": ["wal_checkpoint", "cleaned_stale_tmp"]}

        class _FakeSentinel:
            def __init__(self, regress: bool = False) -> None:
                self.regress = regress

            async def run_suite(self) -> dict[str, Any]:
                return {"overall_score": 62.0 if self.regress else 96.5, "regression_detected": self.regress}

        cycles_path = tmp_path / "ouroboros_cycles.json"
        ouro = OuroborosEngine(
            cycles_path=cycles_path,
            bus=bus,
            recall_engine=recall,
            experience_engine=exp,
            prompt_evolver=evolver,
            skill_manager=skills,
            immune_system=_FakeImmune(),
            sentinel=_FakeSentinel(regress=False),
        )

        # 1. Run full 4-phase cycle
        c1 = await ouro.run_cycle(trigger="manual")
        await bus.drain()

        assert c1["ok"] is True
        assert c1["facts_linked"] >= 2
        assert c1["issues_healed"] == 2
        assert c1["sentinel_score"] == 96.5
        assert c1["regression_detected"] is False
        assert len(c1["skills_synthesized"]) == 1
        synth_slug = c1["skills_synthesized"][0]
        # Verify real SKILL.md was synthesized on disk!
        loaded_skill = skills.read_skill(synth_slug)
        assert loaded_skill is not None
        assert "Release Smoke Verification" in loaded_skill["instructions"]

        # Live EventBus phases emitted
        seen_phases = {p["phase"] for p in progress_events}
        assert {"digest", "evolve", "synthesize", "heal_and_verify"} <= seen_phases
        assert len(finished_events) == 1

        # 2. Second cycle is idempotent on SKILL.md synthesis (does not duplicate already-synthesized skill)
        c2 = await ouro.run_cycle(trigger="idle")
        assert c2["skills_synthesized"] == []

        # 3. Persistence across reload + configure()
        ouro.configure(enabled=False, cadence_s=900.0)
        ouro2 = OuroborosEngine(cycles_path=cycles_path)
        st2 = ouro2.get_status()
        assert st2["enabled"] is False
        assert st2["cadence_s"] == 900.0
        assert st2["total_cycles"] == 2
        assert st2["cumulative"]["skills_synthesized"] == 1
        assert st2["cumulative"]["issues_healed"] == 4

        # 4. Automatic prompt rollback when Sentinel detects regression right after promotion!
        rolled_back_calls: list[str] = []

        class _MockEvolver:
            def evolve_domain(self, domain: str, **_kw: Any) -> dict[str, Any]:
                return {"domain": domain, "promoted": True, "fitness": 88.0}

            def rollback_domain(self, domain: str, **_kw: Any) -> dict[str, Any]:
                rolled_back_calls.append(domain)
                return {"ok": True, "domain": domain}

        ouro_rb = OuroborosEngine(
            cycles_path=tmp_path / "ouro_rb.json",
            bus=bus,
            experience_engine=exp,
            prompt_evolver=_MockEvolver(),
            sentinel=_FakeSentinel(regress=True),
        )
        c_rb = await ouro_rb.run_cycle(trigger="scheduled")
        assert c_rb["regression_detected"] is True
        assert len(c_rb["domains_evolved"]) >= 1
        assert c_rb["rolled_back_domains"] == c_rb["domains_evolved"]
        assert rolled_back_calls == c_rb["domains_evolved"]

        # 5. Tools: ouroboros_status & ouroboros_run_cycle
        reg = ToolRegistry()
        register_ouroboros_tools(reg, ouro)
        assert reg.resolve_tier("ouroboros_status", {}) == ToolTier.READ_ONLY
        assert reg.resolve_tier("ouroboros_run_cycle", {}) == ToolTier.SAFE_WRITE

        tctx = ToolContext(registry=reg)
        r_st = await reg.execute("ouroboros_status", {}, tctx)
        assert r_st.ok
        assert json.loads(r_st.output)["status"]["total_cycles"] == 2

        r_run = await reg.execute("ouroboros_run_cycle", {"trigger": "manual"}, tctx)
        assert r_run.ok
        assert json.loads(r_run.output)["ok"] is True
    finally:
        recall.close()
        exp.close()
        evolver.close()
        await bus.shutdown()
