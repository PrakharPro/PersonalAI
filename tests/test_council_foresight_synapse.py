from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.council import CouncilEngine
from core.foresight import ForesightEngine, get_upgrade_candidates
from core.synapses.council_foresight_synapse import (
    CouncilForesightSynapse,
    council_foresight_synapse,
)


def _clean_candidate(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "slug": "clean-bounded-module",
        "title": "Clean Bounded Module Upgrade",
        "priority": 7,
        "gap_score": 0.65,
        "problem_statement": "Existing handler misses deterministic fallback checks for malformed payloads.",
        "proposed_architecture": (
            "Add a cohesive helper inside core/sample_mod.py wired into the primary handler "
            "with explicit error fallback and deterministic unit tests."
        ),
        "files_in_scope": ["core/sample_mod.py", "tests/test_sample_mod.py"],
        "acceptance_criteria": [
            "Malformed payloads trigger deterministic fallback without uncaught exception",
            "Targeted pytest suite passes with zero regressions",
        ],
        "touches_overlay": False,
        "source_signals": ["scorecard"],
    }
    base.update(overrides)
    return base


def _risky_candidate(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "slug": "risky-overlay-refactor",
        "title": "Risky Unbounded Overlay Upgrade",
        "priority": 9,
        "gap_score": 0.85,
        "problem_statement": "Needs fix.",
        "proposed_architecture": "Change things.",
        "files_in_scope": [
            "ui/overlay.py",
            "core/a/x.py",
            "core/b/y.py",
            "core/c/z.py",
            "web/src/App.tsx",
            "plugins/p.py",
        ],
        "acceptance_criteria": ["Works"],
        "touches_overlay": True,
        "source_signals": ["arena"],
    }
    base.update(overrides)
    return base


def test_stress_test_distinguishes_clean_vs_risky_candidates() -> None:
    council = CouncilEngine()
    clean_res = council.stress_test_proposal(_clean_candidate())
    risky_res = council.stress_test_proposal(_risky_candidate())

    assert clean_res["verdict"] == "cleared"
    assert risky_res["verdict"] == "challenged"
    assert clean_res["agreement_score"] > risky_res["agreement_score"]
    assert clean_res["risk_score"] < risky_res["risk_score"]
    assert clean_res["confidence_adjustment"] > risky_res["confidence_adjustment"]

    risky_categories = {ca["category"] for ca in risky_res["counter_arguments"]}
    assert "overlay_budget_risk" in risky_categories
    assert "underspecified_architecture" in risky_categories
    assert "missing_test_scope" in risky_categories
    assert "unverified_high_confidence" in risky_categories
    assert "broad_blast_radius" in risky_categories
    assert "high_coupling" in risky_categories

    # History records both stress tests
    history = council.list_deliberations(limit=10)
    assert len(history) == 2
    assert {h["slug"] for h in history} == {"clean-bounded-module", "risky-overlay-refactor"}


def test_stress_test_inspects_real_file_loc_on_disk(tmp_path: Path) -> None:
    small_file = tmp_path / "core" / "small.py"
    large_file = tmp_path / "core" / "large.py"
    small_file.parent.mkdir(parents=True, exist_ok=True)
    small_file.write_text("\n".join(f"x_{i} = {i}" for i in range(25)), encoding="utf-8")
    large_file.write_text("\n".join(f"y_{i} = {i}" for i in range(860)), encoding="utf-8")

    council = CouncilEngine()
    res_small = council.stress_test_proposal(
        _clean_candidate(files_in_scope=["core/small.py", "tests/test_small.py"]),
        repo_root=tmp_path,
    )
    res_large = council.stress_test_proposal(
        _clean_candidate(files_in_scope=["core/large.py", "tests/test_large.py"]),
        repo_root=tmp_path,
    )

    assert all(ca["category"] != "large_file_growth" for ca in res_small["counter_arguments"])
    assert any(
        ca["category"] == "large_file_growth" and "860 LOC" in ca["argument"]
        for ca in res_large["counter_arguments"]
    )
    assert res_large["risk_score"] > res_small["risk_score"]


def test_synapse_reorders_challenged_below_cleared_within_same_priority() -> None:
    risky = _risky_candidate(priority=8, gap_score=0.80)
    clean = _clean_candidate(priority=8, gap_score=0.72)

    reviewed, report = council_foresight_synapse([risky, clean])

    assert report["status"] == "reviewed"
    assert report["candidate_count"] == 2
    assert report["reviewed_count"] == 2
    assert report["cleared_count"] == 1
    assert report["challenged_count"] == 1
    assert report["reordered"] is True
    assert [c["slug"] for c in reviewed] == ["clean-bounded-module", "risky-overlay-refactor"]

    for item in reviewed:
        assert "council" in item["source_signals"]
        crev = item["council_review"]
        assert set(crev.keys()) >= {
            "verdict",
            "agreement_score",
            "risk_score",
            "adjusted_gap_score",
            "counter_arguments",
            "dissent_and_risks",
            "mitigations",
        }


def test_synapse_handles_failing_council_engine_with_dead_letter() -> None:
    class _BrokenCouncil:
        def stress_test_proposal(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("boom")

    syn = CouncilForesightSynapse()
    reviewed, report = syn.review_candidates([_clean_candidate()], council_engine=_BrokenCouncil())

    assert len(reviewed) == 1
    assert reviewed[0]["council_review"]["verdict"] == "error"
    assert report["reviewed_count"] == 0
    assert syn.total_failures == 1
    assert len(syn.dead_letters) == 1
    assert "boom" in syn.dead_letters[0]["error"]


def test_foresight_get_upgrade_candidates_triggers_council_and_events(tmp_path: Path) -> None:
    async def _run() -> None:
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        events: list[Event] = []
        bus.subscribe("council.*", lambda ev: events.append(ev))
        bus.subscribe("synapse.council_foresight.*", lambda ev: events.append(ev))
        bus.subscribe("foresight.horizon.*", lambda ev: events.append(ev))

        council = CouncilEngine(bus=bus)
        engine = ForesightEngine(tmp_path / "foresight.db", bus=bus)
        try:
            extra = [
                _risky_candidate(
                    priority=10,
                    gap_score=0.90,
                    files_in_scope=[
                        "core/a/x.py",
                        "core/b/y.py",
                        "core/c/z.py",
                        "core/d/w.py",
                        "web/src/App.tsx",
                        "plugins/p.py",
                    ],
                ),
                _clean_candidate(priority=10, gap_score=0.80),
            ]
            eng_cands = engine.get_upgrade_candidates(
                extra_candidates=extra,
                council_engine=council,
                repo_root=tmp_path,
                scope_mode="balanced",
                limit=2,
            )
            await bus.drain()

            # Challenged candidate is filtered out by default; council runs strictly once per candidate
            assert [c["slug"] for c in eng_cands] == ["clean-bounded-module"]
            assert all("council_review" in c for c in eng_cands)
            assert all("council" in c.get("source_signals", []) for c in eng_cands)
            assert len(council.list_deliberations(limit=10)) == 2

            topics = {ev.topic for ev in events}
            assert "council.counter_argument.checked" in topics
            assert "synapse.council_foresight.reviewed" in topics
            assert "foresight.horizon.scanned" in topics
            horizon_ev = next(ev for ev in events if ev.topic == "foresight.horizon.scanned")
            assert horizon_ev.payload["council_review"]["reviewed_count"] == 2
            assert horizon_ev.payload["challenged_count"] == 1
            assert horizon_ev.payload["filtered_challenged_slugs"] == ["risky-overlay-refactor"]
            assert horizon_ev.payload["mean_risk_score"] > 0.0

            # Explicit override keeps challenged candidate but re-ranks by adjusted_gap_score descending
            all_cands = engine.get_upgrade_candidates(
                extra_candidates=extra,
                council_engine=council,
                repo_root=tmp_path,
                scope_mode="balanced",
                limit=2,
                include_challenged=True,
            )
            assert [c["slug"] for c in all_cands] == ["clean-bounded-module", "risky-overlay-refactor"]
            assert len(council.list_deliberations(limit=10)) == 4
        finally:
            engine.close()
            await bus.shutdown()

    asyncio.run(_run())


def test_module_level_get_upgrade_candidates_attaches_council_review() -> None:
    extra = [
        _clean_candidate(priority=10, gap_score=0.80),
        _risky_candidate(
            priority=10,
            gap_score=0.90,
            files_in_scope=[
                "core/a/x.py",
                "core/b/y.py",
                "core/c/z.py",
                "core/d/w.py",
                "web/src/App.tsx",
                "plugins/p.py",
            ],
        ),
    ]
    filtered = get_upgrade_candidates(extra_candidates=extra, scope_mode="balanced", limit=2)
    assert [c["slug"] for c in filtered] == ["clean-bounded-module"]
    assert "council_review" in filtered[0]
    assert "council" in filtered[0].get("source_signals", [])

    all_cands = get_upgrade_candidates(
        extra_candidates=extra, scope_mode="balanced", limit=2, include_challenged=True
    )
    assert [c["slug"] for c in all_cands] == ["clean-bounded-module", "risky-overlay-refactor"]
    assert all("council_review" in c for c in all_cands)
    assert all("council" in c.get("source_signals", []) for c in all_cands)
