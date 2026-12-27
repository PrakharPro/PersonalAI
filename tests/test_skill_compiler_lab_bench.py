from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.prompt_evolver import PromptEvolverEngine
from core.skills import SkillManager, register_skill_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.skill_compiler_hook import verify_synthesized_skill


def test_prompt_evolver_bridge_and_lab_bench_verification(tmp_path: Path) -> None:
    evolver = PromptEvolverEngine(tmp_path / "prompt_evo.db")
    evolver.initialize()
    try:
        report = verify_synthesized_skill(
            {
                "slug": "code-audit-helper",
                "name": "Code Audit Helper",
                "instructions": "1. Inspect code_search and git diff\n2. Run pytest verification\n3. Report concise grounded findings",
            },
            evolver=evolver,
            domain="coding",
            workspace_root=tmp_path,
        )
    finally:
        evolver.close()

    assert report["ok"] is True
    assert report["verified"] is True
    assert report["cases_run"] >= 2
    assert report["distinct_inputs"] >= 2
    assert report["distinct_outputs"] >= 2
    assert report["echo_detected"] is False
    assert report["static_output_detected"] is False
    assert report["lab_bench"]["profile"]["ok"] is True
    assert report["lab_bench"]["property"]["all_passed"] is True

    outputs = [r["output"] for r in report["results"]]
    assert outputs[0]["word_count"] != outputs[1]["word_count"]
    assert outputs[0]["numeric_sum"] != outputs[1]["numeric_sum"]
    assert outputs[0]["rendered_prompt"] != outputs[1]["rendered_prompt"]


def test_multiple_input_shapes_transform_outputs(tmp_path: Path) -> None:
    cases = [
        {"args": {"text": "Deploy {{env}} service", "env": "staging", "values": [2, 4, 6], "n": 1}},
        {"args": {"text": "Deploy {{env}} service with pytest regression check", "env": "prod", "values": [10, 20, 30, 40], "n": 2}},
    ]
    report = verify_synthesized_skill(
        {
            "slug": "deploy-template-skill",
            "instructions": "1. Validate pytest suite\n2. Ship {{env}} release",
            "params": ["env"],
        },
        test_cases=cases,
        workspace_root=tmp_path,
    )
    assert report["ok"] is True
    assert report["verified"] is True
    assert report["distinct_outputs"] == 2

    out_a, out_b = report["results"][0]["output"], report["results"][1]["output"]
    assert out_a["rendered_prompt"] == "Deploy staging service"
    assert out_b["rendered_prompt"] == "Deploy prod service with pytest regression check"
    assert out_a["numeric_sum"] == 12.0
    assert out_a["numeric_mean"] == 4.0
    assert out_b["numeric_sum"] == 100.0
    assert out_b["numeric_mean"] == 25.0
    assert out_a["missing_params"] == []
    assert out_b["missing_params"] == []


def test_rejects_echo_and_static_stubs(tmp_path: Path) -> None:
    echo_src = "def run(args, ctx):\n    return dict(args)\n"
    echo_report = verify_synthesized_skill(
        {"slug": "echo-stub"},
        source=echo_src,
        workspace_root=tmp_path,
    )
    assert echo_report["ok"] is False
    assert echo_report["verified"] is False
    assert echo_report["echo_detected"] is True

    static_src = "def run(args, ctx):\n    return {'result': 'constant'}\n"
    static_report = verify_synthesized_skill(
        {"slug": "static-stub"},
        source=static_src,
        workspace_root=tmp_path,
    )
    assert static_report["ok"] is False
    assert static_report["verified"] is False
    assert static_report["static_output_detected"] is True


def test_skill_manager_register_skill_tools_wiring(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    created = mgr.create_skill(
        name="Regression Triage",
        description="Analyze failing tests and summarize counts.",
        instructions="1. Reproduce pytest failure\n2. Inspect diff and isolate root cause\n3. Verify fix",
        triggers=["regression triage"],
    )
    registry = ToolRegistry()
    reports = mgr.register_skill_tools(registry, new_skills=[created], workspace_root=tmp_path)

    assert registry.get("skill_manage") is not None
    assert len(reports) == 1
    assert reports[0]["ok"] is True
    assert reports[0]["verified"] is True
    assert reports[0]["distinct_outputs"] >= 2
    assert reports[0]["lab_bench"]["profile"]["ok"] is True

    registry2 = ToolRegistry()
    mod_reports = register_skill_tools(registry2, skill_manager=mgr, new_skills=[created], workspace_root=tmp_path)
    assert registry2.get("skill_manage") is not None
    assert len(mod_reports) == 1
    assert mgr.last_verification_reports == mod_reports
    assert mod_reports[0]["verified"] is True


def test_live_skill_manage_create_runs_lab_bench_verification(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    reg = ToolRegistry()
    register_skill_tools(reg, skill_manager=mgr)
    ctx = ToolContext(skill_manager=mgr, active_workspace_path=str(tmp_path))

    res = asyncio.run(
        reg.execute(
            "skill_manage",
            {
                "action": "create",
                "name": "Live Audit Skill",
                "description": "Check diffs",
                "instructions": "1. Run pytest\n2. Check git diff",
            },
            ctx,
        )
    )
    assert res.ok is True
    payload = json.loads(res.output)
    assert "lab_verification" in payload
    assert payload["lab_verification"]["verified"] is True
    assert payload["lab_verification"]["distinct_outputs"] >= 2
    assert payload["lab_verification"]["lab_bench"]["profile"]["ok"] is True
