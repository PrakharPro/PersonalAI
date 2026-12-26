from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.celestia_reasoner import CelestiaReasoner
from core.synapses.claim_verifier_reasoner_synapse import (
    ReasonerClaimAudit,
    verify_reasoner_claims,
)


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


def test_verify_reasoner_claims_verified_and_falsified(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    draft = (
        "Verified ref `pkg/worker.py::JobRunner.run_once` and `pkg/worker.py::healthy_fn`. "
        "Bad ref `pkg/missing.py::ghost` and `pkg/worker.py::does_not_exist`."
    )

    audit = verify_reasoner_claims(draft, repo_root=repo)

    assert isinstance(audit, ReasonerClaimAudit)
    assert audit.passed is False
    assert audit.checked_count == 4
    assert len(audit.verified) == 2
    assert len(audit.falsified) == 2
    assert {f.status for f in audit.verified} == {"verified"}
    assert {f.status for f in audit.falsified} == {"falsified"}
    data = audit.to_dict()
    assert data["verified_count"] == 2
    assert data["falsified_count"] == 2
    assert len(data["findings"]) == 4


def test_verify_reasoner_claims_quantitative_line_counts_and_fences(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    fenced = "```python\n# Ignore `pkg/ignored.py` (999 lines)\n```"
    draft = (
        f"`pkg/worker.py` (6 lines) is healthy. "
        f"`pkg/worker.py` has 42 lines which is wrong. "
        f"Check `../outside.py` (10 lines).\n{fenced}"
    )

    audit = verify_reasoner_claims(draft, repo_root=repo)

    assert audit.passed is False
    verified_lc = [f for f in audit.verified if f.kind == "line_count_claim"]
    falsified_lc = [f for f in audit.falsified if f.kind == "line_count_claim"]
    escapes = [f for f in audit.falsified if f.kind == "path_escape"]
    assert len(verified_lc) == 1
    assert verified_lc[0].line_end == 6
    assert len(falsified_lc) == 1
    assert "Claimed 42" in falsified_lc[0].reason
    assert len(escapes) >= 1
    assert all("ignored.py" not in f.raw for f in audit.findings)


def test_verify_reasoner_claims_empty_draft(tmp_path: Path) -> None:
    audit = verify_reasoner_claims("   ", repo_root=tmp_path)
    assert audit.passed is True
    assert audit.checked_count == 0
    assert audit.findings == ()
    assert audit.summary == "No draft claims to verify."


def test_resolve_compute_plan_surfaces_claim_findings_even_on_reflex(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json")

    plan = reasoner.resolve_compute_plan(
        compute_gear="reflex",
        problem="hi",
        draft_text="See `pkg/worker.py::healthy_fn` and `pkg/nope.py::missing` (12 lines).",
        workspace_path=repo,
    )

    assert plan["gear"] == "reflex"
    assert plan["claim_verification_passed"] is False
    assert len(plan["claim_findings"]) >= 2
    assert len(plan["falsified_claims"]) >= 1
    assert plan["claim_audit"]["passed"] is False
    assert "Falsified" in plan["claim_summary"]

    passing_plan = reasoner.resolve_compute_plan(
        compute_gear="reflex",
        problem="hi",
        draft_text="See `pkg/worker.py::healthy_fn` (`pkg/worker.py` has 6 lines).",
        workspace_path=repo,
    )
    assert passing_plan["claim_verification_passed"] is True
    assert passing_plan["claim_audit"]["passed"] is True
    assert passing_plan["falsified_claims"] == []
    assert len(passing_plan["claim_findings"]) >= 2


def test_reason_surfaces_claim_findings_and_persists_cleanly(tmp_path: Path) -> None:
    repo = _write_sample_repo(tmp_path)
    trees_path = tmp_path / "trees.json"
    reasoner = CelestiaReasoner(trees_path=trees_path)

    async def _runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        if "First-Principles" in strategy:
            return {
                "title": "Winner With Valid Ref",
                "proposal": "Keep `pkg/worker.py::healthy_fn`.",
                "scores": {"correctness": 92, "completeness": 90, "elegance": 88, "edge_cases": 89},
            }
        return {
            "title": "Baseline",
            "proposal": "Inspect `pkg/worker.py`.",
            "scores": {"correctness": 65, "completeness": 65, "elegance": 65, "edge_cases": 65},
        }

    res = asyncio.run(
        reasoner.reason(
            "Simple check",
            branches=2,
            depth=1,
            verify_code=False,
            compute_gear="reflex",
            workspace_path=str(repo),
            branch_runner=_runner,
        )
    )

    assert res["ok"] is True
    assert res["claim_verification_passed"] is True

    reloaded = CelestiaReasoner(trees_path=trees_path)
    saved = reloaded.get_run(res["run_id"])
    assert saved is not None
    assert saved["claim_verification_passed"] is True
