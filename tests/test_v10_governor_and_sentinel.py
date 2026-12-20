from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.governor import ComputeGovernor, register_governor_tools
from core.learning import ExperienceEngine
from core.memory import HashingEmbedder, MemoryStore
from core.prompt_evolver import PromptEvolverEngine
from core.sentinel import CapabilitySentinel, register_sentinel_tools
from core.tools.builtins import register_builtin_tools
from core.tools.fs_tools import register_fs_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.shell_tools import register_shell_tools


# ---------------------------------------------------------------------------
# 1. ComputeGovernor: Modes, Budget Shift, Rate-Limit Shield, Survival & Cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compute_governor_modes_budget_shield_cache_and_tools(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    mode_events: list[dict[str, Any]] = []
    bus.subscribe("governor.mode.changed", lambda ev: mode_events.append(dict(ev.payload)))

    state_path = tmp_path / "governor_state.json"
    gov = ComputeGovernor(state_path=state_path, bus=bus)
    reg = ToolRegistry()
    register_governor_tools(reg, gov)
    ctx = ToolContext(registry=reg, bus=bus)

    # 1) Balanced mode: interactive -> agent, background near 80% budget -> local ollama
    r_int = gov.select_execution_tier("interactive", available_providers=["gemini", "deepseek", "ollama"], daily_spend_usd=1.0)
    assert r_int["tier"] == "agent" and r_int["provider"] == "gemini" and r_int["survival_active"] is False

    r_bg_near = gov.select_execution_tier("ouroboros", available_providers=["gemini", "deepseek", "ollama"], daily_spend_usd=4.2)
    assert r_bg_near["tier"] == "local" and r_bg_near["provider"] == "ollama"

    # 2) Rate-limit shield routes around exhausted provider -> survival_offline when ALL cloud exhausted
    gov.record_rate_limit("gemini", retry_after_s=120.0, reason="429 quota")
    assert gov.is_provider_available("gemini") is False
    r_reroute = gov.select_execution_tier("interactive", available_providers=["gemini", "deepseek", "ollama"])
    assert r_reroute["provider"] == "deepseek"
    assert r_reroute["survival_active"] is False

    gov.record_rate_limit("deepseek", retry_after_s=120.0, reason="429 quota")
    r_surv = gov.select_execution_tier("interactive", available_providers=["gemini", "deepseek", "ollama"])
    assert r_surv["survival_active"] is True
    assert r_surv["tier"] == "local" and r_surv["provider"] == "ollama"

    # Clear rate limits & test apex / eco / survival_offline modes
    gov.clear_rate_limit("gemini")
    gov.clear_rate_limit("deepseek")
    assert gov.configure(mode="apex")["mode"] == "apex"
    assert gov.select_execution_tier("interactive", available_providers=["gemini", "ollama"])["tier"] == "deep"

    assert gov.configure(mode="eco")["mode"] == "eco"
    assert gov.select_execution_tier("mission", available_providers=["gemini", "ollama"])["provider"] == "ollama"
    assert gov.select_execution_tier("interactive", available_providers=["gemini", "deepseek"])["provider"] == "deepseek"

    # 3) LRU TTL Response Cache hits & savings
    assert gov.cache_get("k1") is None
    gov.cache_set("k1", {"answer": 42}, ttl_s=60.0, est_cost_saved_usd=0.01)
    assert gov.cache_get("k1") == {"answer": 42}
    st = gov.get_status()
    assert st["cache"]["hits"] == 1 and st["cache"]["misses"] == 1 and st["cache"]["est_usd_saved"] >= 0.01

    # 4) Persistence across reload + tools
    r_cfg = await reg.execute("governor_configure", {"mode": "survival_offline", "daily_budget_usd": 2.5}, ctx)
    assert r_cfg.ok
    gov2 = ComputeGovernor(state_path=state_path)
    assert gov2.mode == "survival_offline"
    assert gov2.daily_budget_usd == 2.5

    r_st = await reg.execute("governor_status", {}, ctx)
    assert r_st.ok and json.loads(r_st.output)["survival_active"] is True

    await bus.drain()
    assert len(mode_events) >= 3
    await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. CapabilitySentinel: 6 Live Probes, Composite IQ Score, Regression & Trend
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capability_sentinel_probes_regression_detection_and_tools(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    sent_events: list[dict[str, Any]] = []
    bus.subscribe("sentinel.run.finished", lambda ev: sent_events.append(dict(ev.payload)))

    mem = MemoryStore(db_path=tmp_path / "mem.db", embedder=HashingEmbedder(dim=128))
    mem.initialize()
    exp = ExperienceEngine(db_path=tmp_path / "exp.db")
    exp.initialize()
    evo = PromptEvolverEngine(db_path=tmp_path / "evo.db")
    evo.initialize()

    reg = ToolRegistry()
    register_builtin_tools(reg)
    register_fs_tools(reg)
    register_shell_tools(reg)

    class _FakeImmune:
        def check_health(self) -> dict[str, Any]:
            return {"health_score": 96.0, "ok": True}

    sentinel = CapabilitySentinel(history_path=tmp_path / "sentinel_history.json", bus=bus)
    register_sentinel_tools(reg, sentinel)

    try:
        # 1) Full healthy run across all 6 live probes -> score >= 95, no regression
        res1 = await sentinel.run_suite(
            memory_store=mem,
            experience_engine=exp,
            prompt_evolver=evo,
            tool_registry=reg,
            immune_system=_FakeImmune(),
            bus=bus,
        )
        assert res1["total"] == 6
        assert res1["passed"] == 6
        assert res1["regression_detected"] is False
        assert res1["score"] >= 95.0

        # 2) Simulated regression (empty tool registry missing core tools) -> regression_detected=True & delta < -5
        empty_reg = ToolRegistry()
        res2 = await sentinel.run_suite(
            memory_store=mem,
            experience_engine=exp,
            prompt_evolver=evo,
            tool_registry=empty_reg,
            immune_system=_FakeImmune(),
            bus=bus,
        )
        assert res2["failed"] >= 1
        assert res2["regression_detected"] is True
        assert res2["delta_score"] <= -5.0

        # 3) Persistent history & trend + tools
        sentinel2 = CapabilitySentinel(history_path=tmp_path / "sentinel_history.json")
        hist = sentinel2.get_history()
        assert len(hist["runs"]) == 2
        assert len(hist["trend"]) == 2

        ctx = ToolContext(memory=mem, registry=reg, bus=bus)
        r_tool_run = await reg.execute("sentinel_run", {}, ctx)
        assert r_tool_run.ok and json.loads(r_tool_run.output)["passed"] == 6
        r_tool_hist = await reg.execute("sentinel_history", {"limit": 10}, ctx)
        assert r_tool_hist.ok and len(json.loads(r_tool_hist.output)["runs"]) == 3

        await bus.drain()
        assert len(sent_events) >= 3
    finally:
        mem.close()
        exp.close()
        evo.close()
        await bus.shutdown()
