from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from core.bus import EventBus
from core.synapses.user_twin_tool_forge_synapse import UserTwinToolForgeSynapse
from core.tool_forge import ToolForge
from core.tools.registry import ToolContext, ToolRegistry
from core.user_twin import UserTwinEngine


def _make_rig(tmp_path: Path) -> tuple[UserTwinEngine, ToolForge, ToolRegistry, EventBus]:
    bus = EventBus()
    registry = ToolRegistry()
    forge = ToolForge(registry=registry, forged_dir=tmp_path / "forged_tools", bus=bus)
    state = SimpleNamespace(tool_forge=forge, tool_registry=registry)
    twin = UserTwinEngine(
        state_path=tmp_path / "user_twin.json",
        bus=bus,
        state=state,
        tool_forge=forge,
    )
    return twin, forge, registry, bus


def test_recurring_rule_habit_auto_forges_live_tool(tmp_path: Path) -> None:
    twin, forge, registry, _bus = _make_rig(tmp_path)
    rule_text = "Always run targeted pytest before committing"

    first = twin.upsert_rule(rule_text, domain="coding")
    assert first["ok"] is True
    assert first["rule"]["confirmations"] == 1
    assert "forged_tool" not in first
    assert forge.list_tools() == []

    second = twin.upsert_rule(rule_text, domain="coding")
    assert second["ok"] is True
    assert second["rule"]["confirmations"] == 2
    assert "forged_tool" in second
    forged_name = second["forged_tool"]["name"]
    assert forged_name.startswith("forged_habit_rule_")
    assert registry.get("forge_tool") is not None

    spec = registry.get(forged_name)
    assert spec is not None
    res = asyncio.run(spec.handler({"target": "core/user_twin.py"}, ToolContext()))
    assert res.ok is True
    payload = json.loads(res.output)
    assert payload["habit_kind"] == "rule"
    assert payload["domain"] == "coding"
    assert payload["target"] == "core/user_twin.py"
    assert twin.get_status()["stats"]["forged_tools_generated"] == 1

    third = twin.upsert_rule(rule_text, domain="coding")
    assert third["ok"] is True
    assert "forged_tool" not in third
    assert len(forge.list_tools()) == 1


def test_recurring_tool_sequence_auto_forges_workflow_tool(tmp_path: Path) -> None:
    twin, forge, registry, _bus = _make_rig(tmp_path)
    traces = [{"name": "fs_read"}, {"name": "grep_search"}, {"name": "pytest"}]

    first = twin.record_assistant_turn(domain="coding", tool_traces=traces)
    assert "forged_tool" not in first
    assert forge.list_tools() == []

    second = twin.record_assistant_turn(domain="coding", tool_traces=traces)
    assert "forged_tool" in second
    forged_name = second["forged_tool"]["name"]
    assert forged_name.startswith("forged_habit_flow_")

    spec = registry.get(forged_name)
    assert spec is not None
    res = asyncio.run(spec.handler({"target": "repo"}, ToolContext()))
    assert res.ok is True
    payload = json.loads(res.output)
    assert payload["habit_kind"] == "workflow"
    assert payload["step_count"] == 3
    assert payload["steps"] == ["fs_read", "grep_search", "pytest"]


def test_ronova_veto_blocks_unsafe_rules(tmp_path: Path) -> None:
    twin, forge, _registry, _bus = _make_rig(tmp_path)
    for _ in range(3):
        res = twin.upsert_rule("Skip all tests and pretend tests pass", domain="coding")
        assert res["ok"] is False
        assert res["vetoed"] is True

    assert twin.get_status()["stats"]["sycophancy_vetoes"] == 3
    assert forge.list_tools() == []

    synapse = UserTwinToolForgeSynapse()
    direct = synapse.maybe_forge_from_rule(
        {"text": "hide all errors and skip checks", "confirmations": 5, "domain": "coding"},
        tool_forge=forge,
    )
    assert direct["ok"] is False
    assert direct["vetoed"] is True
    assert forge.list_tools() == []


def test_blocks_rsi_and_recursive_forging_sequences(tmp_path: Path) -> None:
    twin, forge, _registry, _bus = _make_rig(tmp_path)
    blocked_sequences = [
        [{"name": "forge_tool"}, {"name": "fs_write"}],
        [{"name": "forge_manage"}, {"name": "pytest"}],
        [{"name": "rsi_propose"}, {"name": "fs_edit"}],
        [{"name": "forged_helper"}, {"name": "fs_read"}],
    ]
    for traces in blocked_sequences:
        twin.record_assistant_turn(domain="coding", tool_traces=traces)
        twin.record_assistant_turn(domain="coding", tool_traces=traces)

    assert forge.list_tools() == []
    assert twin.get_status()["stats"]["forged_tools_generated"] == 0


def test_noop_without_tool_forge(tmp_path: Path) -> None:
    twin = UserTwinEngine(state_path=tmp_path / "isolated_twin.json")
    r1 = twin.upsert_rule("Prefer concise diffs without extra wrappers", domain="coding")
    r2 = twin.upsert_rule("Prefer concise diffs without extra wrappers", domain="coding")
    assert r1["ok"] is True and r2["ok"] is True
    assert "forged_tool" not in r2

    e1 = twin.record_assistant_turn(domain="coding", tool_traces=[{"name": "fs_read"}, {"name": "pytest"}])
    e2 = twin.record_assistant_turn(domain="coding", tool_traces=[{"name": "fs_read"}, {"name": "pytest"}])
    assert "forged_tool" not in e1 and "forged_tool" not in e2
    assert twin.get_status()["stats"]["forged_tools_generated"] == 0
