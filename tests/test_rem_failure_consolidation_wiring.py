from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from core.cognition import failure_autopsy, memory_consolidation


class _FakeEpisodicStore:
    def __init__(self) -> None:
        self.loops: list[dict[str, Any]] = []
        self._next_id = 1

    def create_open_loop(self, **kwargs: Any) -> dict[str, Any]:
        entry = {"id": self._next_id, **kwargs}
        self._next_id += 1
        self.loops.append(entry)
        return entry

    def list_open_loops(self, *, statuses: tuple[str, ...] = ("open", "surfaced"), limit: int = 50) -> list[dict[str, Any]]:
        _ = (statuses, limit)
        return list(self.loops)


def test_consolidate_and_supersede_persists_autopsy_avoidance_to_rem() -> None:
    engine = failure_autopsy.FailureAutopsyEngine()
    engine.record_failure({"tool": "fs_read", "error": "FileNotFoundError: 'missing_cfg.yaml'"})
    engine.record_failure({"tool": "fs_read", "error": "FileNotFoundError: 'missing_cfg.yaml'"})
    store = _FakeEpisodicStore()
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    records = [
        {"id": 1, "content": "symptom: read failed; root_cause: missing_cfg.yaml missing; fix: check path first", "created_at": now.isoformat(), "score": 0.9},
    ]

    res = memory_consolidation.consolidate_and_supersede(
        records,
        autopsy_engine=engine,
        memory_store=store,
        autopsy_query="fs_read missing_cfg.yaml",
        autopsy_min_occurrences=2,
        now=now,
    )

    assert "failure_autopsy_rem" in res
    assert res["stats"]["avoidance_markers_count"] >= 1
    assert res["stats"]["avoidance_persisted_count"] >= 1
    assert res["avoidance_rem_markers"][0]["consolidated"] is True
    assert res["avoidance_rem_markers"][0]["salience"] > 0.0
    assert store.loops
    assert "[rem:" in str(store.loops[0].get("context_summary") or "")
    assert res["avoidance_surfaced"]
    assert res["avoidance_surfaced"][0]["tool_name"] == "fs_read"


def test_consolidate_and_supersede_accepts_explicit_autopsy_rules() -> None:
    store = _FakeEpisodicStore()
    rules = [
        {
            "rule_id": "avoid_demo_1",
            "tool_name": "shell_exec",
            "error_type": "TimeoutError",
            "trigger_pattern": "hang_cmd",
            "avoidance_directive": "Bound timeout before running hang_cmd.",
            "occurrences": 3,
            "verified": True,
            "status": "active",
        }
    ]
    res = memory_consolidation.consolidate_and_supersede(
        [],
        autopsy_rules=rules,
        memory_store=store,
        autopsy_query="shell_exec hang_cmd timeout",
        autopsy_min_occurrences=2,
    )
    assert res["stats"]["avoidance_markers_count"] == 1
    assert res["stats"]["avoidance_persisted_count"] == 1
    assert len(res["avoidance_surfaced"]) >= 1


def test_consolidate_and_supersede_backwards_compatible_without_autopsy() -> None:
    records = [
        {"id": 10, "content": "port = 8080", "created_at": "2026-12-27T10:00:00+00:00", "score": 0.8},
    ]
    res = memory_consolidation.consolidate_and_supersede(records)
    assert "failure_autopsy_rem" not in res
    assert "avoidance_rem_markers" not in res
    assert res["stats"]["active_count"] == 1
