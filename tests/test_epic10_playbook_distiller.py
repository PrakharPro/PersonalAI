"""Unit tests for Epic 10.1: Secret-Redacted Causal Playbook Distiller."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.cognition.playbook_distiller import PlaybookDistiller, distill_verified_playbooks
from core.learning import ExperienceEngine, register_learning_tools
from core.rsi.athena.darwin_singularity import run_darwin_singularity
from core.tools.registry import ToolContext, ToolRegistry

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _sample_traces(canary: str = "sk-live-secret999999") -> list[dict]:
    return [
        {
            "error": f"sqlite3.OperationalError: database is locked (token={canary})",
            "fix_steps": ["enable WAL mode", "set busy_timeout=5000"],
            "succeeded": True,
        },
        {
            "error": f"sqlite3.OperationalError: database is locked (Authorization: Bearer {canary})",
            "fix_steps": ["enable WAL mode", "set busy_timeout=5000"],
            "succeeded": True,
        },
        {
            "error": f"sqlite3.OperationalError: database is locked on write {canary}",
            "fix_steps": ["enable WAL mode", "set busy_timeout=5000"],
            "succeeded": True,
        },
        {
            "error": "sqlite3.OperationalError: database is locked retry",
            "fix_steps": ["enable WAL mode", "set busy_timeout=5000"],
            "succeeded": True,
        },
        {
            "error": "UniqueOneOffAlphaError: random port collision 54321",
            "fix_steps": ["pick ephemeral port"],
            "succeeded": True,
        },
        {
            "error": "UniqueOneOffBetaError: unicode glyph missing in banner",
            "fix_steps": ["replace glyph"],
            "succeeded": True,
        },
        {
            "error": "sqlite3.OperationalError: database is locked failed attempt",
            "fix_steps": ["drop table"],
            "succeeded": False,
        },
    ]


def test_distill_clusters_recurring_traces_redacts_secrets_and_drops_noise() -> None:
    canary = "sk-live-secret999999"
    playbooks = distill_verified_playbooks(_sample_traces(canary), min_occurrences=2)
    assert len(playbooks) == 1

    pb = playbooks[0]
    joined = str(pb)
    assert canary not in joined
    assert "uniqueoneoffalpha" not in joined.lower()
    assert "uniqueoneoffbeta" not in joined.lower()
    assert pb["occurrences"] == 4
    assert pb["redactions_applied"] >= 2
    assert pb["steps"] == ["enable WAL mode", "set busy_timeout=5000"]
    assert pb["active"] is True


def test_negative_roi_eviction_and_positive_retention() -> None:
    distiller = PlaybookDistiller(min_occurrences=2)
    traces = [
        {"error": "TimeoutError: upstream gateway timeout", "fix_steps": ["increase timeout"], "succeeded": True},
        {"error": "TimeoutError: upstream gateway timeout retry", "fix_steps": ["increase timeout"], "succeeded": True},
        {"error": "ConnectionError: pool exhausted", "fix_steps": ["raise max_pool_size"], "succeeded": True},
        {"error": "ConnectionError: pool exhausted on write", "fix_steps": ["raise max_pool_size"], "succeeded": True},
    ]
    playbooks = distiller.distill(traces)
    assert len(playbooks) == 2
    bad_id = next(p["id"] for p in playbooks if "timeout" in p["error_signature"].lower())
    good_id = next(p["id"] for p in playbooks if "pool" in p["error_signature"].lower())

    for _ in range(3):
        updated = distiller.record_replay_outcome(bad_id, succeeded=False)
        assert updated is not None
    assert updated["active"] is False
    assert updated["roi_score"] < 0.0
    assert updated["evicted_reason"] == "negative_roi"

    good = distiller.record_replay_outcome(good_id, succeeded=True)
    assert good is not None and good["active"] is True and good["roi_score"] > 0.0

    active_ids = {p["id"] for p in distiller.active_playbooks()}
    assert bad_id not in active_ids
    assert good_id in active_ids


def test_experience_engine_distill_and_replay_eviction() -> None:
    canary = "sk-live-secret999999"
    engine = ExperienceEngine(":memory:")
    registry = ToolRegistry()
    register_learning_tools(registry, engine)
    spec = registry.get("experience_record")
    assert spec is not None
    ctx = ToolContext()
    try:
        dry_res = asyncio.run(
            spec.handler(
                {"kind": "distill_playbooks", "traces": _sample_traces(canary), "dry_run": True},
                ctx,
            )
        )
        assert dry_res.ok is True
        dry_payload = json.loads(dry_res.output)
        assert len(dry_payload["playbooks"]) == 1
        assert canary not in dry_res.output
        assert engine.list_playbooks() == []

        for _ in range(2):
            engine.distill_turn_experience(
                "update sqlite config",
                [
                    {
                        "tool": "run_sql",
                        "ok": False,
                        "error": f"sqlite3.OperationalError: database is locked (token={canary})",
                    },
                    {"tool": "run_sql", "ok": True, "args": {"pragma": "wal"}},
                ],
                "enabled WAL",
            )

        active = engine._playbook_distiller.active_playbooks()
        assert len(active) == 1
        pb_id = active[0]["id"]
        persisted = engine.list_playbooks()
        assert any(p["title"] == active[0]["title"] for p in persisted)
        assert canary not in str(persisted)

        last_payload: dict = {}
        for _ in range(3):
            res = asyncio.run(
                spec.handler(
                    {"kind": "playbook_replay", "playbook_id": pb_id, "succeeded": False},
                    ctx,
                )
            )
            assert res.ok is True
            last_payload = json.loads(res.output)

        assert last_payload["updated"]["active"] is False
        assert last_payload["active_count"] == 0
        assert not any(p["title"] == active[0]["title"] for p in engine.list_playbooks())
    finally:
        engine.close()


def test_darwin_singularity_passes_l4_causal_experience_skill_distiller() -> None:
    res = run_darwin_singularity(PROJECT_ROOT)
    by_id = {c["id"]: c for c in res["challenges"]}
    challenge = by_id["l4_causal_experience_skill_distiller"]
    assert challenge["passed"] is True, challenge["detail"]
