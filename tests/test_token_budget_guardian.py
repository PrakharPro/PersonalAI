from __future__ import annotations

from datetime import datetime, timedelta, timezone
import inspect
import io
import json
from pathlib import Path
import time
from typing import Any

import pytest

from core.bus import EventBus
from core.shade_conclave import Conclave, OversightState, ShadeConclaveManager
from core.shades import (
    BudgetExceededError,
    DEFAULT_DAILY_SOFT_CAP_TOKENS,
    HeavenlyPrinciples,
    Shade,
    ShadeBudgetMonitor,
)
from core.token_budget import (
    ThrottleLevel,
    TokenBudget,
    TokenBudgetGuardian,
    TokenBudgetManager,
    policy_for_level,
    run_cli,
)


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance_days(self, days: int) -> None:
        self.now = self.now + timedelta(days=days)


def test_per_shade_cap_enforcement_rejection_and_aliases(tmp_path: Path) -> None:
    mgr = TokenBudgetManager(
        default_daily_cap=100_000,
        per_shade_caps={"logos": 50_000},
        state_path=tmp_path / "budget.json",
    )

    # Alias resolves logos -> reason
    ok_dec = mgr.check_budget("logos", 20_000)
    assert ok_dec.allowed is True
    assert ok_dec.shade_id == "reason"
    assert ok_dec.remaining_tokens == 50_000
    assert ok_dec.throttle_level == ThrottleLevel.NONE

    mgr.record_burn("reason", 35_000)

    # Request exceeding remaining 15_000 is rejected
    rej = mgr.check_budget("logos", 20_000)
    assert rej.allowed is False
    assert rej.remaining_tokens == 15_000
    assert "exceeded" in rej.reason.lower()
    assert rej.essential_override is False

    # Request within remaining budget is allowed
    ok_small = mgr.check_budget("reason", 10_000)
    assert ok_small.allowed is True

    # Essential override bypasses rejection
    ess = mgr.check_budget("reason", 20_000, essential=True)
    assert ess.allowed is True
    assert ess.essential_override is True

    # Grant allowance increases effective cap and unblocks request
    mgr.grant_allowance("reason", 15_000)
    after_grant = mgr.check_budget("reason", 20_000)
    assert after_grant.allowed is True
    assert after_grant.effective_cap == 65_000

    # Other shades retain default cap independently
    ronova_dec = mgr.check_budget("ronova", 80_000)
    assert ronova_dec.allowed is True
    assert ronova_dec.shade_id == "death"
    assert ronova_dec.effective_cap == 100_000


def test_daily_rollover_and_persistence(tmp_path: Path) -> None:
    clock = _MutableClock(datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc))
    state_path = tmp_path / "budget_rollover.json"
    mgr = TokenBudgetManager(
        default_daily_cap=100_000,
        rollover_ratio=0.5,
        max_rollover_ratio=0.25,
        state_path=state_path,
        clock=clock,
    )

    mgr.record_burn("istaroth", 20_000)  # unused 80_000 -> 50% = 40_000 capped at 25% = 25_000
    mgr.record_burn("asmoday", 120_000)  # overspent -> rollover 0

    # Reload from disk on same day preserves usage
    reloaded = TokenBudgetManager(
        default_daily_cap=100_000,
        rollover_ratio=0.5,
        max_rollover_ratio=0.25,
        state_path=state_path,
        clock=clock,
    )
    assert reloaded.get_shade_status("time")["tokens_used"] == 20_000
    assert reloaded.get_shade_status("space")["tokens_used"] == 120_000

    # Advance to next UTC day triggers lazy rollover
    clock.advance_days(1)
    t_status = reloaded.get_shade_status("time")
    s_status = reloaded.get_shade_status("space")
    assert t_status["tokens_used"] == 0
    assert t_status["rollover_tokens"] == 25_000
    assert t_status["effective_cap"] == 125_000
    assert s_status["tokens_used"] == 0
    assert s_status["rollover_tokens"] == 0
    assert s_status["effective_cap"] == 100_000
    assert s_status["breach_count_today"] == 0


def test_ewma_burn_forecast_precision_on_synthetic_traces() -> None:
    horizon = 3
    traces: list[tuple[str, int, list[int]]] = [
        ("steady_breach", 100_000, [15_000] * 10),
        ("linear_ramp_breach", 120_000, [6_000 + 3_500 * i for i in range(10)]),
        ("noisy_steady_breach", 100_000, [14_000, 17_000, 13_000, 18_000, 15_000, 16_000, 14_000, 17_000]),
        ("step_up_runaway", 100_000, [5_000, 5_000, 5_000, 22_000, 24_000, 25_000, 26_000]),
        ("spiky_non_breach", 200_000, [4_000, 4_000, 38_000, 4_000, 4_000, 4_000, 4_000, 4_000, 4_000, 4_000]),
        ("low_safe_trace", 300_000, [3_000, 3_200, 2_900, 3_100, 3_000, 2_800, 3_100, 3_000, 2_900, 3_000]),
    ]

    tp = fp = fn = tn = 0
    for name, cap, burns in traces:
        mgr = TokenBudgetManager(default_daily_cap=cap, forecast_horizon_turns=horizon)
        for idx, burn in enumerate(burns):
            mgr.record_burn(name, burn)
            # Evaluate after a 2-turn warmup while still below the cap
            if idx < 1 or mgr.get_shade_status(name)["tokens_used"] >= cap:
                continue
            fc = mgr.forecast_burn(name, horizon_turns=horizon)
            future_sum = sum(burns[idx + 1 : idx + 1 + horizon])
            used_now = mgr.get_shade_status(name)["tokens_used"]
            actual_breach = (used_now + future_sum) >= cap
            pred_breach = fc.will_breach_within_n
            if pred_breach and actual_breach:
                tp += 1
            elif pred_breach and not actual_breach:
                fp += 1
            elif not pred_breach and actual_breach:
                fn += 1
            else:
                tn += 1

    assert tp > 0, f"Expected true positives, got tp={tp}, fp={fp}, fn={fn}, tn={tn}"
    precision = tp / float(tp + fp)
    assert precision >= 0.80, f"EWMA precision {precision:.3f} < 0.80 (tp={tp}, fp={fp}, fn={fn}, tn={tn})"

    # Exact turns-to-breach sanity check on steady burn
    steady = TokenBudgetManager(default_daily_cap=100_000, forecast_horizon_turns=3)
    for _ in range(4):
        steady.record_burn("logos", 10_000)
    fc_steady = steady.forecast_burn("logos")
    assert fc_steady.turns_to_breach is not None
    assert abs(fc_steady.turns_to_breach - 6.0) < 0.2
    assert fc_steady.will_breach_within_n is False

    # After breach, turns_to_breach == 0.0
    steady.record_burn("logos", 65_000)
    fc_breached = steady.forecast_burn("logos")
    assert fc_breached.turns_to_breach == 0.0
    assert fc_breached.will_breach_within_n is True


@pytest.mark.asyncio
async def test_throttle_transitions_and_predictive_pre_cap_throttle() -> None:
    import asyncio

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[dict[str, Any]] = []
    bus.subscribe("celestia.token_budget.*", lambda ev: events.append({"topic": ev.topic, "payload": ev.payload}))

    mgr = TokenBudgetManager(
        default_daily_cap=100_000,
        soft_threshold_ratio=0.75,
        hard_threshold_ratio=0.95,
        forecast_horizon_turns=3,
        event_bus=bus,
    )

    # Low burn -> NONE
    r1 = mgr.record_burn("asmoday", 10_000)
    assert r1["throttle_level"] == ThrottleLevel.NONE.value

    # Burn 20_000/turn -> 50% used, remaining 50_000, EWMA predicts breach within ~3 turns -> proactive SOFT before 75%!
    mgr.record_burn("asmoday", 20_000)
    r3 = mgr.record_burn("asmoday", 25_000)
    assert r3["utilization_ratio"] < 0.75
    assert r3["throttle_level"] == ThrottleLevel.SOFT.value

    # Approach hard threshold -> HARD
    r4 = mgr.record_burn("asmoday", 41_000)
    assert r4["throttle_level"] == ThrottleLevel.HARD.value

    # Manual BLOCKED throttle rejects requests even if allowance granted
    mgr.grant_allowance("asmoday", 100_000)
    mgr.set_manual_throttle("asmoday", ThrottleLevel.BLOCKED, reason="runaway burn")
    blocked_dec = mgr.check_budget("asmoday", 100)
    assert blocked_dec.allowed is False
    assert blocked_dec.throttle_level == ThrottleLevel.BLOCKED

    # Clearing manual throttle drops back down
    cleared = mgr.clear_manual_throttle("asmoday")
    assert cleared["manual_throttle"] is None
    assert cleared["throttle_level"] != ThrottleLevel.BLOCKED.value

    # Verify progressive policy tightening
    p_none = policy_for_level(ThrottleLevel.NONE)
    p_soft = policy_for_level(ThrottleLevel.SOFT)
    p_hard = policy_for_level(ThrottleLevel.HARD)
    p_blk = policy_for_level(ThrottleLevel.BLOCKED)
    assert p_none.rag_top_k > p_soft.rag_top_k > p_hard.rag_top_k == p_blk.rag_top_k == 0
    assert p_none.max_context_chars > p_soft.max_context_chars > p_hard.max_context_chars > p_blk.max_context_chars == 0

    await bus.drain()
    topics = [e["topic"] for e in events]
    assert "celestia.token_budget.throttle_changed" in topics
    assert "celestia.token_budget.rejected" in topics


def test_shade_context_assembly_and_rag_hooks_order_and_throttling() -> None:
    mgr = TokenBudgetManager(default_daily_cap=20_000, soft_threshold_ratio=0.75, hard_threshold_ratio=0.95)
    call_order: list[str] = []

    class _SpyShade(Shade):
        def check_budget(self, tokens_requested: int, *, essential: bool = False, horizon_turns: int | None = None):
            call_order.append(f"check_budget:{tokens_requested}")
            return super().check_budget(tokens_requested, essential=essential, horizon_turns=horizon_turns)

        def record_burn(self, tokens_used: int, *, turn_increment: bool = True, metadata: Any = None):
            call_order.append(f"record_burn:{tokens_used}")
            return super().record_burn(tokens_used, turn_increment=turn_increment, metadata=metadata)

    shade = _SpyShade("logos", budget_manager=mgr)
    seen_top_k: list[int] = []

    def _retriever(query: str, top_k: int) -> list[str]:
        call_order.append(f"rag:{top_k}")
        seen_top_k.append(top_k)
        return [f"chunk-{i} for {query}: " + ("x" * 200) for i in range(top_k)]

    # 1. Normal path: check_budget -> rag -> record_burn
    res_ok = shade.assemble_context(
        task="Analyze invariants",
        base_context="Base system context.",
        rag_retriever=_retriever,
        tokens_requested=2_000,
    )
    assert res_ok["ok"] is True
    assert res_ok["throttle_level"] == ThrottleLevel.NONE.value
    assert seen_top_k[-1] == 5
    assert call_order[0].startswith("check_budget:")
    assert call_order[1] == "rag:5"
    assert call_order[2].startswith("record_burn:")
    assert mgr.get_shade_status("reason")["tokens_used"] == res_ok["tokens_used"]

    # 2. SOFT throttle restricts RAG top_k to 2
    call_order.clear()
    mgr.record_burn("reason", 15_500 - mgr.get_shade_status("reason")["tokens_used"], turn_increment=False)
    res_soft = shade.assemble_context(
        task="Analyze invariants again",
        rag_retriever=_retriever,
        tokens_requested=1_000,
    )
    assert res_soft["ok"] is True
    assert res_soft["throttle_level"] == ThrottleLevel.SOFT.value
    assert seen_top_k[-1] == 2
    assert len(res_soft["rag_chunks"]) == 2
    assert res_soft["rag_throttled"] is True

    # 3. HARD throttle skips RAG retriever entirely
    call_order.clear()
    mgr.record_burn("reason", 19_200 - mgr.get_shade_status("reason")["tokens_used"], turn_increment=False)
    res_hard = shade.assemble_context(
        task="Tiny emergency note",
        rag_retriever=_retriever,
        tokens_requested=500,
    )
    assert res_hard["ok"] is True
    assert res_hard["throttle_level"] == ThrottleLevel.HARD.value
    assert res_hard["rag_chunks"] == []
    assert all(not c.startswith("rag:") for c in call_order)

    # 4. Exceeding remaining budget rejects WITHOUT calling retriever or recording burn
    call_order.clear()
    res_rej = shade.assemble_context(
        task="Huge request",
        rag_retriever=_retriever,
        tokens_requested=5_000,
    )
    assert res_rej["ok"] is False
    assert res_rej["blocked"] is True
    assert res_rej["tokens_used"] == 0
    assert call_order == ["check_budget:5000"]

    with pytest.raises(BudgetExceededError):
        shade.assemble_context(task="Huge request", tokens_requested=5_000, raise_on_reject=True)

    # 5. Direct retrieve_rag_context hook honors order and gating
    call_order.clear()
    rag_rej = shade.retrieve_rag_context("query", _retriever, tokens_requested=5_000)
    assert rag_rej["ok"] is False
    assert rag_rej["blocked"] is True
    assert call_order == ["check_budget:5000"]


def test_conclave_void_oversight_multi_breach_and_steward_exile(tmp_path: Path) -> None:
    mgr = TokenBudgetManager(default_daily_cap=600_000, state_path=tmp_path / "conclave_budget.json")
    shades = [Shade(sid, budget_manager=mgr) for sid in ("logos", "ronova", "istaroth", "asmoday", "naberius")]
    conclave = Conclave(
        budget_manager=mgr,
        shades=shades,
        void_utilization_threshold=0.90,
        void_breaching_shades_threshold=3,
    )

    assert conclave.evaluate_oversight()["state"] == OversightState.HEALTHY.value

    # Reproduce bb_ed176f5a, bb_b6df5f90, bb_7b6976a2, bb_63ffee36 multi-shade cap breaches
    conclave.record_shade_burn("logos", 1_970_000)
    conclave.record_shade_burn("ronova", 800_000)
    conclave.record_shade_burn("istaroth", 750_000)
    conclave.record_shade_burn("asmoday", 700_000)

    snap = conclave.evaluate_oversight()
    assert snap["state"] == OversightState.VOID_OVERSIGHT.value
    assert snap["void_oversight"] is True
    assert {"reason", "death", "time", "space"}.issubset(set(snap["breaching_shades"]))

    # Fresh 5th shade (Naberius) with 0 personal usage is BLOCKED by global void oversight
    naberius = shades[4]
    blocked_ctx = naberius.assemble_context(task="New non-essential context", tokens_requested=100)
    assert blocked_ctx["ok"] is False
    assert blocked_ctx["void_oversight_blocked"] is True
    assert blocked_ctx["throttle_level"] == ThrottleLevel.BLOCKED.value

    # Essential repair still passes through
    ess_ctx = naberius.assemble_context(task="Emergency fix", tokens_requested=100, essential=True)
    assert ess_ctx["ok"] is True

    # Aggregate utilization >= 90% alone triggers void oversight even with 0 per-shade breaches
    mgr2 = TokenBudgetManager(default_daily_cap=100_000)
    s_a = Shade("reason", budget_manager=mgr2)
    s_b = Shade("space", budget_manager=mgr2)
    c2 = Conclave(budget_manager=mgr2, shades=[s_a, s_b], void_utilization_threshold=0.90, void_breaching_shades_threshold=3)
    c2.record_shade_burn("reason", 95_000)
    c2.record_shade_burn("space", 90_000)  # 185K / 200K = 92.5%, 0 breaching
    assert c2.is_void_oversight() is True
    assert s_b.assemble_context(task="Blocked by agg util", tokens_requested=100)["void_oversight_blocked"] is True

    # Economy steward inactive triggers void oversight until restored
    mgr3 = TokenBudgetManager(default_daily_cap=100_000)
    s_c = Shade("reason", budget_manager=mgr3)
    c3 = Conclave(budget_manager=mgr3, shades=[s_c], steward_active=True)
    assert c3.is_void_oversight() is False
    c3.set_steward_active(False, reason="Gremory offline")
    assert c3.is_void_oversight() is True
    assert s_c.assemble_context(task="Blocked during steward void", tokens_requested=100)["void_oversight_blocked"] is True
    c3.set_steward_active(True)
    assert c3.is_void_oversight() is False
    assert s_c.assemble_context(task="Allowed again", tokens_requested=100)["ok"] is True

    # Manual enter / clear void oversight
    c3.enter_void_oversight("Manual lock")
    assert c3.is_void_oversight() is True
    c3.clear_void_oversight()
    assert c3.is_void_oversight() is False


@pytest.mark.asyncio
async def test_heavenly_principles_and_conclave_manager_integration(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave_mgr = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")

    # Recording usage updates token_budget and enriches soft_cap summary
    rec = hp.record_shade_token_usage(
        "logos",
        input_tokens=int(DEFAULT_DAILY_SOFT_CAP_TOKENS * 0.80),
        cached_tokens=200_000,
        output_tokens=20_000,
        execution_source="private_accord",
    )
    assert rec["throttle_level"] in (ThrottleLevel.SOFT.value, ThrottleLevel.HARD.value)
    sc = hp.get_shade("logos")["soft_cap"]
    assert sc["throttle_level"] == rec["throttle_level"]
    assert sc["ewma_tokens_per_turn"] > 0

    vol = hp.compile_entity_volatile_context("logos")
    assert "Throttle:" in vol

    econ = hp.get_economy_status()
    assert "guardian" in econ
    assert econ["conclave_oversight"] is not None

    # Exiling Gremory puts Conclave into VOID_OVERSIGHT and blocks non-essential background runs
    hp.exile_shade("economy", reason="Test oversight void")
    assert conclave_mgr.get_economy_oversight()["void_oversight"] is True

    blocked_bg = await hp.invoke_shade(
        "life",
        "Routine idle synthesis",
        execution_source="autonomous_pulse",
        requester="life",
        runner=lambda *_a: "should not run",
    )
    assert blocked_bg["ok"] is False
    assert blocked_bg["blocked_void_oversight"] is True
    assert blocked_bg["throttle_level"] == ThrottleLevel.BLOCKED.value

    # Essential remediation workload still executes during void oversight
    ess_run = await hp.invoke_shade(
        "life",
        "Fix critical SyntaxError regression",
        execution_source="remediation",
        requester="heavenly_principles",
        runner=lambda *_a: '<shade-stance stance="obey"/>Repaired.',
    )
    assert ess_run["ok"] is True
    assert "Repaired." in ess_run["reply"]

    # Pardoning Gremory restores oversight and allows healthy shade execution
    hp.pardon_shade("economy")
    assert conclave_mgr.get_economy_oversight()["void_oversight"] is False
    assert conclave_mgr.get_economy_oversight()["state"] in (
        OversightState.HEALTHY.value,
        OversightState.WATCH.value,
    )
    assert hp.get_shade("economy")["soft_cap"]["effective_daily_cap_tokens"] == DEFAULT_DAILY_SOFT_CAP_TOKENS


def test_cli_token_budget_status_and_throttle_shade(tmp_path: Path) -> None:
    state_path = tmp_path / "cli_budget.json"
    mgr = TokenBudgetManager(default_daily_cap=200_000, state_path=state_path)
    mgr.record_burn("logos", 120_000)

    # --throttle-shade persists to state file
    buf_throttle = io.StringIO()
    rc_t = run_cli(
        [
            "celestia",
            "token-budget",
            "--throttle-shade",
            "logos",
            "--level",
            "hard",
            "--reason",
            "cap guardian drill",
            "--state-path",
            str(state_path),
        ],
        out=buf_throttle,
    )
    assert rc_t == 0
    assert "reason" in buf_throttle.getvalue()
    assert "hard" in buf_throttle.getvalue().lower()

    # Reload manager verifies persistence
    reloaded = TokenBudgetManager(state_path=state_path)
    assert reloaded.get_shade_status("logos")["manual_throttle"] == ThrottleLevel.HARD.value

    # --status (plain text)
    buf_status = io.StringIO()
    rc_s = run_cli(
        ["celestia", "token-budget", "--status", "--state-path", str(state_path)],
        out=buf_status,
    )
    assert rc_s == 0
    out_txt = buf_status.getvalue()
    assert "Celestia Token Budget Status" in out_txt
    assert "reason" in out_txt
    assert "hard*" in out_txt

    # --status --json
    buf_json = io.StringIO()
    rc_j = run_cli(
        ["celestia", "token-budget", "--status", "--json", "--state-path", str(state_path)],
        out=buf_json,
    )
    assert rc_j == 0
    parsed = json.loads(buf_json.getvalue())
    assert parsed["ok"] is True
    assert parsed["shades"]["reason"]["tokens_used"] == 120_000
    assert parsed["shades"]["reason"]["manual_throttle"] == ThrottleLevel.HARD.value

    # --level none clears manual throttle
    rc_c = run_cli(
        [
            "celestia",
            "token-budget",
            "--throttle-shade",
            "logos",
            "--level",
            "none",
            "--state-path",
            str(state_path),
        ],
        out=io.StringIO(),
    )
    assert rc_c == 0
    assert TokenBudgetManager(state_path=state_path).get_shade_status("logos")["manual_throttle"] is None


def test_token_budget_dataclass_and_guardian_burn_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_798_192_800.0]  # 2026-12-25T10:00:00Z
    monkeypatch.setattr(time, "time", lambda: clock[0])

    guardian = TokenBudgetGuardian(
        default_daily_soft_cap=600_000,
        per_shade_caps={"logos": 500_000},
        window_seconds=3600.0,
        horizon_seconds=7200.0,
    )

    b0 = guardian.record_burn("logos", 0)
    assert isinstance(b0, TokenBudget)
    assert b0.shade_id == "reason"
    assert b0.daily_soft_cap == 500_000
    assert b0.tokens_used == 0
    assert b0.remaining_tokens == 500_000
    assert b0.utilization_ratio == 0.0
    assert b0.burn_rate_per_hour == 0.0
    assert b0.predicted_exhaustion_ts is None
    assert b0.throttle_factor == 1.0

    # Negative burns are clamped to 0
    b_neg = guardian.record_burn("reason", -12_345)
    assert b_neg.tokens_used == 0

    b1 = guardian.record_burn("logos", 50_000)
    assert b1.tokens_used == 50_000
    assert b1.remaining_tokens == 450_000
    assert pytest.approx(b1.utilization_ratio, rel=1e-6) == 0.10
    assert pytest.approx(b1.burn_rate_per_hour, rel=1e-6) == 50_000.0
    assert b1.predicted_exhaustion_ts == pytest.approx(clock[0] + 9.0 * 3600.0, rel=1e-6)

    as_dict = b1.to_dict()
    assert set(as_dict.keys()) >= {
        "shade_id",
        "daily_soft_cap",
        "tokens_used",
        "burn_rate_per_hour",
        "predicted_exhaustion_ts",
        "throttle_factor",
    }

    # Alias independence: ronova (death) retains default 600K cap
    b_ronova = guardian.record_burn("ronova", 10_000)
    assert b_ronova.shade_id == "death"
    assert b_ronova.daily_soft_cap == 600_000
    assert b_ronova.tokens_used == 10_000

    # Advance to next UTC day resets tokens_used, history, and throttle
    guardian.apply_throttle("reason", 0.4, reason="test")
    assert guardian.get_throttle_factor("reason") == pytest.approx(0.4)
    clock[0] += 86_400.0
    b_next_day = guardian.get_budget("logos")
    assert b_next_day.tokens_used == 0
    assert b_next_day.burn_rate_per_hour == 0.0
    assert b_next_day.predicted_exhaustion_ts is None
    assert b_next_day.throttle_factor == 1.0


def test_project_exhaustion_accuracy_under_synthetic_burn_sequences(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = 1_798_192_800.0  # 2026-12-25T10:00:00Z
    clock = [t0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    # 1. Steady burn: 50K at t=0, 600, 1200 -> interval_tokens=100K over 1200s => exact 300,000 tok/h
    g_steady = TokenBudgetGuardian(default_daily_soft_cap=600_000, window_seconds=3600.0)
    for step in range(3):
        clock[0] = t0 + step * 600.0
        g_steady.record_burn("asmoday", 50_000)
    b_steady = g_steady.get_budget("asmoday")
    assert b_steady.tokens_used == 150_000
    assert b_steady.burn_rate_per_hour == pytest.approx(300_000.0, rel=1e-6)
    expected_exh = (t0 + 1200.0) + (450_000.0 / 300_000.0) * 3600.0  # +1.5h (5400s)
    assert g_steady.project_exhaustion("asmoday") == pytest.approx(expected_exh, rel=1e-6)

    # Idle time decays rate smoothly
    clock[0] = t0 + 2400.0  # span_s = 2400s, interval_tokens = 100K => 150,000 tok/h
    b_decayed = g_steady.get_budget("asmoday")
    assert b_decayed.burn_rate_per_hour == pytest.approx(150_000.0, rel=1e-6)
    assert b_decayed.predicted_exhaustion_ts == pytest.approx(
        clock[0] + (450_000.0 / 150_000.0) * 3600.0,
        rel=1e-6,
    )

    # 2. Moving-average window adapts: high burst ages out leaving slower recent rate
    clock[0] = t0
    g_adapt = TokenBudgetGuardian(default_daily_soft_cap=1_000_000, window_seconds=1800.0, window_samples=3)
    for offset, amt in ((0.0, 200_000), (300.0, 200_000)):
        clock[0] = t0 + offset
        g_adapt.record_burn("istaroth", amt)
    high_rate = g_adapt.get_budget("istaroth").burn_rate_per_hour
    assert high_rate > 1_000_000.0
    # After 2200s, both earlier burst samples (t0, t0+300) fall outside the 1800s window
    clock[0] = t0 + 2200.0
    assert g_adapt.project_exhaustion("istaroth") is None
    g_adapt.record_burn("istaroth", 20_000)
    clock[0] = t0 + 2800.0
    g_adapt.record_burn("istaroth", 20_000)
    slow_rate = g_adapt.get_budget("istaroth").burn_rate_per_hour
    assert slow_rate == pytest.approx(20_000.0 / (600.0 / 3600.0), rel=1e-6)
    assert slow_rate < high_rate

    # 3. Coincident timestamps never divide by zero
    clock[0] = t0
    g_same = TokenBudgetGuardian(default_daily_soft_cap=400_000, window_seconds=3600.0)
    g_same.record_burn("logos", 50_000)
    g_same.record_burn("logos", 50_000)
    b_same = g_same.get_budget("logos")
    assert b_same.burn_rate_per_hour == pytest.approx(100_000.0, rel=1e-6)
    assert b_same.predicted_exhaustion_ts == pytest.approx(t0 + 3.0 * 3600.0, rel=1e-6)

    # 4. Already exhausted returns `now`
    g_same.record_burn("logos", 350_000)
    assert g_same.project_exhaustion("logos") == pytest.approx(clock[0], rel=1e-6)


def test_should_throttle_predictive_before_soft_cap_and_apply_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = 1_798_192_800.0  # 2026-12-25T10:00:00Z
    clock = [t0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    guardian = TokenBudgetGuardian(
        default_daily_soft_cap=600_000,
        window_seconds=3600.0,
        horizon_seconds=7200.0,  # 2h lookahead
        warning_utilization_ratio=0.75,
        min_throttle_factor=0.1,
    )

    # Safe slow burn: 10K every 600s -> 60K/h, exhaustion in ~9.5h (> 2h window)
    clock[0] = t0
    guardian.record_burn("time", 10_000)
    clock[0] = t0 + 600.0
    guardian.record_burn("time", 10_000)
    thr_safe, fac_safe = guardian.should_throttle("time")
    assert thr_safe is False
    assert fac_safe == 1.0

    # Rapid burn at ONLY 25% of soft cap (150K / 600K):
    # 50K at t=0, 600, 1200 -> 300K/h, remaining 450K -> exhaustion in 1.5h (5400s <= 7200s)!
    clock[0] = t0
    guardian.record_burn("logos", 50_000)
    clock[0] = t0 + 600.0
    guardian.record_burn("logos", 50_000)
    clock[0] = t0 + 1200.0
    guardian.record_burn("logos", 50_000)
    assert guardian.get_budget("logos").utilization_ratio == pytest.approx(0.25, rel=1e-6)
    thr_1, fac_1 = guardian.should_throttle("logos")
    assert thr_1 is True
    assert fac_1 == pytest.approx(5400.0 / 7200.0, rel=1e-4)  # 0.75

    # One more 50K burn at t=1800 -> remaining 400K, rate 300K/h -> exhaustion in 1.333h (4800s)
    clock[0] = t0 + 1800.0
    guardian.record_burn("logos", 50_000)
    thr_2, fac_2 = guardian.should_throttle("logos")
    assert thr_2 is True
    assert fac_2 < fac_1

    # apply_throttle persists factor and computes policy receipt
    rec_soft = guardian.apply_throttle("logos", fac_2, reason="predictive slowdown")
    assert rec_soft["ok"] is True
    assert rec_soft["throttled"] is True
    assert rec_soft["blocked"] is False
    assert rec_soft["throttle_level"] == ThrottleLevel.SOFT.value
    assert guardian.get_throttle_factor("logos") == pytest.approx(fac_2, rel=1e-4)

    # Hard factor (<= 0.35) maps to HARD throttle policy
    rec_hard = guardian.apply_throttle("logos", 0.2, reason="near exhaustion")
    assert rec_hard["throttle_level"] == ThrottleLevel.HARD.value
    assert rec_hard["policy"]["rag_top_k"] == 0

    # Resetting factor back to 1.0 clears throttle
    rec_clear = guardian.apply_throttle("logos", 1.0)
    assert rec_clear["throttled"] is False
    assert rec_clear["throttle_level"] == ThrottleLevel.NONE.value

    # Exhausted budget returns (True, 0.0) and apply_throttle(0.0) -> BLOCKED
    guardian.record_burn("logos", 400_000)
    thr_exh, fac_exh = guardian.should_throttle("logos")
    assert thr_exh is True
    assert fac_exh == 0.0
    rec_blk = guardian.apply_throttle("logos", fac_exh, reason="exhausted")
    assert rec_blk["blocked"] is True
    assert rec_blk["throttle_level"] == ThrottleLevel.BLOCKED.value


@pytest.mark.asyncio
async def test_shade_budget_monitor_mixin_and_shades_integration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    t0 = 1_798_192_800.0  # 2026-12-25T10:00:00Z
    clock = [t0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    # Shade inherits ShadeBudgetMonitor mixin
    assert issubclass(Shade, ShadeBudgetMonitor)

    # Existing reasoning method signatures are preserved (no breaking required args)
    invoke_sig = inspect.signature(HeavenlyPrinciples.invoke_shade)
    assert list(invoke_sig.parameters.keys())[:3] == ["self", "shade_id", "task"]
    ctx_sig = inspect.signature(Shade.assemble_context)
    assert "task" in ctx_sig.parameters and "tokens_requested" in ctx_sig.parameters

    # 1. Standalone ShadeBudgetMonitor pre/post-reasoning lifecycle
    guardian = TokenBudgetGuardian(
        default_daily_soft_cap=100_000,
        window_seconds=3600.0,
        horizon_seconds=7200.0,
    )

    class _DummyShade(ShadeBudgetMonitor):
        shade_id = "space"

        def __init__(self, g: TokenBudgetGuardian) -> None:
            self._budget_guardian = g

    dummy = _DummyShade(guardian)
    pre0 = dummy.pre_reasoning_budget_check()
    assert pre0["should_throttle"] is False
    assert pre0["throttle_factor"] == 1.0

    # Two rapid burns predict exhaustion within 2h while still well under soft cap (40K / 100K)
    dummy.post_reasoning_budget_record(20_000, ts=t0)
    clock[0] = t0 + 600.0
    post1 = dummy.post_reasoning_budget_record(20_000, ts=t0 + 600.0)
    assert post1["recorded"] is True
    assert post1["should_throttle"] is True
    assert post1["throttle_factor"] < 1.0

    pre1 = dummy.pre_reasoning_budget_check()
    assert pre1["throttled"] is True
    assert pre1["throttle_factor"] < 1.0

    # Exhausted budget clamps essential override above 0.0
    guardian.record_burn("space", 60_000)
    pre_ess = dummy.pre_reasoning_budget_check(essential=True)
    assert pre_ess["essential_override"] is True
    assert pre_ess["blocked"] is False
    assert pre_ess["throttle_factor"] >= 0.25

    # 2. Shade.assemble_context enforces predictive pre-cap throttling when guardian is attached
    g_ctx = TokenBudgetGuardian(default_daily_soft_cap=600_000, window_seconds=3600.0, horizon_seconds=7200.0)
    bm_ctx = TokenBudgetManager(default_daily_cap=600_000, soft_threshold_ratio=0.75, hard_threshold_ratio=0.95)
    clock[0] = t0
    g_ctx.record_burn("logos", 50_000)
    bm_ctx.record_burn("logos", 50_000)
    clock[0] = t0 + 600.0
    g_ctx.record_burn("logos", 50_000)
    bm_ctx.record_burn("logos", 50_000)
    clock[0] = t0 + 1200.0
    g_ctx.record_burn("logos", 50_000)
    bm_ctx.record_burn("logos", 50_000)

    shade_pred = Shade("logos", budget_manager=bm_ctx, budget_guardian=g_ctx)
    seen_top_k: list[int] = []
    res_ctx = shade_pred.assemble_context(
        task="Reason about invariants",
        rag_retriever=lambda _q, k: (seen_top_k.append(k) or [f"c{i}" for i in range(k)]),
        tokens_requested=1_000,
    )
    assert res_ctx["ok"] is True
    assert res_ctx["rag_throttled"] is True
    assert res_ctx["throttle_level"] == ThrottleLevel.SOFT.value
    assert seen_top_k[-1] <= 2  # throttled at 25% of soft cap!
    assert res_ctx["predictive_post_record"]["recorded"] is True

    # 3. HeavenlyPrinciples integration: soft_cap summary, economy status, and invoke_shade pre-cap throttle
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp_pred.json")
    hp.configure_soft_caps(daily_soft_cap_tokens=600_000)
    clock[0] = t0
    hp.record_shade_token_usage("logos", input_tokens=50_000, execution_source="private_accord")
    clock[0] = t0 + 600.0
    hp.record_shade_token_usage("logos", input_tokens=50_000, execution_source="private_accord")
    clock[0] = t0 + 1200.0
    rec = hp.record_shade_token_usage("logos", input_tokens=50_000, execution_source="private_accord")
    assert rec["throttle_factor"] < 1.0
    assert rec["predicted_exhaustion_ts"] is not None

    sc = hp.get_shade("logos")["soft_cap"]
    assert sc["over_daily_soft_cap"] is False
    assert sc["burn_rate_per_hour"] == pytest.approx(300_000.0, rel=1e-6)
    assert sc["predicted_exhaustion_ts"] is not None
    assert sc["predictive_throttle_factor"] < 1.0

    econ = hp.get_economy_status()
    assert "predictive_guardian" in econ
    assert "reason" in econ["predictive_guardian"]["throttled_shades"]

    # Non-essential background invoke_shade succeeds under predictive throttle & updates runner burn
    inv_res = await hp.invoke_shade(
        "logos",
        "Check routine status",
        execution_source="autonomous_pulse",
        requester="reason",
        runner=lambda *_a: {"reply": '<shade-stance stance="obey"/>Checked.', "tokens_used": 1_500, "ok": True},
    )
    assert inv_res["ok"] is True
    assert hp.token_budget_guardian.get_budget("logos").tokens_used == 151_500

    # Essential remediation workload bypasses predictive blocking even past soft cap
    hp.record_shade_token_usage("logos", input_tokens=500_000, execution_source="private_accord")
    ess_res = await hp.invoke_shade(
        "logos",
        "Fix critical SyntaxError regression",
        execution_source="remediation",
        requester="heavenly_principles",
        runner=lambda *_a: '<shade-stance stance="obey"/>Fixed.',
    )
    assert ess_res["ok"] is True
    assert "Fixed." in ess_res["reply"]
