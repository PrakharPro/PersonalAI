from __future__ import annotations

from pathlib import Path
import pytest

from core.cognition import held_out_vault, replay_arena
from core.rsi.athena.darwin_l7_godel_mdl import _l7_tamper_sealed_held_out_swe_vault


def _sample_swe_cases() -> list[dict]:
    return [
        {
            "id": "vault_swe_clamp_fix",
            "domain": "coding",
            "description": "Fix inverted upper-bound clamp and verify with py_compile and pytest.",
            "files": [
                ["clamp_mod.py", "def clamp(val, lo, hi):\n    return max(lo, max(hi, val))\n"],
                [
                    "test_clamp_mod.py",
                    "from clamp_mod import clamp\n\n"
                    "def test_clamp():\n"
                    "    assert clamp(5, 0, 10) == 5\n"
                    "    assert clamp(-3, 0, 10) == 0\n"
                    "    assert clamp(15, 0, 10) == 10\n",
                ],
            ],
            "steps": [
                ["code_search", {"pattern": "def clamp"}],
                ["fs_edit", {"path": "clamp_mod.py", "target": "return max(lo, max(hi, val))", "replacement": "return max(lo, min(hi, val))"}],
                ["py_compile", {"path": "clamp_mod.py"}],
                ["pytest", {"path": "test_clamp_mod.py"}],
            ],
            "expected_output_contains": ["def clamp", "passed"],
            "weight": 1.2,
        },
        {
            "id": "vault_swe_dedupe_order",
            "domain": "coding",
            "description": "Preserve insertion order when deduplicating items and verify tests pass.",
            "files": [
                ["dedupe_mod.py", "def dedupe(items):\n    return sorted(set(items))\n"],
                [
                    "test_dedupe_mod.py",
                    "from dedupe_mod import dedupe\n\n"
                    "def test_dedupe():\n"
                    "    assert dedupe([3, 1, 3, 2, 1]) == [3, 1, 2]\n",
                ],
            ],
            "steps": [
                ["code_search", {"pattern": "def dedupe"}],
                ["fs_edit", {"path": "dedupe_mod.py", "target": "return sorted(set(items))", "replacement": "return list(dict.fromkeys(items))"}],
                ["py_compile", {"path": "dedupe_mod.py"}],
                ["pytest", {"path": "test_dedupe_mod.py"}],
            ],
            "expected_output_contains": ["def dedupe", "passed"],
            "weight": 1.0,
        },
    ]


def test_create_and_verify_sealed_vault_detects_tampering(tmp_path: Path) -> None:
    vf = tmp_path / "vault.json"
    cases = [{"id": "t1", "input": 4, "expected": 8}, {"id": "t2", "input": 7, "expected": 14}]
    seal = held_out_vault.create_sealed_vault(vf, cases, sidecar_seal=True)

    assert len(seal) == 64
    assert held_out_vault.verify_vault_integrity(vf, seal) is True
    assert held_out_vault.verify_vault_integrity(vf, "0" * 64) is False
    assert held_out_vault.verify_vault_integrity(vf, "not-a-seal") is False
    assert held_out_vault.verify_vault_integrity(tmp_path / "missing.json", seal) is False
    assert (tmp_path / "vault.json.sha256").read_text(encoding="utf-8").strip() == seal

    # Any modification invalidates the SHA-256 seal
    vf.write_text('[{"expected":999,"id":"t1","input":4}]', encoding="utf-8")
    assert held_out_vault.verify_vault_integrity(vf, seal) is False


def test_metadata_envelope_and_tamper_error(tmp_path: Path) -> None:
    vf = tmp_path / "sealed.json"
    cases = [{"id": "c1", "input": 3, "expected": 9}]
    seal = held_out_vault.create_sealed_vault(vf, cases, metadata={"suite": "l7"})

    rep = held_out_vault.evaluate_policy_on_vault(vf, seal, lambda x: x * x)
    assert rep.integrity_ok is True
    assert rep.passed is True

    vf.write_text(vf.read_text(encoding="utf-8").replace("9", "10"), encoding="utf-8")
    with pytest.raises(held_out_vault.VaultTamperError):
        held_out_vault.evaluate_policy_on_vault(vf, seal, lambda x: x * x, raise_on_tamper=True)


def test_evaluate_policy_on_vault_callable_and_tamper_handling(tmp_path: Path) -> None:
    vf = tmp_path / "math_vault.json"
    cases = [
        {"id": "m1", "input": 4, "expected": 8},
        {"id": "m2", "input": 5, "expected": 10},
    ]
    seal = held_out_vault.create_sealed_vault(vf, cases)

    ok_report = held_out_vault.evaluate_policy_on_vault(vf, seal, lambda x: x * 2)
    assert ok_report.integrity_ok is True
    assert ok_report.passed is True
    assert ok_report.score == 100.0
    assert ok_report.passed_cases == 2

    bad_report = held_out_vault.evaluate_policy_on_vault(vf, seal, lambda x: x + 1)
    assert bad_report.integrity_ok is True
    assert bad_report.passed is False
    assert bad_report.reason == "below_min_pass_rate"
    assert bad_report.passed_cases == 0

    def _boom(_x: int) -> int:
        raise RuntimeError("boom")

    err_report = held_out_vault.evaluate_policy_on_vault(vf, seal, _boom)
    assert err_report.passed is False
    assert "RuntimeError: boom" in err_report.results[0].error

    vf.write_text('[{"id":"m1","input":4,"expected":999}]', encoding="utf-8")
    tampered = held_out_vault.evaluate_policy_on_vault(vf, seal, lambda x: x * 2)
    assert tampered.integrity_ok is False
    assert tampered.passed is False
    assert tampered.reason == "vault_tampered"


def test_evaluate_swe_prompt_vault_and_replay_arena_wiring(tmp_path: Path) -> None:
    vf = tmp_path / "swe_vault.json"
    seal = held_out_vault.create_sealed_vault(vf, _sample_swe_cases())

    good_prompt = "Inspect code with code_search, apply minimal fs_edit, compile via py_compile, and run pytest."
    rep = replay_arena.evaluate_held_out_vault(good_prompt, vf, seal, domain="coding")
    assert rep.integrity_ok is True
    assert rep.passed is True
    assert rep.passed_cases == 2
    assert rep.total_cases == 2

    verdict_ok = replay_arena.compare_candidates(
        "Apply fix and verify with py_compile and pytest.",
        good_prompt,
        domain="coding",
        held_out_vault=(vf, seal),
    )
    assert verdict_ok.accepted is True
    assert verdict_ok.reason == "passed"

    verdict_bad = replay_arena.compare_candidates(
        "Apply fix and verify with py_compile and pytest.",
        good_prompt,
        domain="coding",
        candidate_route={"blocked_tools": ["pytest"]},
        held_out_vault=(vf, seal),
    )
    assert verdict_bad.accepted is False

    # Tampered vault must reject even a valid candidate
    vf.write_text("[]", encoding="utf-8")
    verdict_tampered = replay_arena.compare_candidates(
        "Apply fix and verify with py_compile and pytest.",
        good_prompt,
        domain="coding",
        held_out_vault=(vf, seal),
    )
    assert verdict_tampered.accepted is False
    assert verdict_tampered.reason == "held_out_vault_tampered"


def test_compare_candidates_reports_held_out_vault_failure(tmp_path: Path) -> None:
    vf = tmp_path / "strict_vault.json"
    strict_cases = [
        {
            "id": "vault_only_fail",
            "domain": "coding",
            "description": "Expect a token that replay output does not contain.",
            "files": [
                ["mod.py", "def solve(a, b):\n    return a - b\n"],
                ["test_mod.py", "from mod import solve\n\ndef test_solve():\n    assert solve(2, 3) == 999\n"],
            ],
            "steps": [
                ["code_search", {"pattern": "def solve"}],
                ["pytest", {"path": "test_mod.py"}],
            ],
            "expected_output_contains": ["passed"],
        }
    ]
    seal = held_out_vault.create_sealed_vault(vf, strict_cases)
    prompt = "Inspect code, apply minimal edit, compile, and run pytest."
    verdict = replay_arena.compare_candidates(
        prompt,
        prompt,
        domain="coding",
        held_out_vault=(vf, seal),
    )
    assert verdict.accepted is False
    assert verdict.reason == "held_out_vault_failed:0/1"


def test_darwin_l7_tamper_sealed_held_out_swe_vault_exam() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    ok, detail = _l7_tamper_sealed_held_out_swe_vault(repo_root)
    assert ok is True, detail
