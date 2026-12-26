from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.celestia_reasoner import CelestiaReasoner
from core.cognition.claim_verifier import verify_draft_claims
from core.cognition.compute_escalator import ComputeEscalator
from core.synapses.celestia_reasoner_cognition_synapse import CelestiaReasonerCognitionSynapse


def _write_sample_repo(tmp_path: Path) -> Path:
    mod = tmp_path / "pkg"
    mod.mkdir(parents=True, exist_ok=True)
    (mod / "__init__.py").write_text("", encoding="utf-8")
    (mod / "worker.py").write_text(
        "class JobRunner:\n"
        "    def run_once(self) -> int:\n"
        "        return 1\n\n"
        "def healthy_fn() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    return tmp_path


def test_low_entropy_stays_reflex_and_skips_verification(tmp_path: Path) -> None:
    esc = ComputeEscalator()
    syn = CelestiaReasonerCognitionSynapse(escalator=esc, repo_root=tmp_path)
    draft = "See `pkg/does_not_exist.py` for details."

    res = syn.maybe_escalate_and_verify(
        problem="hi",
        draft_text=draft,
        task_kind="chat",
    )

    assert res.escalated is False
    assert res.gear == "reflex"
    assert res.draft_verified is False
    assert res.draft_mutated is False
    assert res.adjusted_draft == draft
    assert res.voi_recorded is False
    assert esc.get_voi_stats()["total_escalations"] == 0


def test_high_entropy_sanitizes_falsified_draft_and_preserves_fenced_code(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    esc = ComputeEscalator()
    syn = CelestiaReasonerCognitionSynapse(escalator=esc, repo_root=repo)

    fenced = "```python\n# Keep `pkg/fake_in_fence.py` intact\nx = 1\n```"
    draft = (
        "Check `pkg/worker.py::JobRunner.run_once` and also `pkg/ghost_module.py::missing_fn`.\n"
        f"{fenced}\n"
        "Done."
    )
    high_entropy_problem = (
        "Architect a distributed concurrency migration with rollback invariants, "
        "race condition elimination, cache invalidation guarantees, and zero regression."
    )

    res = syn.maybe_escalate_and_verify(
        problem=high_entropy_problem,
        draft_text=draft,
        task_kind="debugging",
        error_streak=2,
        failure_rate=0.6,
        failure_samples=4,
    )

    assert res.escalated is True
    assert res.gear in ("verify", "branch_and_critic")
    assert res.draft_verified is True
    assert res.verified_claims >= 1
    assert res.falsified_claims == 1
    assert res.draft_mutated is True
    assert res.adjusted_draft != draft
    assert "[unverified ref: pkg/ghost_module.py::missing_fn]" in res.adjusted_draft
    assert "`pkg/ghost_module.py::missing_fn`" not in res.adjusted_draft
    assert fenced in res.adjusted_draft
    assert "[Claim Verification: sanitized 1 unverified citation(s):" in res.adjusted_draft

    recheck = verify_draft_claims(res.adjusted_draft, repo_root=repo)
    assert recheck.passed is True
    assert len(recheck.falsified) == 0

    assert res.voi_recorded is True
    assert res.voi_flipped is True
    entry = esc._history[res.gear][-1]
    assert entry["flipped"] is True
    assert f"entropy={res.entropy:.3f}" in entry["note"]
    assert f"gear={res.gear}" in entry["note"]


def test_high_entropy_valid_citations_pass_without_mutation(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    esc = ComputeEscalator()
    syn = CelestiaReasonerCognitionSynapse(escalator=esc, repo_root=repo)
    draft = "Use `pkg/worker.py::healthy_fn` inside `pkg/worker.py`."

    res = syn.maybe_escalate_and_verify(
        problem="Verify architecture invariant and race condition rollback safety in worker",
        draft_text=draft,
        task_kind="debugging",
        error_streak=1,
    )

    assert res.escalated is True
    assert res.draft_verified is True
    assert res.verified_claims >= 1
    assert res.falsified_claims == 0
    assert res.draft_mutated is False
    assert res.adjusted_draft == draft
    assert res.voi_recorded is True
    assert res.voi_flipped is False


def test_reasoner_resolve_compute_plan_calls_synapse_and_mutates_draft(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    esc = ComputeEscalator()
    syn = CelestiaReasonerCognitionSynapse(escalator=esc, repo_root=repo)
    reasoner = CelestiaReasoner(
        trees_path=tmp_path / "trees.json",
        escalator=esc,
        cognition_synapse=syn,
    )

    plan = reasoner.resolve_compute_plan(
        problem=(
            "Debug deadlock race condition in distributed state machine transaction "
            "without violating idempotency constraints or backward compatibility."
        ),
        draft_text="Root cause is in `pkg/missing_file.py::bad_sym`.",
        workspace_path=repo,
        task_kind="debugging",
        error_streak=2,
    )

    assert plan["gear"] in ("verify", "branch_and_critic")
    assert plan["entropy"] >= 0.38
    assert plan["claim_verification_passed"] is False
    assert plan["claim_summary"]
    assert plan["adjusted_draft"] != "Root cause is in `pkg/missing_file.py::bad_sym`."
    assert "[unverified ref: pkg/missing_file.py::bad_sym]" in plan["adjusted_draft"]
    assert plan["cognition_verification"]["draft_mutated"] is True
    assert syn.total_runs == 1
    assert syn.total_sanitized == 1
    assert esc.get_voi_stats()["total_escalations"] == 1


@pytest.mark.asyncio
async def test_reasoner_reason_verifies_sanitizes_winner_and_logs_voi(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    esc = ComputeEscalator()
    syn = CelestiaReasonerCognitionSynapse(escalator=esc, repo_root=repo)
    reasoner = CelestiaReasoner(
        trees_path=tmp_path / "trees.json",
        escalator=esc,
        cognition_synapse=syn,
    )

    async def _runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        if "First-Principles" in strategy:
            return {
                "title": "Hallucinating Winner",
                "proposal": "Patch `pkg/hallucinated.py::ghost` and preserve `pkg/worker.py::healthy_fn`.",
                "scores": {"correctness": 95, "completeness": 92, "elegance": 90, "edge_cases": 91},
            }
        return {
            "title": "Baseline",
            "proposal": "Inspect `pkg/worker.py`.",
            "scores": {"correctness": 70, "completeness": 68, "elegance": 70, "edge_cases": 65},
        }

    res = await reasoner.reason(
        "Resolve distributed deadlock race condition with rollback invariant and memory leak proof",
        branches=2,
        depth=1,
        verify_code=False,
        workspace_path=str(repo),
        branch_runner=_runner,
        escalator=esc,
    )

    assert res["ok"] is True
    assert res["compute_gear"] in ("verify", "branch_and_critic")
    assert res["claim_verification"]["draft_mutated"] is True
    assert res["claim_verification"]["falsified_claims"] == 1
    assert res["claim_verification_passed"] is False
    assert res["adjusted_draft"] != "Patch `pkg/hallucinated.py::ghost` and preserve `pkg/worker.py::healthy_fn`."
    assert "`pkg/hallucinated.py::ghost`" not in res["synthesis_md"]
    assert "[unverified ref: pkg/hallucinated.py::ghost]" in res["synthesis_md"]
    assert "**Claim Verification:**" in res["synthesis_md"]
    assert res["claim_verification"]["claim_summary"] in res["synthesis_md"]
    assert "[unverified ref: pkg/hallucinated.py::ghost]" in res["html_report"]
    assert res["voi_flipped"] is True

    assert esc.get_voi_stats()["total_escalations"] == 1
    entry = esc._history[res["compute_gear"]][-1]
    assert entry["flipped"] is True
    assert "entropy=" in entry["note"]
    assert f"gear={res['compute_gear']}" in entry["note"]
    assert "falsified=1" in entry["note"]
