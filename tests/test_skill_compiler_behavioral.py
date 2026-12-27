from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from core.skills import SkillManager, register_skill_tools
from core.tools import skill_compiler_executor
from core.tools.registry import ToolContext, ToolRegistry


def test_numeric_pipeline_strategy_transforms_inputs(tmp_path: Path) -> None:
    report = skill_compiler_executor.verify_synthesized_skill(
        {
            "slug": "latency-stats",
            "instructions": "Compute numeric stats including mean, median, and threshold outliers.",
        },
        test_cases=[
            {"args": {"values": [2, 4, 6], "scale": 1.0, "threshold": 3.0}},
            {"args": {"values": [10, 20, 30, 40], "scale": 2.0, "offset": 1.0, "threshold": 50.0}},
        ],
        workspace_root=tmp_path,
    )
    assert report["ok"] is True
    assert report["verified"] is True
    assert report["strategy"] == "numeric_pipeline"
    assert report["distinct_outputs"] == 2
    assert report["echo_detected"] is False
    assert report["static_output_detected"] is False

    out_a, out_b = report["results"][0]["output"], report["results"][1]["output"]
    assert out_a["mean"] == 4.0
    assert out_a["median"] == 4.0
    assert out_a["above_threshold"] == [4.0, 6.0]
    assert out_b["sum"] == 204.0
    assert out_b["mean"] == 51.0
    assert out_b["above_threshold"] == [61.0, 81.0]


def test_structured_filter_strategy_filters_and_sorts(tmp_path: Path) -> None:
    report = skill_compiler_executor.verify_synthesized_skill(
        {
            "slug": "record-filter",
            "instructions": "Filter JSON records, dedupe rows, and sort table output.",
        },
        test_cases=[
            {"args": {"records": [{"id": 2, "score": 9}, {"id": 1, "score": 3}], "filter_field": "score", "min_value": 5}},
            {"args": {"records": [{"id": 3, "score": 12}, {"id": 1, "score": 8}, {"id": 2, "score": 4}], "filter_field": "score", "min_value": 6, "sort_by": "id"}},
        ],
        workspace_root=tmp_path,
    )
    assert report["verified"] is True
    assert report["strategy"] == "structured_filter"
    assert report["distinct_outputs"] == 2
    assert report["results"][0]["output"]["matched_count"] == 1
    assert report["results"][1]["output"]["matched_count"] == 2
    assert [r["id"] for r in report["results"][1]["output"]["filtered"]] == [1, 3]


def test_code_diff_analyzer_strategy_counts_churn_and_risk(tmp_path: Path) -> None:
    report = skill_compiler_executor.verify_synthesized_skill(
        {
            "slug": "diff-auditor",
            "instructions": "Audit git diff hunks and inspect pytest error logs.",
        },
        workspace_root=tmp_path,
    )
    assert report["verified"] is True
    assert report["strategy"] == "code_diff_analyzer"
    assert report["distinct_outputs"] >= 2
    risks = {r["output"]["risk_level"] for r in report["results"]}
    assert "low" in risks
    assert any(r["output"]["error_count"] >= 1 for r in report["results"])


def test_text_template_transformer_interpolates_params(tmp_path: Path) -> None:
    report = skill_compiler_executor.verify_synthesized_skill(
        {
            "slug": "release-note",
            "instructions": "Prepare concise release note for {{env}} channel.",
            "params": ["env"],
        },
        test_cases=[
            {"args": {"text": "Ship {{env}} build", "env": "staging", "values": [1, 2, 3]}},
            {"args": {"text": "Ship {{env}} build for enterprise customers", "env": "production", "values": [5, 10, 15]}},
        ],
        workspace_root=tmp_path,
    )
    assert report["verified"] is True
    assert report["strategy"] == "text_template_transformer"
    assert report["distinct_outputs"] == 2
    assert report["results"][0]["output"]["rendered_prompt"] == "Ship staging build"
    assert report["results"][1]["output"]["rendered_prompt"] == "Ship production build for enterprise customers"
    assert report["results"][0]["output"]["numeric_sum"] != report["results"][1]["output"]["numeric_sum"]


def test_rejects_static_echo_and_empty_stubs(tmp_path: Path) -> None:
    static_rep = skill_compiler_executor.verify_synthesized_skill(
        {"slug": "static-stub"},
        source='def run(args, ctx):\n    return {"ok": True, "v": 1}\n',
        workspace_root=tmp_path,
    )
    assert static_rep["ok"] is False
    assert static_rep["verified"] is False
    assert static_rep["static_output_detected"] is True

    echo_rep = skill_compiler_executor.verify_synthesized_skill(
        {"slug": "echo-stub"},
        source="def run(args, ctx):\n    return dict(args)\n",
        workspace_root=tmp_path,
    )
    assert echo_rep["ok"] is False
    assert echo_rep["verified"] is False
    assert echo_rep["echo_detected"] is True

    bare_echo_rep = skill_compiler_executor.verify_synthesized_skill(
        {"slug": "bare-echo"},
        source="def run(args, ctx):\n    return args\n",
        workspace_root=tmp_path,
    )
    assert bare_echo_rep["ok"] is False
    assert bare_echo_rep["echo_detected"] is True

    pass_rep = skill_compiler_executor.verify_synthesized_skill(
        {"slug": "empty-stub"},
        source="def run(args, ctx):\n    pass\n",
        workspace_root=tmp_path,
    )
    assert pass_rep["ok"] is False
    assert pass_rep["static_output_detected"] is True


def test_skill_manager_compile_persist_and_live_wiring(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    created = mgr.create_skill(
        name="Metric Scorer",
        description="Compute numeric stats for incoming values.",
        instructions="Calculate numeric sum, mean, median, and threshold counts.",
        triggers=["metric scorer"],
    )
    persisted = mgr.compile(created["slug"], workspace_root=tmp_path, persist=True)
    assert persisted["verified"] is True
    assert persisted["strategy"] == "numeric_pipeline"
    compiled_path = Path(persisted["compiled_path"])
    assert compiled_path.is_file()
    assert mgr.last_compile_report == persisted

    reg = ToolRegistry()
    with patch(
        "core.tools.skill_compiler_executor.verify_synthesized_skill",
        wraps=skill_compiler_executor.verify_synthesized_skill,
    ) as spy:
        reports = mgr.register_skill_tools(reg, new_skills=[created], workspace_root=tmp_path)
    assert spy.call_count == 1
    assert reports[0]["verified"] is True

    ctx = ToolContext(skill_manager=mgr, active_workspace_path=str(tmp_path))
    tool_res = asyncio.run(
        reg.execute(
            "skill_manage",
            {"action": "compile", "slug": created["slug"]},
            ctx,
        )
    )
    assert tool_res.ok is True
    payload = json.loads(tool_res.output)
    assert payload["verified"] is True
    assert payload["strategy"] == "numeric_pipeline"
    assert payload["distinct_outputs"] >= 2
