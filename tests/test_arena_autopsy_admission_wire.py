"""Deterministic tests for wiring FailureAutopsyEngine rules into SimulationArena.run_exam()."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from core.celestia_arena import SimulationArena, register_arena_tools
from core.cognition import nemesis_arena
from core.cognition.arena_autopsy_admission_sibling import apply_autopsy_admission_rules
from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.tools.registry import ToolContext, ToolRegistry


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit_nowait(self, event) -> None:
        self.events.append((event.topic, dict(event.payload)))


def test_run_exam_blocks_repeat_failure_before_dual_oracle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = FailureAutopsyEngine()
    rule = engine.record_avoidance_rule(
        {"tool": "sandbox_exec", "error": "KeyError: 'auth_nonce_missing'"},
        verify=True,
    )
    assert rule.verified is True

    oracle_called = False
    real_eval = nemesis_arena.evaluate_dual_oracle_exam

    def _spy_eval(*args, **kwargs):
        nonlocal oracle_called
        oracle_called = True
        return real_eval(*args, **kwargs)

    monkeypatch.setattr(nemesis_arena, "evaluate_dual_oracle_exam", _spy_eval)

    bus = _RecordingBus()
    arena = SimulationArena(
        arena_path=tmp_path / "arena.json",
        nemesis_vault_path=tmp_path / "nemesis_vault.json",
        autopsy_engine=engine,
        bus=bus,
    )

    res = arena.run_exam(
        {
            "exam_id": "nx_repeat_1",
            "title": "Regression for auth_nonce_missing",
            "problem_statement": "Handles missing auth_nonce_missing key safely",
        },
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.1,
        admit=True,
    )

    assert oracle_called is False
    assert res["ok"] is True
    assert res["blocked"] is True
    assert res["admitted"] is False
    assert res["verdict"] == "BLOCKED"
    assert res["rule_id"] == rule.rule_id
    assert rule.rule_id in res["matched_rule_ids"]
    assert res["admitted_exam"] is None
    assert res["gate"]["admitted"] is False
    assert res["gate"]["autopsy_blocked"] is True
    assert res["gate"]["rule_id"] == rule.rule_id
    assert rule.prevented_errors >= 1
    assert arena.get_nemesis_vault().snapshot()["total_exams"] == 0
    assert any(topic == "arena.exam.blocked" for topic, _ in bus.events)


def test_user_corrections_and_tool_errors_convert_to_admission_rules(tmp_path: Path) -> None:
    engine = FailureAutopsyEngine()
    arena = SimulationArena(
        arena_path=tmp_path / "arena.json",
        nemesis_vault_path=tmp_path / "nemesis_vault.json",
        autopsy_engine=engine,
    )

    blocked = arena.run_exam(
        {
            "exam_id": "nx_corr_1",
            "title": "Use unsafe_pickle_loader for cache",
            "problem_statement": "Re-introduces unsafe_pickle_loader path",
        },
        user_corrections=["Never call 'unsafe_pickle_loader' on untrusted payloads"],
        tool_errors=[{"tool": "cache_tool", "error": "ValueError: unsafe_pickle_loader rejected"}],
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.08,
    )

    assert blocked["blocked"] is True
    assert blocked["admitted"] is False
    assert blocked["rule_id"].startswith("avoid_")
    assert blocked["autopsy_admission"]["synthesized_rule_ids"]
    assert blocked["admitted_exam"] is None


def test_benign_exam_passes_autopsy_gate_and_is_admitted(tmp_path: Path) -> None:
    engine = FailureAutopsyEngine()
    engine.record_avoidance_rule(
        {"tool": "sql_tool", "error": "ValueError: 'drop_table_canary'"},
        verify=True,
    )
    bus = _RecordingBus()
    arena = SimulationArena(
        arena_path=tmp_path / "arena.json",
        nemesis_vault_path=tmp_path / "nemesis_vault.json",
        autopsy_engine=engine,
        bus=bus,
    )

    res = arena.run_exam(
        {
            "exam_id": "nx_benign_1",
            "title": "Verify integer addition boundary",
            "problem_statement": "Checks overflow-safe addition",
        },
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.12,
        admit=True,
    )

    assert res["blocked"] is False
    assert res["admitted"] is True
    assert res["verdict"] == "ADMITTED"
    assert res["rule_id"] == ""
    assert res["admitted_exam"] is not None
    assert res["admitted_exam"]["exam_id"] == "nx_benign_1"
    assert any(topic == "arena.exam.evaluated" for topic, _ in bus.events)


def test_apply_autopsy_admission_rules_ast_match_and_secret_redaction() -> None:
    engine = FailureAutopsyEngine()
    rule = engine.record_avoidance_rule(
        {"tool": "code_tool", "error": "AttributeError: 'legacy_unsafe_hook'"},
        verify=True,
    )
    canary = "sk-live-secret99999999"
    decision = apply_autopsy_admission_rules(
        exam={"exam_id": "nx_ast_1", "title": f"Probe token={canary}"},
        code_snippet=f"def run_check(obj):\n    return obj.legacy_unsafe_hook('{canary}')\n",
        autopsy_engine=engine,
    )

    assert decision["blocked"] is True
    assert decision["admitted"] is False
    assert decision["rule_id"] == rule.rule_id
    blob = json.dumps(decision)
    assert canary not in blob


def test_nemesis_dual_oracle_tool_enforces_autopsy_rules(tmp_path: Path) -> None:
    engine = FailureAutopsyEngine()
    rule = engine.record_avoidance_rule(
        {"tool": "shell_tool", "error": "PermissionError: 'forbidden_root_write'"},
        verify=True,
    )
    arena = SimulationArena(
        arena_path=tmp_path / "arena.json",
        nemesis_vault_path=tmp_path / "nemesis_vault.json",
        autopsy_engine=engine,
    )
    registry = ToolRegistry()
    register_arena_tools(registry, arena=arena)
    ctx = ToolContext(thread_id="test_autopsy_wire")

    tool_res = asyncio.run(
        registry.execute(
            "nemesis_dual_oracle",
            {
                "oracle_passed": True,
                "baseline_passed": False,
                "elapsed_s": 0.1,
                "exam_id": "nx_tool_blocked",
                "title": "Test forbidden_root_write regression",
                "admit": True,
            },
            ctx,
        )
    )
    assert tool_res.ok
    payload = json.loads(tool_res.output)
    assert payload["gate"]["admitted"] is False
    assert payload["gate"]["verdict"] == "BLOCKED"
    assert payload["gate"]["rule_id"] == rule.rule_id
    assert payload["admitted_exam"] is None
    assert tool_res.summary == "nemesis gate BLOCKED"


def test_pruned_and_overbroad_rules_do_not_block(tmp_path: Path) -> None:
    engine = FailureAutopsyEngine()
    pruned_rule = engine.record_avoidance_rule(
        {"tool": "t", "error": "ValueError: 'pruned_trigger_tok'"},
        verify=True,
    )
    pruned_rule.status = "pruned"

    broad_rule = engine.record_avoidance_rule(
        {"tool": "t", "error": "ValueError: 'broad_trigger_tok'"},
        verify=False,
    )
    broad_rule.overbroad = True

    arena = SimulationArena(
        arena_path=tmp_path / "arena.json",
        nemesis_vault_path=tmp_path / "nemesis_vault.json",
        autopsy_engine=engine,
    )
    res = arena.run_exam(
        {
            "exam_id": "nx_clean_1",
            "title": "Mentions pruned_trigger_tok and broad_trigger_tok",
        },
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.1,
        admit=True,
    )
    assert res["blocked"] is False
    assert res["admitted"] is True
    assert res["verdict"] == "ADMITTED"
