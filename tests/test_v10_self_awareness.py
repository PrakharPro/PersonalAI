from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from core.brain import (
    STATIC_SYSTEM_PROMPT,
    _EXPLICIT_TOOL_NAME_RE,
    _TOOL_ACTION_TARGET_RE,
)
from core.governor import ComputeGovernor, register_governor_tools
from core.immune_system import ImmuneSystem, register_immune_tools
from core.learning import ExperienceEngine, register_learning_tools
from core.ouroboros import OuroborosEngine, register_ouroboros_tools
from core.prompt_evolver import PromptEvolverEngine, register_evolver_tools
from core.self_model import build_capabilities_catalog, build_static_capability_manifest
from core.sentinel import CapabilitySentinel, register_sentinel_tools
from core.skills import SkillManager
from core.state import CompanionState
from core.tools.builtins import _VALID_SELF_INSPECT_SECTIONS, register_builtin_tools
from core.tools.registry import ToolContext, ToolRegistry


def test_static_prompt_and_routing_regexes_cover_v5_to_v10() -> None:
    assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri, ")
    assert "<kiri-meta" in STATIC_SYSTEM_PROMPT

    required_prompt_tokens = (
        "fs_read",
        "code_search",
        "shell_exec",
        "python_exec",
        "artifact_publish",
        "checkpoint_manage",
        "memory_search",
        "knowledge_search",
        "recall_search",
        "experience_query",
        "celestia_reason",
        "council_deliberate",
        "arena_stress_test",
        "deep_research",
        "foresight_predict",
        "evolver_status",
        "subagent_spawn",
        "team_run",
        "goal_plan_create",
        "workflow_manage",
        "mission_manage",
        "project_run",
        "rsi_run",
        "app_studio_publish",
        "forge_tool",
        "desktop_agent_run",
        "remote_notify",
        "ouroboros_status",
        "immune_status",
        "governor_status",
        "sentinel_run",
        "routing_analytics",
        "self_inspect",
    )
    for tok in required_prompt_tokens:
        assert tok in STATIC_SYSTEM_PROMPT, f"Missing {tok!r} in STATIC_SYSTEM_PROMPT"

    for explicit_tool in (
        "celestia_reason",
        "council_deliberate",
        "arena_stress_test",
        "ouroboros_run_cycle",
        "immune_heal_now",
        "governor_configure",
        "sentinel_run",
        "forge_tool",
        "mission_manage",
        "recall_clipboard",
        "knowledge_search",
        "workflow_manage",
        "team_run",
        "desktop_agent_run",
        "app_studio_publish",
        "goal_plan_create",
        "routing_analytics",
    ):
        assert _EXPLICIT_TOOL_NAME_RE.search(f"please call {explicit_tool} now"), f"Regex missed {explicit_tool}"

    for phrase in (
        "check ouroboros vitality",
        "run sentinel benchmark",
        "heal immune system",
        "inspect governor status",
        "search recall clipboard",
        "find codebase rag docs",
        "run celestia council",
        "audit evolver playbook",
        "list active missions",
        "check workspace checkpoint",
    ):
        assert _TOOL_ACTION_TARGET_RE.search(phrase), f"Action regex missed {phrase!r}"


def test_self_model_manifest_and_full_v6_v10_catalog() -> None:
    reg = ToolRegistry()
    register_builtin_tools(reg)
    manifest = build_static_capability_manifest(reg, {"agent": {"workspaces": {"main": "C:/secret/path"}}})
    assert manifest.startswith("[CAPABILITIES]")
    assert len(manifest) < 700
    assert "C:/secret/path" not in manifest
    for kw in ("RAG", "Recall", "Celestia", "Ouroboros", "Tool Forge", "Immune", "Governor", "Sentinel", "self_inspect"):
        assert kw in manifest

    catalog = build_capabilities_catalog(reg, {}, ["sense.win32_window"])
    subsystems = catalog["subsystems"]
    expected_v6_v10 = (
        "knowledge_rag",
        "multi_agent_teams",
        "visual_workflows",
        "deep_research",
        "computer_use",
        "tool_forge",
        "experience_graph",
        "autonomous_missions",
        "cognitive_council",
        "workspace_checkpoints",
        "photographic_recall",
        "app_studio",
        "goal_planner",
        "routing_telemetry",
        "remote_bridge",
        "celestia_reasoning",
        "neural_foresight",
        "prompt_evolver",
        "ouroboros_vitality",
    )
    for key in expected_v6_v10:
        assert key in subsystems, f"Missing subsystem {key!r} in build_capabilities_catalog"
        assert subsystems[key]["summary"]


@pytest.mark.asyncio
async def test_self_inspect_vitality_and_celestia_sections_live(tmp_path: Path) -> None:
    assert "vitality" in _VALID_SELF_INSPECT_SECTIONS
    assert "celestia" in _VALID_SELF_INSPECT_SECTIONS

    reg = ToolRegistry()
    register_builtin_tools(reg)

    exp = ExperienceEngine(db_path=tmp_path / "exp.db")
    exp.initialize()
    evolver = PromptEvolverEngine(db_path=tmp_path / "ev.db")
    evolver.initialize()
    immune = ImmuneSystem(ledger_path=tmp_path / "immune.json", data_dir=tmp_path)
    gov = ComputeGovernor(state_path=tmp_path / "gov.json")
    sent = CapabilitySentinel(history_path=tmp_path / "sent.json")
    ouro = OuroborosEngine(cycles_path=tmp_path / "ouro.json", experience_engine=exp, prompt_evolver=evolver, immune_system=immune, sentinel=sent)

    register_learning_tools(reg, exp)
    register_evolver_tools(reg, evolver)
    register_immune_tools(reg, immune)
    register_governor_tools(reg, gov)
    register_sentinel_tools(reg, sent)
    register_ouroboros_tools(reg, ouro)

    try:
        state = CompanionState()
        setattr(state, "experience_engine", exp)
        setattr(state, "prompt_evolver", evolver)
        setattr(state, "immune_system", immune)
        setattr(state, "compute_governor", gov)
        setattr(state, "capability_sentinel", sent)
        setattr(state, "ouroboros_engine", ouro)

        ctx = ToolContext(state=state, registry=reg)

        r_vit = await reg.execute("self_inspect", {"section": "vitality"}, ctx)
        assert r_vit.ok is True
        d_vit = json.loads(r_vit.output)
        assert d_vit["section"] == "vitality"
        engs = d_vit["vitality"]["engines"]
        assert engs["immune_system"]["health_score"] == 100
        assert engs["compute_governor"]["mode"] == "balanced"
        assert engs["prompt_evolver"]["champion_count"] >= 5
        assert engs["ouroboros_engine"]["total_cycles"] == 0
        assert "experience_engine" in engs
        assert "capability_sentinel" in engs

        r_cel = await reg.execute("self_inspect", {"section": "celestia"}, ctx)
        assert r_cel.ok is True
        d_cel = json.loads(r_cel.output)
        assert "celestia" in d_cel and "vitality" in d_cel

        r_all = await reg.execute("self_inspect", {"section": "all"}, ctx)
        assert r_all.ok is True
        d_all = json.loads(r_all.output)
        assert "vitality" in d_all
        assert "ouroboros_vitality" in d_all["capabilities"]["subsystems"]
        assert d_all["capabilities"]["subsystems"]["ouroboros_vitality"]["status"] == "ready"
    finally:
        exp.close()
        evolver.close()


def test_celestia_self_awareness_skill_trigger_and_shortcuts() -> None:
    mgr = SkillManager()
    matched = mgr.match_triggered_skills("what can you do with celestia and ouroboros?")
    slugs = [m["slug"] for m in matched]
    assert "celestia-self-awareness" in slugs
    skill = mgr.read_skill("celestia-self-awareness")
    assert skill is not None
    body = skill["instructions"]
    for shortcut in ("Ctrl+0", "Ctrl+5", "Ctrl+J", "Ctrl+K", "Ctrl+Shift+V", "Alt+Space", "Alt+S"):
        assert shortcut in body, f"Missing shortcut {shortcut!r} in celestia-self-awareness skill"
