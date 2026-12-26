from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.belief_graph import BeliefGraph
from core.celestia_reasoner import CelestiaReasoner, PROJECT_ROOT
from core.cognition.belief_ledger_synapse import BeliefLedgerSynapse, extract_ast_call_edges


def test_extract_ast_call_edges_inline_and_syntax_error() -> None:
    snippet_a = (
        "def alpha(x):\n"
        "    return helper_a(x)\n"
    )
    snippet_b = (
        "class Worker:\n"
        "    def run(self):\n"
        "        self.validate()\n"
    )
    res_a = extract_ast_call_edges(source_text=snippet_a)
    res_b = extract_ast_call_edges(source_text=snippet_b)
    assert res_a["syntax_error"] == ""
    assert res_b["syntax_error"] == ""
    assert any(e["caller"] == "alpha" and e["callee"] == "helper_a" for e in res_a["edges"])
    assert any(e["caller"] == "Worker.run" and e["callee"] == "Worker.validate" for e in res_b["edges"])
    assert res_a["edges"] != res_b["edges"]

    bad = extract_ast_call_edges(source_text="def broken(:\n    pass\n")
    assert bad["edges"] == []
    assert bad["syntax_error"] != ""


def test_extract_ast_call_edges_real_prompt_evolver() -> None:
    evolver_path = PROJECT_ROOT / "core" / "prompt_evolver.py"
    res = extract_ast_call_edges(file_path=evolver_path, rel_path="core/prompt_evolver.py", max_edges=40)
    assert res["syntax_error"] == ""
    assert "_deterministic_fitness" in res["defined_symbols"]
    assert "_deterministic_mutations" in res["defined_symbols"]
    assert len(res["edges"]) > 0
    assert any(e["grounded"] is True for e in res["edges"])


def test_register_hypothesis_edge_persistence_dedup_and_evidence(tmp_path: Path) -> None:
    db = tmp_path / "beliefs.sqlite3"
    bg = BeliefGraph(db_path=db)
    syn = BeliefLedgerSynapse(belief_graph=bg)

    h_ok = bg.add_hypothesis("prompt evolver fitness", "Check _deterministic_fitness call path", prior=0.5)
    first = syn.register_hypothesis_edge(
        topic="prompt evolver fitness",
        hypothesis_id=h_ok.id,
        caller="_deterministic_fitness",
        callee="_approx_tokens",
        source_file="core/prompt_evolver.py",
        workspace_root=PROJECT_ROOT,
        record_evidence=True,
    )
    second = syn.register_hypothesis_edge(
        topic="prompt evolver fitness",
        hypothesis_id=h_ok.id,
        caller="_deterministic_fitness",
        callee="_approx_tokens",
        source_file="core/prompt_evolver.py",
        workspace_root=PROJECT_ROOT,
        record_evidence=False,
    )
    assert first["ok"] is True
    assert first["edges_recorded"] >= 1
    assert first["grounded_edges"] >= 1
    assert second["edges_recorded"] == first["edges_recorded"]

    updated_ok = bg.get_hypothesis(h_ok.id)
    assert updated_ok is not None
    assert updated_ok.net_evidence > 0

    reloaded_syn = BeliefLedgerSynapse(db_path=db)
    edges = reloaded_syn.list_hypothesis_edges(topic="prompt evolver fitness", hypothesis_id=h_ok.id)
    assert len(edges) == first["edges_recorded"]
    assert any(e["caller"] == "_deterministic_fitness" and e["grounded"] is True for e in edges)

    h_bad = bg.add_hypothesis("prompt evolver fitness", "Broken syntax hypothesis", prior=0.5)
    bad_res = syn.register_hypothesis_edge(
        topic="prompt evolver fitness",
        hypothesis_id=h_bad.id,
        code_snippet="def oops(:\n  return 1",
        record_evidence=True,
    )
    assert bad_res["syntax_error"] != ""
    updated_bad = bg.get_hypothesis(h_bad.id)
    assert updated_bad is not None
    assert updated_bad.net_evidence < 0


def test_resolve_compute_plan_registers_ast_belief_edges(tmp_path: Path) -> None:
    trees_path = tmp_path / "celestia_trees.json"
    belief_db = tmp_path / "belief_graph.sqlite3"
    reasoner = CelestiaReasoner(trees_path=trees_path, belief_db_path=belief_db)

    plan = reasoner.resolve_compute_plan(
        compute_gear="verify",
        problem="Optimize prompt_evolver mutation scoring",
        workspace_path=PROJECT_ROOT,
    )
    assert len(plan["ast_belief_edges"]) >= 1
    assert any(e["caller"] == "CelestiaReasoner.resolve_compute_plan" for e in plan["ast_belief_edges"])

    plan_hyps = reasoner.resolve_compute_plan(
        compute_gear="branch_and_critic",
        problem="Competing prompt_evolver hypotheses",
        workspace_path=PROJECT_ROOT,
        hypotheses=[
            {
                "hypothesis_id": "hyp_a",
                "caller": "_deterministic_fitness",
                "callee": "_approx_tokens",
                "source_file": "core/prompt_evolver.py",
            },
            {
                "hypothesis_id": "hyp_b",
                "code_snippet": "def alt_score(text):\n    return len(text.split())\n",
            },
        ],
    )
    hyps_seen = {e["hypothesis_id"] for e in plan_hyps["ast_belief_edges"]}
    assert {"hyp_a", "hyp_b"}.issubset(hyps_seen)


def test_celestia_reasoner_records_competing_ast_call_graph(tmp_path: Path) -> None:
    trees_path = tmp_path / "celestia_trees.json"
    belief_db = tmp_path / "belief_graph.sqlite3"

    async def _branch_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        if "First-Principles" in strategy:
            return {
                "title": "Fitness Rubric",
                "proposal": "Score via core/prompt_evolver.py _deterministic_fitness.",
                "code_snippet": "def score(t):\n    return max(0, len(t))\nassert score('ok') == 2\n",
                "scores": {"correctness": 88, "completeness": 82, "elegance": 84, "edge_cases": 80},
            }
        return {
            "title": "Broken Mutation",
            "proposal": "Fallback mutation.",
            "code_snippet": "def mutate(x):\n    return x.upper()\nassert False, 'fail'\n",
            "scores": {"correctness": 65, "completeness": 65, "elegance": 65, "edge_cases": 60},
        }

    reasoner = CelestiaReasoner(trees_path=trees_path, belief_db_path=belief_db)
    res = asyncio.run(
        reasoner.reason(
            "Compare prompt_evolver hypotheses",
            branches=2,
            depth=1,
            verify_code=True,
            workspace_path=str(PROJECT_ROOT),
            branch_runner=_branch_runner,
        )
    )
    ast_cg = res["belief_ledger"]["ast_call_graph"]
    assert ast_cg["total_edges"] >= 2
    assert len(ast_cg["by_hypothesis"]) == 2
    assert res["ast_belief_edges"] == ast_cg["edges"]

    # Ensure disproven branch remains disproven and edges persist in SQLite.
    by_title = {h["title"]: h for h in res["belief_ledger"]["hypotheses"]}
    assert by_title["Broken Mutation"]["status"] == "disproven"
    reloaded = BeliefLedgerSynapse(db_path=belief_db).list_hypothesis_edges(topic="Compare prompt_evolver hypotheses")
    assert len(reloaded) >= ast_cg["total_edges"]
