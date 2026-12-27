from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.belief_graph import BeliefGraph
from core.bus import Event, EventBus
from core.cognition.belief_ledger_synapse import BeliefLedgerSynapse
from core.council import CouncilEngine, CouncilSeat, register_council_tools
from core.synapses.council_belief_synapse import CouncilBeliefSynapse
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


def test_query_hypotheses_filters_and_governance_stances(tmp_path: Path) -> None:
    db = tmp_path / "beliefs.sqlite3"
    bg = BeliefGraph(db_path=db)
    ledger = BeliefLedgerSynapse(belief_graph=bg)
    syn = CouncilBeliefSynapse(belief_graph=bg, ledger=ledger)

    topic = "Query planner regression"
    h_verified = bg.add_hypothesis(topic, "Index scan avoids full sort", title="Index Scan", prior=0.6)
    bg.record_evidence(h_verified.id, polarity="support", weight=1.2, source="bench", summary="3x faster")
    bg.record_evidence(h_verified.id, polarity="support", weight=0.6, source="plan", summary="Sort removed")
    ledger.register_hypothesis_edge(
        topic=topic,
        hypothesis_id=h_verified.id,
        caller="planner.choose",
        callee="index.scan",
        code_snippet="def choose():\n    return scan()\ndef scan():\n    return 1\n",
        record_evidence=False,
    )

    h_disproven = bg.add_hypothesis(topic, "DNS latency stalled queries", title="DNS Stall", prior=0.6)
    bg.record_evidence(
        h_disproven.id,
        polarity="refute",
        weight=1.0,
        source="probe",
        is_falsifier=True,
        summary="DNS p99 was 1.2ms.",
    )

    h_ungrounded = bg.add_hypothesis(topic, "Memory allocator fragmenting", title="Alloc Frag", prior=0.7)

    h_contested = bg.add_hypothesis(topic, "Lock contention on cache", title="Lock Contention", prior=0.5)
    bg.record_evidence(h_contested.id, polarity="support", weight=0.4, source="prof", summary="Wait seen")
    bg.record_evidence(h_contested.id, polarity="refute", weight=0.4, source="trace", summary="Short waits")

    h_open = bg.add_hypothesis(topic, "Background compaction interference", title="Compaction", prior=0.5)

    all_res = syn.query_hypotheses(topic=topic)
    assert all_res["ok"] is True
    assert all_res["summary"]["total_hypotheses"] == 5
    assert all_res["summary"]["supported_count"] == 1
    assert all_res["summary"]["disproven_count"] == 1
    assert all_res["summary"]["total_ast_edges"] >= 1

    stances = {item["id"]: item["governance_stance"] for item in all_res["hypotheses"]}
    assert stances[h_verified.id] == "verified_lead"
    assert stances[h_disproven.id] == "disproven_reject"
    assert stances[h_ungrounded.id] == "ungrounded_claim"
    assert stances[h_contested.id] == "contested"
    assert stances[h_open.id] == "open_inquiry"

    live_only = syn.query_hypotheses(topic=topic, include_disproven=False)
    assert all(item["status"] != "disproven" for item in live_only["hypotheses"])
    assert live_only["summary"]["total_hypotheses"] == 4

    supported_only = syn.query_hypotheses(topic=topic, status_filter="supported", min_confidence=0.7)
    assert [item["id"] for item in supported_only["hypotheses"]] == [h_verified.id]

    single = syn.query_hypotheses(hypothesis_id=h_disproven.id, include_ast_edges=False)
    assert [item["id"] for item in single["hypotheses"]] == [h_disproven.id]
    assert "ast_edges" not in single["hypotheses"][0]


def test_build_epistemic_context_exact_and_token_overlap(tmp_path: Path) -> None:
    db = tmp_path / "beliefs.sqlite3"
    bg = BeliefGraph(db_path=db)
    syn = CouncilBeliefSynapse(belief_graph=bg)

    h1 = bg.add_hypothesis("Cache eviction tuning", "LRU evicts hot keys under burst traffic", title="LRU Burst")
    bg.record_evidence(h1.id, polarity="refute", weight=1.0, source="sim", is_falsifier=True, summary="Hit rate held at 98%")
    bg.add_hypothesis("Authentication token expiry", "Clock skew invalidates JWT early", title="JWT Skew")

    exact = syn.build_epistemic_context("Cache eviction tuning")
    assert exact["matched_count"] == 1
    assert exact["disproven_count"] == 1
    assert "Hit rate held at 98%" in exact["context_block"]

    overlap = syn.build_epistemic_context("How should we handle JWT authentication skew?")
    assert overlap["matched_count"] == 1
    assert "JWT Skew" in overlap["context_block"]
    assert overlap["context_block"] != exact["context_block"]

    unrelated = syn.build_epistemic_context("Zzz qqq wwww")
    assert unrelated["matched_count"] == 0
    assert unrelated["context_block"] == ""


def test_council_deliberate_injects_context_and_records_belief_ledger(tmp_path: Path) -> None:
    async def _run() -> None:
        db = tmp_path / "beliefs.sqlite3"
        bg = BeliefGraph(db_path=db)
        prior = bg.add_hypothesis("Refactor caching layer", "Unbounded memoization leaks memory", title="Unbounded Leak")
        bg.record_evidence(prior.id, polarity="support", weight=1.0, source="heap", summary="RSS climbed steadily.")

        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        recorded_events: list[Event] = []
        bus.subscribe("synapse.council_belief.*", lambda ev: recorded_events.append(ev))

        seen_prompts: list[tuple[str, str]] = []

        async def _runner(seat: CouncilSeat, phase: str, prompt: str) -> str:
            seen_prompts.append((seat.seat_id, phase + ":" + prompt))
            if phase == "proposals":
                return "Bound cache size.\n```python\ndef evict(cache):\n    return cache.popitem()\n```"
            if phase == "critique":
                return "Watch thread safety during eviction."
            return json.dumps(
                {
                    "agreement_score": 88,
                    "consensus_md": "Use OrderedDict bounded cache.\n```python\ndef trim(d):\n    return len(d)\n```",
                    "key_agreements": ["Bound cache size"],
                    "dissent_and_risks": ["Thread safety"],
                }
            )

        try:
            engine = CouncilEngine(bus=bus, belief_db_path=db)
            res = await engine.deliberate(
                "Refactor caching layer",
                mode="consensus",
                workspace_path=str(tmp_path),
                seat_runner=_runner,
            )
            await bus.drain()

            assert res["ok"] is True
            ledger_info = res["belief_ledger"]
            assert ledger_info["consensus_hypothesis_id"]
            assert len(ledger_info["seat_hypothesis_ids"]) == 3
            assert ledger_info["ast_edges_recorded"] >= 1

            # Round 1 prompts received prior epistemic belief context
            round1 = [p for _sid, p in seen_prompts if p.startswith("proposals:")]
            assert len(round1) == 3
            assert all("EPISTEMIC BELIEF LEDGER CONTEXT" in p and "Unbounded Leak" in p for p in round1)

            # Bus event fired
            assert len(recorded_events) == 1
            assert recorded_events[0].topic == "synapse.council_belief.recorded"

            # Persisted in SQLite and queryable through CouncilEngine
            queried = engine.query_belief_hypotheses(topic="Refactor caching layer")
            assert queried["summary"]["total_hypotheses"] >= 5
            assert queried["summary"]["total_ast_edges"] >= 1
        finally:
            await bus.shutdown()

    asyncio.run(_run())


def test_council_stress_test_proposal_surfaces_disproven_belief_conflict(tmp_path: Path) -> None:
    db = tmp_path / "beliefs.sqlite3"
    bg = BeliefGraph(db_path=db)
    h = bg.add_hypothesis(
        "SQLite WAL vacuum tuning",
        "Running full vacuum every minute cuts read latency",
        title="Frequent Full Vacuum",
    )
    bg.record_evidence(
        h.id,
        polarity="refute",
        weight=1.2,
        source="bench",
        is_falsifier=True,
        summary="Vacuum blocked writers and tripled p99 latency.",
    )

    sample_py = tmp_path / "core" / "sample_wal.py"
    sample_py.parent.mkdir(parents=True, exist_ok=True)
    sample_py.write_text("def run_vacuum():\n    return helper()\ndef helper():\n    return 1\n", encoding="utf-8")

    engine = CouncilEngine(belief_db_path=db)
    conflicted = engine.stress_test_proposal(
        {
            "slug": "sqlite-wal-vacuum-tuning",
            "title": "SQLite WAL vacuum tuning",
            "problem_statement": "Attempt full vacuum every minute for read latency with deterministic fallback.",
            "proposed_architecture": "Add helper inside core/sample_wal.py with error handling and tests.",
            "files_in_scope": ["core/sample_wal.py", "tests/test_sample_wal.py"],
            "acceptance_criteria": ["Latency improves", "Deterministic fallback works"],
        },
        repo_root=tmp_path,
    )
    clean = engine.stress_test_proposal(
        {
            "slug": "unrelated-ui-cleanup",
            "title": "Unrelated tooltip padding",
            "problem_statement": "Adjust tooltip spacing with deterministic layout regression fallback.",
            "proposed_architecture": "Keep change isolated in core/sample_wal.py with clean tests and error checks.",
            "files_in_scope": ["core/sample_wal.py", "tests/test_sample_wal.py"],
            "acceptance_criteria": ["Spacing verified", "Deterministic test passes"],
        },
        repo_root=tmp_path,
    )

    assert conflicted["belief_governance"]["disproven_conflicts"] == 1
    assert conflicted["belief_governance"]["grounded_ast_edges"] >= 1
    assert any(ca["category"] == "disproven_belief_conflict" for ca in conflicted["counter_arguments"])
    assert clean["belief_governance"]["disproven_conflicts"] == 0
    assert conflicted["risk_score"] > clean["risk_score"]


def test_register_council_tools_exposes_council_query_beliefs(tmp_path: Path) -> None:
    async def _run() -> None:
        db = tmp_path / "beliefs.sqlite3"
        engine = CouncilEngine(belief_db_path=db)
        bg = engine.get_belief_synapse()._belief_graph
        h = bg.add_hypothesis("API rate limiter", "Token bucket smooths burst traffic", title="Token Bucket")
        bg.record_evidence(h.id, polarity="support", weight=1.5, source="load_test", summary="Zero 503s under burst")

        reg = ToolRegistry()
        register_council_tools(reg, engine)
        assert reg.resolve_tier("council_query_beliefs", {}) == ToolTier.READ_ONLY

        ctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))
        res = await reg.execute("council_query_beliefs", {"topic": "API rate limiter", "status": "supported"}, ctx)
        assert res.ok is True
        payload = json.loads(res.output)
        assert payload["ok"] is True
        assert payload["summary"]["total_hypotheses"] == 1
        assert payload["hypotheses"][0]["id"] == h.id
        assert "belief ledger (1 hypotheses" in res.summary

        res_by_id = await reg.execute("council_query_beliefs", {"hypothesis_id": h.id}, ctx)
        assert res_by_id.ok is True
        assert json.loads(res_by_id.output)["hypotheses"][0]["title"] == "Token Bucket"

    asyncio.run(_run())
