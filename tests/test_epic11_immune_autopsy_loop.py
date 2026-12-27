"""Tests for the Immune-to-Autopsy secret-redacted avoidance loop (Epic 11 / backlog #243)."""

from __future__ import annotations

from pathlib import Path
import json

from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.immune_system import ImmuneSystem, register_immune_tools
from core.synapses import immune_autopsy_synapse
from core.tools.registry import ToolRegistry

_OPENAI_SECRET = "sk-live-secret999999999999"
_JWT_SECRET = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
_PASS_SECRET = "topsecret_pw_98765"
_ENV_SECRET = "MY_SUPER_ENV_TOKEN_ABC123456"
_PEM_SECRET = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQ\n-----END PRIVATE KEY-----"


def _assert_no_secrets(obj: object, secrets: list[str]) -> None:
    serialized = json.dumps(obj, ensure_ascii=False, default=str)
    for secret in secrets:
        assert secret not in serialized, f"Secret leaked into output: {secret[:12]}..."


def test_on_quarantine_verdict_redacts_secrets_and_records_rule() -> None:
    immune_autopsy_synapse._reset_bridge_stats()
    engine = FailureAutopsyEngine()

    verdict = {
        "kind": "arena_quarantine",
        "tool": "deploy_helper",
        "isolated": True,
        "quarantined": True,
        "severity": "critical",
        "signature_id": "sig_sec_01",
        "summary": f"KeyError: 'auth_cfg' using api_key={_OPENAI_SECRET}",
        "evidence": {
            "authorization": f"Bearer {_JWT_SECRET}",
            "db_password": f'password="{_PASS_SECRET}"',
            "env_line": f"API_TOKEN={_ENV_SECRET}",
            "key_material": _PEM_SECRET,
        },
    }

    receipt = immune_autopsy_synapse.on_quarantine_verdict(verdict, autopsy_engine=engine)
    assert receipt["ok"] is True
    assert receipt["recorded"] is True
    assert receipt["source_kind"] == "immune_quarantine"
    assert receipt["redacted_count"] >= 4
    assert receipt["tool_name"] == "deploy_helper"

    all_secrets = [_OPENAI_SECRET, _JWT_SECRET, _PASS_SECRET, _ENV_SECRET, "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQ"]
    _assert_no_secrets(receipt, all_secrets)

    rule = engine._rules[receipt["rule_id"]]
    _assert_no_secrets(rule.to_dict(), all_secrets)
    _assert_no_secrets(rule.raw_samples, all_secrets)
    assert "[REDACTED:" in rule.raw_samples[0]

    stats = immune_autopsy_synapse.get_bridge_stats()
    assert stats["verdicts_processed"] == 1
    assert stats["rules_recorded"] == 1
    assert stats["total_redactions"] >= 4


def test_register_immune_tools_wires_arena_isolation_and_forged_tool_quarantine(tmp_path: Path) -> None:
    immune_autopsy_synapse._reset_bridge_stats()
    engine = FailureAutopsyEngine()
    immune = ImmuneSystem(
        ledger_path=tmp_path / "immune_ledger.json",
        data_dir=tmp_path,
    )
    registry = ToolRegistry()
    register_immune_tools(registry, immune, autopsy_engine=engine)

    # 1. Arena failure isolation feeds secret-redacted avoidance rule
    receipt = immune.register_arena_failure_signature(
        signature_id="arena_leak_01",
        code_path="core/tools/unsafe_plugin.py",
        summary=f"KeyError: 'auth_cfg' api_key={_OPENAI_SECRET}",
        severity="high",
        threshold=1,
    )
    assert receipt["isolated"] is True
    assert "avoidance_rules" in receipt
    assert len(receipt["avoidance_rules"]) == 1
    _assert_no_secrets(receipt["avoidance_rules"], [_OPENAI_SECRET])
    assert any(r.source_kind == "immune_quarantine" for r in engine._rules.values())

    # 2. Forged tool quarantine inside auto_heal feeds secret-redacted avoidance rule
    class _FakeForge:
        def __init__(self) -> None:
            self.toggled: list[tuple[str, bool]] = []

        def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "flaky_scraper", "enabled": True}]

        def test_tool(self, name: str) -> dict[str, object]:
            return {
                "ok": False,
                "error": f'ConnectionError with Bearer {_JWT_SECRET} and password="{_PASS_SECRET}"',
            }

        def toggle_tool(self, name: str, enabled: bool) -> None:
            self.toggled.append((name, enabled))

    forge = _FakeForge()
    heal = immune.auto_heal(data_dir=tmp_path, tool_forge=forge)
    assert forge.toggled == [("flaky_scraper", False)]
    assert "avoidance_rules" in heal
    assert len(heal["avoidance_rules"]) == 1
    _assert_no_secrets(heal["avoidance_rules"], [_JWT_SECRET, _PASS_SECRET])
    for rule in engine._rules.values():
        _assert_no_secrets(rule.to_dict(), [_OPENAI_SECRET, _JWT_SECRET, _PASS_SECRET])
        _assert_no_secrets(rule.raw_samples, [_OPENAI_SECRET, _JWT_SECRET, _PASS_SECRET])


def test_non_quarantine_and_empty_verdicts_do_not_pollute_autopsy() -> None:
    immune_autopsy_synapse._reset_bridge_stats()
    engine = FailureAutopsyEngine()

    empty_res = immune_autopsy_synapse.on_quarantine_verdict({}, autopsy_engine=engine)
    assert empty_res["ok"] is True
    assert empty_res["recorded"] is False
    assert empty_res["reason"] == "empty_verdict"

    non_q_res = immune_autopsy_synapse.on_quarantine_verdict(
        {
            "tool": "benign_tool",
            "isolated": False,
            "quarantined": False,
            "summary": f"transient warning api_key={_OPENAI_SECRET}",
        },
        autopsy_engine=engine,
    )
    assert non_q_res["ok"] is True
    assert non_q_res["recorded"] is False
    assert non_q_res["reason"] == "not_quarantined"
    assert len(engine._rules) == 0

    stats = immune_autopsy_synapse.get_bridge_stats()
    assert stats["skipped_non_quarantine"] == 2
    assert stats["rules_recorded"] == 0


def test_failure_autopsy_direct_redaction_flag() -> None:
    engine = FailureAutopsyEngine()
    rule = engine.record_avoidance_rule(
        {"tool": "http_fetch", "error": f"TimeoutError token={_OPENAI_SECRET}"},
        source_kind="immune_quarantine",
    )
    _assert_no_secrets(rule.to_dict(), [_OPENAI_SECRET])
    _assert_no_secrets(rule.raw_samples, [_OPENAI_SECRET])
