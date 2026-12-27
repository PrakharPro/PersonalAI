"""Deterministic unit tests for ArenaAdmissionSibling extraction (backlog #302)."""

from __future__ import annotations

import math
from pathlib import Path

from core.brain import HybridBrain
from core.cognition.nemesis_arena import NemesisVault
from core.synapses import arena_admission_sibling

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_admits_valid_discriminating_l8_probe() -> None:
    arena_admission_sibling._reset_admission_diagnostics()
    res = arena_admission_sibling.evaluate_admission(
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.15,
        max_elapsed_s=2.0,
        exam_id="nx_valid_001",
        code_snippet="def probe(fn):\n    assert fn(2) == 4\n",
    )
    assert res["admitted"] is True
    assert res["verdict"] == "ADMITTED"
    assert res["risk_tier"] == "safe"
    assert res["quality_score"] > 0.9
    assert res["reasons"] == []


def test_rejects_dual_oracle_and_timeout_violations() -> None:
    arena_admission_sibling._reset_admission_diagnostics()
    taut = arena_admission_sibling.evaluate_admission(oracle_passed=True, baseline_passed=True)
    assert not taut["admitted"] and "tautological" in taut["reasons"]

    impos = arena_admission_sibling.evaluate_admission(oracle_passed=False, baseline_passed=False)
    assert not impos["admitted"] and "impossible" in impos["reasons"]

    inv = arena_admission_sibling.evaluate_admission(oracle_passed=False, baseline_passed=True)
    assert not inv["admitted"] and "inverted_oracle" in inv["reasons"]

    slow = arena_admission_sibling.evaluate_admission(
        oracle_passed=True, baseline_passed=False, elapsed_s=3.5, max_elapsed_s=2.0
    )
    assert not slow["admitted"] and "timeout_budget_exceeded" in slow["reasons"]

    neg = arena_admission_sibling.evaluate_admission(
        oracle_passed=True, baseline_passed=False, elapsed_s=-0.1
    )
    assert not neg["admitted"] and "timeout_budget_exceeded" in neg["reasons"]

    nan = arena_admission_sibling.evaluate_admission(
        oracle_passed=True, baseline_passed=False, elapsed_s=math.nan
    )
    assert not nan["admitted"] and "timeout_budget_exceeded" in nan["reasons"]


def test_rejects_l8_security_and_hygiene_violations() -> None:
    arena_admission_sibling._reset_admission_diagnostics()
    cases = [
        ("import requests\nrequests.get('https://example.com')\n", "external_io_forbidden"),
        ("import urllib.request\n", "external_io_forbidden"),
        ("import subprocess\nsubprocess.run(['ls'])\n", "dangerous_primitive_forbidden"),
        ("x = eval('1+1')\n", "dangerous_primitive_forbidden"),
        ("import os\nos.system('echo hi')\n", "dangerous_primitive_forbidden"),
        ("def broken(:\n    pass\n", "probe_syntax_error"),
        ("TOKEN = 'sk-proj-1234567890abcdef1234'\n", "secret_leak_forbidden"),
    ]
    for snippet, expected_reason in cases:
        res = arena_admission_sibling.evaluate_admission(
            oracle_passed=True, baseline_passed=False, elapsed_s=0.05, code_snippet=snippet
        )
        assert res["admitted"] is False, snippet
        assert res["risk_tier"] == "blocked", snippet
        assert expected_reason in res["reasons"], f"expected {expected_reason} in {res['reasons']}"


def test_brain_delegates_arena_admission_and_tracks_diagnostics() -> None:
    arena_admission_sibling._reset_admission_diagnostics()
    brain = HybridBrain.__new__(HybridBrain)

    ok_res = brain._evaluate_arena_admission(
        oracle_passed=True, baseline_passed=False, elapsed_s=0.2, exam_id="nx_brain_ok"
    )
    bad_res = brain._evaluate_arena_admission(
        oracle_passed=True, baseline_passed=True, elapsed_s=0.1, exam_id="nx_brain_bad"
    )
    assert ok_res["admitted"] is True
    assert bad_res["admitted"] is False

    diag = arena_admission_sibling._get_admission_diagnostics(brain)
    assert diag["total_evaluated"] == 2
    assert diag["admitted_count"] == 1
    assert diag["rejected_count"] == 1
    assert diag["rejection_reasons"]["tautological"] == 1
    assert diag["last_exam_id"] == "nx_brain_bad"


def test_vault_integration_admits_only_passing_exams(tmp_path: Path) -> None:
    vault = NemesisVault(vault_path=tmp_path / "nemesis_vault.json")
    admitted = arena_admission_sibling.evaluate_admission(
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.1,
        exam_id="nx_vault_pass",
        metadata={"title": "Clean probe"},
        vault=vault,
        admit_to_vault=True,
    )
    assert admitted["admitted"] is True
    assert admitted["vault_admitted"] is True
    assert any(e["exam_id"] == "nx_vault_pass" for e in vault.list_exams())

    rejected = arena_admission_sibling.evaluate_admission(
        oracle_passed=False,
        baseline_passed=True,
        elapsed_s=0.1,
        exam_id="nx_vault_fail",
        metadata={"title": "Inverted probe"},
        vault=vault,
        admit_to_vault=True,
    )
    assert rejected["admitted"] is False
    assert rejected["vault_admitted"] is False
    assert all(e["exam_id"] != "nx_vault_fail" for e in vault.list_exams())


def test_arena_admission_sibling_structural_budgets() -> None:
    sibling = REPO_ROOT / "core" / "synapses" / "arena_admission_sibling.py"
    assert len(sibling.read_text(encoding="utf-8").splitlines()) <= 360

    brain_src = (REPO_ROOT / "core" / "brain.py").read_text(encoding="utf-8")
    assert "arena_admission_sibling.evaluate_admission(" in brain_src
