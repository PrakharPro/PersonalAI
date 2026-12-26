from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.tool_forge import ToolForge, register_forge_tools
from core.tools.evolution.executable_compiler import (
    compile_and_verify_skill,
    compile_skill_spec,
)
from core.tools.registry import ToolContext, ToolRegistry


def test_compile_text_transform_spec_produces_real_transformation() -> None:
    res = compile_and_verify_skill(
        "slug_title",
        "Slugify and count words in input text.",
        skill_spec={
            "kind": "text_transform",
            "input_field": "text",
            "operations": ["strip", "slugify", "word_count", "sha256_prefix"],
            "assert_keys": ["ok", "transformed", "metrics"],
        },
        test_cases=[
            {"args": {"text": "  Hello World!  "}},
            {"args": {"text": "Kiri Synthesis Compiler 2026"}},
        ],
    )
    assert res["ok"] is True, res
    assert res["compiler_mode"] == "spec:text_transform"
    assert res["forge_bench"]["passed"] is True
    assert res["forge_bench"]["distinct_outputs"] == 2
    assert res["results"][0]["output"]["transformed"] == "hello-world"
    assert res["results"][0]["output"]["metrics"]["word_count"] == 1
    assert res["results"][1]["output"]["transformed"] == "kiri-synthesis-compiler-2026"
    assert len(res["results"][1]["output"]["metrics"]["sha256_prefix"]) == 12


def test_compile_numeric_pipeline_spec_computes_stats() -> None:
    res = compile_and_verify_skill(
        "scale_metrics",
        "Scale, clamp, and summarize numeric arrays.",
        skill_spec={
            "kind": "numeric",
            "input_field": "nums",
            "scale": 2.0,
            "offset": 1.0,
            "clamp_max": 15.0,
            "precision": 2,
        },
        test_cases=[
            {"args": {"nums": [1, 2, 3]}},
            {"args": {"nums": [4, 10]}},
        ],
    )
    assert res["ok"] is True, res
    assert res["compiler_mode"] == "spec:numeric"
    assert res["results"][0]["output"]["values"] == [3.0, 5.0, 7.0]
    assert res["results"][0]["output"]["sum"] == 15.0
    assert res["results"][1]["output"]["values"] == [9.0, 15.0]
    assert res["results"][1]["output"]["max"] == 15.0


def test_compile_record_filter_spec_filters_and_projects() -> None:
    res = compile_and_verify_skill(
        "high_score_rows",
        "Filter records where score >= 80.",
        skill_spec={
            "kind": "record_filter",
            "input_field": "records",
            "filter_field": "score",
            "op": "gte",
            "value": 80,
            "select_fields": ["id", "score"],
        },
        test_cases=[
            {"args": {"records": [{"id": "a", "score": 90, "extra": 1}, {"id": "b", "score": 40, "extra": 2}]}},
            {"args": {"records": [{"id": "c", "score": 80, "extra": 3}, {"id": "d", "score": 95, "extra": 4}]}},
        ],
    )
    assert res["ok"] is True, res
    assert res["results"][0]["output"]["matched"] == [{"id": "a", "score": 90}]
    assert res["results"][0]["output"]["match_rate"] == 0.5
    assert res["results"][1]["output"]["matched_count"] == 2
    assert res["results"][1]["output"]["match_rate"] == 1.0


def test_compile_file_inspect_spec_and_lab_bench_containment(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("alpha beta\ngamma\n", encoding="utf-8")
    (ws / "b.txt").write_text("one two three four\n\nfive alpha\n", encoding="utf-8")
    (ws / ".env").write_text("API_KEY=sk-secret9999999999999999\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside data", encoding="utf-8")

    ok_res = compile_and_verify_skill(
        "doc_stats",
        "Inspect workspace text file metrics.",
        skill_spec={"kind": "file_inspect", "input_field": "path", "pattern": r"alpha"},
        test_cases=[{"args": {"path": "a.txt"}}, {"args": {"path": "b.txt"}}],
        workspace_root=ws,
    )
    assert ok_res["ok"] is True, ok_res
    assert ok_res["results"][0]["output"]["words"] == 3
    assert ok_res["results"][0]["output"]["pattern_matches"] == 1
    assert ok_res["results"][1]["output"]["words"] == 6
    assert ok_res["results"][1]["output"]["non_empty_lines"] == 2

    env_res = compile_and_verify_skill(
        "env_probe",
        "Attempt to read .env.",
        skill_spec={"kind": "file_inspect", "input_field": "path"},
        test_cases=[{"args": {"path": ".env"}}, {"args": {"path": "a.txt"}}],
        workspace_root=ws,
    )
    assert env_res["ok"] is False
    assert env_res["stage"] == "containment"

    esc_res = compile_and_verify_skill(
        "escape_probe",
        "Attempt workspace escape.",
        skill_spec={"kind": "file_inspect", "input_field": "path"},
        test_cases=[{"args": {"path": "../outside.txt"}}, {"args": {"path": "a.txt"}}],
        workspace_root=ws,
    )
    assert esc_res["ok"] is False
    assert esc_res["stage"] == "containment"


def test_rejects_static_dict_literal_echo_and_constant_outputs() -> None:
    ok_cmp, _, _, _, err = compile_skill_spec(
        "static_dict",
        "Returns hardcoded dict.",
        code="def run(args, ctx):\n    return {'ok': True, 'answer': 42}\n",
    )
    assert ok_cmp is False
    assert "static literal/dict" in err

    static_res = compile_and_verify_skill(
        "static_dict",
        "Returns hardcoded dict.",
        code="def run(args, ctx):\n    return {'ok': True, 'answer': 42}\n",
    )
    assert static_res["ok"] is False
    assert static_res["stage"] == "compile"

    echo_res = compile_and_verify_skill(
        "echo_only",
        "Echoes input directly.",
        code="def run(args, ctx):\n    return {'ok': True, 'result': args}\n",
        test_cases=[{"args": {"text": "one"}}, {"args": {"text": "two"}}],
    )
    assert echo_res["ok"] is False
    assert echo_res["stage"] == "forge_bench"
    assert echo_res["forge_bench"]["echo_detected"] is True

    const_res = compile_and_verify_skill(
        "const_branch",
        "Ignores input after reading it.",
        code="def run(args, ctx):\n    _ = args.get('text')\n    return {'ok': True, 'answer': 99}\n",
        test_cases=[{"args": {"text": "one"}}, {"args": {"text": "two"}}],
    )
    assert const_res["ok"] is False
    assert const_res["stage"] == "forge_bench"
    assert const_res["forge_bench"]["static_output_detected"] is True


def test_register_forge_tools_emits_and_executes_compiled_skill_spec(tmp_path: Path) -> None:
    async def _run() -> None:
        forged_dir = tmp_path / "forged_tools"
        reg = ToolRegistry()
        forge = ToolForge(reg, forged_dir=forged_dir)
        register_forge_tools(reg, forge)
        ctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))

        bad = await reg.execute(
            "forge_tool",
            {
                "name": "hardcoded_stub",
                "description": "Should be blocked at compile stage.",
                "code": "def run(args, ctx):\n    return {'ok': True, 'value': 'static'}\n",
            },
            ctx,
        )
        assert bad.ok is False
        assert json.loads(bad.output)["stage"] == "compile"
        assert reg.get("forged_hardcoded_stub") is None

        good = await reg.execute(
            "forge_tool",
            {
                "name": "shout_reverse",
                "description": "Reverse and uppercase text.",
                "skill_spec": {
                    "kind": "text_transform",
                    "input_field": "text",
                    "operations": ["strip", "upper", "reverse", "char_count"],
                },
            },
            ctx,
        )
        assert good.ok is True, good.output
        payload = json.loads(good.output)
        assert payload["compiler_mode"] == "spec:text_transform"
        assert payload["forge_bench"]["passed"] is True
        assert reg.get("forged_shout_reverse") is not None

        exec_a = await reg.execute("forged_shout_reverse", {"text": " kiri "}, ctx)
        exec_b = await reg.execute("forged_shout_reverse", {"text": "atlas"}, ctx)
        assert exec_a.ok is True and exec_b.ok is True
        out_a, out_b = json.loads(exec_a.output), json.loads(exec_b.output)
        assert out_a["transformed"] == "IRIK" and out_a["metrics"]["char_count"] == 4
        assert out_b["transformed"] == "SALTA" and out_b["metrics"]["char_count"] == 5

    asyncio.run(_run())
