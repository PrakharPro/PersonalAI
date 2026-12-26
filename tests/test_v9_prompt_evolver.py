from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.learning import ExperienceEngine
from core.prompt_evolver import EVOLVER_DOMAINS, PromptEvolverEngine, register_evolver_tools
from core.router_intel import RoutingTelemetryEngine
from core.tools.registry import ToolContext, ToolRegistry
from core.user_twin import UserTwinEngine


@pytest.mark.asyncio
async def test_prompt_evolver_seeding_evolution_monotonic_guard_rollback_and_tools(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    evolved_events: list[dict[str, Any]] = []
    bus.subscribe("evolver.domain.evolved", lambda ev: evolved_events.append(dict(ev.payload)))

    exp = ExperienceEngine(db_path=tmp_path / "exp.db")
    exp.initialize()
    exp.record_error_fix(
        error_signature="CRLF_CORRUPTION",
        winning_fix="Always preserve exact Windows CRLF line endings when editing files with fs_edit",
        tool_name="fs_edit",
    )
    exp.record_error_fix(
        error_signature="PS_HANG",
        winning_fix="Use base64 stdin loop with explicit flush in persistent PowerShell sessions",
        tool_name="shell_exec",
    )

    tele = RoutingTelemetryEngine(db_path=tmp_path / "tele.db")
    tele.initialize()
    tele.record_turn("deepseek", "deepseek-chat", task_kind="coding", total_ms=9200.0, ok=False)

    evolver = PromptEvolverEngine(db_path=tmp_path / "evo.db", bus=bus)
    evolver.initialize()
    twin = UserTwinEngine(state_path=tmp_path / "twin.json", bus=bus)
    reg = ToolRegistry()
    register_evolver_tools(reg, evolver, user_twin=twin)
    ctx = ToolContext(registry=reg, bus=bus)

    try:
        # 1) All 5 Gen-0 champions are seeded cleanly
        status0 = evolver.get_status()
        assert {c["domain"] for c in status0["champions"]} == set(EVOLVER_DOMAINS)
        assert all(c["generation"] == 0 for c in status0["champions"])

        gen0_coding = evolver.get_champion("coding")
        assert evolver.get_active_directive("coding") == gen0_coding["prompt_text"]

        # 2) Evolve "coding" pulling real ExperienceEngine fixes -> promotes higher-fitness Gen-1!
        res_up = await evolver.evolve_domain(
            "coding",
            experience_engine=exp,
            telemetry_engine=tele,
            bus=bus,
        )
        assert res_up["ok"] is True
        assert res_up["lessons_used"] >= 2
        assert res_up["promoted"] is True
        assert res_up["delta_score"] > 0
        gen1_coding = evolver.get_champion("coding")
        assert gen1_coding["generation"] == 1
        assert gen1_coding["parent_id"] == gen0_coding["id"]
        assert evolver.get_active_directive("coding") == gen1_coding["prompt_text"]

        # 3) Monotonic no-regression guard: lower-scoring challengers MUST NOT replace active Champion
        res_no_reg = await evolver.evolve_domain(
            "coding",
            mutator_fn=lambda *_a: [{"prompt_text": "bad", "mutation_notes": "weak challenger"}],
            judge_fn=lambda text, *_a: (10.0 if text == "bad" else 90.0),
            bus=bus,
        )
        assert res_no_reg["ok"] is True
        assert res_no_reg["promoted"] is False
        assert evolver.get_champion("coding")["id"] == gen1_coding["id"]

        # 4) Rollback restores Gen-0 parent cleanly
        rb = evolver.rollback_domain("coding")
        assert rb["ok"] is True
        assert rb["champion"]["id"] == gen0_coding["id"]
        assert evolver.get_champion("coding")["generation"] == 0

        # 5) Tool interface: evolver_status & evolver_run
        r_st = await reg.execute("evolver_status", {}, ctx)
        assert r_st.ok
        st_data = json.loads(r_st.output)
        assert st_data["total_generations"] >= 7
        assert len(st_data["recent_runs"]) >= 3

        r_run = await reg.execute("evolver_run", {"action": "evolve", "domain": "debugging"}, ctx)
        assert r_run.ok
        assert json.loads(r_run.output)["domain"] == "debugging"

        await bus.drain()
        assert len(evolved_events) >= 3
    finally:
        evolver.close()
        exp.close()
        tele.close()
        await bus.shutdown()
