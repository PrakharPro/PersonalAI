from __future__ import annotations

import asyncio
from pathlib import Path

from core.cognition import replay_arena
from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.cognition.godel_lineage_archive import (
    GodelLineageArchive,
    classify_gear,
    classify_loc_bin,
)
from core.prompt_evolver import PromptEvolverEngine
from core.rsi.athena.darwin_l7_godel_mdl import _l7_map_elites_cognitive_lineage


def test_map_elites_replacement_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "lineage.sqlite3"
    arc = GodelLineageArchive(db_path=db_path)

    v1 = arc.record_variant("code", "fast", "small", 0.72, parent_id=None, summary="v1")
    v_low = arc.record_variant("code", "fast", "small", 0.55, parent_id=v1, summary="regressed")
    elite_before = arc.get_cell_elite("code", "fast", "small")
    assert elite_before is not None
    assert elite_before["variant_id"] == v1
    assert elite_before["replacements"] == 0

    v2 = arc.record_variant("code", "fast", "small", 0.88, parent_id=v_low, summary="improved")
    reopened = GodelLineageArchive(db_path=db_path)
    elite_after = reopened.get_cell_elite("code", "fast", "small")
    assert elite_after is not None
    assert elite_after["variant_id"] == v2
    assert elite_after["score"] == 0.88
    assert elite_after["replacements"] == 1
    assert reopened.get_variant(v_low) is not None


def test_lineage_chain_and_diverse_sampling(tmp_path: Path) -> None:
    arc = GodelLineageArchive(db_path=tmp_path / "lineage.sqlite3")
    a1 = arc.record_variant("code", "fast", "small", 0.70, parent_id=None, summary="root")
    # Displace a1 in its cell; lineage_chain must still resolve through history.
    arc.record_variant("code", "fast", "small", 0.91, parent_id=None, summary="displacer")
    a2 = arc.record_variant("code", "mcts", "medium", 0.82, parent_id=a1, summary="step2")
    a3 = arc.record_variant("math", "strict", "large", 0.79, parent_id=a2, summary="step3")

    chain = arc.lineage_chain(a3)
    assert [node["variant_id"] for node in chain] == [a1, a2, a3]
    assert [node["depth"] for node in chain] == [0, 1, 2]

    sampled = arc.sample_diverse(limit=3)
    assert len(sampled) == 3
    assert len({item["domain"] for item in sampled}) == 2
    assert len({item["gear"] for item in sampled}) == 3
    assert len({item["loc_bin"] for item in sampled}) == 3

    summary = arc.summarize_archive()
    assert summary["total_variants"] == 4
    assert summary["occupied_cells"] == 3
    assert summary["max_lineage_depth"] == 2
    assert summary["best_score"] == 0.91


def test_helpers_classify_gear_and_loc_bin() -> None:
    assert classify_loc_bin(20) == "small"
    assert classify_loc_bin(100) == "medium"
    assert classify_loc_bin(250) == "large"
    assert classify_gear("reflex") == "fast"
    assert classify_gear("branch_and_critic") == "mcts"
    assert classify_gear("strict") == "strict"
    assert classify_gear("autopsy") == "autopsy"
    assert classify_gear("", has_replay=True, has_lessons=True) == "mcts"
    assert classify_gear("") == "agent"


def test_wiring_prompt_evolver_replay_arena_and_failure_autopsy(tmp_path: Path) -> None:
    arc = GodelLineageArchive(db_path=tmp_path / "shared_lineage.sqlite3")
    evolver = PromptEvolverEngine(db_path=tmp_path / "prompt_evo.db", lineage_archive=arc)
    evolver.initialize()

    res = asyncio.run(evolver.evolve_domain("coding", lineage_archive=arc))
    assert res["ok"] is True
    la_meta = res["lineage_archive"]
    assert la_meta["variant_id"]
    assert la_meta["lineage_depth"] == 2
    evolver.close()

    verdict = replay_arena.compare_candidates(
        "Inspect code carefully and verify with pytest.",
        "Run code_search, apply atomic fs_edit, verify via py_compile and pytest.",
        domain="coding",
        lineage_archive=arc,
        parent_variant_id=la_meta["variant_id"],
    )
    assert verdict.domain == "coding"

    autopsy = FailureAutopsyEngine()
    pm = autopsy.post_mortem(
        [{"tool": "python_exec", "error": "KeyError: 'missing_key'"}],
        ledger_topic="coding",
        belief_db_path=tmp_path / "belief.sqlite3",
        lineage_archive=arc,
        parent_variant_id=la_meta["variant_id"],
    )
    assert pm["lineage_variant_id"] is not None

    summary = arc.summarize_archive()
    assert summary["total_variants"] >= 4
    assert "autopsy" in summary["gears"]
    assert len(arc.lineage_chain(pm["lineage_variant_id"])) == 3


def test_l7_darwin_exam_passes_end_to_end() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    ok, detail = _l7_map_elites_cognitive_lineage(repo_root)
    assert ok is True, detail
