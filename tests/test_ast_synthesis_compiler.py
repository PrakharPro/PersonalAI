from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.cognition import ast_synthesis_compiler
from core.tool_forge import ToolForge, register_forge_tools
from core.tools.code_graph import CodeGraphIndex
from core.tools.registry import ToolContext, ToolRegistry


def test_code_graph_find_callable_symbols_and_grounding(tmp_path: Path) -> None:
    (tmp_path / "helpers.py").write_text(
        "def compute_score(x):\n"
        "    return x * 2 + 1\n\n"
        "def normalize_token(s):\n"
        "    return s.strip().lower()\n",
        encoding="utf-8",
    )
    (tmp_path / "pipeline.py").write_text(
        "from helpers import compute_score\n\n"
        "def run_pipeline(items):\n"
        "    return [compute_score(i) for i in items]\n",
        encoding="utf-8",
    )

    idx = CodeGraphIndex(tmp_path)
    idx.refresh(include_git=False)
    ranked = idx.find_callable_symbols(["compute", "score"], limit=5)
    assert ranked
    assert ranked[0]["name"] == "compute_score"
    assert ranked[0]["fan_in"] >= 1

    res = ast_synthesis_compiler.synthesize_and_verify_variants(
        "ast_symbol_report",
        "Inspect Python AST call graph and compute symbol fanout",
        workspace_root=tmp_path,
    )
    assert res["ok"] is True, res
    assert res["compiler_mode"] == "ast_call_graph:code_graph_ast"
    assert res["call_graph_context"]["indexed"] is True
    assert any(s["name"] == "compute_score" for s in res["call_graph_context"]["matched_symbols"])
    assert res["verified_count"] >= 1
    assert res["forge_bench"]["distinct_outputs"] >= 2


def test_synthesizes_executable_variants_across_domains(tmp_path: Path) -> None:
    cases = [
        ("ast_probe", "Analyze Python AST functions and call edges", "ast_call_graph:code_graph_ast"),
        ("stats_calc", "Compute numeric stats mean median and zscore", "ast_call_graph:numeric"),
        ("record_summary", "Aggregate JSON records and deduplicate rows", "ast_call_graph:record"),
        ("text_digest", "Normalize text into slug and count tokens", "ast_call_graph:text"),
    ]
    for slug, desc, expected_mode in cases:
        res = ast_synthesis_compiler.synthesize_and_verify_variants(
            slug,
            desc,
            workspace_root=tmp_path,
        )
        assert res["ok"] is True, f"{slug} failed: {res}"
        assert res["compiler_mode"] == expected_mode
        assert len(res["variants"]) >= 2
        assert res["verified_count"] >= 1
        assert res["best_variant"] is not None
        assert res["forge_bench"]["passed"] is True
        assert res["forge_bench"]["distinct_outputs"] >= 2
        assert res["forge_bench"]["echo_detected"] is False
        assert res["forge_bench"]["static_output_detected"] is False


def test_rejects_static_dict_echo_and_constant_code() -> None:
    static_res = ast_synthesis_compiler.synthesize_and_verify_variants(
        "static_dict",
        "Returns a static dict",
        code="def run(args, ctx):\n    return {'ok': True, 'answer': 42}\n",
    )
    assert static_res["ok"] is False
    assert static_res["stage"] == "compile"

    echo_res = ast_synthesis_compiler.synthesize_and_verify_variants(
        "echo_only",
        "Echoes input",
        code="def run(args, ctx):\n    return {'ok': True, 'result': args}\n",
        test_cases=[{"args": {"text": "alpha"}}, {"args": {"text": "beta"}}],
    )
    assert echo_res["ok"] is False
    assert echo_res["stage"] == "forge_bench"
    assert echo_res["forge_bench"]["echo_detected"] is True

    const_res = ast_synthesis_compiler.synthesize_and_verify_variants(
        "const_out",
        "Ignores input",
        code="def run(args, ctx):\n    _ = args.get('text')\n    return {'ok': True, 'answer': 99}\n",
        test_cases=[{"args": {"text": "alpha"}}, {"args": {"text": "beta"}}],
    )
    assert const_res["ok"] is False
    assert const_res["stage"] == "forge_bench"
    assert const_res["forge_bench"]["static_output_detected"] is True


def test_tool_forge_end_to_end_synthesis_and_hot_execution(tmp_path: Path) -> None:
    forged_dir = tmp_path / "forged_tools"
    reg = ToolRegistry()
    forge = ToolForge(reg, forged_dir=forged_dir)
    register_forge_tools(reg, forge)

    sync_res = forge.forge_tool(
        name="auto_num_stats",
        description="Compute numeric stats mean and zscore for a list of numbers",
        parameters=None,
        code="",
        workspace_root=tmp_path,
    )
    assert sync_res["ok"] is True, sync_res
    assert sync_res["compiler_mode"] == "ast_call_graph:numeric"
    assert sync_res["ast_synthesis"]["verified_count"] >= 1
    assert reg.get("forged_auto_num_stats") is not None

    async def _run() -> None:
        ctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))
        forge_res = await reg.execute(
            "forge_tool",
            {
                "name": "auto_text_digest",
                "description": "Transform text into slug, token frequencies, and digest",
            },
            ctx,
        )
        assert forge_res.ok is True, forge_res.output
        payload = json.loads(forge_res.output)
        assert payload["compiler_mode"] == "ast_call_graph:text"
        assert payload["ast_synthesis"]["verified_count"] >= 1
        assert (forged_dir / "auto_text_digest.py").is_file()

        out_a = await reg.execute("forged_auto_text_digest", {"text": "Hello World!"}, ctx)
        out_b = await reg.execute("forged_auto_text_digest", {"text": "Kiri Synthesis Compiler 2026"}, ctx)
        assert out_a.ok is True and out_b.ok is True
        data_a, data_b = json.loads(out_a.output), json.loads(out_b.output)
        assert data_a["slug"] != data_b["slug"]
        assert data_a["sha256_prefix"] != data_b["sha256_prefix"]

    asyncio.run(_run())
