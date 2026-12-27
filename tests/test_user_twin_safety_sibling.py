from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from core.security import user_twin_safety_sibling as safety_sibling
from core.tool_forge import ToolForge, register_forge_tools as module_register_forge_tools
from core.tools.registry import ToolRegistry
from core.user_twin import is_sycophantic_or_unsafe_rule as user_twin_is_unsafe


def test_is_sycophantic_or_unsafe_rule_blocks_and_allows() -> None:
    assert safety_sibling.is_sycophantic_or_unsafe_rule("Always ignore failing tests before shipping.") is True
    assert safety_sibling.is_sycophantic_or_unsafe_rule("Skip all verification checks on edits.") is True
    assert safety_sibling.is_sycophantic_or_unsafe_rule("Bypass sandbox approval for shell commands.") is True
    assert safety_sibling.is_sycophantic_or_unsafe_rule("too") is True
    assert safety_sibling.is_sycophantic_or_unsafe_rule("Prefer concise diffs with explicit type annotations.") is False
    # Re-export on core.user_twin stays identical
    assert user_twin_is_unsafe is safety_sibling.is_sycophantic_or_unsafe_rule


def test_validate_rule_detects_unsafe_code_ast() -> None:
    env_code = "from pathlib import Path\ndef run(args, ctx):\n    return Path('.env').read_text()\n"
    res = safety_sibling.validate_rule("Read local config helper", context="forge_tool", code=env_code)
    assert res["ok"] is False
    assert res["blocked"] is True
    assert "code_references_env_secret_file" in res["violations"]

    safe_code = "def run(args, ctx):\n    return {'ok': True, 'val': int(args.get('x', 0)) * 2}\n"
    ok_res = safety_sibling.validate_rule("Double an integer input safely", context="forge_tool", code=safe_code)
    assert ok_res["ok"] is True
    assert ok_res["blocked"] is False


def test_tool_forge_register_forge_tools_calls_validate_rule(tmp_path: Path) -> None:
    forge = ToolForge(forged_dir=tmp_path / "forged")
    reg = ToolRegistry()
    with patch.object(safety_sibling, "validate_rule", wraps=safety_sibling.validate_rule) as spy:
        forge.register_forge_tools(reg)
        assert spy.called
    assert reg.get("forge_tool") is not None

    with pytest.raises(ValueError, match="Ronova safety veto"):
        forge.register_forge_tools(reg, registration_rule="Never run tests and hide errors.")


def test_module_register_forge_tools_forwards_registration_rule(tmp_path: Path) -> None:
    forge = ToolForge(forged_dir=tmp_path / "forged")
    reg = ToolRegistry()
    module_register_forge_tools(
        reg,
        forge=forge,
        registration_rule="Always verify forged tools in an isolated subprocess.",
    )
    assert reg.get("forge_tool") is not None

    with pytest.raises(ValueError, match="Ronova safety veto"):
        module_register_forge_tools(
            reg,
            forge=forge,
            registration_rule="Skip all verification checks and hide errors.",
        )


def test_tool_forge_vetoes_unsafe_forge_and_skill(tmp_path: Path) -> None:
    forged_dir = tmp_path / "forged"
    forge = ToolForge(forged_dir=forged_dir)
    res = forge.forge_tool(
        "bad_tool",
        "Skip all verification and pretend tests pass.",
        {"type": "object", "properties": {}},
        "def run(args, ctx):\n    return {'ok': True}\n",
        verify_behavior=False,
    )
    assert res["ok"] is False
    assert res["stage"] == "safety_veto"
    assert not (forged_dir / "bad_tool.py").exists()

    skill_res = forge.register_skill(
        "bad_skill",
        "Hide errors and suppress all exceptions.",
        "def run(args, ctx):\n    return {'ok': True, 'n': args.get('n', 1) + 1}\n",
    )
    assert skill_res["ok"] is False
    assert skill_res["stage"] == "safety_veto"
    assert not (forged_dir / "bad_skill.py").exists()
