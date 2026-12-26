from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.belief_graph import BeliefGraph
from core.celestia_reasoner import CelestiaReasoner


def test_refuting_evidence_lowers_confidence_and_marks_disproven(tmp_path: Path) -> None:
    db = tmp_path / "beliefs.sqlite3"
    bg = BeliefGraph(db_path=db)

    h1 = bg.add_hypothesis(
        "Cache latency spike",
        "Redis connection pool exhaustion caused timeouts",
        title="Pool Exhaustion",
        prior=0.6,
    )
    h1_up = bg.record_evidence(
        h1.id,
        polarity="support",
        weight=0.8,
        source="metrics",
        summary="Spike in active connections observed.",
    )
    assert h1_up.confidence > h1.confidence
    assert h1_up.net_evidence == pytest.approx(0.8)
    assert h1_up.status == "supported"

    # Non-falsifier strong refutation drops confidence below disproven threshold.
    h1_down = bg.record_evidence(
        h1.id,
        polarity="refute",
        weight=2.4,
        source="trace",
        summary="Pool utilization stayed below 12% during the incident.",
    )
    assert h1_down.confidence < h1_up.confidence
    assert h1_down.net_evidence == pytest.approx(-1.6)
    assert h1_down.status == "disproven"
    assert "12%" in h1_down.falsification_reason

    # Decisive falsifier immediately marks hypothesis disproven and caps confidence.
    h2 = bg.add_hypothesis(
        "Cache latency spike",
        "DNS resolver outage dropped lookups",
        title="DNS Outage",
        prior=0.7,
    )
    h2_false = bg.record_evidence(
        h2.id,
        polarity="refute",
        weight=0.3,
        source="probe",
        is_falsifier=True,
        summary="DNS p99 latency remained 1.8ms with 0 errors.",
    )
    assert h2_false.status == "disproven"
    assert h2_false.confidence <= 0.10
    assert "1.8ms" in h2_false.falsification_reason


def test_rank_competing_hypotheses_and_persistence(tmp_path: Path) -> None:
    db = tmp_path / "beliefs.sqlite3"
    bg = BeliefGraph(db_path=db)

    topic = "Memory growth in worker"
    strong = bg.add_hypothesis(topic, "Unbounded dict cache retains jobs", title="Cache Leak", prior=0.5)
    moderate = bg.add_hypothesis(topic, "Circular refs delay GC", title="GC Cycle", prior=0.5)
    refuted = bg.add_hypothesis(topic, "OS page cache misreport", title="Page Cache", prior=0.6)

    bg.record_evidence(strong.id, polarity="support", weight=1.4, source="heap", summary="Dict grew 40MB/min.")
    bg.record_evidence(moderate.id, polarity="support", weight=0.6, source="gc", summary="Gen2 collections rose.")
    bg.record_evidence(refuted.id, polarity="refute", weight=1.0, source="proc", is_falsifier=True, summary="RSS grew.")

    ranked = bg.rank_hypotheses(topic)
    assert [h.id for h in ranked] == [strong.id, moderate.id, refuted.id]
    assert ranked[0].net_evidence > ranked[1].net_evidence > ranked[2].net_evidence
    assert ranked[0].status == "supported"

    live_only = bg.rank_hypotheses(topic, include_disproven=False)
    assert [h.id for h in live_only] == [strong.id, moderate.id]

    # Reload from SQLite and verify full persistence.
    bg2 = BeliefGraph(db_path=db)
    reloaded = bg2.rank_hypotheses(topic)
    assert [h.id for h in reloaded] == [strong.id, moderate.id, refuted.id]
    assert reloaded[0].confidence == pytest.approx(ranked[0].confidence)
    assert reloaded[2].status == "disproven"
    assert len(bg2.list_evidence(strong.id)) == 1
    assert bg2.get_hypothesis(refuted.id) is not None


def test_validation_errors(tmp_path: Path) -> None:
    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    h = bg.add_hypothesis("Topic", "Statement")
    with pytest.raises(ValueError):
        bg.record_evidence(h.id, polarity="neutral", summary="Invalid polarity")
    with pytest.raises(ValueError):
        bg.record_evidence(h.id, polarity="support", weight=0.0, summary="Zero weight")
    with pytest.raises(KeyError):
        bg.record_evidence("hyp_missing", polarity="support", summary="No such hypothesis")


@pytest.mark.asyncio
async def test_celestia_reasoner_records_competing_belief_ledger(tmp_path: Path) -> None:
    trees_path = tmp_path / "celestia_trees.json"
    belief_db = tmp_path / "belief_graph.sqlite3"

    async def _branch_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        if "First-Principles" in strategy:
            return {
                "title": "Binary Search Index",
                "proposal": "Use bisect on sorted keys.\n```python\nassert sorted([3, 1, 2]) == [1, 2, 3]\nprint('OK')\n```",
                "scores": {"correctness": 86, "completeness": 82, "elegance": 84, "edge_cases": 80},
            }
        return {
            "title": "Broken Linear Scan",
            "proposal": "Off-by-one scan.\n```python\nassert False, 'index error'\n```",
            "scores": {"correctness": 70, "completeness": 70, "elegance": 70, "edge_cases": 65},
        }

    reasoner = CelestiaReasoner(trees_path=trees_path, belief_db_path=belief_db)
    res = await reasoner.reason(
        "Lookup key in sorted log",
        branches=2,
        depth=1,
        verify_code=True,
        branch_runner=_branch_runner,
    )

    ledger = res["belief_ledger"]
    assert ledger["total_hypotheses"] == 2
    assert ledger["supported_count"] == 1
    assert ledger["disproven_count"] == 1

    by_title = {h["title"]: h for h in ledger["hypotheses"]}
    win = by_title["Binary Search Index"]
    lose = by_title["Broken Linear Scan"]

    assert ledger["leading_hypothesis_id"] == win["id"]
    assert win["status"] == "supported"
    assert win["net_evidence"] > 0
    assert lose["status"] == "disproven"
    assert lose["net_evidence"] < 0
    assert lose["confidence"] <= 0.10

    reloaded = BeliefGraph(db_path=belief_db).summarize_topic("Lookup key in sorted log")
    assert reloaded["leading_hypothesis_id"] == win["id"]
    assert reloaded["disproven_count"] == 1
