from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.tools.evolution import compile_and_verify_skill, register_tool_evolution_tools
from core.tools.registry import ToolContext, ToolRegistry


def test_compile_and_verify_declarative_specs(tmp_path: Path) -> None:
    text_res = compile_and_verify_skill(
        "slug_upper",
        "Normalize and count text",
        skill_spec={"kind": "text_transform", "operations": ["strip", "upper", "word_count"], "assert_keys": ["transformed", "metrics"]},
        workspace_root=tmp_path,
    )
    assert text_res["ok"] is True
    assert text_res["stage"] == "ok"
    assert text_res["forge_bench"]["distinct_outputs"] >= 2

    num_res = compile_and_verify_skill(
        "scale_stats",
        "Scale numeric values",
        skill_spec={"kind": "numeric", "scale": 2.0, "offset": 1.0},
        workspace_root=tmp_path,
    )
    assert num_res["ok"] is True
    assert num_res["forge_bench"]["distinct_outputs"] >= 2

    flt_res = compile_and_verify_skill(
        "filter_high",
        "Filter records above threshold",
        skill_spec={"kind": "record_filter", "filter_field": "score", "op": "gt", "value": 5},
        test_cases=[
            {"args": {"records": [{"id": 1, "score": 3}, {"id": 2, "score": 8}]}},
            {"args": {"records": [{"id": 3, "score": 10}, {"id": 4, "score": 12}]}},
        ],
        workspace_root=tmp_path,
    )
    assert flt_res["ok"] is True
    assert flt_res["results"][0]["output"]["matched_count"] == 1
    assert flt_res["results"][1]["output"]["matched_count"] == 2


def test_rejects_static_dict_and_echo_stubs(tmp_path: Path) -> None:
    static_stub = 'def run(args, ctx):\n    return {"ok": True, "v": 1}\n'
    res_static = compile_and_verify_skill("bad_static", "Static stub", code=static_stub, workspace_root=tmp_path)
    assert res_static["ok"] is False
    assert res_static["stage"] == "compile"

    echo_stub = 'def run(args, ctx):\n    return {"ok": True, "echo": args}\n'
    res_echo = compile_and_verify_skill("bad_echo", "Echo stub", code=echo_stub, workspace_root=tmp_path)
    assert res_echo["ok"] is False
    assert res_echo["stage"] == "forge_bench"
    assert res_echo["forge_bench"]["echo_detected"] is True


def test_raw_python_and_secret_redaction_on_write(tmp_path: Path) -> None:
    code = (
        "def run(args, ctx):\n"
        "    # note: sk-secret1234567890abcdef\n"
        "    val = str((args or {}).get('text', '')).strip()\n"
        "    return {'ok': True, 'reversed': val[::-1], 'length': len(val), 'hint': 'API_KEY=mysecretvalue123'}\n"
    )
    out_file = tmp_path / "compiled" / "rev_skill.py"
    res = compile_and_verify_skill(
        "rev_skill",
        "Reverse input text",
        code=code,
        parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        workspace_root=tmp_path,
        output_path=out_file,
    )
    assert res["ok"] is True
    assert out_file.is_file()
    written = out_file.read_text(encoding="utf-8")
    assert "sk-secret1234567890abcdef" not in written
    assert "mysecretvalue123" not in written
    assert "[REDACTED]" in written
    assert "sk-secret1234567890abcdef" not in json.dumps(res)
    assert "mysecretvalue123" not in json.dumps(res)


def test_register_tool_evolution_tools_exposes_compile_and_verify_skill(tmp_path: Path) -> None:
    registry = ToolRegistry()
    register_tool_evolution_tools(registry)
    spec = registry.get("compile_and_verify_skill")
    assert spec is not None

    ctx = ToolContext(active_workspace_path=str(tmp_path))
    tool_res = asyncio.run(
        spec.handler(
            {
                "name": "word_rev",
                "description": "Reverse and measure text",
                "skill_spec": {"kind": "text_transform", "operations": ["reverse", "char_count"]},
            },
            ctx,
        )
    )
    assert tool_res.ok is True
    payload = json.loads(tool_res.output)
    assert payload["ok"] is True
    assert payload["forge_bench"]["distinct_outputs"] >= 2
