from __future__ import annotations

from pathlib import Path

import pytest

from core.belief_graph import BeliefGraph
from core.prompt_evolver import PromptEvolverEngine


def test_belief_graph_edges_and_superseding_persistence(tmp_path: Path) -> None:
    db = tmp_path / "beliefs.sqlite3"
    bg = BeliefGraph(db_path=db)

    old_h = bg.add_hypothesis("prompt_evolution:coding", "Gen-0 baseline", title="Gen-0", prior=0.6)
    new_h = bg.add_hypothesis("prompt_evolution:coding", "Gen-1 improved", title="Gen-1", prior=0.75)

    edge_mut = bg.add_edge(new_h.id, old_h.id, relation="mutated_from", weight=1.0, metadata={"gen": 1})
    assert edge_mut.source_id == new_h.id
    assert edge_mut.target_id == old_h.id
    assert edge_mut.relation == "mutated_from"
    assert edge_mut.to_dict()["relation"] == "mutated_from"

    superseded = bg.supersede_hypothesis(
        old_h.id,
        new_h.id,
        reason="Outscored by Gen-1",
        source="prompt_evolver",
    )
    assert superseded.status == "superseded"
    assert superseded.falsification_reason == "Outscored by Gen-1"
    assert superseded.metadata["superseded_by"] == new_h.id

    # Validation checks
    with pytest.raises(ValueError):
        bg.add_edge(new_h.id, old_h.id, relation="  ")
    with pytest.raises(ValueError):
        bg.add_edge(new_h.id, old_h.id, relation="competes_with", weight=0.0)
    with pytest.raises(KeyError):
        bg.add_edge("missing_src", old_h.id, relation="competes_with")
    with pytest.raises(KeyError):
        bg.add_edge(new_h.id, "missing_dst", relation="competes_with")
    with pytest.raises(ValueError):
        bg.supersede_hypothesis(old_h.id, old_h.id, reason="self")
    with pytest.raises(KeyError):
        bg.supersede_hypothesis("missing_old", new_h.id, reason="missing")

    # Reload from SQLite and verify ranking excludes superseded when include_disproven=False
    bg2 = BeliefGraph(db_path=db)
    edges = bg2.list_edges(hypothesis_id=old_h.id)
    assert {e.relation for e in edges} == {"mutated_from", "supersedes"}
    assert len(bg2.list_edges(relation="supersedes")) == 1

    all_ranked = bg2.rank_hypotheses("prompt_evolution:coding", include_disproven=True)
    assert [h.id for h in all_ranked] == [new_h.id, old_h.id]

    live_ranked = bg2.rank_hypotheses("prompt_evolution:coding", include_disproven=False)
    assert [h.id for h in live_ranked] == [new_h.id]

    summary = bg2.summarize_topic("prompt_evolution:coding")
    assert summary["superseded_count"] == 1
    assert summary["leading_hypothesis_id"] == new_h.id


@pytest.mark.asyncio
async def test_prompt_evolver_promotion_records_edges_and_supersedes_losers(tmp_path: Path) -> None:
    evo_db = tmp_path / "evo.db"
    belief_db = tmp_path / "belief_graph.sqlite3"
    evolver = PromptEvolverEngine(db_path=evo_db)
    evolver.initialize()
    try:
        gen0 = evolver.get_champion("coding")

        res = await evolver.evolve_domain(
            "coding",
            mutator_fn=lambda *_a: [
                {"prompt_text": "winner prompt with verify pytest assert", "mutation_notes": "strong"},
                {"prompt_text": "weak prompt", "mutation_notes": "weak"},
            ],
            judge_fn=lambda text, *_a: (92.0 if "winner" in text else 40.0 if "weak" in text else 60.0),
            enforce_replay_gate=False,
        )
        assert res["ok"] is True
        assert res["promoted"] is True
        bl = res["belief_ledger"]
        assert bl["topic"] == "prompt_evolution:coding"
        assert bl["winner_hypothesis_id"] == f"prompt_genome_coding_{res['champion']['id']}"
        assert bl["edges_recorded"] == 6  # 2*(mutated_from + competes_with) + 2*supersedes

        bg = BeliefGraph(db_path=belief_db)
        champ_h = bg.get_hypothesis(f"prompt_genome_coding_{gen0['id']}")
        winner_h = bg.get_hypothesis(bl["winner_hypothesis_id"])
        assert champ_h is not None and winner_h is not None
        assert champ_h.status == "superseded"
        assert champ_h.metadata["superseded_by"] == winner_h.id
        assert any(e.is_falsifier and e.polarity == "refute" for e in bg.list_evidence(champ_h.id))
        assert any(e.polarity == "support" and e.source == "prompt_evolver" for e in bg.list_evidence(winner_h.id))

        loser_hids = [h for h in bl["challenger_hypothesis_ids"] if h != bl["winner_hypothesis_id"]]
        assert len(loser_hids) == 1
        loser_h = bg.get_hypothesis(loser_hids[0])
        assert loser_h is not None and loser_h.status == "superseded"
        assert any(e.is_falsifier and e.polarity == "refute" for e in bg.list_evidence(loser_h.id))

        rel_set = {e.relation for e in bg.list_edges(hypothesis_id=winner_h.id)}
        assert {"mutated_from", "competes_with", "supersedes"}.issubset(rel_set)
    finally:
        evolver.close()


@pytest.mark.asyncio
async def test_prompt_evolver_rejection_and_replay_gate_supersede_challengers(tmp_path: Path) -> None:
    evo_db = tmp_path / "evo.db"
    belief_db = tmp_path / "belief_graph.sqlite3"
    evolver = PromptEvolverEngine(db_path=evo_db)
    evolver.initialize()
    try:
        # 1) Score-based rejection via evolve() alias
        res_reject = await evolver.evolve(
            "debugging",
            mutator_fn=lambda *_a: [{"prompt_text": "bad challenger", "mutation_notes": "regression"}],
            judge_fn=lambda text, *_a: (20.0 if "bad" in text else 85.0),
            enforce_replay_gate=False,
        )
        assert res_reject["promoted"] is False
        bg = BeliefGraph(db_path=belief_db)
        bl_rej = res_reject["belief_ledger"]
        assert bl_rej["winner_hypothesis_id"] == bl_rej["champion_hypothesis_id"]
        assert len(bl_rej["superseded_ids"]) == 1
        cand_h = bg.get_hypothesis(bl_rej["superseded_ids"][0])
        assert cand_h is not None and cand_h.status == "superseded"
        assert any(e.is_falsifier for e in bg.list_evidence(cand_h.id))

        # 2) Replay arena rejection path (higher judge score, blocked by replay arena)
        res_replay = await evolver.evolve(
            "debugging",
            mutator_fn=lambda *_a: [{"prompt_text": "as an ai language model sorry", "mutation_notes": "bloated"}],
            judge_fn=lambda text, *_a: (99.0 if "sorry" in text else 70.0),
            enforce_replay_gate=True,
        )
        assert res_replay["promoted"] is False
        bl_rep = res_replay["belief_ledger"]
        assert bl_rep["winner_hypothesis_id"] == bl_rep["champion_hypothesis_id"]
        assert "replay arena" in bl_rep["winner_summary"].lower()
        rep_cand = bg.get_hypothesis(bl_rep["superseded_ids"][0])
        assert rep_cand is not None and rep_cand.status == "superseded"
        assert "replay arena" in rep_cand.falsification_reason.lower()
    finally:
        evolver.close()


@pytest.mark.asyncio
async def test_prompt_evolver_multigen_chained_supersedes(tmp_path: Path) -> None:
    evo_db = tmp_path / "evo.db"
    belief_db = tmp_path / "belief_graph.sqlite3"
    evolver = PromptEvolverEngine(db_path=evo_db)
    evolver.initialize()
    try:
        g0 = evolver.get_champion("research")

        r1 = await evolver.evolve(
            "research",
            mutator_fn=lambda *_a: [{"prompt_text": "gen1 variant", "mutation_notes": "g1"}],
            judge_fn=lambda text, *_a: (80.0 if "gen1" in text else 50.0),
            enforce_replay_gate=False,
        )
        g1 = r1["champion"]
        assert g1["generation"] == 1

        r2 = await evolver.evolve(
            "research",
            mutator_fn=lambda *_a: [{"prompt_text": "gen2 variant", "mutation_notes": "g2"}],
            judge_fn=lambda text, *_a: (95.0 if "gen2" in text else 80.0),
            enforce_replay_gate=False,
        )
        g2 = r2["champion"]
        assert g2["generation"] == 2

        bg = BeliefGraph(db_path=belief_db)
        h0_id = f"prompt_genome_research_{g0['id']}"
        h1_id = f"prompt_genome_research_{g1['id']}"
        h2_id = f"prompt_genome_research_{g2['id']}"

        sup_edges = {(e.source_id, e.target_id) for e in bg.list_edges(relation="supersedes")}
        assert (h1_id, h0_id) in sup_edges
        assert (h2_id, h1_id) in sup_edges

        live = bg.rank_hypotheses("prompt_evolution:research", include_disproven=False)
        assert [h.id for h in live] == [h2_id]
        summary = bg.summarize_topic("prompt_evolution:research")
        assert summary["superseded_count"] == 2
        assert summary["total_hypotheses"] == 3
    finally:
        evolver.close()
