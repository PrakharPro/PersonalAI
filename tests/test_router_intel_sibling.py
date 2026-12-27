"""Deterministic unit tests for core.synapses.router_intel_sibling and parent delegation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core import router_intel
from core.synapses import git_velocity_router_hook, router_intel_sibling as sibling


def test_classify_task_kind_all_categories_and_empty() -> None:
    assert sibling.classify_task_kind("") == "chat"
    assert sibling.classify_task_kind("   ") == "chat"
    assert sibling.classify_task_kind("Fix this pytest traceback error in app.py") == "debugging"
    assert sibling.classify_task_kind("Look at this screenshot diagram") == "vision"
    assert sibling.classify_task_kind("Deep dive research and compare architecture trade-offs") == "research"
    assert sibling.classify_task_kind("Implement a new TypeScript React component") == "coding"
    assert sibling.classify_task_kind("Brainstorm tagline ideas for a blog post") == "creative"
    assert sibling.classify_task_kind("Hey, how is your morning going?") == "chat"


def test_classify_task_kind_forwards_custom_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, str]] = []

    def _spy(workspace: Path | str, *, task_kind: str = "", **_kwargs: Any) -> dict[str, Any]:
        calls.append((Path(workspace), task_kind))
        return {"emitted": False}

    monkeypatch.setattr(git_velocity_router_hook, "emit_thrash_signal", _spy)
    kind = sibling.classify_task_kind("Refactor the API endpoint", repo_root=tmp_path)
    assert kind == "coding"
    assert calls == [(tmp_path, "coding")]


def test_estimate_cost_usd_pricing_and_clamping() -> None:
    # Free / local providers always return 0.0
    assert sibling.estimate_cost_usd("ollama", "phi4-mini", input_tokens=50_000, output_tokens=5_000) == 0.0
    assert sibling.estimate_cost_usd("local_fallback", "gpt-4.1", input_tokens=10_000, output_tokens=1_000) == 0.0
    assert sibling.estimate_cost_usd("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", input_tokens=100_000) == 0.0

    # Longest-prefix matching differentiates nano/lite from base models
    nano = sibling.estimate_cost_usd("openai", "gpt-4.1-nano", input_tokens=1_000_000)
    full = sibling.estimate_cost_usd("openai", "gpt-4.1", input_tokens=1_000_000)
    assert nano == 0.10
    assert full == 2.00

    flash_lite = sibling.estimate_cost_usd("gemini", "gemini-2.5-flash-lite", input_tokens=1_000_000)
    flash = sibling.estimate_cost_usd("gemini", "gemini-2.5-flash", input_tokens=1_000_000)
    assert flash_lite == 0.10
    assert flash == 0.15

    # Cached tokens clamped to input_tokens and negative tokens clamped to 0
    clamped = sibling.estimate_cost_usd("gemini", "gemini-4-helium", input_tokens=100_000, cached_tokens=200_000, output_tokens=-500)
    all_cached = sibling.estimate_cost_usd("gemini", "gemini-4-helium", input_tokens=100_000, cached_tokens=100_000, output_tokens=0)
    assert clamped == all_cached

    # Provider default and unknown provider fallback
    assert sibling.estimate_cost_usd("deepseek", "unlisted-model", input_tokens=1_000_000) == 0.27
    assert sibling.estimate_cost_usd("mystery_provider", "unlisted-model", input_tokens=1_000_000) == 0.50


def test_score_provider_candidates_cold_start_and_ranked() -> None:
    best_prov, best_score, best_meta, stats_used, reason = sibling.score_provider_candidates(
        [], "debugging", available_providers=["gemini", "deepseek"]
    )
    assert best_prov == "gemini"
    assert best_score == pytest.approx(0.72)
    assert best_meta["cold_start"] is True
    assert stats_used["deepseek"]["cold_start"] is True
    assert "Cold-start default for debugging (deep tier)." == reason

    rows = [
        {"provider": "gemini", "task_kind": "coding", "n": 4, "sr": 1.0, "avg_ms": 1200.0, "avg_ttft": 200.0, "avg_cost": 0.002},
        {"provider": "deepseek", "task_kind": "coding", "n": 2, "sr": 0.5, "avg_ms": 8000.0, "avg_ttft": 900.0, "avg_cost": 0.001},
        {"provider": "openai", "task_kind": "chat", "n": 3, "sr": 0.9, "avg_ms": 1000.0, "avg_ttft": 150.0, "avg_cost": 0.01},
    ]
    best_prov, _score, _meta, stats_used, reason = sibling.score_provider_candidates(
        rows, "coding", available_providers=["deepseek", "gemini", "openai"]
    )
    assert best_prov == "gemini"
    assert stats_used["openai"]["samples"] == 3  # overall fallback
    assert "100% success" in reason
    assert "1200ms avg latency" in reason


def test_apply_turn_filters_and_build_filtered_block() -> None:
    turns = [
        {"id": 1, "provider": "DeepSeek", "task_kind": "coding", "error_kind": "", "ok": True},
        {"id": 2, "provider": "deepseek", "task_kind": "debugging", "error_kind": "timeout", "ok": False},
        {"id": 3, "provider": "gemini", "task_kind": "coding", "error_kind": "empty_content", "ok": False},
        {"id": 4, "provider": "deepseek", "task_kind": "coding", "error_kind": "timeout", "ok": False},
    ]
    filtered = sibling.apply_turn_filters(turns, provider="deepseek", since_id=1)
    assert [t["id"] for t in filtered] == [2, 4]

    block = sibling.build_filtered_block(turns, task_kind="coding", recent_limit=10)
    assert block["match_count"] == 3
    assert block["ok_count"] == 1
    assert block["failed_count"] == 2
    assert block["error_kind_histogram"] == {"empty_content": 1, "timeout": 1}

    ok_only = sibling.build_filtered_block(turns, ok_only=True)
    assert ok_only["match_count"] == 1
    assert ok_only["error_kind_histogram"] == {}


def test_parent_router_intel_delegates_to_sibling() -> None:
    assert router_intel.MODEL_PRICING_PER_1M is sibling.MODEL_PRICING_PER_1M
    assert router_intel._PROVIDER_DEFAULT_PRICING is sibling.PROVIDER_DEFAULT_PRICING
    assert router_intel._opt_filter_text is sibling.opt_filter_text
    assert router_intel._opt_filter_int is sibling.opt_filter_int
    assert router_intel._opt_filter_bool is sibling.opt_filter_bool
    assert router_intel._apply_turn_filters is sibling.apply_turn_filters
    assert router_intel._build_filtered_block is sibling.build_filtered_block

    prompt = "Fix this pytest traceback in core/router_intel.py"
    assert router_intel.classify_task_kind(prompt) == sibling.classify_task_kind(
        prompt, repo_root=router_intel.PROJECT_ROOT
    )
    assert router_intel.estimate_cost_usd(
        "deepseek", "deepseek-flash", input_tokens=50_000, cached_tokens=20_000, output_tokens=5_000
    ) == sibling.estimate_cost_usd(
        "deepseek", "deepseek-flash", input_tokens=50_000, cached_tokens=20_000, output_tokens=5_000
    )

    eng = router_intel.RoutingTelemetryEngine(":memory:")
    try:
        eng.record_turn("deepseek", "deepseek-flash", task_kind="coding", total_ms=900, input_tokens=1000, ok=True)
        rec = eng.recommend_route("Implement a helper function", available_providers=["deepseek", "gemini"])
        assert rec["task_kind"] == "coding"
        assert rec["recommended_provider"] == "deepseek"
        assert rec["recommended_tier"] == "agent"
    finally:
        eng.close()
