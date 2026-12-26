from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import subprocess
import sys
from typing import Any

from core.brain import BrainConfig, BrainResponse, HybridBrain
from core.tools.builtins import register_builtin_tools
from core.tools.evolution import (
    TOOL_EVOLUTION_APPLY_ENV,
    TOOL_EVOLUTION_FLAG_ENV,
    MigrationGate,
    MigrationGateConfig,
    ToolEvolutionRegistry,
    run_evolution_cli,
)
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.skill_evolution import ToolMigrationRule


class _FakeSkillManager:
    def __init__(self, skills: list[dict[str, Any]]) -> None:
        self._skills = [dict(s) for s in skills]
        self.edits: list[dict[str, Any]] = []

    def list_skills(self) -> list[dict[str, Any]]:
        return [dict(s) for s in self._skills]

    def edit_skill(self, slug: str, *, instructions: str = "", run_prompt: str = "") -> None:
        self.edits.append({"slug": slug, "instructions": instructions, "run_prompt": run_prompt})
        for sk in self._skills:
            if sk.get("slug") == slug:
                sk["instructions"] = instructions
                sk["run_prompt"] = run_prompt


def _make_sample_rule() -> ToolMigrationRule:
    return ToolMigrationRule(
        rule_id="old_tool_to_new_v2",
        from_tool="old_search_tool",
        to_tool="new_search_tool",
        from_version="1.0.0",
        to_version="2.0.0",
        arg_renames={"q": "query"},
    )


def _make_sample_skill_manager() -> _FakeSkillManager:
    return _FakeSkillManager(
        [
            {
                "slug": "web-finder",
                "version": "1.0.0",
                "instructions": "Call old_search_tool(q='cats') via `old_search_tool`.",
                "run_prompt": "Use old_search_tool(q=topic).",
            }
        ]
    )


def test_default_off_gate_skips_and_logs_audit(tmp_path: Path, monkeypatch: Any, caplog: Any) -> None:
    monkeypatch.delenv(TOOL_EVOLUTION_FLAG_ENV, raising=False)
    monkeypatch.delenv(TOOL_EVOLUTION_APPLY_ENV, raising=False)
    state_file = tmp_path / "evo_state.json"
    audit_file = tmp_path / "evo_audit.jsonl"
    gate = MigrationGate(
        MigrationGateConfig.from_env(state_path=state_file, audit_log_path=audit_file, caller="unit_test")
    )
    evo = ToolEvolutionRegistry(state_path=state_file, gate=gate, rules=[_make_sample_rule()])
    skills = _make_sample_skill_manager()

    with caplog.at_level(logging.INFO, logger="core.tools.evolution.migration_gate"):
        result = evo.run_gated_migration(skill_manager=skills)

    assert result["ok"] is True
    assert result["gated"] is True
    assert result["executed"] is False
    assert result["decision"] == "skipped_disabled"
    assert skills.edits == []
    assert not state_file.exists()
    assert audit_file.is_file()
    assert any(
        "Tool evolution audit | caller=unit_test decision=skipped_disabled dry_run=True" in rec.getMessage()
        and "reason=Disabled by opt-in gate" in rec.getMessage()
        for rec in caplog.records
    )


def test_opt_in_dry_run_reports_pending_without_mutating(tmp_path: Path, monkeypatch: Any, caplog: Any) -> None:
    monkeypatch.setenv(TOOL_EVOLUTION_FLAG_ENV, "1")
    monkeypatch.delenv(TOOL_EVOLUTION_APPLY_ENV, raising=False)
    state_file = tmp_path / "evo_state.json"
    evo = ToolEvolutionRegistry(state_path=state_file, rules=[_make_sample_rule()])
    skills = _make_sample_skill_manager()

    with caplog.at_level(logging.INFO, logger="core.tools.evolution.migration_gate"):
        result = evo.run_gated_migration(skill_manager=skills)

    assert result["ok"] is True
    assert result["gated"] is False
    assert result["executed"] is True
    assert result["decision"] == "dry_run"
    assert result["dry_run"] is True
    assert skills.edits == []
    assert len(result["report"]["pending_migrations"]) == 1
    assert any(
        "Tool evolution audit |" in rec.getMessage()
        and "decision=dry_run" in rec.getMessage()
        and "pending=1" in rec.getMessage()
        and "rules=old_tool_to_new_v2" in rec.getMessage()
        for rec in caplog.records
    )


def test_opt_in_apply_persists_and_is_idempotent(tmp_path: Path, monkeypatch: Any, caplog: Any) -> None:
    monkeypatch.setenv(TOOL_EVOLUTION_FLAG_ENV, "1")
    monkeypatch.setenv(TOOL_EVOLUTION_APPLY_ENV, "1")
    state_file = tmp_path / "evo_state.json"
    audit_file = tmp_path / "evo_audit.jsonl"
    gate = MigrationGate(
        MigrationGateConfig.from_env(state_path=state_file, audit_log_path=audit_file, caller="unit_test")
    )
    evo = ToolEvolutionRegistry(state_path=state_file, gate=gate, rules=[_make_sample_rule()])
    skills = _make_sample_skill_manager()

    with caplog.at_level(logging.INFO, logger="core.tools.evolution.migration_gate"):
        first = evo.run_gated_migration(skill_manager=skills)
        second = evo.run_gated_migration(skill_manager=skills)

    assert first["decision"] == "applied"
    assert first["report"]["migrated_skills"] == ["web-finder"]
    assert len(skills.edits) == 1
    assert "new_search_tool(query='cats')" in skills.edits[0]["instructions"]
    assert state_file.is_file()
    assert second["decision"] == "applied"
    assert second["report"]["migrated_skills"] == []
    lines = audit_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["decision"] == "applied"
    assert any(
        "Tool evolution audit | caller=unit_test decision=applied dry_run=False scanned=1 migrated=1 pending=0"
        in rec.getMessage()
        for rec in caplog.records
    )


def test_hybrid_brain_live_runtime_hook(monkeypatch: Any) -> None:
    monkeypatch.delenv(TOOL_EVOLUTION_FLAG_ENV, raising=False)
    monkeypatch.delenv(TOOL_EVOLUTION_APPLY_ENV, raising=False)

    stub_resp = BrainResponse(
        mood="chill",
        delay_seconds=0.0,
        bubble="ok",
        follow_up_mode="none",
        provider="nvidia",
        model="stub",
    )

    async def _fake_loop(*_args: Any, **_kwargs: Any) -> BrainResponse:
        return stub_resp

    # Default off: hook does not run migration
    brain_off = HybridBrain(config=BrainConfig(tool_evolution_enabled=False))
    monkeypatch.setattr(brain_off, "_run_tool_loop", _fake_loop)
    reg = ToolRegistry()
    ctx = ToolContext(state=None, memory=None, skill_manager=_make_sample_skill_manager())
    asyncio.run(brain_off.respond_with_tools("hello", registry=reg, tool_ctx=ctx))
    assert brain_off._tool_evolution_checked is True
    assert brain_off._last_tool_evolution_report is None

    # Opted in: respond_with_tools calls live hook and populates report in dry-run mode
    brain_on = HybridBrain(config=BrainConfig(tool_evolution_enabled=True))
    monkeypatch.setattr(brain_on, "_run_tool_loop", _fake_loop)
    meta_events: list[dict[str, Any]] = []
    asyncio.run(brain_on.respond_with_tools("hello", registry=reg, tool_ctx=ctx, on_meta=meta_events.append))
    assert brain_on._tool_evolution_checked is True
    assert brain_on._last_tool_evolution_report is not None
    assert brain_on._last_tool_evolution_report["executed"] is True
    assert brain_on._last_tool_evolution_report["decision"] == "dry_run"
    assert any("tool_evolution" in ev for ev in meta_events)


def test_evolution_cli_flags(tmp_path: Path, capsys: Any) -> None:
    state_file = tmp_path / "cli_state.json"
    audit_file = tmp_path / "cli_audit.jsonl"

    assert run_evolution_cli(["--status", "--state-path", str(state_file), "--json"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["state_path"] == str(state_file)
    assert status_out["rule_count"] == 0

    assert (
        run_evolution_cli(
            ["--dry-run", "--state-path", str(state_file), "--audit-log", str(audit_file), "--json"]
        )
        == 0
    )
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["decision"] == "dry_run"
    assert dry_out["dry_run"] is True

    assert (
        run_evolution_cli(
            ["--apply", "--state-path", str(state_file), "--audit-log", str(audit_file), "--json"]
        )
        == 0
    )
    apply_out = json.loads(capsys.readouterr().out)
    assert apply_out["decision"] == "applied"
    assert apply_out["dry_run"] is False

    assert (
        run_evolution_cli(["--status", "--dry-run", "--state-path", str(state_file), "--json"]) == 0
    )
    combo_out = json.loads(capsys.readouterr().out)
    assert combo_out["decision"] == "dry_run"
    assert "status" in combo_out

    assert run_evolution_cli(["--dry-run", "--apply"]) == 2
    err_out = capsys.readouterr().err
    assert "mutually exclusive" in err_out


def test_builtin_tool_and_package_cli_entrypoint(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_builtin_tools(reg)
    assert reg.get("tool_evolution_migrate") is not None

    state_file = tmp_path / "builtin_evo.json"
    ctx = ToolContext(state=None, memory=None, skill_manager=_make_sample_skill_manager())

    res_status = asyncio.run(reg.execute("tool_evolution_migrate", {"action": "status", "state_path": str(state_file)}, ctx))
    assert res_status.ok is True
    assert json.loads(res_status.output)["status"]["state_path"] == str(state_file)

    res_dry = asyncio.run(reg.execute("tool_evolution_migrate", {"action": "dry_run", "state_path": str(state_file)}, ctx))
    assert res_dry.ok is True
    assert json.loads(res_dry.output)["decision"] == "dry_run"

    res_apply = asyncio.run(reg.execute("tool_evolution_migrate", {"action": "apply", "state_path": str(state_file)}, ctx))
    assert res_apply.ok is True
    assert json.loads(res_apply.output)["decision"] == "applied"

    res_bad = asyncio.run(reg.execute("tool_evolution_migrate", {"action": "nope"}, ctx))
    assert res_bad.ok is False

    proc = subprocess.run(
        [sys.executable, "-m", "core.tools.evolution", "--status", "--state-path", str(state_file), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["state_path"] == str(state_file)
