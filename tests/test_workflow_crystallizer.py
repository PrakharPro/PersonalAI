from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.automations import AutomationEngine, register_automation_tools
from core.bus import Event, EventBus
from core.learning import ExperienceEngine
from core.memory import MemoryStore
from core.ouroboros import OuroborosEngine
from core.skills import SkillManager, _parse_skill_md, register_skill_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.web_server import WorkbenchContext, build_workbench_app


async def _noop_handler(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    return ToolResult(ok=True, output="ok")


def _register_dummy_tool(reg: ToolRegistry, name: str, *, tier: ToolTier = ToolTier.READ_ONLY) -> None:
    reg.register(
        ToolSpec(
            name=name,
            description=f"Dummy tool {name}",
            parameters={"type": "object", "properties": {}},
            tier=tier,
            handler=_noop_handler,
            source="test",
        )
    )


def test_skill_frontmatter_shortcut_metadata_roundtrip_and_legacy_lines(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")

    # Legacy skill produces strictly 3 frontmatter lines (name, description, triggers)
    legacy = mgr.create_skill(
        name="Legacy Routine",
        description="Plain legacy skill",
        instructions="1. Check status\n2. Report results",
        triggers=["legacy check"],
    )
    legacy_raw = Path(legacy["path"]).read_text(encoding="utf-8")
    legacy_lines = legacy_raw.splitlines()
    assert legacy_lines[0] == "---"
    assert legacy_lines[1].startswith('name: "')
    assert legacy_lines[2].startswith('description: "')
    assert legacy_lines[3].startswith("triggers: [")
    assert legacy_lines[4] == "---"

    # Extended shortcut skill keeps lines 1-3 strictly intact and appends optional metadata after line 3
    created = mgr.create_skill(
        name="Module Verification",
        description="Read module, run targeted pytest, inspect diff",
        instructions=(
            "# Module Verification\n\n"
            "## Parameters\n- `{{path}}`\n- `{{target}}`\n\n"
            "## Proven Steps\n"
            "1. `file_read(path={{path}})`\n"
            "2. `shell_exec(command=\"pytest {{target}}\")`\n"
            "3. `git_diff(path={{path}})`\n"
        ),
        triggers=["verify module", "/sop-module-verification"],
        slug_override="sop-module-verification",
        shortcut=True,
        shortcut_label="Verify Module",
        source="ouroboros",
        verified=True,
        run_prompt="Run workflow /sop-module-verification with path={{path}}, target={{target}}",
        automation_id=7,
        params=["path", "target"],
        playbook_signature="file_read -> shell_exec[pytest] -> git_diff",
    )
    raw = Path(created["path"]).read_text(encoding="utf-8")
    lines = raw.splitlines()
    assert lines[0] == "---"
    assert lines[1].startswith('name: "')
    assert lines[2].startswith('description: "')
    assert lines[3].startswith("triggers: [")
    closing = lines.index("---", 1)
    extra_keys = {ln.split(":", 1)[0].strip() for ln in lines[4:closing]}
    assert extra_keys == {
        "shortcut",
        "shortcut_label",
        "source",
        "verified",
        "run_prompt",
        "automation_id",
        "params",
        "playbook_signature",
    }

    parsed = _parse_skill_md(raw, default_slug="sop-module-verification")
    assert parsed["shortcut"] is True
    assert parsed["shortcut_label"] == "Verify Module"
    assert parsed["source"] == "ouroboros"
    assert parsed["verified"] is True
    assert parsed["run_prompt"] == "Run workflow /sop-module-verification with path={{path}}, target={{target}}"
    assert parsed["automation_id"] == 7
    assert parsed["params"] == ["path", "target"]
    assert parsed["playbook_signature"] == "file_read -> shell_exec[pytest] -> git_diff"

    loaded = mgr.read_skill("sop-module-verification")
    assert loaded is not None
    assert loaded["automation_id"] == 7
    assert loaded["params"] == ["path", "target"]

    # YAML block list for params is also parsed cleanly
    block_md = (
        "---\n"
        'name: "Block Params"\n'
        'description: "Uses block params"\n'
        "triggers:\n"
        '  - "block run"\n'
        "shortcut: true\n"
        "params:\n"
        "  - path\n"
        "  - target\n"
        "---\n\n"
        "1. First step ok\n2. Second step ok\n"
    )
    parsed_blk = _parse_skill_md(block_md, default_slug="block-params")
    assert parsed_blk["triggers"] == ["block run"]
    assert parsed_blk["params"] == ["path", "target"]
    assert parsed_blk["shortcut"] is True

    # edit_skill preserves shortcut metadata when updating instructions and updates automation_id
    updated = mgr.edit_skill(
        "sop-module-verification",
        old_text="git_diff(path={{path}})",
        new_text="git_diff(path={{path}}, stat=true)",
        automation_id=42,
    )
    assert updated["shortcut"] is True
    assert updated["verified"] is True
    assert updated["source"] == "ouroboros"
    assert updated["shortcut_label"] == "Verify Module"
    assert updated["params"] == ["path", "target"]
    assert updated["automation_id"] == 42
    assert "stat=true" in updated["instructions"]

    # list_shortcuts returns only shortcut-enabled skills (and respects verified_only)
    mgr.create_skill(
        name="Draft Shortcut",
        description="Unverified shortcut",
        instructions="1. Step one ok\n2. Step two ok",
        triggers=["draft shortcut"],
        shortcut=True,
        verified=False,
    )
    all_sc = mgr.list_shortcuts()
    assert [s["slug"] for s in all_sc] == ["draft-shortcut", "sop-module-verification"]
    ver_sc = mgr.list_shortcuts(verified_only=True)
    assert [s["slug"] for s in ver_sc] == ["sop-module-verification"]
    assert ver_sc[0]["automation_id"] == 42


def test_skill_validate_gate_checks_and_rejections(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")
    reg = ToolRegistry()
    _register_dummy_tool(reg, "file_read")
    _register_dummy_tool(reg, "shell_exec")
    _register_dummy_tool(reg, "forbidden_op", tier=ToolTier.BLOCKED)

    # 1. Valid parameterized skill passes all 5 checks
    good_payload = {
        "slug": "good-workflow",
        "name": "Good Workflow",
        "description": "Verify config and run test suite",
        "triggers": ["verify config", "/good-workflow"],
        "instructions": (
            "# Good Workflow\n\n"
            "## Parameters\n- `{{config_path}}`\n- `{{api_key}}`\n\n"
            "## Proven Steps\n"
            "1. `file_read(path={{config_path}}, api_key={{api_key}})`\n"
            "2. `shell_exec(command=\"pytest tests/test_config.py\")`\n"
        ),
        "shortcut": True,
        "shortcut_label": "Verify Config",
        "source": "ouroboros",
        "verified": True,
        "run_prompt": "Run /good-workflow with config_path={{config_path}}",
        "params": ["config_path", "api_key"],
        "playbook_signature": "file_read -> shell_exec[pytest]",
    }
    res_good = mgr.validate_skill(good_payload, tool_registry=reg)
    assert res_good["valid"] is True
    assert res_good["ok"] is True
    assert res_good["step_count"] == 2
    assert res_good["referenced_tools"] == ["file_read", "shell_exec"]
    assert res_good["unknown_tools"] == []
    assert all(res_good["checks"].values())

    # 2. Prose-only SOP passes even with tool_registry provided
    prose_res = mgr.validate_skill(
        {
            "name": "Release Smoke Verification",
            "description": "Pre-release checklist",
            "triggers": ["release smoke"],
            "instructions": "## Proven Steps\n1. Run compileall across core/\n2. Run targeted pytest suite\n",
        },
        tool_registry=reg,
    )
    assert prose_res["valid"] is True
    assert prose_res["referenced_tools"] == []

    # 3. Single-step & stub instructions rejected
    stub_res = mgr.validate_skill(
        {
            "name": "Stub Skill",
            "description": "Too short",
            "triggers": ["stub skill"],
            "instructions": "1. Follow learned sequence.",
        }
    )
    assert stub_res["valid"] is False
    assert stub_res["checks"]["actionable_steps"] is False

    # 4. Empty / invalid triggers rejected
    no_trig_res = mgr.validate_skill(
        {
            "name": "No Trigger",
            "description": "Missing trigger",
            "triggers": [],
            "instructions": "1. Inspect files carefully\n2. Run tests cleanly",
        }
    )
    assert no_trig_res["valid"] is False
    assert no_trig_res["checks"]["trigger_smoke_test"] is False

    bad_trig_res = mgr.validate_skill(
        {
            "name": "Bad Trigger",
            "description": "Too short trigger",
            "triggers": ["x"],
            "instructions": "1. Inspect files carefully\n2. Run tests cleanly",
        }
    )
    assert bad_trig_res["valid"] is False
    assert bad_trig_res["checks"]["trigger_smoke_test"] is False

    # 5. Hardcoded secrets & ephemeral IDs rejected
    for bad_body in (
        "1. Use token sk-proj-1234567890abcdefghijklmnop\n2. Run check script",
        "1. Export ghp_1234567890abcdefghijklmnopqrstuv\n2. Push code cleanly",
        "1. Set api_key=supersecretvalue12345\n2. Call endpoint cleanly",
        "1. Execute Accord mtg-09fc90b7 review\n2. Archive results cleanly",
        "1. Audit 123e4567-e89b-12d3-a456-426614174000\n2. Close ticket cleanly",
    ):
        bad_sec = mgr.validate_skill(
            {
                "name": "Unsafe Skill",
                "description": "Contains bad content",
                "triggers": ["unsafe skill"],
                "instructions": bad_body,
            }
        )
        assert bad_sec["valid"] is False
        assert bad_sec["checks"]["no_secrets_or_ephemeral"] is False

    # 6. Unknown or BLOCKED tools rejected when tool_registry is passed
    bad_tool_res = mgr.validate_skill(
        {
            "name": "Broken Tool Skill",
            "description": "Calls unknown and blocked tools",
            "triggers": ["broken tool"],
            "instructions": "1. `nonexistent_magic_tool(x=1)`\n2. `forbidden_op(y=2)`\n",
        },
        tool_registry=reg,
    )
    assert bad_tool_res["valid"] is False
    assert bad_tool_res["checks"]["tool_references"] is False
    assert "nonexistent_magic_tool" in bad_tool_res["unknown_tools"]
    assert "forbidden_op" in bad_tool_res["unknown_tools"]

    # 7. Unclosed SKILL.md frontmatter on disk rejected
    broken_dir = mgr.root_dir / "unclosed-fm"
    broken_dir.mkdir(parents=True, exist_ok=True)
    (broken_dir / "SKILL.md").write_text(
        '---\nname: "Unclosed"\ntriggers: ["unclosed"]\n1. Step one ok\n2. Step two ok\n',
        encoding="utf-8",
    )
    unclosed_res = mgr.validate_skill("unclosed-fm")
    assert unclosed_res["valid"] is False
    assert unclosed_res["checks"]["frontmatter_roundtrip"] is False


@pytest.mark.asyncio
async def test_skill_manage_validate_and_shortcuts_actions(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")
    reg = ToolRegistry()
    register_skill_tools(reg)
    _register_dummy_tool(reg, "file_read")
    _register_dummy_tool(reg, "git_status")

    assert reg.resolve_tier("skill_manage", {"action": "validate"}) == ToolTier.READ_ONLY
    assert reg.resolve_tier("skill_manage", {"action": "shortcuts"}) == ToolTier.READ_ONLY

    ctx = ToolContext(skill_manager=mgr, registry=reg)
    r_create = await reg.execute(
        "skill_manage",
        {
            "action": "create",
            "name": "Repo Status Check",
            "description": "Inspect file and git status",
            "instructions": "1. `file_read(path=README.md)`\n2. `git_status`",
            "triggers": ["repo status"],
            "shortcut": True,
            "shortcut_label": "Repo Check",
            "run_prompt": "Run /repo-status-check",
            "params": [],
        },
        ctx,
    )
    assert r_create.ok is True
    slug = json.loads(r_create.output)["skill"]["slug"]

    r_sc = await reg.execute("skill_manage", {"action": "shortcuts"}, ctx)
    assert r_sc.ok is True
    sc_data = json.loads(r_sc.output)
    assert sc_data["count"] == 1
    assert sc_data["shortcuts"][0]["slug"] == slug
    assert sc_data["shortcuts"][0]["shortcut_label"] == "Repo Check"

    r_val_ok = await reg.execute("skill_manage", {"action": "validate", "slug": slug}, ctx)
    assert r_val_ok.ok is True
    assert json.loads(r_val_ok.output)["valid"] is True

    r_val_bad = await reg.execute(
        "skill_manage",
        {
            "action": "validate",
            "name": "Bad Inline",
            "description": "References missing tool",
            "instructions": "1. `missing_tool_xyz(a=1)`\n2. `git_status`",
            "triggers": ["bad inline"],
        },
        ctx,
    )
    assert r_val_bad.ok is False
    bad_payload = json.loads(r_val_bad.output)
    assert bad_payload["valid"] is False
    assert "missing_tool_xyz" in bad_payload["unknown_tools"]


@pytest.mark.asyncio
async def test_automation_manual_trigger_idempotent_shortcut_and_run_now(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "auto_manual.db")
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    shortcut_events: list[dict[str, Any]] = []
    started_events: list[dict[str, Any]] = []
    bus.subscribe("automation.shortcut.registered", lambda ev: shortcut_events.append(dict(ev.payload)))
    bus.subscribe("automation.run.started", lambda ev: started_events.append(dict(ev.payload)))

    woken = [0]

    class _FakeWorker:
        def wake(self) -> None:
            woken[0] += 1

    try:
        eng = AutomationEngine(memory=mem, bus=bus, worker=_FakeWorker())
        reg = ToolRegistry()
        register_automation_tools(reg)
        ctx = ToolContext(memory=mem, bus=bus, automation_engine=eng)

        # automation_create accepts trigger_type='manual'
        r_manual = await reg.execute(
            "automation_create",
            {
                "name": "Quick Audit",
                "trigger_type": "manual",
                "trigger_config": {"skill_slug": "quick-audit"},
                "action_prompt": "Run quick audit",
                "enabled": True,
            },
            ctx,
        )
        assert r_manual.ok is True

        # Idempotent upsert_skill_shortcut creates once, updates in place on repeat
        res1 = await eng.upsert_skill_shortcut(
            "sop-verify-module",
            name="Verify Module",
            action_prompt="Run v1",
            description="Initial version",
            triggers=["verify module"],
            params=["path"],
            playbook_signature="file_read -> shell_exec[pytest]",
        )
        await bus.drain()
        assert res1["ok"] is True
        assert res1["created"] is True
        aid = res1["automation_id"]
        assert isinstance(aid, int) and aid > 0
        assert res1["automation"]["trigger_type"] == "manual"
        assert res1["automation"]["trigger_config"]["skill_slug"] == "sop-verify-module"
        assert len(shortcut_events) == 1
        assert shortcut_events[0]["created"] is True

        res2 = await eng.upsert_skill_shortcut(
            "sop-verify-module",
            name="Verify Module v2",
            action_prompt="Run v2",
            description="Updated version",
            triggers=["verify module", "/sop-verify-module"],
            params=["path", "target"],
            playbook_signature="file_read -> shell_exec[pytest]",
        )
        await bus.drain()
        assert res2["ok"] is True
        assert res2["created"] is False
        assert res2["automation_id"] == aid
        assert res2["automation"]["name"] == "Verify Module v2"
        assert res2["automation"]["action_prompt"] == "Run v2"
        all_autos = mem.list_automations()
        manual_for_slug = [
            a for a in all_autos if (a.get("trigger_config") or {}).get("skill_slug") == "sop-verify-module"
        ]
        assert len(manual_for_slug) == 1
        assert shortcut_events[-1]["created"] is False

        # Manual automations are cleanly ignored by cron, app_event, and system_threshold paths (0.00% idle CPU)
        fired_cron = await eng.evaluate_cron(datetime(2026, 6, 15, 9, 0))
        assert fired_cron == []
        sleep_s = await eng._compute_next_cron_sleep_s(datetime(2026, 6, 15, 9, 0))
        assert sleep_s == 300.0
        await eng._on_app_event(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "Quick Audit"}))
        await eng._on_system_event(Event(topic="sense.system.alert", payload={"kind": "cpu", "cpu_percent": 99}))
        await bus.drain()
        assert started_events == []

        # run_now(aid) executes manual shortcut on isolated auto_<id> background lane
        run_res = await eng.run_now(aid)
        await bus.drain()
        assert run_res["ok"] is True
        assert run_res["thread_id"] == f"auto_{aid}"
        assert run_res["job_id"] is not None
        assert woken[0] == 1
        assert len(started_events) == 1
        assert started_events[0]["automation_id"] == aid
    finally:
        await bus.shutdown()
        mem.close()


@pytest.mark.asyncio
async def test_ouroboros_phase3_clusters_parameterizes_validates_and_registers_shortcuts(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    mem = MemoryStore(tmp_path / "memory.db")
    mem.initialize()
    exp = ExperienceEngine(db_path=tmp_path / "exp.db", bus=bus)
    skills = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")
    auto_eng = AutomationEngine(memory=mem, bus=bus)

    reg = ToolRegistry()
    _register_dummy_tool(reg, "file_read")
    _register_dummy_tool(reg, "shell_exec")
    _register_dummy_tool(reg, "git_diff")

    try:
        # Clusterable workflow: 2 distinct runs (each success_count=1) with varying path/test args
        exp.record_playbook(
            "Verify Module Changes auth",
            "verify module, run targeted tests",
            [
                "file_read(path=core/auth.py)",
                'shell_exec(command="pytest tests/test_auth.py")',
                "git_diff(path=core/auth.py)",
            ],
            summary="Read target module, run matching pytest suite, and inspect git diff.",
        )
        exp.record_playbook(
            "Verify Module Changes billing",
            "verify module, run targeted tests",
            [
                "file_read(path=core/billing.py)",
                'shell_exec(command="pytest tests/test_billing.py")',
                "git_diff(path=core/billing.py)",
            ],
            summary="Read target module, run matching pytest suite, and inspect git diff.",
        )

        # Broken workflow referencing unregistered tool (must be rejected by validation gate)
        for _ in range(2):
            exp.record_playbook(
                "Broken Phantom Deploy",
                "phantom deploy",
                ["phantom_deploy_tool(env=prod)", "file_read(path=README.md)"],
                summary="Uses nonexistent tool.",
            )

        # Single-step trivial workflow (must be skipped)
        for _ in range(3):
            exp.record_playbook(
                "Single Step Ping",
                "ping check",
                ["file_read(path=README.md)"],
                summary="Too trivial to crystallize.",
            )

        # Ephemeral accord workflow (must be skipped)
        for _ in range(2):
            exp.record_playbook(
                "Execute Accord mtg-deadbeef",
                "mtg-deadbeef, execute accord",
                ["file_read(path=a.txt)", "git_diff(path=a.txt)"],
                summary="One-off internal accord.",
            )

        cycles_path = tmp_path / "ouroboros_cycles.json"
        ouro = OuroborosEngine(
            cycles_path=cycles_path,
            bus=bus,
            experience_engine=exp,
            skill_manager=skills,
            memory_store=mem,
            tool_registry=reg,
            automation_engine=auto_eng,
        )

        c1 = await ouro.run_cycle(trigger="manual")
        await bus.drain()

        assert c1["ok"] is True
        p3 = c1["phases"]["synthesize"]
        assert len(c1["skills_synthesized"]) == 1
        slug = c1["skills_synthesized"][0]
        assert p3["skipped_ephemeral"] >= 1
        assert p3["skipped_trivial"] >= 1
        assert p3["clusters_evaluated"] == 2
        assert len(p3["skills_rejected_validation"]) == 1
        assert "phantom_deploy_tool" in " ".join(p3["skills_rejected_validation"][0]["errors"])
        assert p3["shortcuts_registered"] == 1
        assert c1["shortcuts_registered"] == 1

        # Verify synthesized SKILL.md metadata, reused {{path}} + {{target}}, validation, and linked automation_id
        sk = skills.read_skill(slug)
        assert sk is not None
        assert sk["shortcut"] is True
        assert sk["verified"] is True
        assert sk["source"] == "ouroboros"
        assert sk["run_prompt"]
        assert "path" in sk["params"]
        assert "target" in sk["params"]
        assert sk["instructions"].count("{{path}}") >= 2
        assert "file_read(path={{path}})" in sk["instructions"]
        assert "git_diff(path={{path}})" in sk["instructions"]
        assert "pytest {{target}}" in sk["instructions"]
        assert isinstance(sk["automation_id"], int) and sk["automation_id"] > 0

        val_check = skills.validate_skill(slug, tool_registry=reg)
        assert val_check["valid"] is True

        # Broken skill was never written; only 1 skill and 1 manual automation exist
        assert len(skills.list_skills()) == 1
        autos = mem.list_automations()
        assert len(autos) == 1
        assert autos[0]["id"] == sk["automation_id"]
        assert autos[0]["trigger_type"] == "manual"
        assert autos[0]["trigger_config"]["skill_slug"] == slug

        # Second cycle is strictly idempotent (zero duplicate skills or shortcuts)
        c2 = await ouro.run_cycle(trigger="idle")
        assert c2["skills_synthesized"] == []
        assert c2["phases"]["synthesize"]["shortcuts_registered"] == 0
        assert len(skills.list_skills()) == 1
        assert len(mem.list_automations()) == 1

        # Reload preserves cumulative shortcuts_registered counter
        reloaded = OuroborosEngine(cycles_path=cycles_path)
        assert reloaded.get_status()["cumulative"]["shortcuts_registered"] == 1
    finally:
        exp.close()
        mem.close()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_ouroboros_phase3_memory_store_fallback_and_command_center_apis(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "memory_fb.db")
    mem.initialize()
    exp = ExperienceEngine(db_path=tmp_path / "exp_fb.db")
    skills = SkillManager(root_dir=tmp_path / "skills_fb", builtin_dir=tmp_path / "empty_builtin")
    auto_eng = AutomationEngine(memory=mem)

    try:
        for _ in range(2):
            exp.record_playbook(
                "Smoke Suite Check",
                "smoke suite",
                ["Run compileall across core/", "Run targeted pytest suite"],
                summary="Verify compilation and targeted tests.",
            )

        # Explicitly omit automation_engine to exercise memory_store fallback path
        ouro = OuroborosEngine(
            cycles_path=tmp_path / "ouro_fb.json",
            experience_engine=exp,
            skill_manager=skills,
            memory_store=mem,
            automation_engine=None,
        )
        c1 = await ouro.run_cycle(trigger="manual")
        assert c1["ok"] is True
        assert c1["shortcuts_registered"] == 1
        slug = c1["skills_synthesized"][0]
        sk = skills.read_skill(slug)
        assert sk is not None and isinstance(sk["automation_id"], int) and sk["automation_id"] > 0

        # Command Center APIs expose shortcut metadata and execute manual shortcut via POST /api/automations/{aid}/run
        wctx = WorkbenchContext(
            memory=mem,
            skill_manager=skills,
            automation_engine=auto_eng,
            config={"uploads_dir": str(tmp_path / "uploads")},
        )
        client = TestClient(build_workbench_app(wctx))

        r_skills = client.get("/api/skills")
        assert r_skills.status_code == 200
        api_skills = r_skills.json()["skills"]
        assert len(api_skills) == 1
        assert api_skills[0]["shortcut"] is True
        assert api_skills[0]["verified"] is True
        assert api_skills[0]["run_prompt"]
        assert api_skills[0]["automation_id"] == sk["automation_id"]

        r_autos = client.get("/api/automations")
        assert r_autos.status_code == 200
        api_autos = r_autos.json()["automations"]
        assert len(api_autos) == 1
        aid = api_autos[0]["id"]
        assert api_autos[0]["trigger_type"] == "manual"
        assert api_autos[0]["trigger_config"]["skill_slug"] == slug

        r_run = client.post(f"/api/automations/{aid}/run", json={})
        assert r_run.status_code == 200
        assert r_run.json()["ok"] is True
        assert r_run.json()["result"]["ok"] is True
        assert r_run.json()["result"]["thread_id"] == f"auto_{aid}"
    finally:
        exp.close()
        mem.close()


def test_skill_cache_invalidates_on_same_mtime_size_change_and_corrupt_read(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")
    created = mgr.create_skill(
        name="Same Tick Skill",
        description="Tests NTFS same-tick cache invalidation",
        instructions="1. Check state\n2. Verify output",
        triggers=["same tick"],
    )
    slug = created["slug"]
    md_path = Path(created["path"])
    assert mgr.read_skill(slug) is not None
    assert md_path in mgr._file_cache

    # Overwrite with invalid UTF-8 and pin exact same atime_ns/mtime_ns (reproduces same-tick Windows NTFS write)
    orig_st = md_path.stat()
    md_path.write_bytes(b"\xff\xfe\xfd")
    os.utime(md_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    assert mgr.read_skill(slug) is None
    assert md_path not in mgr._file_cache
    assert mgr.list_skills() == []
