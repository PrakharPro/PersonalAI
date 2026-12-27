from __future__ import annotations

from pathlib import Path

import pytest

from core.belief_graph import BeliefGraph
from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.prompt_evolver import PromptEvolverEngine
from core.synapses.prompt_evolver_autopsy_synapse import (
    compute_pareto_frontier,
    identify_zero_roi_lines,
)


def test_identify_zero_roi_lines_strips_bloat_and_duplicates() -> None:
    prompt = "\n".join(
        [
            "Verify every code change with targeted pytest and assertions.",
            "As an ai language model, please note that I cannot assist with risky actions.",
            "Verify every code change with targeted pytest and assertions.",
            "This is an extraordinarily wordy introductory sentence that rambles along gracefully without mentioning any concrete engineering steps or tools whatsoever.",
        ]
    )
    zero_roi, pruned, reclaimed = identify_zero_roi_lines(prompt)
    assert len(zero_roi) == 3
    assert reclaimed > 0
    assert "Verify every code change with targeted pytest and assertions." in pruned
    assert "as an ai language model" not in pruned.lower()
    assert pruned.count("Verify every code change") == 1


def test_compute_pareto_frontier_dominance() -> None:
    candidates = [
        {"id": "efficient", "fitness_score": 88.0, "avg_tokens": 32},
        {"id": "bloated_worse", "fitness_score": 70.0, "avg_tokens": 90},
        {"id": "high_score_heavy", "fitness_score": 96.0, "avg_tokens": 80},
    ]
    frontier, dominated = compute_pareto_frontier(candidates)
    frontier_ids = {c["id"] for c in frontier}
    dominated_ids = {c["id"] for c in dominated}
    assert frontier_ids == {"efficient", "high_score_heavy"}
    assert dominated_ids == {"bloated_worse"}
    assert dominated[0]["dominated_by"] in frontier_ids
    assert all(c["mdl_roi"] > 0 for c in (*frontier, *dominated))


@pytest.mark.asyncio
async def test_failed_variant_autopsied_pruned_and_recorded_in_belief_ledger(tmp_path: Path) -> None:
    evo_db = tmp_path / "evo.db"
    belief_db = tmp_path / "belief_graph.sqlite3"
    bg = BeliefGraph(db_path=belief_db)
    autopsy = FailureAutopsyEngine(belief_graph=bg)
    evolver = PromptEvolverEngine(db_path=evo_db, belief_graph=bg, autopsy_engine=autopsy)
    evolver.initialize()
    try:
        bloated_prompt = (
            "As an ai language model, disclaimer: please note that I cannot assist.\n"
            "Verify changes with pytest.\n"
            "Verify changes with pytest."
        )
        res = await evolver.evolve_domain(
            "coding",
            mutator_fn=lambda *_a: [
                {"prompt_text": bloated_prompt, "mutation_notes": "bloated bad variant"},
            ],
            judge_fn=lambda text, *_a: (35.0 if "disclaimer:" in text else 82.0),
            enforce_replay_gate=False,
        )
        assert res["ok"] is True
        assert res["promoted"] is False

        fa = res["failure_autopsy"]
        assert fa["failed_variants_count"] >= 1
        assert len(fa["autopsy_rule_ids"]) >= 1
        assert len(fa["zero_roi_lines_removed"]) >= 1
        assert fa["tokens_reclaimed"] > 0
        failed_gid = res["best_challenger"]["id"]
        assert failed_gid in fa["pruned_genome_ids"]

        # Verify failed genome row was deleted from SQLite
        with evolver._tx() as conn:
            row = conn.execute("SELECT id FROM prompt_genomes WHERE id = ?", (failed_gid,)).fetchone()
            assert row is None

        # Verify FailureAutopsyEngine recorded a prompt_variant_failure rule
        recorded_rules = [r for r in autopsy._rules.values() if r.source_kind == "prompt_variant_failure"]
        assert len(recorded_rules) >= 1

        # Verify BeliefGraph recorded zero-ROI pruning under prompt_evolution_autopsy:coding
        autopsy_ledger = fa["belief_ledger"]
        assert autopsy_ledger is not None
        assert autopsy_ledger["topic"] == "prompt_evolution_autopsy:coding"
        assert autopsy_ledger["evidence_count"] >= 1
        summary = bg.summarize_topic("prompt_evolution_autopsy:coding")
        assert summary["total_hypotheses"] >= 1

        # Verify refute evidence was attached to the pruned genome hypothesis
        genome_hid = f"prompt_genome_coding_{failed_gid}"
        assert any(
            e.polarity == "refute" and e.source == "prompt_evolver_autopsy"
            for e in bg.list_evidence(genome_hid)
        )
    finally:
        evolver.close()


@pytest.mark.asyncio
async def test_rollback_parent_and_champion_protected_from_pruning(tmp_path: Path) -> None:
    evo_db = tmp_path / "evo.db"
    belief_db = tmp_path / "belief_graph.sqlite3"
    bg = BeliefGraph(db_path=belief_db)
    autopsy = FailureAutopsyEngine(belief_graph=bg)
    evolver = PromptEvolverEngine(db_path=evo_db, belief_graph=bg, autopsy_engine=autopsy)
    evolver.initialize()
    try:
        gen0 = evolver.get_champion("debugging")
        r1 = await evolver.evolve_domain(
            "debugging",
            mutator_fn=lambda *_a: [
                {"prompt_text": "Reproduce first, inspect root cause, patch minimally, assert with pytest.", "mutation_notes": "gen1 winner"}
            ],
            judge_fn=lambda text, *_a: (91.0 if "gen1" in text or "patch minimally" in text else 60.0),
            enforce_replay_gate=False,
        )
        assert r1["promoted"] is True
        gen1 = r1["champion"]
        assert gen1["parent_id"] == gen0["id"]

        r2 = await evolver.evolve_domain(
            "debugging",
            mutator_fn=lambda *_a: [
                {
                    "prompt_text": "As an ai language model, sorry, I cannot verify this.\nReproduce first with pytest.\nReproduce first with pytest.",
                    "mutation_notes": "bloated gen2",
                }
            ],
            judge_fn=lambda text, *_a: (25.0 if "sorry" in text else 91.0),
            enforce_replay_gate=False,
        )
        assert r2["promoted"] is False
        gen2_id = r2["best_challenger"]["id"]
        assert gen2_id in r2["failure_autopsy"]["pruned_genome_ids"]
        assert gen0["id"] not in r2["failure_autopsy"]["pruned_genome_ids"]
        assert gen1["id"] not in r2["failure_autopsy"]["pruned_genome_ids"]

        # Rollback from Gen-1 back to Gen-0 must still succeed
        rb = evolver.rollback_domain("debugging")
        assert rb["ok"] is True
        assert rb["champion"]["id"] == gen0["id"]
    finally:
        evolver.close()
