from __future__ import annotations

import math
import time
from datetime import datetime
from pathlib import Path

import pytest

from core.affect import (
    DEFAULT_NEURO,
    DEFAULT_TANKS,
    DEFAULT_Z_HAT,
    MAX_AUTOBIOGRAPHICAL_BELIEFS,
    AffectSnapshot,
    AppraisalClassifier,
    AppraisalVector,
    AutobiographicalBelief,
    CompanionMood,
    InteroceptiveObservation,
    KiriAffectEngine,
    compute_late_night,
    compute_ostracism,
    compute_reciprocity,
    compute_struggle,
    normalize_cpu,
    normalize_latency,
    normalize_mem,
    normalize_power,
    normalize_presence,
    update_error_trace,
)
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState, KiriStateVector


def _assert_zero_handicaps(eng: CompanionMood) -> None:
    assert -1.0 <= eng.valence <= 1.0
    assert 0.0 <= eng.arousal <= 1.0
    assert 0.40 <= eng.energy <= 1.0
    assert 0.0 <= eng.rapport <= 1.0
    assert eng.hesitation_floor_s() == 0.0
    assert eng.brevity_cap_tokens is None
    assert eng.effort_delta == 0
    assert 3500 <= int(eng.breath_period_ms) <= 5500
    assert int(eng.breath_period_ms) == eng.breath_period_ms()
    assert 3800 <= int(eng.blink_interval_ms) <= 8500
    assert int(eng.blink_interval_ms) == eng.blink_interval_ms()

    snap = eng.snapshot()
    assert isinstance(snap, AffectSnapshot)
    assert snap.tau_hesitate == 0.0
    assert snap.last_hesitation_ms == 0
    assert snap.hesitation_s == 0.0
    assert snap.brevity_cap_tokens is None
    assert snap.effort_delta == 0
    assert snap.c_ambiv == 0.0
    assert snap.m_res >= 0.80
    assert snap.tanks[0] >= 0.50


def test_companion_mood_aliases_kinematics_and_zero_handicaps() -> None:
    assert KiriAffectEngine is CompanionMood
    eng = KiriAffectEngine(last_wall_ts=1_797_000_000.0)
    _assert_zero_handicaps(eng)

    # Ostracism is permanently retired (always 0.0)
    assert compute_ostracism(unanswered_s=9999.0, z_pres=1.0, ignored_strikes=10) == 0.0

    # Normalization helpers stay finite and bounded
    assert 0.0 <= normalize_cpu(0.2, 80.0, 5.0) <= 1.0
    assert 0.0 <= normalize_mem(75.0, 4096) <= 1.0
    assert normalize_power(on_ac=True, battery_percent=10.0) == 1.0
    assert normalize_power(on_ac=False, battery_percent=40.0) == pytest.approx(0.4)
    assert 0.0 <= normalize_latency(5.0, 2.0) <= 1.0
    assert 0.0 <= update_error_trace(0.5, 30.0, 0.2) <= 1.0
    assert 0.0 <= normalize_presence(120.0) <= 1.0
    assert 0.0 <= compute_reciprocity(80, 100, 12.0) <= 1.0
    assert 0.0 <= compute_struggle(z_pres=0.9, friction_score=0.7, debug_spiral=True, chat_age_s=60.0) <= 1.0
    assert compute_struggle(z_pres=0.9, friction_score=0.7, debug_spiral=True, chat_age_s=900.0) == 0.0
    assert 0.0 <= compute_late_night(datetime(2026, 12, 14, 2, 15), 0.9) <= 1.0


def test_observe_appraisal_and_advance_to_relaxation() -> None:
    base_ts = 1_797_000_000.0
    eng = CompanionMood(last_wall_ts=base_ts)
    v0 = eng.valence
    r0 = eng.rapport

    eng.observe(InteroceptiveObservation(user_text="thanks, you nailed it!", struggle=0.0))
    assert eng.valence > v0
    assert eng.rapport > r0
    _assert_zero_handicaps(eng)

    # Extreme negative & stress inputs still preserve zero handicaps and tight bounds
    for _ in range(50):
        eng.observe(user_text="this is broken and stuck and wrong", struggle=1.0, err=1.0)
        eng.apply_appraisal_impulse(AppraisalVector(a_pleas=-1.0, a_goal=-1.0, a_ign=1.0))
    _assert_zero_handicaps(eng)

    # O(1) relaxation across 48h and 30d returns smoothly to calm resting mood in < 1ms
    t0 = time.perf_counter()
    for dt in (172800.0, 2_592_000.0):
        eng.advance_to(eng.last_wall_ts + dt, idle_s=dt)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 5.0
    assert abs(eng.valence - 0.15) < 1e-4
    assert abs(eng.arousal - 0.38) < 1e-4
    assert eng.energy >= 0.85
    _assert_zero_handicaps(eng)


def test_appraisal_classifier_bus_and_turn_events() -> None:
    pat = AppraisalClassifier.classify_bus_event("sense.avatar.touched", {"zone": "head", "gesture": "pat"})
    assert pat.a_pleas > 0.0 and pat.a_bond > 0.0
    tickle = AppraisalClassifier.classify_bus_event("sense.avatar.touched", {"zone": "sides", "gesture": "tickle"})
    assert tickle.a_nov > 0.0 and tickle.a_pleas > 0.0
    turn_ok = AppraisalClassifier.classify_turn_outcome(user_text="awesome, fixed it!")
    assert turn_ok.a_pleas > 0.0 and turn_ok.a_goal > 0.0
    turn_bad = AppraisalClassifier.classify_turn_outcome(user_text="nope that broke it")
    assert turn_bad.a_pleas < 0.0 and turn_bad.a_goal < 0.0


def test_autobiographical_beliefs_and_sqlite_persistence_roundtrip(tmp_path: Path) -> None:
    eng = KiriAffectEngine(valence=0.42, arousal=0.55, energy=0.77, rapport=0.78, last_wall_ts=1_797_100_000.0)
    for i in range(MAX_AUTOBIOGRAPHICAL_BELIEFS + 4):
        eng.add_autobiographical_belief(f"Belief #{i}: concise debugging works best.")
    assert len(eng.autobiographical_beliefs) == MAX_AUTOBIOGRAPHICAL_BELIEFS
    assert eng.autobiographical_beliefs[-1].startswith(f"Belief #{MAX_AUTOBIOGRAPHICAL_BELIEFS + 3}")

    # Direct dict round-trip
    restored_dict = KiriAffectEngine.from_dict(eng.to_dict())
    assert restored_dict.valence == pytest.approx(eng.valence)
    assert restored_dict.arousal == pytest.approx(eng.arousal)
    assert restored_dict.energy == pytest.approx(eng.energy)
    assert restored_dict.rapport == pytest.approx(eng.rapport)
    assert restored_dict.autobiographical_beliefs == eng.autobiographical_beliefs

    # Legacy SQLite affect_state round-trip via MemoryStore
    mem = MemoryStore(db_path=tmp_path / "affect.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    try:
        mem.save_affect_state(eng, now=1_797_100_000.0)
        row = mem.load_affect_state()
        assert row is not None
        rehydrated = KiriAffectEngine.from_db_dict(row)
        assert math.isfinite(rehydrated.valence)
        assert rehydrated.rapport == pytest.approx(eng.rapport, abs=1e-4)
        assert rehydrated.autobiographical_beliefs == eng.autobiographical_beliefs
        _assert_zero_handicaps(rehydrated)
    finally:
        mem.close()

    # Dataclass export check
    b = AutobiographicalBelief(text="Prefers direct code diffs.")
    assert b.text == "Prefers direct code diffs."
    assert len(DEFAULT_NEURO) == 5 and len(DEFAULT_TANKS) == 5 and len(DEFAULT_Z_HAT) == 10


def test_state_vector_projection_from_affect_engine() -> None:
    state = CompanionState()
    state.affect_engine.valence = 0.65
    state.affect_engine.rapport = 0.85
    state.affect_engine.arousal = 0.55
    state.sync_to_state_vector()
    sv = state.state_vector
    assert isinstance(sv, KiriStateVector)
    assert 0.0 <= sv.energy <= 1.0
    assert 0.0 <= sv.warmth <= 1.0
    assert sv.breath_period_ms == int(state.affect_engine.breath_period_ms)
    assert sv.blink_interval_ms == int(state.affect_engine.blink_interval_ms)
