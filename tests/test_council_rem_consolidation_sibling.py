from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from core.belief_graph import BeliefGraph
from core.bus import Event, EventBus
from core.council import CouncilEngine, CouncilSeat
from core.synapses.council_rem_consolidation_sibling import (
    consolidate_council_claims,
    supersede_stale_claims,
)


def test_supersede_stale_claims_missing_disk_path_and_contradiction(tmp_path: Path) -> None:
    live_file = tmp_path / "core" / "live_mod.py"
    live_file.parent.mkdir(parents=True, exist_ok=True)
    live_file.write_text("VALUE = 2\n", encoding="utf-8")

    records = [
        {
            "id": 1,
            "kind": "council_consensus",
            "content": "cache_backend = redis in core/removed_cache.py",
            "created_at": "2026-12-01T10:00:00Z",
            "score": 0.7,
        },
        {
            "id": 2,
            "kind": "council_consensus",
            "content": "retry_limit = 3 for live worker in core/live_mod.py",
            "created_at": "2026-12-02T10:00:00Z",
            "score": 0.75,
        },
        {
            "id": 3,
            "kind": "council_consensus",
            "content": "retry_limit = 5 for live worker in core/live_mod.py",
            "created_at": "2026-12-03T10:00:00Z",
            "score": 0.85,
        },
    ]

    res = supersede_stale_claims(
        records,
        workspace_root=tmp_path,
        now=datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
    )

    assert res["ok"] is True
    superseded_by_id = {r["id"]: r for r in res["superseded"]}
    assert 1 in superseded_by_id
    assert superseded_by_id[1]["supersede_reason"] == "missing_disk_path"
    assert 2 in superseded_by_id
    assert superseded_by_id[2]["supersede_reason"] == "newer_conflicting_record"
    assert superseded_by_id[2]["superseded_by"] == 3

    active_ids = [r["id"] for r in res["active"]]
    assert active_ids == [3]

    supersede_edges = [e for e in res["causal_edges"] if e["relation"] == "supersedes"]
    assert len(supersede_edges) == 2
    assert any(e["from_id"] == 3 and e["to_id"] == 2 and e["reason"] == "newer_conflicting_record" for e in supersede_edges)


def test_consolidate_council_claims_causal_compression_and_bus_event(tmp_path: Path) -> None:
    async def _run() -> None:
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        seen: list[Event] = []
        bus.subscribe("synapse.council_rem.*", lambda ev: seen.append(ev))

        prior_history = [
            {
                "id": "council_old_1",
                "question": "Database timeout mitigation",
                "agreement_score": 82,
                "consensus_md": "symptom: 503 timeout on pool; root_cause: connection leak; fix: added pool recycle",
                "created_at": 1796000000.0,
            }
        ]
        verdict = {
            "id": "council_new_2",
            "question": "Database timeout mitigation",
            "agreement_score": 88,
            "consensus_md": "symptom: 503 timeout on pool; root_cause: connection leak; fix: added pool recycle",
            "key_agreements": ["symptom: 503 timeout on pool; root_cause: connection leak; fix: added pool recycle"],
            "created_at": 1796003600.0,
        }

        try:
            report = consolidate_council_claims(
                verdict,
                prior_history=prior_history,
                workspace_root=tmp_path,
                bus=bus,
                now=datetime.fromtimestamp(1796004000.0, tz=timezone.utc),
            )
            await bus.drain()

            assert report["ok"] is True
            assert report["council_id"] == "council_new_2"
            assert report["verdict_label"] == "approved"
            assert report["stats"]["duplicates_compressed"] >= 1
            relations = {e["relation"] for e in report["causal_edges"]}
            assert "symptom_to_cause" in relations
            assert "cause_to_fix" in relations
            assert "compresses" in relations
            assert len(seen) == 1
            assert seen[0].topic == "synapse.council_rem.consolidated"
            assert seen[0].payload["causal_edge_count"] == len(report["causal_edges"])
        finally:
            await bus.shutdown()

    asyncio.run(_run())


def test_council_engine_deliberate_wires_decide_and_supersedes_stale_beliefs(tmp_path: Path) -> None:
    async def _run() -> None:
        db = tmp_path / "beliefs.sqlite3"
        bg = BeliefGraph(db_path=db)
        old_target = tmp_path / "core" / "obsolete_file.py"
        old_target.parent.mkdir(parents=True, exist_ok=True)
        old_target.write_text("X = 1\n", encoding="utf-8")

        engine = CouncilEngine(belief_db_path=db)

        async def _runner_round1(seat: CouncilSeat, phase: str, prompt: str) -> str:
            if phase == "proposals":
                return "pool_size = 4 using core/obsolete_file.py"
            if phase == "critique":
                return "Verify pool_size under burst."
            return json.dumps({
                "agreement_score": 80,
                "consensus_md": "pool_size = 4 using core/obsolete_file.py",
                "key_agreements": ["pool_size = 4"],
                "dissent_and_risks": ["Burst contention"],
            })

        first = await engine.deliberate(
            "Worker pool sizing",
            workspace_path=str(tmp_path),
            seat_runner=_runner_round1,
        )
        assert "rem_consolidation" in first
        assert first["verdict"] == "approved"

        # Delete the cited file and supersede pool_size in round 2
        old_target.unlink()

        async def _runner_round2(seat: CouncilSeat, phase: str, prompt: str) -> str:
            if phase == "proposals":
                return "pool_size = 16 with bounded queue"
            if phase == "critique":
                return "No obsolete file dependency."
            return json.dumps({
                "agreement_score": 86,
                "consensus_md": "pool_size = 16 with bounded queue",
                "key_agreements": ["pool_size = 16"],
                "dissent_and_risks": ["Memory ceiling"],
            })

        second = await engine.deliberate(
            "Worker pool sizing",
            workspace_path=str(tmp_path),
            seat_runner=_runner_round2,
        )
        rem = second["rem_consolidation"]
        assert rem["ok"] is True
        assert len(rem["superseded_ids"]) >= 1
        assert rem["rem_summary"]["stale_path_count"] >= 1
        assert any(e["relation"] == "supersedes" for e in rem["causal_edges"])
        assert any(r["supersede_reason"] in ("missing_disk_path", "newer_conflicting_record") for r in rem["superseded_claims"])

        # BeliefGraph received refute/falsifier evidence from REM consolidation
        hyps = bg.rank_hypotheses("Worker pool sizing", include_disproven=True, limit=50)
        assert any(h.refute_count > 0 for h in hyps)

    asyncio.run(_run())


def test_council_engine_stress_test_proposal_wires_decide(tmp_path: Path) -> None:
    engine = CouncilEngine()
    engine._history.append({
        "id": "council_stress_prev",
        "title": "Retry tuning",
        "verdict": "caution",
        "agreement_score": 60,
        "dissent_and_risks": ["retry_cap = 2"],
        "created_at": 1796000000.0,
    })

    res = engine.stress_test_proposal(
        {
            "slug": "retry-tuning",
            "title": "Retry tuning",
            "problem_statement": "Update retry_cap = 5 with deterministic fallback and error handling.",
            "proposed_architecture": "Keep change in core/retry.py with explicit exception handling.",
            "files_in_scope": ["core/retry.py", "tests/test_retry.py"],
            "acceptance_criteria": ["Deterministic retry passes", "Fallback on error"],
        },
        repo_root=tmp_path,
    )

    assert "rem_consolidation" in res
    assert res["rem_consolidation"]["ok"] is True
    assert res["verdict"] in ("cleared", "caution", "challenged")
    assert isinstance(res["risk_score"], (int, float))
    assert isinstance(res["agreement_score"], int)


def test_memory_store_propagation_and_empty_verdict_resilience(tmp_path: Path) -> None:
    calls: list[tuple[int, int]] = []

    class _FakeStore:
        def supersede_memory(self, old_id: int, new_id: int) -> None:
            calls.append((old_id, new_id))

    res = supersede_stale_claims(
        [
            {
                "id": 10,
                "memory_id": 101,
                "content": "max_workers = 2",
                "created_at": "2026-12-01T00:00:00Z",
            },
            {
                "id": 11,
                "memory_id": 202,
                "content": "max_workers = 8",
                "created_at": "2026-12-02T00:00:00Z",
            },
        ],
        workspace_root=tmp_path,
        memory_store=_FakeStore(),
    )
    assert calls == [(101, 202)]
    assert res["rem_summary"]["memory_store_superseded"] == 1

    empty_report = consolidate_council_claims({}, workspace_root=tmp_path)
    assert empty_report["ok"] is True
    assert empty_report["claim_records_processed"] == 0
    assert empty_report["superseded_ids"] == []


def test_decide_direct_supersede_stale_claims_and_bus_event_propagation(tmp_path: Path, monkeypatch: Any) -> None:
    from core.cognition import memory_consolidation
    from core.council import register_council_tools
    from core.tools.registry import ToolContext, ToolRegistry

    direct_calls: list[int] = []
    real_supersede = memory_consolidation.supersede_stale_claims

    def _spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        records = args[0] if args else kwargs.get("records", ())
        direct_calls.append(len(records))
        return real_supersede(*args, **kwargs)

    monkeypatch.setattr(memory_consolidation, "supersede_stale_claims", _spy)

    async def _run() -> None:
        db = tmp_path / "beliefs_e2e.sqlite3"
        bg = BeliefGraph(db_path=db)
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        finished_events: list[Event] = []
        rem_events: list[Event] = []
        bus.subscribe("council.finished", lambda ev: finished_events.append(ev))
        bus.subscribe("council.rem.consolidated", lambda ev: rem_events.append(ev))

        stale_file = tmp_path / "core" / "stale_mod.py"
        stale_file.parent.mkdir(parents=True, exist_ok=True)
        stale_file.write_text("MODE = 'old'\n", encoding="utf-8")

        engine = CouncilEngine(bus=bus, belief_db_path=db)
        engine._history.append({
            "id": "council_prior_e2e",
            "question": "Cache backend selection",
            "agreement_score": 78,
            "consensus_md": "cache_mode = legacy using core/stale_mod.py",
            "created_at": 1796000000.0,
        })
        stale_file.unlink()

        async def _fake_brain_respond(prompt: str, **kwargs: Any) -> Any:
            class _Resp:
                bubble = json.dumps({
                    "agreement_score": 88,
                    "consensus_md": "cache_mode = bounded_lru without stale_mod dependency",
                    "key_agreements": ["cache_mode = bounded_lru"],
                    "dissent_and_risks": ["Warmup miss rate"],
                })
                raw_text = bubble
            return _Resp()

        class _FakeBrain:
            async def respond(self, prompt: str, **kwargs: Any) -> Any:
                return await _fake_brain_respond(prompt, **kwargs)

        try:
            reg = ToolRegistry()
            register_council_tools(reg, engine)
            ctx = ToolContext(registry=reg, brain=_FakeBrain(), bus=bus, active_workspace_path=str(tmp_path))
            tool_res = await reg.execute("council_deliberate", {"question": "Cache backend selection"}, ctx)
            await bus.drain()

            assert tool_res.ok is True
            payload = json.loads(tool_res.output)
            rem = payload["rem_consolidation"]
            assert rem["active"]
            assert rem["superseded"]
            assert rem["causal_edges"]
            assert rem["rem_summary"]["superseded_count"] >= 1
            assert rem["stale_claim_supersession"] is not None
            assert payload["causal_rem_edges"] == rem["causal_edges"]

            # Direct call path to memory_consolidation.supersede_stale_claims verified
            assert len(direct_calls) >= 2

            # EventBus propagated causal_edges to live subscribers
            assert len(finished_events) == 1
            assert finished_events[0].payload["causal_edges"]
            assert len(rem_events) == 1
            assert rem_events[0].payload["causal_edges"]
            assert rem_events[0].payload["superseded_ids"]

            # BeliefGraph SQLite persisted refute/falsifier evidence
            hyps = bg.rank_hypotheses("Cache backend selection", include_disproven=True, limit=50)
            assert any(h.refute_count > 0 for h in hyps)
        finally:
            await bus.shutdown()

    asyncio.run(_run())
