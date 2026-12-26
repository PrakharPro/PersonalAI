from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.celestia_reasoner import CelestiaReasoner
from core.cognition.compute_escalator import ComputeEscalator
from core.synapses import claim_verifier_celestia_reasoner_synapse as gate_synapse


def _write_sample_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "worker.py").write_text(
        "class JobRunner:\n"
        "    def run_once(self) -> int:\n"
        "        return 1\n"
        "\n"
        "def healthy_fn() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    return tmp_path


HIGH_ENTROPY_PROBLEM = (
    "Architect a distributed concurrency migration with rollback invariants, "
    "deadlock and race condition elimination, cache invalidation guarantees, "
    "idempotency constraints, and zero regression."
)


def test_low_entropy_skips_verify_draft_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real_verify = gate_synapse.verify_draft_claims

    def _spy(text: str, repo_root: str | Path | None = None) -> Any:
        calls.append(text)
        return real_verify(text, repo_root=repo_root)

    monkeypatch.setattr(gate_synapse, "verify_draft_claims", _spy)

    esc = ComputeEscalator()
    gate = gate_synapse.gate_compute_plan(
        problem="hi",
        draft_text="See `pkg/missing.py::ghost`.",
        repo_root=tmp_path,
        task_kind="chat",
        escalator=esc,
    )

    assert gate.triggered is False
    assert gate.high_entropy is False
    assert gate.escalation_capped is False
    assert gate.passed is True
    assert gate.route_override is None
    assert calls == []

    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", escalator=esc)
    plan = reasoner.resolve_compute_plan(
        problem="hi",
        draft_text="See `pkg/missing.py::ghost`.",
        workspace_path=tmp_path,
        task_kind="chat",
    )
    assert plan["claim_gate"]["triggered"] is False
    assert plan["claim_gate"]["high_entropy"] is False
    assert calls == []


def test_high_entropy_falsified_draft_caps_branch_and_critic_to_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write_sample_repo(tmp_path)
    calls: list[str] = []
    real_verify = gate_synapse.verify_draft_claims

    def _spy(text: str, repo_root: str | Path | None = None) -> Any:
        calls.append(text)
        return real_verify(text, repo_root=repo_root)

    monkeypatch.setattr(gate_synapse, "verify_draft_claims", _spy)

    esc = ComputeEscalator()
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", escalator=esc)
    draft = "Modify `pkg/ghost.py::does_not_exist` and check `pkg/worker.py::healthy_fn`."

    plan = reasoner.resolve_compute_plan(
        problem=HIGH_ENTROPY_PROBLEM,
        draft_text=draft,
        workspace_path=repo,
        task_kind="debugging",
        error_streak=2,
        failure_rate=0.6,
        failure_samples=4,
    )

    assert calls == [draft]
    assert plan["gear"] == "verify"
    assert plan["branches"] == 2
    assert plan["depth"] == 1
    assert plan["verify_code"] is True
    assert plan["claim_verification_passed"] is False
    assert plan["claim_gate"]["triggered"] is True
    assert plan["claim_gate"]["high_entropy"] is True
    assert plan["claim_gate"]["original_gear"] == "branch_and_critic"
    assert plan["claim_gate"]["gated_gear"] == "verify"
    assert plan["claim_gate"]["escalation_capped"] is True
    assert plan["claim_gate"]["falsified_count"] == 1


def test_high_entropy_verified_draft_preserves_branch_and_critic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write_sample_repo(tmp_path)
    calls: list[str] = []
    real_verify = gate_synapse.verify_draft_claims

    def _spy(text: str, repo_root: str | Path | None = None) -> Any:
        calls.append(text)
        return real_verify(text, repo_root=repo_root)

    monkeypatch.setattr(gate_synapse, "verify_draft_claims", _spy)

    esc = ComputeEscalator()
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", escalator=esc)
    draft = "Update `pkg/worker.py::JobRunner.run_once` and `pkg/worker.py::healthy_fn`."

    plan = reasoner.resolve_compute_plan(
        problem=HIGH_ENTROPY_PROBLEM,
        draft_text=draft,
        workspace_path=repo,
        task_kind="debugging",
        error_streak=2,
        failure_rate=0.6,
        failure_samples=4,
    )

    assert calls == [draft]
    assert plan["gear"] == "branch_and_critic"
    assert plan["branches"] == 3
    assert plan["depth"] == 2
    assert plan["verify_code"] is True
    assert plan["claim_verification_passed"] is True
    assert plan["claim_gate"]["triggered"] is True
    assert plan["claim_gate"]["passed"] is True
    assert plan["claim_gate"]["escalation_capped"] is False
    assert plan["claim_gate"]["verified_count"] >= 2


def test_high_entropy_empty_draft_checks_problem_text_and_caps_escalation(
    tmp_path: Path,
) -> None:
    repo = _write_sample_repo(tmp_path)
    esc = ComputeEscalator()
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", escalator=esc)
    problem = f"{HIGH_ENTROPY_PROBLEM} Inspect `pkg/nonexistent.py::missing_symbol`."

    plan = reasoner.resolve_compute_plan(
        problem=problem,
        draft_text="",
        workspace_path=repo,
        task_kind="debugging",
        error_streak=2,
        failure_rate=0.6,
        failure_samples=4,
    )

    assert plan["gear"] == "verify"
    assert plan["branches"] == 2
    assert plan["depth"] == 1
    assert plan["claim_gate"]["triggered"] is True
    assert plan["claim_gate"]["escalation_capped"] is True
    assert plan["claim_gate"]["falsified_count"] == 1
    assert plan["claim_verification_passed"] is False


def test_gate_compute_plan_runs_before_cognition_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write_sample_repo(tmp_path)
    order: list[str] = []
    real_gate = gate_synapse.gate_compute_plan

    def _wrapped_gate(**kwargs: Any) -> Any:
        order.append("gate_compute_plan")
        return real_gate(**kwargs)

    monkeypatch.setattr(gate_synapse, "gate_compute_plan", _wrapped_gate)

    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json")
    real_cognition = reasoner._cognition_synapse.maybe_escalate_and_verify

    def _wrapped_cognition(**kwargs: Any) -> Any:
        order.append("maybe_escalate_and_verify")
        return real_cognition(**kwargs)

    monkeypatch.setattr(
        reasoner._cognition_synapse, "maybe_escalate_and_verify", _wrapped_cognition
    )

    reasoner.resolve_compute_plan(
        problem=HIGH_ENTROPY_PROBLEM,
        draft_text="See `pkg/worker.py::healthy_fn`.",
        workspace_path=repo,
        task_kind="debugging",
        error_streak=2,
    )

    assert order == ["gate_compute_plan", "maybe_escalate_and_verify"]
