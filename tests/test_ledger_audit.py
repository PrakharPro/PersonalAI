"""GLASS LEDGER — Phase 3 tests: pure detector, canary matrix, handler back-compat.

Rulings bound: bb_2c1cb7fe (R1..R7), findings/canaries per bb_6e3213a4.
No test in this file reads the wall clock: every created_at is a frozen constant.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from core.ledger_audit import (
    audit_ledger,
    card_cost_usd,
    resolve_card,
)
from core.router_intel import estimate_cost_usd, register_telemetry_tools
from core.tools.registry import ToolContext, ToolRegistry

REPO_ROOT = Path(__file__).resolve().parent.parent
FATAL = "fatal"
WARNING = "warning"
T0 = 1_797_780_000.0  # frozen clock anchor; never derived from the wall clock


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _make_turn(
    tid: int,
    provider: str,
    model: str,
    task_kind: str,
    *,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    ok: bool = True,
    error_kind: str = "",
    created_at: float | None = None,
) -> dict[str, Any]:
    cost = estimate_cost_usd(
        provider,
        model,
        input_tokens=max(0, input_tokens),
        cached_tokens=max(0, cached_tokens),
        output_tokens=max(0, output_tokens),
    )
    return {
        "id": tid,
        "provider": provider,
        "model": model,
        "task_kind": task_kind,
        "ttft_ms": 100.0 + tid,
        "total_ms": 1000.0 + tid,
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "est_cost_usd": cost,
        "ok": ok,
        "error_kind": error_kind,
        "created_at": T0 + tid * 60.0 if created_at is None else created_at,
    }


def _clean_turns() -> list[dict[str, Any]]:
    """6-turn census. Groups for I7: (gemini-lite,chat)={1,2}, (chat card,chat)={3,5}."""
    return [
        _make_turn(1, "gemini", "gemini-2.5-flash-lite", "chat", input_tokens=12000, cached_tokens=3000, output_tokens=900),
        _make_turn(2, "gemini", "gemini-2.5-flash-lite", "chat", input_tokens=20000, cached_tokens=8000, output_tokens=1500),
        _make_turn(3, "deepseek", "deepseek-chat", "chat", input_tokens=50000, cached_tokens=20000, output_tokens=4000),
        _make_turn(4, "deepseek", "deepseek-chat", "coding", input_tokens=8000, cached_tokens=0, output_tokens=1500),
        _make_turn(5, "deepseek", "deepseek-flash", "chat", input_tokens=69552, cached_tokens=54144, output_tokens=9566),
        _make_turn(
            6,
            "deepseek",
            "deepseek-reasoner",
            "debugging",
            input_tokens=4000,
            cached_tokens=1000,
            output_tokens=2000,
            ok=False,
            error_kind="empty_content",
        ),
    ]


def _build_analytics(turns: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the analytics dict exactly as RoutingTelemetryEngine.get_analytics emits it."""
    total_turns = len(turns)
    total_in = sum(t["input_tokens"] for t in turns)
    total_cached = sum(t["cached_tokens"] for t in turns)
    total_out = sum(t["output_tokens"] for t in turns)
    total_cost = round(sum(t["est_cost_usd"] for t in turns), 6)
    cache_rate = round(total_cached / total_in, 4) if total_in > 0 else 0.0
    success_rate = round(sum(1 for t in turns if t["ok"]) / total_turns, 4) if total_turns > 0 else 1.0

    by_provider: dict[str, dict[str, Any]] = {}
    by_kind: dict[str, dict[str, Any]] = {}
    for t in turns:
        p = by_provider.setdefault(
            t["provider"],
            {"turns": 0, "cost": 0.0, "in": 0, "cached": 0, "out": 0, "ttft": 0.0, "total": 0.0, "ok": 0},
        )
        p["turns"] += 1
        p["cost"] += t["est_cost_usd"]
        p["in"] += t["input_tokens"]
        p["cached"] += t["cached_tokens"]
        p["out"] += t["output_tokens"]
        p["ttft"] += t["ttft_ms"]
        p["total"] += t["total_ms"]
        p["ok"] += 1 if t["ok"] else 0

        k = by_kind.setdefault(t["task_kind"], {"turns": 0, "cost": 0.0, "total": 0.0, "ok": 0})
        k["turns"] += 1
        k["cost"] += t["est_cost_usd"]
        k["total"] += t["total_ms"]
        k["ok"] += 1 if t["ok"] else 0

    recent = sorted(turns, key=lambda t: (t["created_at"], t["id"]), reverse=True)
    return {
        "hours": 168.0,
        "total_turns": total_turns,
        "total_cost_usd": total_cost,
        "total_input_tokens": total_in,
        "total_cached_tokens": total_cached,
        "total_output_tokens": total_out,
        "cache_hit_rate": cache_rate,
        "avg_ttft_ms": round(sum(t["ttft_ms"] for t in turns) / total_turns, 1) if total_turns else 0.0,
        "avg_total_ms": round(sum(t["total_ms"] for t in turns) / total_turns, 1) if total_turns else 0.0,
        "success_rate": success_rate,
        "by_provider": [
            {
                "provider": name,
                "turns": s["turns"],
                "cost_usd": round(s["cost"], 6),
                "input_tokens": s["in"],
                "cached_tokens": s["cached"],
                "output_tokens": s["out"],
                "avg_ttft_ms": round(s["ttft"] / s["turns"], 1),
                "avg_total_ms": round(s["total"] / s["turns"], 1),
                "success_rate": round(s["ok"] / s["turns"], 4),
            }
            for name, s in sorted(by_provider.items())
        ],
        "by_task_kind": [
            {
                "task_kind": kind,
                "turns": s["turns"],
                "cost_usd": round(s["cost"], 6),
                "avg_total_ms": round(s["total"] / s["turns"], 1),
                "success_rate": round(s["ok"] / s["turns"], 4),
            }
            for kind, s in sorted(by_kind.items())
        ],
        "recent_turns": [dict(t) for t in recent],
    }


def _payload(
    turns: list[dict[str, Any]] | None = None,
    *,
    aggregates_from: list[dict[str, Any]] | None = None,
    analytics_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Full tool payload. `aggregates_from` pins the aggregate block to the clean census."""
    rows = _clean_turns() if turns is None else turns
    agg_source = _clean_turns() if aggregates_from is None else aggregates_from
    analytics = _build_analytics(agg_source)
    analytics["recent_turns"] = [dict(t) for t in sorted(rows, key=lambda t: (t["created_at"], t["id"]), reverse=True)]
    if analytics_overrides:
        analytics.update(analytics_overrides)
    return {"ok": True, "analytics": analytics}


def _finding_set(result: dict[str, Any]) -> set[tuple[str, str]]:
    return {(f["code"], f["severity"]) for f in result["findings"]}


def _mutated(mutator) -> dict[str, Any]:
    turns = _clean_turns()
    mutator(turns)
    return _payload(turns, aggregates_from=_clean_turns())


# ---------------------------------------------------------------------------
# Pure detector: clean payload
# ---------------------------------------------------------------------------


def test_clean_payload_produces_zero_findings():
    result = audit_ledger(_payload())
    assert result["findings"] == []
    assert result["ok"] is True
    assert result["verdict"] == "clean"
    assert result["coverage"]["complete"] is True
    assert result["coverage"]["ids_present"] == 6
    assert result["coverage"]["ids_expected_from_aggregates"] == 6
    assert all(result["invariants"][k] is True for k in ("I1", "I2", "I3", "I4", "I5", "I6", "I7"))
    assert result["suppressed_invariants"] == []
    assert result["residual"]["verdict"] == "within_tolerance"
    assert result["residual"]["comparable"] is True


def test_detector_is_pure_and_accepts_bare_analytics():
    full = _payload()
    before = copy.deepcopy(full)
    first = audit_ledger(full)
    second = audit_ledger(full)
    assert full == before, "audit_ledger must not mutate its input"
    assert first == second
    bare = audit_ledger(full["analytics"])
    assert first == bare


def test_detector_surfaces_failure_row_and_error_kind():
    """The reachability goal: the single failure row is visible as a turn, not buried."""
    turns = _clean_turns()
    analytics = _build_analytics(turns)
    failures = [t for t in analytics["recent_turns"] if not t["ok"]]
    assert len(failures) == 1
    assert failures[0]["error_kind"] == "empty_content"
    assert failures[0]["id"] == 6


# ---------------------------------------------------------------------------
# Rate card (R3)
# ---------------------------------------------------------------------------


def test_rate_card_is_imported_not_retyped():
    from core.router_intel import MODEL_PRICING_PER_1M, _PROVIDER_DEFAULT_PRICING

    assert MODEL_PRICING_PER_1M["deepseek-flash"] == (0.27, 0.07, 1.10)
    assert _PROVIDER_DEFAULT_PRICING["deepseek"] == (0.27, 0.07, 1.10)
    rates, source = resolve_card("deepseek", "deepseek-flash")
    assert raw_rates(rates) == (0.27, 0.07, 1.10)
    assert source == "model_card"


def raw_rates(rates: tuple[float, float, float] | None) -> tuple[float, float, float] | None:
    return None if rates is None else tuple(float(x) for x in rates)


def test_card_cost_matches_engine_formula_on_sampled_turns():
    # id105-style split from bb_3c823a62: 15408 miss / 54144 cached / 9566 out -> 0.018473
    assert card_cost_usd((0.27, 0.07, 1.10), 69552, 54144, 9566) == 0.018473
    assert estimate_cost_usd("deepseek", "deepseek-flash", input_tokens=69552, cached_tokens=54144, output_tokens=9566) == 0.018473
    # cached is clamped to input, as the engine does
    assert card_cost_usd((0.27, 0.07, 1.10), 100, 500, 0) == estimate_cost_usd(
        "deepseek", "deepseek-chat", input_tokens=100, cached_tokens=500, output_tokens=0
    )


# ---------------------------------------------------------------------------
# Canary matrix C1..C9 (bb_6e3213a4), asserted as SET EQUALITY on (code, severity)
# ---------------------------------------------------------------------------


def test_canary_c1_zero_cost_turn():
    def mutate(turns):
        turns[2]["est_cost_usd"] = 0.0  # deepseek-chat, chat, card cost 0.0139

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("rate_card_mismatch", FATAL), ("cost_residual", FATAL)}
    assert result["ok"] is False
    assert result["invariants"]["I6"] is False
    assert result["invariants"]["I2"] is False


def test_canary_c2_negative_tokens():
    def mutate(turns):
        turns[2]["cached_tokens"] = -1

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("negative_value", FATAL), ("token_sum_mismatch", FATAL)}
    assert result["invariants"]["I3"] is False
    assert result["invariants"]["I2"] is True  # est unchanged, turn stays in the cost sum


def test_canary_c3_ok_true_with_error_kind():
    def mutate(turns):
        turns[0]["ok"] = True
        turns[0]["error_kind"] = "empty_content"

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("error_kind_contradiction", FATAL)}


def test_canary_c4_unknown_model_label():
    def mutate(turns):
        turns[0]["model"] = "gemini-ultra-nova"

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("unknown_model_label", FATAL)}
    assert result["invariants"]["I6"] is False
    rates, source = resolve_card("gemini", "gemini-ultra-nova")
    assert rates is not None and source == "provider_default"  # engine fallback exists, label does not


def test_canary_c5_clock_skew():
    def mutate(turns):
        turns[0]["created_at"], turns[1]["created_at"] = turns[1]["created_at"], turns[0]["created_at"]

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("clock_skew", WARNING)}
    assert result["ok"] is True  # warning only; coverage is complete
    assert result["verdict"] == "warnings"


def test_canary_c6_duplicate_id():
    def mutate(turns):
        turns[5]["id"] = 5

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("duplicate_id", FATAL), ("partial_coverage", WARNING)}
    assert result["coverage"]["complete"] is False
    assert result["coverage"]["ids_present"] == 5


def test_canary_c7_ok_false_with_empty_error_kind():
    def mutate(turns):
        turns[0]["ok"] = False
        turns[0]["error_kind"] = ""

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("error_kind_contradiction", FATAL), ("success_int_mismatch", FATAL)}
    assert result["invariants"]["I5"] is False


def test_canary_c8_nonfinite_cost():
    def mutate(turns):
        turns[0]["est_cost_usd"] = float("nan")

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("nonfinite_value", FATAL)}
    assert set(result["suppressed_invariants"]) == {"I2", "I3", "I4"}
    assert result["invariants"]["I2"] is False  # suppressed is never reported as True
    assert result["totals"]["turns_summed"] == 5


def test_canary_c8b_nonfinite_infinite_cost_also_caught():
    def mutate(turns):
        turns[0]["est_cost_usd"] = float("inf")

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("nonfinite_value", FATAL)}


def test_canary_c9_residual_drift():
    def mutate(turns):
        turns[2]["est_cost_usd"] = round(turns[2]["est_cost_usd"] + 1e-6, 6)
        turns[4]["est_cost_usd"] = round(turns[4]["est_cost_usd"] - 1e-6, 6)

    result = audit_ledger(_mutated(mutate))
    assert _finding_set(result) == {("residual_drift", FATAL)}
    assert result["invariants"]["I7"] is False
    assert result["invariants"]["I6"] is True  # each turn is inside the 2e-6 card tolerance
    assert result["invariants"]["I2"] is True  # the total did not move
    assert result["residual"]["max_group_spread_usd"] > 1e-6


def test_canary_c10_cache_rate_mismatch():
    result = audit_ledger(_payload(analytics_overrides={"cache_hit_rate": 0.900}))
    assert _finding_set(result) == {("cache_rate_mismatch", FATAL)}


def test_canary_c11_count_mismatch():
    result = audit_ledger(_payload(analytics_overrides={"total_turns": 7}))
    assert _finding_set(result) == {("count_mismatch", FATAL), ("partial_coverage", WARNING)}


# ---------------------------------------------------------------------------
# Controls that must NOT fire
# ---------------------------------------------------------------------------


def test_control_x1_deepseek_flash_label_is_not_flagged():
    """`deepseek-flash` bills on the chat card (0.27/0.07/1.10) — label, not a new tier."""
    turns = _clean_turns()
    assert any(t["model"] == "deepseek-flash" for t in turns)
    result = audit_ledger(_payload(turns))
    assert _finding_set(result) == set()
    assert result["ok"] is True
    flash_turn = next(t for t in turns if t["model"] == "deepseek-flash")
    assert flash_turn["est_cost_usd"] == 0.018473


def _census_109() -> list[dict[str, Any]]:
    models = [
        ("gemini", "gemini-flash-lite-latest", "chat"),
        ("gemini", "gemini-4-neon", "research"),
        ("deepseek", "deepseek-chat", "chat"),
        ("deepseek", "deepseek-flash", "chat"),
        ("deepseek", "deepseek-reasoner", "debugging"),
        ("gemini", "gemini-4-helium", "coding"),
    ]
    turns = []
    for i in range(1, 110):
        prov, model, kind = models[i % len(models)]
        turns.append(
            _make_turn(
                i,
                prov,
                model,
                kind,
                input_tokens=4000 + (i * 37) % 20000,
                cached_tokens=(i * 11) % 3000,
                output_tokens=300 + (i * 13) % 3000,
                ok=(i != 57),
                error_kind="" if i != 57 else "empty_content",
            )
        )
    return turns


def test_control_x2_thirty_of_109_is_a_sample_not_a_census():
    census = _census_109()
    sample = sorted(census, key=lambda t: (t["created_at"], t["id"]), reverse=True)[:30]
    payload = _payload(sample, aggregates_from=census)
    result = audit_ledger(payload)

    assert _finding_set(result) == {("partial_coverage", WARNING)}
    # invariant suppression, not fake passes
    assert result["coverage"]["complete"] is False
    assert result["coverage"]["ids_present"] == 30
    assert result["coverage"]["ids_expected_from_aggregates"] == 109
    assert set(result["suppressed_invariants"]) == {"I2", "I3", "I4", "I5"}
    for key in ("I2", "I3", "I4", "I5"):
        assert result["invariants"][key] is False
    # I6/I7 still run on the 30 present turns — and produce nothing spurious
    assert result["invariants"]["I6"] is True
    assert result["invariants"]["I7"] is True
    assert result["totals"]["turns_eligible_for_card"] == 30
    assert result["residual"]["verdict"] == "unverifiable_partial_coverage"
    assert result["ok"] is False
    assert result["verdict"] == "partial"


def test_control_x2_full_census_reconciles_clean():
    census = _census_109()
    result = audit_ledger(_payload(census, aggregates_from=census))
    assert result["findings"] == []
    assert result["invariants"]["I5"] is True
    assert result["coverage"]["complete"] is True
    assert result["ok"] is True


def test_control_x3_residual_never_assumed_benign():
    """R7: residual is a number plus a verdict; an out-of-tolerance residual is fatal."""
    turns = _clean_turns()
    turns[3]["est_cost_usd"] = round(turns[3]["est_cost_usd"] + 0.0005, 6)  # coding singleton: I7 cannot see it
    result = audit_ledger(_payload(turns, aggregates_from=_clean_turns()))
    assert _finding_set(result) == {("rate_card_mismatch", FATAL), ("cost_residual", FATAL)}
    assert result["residual"]["verdict"] == "exceeds_tolerance"
    assert result["residual"]["comparable"] is True
    assert abs(result["residual"]["usd"]) > result["residual"]["tolerance"]


# ---------------------------------------------------------------------------
# Source hygiene: purity is testable
# ---------------------------------------------------------------------------


def test_module_source_has_no_db_network_or_clock_imports():
    src = (REPO_ROOT / "core" / "ledger_audit.py").read_text(encoding="utf-8")
    banned = (
        "import " + "sqlite3",
        "from " + "sqlite3",
        "import " + "requests",
        "from " + "requests",
        "import " + "httpx",
        "from " + "httpx",
        "import " + "time",
        "from " + "time import",
        "import " + "datetime",
        "from " + "datetime",
        "time" + ".time",
        "datetime" + ".now",
    )
    for needle in banned:
        assert needle not in src, f"ledger_audit.py must not contain {needle!r}"


def test_test_file_has_no_wall_clock_dependency():
    src = Path(__file__).resolve().read_text(encoding="utf-8")
    # needles are assembled so this literal list does not match itself
    needles = ("time" + ".time", "datetime" + ".now", "datetime" + ".utcnow", "date" + ".today", "import " + "time")
    for needle in needles:
        assert needle not in src, f"test_ledger_audit.py must not use {needle!r}"


# ---------------------------------------------------------------------------
# Handler: six optional params, byte-identical when all six are omitted
# ---------------------------------------------------------------------------


class _StubEngine:
    """Deterministic stand-in for RoutingTelemetryEngine (no DB, no clock)."""

    def __init__(self, analytics: dict[str, Any]) -> None:
        self.analytics = analytics
        self.calls: list[dict[str, Any]] = []
        self.route_calls: list[str] = []

    def get_analytics(self, *, hours: float = 168.0, recent_limit: int | None = None) -> dict[str, Any]:
        self.calls.append({"hours": hours, "recent_limit": recent_limit})
        return copy.deepcopy(self.analytics)

    def recommend_route(self, query: str) -> dict[str, Any]:
        self.route_calls.append(query)
        return {
            "task_kind": "coding",
            "recommended_provider": "deepseek",
            "recommended_tier": "chat",
            "reason": "stub",
            "stats_used": {},
        }


async def _invoke(register_fn, engine, args: dict[str, Any]) -> Any:
    registry = ToolRegistry()
    register_fn(registry, engine=engine)
    spec = registry.get("routing_analytics")
    assert spec is not None
    return await spec.handler(args, ToolContext())


def _load_pre_change_router_intel(tmp_path: Path):
    """Materialise HEAD:core/router_intel.py (the file is unmodified in git) and import it."""
    proc = subprocess.run(
        ["git", "show", "HEAD:core/router_intel.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    snapshot = tmp_path / "router_intel_head_snapshot.py"
    snapshot.write_text(proc.stdout, encoding="utf-8")
    name = "router_intel_head_snapshot"
    spec = importlib.util.spec_from_file_location(name, snapshot)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_handler_no_filters_is_byte_identical_to_pre_change_behaviour(tmp_path):
    head = _load_pre_change_router_intel(tmp_path)
    assert not hasattr(head, "_build_filtered_block"), "HEAD must be the pre-change module"

    analytics = _build_analytics(_clean_turns())
    for args in ({"hours": 24}, {"hours": 24, "recommend_for": "fix the crash bug"}):
        engine_new = _StubEngine(analytics)
        engine_head = _StubEngine(analytics)
        new_res = asyncio.run(_invoke(register_telemetry_tools, engine_new, args))
        head_res = asyncio.run(_invoke(head.register_telemetry_tools, engine_head, args))

        # (1) git-stash comparison: identical output string, byte for byte
        assert new_res.output == head_res.output
        assert new_res.ok is True and head_res.ok is True
        # (2) the engine was called exactly as before (hours only, no recent_limit kwarg)
        assert engine_new.calls == engine_head.calls == [{"hours": 24.0, "recent_limit": None}]
        # (3) frozen snapshot: the payload has no `filtered` key at all
        decoded = json.loads(new_res.output)
        assert "filtered" not in decoded
        expected: dict[str, Any] = {"ok": True, "analytics": analytics}
        if "recommend_for" in args:
            expected["recommendation"] = {
                "task_kind": "coding",
                "recommended_provider": "deepseek",
                "recommended_tier": "chat",
                "reason": "stub",
                "stats_used": {},
            }
        assert decoded == expected
        assert new_res.output == json.dumps(expected, ensure_ascii=False)


def test_handler_schema_exposes_six_optional_params():
    registry = ToolRegistry()
    register_telemetry_tools(registry, engine=_StubEngine(_build_analytics(_clean_turns())))
    spec = registry.get("routing_analytics")
    assert spec is not None
    props = spec.parameters["properties"]
    for name in ("provider", "task_kind", "error_kind", "ok_only", "since_id", "recent_limit"):
        assert name in props, f"missing optional param {name}"
    assert props["since_id"]["type"] == "integer"
    assert props["ok_only"]["type"] == "boolean"
    assert props["recent_limit"]["type"] == "integer"
    assert props["provider"]["type"] == "string"
    assert spec.worker_allowed is True


def test_handler_filtered_block_reaches_the_failure_row():
    analytics = _build_analytics(_clean_turns())
    engine = _StubEngine(analytics)
    res = asyncio.run(_invoke(register_telemetry_tools, engine, {"error_kind": "empty_content"}))
    decoded = json.loads(res.output)
    assert "filtered" in decoded
    block = decoded["filtered"]
    assert block["match_count"] == 1
    assert block["failed_count"] == 1
    assert block["ok_count"] == 0
    assert block["error_kind_histogram"] == {"empty_content": 1}
    assert [t["id"] for t in block["turns"]] == [6]
    assert block["filters"] == {
        "provider": None,
        "task_kind": None,
        "error_kind": "empty_content",
        "ok_only": False,
        "since_id": None,
        "recent_limit": None,
    }


def test_handler_filters_provider_task_kind_ok_only_since_id():
    analytics = _build_analytics(_clean_turns())

    res = asyncio.run(_invoke(register_telemetry_tools, _StubEngine(analytics), {"provider": "  DeepSeek "}))
    block = json.loads(res.output)["filtered"]
    assert block["match_count"] == 4
    assert {t["provider"] for t in block["turns"]} == {"deepseek"}
    assert block["filters"]["provider"] == "deepseek"
    assert block["error_kind_histogram"] == {"empty_content": 1}

    res = asyncio.run(_invoke(register_telemetry_tools, _StubEngine(analytics), {"task_kind": "coding"}))
    assert json.loads(res.output)["filtered"]["match_count"] == 1

    res = asyncio.run(_invoke(register_telemetry_tools, _StubEngine(analytics), {"ok_only": True}))
    block = json.loads(res.output)["filtered"]
    assert block["match_count"] == 5
    assert block["error_kind_histogram"] == {}  # "" sentinel is never a histogram key
    assert block["failed_count"] == 0

    res = asyncio.run(_invoke(register_telemetry_tools, _StubEngine(analytics), {"since_id": 4}))
    block = json.loads(res.output)["filtered"]
    assert sorted(t["id"] for t in block["turns"]) == [5, 6]  # strictly greater than since_id

    res = asyncio.run(
        _invoke(register_telemetry_tools, _StubEngine(analytics), {"provider": "deepseek", "ok_only": True, "since_id": 2})
    )
    block = json.loads(res.output)["filtered"]
    assert sorted(t["id"] for t in block["turns"]) == [3, 4, 5]


def test_handler_recent_limit_is_forwarded_and_flags_filtered_block():
    analytics = _build_analytics(_clean_turns())
    engine = _StubEngine(analytics)
    res = asyncio.run(_invoke(register_telemetry_tools, engine, {"hours": 12, "recent_limit": 2}))
    assert engine.calls == [{"hours": 12.0, "recent_limit": 2}]
    block = json.loads(res.output)["filtered"]
    assert block["filters"]["recent_limit"] == 2
    assert block["match_count"] == 6  # stub returns the full sample; no predicate narrowed it
    # analytics itself is untouched by the filter layer
    assert len(json.loads(res.output)["analytics"]["recent_turns"]) == 6


def test_handler_all_six_omitted_still_reaches_engine_without_recent_limit():
    analytics = _build_analytics(_clean_turns())
    engine = _StubEngine(analytics)
    res = asyncio.run(_invoke(register_telemetry_tools, engine, {}))
    assert engine.calls == [{"hours": 168.0, "recent_limit": None}]
    assert "filtered" not in json.loads(res.output)
