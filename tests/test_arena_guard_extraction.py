from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from core import shades as shades_mod
from core.security import arena_guard
from core.security.arena_guard import (
    ArenaAccessDecision,
    ScopedToolRegistry,
    SovereignToolRegistry,
    validate_arena_access,
)
from core.tools.registry import ToolContext, ToolResult, ToolSpec, ToolTier


class _DummyBaseRegistry:
    def __init__(self, tool_names: list[str]) -> None:
        self._tools = {
            name: ToolSpec(
                name=name,
                description=f"Dummy {name}",
                parameters={"type": "object", "properties": {}},
                tier=ToolTier.READ_ONLY,
                handler=self._noop,
            )
            for name in tool_names
        }
        self.denials: list[tuple[str, str]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def _noop(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult(ok=True, output="ok", summary="ok")

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def list_specs(self, *, include_blocked: bool = False) -> list[ToolSpec]:
        return list(self._tools.values())

    def resolve_tier(self, name: str, args: Any = None) -> ToolTier:
        return ToolTier.READ_ONLY

    def is_worker_eligible(self, spec: ToolSpec, *, trust_mode: str = "full_auto") -> bool:
        return True

    def resolve_effective_tier(self, name: str, args: Any = None, *, trust_mode: str = "full_auto") -> ToolTier:
        return ToolTier.READ_ONLY

    def get_openai_tools(self, *, scope: str = "chat", trust_mode: str = "full_auto") -> list[dict[str, Any]]:
        return [{"type": "function", "function": {"name": n}} for n in self._tools]

    async def check_preconditions(self, name: str, args: Any, ctx: ToolContext) -> ToolResult | None:
        return None

    async def log_denial(self, name: str, tier: ToolTier, reason: str, ctx: ToolContext) -> None:
        self.denials.append((name, reason))

    async def execute(self, name: str, args: Any, ctx: ToolContext, **kwargs: Any) -> ToolResult:
        eff = dict(args or {})
        self.calls.append((name, eff))
        return ToolResult(ok=True, output=json.dumps({"ok": True, "tool": name, "args": eff}), summary="executed")


def test_reexports_preserve_class_identity() -> None:
    assert shades_mod.ScopedToolRegistry is ScopedToolRegistry
    assert shades_mod.SovereignToolRegistry is SovereignToolRegistry
    assert shades_mod.ArenaAccessDecision is ArenaAccessDecision
    assert shades_mod.arena_guard is arena_guard
    assert shades_mod.SOVEREIGN_ALLOWED_TOOLS is arena_guard.SOVEREIGN_ALLOWED_TOOLS
    assert shades_mod.POLITICAL_ESCALATION_TOOLS is arena_guard.POLITICAL_ESCALATION_TOOLS
    assert shades_mod.GRAND_ARCHITECT_TOOLS is arena_guard.GRAND_ARCHITECT_TOOLS


def test_resolve_execution_lane_limits() -> None:
    assert arena_guard.resolve_execution_lane_limits("grand_architect", None, None) == (4, 6, "medium")
    assert arena_guard.resolve_execution_lane_limits("grand_architect", 2, 10) == (2, 6, "medium")
    assert arena_guard.resolve_execution_lane_limits("political_escalation", None, None) == (2, 2, "low")
    assert arena_guard.resolve_execution_lane_limits("political_escalation", 5, 1) == (2, 1, "low")
    assert arena_guard.resolve_execution_lane_limits("interactive", 8, 12) == (8, 12, None)


def test_validate_arena_access_invoke() -> None:
    active = {"name": "Logos", "status": "active"}
    exiled = {"name": "Ronova", "status": "exiled"}

    assert validate_arena_access(action="invoke", target_shade=active).allowed is True
    assert validate_arena_access(action="invoke", target_shade=exiled, allow_exiled_dialogue=True).allowed is True

    d_exile = validate_arena_access(action="invoke", target_shade=exiled)
    assert d_exile.allowed is False
    assert d_exile.code == "EXILED_TARGET_DENIED"
    assert d_exile.blocked_exile is True
    assert "Exile" in d_exile.reason

    d_depth = validate_arena_access(action="invoke", target_shade=active, coordination_depth=3)
    assert d_depth.allowed is False
    assert d_depth.code == "COORDINATION_DEPTH_EXCEEDED"
    assert d_depth.denied is True


def test_validate_arena_access_consult_and_handoff() -> None:
    active_a = {"name": "Logos", "status": "active"}
    active_b = {"name": "Asmoday", "status": "active"}
    exiled = {"name": "Ronova", "status": "exiled"}

    assert validate_arena_access(
        action="consult", caller_id="reason", target_id="space",
        caller_shade=active_a, target_shade=active_b, coordination_depth=1,
    ).allowed is True

    d_self_c = validate_arena_access(action="consult", caller_id="reason", target_id="reason")
    assert d_self_c.allowed is False and d_self_c.code == "SELF_TARGET_DENIED" and d_self_c.denied is False
    assert "consult itself" in d_self_c.reason

    d_self_h = validate_arena_access(action="handoff", caller_id="reason", target_id="reason")
    assert d_self_h.allowed is False and d_self_h.code == "SELF_TARGET_DENIED" and d_self_h.denied is False
    assert "hand off a task to itself" in d_self_h.reason

    d_depth = validate_arena_access(action="handoff", caller_id="reason", target_id="space", coordination_depth=2)
    assert d_depth.allowed is False and d_depth.code == "COORDINATION_DEPTH_EXCEEDED" and d_depth.denied is True

    d_caller = validate_arena_access(
        action="consult", caller_id="death", target_id="reason",
        caller_shade=exiled, target_shade=active_a,
    )
    assert d_caller.allowed is False and d_caller.code == "EXILED_CALLER_DENIED" and d_caller.blocked_exile is True

    d_target = validate_arena_access(
        action="handoff", caller_id="reason", target_id="death",
        caller_shade=active_a, target_shade=exiled,
    )
    assert d_target.allowed is False and d_target.code == "EXILED_TARGET_DENIED" and d_target.blocked_exile is True


def test_validate_arena_access_tool_execute() -> None:
    d_ga = validate_arena_access(
        action="tool_execute",
        tool_name="shell_exec",
        execution_source="grand_architect",
        grand_architect_tools={"fs_read"},
    )
    assert d_ga.allowed is False and d_ga.code == "GRAND_ARCHITECT_SCOPE_DENIED" and d_ga.denied is True

    d_pol = validate_arena_access(
        action="tool_execute",
        tool_name="arena_stress_test",
        execution_source="political_escalation",
        political_escalation_tools={"political_calculus"},
    )
    assert d_pol.allowed is False and d_pol.code == "POLITICAL_LANE_SCOPE_DENIED" and d_pol.denied is True

    d_revoked = validate_arena_access(
        action="tool_execute",
        target_shade={"name": "Ronova", "status": "stripped", "stripped_authorities": {"red_team_arena": "reason"}},
        tool_name="arena_stress_test",
        allowed_tools={"self_inspect"},
        tool_authorities=("red_team_arena",),
        holder_label_fn=lambda h: "Logos" if h == "reason" else str(h),
    )
    assert d_revoked.allowed is False
    assert d_revoked.code == "AUTHORITY_REVOKED"
    assert d_revoked.revoked_authority == "red_team_arena"
    assert d_revoked.authority_holder == "reason"
    assert "Logos" in d_revoked.reason

    d_exiled = validate_arena_access(
        action="tool_execute",
        target_shade={"name": "Ronova", "status": "exiled", "stripped_authorities": {}},
        tool_name="arena_stress_test",
        allowed_tools=set(),
        tool_authorities=("red_team_arena",),
    )
    assert d_exiled.allowed is False and d_exiled.blocked_exile is True and "EXILED" in d_exiled.reason


@pytest.mark.asyncio
async def test_heavenly_principles_integration_with_arena_guard(tmp_path: Path) -> None:
    hp = shades_mod.HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    hp.exile_shade("death", reason="test exile", user_override=True)

    inv = await hp.invoke_shade("death", "Run arena audit")
    assert inv["ok"] is False
    assert inv["blocked_exile"] is True
    assert inv["status"] == "exiled"

    inv_depth = await hp.invoke_shade("reason", "Deep call", coordination_depth=3)
    assert inv_depth["ok"] is False
    assert inv_depth["denied"] is True

    c_self = await hp.consult_peer_shade("reason", "reason", "hi")
    assert c_self["ok"] is False and "consult itself" in c_self["error"]

    c_depth = await hp.consult_peer_shade("reason", "space", "hi", coordination_depth=2)
    assert c_depth["ok"] is False and c_depth["denied"] is True

    c_exiled_caller = await hp.consult_peer_shade("death", "reason", "hi")
    assert c_exiled_caller["ok"] is False and c_exiled_caller["denied"] is True

    h_exiled_target = await hp.handoff_to_peer_shade("reason", "death", "audit")
    assert h_exiled_target["ok"] is False and h_exiled_target["denied"] is True


@pytest.mark.asyncio
async def test_scoped_registry_denies_stripped_arena_tool_and_grand_architect_mutation(tmp_path: Path) -> None:
    hp = shades_mod.HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    hp.strip_authority("death", "red_team_arena", transfer_to="reason", reason="test", user_override=True)

    base = _DummyBaseRegistry(["arena_stress_test", "shell_exec", "fs_read", "self_inspect"])
    ctx = ToolContext(state=None, bus=None, memory=None)

    scoped_death = hp.build_scoped_registry("death", base)  # type: ignore[arg-type]
    res_arena = await scoped_death.execute("arena_stress_test", {}, ctx)
    assert res_arena.ok is False and res_arena.denied is True
    payload = json.loads(res_arena.output)
    assert payload["authority"] == "red_team_arena"
    assert payload["holder"] == "reason"

    scoped_ga = hp.build_scoped_registry("reason", base, execution_source="grand_architect")  # type: ignore[arg-type]
    res_ga = await scoped_ga.execute("shell_exec", {}, ctx)
    assert res_ga.ok is False and res_ga.denied is True
    assert "GRAND_ARCHITECT_SCOPE_DENIED" in res_ga.output

    res_ga_ok = await scoped_ga.execute("fs_read", {}, ctx)
    assert res_ga_ok.ok is True
