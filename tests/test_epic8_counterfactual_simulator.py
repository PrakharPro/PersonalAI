from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.cognition.counterfactual_simulator import simulate_edit_impact
from core.planner import GoalPlannerEngine, register_planner_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.strip() + "\n", encoding="utf-8")


def test_removing_required_parameter_flags_only_real_callers(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(
        tmp_path / "pkg" / "service.py",
        """
def compute_score(alpha, beta, gamma):
    return alpha + beta + gamma
""",
    )
    # 3 real callers using distinct import styles
    _write(
        tmp_path / "caller_direct.py",
        """
from pkg.service import compute_score

def run():
    return compute_score(1, 2, 3)
""",
    )
    _write(
        tmp_path / "caller_alias.py",
        """
import pkg.service as svc

def run():
    return svc.compute_score(1, 2, gamma=3)
""",
    )
    _write(
        tmp_path / "caller_pkg.py",
        """
from pkg import service

def run():
    return service.compute_score(1, 2, 3)
""",
    )
    # Decoys: local same-name function and import from a different module
    _write(
        tmp_path / "decoy_local.py",
        """
def compute_score(a, b, c):
    return a * b * c

def run():
    return compute_score(1, 2, 3)
""",
    )
    _write(
        tmp_path / "other.py",
        """
def compute_score(a, b, c):
    return (a, b, c)
""",
    )
    _write(
        tmp_path / "decoy_other_import.py",
        """
from other import compute_score

def run():
    return compute_score(1, 2, 3)
""",
    )

    proposed = """
def compute_score(alpha, beta):
    return alpha + beta
"""
    report = simulate_edit_impact(tmp_path, "pkg/service.py", proposed)

    broken_files = {item["file"] for item in report["broken_callsites"]}
    assert broken_files == {"caller_direct.py", "caller_alias.py", "caller_pkg.py"}
    assert len(report["broken_callsites"]) == 3
    assert report["risk_score"] >= 0.5
    assert "decoy_local.py" not in report["impacted_files"]
    assert "decoy_other_import.py" not in report["impacted_files"]
    reasons = {item["reason"] for item in report["broken_callsites"]}
    assert reasons == {"too_many_positional_args", "unexpected_keyword_arg"}


def test_backward_compatible_default_parameter_change_is_low_risk(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(
        tmp_path / "pkg" / "math_ops.py",
        """
def scale(value, factor):
    return value * factor
""",
    )
    _write(
        tmp_path / "app.py",
        """
from pkg.math_ops import scale

def run():
    return scale(10, 2)
""",
    )
    proposed = """
def scale(value, factor=1, offset=0):
    return value * factor + offset
"""
    report = simulate_edit_impact(tmp_path, "pkg/math_ops.py", proposed)

    assert report["broken_callsites"] == []
    assert report["risk_score"] < 0.35
    assert report["impacted_files"] == ["app.py"]
    assert report["changed_signatures"] == ["scale"]


def test_removed_symbol_missing_required_arg_and_syntax_error(tmp_path: Path) -> None:
    _write(
        tmp_path / "mod.py",
        """
def alpha(x):
    return x

def beta(x):
    return x
""",
    )
    _write(
        tmp_path / "consumer.py",
        """
from mod import alpha, beta

def run():
    return alpha(1) + beta(2)
""",
    )

    # Remove alpha and add required arg to beta
    report = simulate_edit_impact(tmp_path, "mod.py", "def beta(x, y):\n    return x + y\n")
    reasons = {item["symbol"]: item["reason"] for item in report["broken_callsites"]}
    assert reasons == {"alpha": "removed_symbol", "beta": "missing_required_arg"}
    assert report["risk_score"] >= 0.5

    # Invalid Python syntax
    syntax_report = simulate_edit_impact(tmp_path, "mod.py", "def broken(:\n    pass\n")
    assert syntax_report["risk_score"] == 1.0
    assert syntax_report["broken_callsites"][0]["reason"] == "syntax_error"
    assert syntax_report["impacted_files"] == ["mod.py"]


@pytest.mark.asyncio
async def test_planner_hook_and_tool_registry_schema(tmp_path: Path) -> None:
    _write(tmp_path / "svc.py", "def greet(name, title):\n    return f'{title} {name}'\n")
    _write(tmp_path / "cli.py", "from svc import greet\n\nprint(greet('Ada', 'Dr'))\n")

    eng = GoalPlannerEngine(plans_path=tmp_path / "plans.json")
    reg = ToolRegistry()
    register_planner_tools(reg, eng)

    spec = reg.get("goal_plan_manage")
    assert spec is not None
    props = spec.parameters["properties"]
    assert "simulate_edit" in props["action"]["enum"]
    assert "target_file" in props
    assert "proposed_source" in props
    assert reg.resolve_tier("goal_plan_manage", {"action": "simulate_edit"}) == ToolTier.READ_ONLY

    ctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))
    result = await reg.execute(
        "goal_plan_manage",
        {
            "action": "simulate_edit",
            "target_file": "svc.py",
            "proposed_source": "def greet(name):\n    return name\n",
        },
        ctx,
    )
    assert result.ok
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["risk_score"] >= 0.5
    assert [c["file"] for c in payload["broken_callsites"]] == ["cli.py"]
