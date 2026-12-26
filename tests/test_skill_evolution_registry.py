from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from core.skills import SkillManager
from core.steward import StewardEngine, register_steward_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.skill_evolution import (
    SkillEvolutionRegistry,
    ToolMigrationRule,
    migrate_callers,
)


async def _noop_handler(_args: dict, _ctx: ToolContext) -> ToolResult:
    return ToolResult(ok=True, output="ok", summary="ok")


def test_skill_version_lifecycle_and_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "skill_evolution.json"
    reg = SkillEvolutionRegistry(state_path=state_file)

    rec = reg.register_skill_version(
        "deploy-helper",
        version="v0.9.0",
        tool_deps=["run_shell", "git_status"],
    )
    assert rec.version == "0.9.0"
    assert rec.tool_deps == ("git_status", "run_shell")

    # Invalid semver normalizes safely to 1.0.0
    fallback = reg.register_skill_version("fallback-skill", version="not-a-semver")
    assert fallback.version == "1.0.0"

    p = reg.bump_version("deploy-helper", level="patch", reason="doc tweak")
    assert p.version == "0.9.1"
    assert p.migrated_from == "0.9.0"

    m = reg.bump_version(
        "deploy-helper",
        level="minor",
        reason="tool rename",
        applied_rules=["rule_1"],
    )
    assert m.version == "0.10.0"
    assert m.applied_migrations == ("rule_1",)

    maj = reg.bump_version("deploy-helper", level="major", reason="breaking arg change")
    assert maj.version == "1.0.0"

    history = reg.list_history("deploy-helper")
    assert len(history) == 3
    assert history[-1]["from_version"] == "0.10.0"
    assert history[-1]["to_version"] == "1.0.0"

    reg.save()
    assert state_file.is_file()

    reloaded = SkillEvolutionRegistry(state_path=state_file)
    loaded_rec = reloaded.get_version("deploy-helper")
    assert loaded_rec is not None
    assert loaded_rec.version == "1.0.0"
    assert loaded_rec.applied_migrations == ("rule_1",)
    assert len(reloaded.list_history("deploy-helper")) == 3


def test_migrate_text_tool_and_arg_renames() -> None:
    reg = SkillEvolutionRegistry()
    reg.register_migration(
        ToolMigrationRule(
            rule_id="rename_web_fetch",
            from_tool="old_fetch",
            to_tool="new_fetch",
            from_version="1.0.0",
            to_version="2.0.0",
            arg_renames={"uri": "url", "timeout": "timeout_s"},
            breaking=True,
            transform=lambda s: s.replace("deprecated_flag=True", "strict=True"),
        )
    )

    sample = (
        "1. Use `old_fetch` to load the page.\n"
        '2. Call old_fetch(uri="https://example.com", timeout=10, deprecated_flag=True).\n'
        '3. JSON form: old_fetch({"uri": "https://example.com", "timeout": 5}).\n'
        "4. Unrelated call: keep_me(uri='stay', timeout=1)."
    )
    migrated, applied = reg.migrate_text(sample)
    assert applied == ["rename_web_fetch"]
    assert "`new_fetch`" in migrated
    assert 'new_fetch(url="https://example.com", timeout_s=10, strict=True)' in migrated
    assert 'new_fetch({"url": "https://example.com", "timeout_s": 5})' in migrated
    assert "keep_me(uri='stay', timeout=1)" in migrated

    unchanged, applied_none = reg.migrate_text("No matching tools here.")
    assert unchanged == "No matching tools here."
    assert applied_none == []


def test_migrate_callers_updates_skills_and_is_idempotent(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    skill_mgr = SkillManager(root_dir=skills_dir)
    skill_mgr.create_skill(
        name="Web Check",
        description="Checks a URL",
        instructions="1. Call legacy_fetch(uri='https://example.com').",
        run_prompt="Run legacy_fetch(uri='https://example.com')",
    )
    skill_mgr.create_skill(
        name="Pure Note",
        description="No evolved tools",
        instructions="1. Summarize the note.",
        run_prompt="Summarize it",
    )

    tool_registry = ToolRegistry()
    tool_registry.register(
        ToolSpec(
            name="modern_fetch",
            description="Modern fetch tool",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            source="test",
            handler=_noop_handler,
        )
    )

    state_file = tmp_path / "evo_state.json"
    evo = SkillEvolutionRegistry(state_path=state_file)
    evo.register_migration(
        ToolMigrationRule(
            rule_id="legacy_to_modern_fetch",
            from_tool="legacy_fetch",
            to_tool="modern_fetch",
            arg_renames={"uri": "url"},
            breaking=False,
        )
    )

    report1 = migrate_callers(
        registry=tool_registry,
        skill_manager=skill_mgr,
        evolution_registry=evo,
        state_path=state_file,
    )
    assert report1.ok is True
    assert report1.scanned_skills == 2
    assert report1.migrated_skills == ["web-check"]
    assert report1.version_bumps == {"web-check": ("1.0.0", "1.1.0")}
    assert report1.applied_rules == ["legacy_to_modern_fetch"]
    assert report1.registered_tools == 1

    updated = skill_mgr.read_skill("web-check")
    assert updated is not None
    assert "modern_fetch(url='https://example.com')" in updated["instructions"]
    assert "modern_fetch(url='https://example.com')" in updated["run_prompt"]

    # Second run must be idempotent
    report2 = migrate_callers(
        registry=tool_registry,
        skill_manager=skill_mgr,
        evolution_registry=evo,
        state_path=state_file,
    )
    assert report2.ok is True
    assert report2.migrated_skills == []
    assert report2.version_bumps == {}
    rec = evo.get_version("web-check")
    assert rec is not None
    assert rec.version == "1.1.0"
    assert "modern_fetch" in rec.tool_deps


@pytest.mark.asyncio
async def test_steward_register_tools_dry_run_and_explicit_migrate(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("KIRI_AUTO_MIGRATE_SKILLS", raising=False)
    skills_dir = tmp_path / "skills"
    skill_mgr = SkillManager(root_dir=skills_dir)
    skill_mgr.create_skill(
        name="Status Check",
        description="Checks steward status",
        instructions="1. Call old_steward_ping(target='all').",
        run_prompt="Call old_steward_ping(target='all')",
    )

    evo = SkillEvolutionRegistry()
    evo.register_migration(
        ToolMigrationRule(
            rule_id="steward_ping_v2",
            from_tool="old_steward_ping",
            to_tool="steward_status",
            arg_renames={"target": "scope"},
            breaking=True,
        )
    )

    steward = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
        skill_manager=skill_mgr,
        enabled=False,
    )
    steward._skill_evolution = evo

    registry = ToolRegistry()
    with caplog.at_level(logging.INFO, logger="desktop_friend.steward"):
        register_steward_tools(registry, steward)

    # Default tool load runs in safe dry-run/log-only mode
    dry_mig = steward.get_status()["skill_evolution"]
    assert dry_mig is not None
    assert dry_mig["ok"] is True
    assert dry_mig["dry_run"] is True
    assert dry_mig["migrated_skills"] == []
    assert dry_mig["pending_migrations"] == [
        {
            "slug": "status-check",
            "rules": ["steward_ping_v2"],
            "from_version": "1.0.0",
            "to_version": "2.0.0",
        }
    ]
    assert any("dry-run" in rec.message and "status-check" in rec.message for rec in caplog.records)

    still_old = skill_mgr.read_skill("status-check")
    assert still_old is not None
    assert "old_steward_ping(target='all')" in still_old["instructions"]
    persisted_path = tmp_path / "skill_evolution.json"
    assert not persisted_path.exists()

    # Explicit operator invocation via registered steward_act tool applies the migration
    caplog.clear()
    ctx = ToolContext(memory=None)
    with caplog.at_level(logging.INFO, logger="desktop_friend.steward"):
        res = await registry.execute("steward_act", {"action": "migrate_skills"}, ctx)
    assert res.ok is True
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["dry_run"] is False
    assert payload["migrated_skills"] == ["status-check"]
    assert payload["version_bumps"]["status-check"] == ["1.0.0", "2.0.0"]
    assert any("Skill migration applied" in rec.message and "status-check" in rec.message for rec in caplog.records)

    updated = skill_mgr.read_skill("status-check")
    assert updated is not None
    assert "steward_status(scope='all')" in updated["instructions"]
    assert "steward_status(scope='all')" in updated["run_prompt"]

    assert persisted_path.is_file()
    persisted = json.loads(persisted_path.read_text(encoding="utf-8"))
    assert persisted["versions"]["status-check"]["version"] == "2.0.0"

    # Re-running is idempotent
    res2 = await registry.execute("steward_act", {"action": "migrate_skills"}, ctx)
    assert res2.ok is True
    assert json.loads(res2.output)["migrated_skills"] == []


def test_steward_register_tools_opt_in_env_auto_migrates(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KIRI_AUTO_MIGRATE_SKILLS", "1")
    skills_dir = tmp_path / "skills"
    skill_mgr = SkillManager(root_dir=skills_dir)
    skill_mgr.create_skill(
        name="Ping Helper",
        description="Opt-in auto-migration test",
        instructions="1. Call old_steward_ping(target='repo').",
        run_prompt="Call old_steward_ping(target='repo')",
    )

    evo = SkillEvolutionRegistry()
    evo.register_migration(
        ToolMigrationRule(
            rule_id="steward_ping_v2",
            from_tool="old_steward_ping",
            to_tool="steward_status",
            arg_renames={"target": "scope"},
            breaking=True,
        )
    )

    steward = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
        skill_manager=skill_mgr,
        enabled=False,
    )
    steward._skill_evolution = evo

    registry = ToolRegistry()
    with caplog.at_level(logging.INFO, logger="desktop_friend.steward"):
        register_steward_tools(registry, steward)

    mig = steward.get_status()["skill_evolution"]
    assert mig is not None
    assert mig["ok"] is True
    assert mig["dry_run"] is False
    assert mig["migrated_skills"] == ["ping-helper"]
    assert mig["version_bumps"]["ping-helper"] == ["1.0.0", "2.0.0"]
    assert any("Skill migration applied" in rec.message and "ping-helper" in rec.message for rec in caplog.records)

    updated = skill_mgr.read_skill("ping-helper")
    assert updated is not None
    assert "steward_status(scope='repo')" in updated["instructions"]
    assert "steward_status(scope='repo')" in updated["run_prompt"]
