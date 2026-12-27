from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys

from core.belief_graph import BeliefGraph
from core.celestia_reasoner import CelestiaReasoner
from core.cognition.autofix_synthesizer import synthesize_and_verify_fix
from core.cognition.bughunt_investigator import investigate_failure
from core.cognition.claim_verifier import verify_draft_claims
from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.registry import ToolContext, ToolRegistry


def _write_ratio_fixture(root: Path) -> tuple[str, str, str]:
    math_src = "def ratio(a: int, b: int) -> float:\n    return a / b\n"
    decoy_auth = "def auth_ok() -> bool:\n    return True\n"
    decoy_metrics = "def emit_metric() -> int:\n    return 1\n"
    (root / "math_util.py").write_text(math_src, encoding="utf-8")
    (root / "decoy_auth.py").write_text(decoy_auth, encoding="utf-8")
    (root / "decoy_metrics.py").write_text(decoy_metrics, encoding="utf-8")
    (root / "test_ratio.py").write_text(
        "from math_util import ratio\n\n"
        "def test_ratio_values() -> None:\n"
        "    assert ratio(10, 2) == 5.0\n"
        "    assert ratio(10, 0) == 0.0\n",
        encoding="utf-8",
    )
    return math_src, decoy_auth, decoy_metrics


def test_autofix_flips_test_ratio_fail_to_pass_and_preserves_decoys(tmp_path: Path) -> None:
    math_src, decoy_auth, decoy_metrics = _write_ratio_fixture(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    tb = 'Traceback (most recent call last):\n  File "math_util.py", line 2, in ratio\nZeroDivisionError: division by zero'

    res = synthesize_and_verify_fix(
        tmp_path,
        tb,
        test_cmd=[sys.executable, "-m", "pytest", "test_ratio.py", "-q"],
        belief_graph=bg,
    )

    assert res["ok"] is True
    assert res["baseline_passed"] is False
    assert res["fixed"] is True
    assert res["verified_passed"] is True
    assert res["target_file"] == "math_util.py"
    assert res["decoys_untouched"] is True
    assert "math_util.py" in res["unified_diff"]
    assert (tmp_path / "math_util.py").read_text(encoding="utf-8") == math_src
    assert (tmp_path / "decoy_auth.py").read_text(encoding="utf-8") == decoy_auth
    assert (tmp_path / "decoy_metrics.py").read_text(encoding="utf-8") == decoy_metrics

    ranked = bg.rank_hypotheses(include_disproven=True)
    assert any(h.status == "supported" and h.support_count >= 1 and "math_util.py" in h.title for h in ranked)
    assert any(
        ev.source == "autofix_sandbox_verifier" and ev.polarity == "support"
        for h in ranked
        for ev in bg.list_evidence(h.id)
    )

    ver = verify_draft_claims(res["summary"], repo_root=tmp_path)
    assert len(ver.falsified) == 0
    assert len(ver.verified) >= 1
    assert len(res["claim_verification"]["falsified"]) == 0


def test_autofix_handles_value_error_key_error_and_none_guard(tmp_path: Path) -> None:
    val_dir = tmp_path / "val_case"
    val_dir.mkdir()
    (val_dir / "parser.py").write_text("def parse_int(raw: str) -> int:\n    return int(raw)\n", encoding="utf-8")
    (val_dir / "test_parser.py").write_text(
        "from parser import parse_int\n\ndef test_parse() -> None:\n    assert parse_int('7') == 7\n    assert parse_int('bad') == 0\n",
        encoding="utf-8",
    )
    res_val = synthesize_and_verify_fix(
        val_dir,
        'File "parser.py", line 2, in parse_int\nValueError: invalid literal for int()',
        test_cmd="pytest test_parser.py -q",
        belief_graph=BeliefGraph(db_path=val_dir / "bg.sqlite3"),
    )
    assert res_val["fixed"] is True
    assert res_val["target_file"] == "parser.py"
    assert len(res_val["claim_verification"]["falsified"]) == 0

    key_dir = tmp_path / "key_case"
    key_dir.mkdir()
    (key_dir / "cfg.py").write_text("def read_flag(cfg: dict, key: str) -> str | None:\n    return cfg[key]\n", encoding="utf-8")
    (key_dir / "test_cfg.py").write_text(
        "from cfg import read_flag\n\ndef test_flag() -> None:\n    assert read_flag({'a': '1'}, 'a') == '1'\n    assert read_flag({}, 'missing') is None\n",
        encoding="utf-8",
    )
    res_key = synthesize_and_verify_fix(
        key_dir,
        'File "cfg.py", line 2, in read_flag\nKeyError: \'missing\'',
        test_cmd=[sys.executable, "-m", "pytest", "test_cfg.py", "-q"],
        belief_graph=BeliefGraph(db_path=key_dir / "bg.sqlite3"),
    )
    assert res_key["fixed"] is True
    assert res_key["target_file"] == "cfg.py"
    assert len(res_key["claim_verification"]["falsified"]) == 0

    none_dir = tmp_path / "none_case"
    none_dir.mkdir()
    (none_dir / "norm.py").write_text("def clean(text: str | None) -> str | None:\n    return text.strip()\n", encoding="utf-8")
    (none_dir / "test_norm.py").write_text(
        "from norm import clean\n\ndef test_clean() -> None:\n    assert clean(' hi ') == 'hi'\n    assert clean(None) is None\n",
        encoding="utf-8",
    )
    res_none = synthesize_and_verify_fix(
        none_dir,
        'File "norm.py", line 2, in clean\nAttributeError: \'NoneType\' object has no attribute \'strip\'',
        test_cmd=[sys.executable, "-m", "pytest", "test_norm.py", "-q"],
        belief_graph=BeliefGraph(db_path=none_dir / "bg.sqlite3"),
    )
    assert res_none["fixed"] is True
    assert res_none["target_file"] == "norm.py"
    assert len(res_none["claim_verification"]["falsified"]) == 0


def test_bughunt_investigator_wiring_runs_autofix_synthesis(tmp_path: Path) -> None:
    _write_ratio_fixture(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    tb = 'Traceback (most recent call last):\n  File "math_util.py", line 2, in ratio\nZeroDivisionError: division by zero'

    res = investigate_failure(
        tmp_path,
        tb,
        belief_graph=bg,
        synthesize_fix=True,
        test_cmd=[sys.executable, "-m", "pytest", "test_ratio.py", "-q"],
    )

    assert "autofix" in res
    assert res["autofix"]["fixed"] is True
    assert res["autofix"]["verified_passed"] is True
    assert res["autofix"]["decoys_untouched"] is True
    assert len(res["autofix"]["claim_verification"]["falsified"]) == 0
    json.dumps(res)


def test_autofix_records_refute_and_reports_unfixable_failure(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    (tmp_path / "decoy.py").write_text("def noop() -> int:\n    return 0\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    tb = 'Traceback (most recent call last):\n  File "test_calc.py", line 4, in test_add\nAssertionError: assert -1 == 5'

    res = synthesize_and_verify_fix(
        tmp_path,
        tb,
        test_cmd=[sys.executable, "-m", "pytest", "test_calc.py", "-q"],
        belief_graph=bg,
    )

    assert res["ok"] is True
    assert res["baseline_passed"] is False
    assert res["fixed"] is False
    assert res["decoys_untouched"] is True
    assert len(res["claim_verification"]["falsified"]) == 0
    ranked = bg.rank_hypotheses(include_disproven=True)
    assert any(h.refute_count >= 1 for h in ranked)


def test_autofix_live_apply_reverify_and_belief_evidence(tmp_path: Path) -> None:
    math_src, decoy_auth, decoy_metrics = _write_ratio_fixture(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    tb = 'Traceback (most recent call last):\n  File "math_util.py", line 2, in ratio\nZeroDivisionError: division by zero'

    res = synthesize_and_verify_fix(
        tmp_path,
        tb,
        test_cmd=[sys.executable, "-m", "pytest", "test_ratio.py", "-q"],
        belief_graph=bg,
        apply_fix=True,
    )

    assert res["fixed"] is True
    assert res["applied"] is True
    assert res["live_verified_passed"] is True
    assert res["decoys_untouched"] is True
    assert (tmp_path / "math_util.py").read_text(encoding="utf-8") != math_src
    assert (tmp_path / "decoy_auth.py").read_text(encoding="utf-8") == decoy_auth
    assert (tmp_path / "decoy_metrics.py").read_text(encoding="utf-8") == decoy_metrics
    assert any(
        ev.source == "autofix_live_verifier" and ev.polarity == "support"
        for h in bg.rank_hypotheses(include_disproven=True)
        for ev in bg.list_evidence(h.id)
    )
    assert len(res["claim_verification"]["falsified"]) == 0


def test_autofix_failing_test_tool_registered_and_applies_live_fix(tmp_path: Path) -> None:
    math_src, decoy_auth, decoy_metrics = _write_ratio_fixture(tmp_path)
    registry = ToolRegistry()
    register_code_intel_tools(registry)
    spec = registry.get("autofix_failing_test")
    assert spec is not None

    tb = 'Traceback (most recent call last):\n  File "math_util.py", line 2, in ratio\nZeroDivisionError: division by zero'
    ctx = ToolContext(state=None, memory=None)
    result = asyncio.run(
        spec.handler(
            {
                "path": str(tmp_path),
                "traceback_text": tb,
                "test_cmd": "pytest test_ratio.py -q",
                "apply_fix": True,
            },
            ctx,
        )
    )
    assert result.ok is True
    payload = json.loads(result.output)
    assert payload["fixed"] is True
    assert payload["applied"] is True
    assert payload["live_verified_passed"] is True
    assert payload["decoys_untouched"] is True
    assert len(payload["claim_verification"]["falsified"]) == 0
    assert (tmp_path / "math_util.py").read_text(encoding="utf-8") != math_src
    assert (tmp_path / "decoy_auth.py").read_text(encoding="utf-8") == decoy_auth
    assert (tmp_path / "decoy_metrics.py").read_text(encoding="utf-8") == decoy_metrics


def test_celestia_reasoner_auto_triggers_autofix_and_applies_patch(tmp_path: Path) -> None:
    math_src, decoy_auth, decoy_metrics = _write_ratio_fixture(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", belief_graph=bg)
    tb = 'Traceback (most recent call last):\n  File "math_util.py", line 2, in ratio\nZeroDivisionError: division by zero'

    async def _fake_runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict:
        return {"title": strategy, "proposal": "Guard zero division in `math_util.py:2`.", "scores": {"correctness": 88}}

    res = asyncio.run(
        reasoner.reason(
            tb,
            branches=2,
            depth=1,
            verify_code=False,
            workspace_path=str(tmp_path),
            branch_runner=_fake_runner,
            belief_graph=bg,
            apply_autofix=True,
        )
    )
    assert "autofix" in res
    assert res["autofix"]["fixed"] is True
    assert res["autofix"]["applied"] is True
    assert res["autofix"]["live_verified_passed"] is True
    assert res["autofix"]["decoys_untouched"] is True
    assert (tmp_path / "math_util.py").read_text(encoding="utf-8") != math_src
    assert (tmp_path / "decoy_auth.py").read_text(encoding="utf-8") == decoy_auth
    assert (tmp_path / "decoy_metrics.py").read_text(encoding="utf-8") == decoy_metrics

