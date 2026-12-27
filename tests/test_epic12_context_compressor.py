"""Unit tests for Lossless 35% Context MDL Compressor (Epic 12.1c / Darwin L6)."""

from __future__ import annotations

from pathlib import Path

from core.cognition.context_mdl_compressor import (
    compress_context_lossless,
    compress_context_with_metrics,
    extract_critical_invariants,
    verify_lossless_invariants,
)
from core.rsi.athena.darwin_l6_alpha_evolve import run_darwin_l6_alpha_evolve
from core.token_optimizer import TokenOptimizer

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_darwin_l6_context_mdl_35pct_compressor_passes() -> None:
    report = run_darwin_l6_alpha_evolve(PROJECT_ROOT)
    by_id = {c["id"]: c for c in report["challenges"]}
    assert by_id["l6_context_mdl_35pct_compressor"]["passed"] is True, by_id[
        "l6_context_mdl_35pct_compressor"
    ]


def test_repetitive_status_log_achieves_35pct_and_keeps_invariants() -> None:
    sample = "\n".join(
        ["Status check: everything is running smoothly and normally as expected today." for _ in range(18)]
        + [
            "CRITICAL: do NOT modify core/brain.py line 421 because budget is 550.",
            "Verified symbol calc_alpha in core/cognition/alpha.py passed 19 tests.",
        ]
    )
    metrics = compress_context_with_metrics(sample)
    out = metrics["compressed"]
    assert metrics["reduction_ratio"] >= 0.35
    assert metrics["lossless"] is True
    assert metrics["duplicates_folded"] >= 17
    for tok in ("core/brain.py", "421", "550", "do NOT", "calc_alpha", "core/cognition/alpha.py", "19"):
        assert tok in out


def test_non_consecutive_near_duplicates_and_filler_trimming() -> None:
    lines = [
        "Please note that everything is running smoothly and normally as expected today.",
        "Heartbeat service healthy and waiting for next background event to arrive.",
        "Important rule: NEVER touch C:\\repo\\core\\vault.py or https://example.com/api/v2.",
        "Heartbeat service healthy and waiting for next background event to arrive.",
        "Please note that everything is running smoothly and normally as expected today.",
        "Heartbeat service healthy and waiting for next background event to arrive.",
        "You must not exceed 99.5% latency SLA in ContextCompressor.compress_batch().",
        "Please note that everything is running smoothly and normally as expected today.",
        "We cannot drop error_handler checks without approval.",
    ]
    sample = "\n".join(lines)
    metrics = compress_context_with_metrics(sample, target_ratio=0.35)
    out = metrics["compressed"]
    assert metrics["lossless"] is True
    assert metrics["reduction_ratio"] >= 0.35
    for tok in (
        "NEVER",
        r"C:\repo\core\vault.py",
        "https://example.com/api/v2",
        "must not",
        "99.5%",
        "ContextCompressor",
        "compress_batch",
        "cannot",
        "error_handler",
        "without",
    ):
        assert tok in out, f"Missing critical token: {tok!r}\nOutput:\n{out}"


def test_fenced_code_blocks_preserved_verbatim() -> None:
    code_block = "```python\ndef helper_fn(x: int) -> int:\n    # keep spacing exactly\n    return x * 2 + 1\n```"
    prose = "\n".join(["Routine telemetry check completed without issues." for _ in range(10)])
    sample = f"{prose}\n\n{code_block}\n\n{prose}"
    out = compress_context_lossless(sample)
    assert code_block in out
    assert verify_lossless_invariants(sample, out)["lossless"] is True


def test_dense_short_and_empty_inputs_are_safe_and_lossless() -> None:
    assert compress_context_lossless("") == ""
    assert compress_context_lossless("   \n\t  ") == ""

    dense = "Fix core/router.py line 88: do NOT bypass auth_guard (timeout=3.5s)."
    metrics = compress_context_with_metrics(dense)
    assert metrics["lossless"] is True
    inv = extract_critical_invariants(dense)
    assert "core/router.py" in inv["paths"]
    assert "auth_guard" in inv["symbols"]
    assert "88" in inv["numbers"]
    assert "3.5" in inv["numbers"]
    assert "do NOT" in inv["negations"]


def test_token_optimizer_compress_context_cache_and_bypass(tmp_path: Path) -> None:
    opt = TokenOptimizer(state_path=tmp_path / "opt.json")
    sample = "\n".join(
        ["Status check: everything is running smoothly and normally as expected today." for _ in range(12)]
        + ["CRITICAL: do NOT edit core/brain.py line 421."]
    )
    out1, m1 = opt.compress_context(sample)
    assert m1["lossless"] is True
    assert m1["reduction_ratio"] >= 0.35
    assert "core/brain.py" in out1

    hits_before = opt.get_stats()["cache"]["hits"]
    out2, m2 = opt.compress_context(sample)
    hits_after = opt.get_stats()["cache"]["hits"]
    assert out2 == out1
    assert m2["chars_saved"] == m1["chars_saved"]
    assert hits_after == hits_before + 1

    opt.configure(tool_output_compression=False)
    out_off, m_off = opt.compress_context(sample)
    assert out_off == sample
    assert m_off.get("bypassed") is True

    opt.configure(tool_output_compression=True, enabled=False)
    out_dis, m_dis = opt.compress_context(sample)
    assert out_dis == sample
    assert m_dis.get("bypassed") is True


def test_context_mdl_compressor_under_360_loc() -> None:
    target = PROJECT_ROOT / "core" / "cognition" / "context_mdl_compressor.py"
    loc = len(target.read_text(encoding="utf-8").splitlines())
    assert loc <= 360, f"context_mdl_compressor.py exceeds 360 LOC ({loc})"
