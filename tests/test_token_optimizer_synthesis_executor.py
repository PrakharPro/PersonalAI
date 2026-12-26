from __future__ import annotations

import json
from pathlib import Path

from core.cognition.synthesis_executor import synthesize_and_verify_variants
from core.token_optimizer import TokenOptimizer
from core.token_optimizer import synthesis_executor as token_opt_synthesis_executor


def test_token_optimizer_reexports_synthesis_executor() -> None:
    assert token_opt_synthesis_executor.synthesize_and_verify_variants is synthesize_and_verify_variants


VERBOSE_SOURCE = '''
def compute_weighted_score(base_value: int, multiplier: int) -> int:
    """Compute a deterministic weighted score with verbose documentation and dead code.

    This docstring exists to verify AST-based docstring stripping, constant folding,
    dead-branch elimination, and local identifier compaction.
    """
    # Verbose intermediate setup that should fold down cleanly
    seconds_in_two_hours = 2 * 60 * 60
    if False:
        return -999999
    if True:
        scaled_intermediate_value = base_value * multiplier + (seconds_in_two_hours - 7200)
        return scaled_intermediate_value + 10
    unreachable_fallback = base_value - 1
    return unreachable_fallback
'''


def test_synthesis_produces_verified_input_varying_variants() -> None:
    cases = [
        {"args": (3, 4), "expected": 22},
        {"args": (10, 2), "expected": 30},
        {"args": (-5, 3), "expected": -5},
    ]
    res = synthesize_and_verify_variants(VERBOSE_SOURCE, entry_func="compute_weighted_score", test_cases=cases)

    assert res["ok"] is True
    assert res["entry_func"] == "compute_weighted_score"
    assert res["verified_count"] >= 1
    best = res["best_variant"]
    assert best is not None
    assert best["verified"] is True
    assert best["input_varying"] is True
    assert best["distinct_outputs"] == 3
    assert best["cases_passed"] == 3
    assert res["tokens_saved"] > 0
    assert res["chars_saved"] > 0
    assert res["reduction_pct"] > 0.0
    assert "if False" not in best["code"]
    assert "999999" not in best["code"]


def test_synthesis_auto_probes_non_echo_outputs() -> None:
    src = '''
def double_plus_offset(value: int) -> int:
    """Double the input and add a constant offset."""
    offset_amount = 3 * 4
    doubled_value = value * 2
    return doubled_value + offset_amount
'''
    res = synthesize_and_verify_variants(src)
    assert res["ok"] is True
    assert res["verified_count"] >= 1
    best = res["best_variant"]
    assert best is not None
    assert best["input_varying"] is True
    assert best["distinct_outputs"] >= 2
    assert res["tokens_saved"] > 0


def test_synthesis_redacts_secrets_from_all_outputs() -> None:
    fake_openai = "sk-test1234567890abcdef"
    fake_github = "ghp_1234567890abcdefghij123456"
    fake_aws = "AKIA1234567890ABCDEF"
    fake_pw = "super_secret_pw_99"
    src = f'''
def tag_payload(label: str) -> str:
    """Attach a harmless tag; secrets in comments/literals must be redacted."""
    api_key = "{fake_openai}"
    github_token = "{fake_github}"
    aws_key = "{fake_aws}"
    password = "{fake_pw}"
    return f"{{label}}:{{len(api_key) + len(github_token) + len(aws_key) + len(password)}}"
'''
    res = synthesize_and_verify_variants(
        src,
        entry_func="tag_payload",
        test_cases=[{"args": ("alpha",)}, {"args": ("beta",)}],
    )
    assert res["ok"] is True
    assert res["secrets_redacted"] >= 3
    dumped = json.dumps(res)
    for raw_secret in (fake_openai, fake_github, fake_aws, fake_pw):
        assert raw_secret not in dumped
    assert "[REDACTED_SECRET]" in dumped


def test_synthesis_rejects_unsafe_ast() -> None:
    for unsafe_src in (
        "import os\ndef bad(x):\n    return os.getcwd()\n",
        "def bad(x):\n    return eval(x)\n",
        "def bad(x):\n    return open(x).read()\n",
        "def bad(x):\n    return ().__class__.__bases__[0].__subclasses__()\n",
    ):
        res = synthesize_and_verify_variants(unsafe_src)
        assert res["ok"] is False
        assert "unsafe AST rejected" in res["error"]
        assert res["best_variant"] is None


def test_token_optimizer_optimize_wires_synthesis_and_respects_enabled(tmp_path: Path) -> None:
    opt = TokenOptimizer(state_path=tmp_path / "opt.json")

    trivial = opt.optimize("hi")
    assert trivial["effective_tier"] == "nano"
    assert trivial["synthesis"] is None

    with_synth = opt.optimize(
        "optimize this function",
        source_code=VERBOSE_SOURCE,
        entry_func="compute_weighted_score",
        test_cases=[{"args": (2, 5)}, {"args": (4, 6)}],
    )
    assert with_synth["synthesis"] is not None
    assert with_synth["synthesis"]["ok"] is True
    assert with_synth["synthesis"]["best_variant"]["input_varying"] is True

    opt.configure(enabled=False)
    disabled = opt.optimize("optimize this function", source_code=VERBOSE_SOURCE)
    assert disabled["synthesis"] is None


def test_brain_live_wiring_passes_source_code_entry_and_cases(tmp_path: Path) -> None:
    import re

    brain_src = (Path(__file__).resolve().parent.parent / "core" / "brain.py").read_text(encoding="utf-8")
    assert "source_code=synth_source" in brain_src
    assert "entry_func=synth_entry" in brain_src
    assert "test_cases=synth_cases" in brain_src

    user_text = f"Please optimize this Python helper:\n```python\n{VERBOSE_SOURCE}\n```"
    m = re.search(r"```(?:python|py)\s*\n(.*?)```", user_text, re.DOTALL | re.IGNORECASE)
    assert m is not None
    opt = TokenOptimizer(state_path=tmp_path / "opt_live.json")
    res = opt.optimize(
        user_text,
        source_code=m.group(1),
        entry_func="compute_weighted_score",
        test_cases=[{"args": (3, 4)}, {"args": (10, 2)}],
    )
    synth = res["synthesis"]
    assert synth is not None
    assert synth["ok"] is True
    assert synth["chars_saved"] > 0
    assert synth["best_variant"]["input_varying"] is True
