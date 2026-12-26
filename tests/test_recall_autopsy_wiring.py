from __future__ import annotations

from pathlib import Path
from typing import Any

from core.celestia_reasoner import CelestiaReasoner
from core.cognition.failure_autopsy import (
    FailureAutopsyEngine,
    extract_failure_signature,
)
from core.recall import DEFAULT_RECALL_DB_PATH, TemporalRecallEngine
from core.synapses.recall_autopsy_hook import attach_recall_to_autopsy


def test_engine_extract_failure_signature_links_temporal_recall_db(tmp_path: Path) -> None:
    recall = TemporalRecallEngine(db_path=tmp_path / "recall.db")
    try:
        relevant = recall.record_snapshot(
            "terminal",
            "pytest failed with KeyError: 'missing_token' while running python_verify",
            app_name="WindowsTerminal",
            window_title="python_verify debug",
        )
        recall.record_snapshot(
            "browser",
            "Completely unrelated recipe for sourdough bread hydration",
            app_name="Chrome",
            window_title="Baking Guide",
        )

        engine = FailureAutopsyEngine(recall_engine=recall)
        sig = engine.extract_failure_signature(
            {"tool": "python_verify", "error": "KeyError: 'missing_token'"}
        )

        trace = sig.recall_trace
        assert trace["status"] == "linked"
        assert trace["signature_id"] == sig.signature_id
        assert len(trace["trace_id"]) == 12
        assert trace["matched_count"] >= 1
        assert trace["snapshots"][0]["snapshot_id"] == relevant["id"]
        assert "missing_token" in trace["top_trigger_context"]
    finally:
        recall.close()


def test_analyze_and_score_rules_propagates_recall_trace() -> None:
    recall = TemporalRecallEngine(db_path=":memory:")
    try:
        recall.record_snapshot(
            "note",
            "config_loader failed due to FileNotFoundError for vault_settings.json",
            app_name="VSCode",
            window_title="config_loader.py",
        )
        engine = FailureAutopsyEngine(recall_engine=recall)
        result = engine.analyze_and_score_rules(
            [{"tool": "config_loader", "error": "FileNotFoundError: 'vault_settings.json'"}]
        )
        assert result["active_count"] == 1
        rule_trace = result["active_rules"][0]["recall_trace"]
        assert rule_trace["status"] == "linked"
        assert rule_trace["matched_count"] == 1
        assert "vault_settings.json" in rule_trace["top_trigger_context"]
    finally:
        recall.close()


def test_module_extract_failure_signature_with_and_without_engine(tmp_path: Path, monkeypatch: Any) -> None:
    missing_db = tmp_path / "does_not_exist.db"
    monkeypatch.setattr("core.synapses.recall_autopsy_hook.DEFAULT_RECALL_DB_PATH", missing_db)
    monkeypatch.setattr("core.synapses.recall_autopsy_hook._DEFAULT_RECALL_ENGINE", None)

    sig_no_engine = extract_failure_signature({"tool": "shell", "error": "TimeoutError: 'slow_op'"})
    assert sig_no_engine.recall_trace["status"] == "no_engine"
    assert sig_no_engine.recall_trace["matched_count"] == 0
    assert sig_no_engine.recall_trace["signature_id"] == sig_no_engine.signature_id
    assert len(sig_no_engine.recall_trace["trace_id"]) == 12
    assert not missing_db.exists()
    assert DEFAULT_RECALL_DB_PATH is not None

    recall = TemporalRecallEngine(db_path=":memory:")
    try:
        recall.record_snapshot("terminal", "slow_op timed out after 30s in shell", app_name="PowerShell")
        sig_with_engine = extract_failure_signature(
            {"tool": "shell", "error": "TimeoutError: 'slow_op'"},
            recall_engine=recall,
        )
        assert sig_with_engine.recall_trace["status"] == "linked"
        assert sig_with_engine.recall_trace["matched_count"] == 1
    finally:
        recall.close()


def test_attach_recall_prefers_query_context_when_available() -> None:
    captured: list[tuple[str, int, float]] = []

    class _QueryContextEngine:
        def query_context(self, query: str, *, limit: int = 3, since_hours: float = 168.0) -> list[dict[str, Any]]:
            captured.append((query, limit, since_hours))
            return [
                {
                    "id": 42,
                    "kind": "window",
                    "app_name": "Editor",
                    "window_title": "auth.py",
                    "snippet": "Edited api_secret check",
                    "created_at": "2026-12-27T00:00:00Z",
                    "score": 0.91,
                }
            ]

    trace = attach_recall_to_autopsy(
        {
            "signature_id": "abc123def456",
            "tool_name": "auth_tool",
            "error_type": "KeyError",
            "trigger_pattern": "api_secret",
            "normalized_message": "KeyError: 'api_secret'",
        },
        recall_engine=_QueryContextEngine(),
        limit=2,
        since_hours=24.0,
    )
    assert len(captured) == 1
    assert captured[0][1] == 2
    assert captured[0][2] == 24.0
    assert "api_secret" in captured[0][0]
    assert trace["status"] == "linked"
    assert trace["snapshots"][0]["snapshot_id"] == 42


def test_recall_engine_exception_is_isolated() -> None:
    class _FailingEngine:
        def retrieve_context(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("sqlite busy")

    engine = FailureAutopsyEngine(recall_engine=_FailingEngine())
    sig = engine.extract_failure_signature({"tool": "db_tool", "error": "OperationalError: 'locked'"})
    assert sig.error_type == "OperationalError"
    assert sig.recall_trace["status"] == "error"
    assert sig.recall_trace["snapshots"] == []
    assert sig.recall_trace["matched_count"] == 0


def test_celestia_reasoner_live_compute_plan_emits_linked_recall_trace(tmp_path: Path) -> None:
    recall = TemporalRecallEngine(db_path=tmp_path / "temporal_recall.db")
    try:
        relevant = recall.record_snapshot(
            "terminal",
            "pytest failed with KeyError: 'missing_token' while running python_verify",
            app_name="WindowsTerminal",
            window_title="python_verify debug",
        )
        reasoner = CelestiaReasoner(
            trees_path=tmp_path / "trees.json",
            recall_engine=recall,
        )
        plan = reasoner.resolve_compute_plan(
            compute_gear="verify",
            tool_errors=[{"tool": "python_verify", "error": "KeyError: 'missing_token'"}],
            mark_rules_injected=False,
        )
        assert len(plan["avoidance_rules"]) == 1
        trace = plan["avoidance_rules"][0]["recall_trace"]
        assert trace["status"] == "linked"
        assert trace["matched_count"] >= 1
        assert trace["snapshots"][0]["snapshot_id"] == relevant["id"]
        assert "missing_token" in trace["top_trigger_context"]
    finally:
        recall.close()
