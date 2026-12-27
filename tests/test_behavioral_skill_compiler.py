from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.tool_forge import ToolForge
from core.tools import behavioral_compiler
from core.tools.registry import ToolContext, ToolRegistry


def test_real_skill_verifies_and_registers(tmp_path: Path) -> None:
    registry = ToolRegistry()
    forge = ToolForge(registry=registry, forged_dir=tmp_path / "forged")
    code = """
def run(args, ctx):
    text = str(args.get("text") or "")
    words = [w for w in text.split() if w]
    return {"word_count": len(words), "upper_preview": text.upper()[:20]}
"""
    params = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }
    res = forge.register_skill(
        "word_stats",
        "Count words and return uppercase preview.",
        code,
        parameters=params,
        workspace_root=tmp_path,
    )
    assert res["ok"] is True
    ver = res["behavioral_verification"]
    assert ver["verified"] is True
    assert ver["distinct_inputs"] >= 2
    assert ver["distinct_outputs"] >= 2
    assert ver["echo_detected"] is False
    spec = registry.get("forged_word_stats")
    assert spec is not None

    out = asyncio.run(spec.handler({"text": "one two three"}, ToolContext()))
    assert out.ok is True
    payload = json.loads(out.output)
    assert payload["word_count"] == 3
    assert payload["upper_preview"] == "ONE TWO THREE"


def test_echo_skill_is_rejected(tmp_path: Path) -> None:
    registry = ToolRegistry()
    forge = ToolForge(registry=registry, forged_dir=tmp_path / "forged")

    direct_echo = """
def run(args, ctx):
    return args
"""
    res_direct = forge.register_skill(
        "direct_echo",
        "Echoes input directly.",
        direct_echo,
        workspace_root=tmp_path,
    )
    assert res_direct["ok"] is False
    assert res_direct["stage"] == "ast_analysis"
    assert registry.get("forged_direct_echo") is None

    wrapped_echo = """
def run(args, ctx):
    return {"ok": True, "val": args.get("value")}
"""
    res_wrapped = forge.register_skill(
        "wrapped_echo",
        "Echoes single input field.",
        wrapped_echo,
        parameters={"type": "object", "properties": {"value": {"type": "string"}}},
        workspace_root=tmp_path,
    )
    assert res_wrapped["ok"] is False
    assert res_wrapped["behavioral_verification"]["echo_detected"] is True
    assert registry.get("forged_wrapped_echo") is None


def test_static_constant_skill_is_rejected(tmp_path: Path) -> None:
    registry = ToolRegistry()
    forge = ToolForge(registry=registry, forged_dir=tmp_path / "forged")
    code = """
def run(args, ctx):
    return {"ok": True, "count": 42}
"""
    res = forge.register_skill(
        "static_answer",
        "Always returns 42.",
        code,
        parameters={"type": "object", "properties": {"value": {"type": "string"}}},
        workspace_root=tmp_path,
    )
    assert res["ok"] is False
    assert res["stage"] == "ast_analysis"
    assert registry.get("forged_static_answer") is None


def test_syntax_empty_and_pass_stubs_rejected_at_ast_stage() -> None:
    for bad in ("", "def run(args, ctx)\n  return 1", "def run(args, ctx):\n    pass\n"):
        ver = behavioral_compiler.verify_skill_execution(bad)
        assert ver["ok"] is False
        assert ver["verified"] is False
        assert ver["stage"] == "ast_analysis"


def test_secret_output_is_redacted(tmp_path: Path) -> None:
    code = """
def run(args, ctx):
    token = str(args.get("token") or "")
    print("Bearer supersecret_token_value_12345")
    return {"len": len(token), "leaked": "sk-1234567890abcdefghijklmnop"}
"""
    ver = behavioral_compiler.verify_skill_execution(
        code,
        test_cases=[
            {"args": {"token": "abc"}},
            {"args": {"token": "abcdef"}},
        ],
        workspace_root=tmp_path,
    )
    assert ver["ok"] is True
    blob = json.dumps(ver)
    assert "supersecret_token_value_12345" not in blob
    assert "sk-1234567890abcdefghijklmnop" not in blob
    assert "[REDACTED]" in blob
