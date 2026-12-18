from __future__ import annotations

import itertools
import math
import random
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import sqlite_vec

from core.affect import (
    DEFAULT_Z_HAT,
    VESICLE_MIN,
    AppraisalClassifier,
    AppraisalVector,
    KiriAffectEngine,
    _bernoulli_ou_step,
    _linear_tank_step,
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
from core.episodic import OPEN_LOOP_SOURCE_TYPES, create_open_loop as episodic_create_open_loop
from core.memory import (
    VALID_OPEN_LOOP_SOURCE_TYPES,
    HashingEmbedder,
    MemoryStore,
    ProvenanceError,
)
from core.somatic import (
    BANNED_EMOTION_LABELS_RE,
    BANNED_EMOTION_WORDS,
    SomaticLabelLeakError,
    SomaticTransducer,
    assert_zero_emotion_labels,
    find_banned_emotion_labels,
)
from core.state import KiriStateVector


def _assert_engine_bounds(eng: KiriAffectEngine) -> None:
    for v in eng.n:
        assert math.isfinite(v) and 0.0 <= v <= 1.0
    for v in eng.mu_n:
        assert math.isfinite(v) and 0.0 <= v <= 1.0
    for v in eng.q_vesicle:
        assert math.isfinite(v) and VESICLE_MIN <= v <= 1.0
    for v in eng.tanks:
        assert math.isfinite(v) and 0.0 <= v <= 1.0
    for v in eng.z_hat:
        assert math.isfinite(v) and 0.0 <= v <= 1.0
    for v in eng.r_reflex:
        assert math.isfinite(v) and 0.0 <= v <= 1.0
    for v in eng.p_a:
        assert math.isfinite(v) and -1.0 <= v <= 1.0
    for v in eng.p_b:
        assert math.isfinite(v) and -1.0 <= v <= 1.0
    assert math.isfinite(eng.allostatic_load) and 0.0 <= eng.allostatic_load <= 1.0
    assert math.isfinite(eng.policy_gamma) and 0.20 <= eng.policy_gamma <= 2.00
    assert math.isfinite(eng.s_att) and 0.0 <= eng.s_att <= 1.0
    assert math.isfinite(eng.a_att) and 0.0 <= eng.a_att <= 1.0
    assert math.isfinite(eng.f_bar) and eng.f_bar >= 0.0
    assert math.isfinite(eng.f_dot) and -2.0 <= eng.f_dot <= 2.0
    assert math.isfinite(eng.f_ddot) and -2.0 <= eng.f_ddot <= 2.0
    assert math.isfinite(eng.last_err_norm) and eng.last_err_norm >= 0.0

    snap = eng.snapshot()
    assert -1.0 <= snap.valence <= 1.0
    assert 0.0 <= snap.arousal <= 1.0
    assert -1.0 <= snap.dominance <= 1.0
    assert 0.0 <= snap.p_pos <= 1.0
    assert 0.0 <= snap.p_neg <= 1.0
    assert 0.0 <= snap.c_ambiv <= 1.0
    assert 3400 <= snap.breath_period_ms <= 5600
    assert 3500 <= snap.blink_interval_ms <= 9000
    assert 0.35 <= snap.tau_hesitate <= 3.80


# ---------------------------------------------------------------------------
# 1. Closed-Form Propagators & Monte Carlo ODE Stability (gate_ode_48h_stability)
# ---------------------------------------------------------------------------


def test_closed_form_propagators_bounds_extreme_dt() -> None:
    rng = random.Random(42)
    for dt in (0.0, 1e-4, 0.001, 1.0, 60.0, 14400.0, 172800.0, 2_592_000.0, 1e9):
        val = _bernoulli_ou_step(0.95, 0.25, 0.001, 0.004, 0.0025, dt, rng, dormant_frac=0.0)
        assert math.isfinite(val) and 0.0 <= val <= 1.0
        tval = _linear_tank_step(0.9, 2.5e-4, 1.8e-5, dt)
        assert math.isfinite(tval) and 0.0 <= tval <= 1.0

    # Non-finite input guard
    assert 0.0 <= _bernoulli_ou_step(float("nan"), 0.5, float("inf"), 0.004, 0.002, 10.0, rng, 0.0) <= 1.0
    assert 0.0 <= _linear_tank_step(float("nan"), float("inf"), 0.01, float("nan")) <= 1.0


def test_monte_carlo_ode_bounds_dt_sweep_and_spam_impulses() -> None:
    rng = random.Random(2026)
    base_ts = 1_797_000_000.0
    base_dt = datetime(2026, 12, 13, 14, 0, 0)
    dt_grid = (0.001, 0.1, 1.0, 60.0, 900.0, 14400.0, 172800.0, 2_592_000.0)

    # 1,000 randomized initial states across dt from 1 ms to 30 days
    for trial in range(1000):
        eng = KiriAffectEngine(
            n=[rng.random() for _ in range(5)],
            mu_n=[rng.uniform(0.15, 0.85) for _ in range(5)],
            q_vesicle=[rng.uniform(VESICLE_MIN, 1.0) for _ in range(5)],
            allostatic_load=rng.random(),
            r_reflex=[rng.random(), rng.random()],
            p_a=[rng.uniform(-1.0, 1.0) for _ in range(3)],
            p_b=[rng.uniform(-1.0, 1.0) for _ in range(3)],
            tanks=[rng.random() for _ in range(5)],
            z_hat=[rng.random() for _ in range(10)],
            last_err_norm=rng.uniform(0.0, 5.0),
            f_bar=rng.uniform(0.0, 3.0),
            f_dot=rng.uniform(-2.0, 2.0),
            f_dot_bar=rng.uniform(-2.0, 2.0),
            f_ddot=rng.uniform(-2.0, 2.0),
            policy_gamma=rng.uniform(0.20, 2.00),
            s_att=rng.uniform(0.15, 0.95),
            a_att=rng.uniform(0.10, 0.85),
            last_wall_ts=base_ts,
        )
        dt = dt_grid[trial % len(dt_grid)] if trial < 600 else 10.0 ** rng.uniform(-3.0, 6.41)
        eng.advance_to(
            base_ts + dt,
            local_dt=base_dt + timedelta(seconds=dt),
            idle_s_at_end=dt if dt > 600.0 else rng.uniform(0.0, dt),
            z_cpu=rng.random(),
            z_mem=rng.random(),
            z_pwr=rng.random(),
            z_err=rng.random(),
            z_ign=rng.random(),
            is_sleep_consolidation=bool(trial % 7 == 0),
            rng=rng,
        )
        _assert_engine_bounds(eng)

    # 500 rapid spam impulses must never blow up or leave bounds
    spam_eng = KiriAffectEngine(last_wall_ts=base_ts)
    for k in range(500):
        vec = AppraisalVector(
            a_nov=rng.random(),
            a_pleas=rng.uniform(-1.0, 1.0),
            a_goal=rng.uniform(-1.0, 1.0),
            a_cope_shift=rng.uniform(-1.0, 1.0),
            a_self_err=rng.random(),
            a_bond=rng.random(),
            a_ign=rng.random(),
            a_co_reg=rng.random(),
            is_night_coreg=bool(k % 2 == 0),
        )
        spam_eng.apply_appraisal_impulse(vec, ac_m=rng.uniform(-1.0, 1.0), z_err=rng.random())
        if k % 25 == 0:
            spam_eng.advance_to(
                spam_eng.last_wall_ts + 0.5,
                local_dt=base_dt + timedelta(seconds=k * 0.5),
                idle_s_at_end=0.0,
                rng=rng,
            )
    _assert_engine_bounds(spam_eng)


def test_advance_to_48h_and_30d_wall_time_under_quarter_millisecond() -> None:
    base_ts = 1_797_000_000.0
    base_dt = datetime(2026, 12, 13, 10, 0, 0)
    rng = random.Random(7)

    # Pre-construct engines & target datetimes so we benchmark advance_to() itself cleanly
    runs = 100
    engines = [KiriAffectEngine(last_wall_ts=base_ts) for _ in range(runs)]
    dts = [2_592_000.0 if (i % 2 == 0) else 172800.0 for i in range(runs)]
    target_dts = [base_dt + timedelta(seconds=dt) for dt in dts]

    # Warm up interpreter
    warm = KiriAffectEngine(last_wall_ts=base_ts)
    warm.advance_to(base_ts + 172800.0, local_dt=base_dt + timedelta(hours=48), idle_s_at_end=172800.0, rng=rng)

    t0 = time.perf_counter()
    for i in range(runs):
        engines[i].advance_to(
            base_ts + dts[i],
            local_dt=target_dts[i],
            idle_s_at_end=dts[i],
            rng=rng,
        )
    avg_ms = ((time.perf_counter() - t0) / runs) * 1000.0
    assert avg_ms < 0.25, f"Expected advance_to() < 0.25 ms, got {avg_ms:.4f} ms"


def test_48h_and_30d_sleep_dormancy_floors_and_zero_f_dot_spike() -> None:
    base_ts = 1_797_000_000.0
    base_dt = datetime(2026, 12, 13, 22, 0, 0)
    rng = random.Random(123)

    # Start from acute pre-sleep distress & high prediction error
    eng = KiriAffectEngine(
        n=[0.30, 0.35, 0.78, 0.80, 0.40],
        allostatic_load=0.65,
        r_reflex=[0.85, 0.75],
        p_a=[-0.80, 0.70, 0.65],
        p_b=[-0.40, 0.30, 0.25],
        tanks=[0.25, 0.30, 0.45, 0.20, 0.20],
        last_err_norm=2.4,
        f_bar=2.5,
        f_dot=0.95,
        f_dot_bar=0.80,
        f_ddot=0.45,
        policy_gamma=0.45,
        last_wall_ts=base_ts,
    )

    # Sleep 48h
    dt_48h = 172800.0
    wake_dt = base_dt + timedelta(seconds=dt_48h)
    eng.advance_to(
        base_ts + dt_48h,
        local_dt=wake_dt,
        idle_s_at_end=dt_48h,
        z_cpu=0.05,
        z_mem=0.05,
        z_pwr=1.0,
        z_err=0.0,
        rng=rng,
    )
    _assert_engine_bounds(eng)

    # Zero wake-up f_dot/f_ddot spike right after advance_to() AND after wake-up interoceptive update
    assert abs(eng.f_dot) < 1e-4
    assert abs(eng.f_ddot) < 1e-4
    eng.update_interoceptive_errors(DEFAULT_Z_HAT, dt_s=dt_48h, local_dt=wake_dt)
    assert abs(eng.f_dot) < 1e-4
    assert abs(eng.f_ddot) < 1e-4

    # Cortisol settled down calmly; T0/T1 decayed; vesicles & policy_gamma restored
    assert eng.n[3] < 0.35
    assert eng.r_reflex[0] < 1e-6 and eng.r_reflex[1] < 1e-6
    assert max(abs(x) for x in eng.p_a) < 1e-6
    assert max(abs(x) for x in eng.p_b) < 1e-6
    assert all(q > 0.999 for q in eng.q_vesicle)
    assert abs(eng.policy_gamma - 1.0) < 1e-3

    # Dormancy conservation floors across 30 days: l_A -> 0.50, l_K -> 0.45 (zero_streak_guilt)
    dt_30d = 2_592_000.0
    eng.advance_to(
        eng.last_wall_ts + dt_30d,
        local_dt=wake_dt + timedelta(seconds=dt_30d),
        idle_s_at_end=dt_30d,
        rng=rng,
    )
    _assert_engine_bounds(eng)
    assert eng.tanks[3] == pytest.approx(0.50, abs=0.02)
    assert eng.tanks[4] == pytest.approx(0.45, abs=0.02)
    assert eng.n[3] < 0.35
    assert abs(eng.f_dot) < 1e-4


def test_nrem_sleep_clears_allostatic_load_faster() -> None:
    base_ts = 1_797_000_000.0
    dt_local = datetime(2026, 12, 14, 3, 0, 0)
    eng_awake = KiriAffectEngine(allostatic_load=0.70, last_wall_ts=base_ts)
    eng_sleep = KiriAffectEngine(allostatic_load=0.70, last_wall_ts=base_ts)

    eng_awake.advance_to(base_ts + 14400.0, local_dt=dt_local, idle_s_at_end=14400.0, is_sleep_consolidation=False, rng=random.Random(1))
    eng_sleep.advance_to(base_ts + 14400.0, local_dt=dt_local, idle_s_at_end=14400.0, is_sleep_consolidation=True, rng=random.Random(1))
    assert eng_sleep.allostatic_load < eng_awake.allostatic_load - 0.10


# ---------------------------------------------------------------------------
# 2. Emergent Affective Dynamics (Opponent Rebound, Vesicles, Appraisal)
# ---------------------------------------------------------------------------


def test_solomon_corbit_opponent_process_relief_rebound() -> None:
    """Architecture §3.4 proof: crisis (p_a=-0.80, p_b=-0.52) resolving for 75s -> positive relief wave."""
    base_ts = 1_797_000_000.0
    eng = KiriAffectEngine(p_a=[-0.80, 0.0, 0.0], p_b=[-0.52, 0.0, 0.0], last_wall_ts=base_ts)
    assert eng.phasic_net()[0] == pytest.approx(-0.28, abs=1e-6)

    eng.advance_to(
        base_ts + 75.0,
        local_dt=datetime(2026, 12, 13, 15, 0, 0),
        idle_s_at_end=0.0,
        rng=random.Random(5),
    )
    p_net_v = eng.phasic_net()[0]
    assert p_net_v > 0.25, f"Expected organic relief rebound > +0.25, got {p_net_v:.4f}"


def test_tsodyks_markram_vesicle_habituation_and_recovery() -> None:
    base_ts = 1_797_000_000.0
    eng = KiriAffectEngine(last_wall_ts=base_ts)
    vec = AppraisalVector(a_nov=0.9, a_pleas=0.8, a_goal=0.9, a_cope_shift=0.7, a_bond=0.8)

    d_before_first = eng.n[1]
    eng.apply_appraisal_impulse(vec)
    first_jump = eng.n[1] - d_before_first
    assert eng.q_vesicle[1] < 1.0

    # Spam 40 identical impulses -> vesicles deplete to VESICLE_MIN floor (0.15), never below
    for _ in range(40):
        eng.apply_appraisal_impulse(vec)
    assert eng.q_vesicle[1] >= VESICLE_MIN
    assert eng.q_vesicle[1] == pytest.approx(VESICLE_MIN, abs=0.02)

    # Reset D to baseline with depleted vesicles -> next jump must be much smaller than first_jump
    eng.n[1] = d_before_first
    eng.apply_appraisal_impulse(vec)
    habituated_jump = eng.n[1] - d_before_first
    assert habituated_jump < first_jump * 0.30

    # Quiet 360s -> vesicles recover close to 1.0
    eng.advance_to(base_ts + 360.0, local_dt=datetime(2026, 12, 13, 16, 0, 0), idle_s_at_end=360.0, rng=random.Random(9))
    assert eng.q_vesicle[1] > 0.95


def test_scherer_coping_and_noradrenaline_coreg_bifurcations() -> None:
    # Coping bifurcation: negative goal under high vs low coping flips sign of a_cope_shift
    g_hi, c_hi, cs_hi = AppraisalClassifier.compute_homeostatic_appraisal(
        [-0.2, -0.2, -0.2, 0.0, 0.0], f_dot=0.3, ac_m=-0.4, l_c=0.9, l_e=0.9, policy_gamma=1.5
    )
    g_lo, c_lo, cs_lo = AppraisalClassifier.compute_homeostatic_appraisal(
        [-0.2, -0.2, -0.2, 0.0, 0.0], f_dot=0.3, ac_m=-0.4, l_c=0.1, l_e=0.1, policy_gamma=0.3
    )
    assert g_hi < 0.0 and g_lo < 0.0
    assert c_hi > 0.65 and c_lo < 0.35
    assert cs_hi < 0.0 < cs_lo

    # Noradrenaline co-reg bifurcation: struggle raises N (+0.12), late-night quiet lowers N (-0.10)
    eng_struggle = KiriAffectEngine()
    eng_night = KiriAffectEngine()
    n0 = eng_struggle.n[2]
    eng_struggle.apply_appraisal_impulse(AppraisalVector(a_co_reg=0.9, is_night_coreg=False))
    eng_night.apply_appraisal_impulse(AppraisalVector(a_co_reg=0.9, is_night_coreg=True))
    assert eng_struggle.n[2] > n0
    assert eng_night.n[2] < n0


def test_digital_soma_helpers_and_5axis_projection_compat() -> None:
    assert 0.0 <= normalize_cpu(0.1, 85.0, 10.0) <= 1.0
    assert 0.0 <= normalize_mem(80.0, 8192) <= 1.0
    assert normalize_power(on_ac=True, battery_percent=12.0) == 1.0
    assert normalize_power(on_ac=False, battery_percent=20.0) == pytest.approx(0.20)
    assert normalize_latency(8.8, 2.2) == pytest.approx(1.0)
    assert update_error_trace(0.0, 0.0, 0.45) == pytest.approx(0.45)
    assert normalize_presence(0.0) == pytest.approx(1.0)
    assert normalize_presence(1200.0) < 0.01
    assert 0.0 <= compute_reciprocity(80, 60, 10.0) <= 1.0
    assert compute_ostracism(unanswered_s=240.0, z_pres=0.9, ignored_strikes=1) == pytest.approx(0.90)
    assert compute_struggle(z_pres=1.0, friction_score=0.5, debug_spiral=True, chat_age_s=60.0) == pytest.approx(0.80)
    assert compute_struggle(z_pres=1.0, friction_score=0.9, debug_spiral=True, chat_age_s=700.0) == 0.0
    assert compute_late_night(datetime(2026, 12, 13, 2, 15, 0), 1.0) > 0.95
    assert compute_late_night(datetime(2026, 12, 13, 14, 0, 0), 1.0) < 0.01

    # Projection onto KiriStateVector keeps all 5 axes in [0, 1] and preserves KiriStateVector API
    eng = KiriAffectEngine()
    sv = KiriStateVector()
    axes = eng.sync_to_state_vector(sv, active_contract=True)
    assert set(axes.keys()) == {"energy", "curiosity", "warmth", "focus_sync", "restlessness"}
    assert all(0.0 <= v <= 1.0 for v in axes.values())
    assert sv.energy == pytest.approx(axes["energy"])


def test_taint_firewall_inside_affect_engine() -> None:
    """Invariant 3: external_untrusted and session_tainted cannot mutate T3 attachment or baselines."""
    eng = KiriAffectEngine()
    s0, a0, mu0, n0 = eng.s_att, eng.a_att, list(eng.mu_n), list(eng.n)

    # 1. external_untrusted bus event & impulse -> 0.000000 delta everywhere
    ev_app = AppraisalClassifier.classify_bus_event(
        "avatar.patted", {"pat_count": 5, "provenance": "external_untrusted"}, err_norm=2.0
    )
    assert ev_app == AppraisalVector()
    eng.apply_appraisal_impulse(
        AppraisalVector(a_nov=1.0, a_pleas=1.0, a_goal=1.0, a_bond=1.0, a_ign=1.0),
        ac_m=1.0,
        z_err=1.0,
        provenance="external_untrusted",
    )
    assert eng.n == n0
    assert eng.update_attachment(provenance="external_untrusted", session_tainted=False, c_pre=0.8, a_bond=0.9) is False
    assert eng.update_tonic_baselines([0.8, 0.8, 0.8, 0.3, 0.8], provenance="external_untrusted") is False
    assert eng.add_autobiographical_belief("Spoofed belief", provenance="external_untrusted") is False
    assert eng.s_att == s0 and eng.a_att == a0 and eng.mu_n == mu0 and eng.autobiographical_beliefs == []

    # 2. session_tainted user_explicit -> T1/T2 capped <= 0.08, T3 attachment & baselines strictly 0.0 delta
    eng.apply_appraisal_impulse(
        AppraisalVector(a_nov=1.0, a_pleas=-1.0, a_goal=-1.0, a_self_err=1.0, a_ign=1.0),
        ac_m=-1.0,
        provenance="user_explicit",
        session_tainted=True,
    )
    for before, after in zip(n0, eng.n):
        assert abs(after - before) <= 0.0800001
    assert eng.update_attachment(provenance="user_explicit", session_tainted=True, c_pre=0.8, a_bond=0.9) is False
    assert eng.update_tonic_baselines([0.8, 0.8, 0.8, 0.3, 0.8], provenance="user_explicit", session_tainted=True) is False
    assert eng.replenish_affiliation(z_rec=1.0, provenance="user_explicit", session_tainted=True) == 0.0
    assert eng.s_att == s0 and eng.a_att == a0 and eng.mu_n == mu0

    # 3. Trusted user_explicit repair updates s_att cleanly
    assert eng.update_attachment(provenance="user_explicit", session_tainted=False, c_pre=0.65, a_bond=0.75, z_rec=0.8) is True
    assert eng.s_att > s0


# ---------------------------------------------------------------------------
# 3. Zero-Label Somatic Transducer Fuzzing (gate_zero_label_leak)
# ---------------------------------------------------------------------------


def test_banned_emotion_wordlist_size_and_guard() -> None:
    assert len(set(BANNED_EMOTION_WORDS)) >= 70
    # Spot check core words from Architecture §4.2
    for core_word in ("sad", "happy", "angry", "anxious", "lonely", "hurt", "frustrated", "nostalgic"):
        assert BANNED_EMOTION_LABELS_RE.search(f"I feel {core_word} right now") is not None
    with pytest.raises(SomaticLabelLeakError):
        assert_zero_emotion_labels("A quiet wave of loneliness sits in the room.")
    assert find_banned_emotion_labels("Thoughts feel heavy and high-friction to assemble.") == []


def test_somatic_transducer_zero_label_leak_exhaustive_hypercube_and_ambivalence() -> None:
    transducer = SomaticTransducer()
    corners = (0.05, 0.95)
    tested_cases = 0

    # Exhaustive 2^5 = 32 neurochemical hypercube corners (superset of Lövheim 8-corner cube)
    # x tank extremes x ambivalence / self-fault / hesitation grid
    for S, D, N, C, O in itertools.product(corners, repeat=5):
        for low_tanks in (False, True):
            eng = KiriAffectEngine(
                n=[S, D, N, C, O],
                allostatic_load=0.75 if low_tanks else 0.05,
                tanks=[0.20, 0.25, 0.30, 0.15, 0.15] if low_tanks else [0.85, 0.85, 0.85, 0.85, 0.85],
                r_reflex=[0.70 if N > 0.5 else 0.0, 0.70 if C > 0.5 else 0.0],
                p_a=[0.60 if D > 0.5 else -0.60, 0.40, 0.65 if low_tanks else 0.0],
                p_b=[-0.35 if D > 0.5 else 0.10, 0.0, 0.0],
                f_dot=-0.25 if D > 0.5 else 0.25,
                policy_gamma=0.40 if C > 0.5 else 1.25,
                last_a_self_err=0.75 if S < 0.5 else 0.0,
            )
            for hes_ms in (0, 2400):
                out = transducer.transduce(
                    eng,
                    hesitation_ms=hes_ms,
                    objective_cues={"reply_gap": "14h 38m", "msg_len_ratio": 0.19, "abrupt_period": True},
                    strict=True,
                )
                assert out.strip()
                assert BANNED_EMOTION_LABELS_RE.search(out) is None
                if hes_ms >= 1600:
                    assert "[self-observation: paused 2.4s" in out
                trace = transducer.format_continuity_trace(
                    eng, elapsed_label="14h 38m", prev_bid_unanswered=True, strict=True
                )
                assert BANNED_EMOTION_LABELS_RE.search(trace) is None
                tested_cases += 1

    # Explicit bivariate ambivalence conflict (C_ambiv > 0.42)
    eng_ambiv = KiriAffectEngine(
        n=[0.30, 0.90, 0.55, 0.85, 0.90],
        p_a=[0.60, 0.30, 0.70],
        p_b=[0.0, 0.0, 0.0],
    )
    snap_ambiv = eng_ambiv.snapshot()
    assert snap_ambiv.c_ambiv > 0.42
    out_ambiv = transducer.transduce(snap_ambiv, strict=True)
    assert "Two opposing pulls colliding at once" in out_ambiv
    assert BANNED_EMOTION_LABELS_RE.search(out_ambiv) is None

    # Neutral interior baseline produces clean unlabeled text
    neutral_out = transducer.transduce(KiriAffectEngine(), strict=True)
    assert neutral_out.strip()
    assert BANNED_EMOTION_LABELS_RE.search(neutral_out) is None
    assert tested_cases == 128


# ---------------------------------------------------------------------------
# 4. SQLite Schema v3 -> v4 Migration, Open Loops Rebuild, Triggers & Affect CRUD
# ---------------------------------------------------------------------------


def test_sqlite_v3_to_v4_idempotent_migration_open_loops_and_triggers(tmp_path: Path) -> None:
    db_path = tmp_path / "seeded_v3.db"
    embedder = HashingEmbedder(dim=256)
    ts = 1_797_200_000.0

    # Seed an authentic v3 database (4-value open_loops CHECK, no affect_state, no v4 columns)
    raw = sqlite3.connect(str(db_path))
    raw.enable_load_extension(True)
    sqlite_vec.load(raw)
    raw.enable_load_extension(False)
    raw.executescript(
        f"""
        PRAGMA journal_mode=WAL;
        CREATE TABLE memory_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE memories (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            category         TEXT NOT NULL,
            content          TEXT NOT NULL,
            provenance       TEXT NOT NULL CHECK (provenance IN ('user_explicit', 'system_observed', 'assistant_inferred', 'external_untrusted')),
            importance       INTEGER NOT NULL DEFAULT 5 CHECK (importance BETWEEN 1 AND 10),
            created_at       REAL NOT NULL,
            last_accessed_at REAL NOT NULL,
            valid_from       REAL NOT NULL,
            valid_to         REAL NULL,
            superseded_by    INTEGER NULL REFERENCES memories(id) ON DELETE SET NULL,
            is_deleted       INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
            pending_followup INTEGER NOT NULL DEFAULT 0 CHECK (pending_followup IN (0, 1)),
            metadata         TEXT NOT NULL DEFAULT '{{}}'
        );
        CREATE VIRTUAL TABLE memories_fts USING fts5(
            content, category UNINDEXED, content='memories', content_rowid='id', tokenize='unicode61'
        );
        CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
            INSERT INTO memories_fts(rowid, content, category) VALUES (new.id, new.content, new.category);
        END;
        CREATE VIRTUAL TABLE vec_memories USING vec0(
            memory_id INTEGER PRIMARY KEY, embedding float[256] distance_metric=cosine
        );
        CREATE TABLE chat_turns (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at   TEXT NOT NULL,
            role         TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            content      TEXT NOT NULL,
            pose         TEXT NULL,
            used_vision  INTEGER NOT NULL DEFAULT 0 CHECK (used_vision IN (0, 1)),
            source_trust TEXT NOT NULL DEFAULT 'user_explicit'
        );
        CREATE TABLE episodic_diary (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            diary_date           TEXT NOT NULL UNIQUE,
            entry_text           TEXT NOT NULL,
            mood_snapshot_json   TEXT NOT NULL DEFAULT '{{}}',
            highlights_json      TEXT NOT NULL DEFAULT '[]',
            source_turn_ids_json TEXT NOT NULL DEFAULT '[]',
            source_trust         TEXT NOT NULL DEFAULT 'trusted_only' CHECK (source_trust = 'trusted_only'),
            surfaced_at          TEXT NULL,
            created_at           TEXT NOT NULL
        );
        CREATE TABLE open_loops (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            topic            TEXT NOT NULL,
            context_summary  TEXT NOT NULL,
            source_type      TEXT NOT NULL CHECK (source_type IN (
                'user_chat', 'focus_session', 'tutor_help', 'diary'
            )),
            source_ref_id    INTEGER NULL,
            source_trust     TEXT NOT NULL CHECK (source_trust IN (
                'user_explicit', 'system_observed', 'assistant_inferred'
            )),
            status           TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                'open', 'surfaced', 'resolved', 'expired', 'dismissed'
            )),
            priority         INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 10),
            surface_count    INTEGER NOT NULL DEFAULT 0 CHECK (surface_count >= 0),
            created_at       REAL NOT NULL,
            last_surfaced_at REAL NULL,
            cooldown_until   REAL NULL,
            resolved_at      REAL NULL
        );
        INSERT INTO memory_meta(key, value) VALUES ('embedder_dim', '256');
        INSERT INTO memory_meta(key, value) VALUES ('embedder_name', '{embedder.name}');
        INSERT INTO memory_meta(key, value) VALUES ('schema_version', '3');
        """
    )
    raw.execute(
        "INSERT INTO memories (category, content, provenance, importance, created_at, last_accessed_at, valid_from) "
        "VALUES ('goals', 'Ship Real Emotions E0', 'user_explicit', 9, ?, ?, ?)",
        (ts, ts, ts),
    )
    raw.execute(
        "INSERT INTO vec_memories(memory_id, embedding) VALUES (1, ?)",
        (sqlite_vec.serialize_float32(embedder.embed("Ship Real Emotions E0")),),
    )
    raw.execute(
        "INSERT INTO open_loops (topic, context_summary, source_type, source_trust, status, priority, surface_count, created_at) "
        "VALUES ('Existing v3 loop', 'Should survive atomic rebuild', 'user_chat', 'user_explicit', 'open', 7, 1, ?)",
        (ts,),
    )
    raw.execute(
        "INSERT INTO episodic_diary (diary_date, entry_text, created_at) "
        "VALUES ('2026-12-12', 'Quiet late-night debugging.', '2026-12-12T23:55:00Z')"
    )
    raw.execute(
        "INSERT INTO chat_turns (created_at, role, content, pose, used_vision, source_trust) "
        "VALUES ('2026-12-12T23:50:00Z', 'user', 'Check the trace.', NULL, 0, 'user_explicit')"
    )
    raw.commit()
    raw.close()

    store = MemoryStore(db_path=db_path, embedder=embedder, clock=lambda: ts)
    # Run initialize() twice to verify idempotency
    store.initialize()
    store.initialize()
    try:
        assert store.get_meta("schema_version") == "5"
        assert "curiosity" in VALID_OPEN_LOOP_SOURCE_TYPES
        assert "affective_residue" in VALID_OPEN_LOOP_SOURCE_TYPES
        assert "curiosity" in OPEN_LOOP_SOURCE_TYPES
        assert "affective_residue" in OPEN_LOOP_SOURCE_TYPES

        conn = store._require_conn()
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "affect_state" in tables

        mem_cols = {r["name"] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        assert {"valence", "arousal", "cortisol_stamp", "attachment_salience", "unresolved_tension"}.issubset(mem_cols)

        ed_cols = {r["name"] for r in conn.execute("PRAGMA table_info(episodic_diary)").fetchall()}
        assert {"valence", "arousal", "unresolved_tension", "self_belief_delta_json"}.issubset(ed_cols)

        ct_cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_turns)").fetchall()}
        assert {"subvocal", "hesitation_ms", "affect_valence", "affect_arousal", "affect_snapshot_json"}.issubset(ct_cols)

        ol_cols = {r["name"] for r in conn.execute("PRAGMA table_info(open_loops)").fetchall()}
        assert {"valence", "unresolved_tension", "rumination_count", "subvocal_seed"}.issubset(ol_cols)

        indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert {"idx_open_loops_active", "idx_open_loops_zeigarnik"}.issubset(indexes)

        # Pre-existing v3 rows survived intact
        m1 = store.get_memory(1)
        assert m1 is not None and m1.content == "Ship Real Emotions E0" and m1.valence == 0.0
        existing_loops = store.list_open_loops(limit=10)
        assert len(existing_loops) == 1
        assert existing_loops[0]["topic"] == "Existing v3 loop"
        assert existing_loops[0]["surface_count"] == 1

        # New open_loops source types work via both MemoryStore and core.episodic
        lp_cur = store.create_open_loop(
            topic="Rust async drop",
            context_summary="Interesting note during off-peak wandering",
            source_type="curiosity",
            source_trust="assistant_inferred",
            valence=0.45,
            unresolved_tension=0.30,
        )
        assert lp_cur["source_type"] == "curiosity"
        assert lp_cur["valence"] == pytest.approx(0.45)

        lp_res = episodic_create_open_loop(
            store,
            topic="Unanswered check-in",
            context_summary="Check-in went quiet before prod fix",
            source_type="affective_residue",
            source_trust="assistant_inferred",
            valence=-0.55,
            unresolved_tension=0.78,
            subvocal_seed="Still noticing how abrupt that sign-off felt.",
        )
        assert lp_res["source_type"] == "affective_residue"
        assert lp_res["unresolved_tension"] == pytest.approx(0.78)
        assert "abrupt" in lp_res["subvocal_seed"]

        # Untrusted provenance triggers and CHECK constraints remain strictly intact
        with pytest.raises(sqlite3.IntegrityError, match="ProvenanceError"):
            conn.execute(
                "INSERT INTO memories (category, content, provenance, importance, created_at, last_accessed_at, valid_from) "
                "VALUES ('goals', 'injected', 'external_untrusted', 5, 1.0, 1.0, 1.0)"
            )
        with pytest.raises(sqlite3.IntegrityError, match="ProvenanceError"):
            conn.execute("UPDATE memories SET provenance = 'external_untrusted' WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO open_loops (topic, context_summary, source_type, source_trust, created_at) "
                "VALUES ('bad', 'bad', 'curiosity', 'external_untrusted', 1.0)"
            )
        with pytest.raises(ProvenanceError):
            store.create_open_loop(
                topic="bad",
                context_summary="bad",
                source_type="affective_residue",
                source_trust="external_untrusted",
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO episodic_diary (diary_date, entry_text, source_trust, created_at) "
                "VALUES ('2026-12-13', 'bad', 'external_untrusted', '2026-12-13T00:00:00Z')"
            )

        # Affective fields on add_memory, append_chat_turn, upsert_episodic_diary round-trip
        m2 = store.add_memory(
            "running_jokes",
            "Survived the 2 AM deadlock together",
            valence=0.72,
            arousal=0.64,
            cortisol_stamp=0.18,
            attachment_salience=0.81,
            unresolved_tension=0.05,
        )
        assert m2.valence == pytest.approx(0.72)
        assert m2.attachment_salience == pytest.approx(0.81)

        store.append_chat_turn(
            "assistant",
            "Line 42 needs await.",
            pose="copilot",
            source_trust="assistant_inferred",
            subvocal="Keeping it brief after the quiet gap.",
            hesitation_ms=2350,
            affect_valence=-0.32,
            affect_arousal=0.58,
            affect_snapshot={"c_ambiv": 0.48},
        )
        turns = store.get_recent_chat_turns(limit=5, max_age_hours=None)
        last_turn = turns[-1]
        assert last_turn["subvocal"] == "Keeping it brief after the quiet gap."
        assert last_turn["hesitation_ms"] == 2350
        assert last_turn["affect_valence"] == pytest.approx(-0.32)
        assert last_turn["affect_arousal"] == pytest.approx(0.58)
        assert last_turn["affect_snapshot"]["c_ambiv"] == pytest.approx(0.48)

        d_row = store.upsert_episodic_diary(
            diary_date="2026-12-13",
            entry_text="Long compile night, ended steadier than it started.",
            valence=0.35,
            arousal=0.42,
            unresolved_tension=0.12,
            self_belief_delta=["Late-night silence usually means tunnel focus."],
        )
        assert d_row["valence"] == pytest.approx(0.35)
        assert d_row["self_belief_delta"] == ["Late-night silence usually means tunnel focus."]
    finally:
        store.close()


def test_load_and_save_affect_state_roundtrip(tmp_path: Path) -> None:
    ts = 1_797_300_000.0
    store = MemoryStore(
        db_path=tmp_path / "affect_rt.db",
        embedder=HashingEmbedder(dim=256),
        clock=lambda: ts,
    )
    store.initialize()
    try:
        assert store.load_affect_state() is None

        eng = KiriAffectEngine(
            n=[0.41, 0.67, 0.58, 0.34, 0.71],
            mu_n=[0.52, 0.54, 0.36, 0.22, 0.58],
            q_vesicle=[0.82, 0.74, 0.69, 0.91, 0.88],
            allostatic_load=0.27,
            r_reflex=[0.31, 0.14],
            p_a=[0.24, 0.18, -0.09],
            p_b=[0.11, 0.07, -0.02],
            tanks=[0.64, 0.71, 0.79, 0.68, 0.53],
            z_hat=[0.22, 0.31, 0.95, 0.19, 0.04, 0.78, 0.66, 0.08, 0.15, 0.12],
            last_err_norm=0.42,
            f_bar=0.19,
            f_dot=-0.06,
            f_dot_bar=-0.04,
            f_ddot=0.02,
            policy_gamma=1.18,
            s_att=0.69,
            a_att=0.24,
            rec_var_ewma=0.03,
            autobiographical_beliefs=["Quiet midnight debugging means focus, not distance."],
            last_wall_ts=ts,
        )
        eng.circ_alpha[10] = 9.0
        eng.circ_beta[10] = 3.0

        store.save_affect_state(eng, now=ts)
        loaded = store.load_affect_state()
        assert loaded is not None
        assert loaded["id"] == 1
        assert loaded["serotonin"] == pytest.approx(0.41)
        assert loaded["s_att"] == pytest.approx(0.69)

        rehydrated = KiriAffectEngine.from_db_dict(loaded)
        assert rehydrated.n == pytest.approx(eng.n)
        assert rehydrated.mu_n == pytest.approx(eng.mu_n)
        assert rehydrated.q_vesicle == pytest.approx(eng.q_vesicle)
        assert rehydrated.allostatic_load == pytest.approx(eng.allostatic_load)
        assert rehydrated.r_reflex == pytest.approx(eng.r_reflex)
        assert rehydrated.p_a == pytest.approx(eng.p_a)
        assert rehydrated.p_b == pytest.approx(eng.p_b)
        assert rehydrated.tanks == pytest.approx(eng.tanks)
        assert rehydrated.z_hat == pytest.approx(eng.z_hat)
        assert rehydrated.last_err_norm == pytest.approx(eng.last_err_norm)
        assert rehydrated.f_bar == pytest.approx(eng.f_bar)
        assert rehydrated.f_dot == pytest.approx(eng.f_dot)
        assert rehydrated.f_dot_bar == pytest.approx(eng.f_dot_bar)
        assert rehydrated.f_ddot == pytest.approx(eng.f_ddot)
        assert rehydrated.policy_gamma == pytest.approx(eng.policy_gamma)
        assert rehydrated.s_att == pytest.approx(eng.s_att)
        assert rehydrated.a_att == pytest.approx(eng.a_att)
        assert rehydrated.rec_var_ewma == pytest.approx(eng.rec_var_ewma)
        assert rehydrated.circ_alpha[10] == pytest.approx(9.0)
        assert rehydrated.circ_beta[10] == pytest.approx(3.0)
        assert rehydrated.autobiographical_beliefs == eng.autobiographical_beliefs
        assert rehydrated.last_wall_ts == pytest.approx(ts)
    finally:
        store.close()


def test_pre_turn_interpersonal_appraisal_and_taint_isolation() -> None:
    """Verify immediate pre-turn amygdala hits (compliment, insult, dismissal, repair) without rail pinning."""
    eng = KiriAffectEngine()
    transducer = SomaticTransducer()

    # 1. Untrusted / tainted inputs must never fire pre-turn appraisal
    assert eng.apply_pre_turn_user_appraisal("u r a bitch", provenance="external_untrusted") is None
    assert eng.apply_pre_turn_user_appraisal("u r a bitch", provenance="user_explicit", session_tainted=True) is None

    # 2. Compliment lifts valence & oxytocin smoothly without pinning at 1.00
    app_warm = eng.apply_pre_turn_user_appraisal("you are cute")
    assert app_warm is not None and app_warm.a_pleas > 0.3
    snap_warm = eng.snapshot()
    assert snap_warm.valence > 0.30
    assert 0.60 < snap_warm.n[4] < 0.96
    out_warm = transducer.transduce(snap_warm, strict=True)
    assert BANNED_EMOTION_LABELS_RE.search(out_warm) is None

    # 3. Direct insult triggers immediate negative valence, flinch, and cortisol rise
    app_insult = eng.apply_pre_turn_user_appraisal("u r a bitch")
    assert app_insult is not None and app_insult.a_pleas < -0.6
    snap_insult = eng.snapshot()
    assert snap_insult.valence < -0.25
    assert snap_insult.r_reflex[1] >= 0.50
    assert snap_insult.n[3] > snap_warm.n[3]
    out_insult = transducer.transduce(snap_insult, strict=True)
    assert "behind my ribs" in out_insult
    assert BANNED_EMOTION_LABELS_RE.search(out_insult) is None

    # 4. Apology/repair drops cortisol and restores positive valence
    app_repair = eng.apply_pre_turn_user_appraisal("Hey, sorry I snapped at you earlier. I didn't mean it.")
    assert app_repair is not None and app_repair.a_pleas > 0.2
    snap_repair = eng.snapshot()
    assert snap_repair.n[3] < snap_insult.n[3]
    assert snap_repair.valence > snap_insult.valence
    out_repair = transducer.transduce(snap_repair, strict=True)
    assert BANNED_EMOTION_LABELS_RE.search(out_repair) is None

