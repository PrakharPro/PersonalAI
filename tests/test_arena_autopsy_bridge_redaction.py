"""Tests for ArenaAutopsyBridge secret redaction and FailureAutopsy feedback wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.immune_system import ImmuneSystem
from core.security import arena_failure_isolation_hook
from core.security.arena_autopsy_bridge import ArenaAutopsyBridge


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit_nowait(self, event: Any) -> None:
        self.events.append((event.topic, dict(event.payload)))


def test_bridge_redacts_secrets_before_recording_avoidance_rule() -> None:
    api_key = "sk-proj-9876543210abcdefghijklmnop"
    bearer = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    password = "SuperSecretDbPassword123!"

    autopsy = FailureAutopsyEngine()
    bridge = ArenaAutopsyBridge(autopsy_engine=autopsy)
    feedback = bridge.redact_and_record_isolation(
        signature={
            "signature_id": "sig_secret_01",
            "code_path": "core/auth_client.py",
            "kind": "code",
            "severity": "critical",
            "breach_source": "probe_failed",
            "summary": f"AuthError leaking api_key={api_key}",
            "target_excerpt": f"Authorization: Bearer {bearer}",
        },
        target=f"core/auth_client.py password={password}",
        error=f"RuntimeError: failed with {api_key} and Bearer {bearer}",
        probe_output=f"DATABASE_URL=postgres://admin:{password}@db.local/app",
        vulnerabilities=[f"Hardcoded secret {api_key}"],
        isolation_key="core/auth_client.py",
        run_id="run_secret_1",
        isolated=True,
        newly_isolated=True,
    )

    assert feedback.recorded is True
    assert feedback.rule_id.startswith("avoid_")
    assert feedback.redaction_count > 0
    assert feedback.avoidance_rule is not None

    serialized = json.dumps(feedback.to_dict())
    for leaked in (api_key, bearer, password):
        assert leaked not in serialized
    assert "[REDACTED:" in feedback.redacted_summary
    assert feedback.avoidance_rule["source_kind"] == "arena_isolation"

    stats = bridge.get_stats()
    assert stats["total_recorded"] == 1
    assert stats["isolated_rules_created"] == 1
    assert stats["total_redactions"] == feedback.redaction_count


def test_register_arena_failure_triggers_bridge_only_on_isolation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bus = _RecordingBus()
    immune = ImmuneSystem(ledger_path=data_dir / "immune_ledger.json", data_dir=data_dir, bus=bus)
    autopsy = FailureAutopsyEngine()
    bridge = ArenaAutopsyBridge(autopsy_engine=autopsy)
    secret = "sk-ant-abcdef1234567890abcdef1234"

    # First critical failure (count=1 < threshold=2): not yet isolated, no autopsy feedback.
    r1 = arena_failure_isolation_hook.register_arena_failure(
        immune_system=immune,
        target=f"core/danger_sql.py token={secret}",
        kind="code",
        run_id="run_1",
        breach_source="probe_failed",
        probe_output=f"SQL injection leaked {secret}",
        bus=bus,
        autopsy_engine=autopsy,
        autopsy_bridge=bridge,
    )
    assert r1.isolated is False
    assert r1.autopsy_feedback is None
    assert bridge.get_stats()["total_recorded"] == 0

    # Second critical failure (count=2 == threshold=2): isolated -> bridge records redacted rule.
    r2 = arena_failure_isolation_hook.register_arena_failure(
        immune_system=immune,
        target=f"core/danger_sql.py token={secret}",
        kind="code",
        run_id="run_2",
        breach_source="probe_failed",
        probe_output=f"SQL injection leaked {secret}",
        bus=bus,
        autopsy_engine=autopsy,
        autopsy_bridge=bridge,
    )
    assert r2.isolated is True
    assert r2.newly_isolated is True
    assert r2.autopsy_feedback is not None
    assert r2.autopsy_feedback["recorded"] is True
    assert secret not in json.dumps(r2.to_dict())
    assert any(topic == "arena.isolation.autopsy_recorded" for topic, _ in bus.events)
    assert bridge.get_stats()["isolated_rules_created"] == 1


def test_failing_autopsy_engine_does_not_break_isolation_receipt(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    immune = ImmuneSystem(ledger_path=data_dir / "immune_ledger.json", data_dir=data_dir)

    class _BrokenAutopsy:
        def record_avoidance_rule(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("autopsy unavailable")

    bridge = ArenaAutopsyBridge(autopsy_engine=_BrokenAutopsy())  # type: ignore[arg-type]
    for idx in (1, 2):
        receipt = arena_failure_isolation_hook.register_arena_failure(
            immune_system=immune,
            target=f"core/broken_target.py attempt={idx}",
            kind="code",
            breach_source="probe_failed",
            autopsy_bridge=bridge,
        )

    assert receipt.isolated is True
    assert receipt.autopsy_feedback is not None
    assert receipt.autopsy_feedback["recorded"] is False
