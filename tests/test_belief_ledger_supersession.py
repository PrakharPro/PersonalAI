"""Deterministic unit tests for Belief-Ledger stale-fact supersession (backlog #298)."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from core.belief_graph import BeliefGraph
from core.cognition.belief_ledger_supersession import (
    consolidate_episodes_to_causal_edges,
    supersede_stale_claims,
)
from core.prompt_evolver import PromptEvolverEngine

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_disk_staleness_missing_file_and_missing_symbol(tmp_path: Path) -> None:
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "mod.py").write_text("def existing_fn():\n    return 1\n", encoding="utf-8")

    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    h_missing_file = bg.add_hypothesis(
        "disk_claims", "Helper lives in pkg/deleted.py", title="deleted file"
    )
    h_missing_sym = bg.add_hypothesis(
        "disk_claims", "Entrypoint is pkg/mod.py::gone_fn", title="deleted symbol"
    )
    h_valid = bg.add_hypothesis(
        "disk_claims", "Entrypoint is pkg/mod.py::existing_fn", title="valid symbol"
    )

    report = supersede_stale_claims(bg, topic="disk_claims", workspace_root=tmp_path)
    assert report["ok"] is True
    assert report["scanned"] == 3
    assert report["superseded_count"] == 2
    assert set(report["superseded_ids"]) == {h_missing_file.id, h_missing_sym.id}

    kinds = {rec["old_hypothesis_id"]: rec["stale_kind"] for rec in report["evidence_trail"]}
    assert kinds[h_missing_file.id] == "missing_file"
    assert kinds[h_missing_sym.id] == "missing_symbol"

    assert bg.get_hypothesis(h_missing_file.id).status == "superseded"
    assert bg.get_hypothesis(h_missing_sym.id).status == "superseded"
    assert bg.get_hypothesis(h_valid.id).status == "active"

    ev_file = bg.list_evidence(h_missing_file.id)
    assert any(e.polarity == "refute" and e.is_falsifier for e in ev_file)
    assert any(e.relation == "supersedes" for e in bg.list_edges(hypothesis_id=h_missing_file.id))


def test_contradicting_claim_supersedes_older_hypothesis(tmp_path: Path) -> None:
    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    old_h = bg.add_hypothesis("storage_cfg", "cache_mode = legacy", title="old mode")
    time.sleep(0.02)
    new_h = bg.add_hypothesis("storage_cfg", "cache_mode = wal", title="new mode")

    report = supersede_stale_claims(bg, topic="storage_cfg")
    assert report["superseded_count"] == 1
    assert report["superseded_ids"] == [old_h.id]
    assert report["evidence_trail"][0]["stale_kind"] == "contradicted"
    assert report["evidence_trail"][0]["new_hypothesis_id"] == new_h.id
    assert report["competing_hypotheses"][0]["winner_id"] == new_h.id

    old_after = bg.get_hypothesis(old_h.id)
    assert old_after is not None and old_after.status == "superseded"
    assert old_after.metadata["superseded_by"] == new_h.id


def test_ttl_expiration_supersession(tmp_path: Path) -> None:
    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    stale_h = bg.add_hypothesis("ephemeral", "temp_state = warm", title="stale")
    future_now = stale_h.updated_at + 10_000.0

    report = supersede_stale_claims(
        bg, topic="ephemeral", max_age_seconds=600.0, now=future_now
    )
    assert report["superseded_count"] == 1
    assert report["evidence_trail"][0]["stale_kind"] == "ttl_expired"
    assert bg.get_hypothesis(stale_h.id).status == "superseded"


def test_consolidate_noisy_episodes_to_causal_edges(tmp_path: Path) -> None:
    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")
    episodes = [
        {"symptom": "SQLite database locked error", "cause": "concurrent writer contention", "fix": "enable WAL mode"},
        {"symptom": "database locked SQLite error", "cause": "concurrent writer contention", "fix": "enable WAL mode"},
        "timeout error caused by retry storm fixed by exponential backoff",
    ]
    res = consolidate_episodes_to_causal_edges(episodes, belief_graph=bg, topic="reliability")
    assert res["clusters"] == 2
    assert res["edges_created"] >= 4
    relations = {e["relation"] for e in res["causal_edges"]}
    assert {"causes", "mitigates"}.issubset(relations)


@pytest.mark.asyncio
async def test_prompt_evolver_calls_supersede_before_registering_variant(tmp_path: Path) -> None:
    evo_db = tmp_path / "evo.db"
    belief_db = tmp_path / "belief_graph.sqlite3"
    bg = BeliefGraph(db_path=belief_db)
    stale_h = bg.add_hypothesis(
        "prompt_evolution:coding",
        "Always check core/removed_module_xyz.py before editing",
        title="stale coding claim",
    )

    evolver = PromptEvolverEngine(db_path=evo_db, belief_graph=bg)
    evolver.initialize()
    try:
        res = await evolver.evolve_domain(
            "coding",
            workspace_root=tmp_path,
            mutator_fn=lambda *_a: [
                {"prompt_text": "verify pytest assert before finalizing", "mutation_notes": "tight"}
            ],
            judge_fn=lambda text, *_a: 88.0 if "verify" in text else 50.0,
            enforce_replay_gate=False,
        )
        assert res["ok"] is True
        assert res["supersession"]["superseded_count"] == 1
        assert stale_h.id in res["supersession"]["superseded_ids"]
        assert bg.get_hypothesis(stale_h.id).status == "superseded"
    finally:
        evolver.close()


def test_belief_ledger_supersession_structural_budget() -> None:
    mod_path = REPO_ROOT / "core" / "cognition" / "belief_ledger_supersession.py"
    lines = mod_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 360
