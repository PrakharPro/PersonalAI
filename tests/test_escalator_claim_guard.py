from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.cognition import compute_escalator
from core.cognition.claim_verifier import ClaimFinding, ClaimVerificationReport
from core.cognition.compute_escalator import ComputeEscalator, select_compute_gear
from core.cognition.escalator_claim_guard_sibling import (
    guard_escalation_with_verification,
)


def _make_sample_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "engine.py").write_text(
        "class Worker:\n"
        "    def execute(self) -> int:\n"
        "        return 42\n"
        "\n"
        "def verify_state() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    return tmp_path


HIGH_ENTROPY_PROMPT = (
    "Architect a distributed concurrency migration with rollback invariants, "
    "deadlock and race condition elimination, cache invalidation guarantees, "
    "idempotency constraints, and zero regression."
)

VERIFY_PROMPT = (
    "Implement a helper function to parse config files and verify edge-case fallback behavior"
)


def test_falsified_claims_block_high_gear_escalation_and_autofix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path)
    autofix_called = False

    def _fake_autofix(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal autofix_called
        autofix_called = True
        return {"ok": True}

    monkeypatch.setattr(compute_escalator, "run_compound_autofix_search", _fake_autofix)

    esc = ComputeEscalator()
    # branch_and_critic blocked -> reflex
    bad_branch = esc.select_compute_gear(
        HIGH_ENTROPY_PROMPT,
        task_kind="debugging",
        error_streak=2,
        failure_rate=0.8,
        failure_samples=4,
        claim_text=(
            "Inspect `pkg/missing.py::ghost`, `pkg/engine.py::nope`, "
            "`pkg/engine.py:999`, and `/etc/passwd`."
        ),
        claim_repo_root=repo,
        autofix_repo_root=str(repo),
        traceback_text="Traceback (most recent call last): AssertionError",
    )
    assert bad_branch["gear"] == "reflex"
    assert bad_branch["celestia_params"] == {
        "use_reasoner": False,
        "branches": 1,
        "depth": 1,
        "verify_code": False,
    }
    assert autofix_called is False
    guard = bad_branch["claim_guard"]
    assert guard["checked"] is True
    assert guard["blocked"] is True
    assert guard["allowed"] is False
    assert guard["original_gear"] == "branch_and_critic"
    assert guard["guarded_gear"] == "reflex"
    assert guard["falsified_count"] == 4
    assert guard["falsification_ratio"] == 1.0
    assert guard["max_severity"] == 1.0
    assert "[pruned-falsified-claim]" in guard["pruned_text"]
    assert "`pkg/missing.py::ghost`" not in guard["pruned_text"]
    assert bad_branch["verified_evidence"] == []

    # verify gear blocked -> reflex
    bad_verify = select_compute_gear(
        VERIFY_PROMPT,
        task_kind="coding",
        claim_text="Modify `pkg/does_not_exist.py`.",
        claim_repo_root=repo,
        escalator=esc,
    )
    assert bad_verify["gear"] == "reflex"
    assert bad_verify["celestia_params"]["use_reasoner"] is False
    assert bad_verify["claim_guard"]["original_gear"] == "verify"
    assert bad_verify["claim_guard"]["blocked"] is True
    assert bad_verify["claim_guard"]["falsified_count"] == 1


def test_verified_claims_proceed_with_evidence(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    esc = ComputeEscalator()

    verified_branch = esc.select_compute_gear(
        HIGH_ENTROPY_PROMPT,
        task_kind="debugging",
        error_streak=2,
        failure_rate=0.8,
        failure_samples=4,
        claim_text=(
            "Check `pkg/engine.py::Worker.execute`, `pkg/engine.py::verify_state`, "
            "and `pkg/engine.py:1-3`."
        ),
        claim_repo_root=repo,
    )
    assert verified_branch["gear"] == "branch_and_critic"
    assert verified_branch["celestia_params"]["branches"] == 3
    assert verified_branch["celestia_params"]["depth"] == 2
    guard = verified_branch["claim_guard"]
    assert guard["checked"] is True
    assert guard["allowed"] is True
    assert guard["blocked"] is False
    assert guard["passed"] is True
    assert guard["verified_count"] == 3
    assert guard["falsified_count"] == 0
    assert guard["evidence_ratio"] == 1.0
    assert len(verified_branch["verified_evidence"]) == 3
    assert verified_branch["verified_evidence"] == guard["evidence"]

    verified_verify = select_compute_gear(
        VERIFY_PROMPT,
        task_kind="coding",
        claim_text="Update `pkg/engine.py::verify_state`.",
        claim_repo_root=repo,
        escalator=esc,
    )
    assert verified_verify["gear"] == "verify"
    assert verified_verify["claim_guard"]["allowed"] is True
    assert len(verified_verify["verified_evidence"]) == 1


def test_mixed_claims_block_and_prune_only_falsified(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    res = guard_escalation_with_verification(
        proposed_gear="branch_and_critic",
        claim_text="Keep `pkg/engine.py::verify_state` and drop `pkg/engine.py::ghost`.",
        repo_root=repo,
        entropy=0.85,
    )
    assert res.blocked is True
    assert res.allowed is False
    assert res.guarded_gear == "reflex"
    assert res.verified_count == 1
    assert res.falsified_count == 1
    assert res.falsification_ratio == 0.5
    assert res.evidence_ratio == 0.5
    assert "`pkg/engine.py::verify_state`" in res.pruned_text
    assert "`pkg/engine.py::ghost`" not in res.pruned_text
    assert "[pruned-falsified-claim]" in res.pruned_text
    assert len(res.evidence) == 1
    assert len(res.pruned_claims) == 1
    assert res.pruned_claims[0]["severity"] == 0.75


def test_precomputed_claim_report_dataclass_and_dict() -> None:
    esc = ComputeEscalator()
    falsified_report = ClaimVerificationReport(
        repo_root="/repo",
        checked_count=1,
        verified=(),
        falsified=(
            ClaimFinding(
                kind="missing_symbol",
                raw="core/foo.py::missing",
                status="falsified",
                path="core/foo.py",
                symbol="missing",
                reason="Symbol missing.",
            ),
        ),
        passed=False,
        summary="Falsified 1/1 citation(s) (0 verified).",
    )
    d1 = esc.select_compute_gear(
        VERIFY_PROMPT,
        task_kind="coding",
        claim_report=falsified_report,
    )
    assert d1["gear"] == "reflex"
    assert d1["claim_guard"]["blocked"] is True
    assert d1["claim_guard"]["falsified_count"] == 1

    verified_dict_report = {
        "repo_root": "/repo",
        "checked_count": 1,
        "verified": [
            {
                "kind": "path_symbol",
                "raw": "core/foo.py::real_fn",
                "status": "verified",
                "path": "core/foo.py",
                "symbol": "real_fn",
                "reason": "AST symbol verified.",
            }
        ],
        "falsified": [],
        "passed": True,
        "summary": "Verified 1/1 citation(s); 0 falsified.",
    }
    d2 = esc.select_compute_gear(
        VERIFY_PROMPT,
        task_kind="coding",
        claim_report=verified_dict_report,
    )
    assert d2["gear"] == "verify"
    assert d2["claim_guard"]["allowed"] is True
    assert d2["verified_evidence"][0]["symbol"] == "real_fn"


def test_require_verified_evidence_and_bypass_flags(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    esc = ComputeEscalator()

    # Default allows prose with no citations
    prose_allowed = esc.select_compute_gear(
        VERIFY_PROMPT,
        task_kind="coding",
        claim_repo_root=repo,
    )
    assert prose_allowed["gear"] == "verify"
    assert prose_allowed["claim_guard"]["allowed"] is True
    assert prose_allowed["claim_guard"]["verified_count"] == 0

    # Strict mode blocks when no citations are verified
    prose_blocked = esc.select_compute_gear(
        VERIFY_PROMPT,
        task_kind="coding",
        claim_repo_root=repo,
        require_verified_evidence=True,
    )
    assert prose_blocked["gear"] == "reflex"
    assert prose_blocked["claim_guard"]["blocked"] is True
    assert "require_verified_evidence=True" in prose_blocked["claim_guard"]["reason"]

    # Explicit bypass skips guard even when falsified citations are present
    bypassed = esc.select_compute_gear(
        VERIFY_PROMPT,
        task_kind="coding",
        claim_text="See `pkg/missing.py::ghost`.",
        claim_repo_root=repo,
        verify_claims=False,
    )
    assert bypassed["gear"] == "verify"
    assert "claim_guard" not in bypassed


def test_low_entropy_reflex_skips_verification_and_preserves_backcompat(
    tmp_path: Path,
) -> None:
    repo = _make_sample_repo(tmp_path)
    esc = ComputeEscalator()

    reflex = esc.select_compute_gear(
        "hi",
        task_kind="chat",
        claim_text="See `pkg/missing.py::ghost`.",
        claim_repo_root=repo,
    )
    assert reflex["gear"] == "reflex"
    assert "claim_guard" not in reflex

    # No claim context preserves existing behavior
    compat = esc.select_compute_gear(VERIFY_PROMPT, task_kind="coding")
    assert compat["gear"] == "verify"
    assert "claim_guard" not in compat
