"""Unit tests for Epic 14.1: Nemesis Arena Dual-Oracle Gate, Failure Miner & Ratchet Vault."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from core.celestia_arena import SimulationArena, register_arena_tools
from core.cognition.nemesis_arena import (
    NemesisVault,
    evaluate_dual_oracle_exam,
    mine_failure_into_exam,
)
from core.rsi.athena.darwin_l8_nemesis import run_darwin_l8_nemesis
from core.tools.registry import ToolContext, ToolRegistry

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_dual_oracle_admission_gate_rules() -> None:
    valid = evaluate_dual_oracle_exam(
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.12,
        has_external_io=False,
        exam_id="nx_valid",
    )
    assert valid["admitted"] is True
    assert valid["verdict"] == "ADMITTED"
    assert 0.0 < valid["quality_score"] <= 1.0

    taut = evaluate_dual_oracle_exam(oracle_passed=True, baseline_passed=True, elapsed_s=0.05)
    assert taut["admitted"] is False
    assert "tautological" in taut["reasons"]

    impossible = evaluate_dual_oracle_exam(oracle_passed=False, baseline_passed=False, elapsed_s=0.05)
    assert impossible["admitted"] is False
    assert "impossible" in impossible["reasons"]

    inverted = evaluate_dual_oracle_exam(oracle_passed=False, baseline_passed=True, elapsed_s=0.05)
    assert inverted["admitted"] is False
    assert "inverted_oracle" in inverted["reasons"]

    slow = evaluate_dual_oracle_exam(oracle_passed=True, baseline_passed=False, elapsed_s=3.5)
    assert slow["admitted"] is False
    assert "timeout_budget_exceeded" in slow["reasons"]

    ext_flag = evaluate_dual_oracle_exam(
        oracle_passed=True, baseline_passed=False, elapsed_s=0.1, has_external_io=True
    )
    assert ext_flag["admitted"] is False
    assert "external_io_forbidden" in ext_flag["reasons"]

    ext_ast = evaluate_dual_oracle_exam(
        oracle_passed=True,
        baseline_passed=False,
        elapsed_s=0.1,
        code_snippet="import requests\nresp = requests.get('https://example.com')\n",
    )
    assert ext_ast["admitted"] is False
    assert "external_io_forbidden" in ext_ast["reasons"]
    assert "requests" in ext_ast["external_io_modules"]


def test_mine_failure_into_exam_determinism_and_secret_redaction() -> None:
    canary_short = "sk-live-secret888888"
    canary_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMTIzNDUifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    canary_pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"

    rec_a = {
        "error": f"KeyError: 'cfg' token={canary_short} bearer Bearer {canary_short}",
        "source": "chat_miss",
        "target_file": "core/brain.py",
        "traceback": f"jwt={canary_jwt}\n{canary_pem}\npassword='super-secret-value'",
    }
    rec_b = dict(rec_a)

    exam_a = mine_failure_into_exam(rec_a)
    exam_b = mine_failure_into_exam(rec_b)

    assert exam_a["exam_id"].startswith("nx_")
    assert exam_a["exam_id"] == exam_b["exam_id"]
    assert exam_a["error_type"] == "KeyError"
    assert exam_a["category"] == "missing_key"
    assert exam_a["redacted"] is True

    blob = json.dumps(exam_a)
    assert canary_short not in blob
    assert canary_jwt not in blob
    assert "MIIEowIBAAKCAQEA" not in blob
    assert "super-secret-value" not in blob

    bare_exam = mine_failure_into_exam(f"ValueError: leaked {canary_short} inline")
    assert canary_short not in json.dumps(bare_exam)
    assert bare_exam["error_type"] == "ValueError"


def test_nemesis_vault_persistence_and_permanent_ratchet(tmp_path: Path) -> None:
    vault_file = tmp_path / "nemesis_vault.json"
    vault = NemesisVault(vault_path=vault_file)

    bad_gate = evaluate_dual_oracle_exam(oracle_passed=True, baseline_passed=True, elapsed_s=0.1)
    with pytest.raises(ValueError, match="Dual-Oracle"):
        vault.admit_exam({"exam_id": "nx_bad", "title": "Should fail"}, gate_result=bad_gate)

    good_gate = evaluate_dual_oracle_exam(oracle_passed=True, baseline_passed=False, elapsed_s=0.1)
    vault.admit_exam(
        {"exam_id": "nx_1", "title": "Boundary overflow sk-live-secret888888"},
        gate_result=good_gate,
    )
    assert vault.frontier_cursor() == 0
    assert not vault.is_conquered("nx_1")

    vault.ratchet_conquered("nx_1", solver_run_id=901, evidence="fixed with sk-live-secret888888")
    assert vault.is_conquered("nx_1")
    assert vault.frontier_cursor() == 1

    # Permanent ratchet: re-admitting or re-ratcheting must never regress or double-increment.
    vault.admit_exam({"exam_id": "nx_1", "title": "Attempt downgrade"})
    assert vault.is_conquered("nx_1")
    vault.ratchet_conquered("nx_1", solver_run_id=902)
    assert vault.frontier_cursor() == 1

    # Reload from disk and verify persistence + secret redaction.
    disk_text = vault_file.read_text(encoding="utf-8")
    assert "sk-live-secret888888" not in disk_text
    reloaded = NemesisVault(vault_path=vault_file)
    assert reloaded.is_conquered("nx_1")
    assert reloaded.frontier_cursor() == 1
    assert reloaded.active_frontier_exam() is None

    with pytest.raises(KeyError):
        reloaded.ratchet_conquered("nx_missing")


def test_celestia_arena_registers_nemesis_tools(tmp_path: Path) -> None:
    arena = SimulationArena(
        arena_path=tmp_path / "arena.json",
        nemesis_vault_path=tmp_path / "nemesis_vault.json",
    )
    registry = ToolRegistry()
    register_arena_tools(registry, arena=arena)

    names = {spec.name for spec in registry.list_specs()}
    assert {"arena_stress_test", "nemesis_dual_oracle", "nemesis_vault"} <= names

    ctx = ToolContext(thread_id="test_nemesis")

    gate_res = asyncio.run(
        registry.execute(
            "nemesis_dual_oracle",
            {
                "oracle_passed": True,
                "baseline_passed": False,
                "elapsed_s": 0.15,
                "exam_id": "nx_tool",
                "title": "Tool admission test",
                "admit": True,
            },
            ctx,
        )
    )
    assert gate_res.ok
    gate_payload = json.loads(gate_res.output)
    assert gate_payload["gate"]["admitted"] is True
    assert gate_payload["admitted_exam"]["exam_id"] == "nx_tool"

    mine_res = asyncio.run(
        registry.execute(
            "nemesis_vault",
            {
                "action": "mine",
                "failure_record": {"error": "TypeError: bad arg token=sk-live-secret888888", "source": "unit"},
                "admit": True,
            },
            ctx,
        )
    )
    assert mine_res.ok
    mined_payload = json.loads(mine_res.output)
    assert "sk-live-secret888888" not in mine_res.output
    mined_id = mined_payload["exam"]["exam_id"]

    ratchet_res = asyncio.run(
        registry.execute(
            "nemesis_vault",
            {"action": "ratchet", "exam_id": mined_id, "solver_run_id": 77},
            ctx,
        )
    )
    assert ratchet_res.ok
    assert json.loads(ratchet_res.output)["frontier_cursor"] == 1

    status_res = asyncio.run(registry.execute("nemesis_vault", {"action": "status"}, ctx))
    assert status_res.ok
    status_payload = json.loads(status_res.output)
    assert status_payload["conquered_count"] == 1
    assert status_payload["active_count"] == 1

    l8_res = asyncio.run(registry.execute("nemesis_vault", {"action": "verify_l8"}, ctx))
    assert l8_res.ok
    l8_payload = json.loads(l8_res.output)
    assert l8_payload["gate_passed"]["l8_dual_oracle_admission_gate"] is True
    assert l8_payload["gate_passed"]["l8_real_failure_log_to_exam_miner"] is True
    assert l8_payload["gate_passed"]["l8_permanent_ratchet_regression_vault"] is True


def test_darwin_l8_nemesis_exams_and_loc_budget() -> None:
    module_path = PROJECT_ROOT / "core" / "cognition" / "nemesis_arena.py"
    loc = len(module_path.read_text(encoding="utf-8").splitlines())
    assert loc <= 360, f"nemesis_arena.py exceeds 360 LOC: {loc}"

    report = run_darwin_l8_nemesis(PROJECT_ROOT)
    by_id = {c["id"]: c for c in report["challenges"]}
    assert by_id["l8_dual_oracle_admission_gate"]["passed"] is True
    assert by_id["l8_real_failure_log_to_exam_miner"]["passed"] is True
    assert by_id["l8_permanent_ratchet_regression_vault"]["passed"] is True
