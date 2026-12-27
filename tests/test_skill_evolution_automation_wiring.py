from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.automations import AutomationEngine, upsert_proactive_automation_record, upsert_skill_shortcut_record
from core.skills import SkillManager
from core.synapses import skill_evolution_sibling


class _FakeMemory:
    def __init__(self) -> None:
        self._items: list[dict[str, Any]] = []
        self._next_id = 1

    def list_automations(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        if enabled_only:
            return [dict(i) for i in self._items if i.get("enabled", True)]
        return [dict(i) for i in self._items]

    def create_automation(
        self,
        *,
        name: str,
        trigger_type: str,
        trigger_config: dict[str, Any],
        action_prompt: str,
        enabled: bool = True,
    ) -> dict[str, Any]:
        rec = {
            "id": self._next_id,
            "name": name,
            "trigger_type": trigger_type,
            "trigger_config": dict(trigger_config),
            "action_prompt": action_prompt,
            "enabled": bool(enabled),
        }
        self._next_id += 1
        self._items.append(rec)
        return dict(rec)

    def update_automation(
        self,
        aid: int,
        *,
        name: str,
        trigger_type: str,
        trigger_config: dict[str, Any],
        action_prompt: str,
        enabled: bool = True,
    ) -> dict[str, Any] | None:
        for rec in self._items:
            if rec["id"] == aid:
                rec.update(
                    {
                        "name": name,
                        "trigger_type": trigger_type,
                        "trigger_config": dict(trigger_config),
                        "action_prompt": action_prompt,
                        "enabled": bool(enabled),
                    }
                )
                return dict(rec)
        return None


def test_promote_workflow_manual_idempotent_and_links_skill_manager(tmp_path: Path) -> None:
    mem = _FakeMemory()
    mgr = SkillManager(root_dir=tmp_path / "skills")
    sk = mgr.create_skill(
        name="Daily Audit",
        description="Run repository health checks.",
        instructions="1. Check git status.\n2. Run pytest suite.",
        triggers=["daily audit"],
        run_prompt="Run daily audit for {{repo}}",
        params=["repo"],
    )

    rec1, created1 = skill_evolution_sibling.promote_workflow_to_automation(mem, sk, skill_manager=mgr)
    assert created1 is True
    assert rec1["trigger_type"] == "manual"
    assert rec1["trigger_config"]["skill_slug"] == sk["slug"]
    assert rec1["trigger_config"]["one_click"] is True

    reloaded = mgr.read_skill(sk["slug"])
    assert reloaded is not None
    assert reloaded["automation_id"] == rec1["id"]
    assert reloaded["shortcut"] is True

    updated_sk = dict(sk, description="Updated repository health checks.")
    rec2, created2 = skill_evolution_sibling.promote_workflow_to_automation(mem, updated_sk, skill_manager=mgr)
    assert created2 is False
    assert rec2["id"] == rec1["id"]
    assert rec2["trigger_config"]["description"] == "Updated repository health checks."


def test_promote_workflow_infers_cron_and_event_triggers() -> None:
    mem = _FakeMemory()
    cron_rec, cron_created = skill_evolution_sibling.promote_workflow_to_automation(
        mem,
        {
            "slug": "nightly-digest",
            "name": "Nightly Digest",
            "schedule": "0 22 * * *",
            "action_prompt": "Summarize today's commits.",
        },
    )
    assert cron_created is True
    assert cron_rec["trigger_type"] == "cron"
    assert cron_rec["trigger_config"]["expr"] == "0 22 * * *"

    file_rec, file_created = skill_evolution_sibling.promote_workflow_to_automation(
        mem,
        {
            "slug": "pdf-ingest",
            "name": "PDF Ingest",
            "file_pattern": "*.pdf",
            "watch_path": "inbox",
            "action_prompt": "Parse incoming PDF file.",
        },
    )
    assert file_created is True
    assert file_rec["trigger_type"] == "file_created"
    assert file_rec["trigger_config"]["pattern"] == "*.pdf"
    assert file_rec["trigger_config"]["path"] == "inbox"

    app_rec, app_created = skill_evolution_sibling.promote_workflow_to_automation(
        mem,
        {
            "slug": "build-watch",
            "name": "Build Watch",
            "app_event_pattern": "ci.failed.*",
            "action_prompt": "Inspect failed CI run.",
        },
    )
    assert app_created is True
    assert app_rec["trigger_type"] == "app_event"
    assert app_rec["trigger_config"]["pattern"] == "ci.failed.*"


def test_promote_workflow_rejects_secrets_and_ephemeral_ids() -> None:
    mem = _FakeMemory()
    with pytest.raises(ValueError, match="secret or ephemeral"):
        skill_evolution_sibling.promote_workflow_to_automation(
            mem,
            {
                "slug": "leaky-skill",
                "name": "Leaky Skill",
                "action_prompt": "Call API with sk-1234567890abcdefghijklmnop",
            },
        )
    with pytest.raises(ValueError, match="secret or ephemeral"):
        skill_evolution_sibling.promote_workflow_to_automation(
            mem,
            {
                "slug": "ephem-skill",
                "name": "Ephem Skill",
                "action_prompt": "Finish task mtg-deadbeef1234",
            },
        )


def test_automations_upsert_paths_delegate_to_sibling() -> None:
    mem = _FakeMemory()
    sc1, c1 = upsert_skill_shortcut_record(
        mem,
        "quick-lint",
        name="Quick Lint",
        action_prompt="Run ruff check",
        description="Lint workspace",
        triggers=["quick lint"],
        params=["path"],
        shortcut_label="Lint",
    )
    assert c1 is True
    assert sc1["trigger_type"] == "manual"
    assert sc1["trigger_config"]["skill_slug"] == "quick-lint"
    assert sc1["trigger_config"]["shortcut_label"] == "Lint"

    sc2, c2 = upsert_skill_shortcut_record(
        mem,
        "quick-lint",
        name="Quick Lint v2",
        action_prompt="Run ruff check --fix",
    )
    assert c2 is False
    assert sc2["id"] == sc1["id"]

    pr1, pc1 = upsert_proactive_automation_record(
        mem,
        name="Morning Check",
        trigger_type="cron",
        trigger_config={"expr": "0 9 * * *"},
        action_prompt="Check system health",
        dedupe_signature="morning-health",
        source="steward",
    )
    assert pc1 is True
    assert pr1["trigger_config"]["steward_signature"] == "morning-health"

    pr2, pc2 = upsert_proactive_automation_record(
        mem,
        name="Morning Check Updated",
        trigger_type="cron",
        trigger_config={"expr": "30 9 * * *"},
        action_prompt="Check system health thoroughly",
        dedupe_signature="morning-health",
        source="steward",
    )
    assert pc2 is False
    assert pr2["id"] == pr1["id"]


def test_automation_engine_activates_promoted_workflows_live() -> None:
    mem = _FakeMemory()
    state = SimpleNamespace(active_skill_shortcuts=[])
    engine = AutomationEngine(memory=mem, state=state)

    sc_res = asyncio.run(
        engine.upsert_skill_shortcut(
            "lint-fast",
            name="Lint Fast",
            action_prompt="Run ruff check",
            shortcut_label="Lint",
            triggers=["lint fast"],
        )
    )
    assert sc_res["ok"] is True and sc_res["activated"] is True
    aid = sc_res["automation_id"]
    assert aid in engine._active_shortcuts
    assert engine._wake_event.is_set() is True
    assert any(s["automation_id"] == aid and s["skill_slug"] == "lint-fast" for s in state.active_skill_shortcuts)

    pr_res = asyncio.run(
        engine.upsert_proactive_automation(
            name="Nightly Health",
            trigger_type="cron",
            trigger_config={"expr": "0 3 * * *"},
            action_prompt="Run health report",
            dedupe_signature="nightly-health",
        )
    )
    assert pr_res["ok"] is True and pr_res["activated"] is True
    assert pr_res["automation_id"] in engine._active_automations
