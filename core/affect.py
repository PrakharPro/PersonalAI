from __future__ import annotations

import json
import math
import random
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

LN2: Final[float] = math.log(2.0)
MACRO_STEP_S: Final[float] = 900.0          # 15-min circadian macro-step across multi-hour sleep
DORMANT_STEP_S: Final[float] = 14400.0      # 4-hr analytical step when fully dormant (dormant == 1.0, zero circadian coupling)
MAX_MACRO_WINDOW_S: Final[float] = 86400.0  # Exact closed-form jump beyond 24h (<= 97 slices max)
DORMANCY_ONSET_S: Final[float] = 14400.0    # 4h user absence -> parasympathetic conservation
DORMANCY_FULL_S: Final[float] = 18000.0     # 5h user absence -> dormant == 1.0

# Precomputed exponentials for the common 900s circadian macro-step
_E900_T0_0: Final[float] = math.exp(-MACRO_STEP_S / 5.0)
_E900_T0_1: Final[float] = math.exp(-MACRO_STEP_S / 6.0)
_E900_EA: Final[float] = math.exp(-MACRO_STEP_S / 45.0)
_E900_EB: Final[float] = math.exp(-MACRO_STEP_S / 240.0)
_E900_ERR: Final[float] = math.exp(-MACRO_STEP_S / 180.0)
_E900_VES: Final[float] = math.exp(-MACRO_STEP_S / 90.0)
_E900_GAM: Final[float] = math.exp(-MACRO_STEP_S / 1800.0)
_E900_ATT1: Final[float] = math.exp(-MACRO_STEP_S / 15.0)
_E900_ATT2: Final[float] = math.exp(-MACRO_STEP_S / 30.0)
_E900_SE: Final[float] = math.exp(-MACRO_STEP_S / 300.0)
_R_L_DN_AWAKE: Final[float] = LN2 / 43200.0
_R_L_DN_SLEEP: Final[float] = _R_L_DN_AWAKE * 2.5
_R_UP_C: Final[float] = 0.68 / 14400.0
_R_DN_C_BASE: Final[float] = 0.32 / 14400.0

# Rows: [S, D, N, C, O]; Cols: [nov, pleas, goal, cope_shift, self_err, bond, ign, co_reg]
W_APP_BASE: Final[tuple[tuple[float, ...], ...]] = (
    (-0.04, +0.10, +0.14, +0.12, -0.22, +0.12, -0.16, +0.10),  # S (Serotonin)
    (+0.12, +0.12, +0.24, +0.15, -0.18, +0.14, -0.14, +0.08),  # D (Dopamine)
    (+0.28, -0.04, -0.12, +0.14, +0.12, -0.08, +0.18, +0.12),  # N (col 7 bifurcates: +0.12 struggle vs -0.10 night)
    (+0.08, -0.08, -0.18, -0.14, +0.16, -0.12, +0.24, -0.15),  # C (Cortisol)
    ( 0.00, +0.06, +0.04,  0.00, -0.05, +0.25, -0.20, +0.28),  # O (Oxytocin)
)
HALF_LIVES_S: Final[tuple[float, ...]] = (2700.0, 900.0, 480.0, 3900.0, 1080.0)  # S, D, N, C, O
BASE_THETAS: Final[tuple[float, ...]] = tuple(LN2 / hl for hl in HALF_LIVES_S)
SIGMAS: Final[tuple[float, ...]] = (0.0012, 0.0020, 0.0025, 0.0010, 0.0010)

# 10D interoceptive channels: [cpu, mem, pwr, lat, err, pres, rec, ign, struggle, night]
INTEROCEPTIVE_CHANNELS: Final[tuple[str, ...]] = (
    "cpu",
    "mem",
    "pwr",
    "lat",
    "err",
    "pres",
    "rec",
    "ign",
    "struggle",
    "night",
)
INTEROCEPTIVE_TAUS: Final[tuple[float, ...]] = (
    30.0, 45.0, 300.0, 20.0, 60.0, 600.0, 120.0, 90.0, 180.0, 900.0
)
INTEROCEPTIVE_PI_0: Final[tuple[float, ...]] = (
    0.4, 0.4, 0.5, 0.6, 1.1, 0.8, 0.9, 1.3, 0.7, 0.5
)
HOME_DRIVE_LAMBDAS: Final[tuple[float, ...]] = (0.8, 1.0, 1.1, 1.2, 0.6)

DEFAULT_NEURO: Final[tuple[float, ...]] = (0.55, 0.50, 0.35, 0.20, 0.50)
DEFAULT_VESICLES: Final[tuple[float, ...]] = (1.0, 1.0, 1.0, 1.0, 1.0)
DEFAULT_TANKS: Final[tuple[float, ...]] = (0.78, 0.75, 0.72, 0.72, 0.60)
DEFAULT_Z_HAT: Final[tuple[float, ...]] = (
    0.10, 0.10, 1.00, 0.15, 0.00, 0.50, 0.50, 0.00, 0.00, 0.00
)
DEFAULT_REFLEX: Final[tuple[float, ...]] = (0.0, 0.0)
DEFAULT_PHASIC: Final[tuple[float, ...]] = (0.0, 0.0, 0.0)

TAINTED_MAX_DELTA: Final[float] = 0.08
VESICLE_MIN: Final[float] = 0.15
ETA_ATT: Final[float] = 0.015
MAX_AUTOBIOGRAPHICAL_BELIEFS: Final[int] = 12

_HOSTILITY_RE = re.compile(
    r"\b(?:bitch|bitches|fuck\s+(?:you|off)|f\*\*k\s+(?:you|off)|stfu|"
    r"shut\s+the\s+fuck\s+up|idiot|stupid|useless|pathetic|trash|dumbass|"
    r"hate\s+you|you\s+suck|u\s+suck|ur\s+annoying|you're\s+annoying|"
    r"you\s+are\s+annoying|screw\s+you|go\s+to\s+hell|worthless|"
    r"wtf\s+is\s+wrong\s+with\s+you|u\s+r\s+a\s+bitch|you\s+are\s+a\s+bitch)\b",
    flags=re.IGNORECASE,
)
_DISMISSAL_RE = re.compile(
    r"\b(?:shut\s+up|stop\s+talking|leave\s+me\s+alone|never\s*mind|forget\s+it|"
    r"go\s+away|be\s+quiet|not\s+now|whatever|don't\s+care|dont\s+care|drop\s+it)\b",
    flags=re.IGNORECASE,
)
_AFFECTION_RE = re.compile(
    r"\b(?:you\s+are\s+cute|you're\s+cute|ur\s+cute|u\s+r\s+cute|"
    r"love\s+you|love\s+u|miss\s+you|missed\s+you|miss\s+u|"
    r"like\s+you|glad\s+you're\s+(?:around|here)|glad\s+u\s+r\s+(?:around|here)|"
    r"you're\s+sweet|you\s+are\s+sweet|adorable|my\s+favorite|proud\s+of\s+you|"
    r"mean\s+a\s+lot|appreciate\s+you|care\s+about\s+you|good\s+to\s+see\s+you|"
    r"my\s+girl|bestie|sticking\s+with\s+me)\b",
    flags=re.IGNORECASE,
)
_VULNERABILITY_RE = re.compile(
    r"\b(?:rough\s+morning|rough\s+day|hard\s+day|bad\s+day|overwhelmed|"
    r"exhausted|burned\s+out|burnt\s+out|stressed\s+out|feeling\s+down|"
    r"lonely|sort\s+my\s+head\s+out|falling\s+apart|can't\s+focus|cant\s+focus)\b",
    flags=re.IGNORECASE,
)
_REPAIR_RE = re.compile(
    r"\b(?:i'm\s+sorry|im\s+sorry|sorry\s+i|sorry\s+about|sorry\s+for|my\s+bad|"
    r"didn't\s+mean\s+(?:that|to)|didnt\s+mean\s+(?:that|to)|shouldn't\s+have|"
    r"shouldnt\s+have|apologize|forgive\s+me|came\s+out\s+wrong|didn't\s+mean\s+it)\b",
    flags=re.IGNORECASE,
)
_WARM_ACK_RE = re.compile(
    r"\b(?:thanks|thank\s+you|thx|appreciate|nice\s+catch|saved\s+me|awesome|"
    r"brilliant|you\s+rock|helpful|good\s+call|nail(?:ed)?\s+it|love\s+that|"
    r"fixed\s+it|it\s+works|green\s+again|we\s+did\s+it|finally\s+worked|phew)\b",
    flags=re.IGNORECASE,
)
_CORRECTION_RE = re.compile(
    r"\b(?:that's\s+wrong|thats\s+wrong|you\s+were\s+wrong|nope,?\s+that|"
    r"actually\s+no|you\s+missed|wrong\s+line|didn't\s+work|didnt\s+work|broke\s+it)\b",
    flags=re.IGNORECASE,
)


def _clamp(x: Any, lo: float = 0.0, hi: float = 1.0, *, default: float | None = None) -> float:
    fallback = lo if default is None else default
    if isinstance(x, bool):
        return fallback
    try:
        val = float(x)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(val):
        return fallback
    return lo if val < lo else (hi if val > hi else val)


def _sigmoid(x: float) -> float:
    if not math.isfinite(x):
        return 0.5
    if x >= 35.0:
        return 1.0
    if x <= -35.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-x))


def _bernoulli_ou_step(
    n_val: float,
    mu_eff: float,
    theta: float,
    beta_cubic: float,
    sigma: float,
    h: float,
    rng: random.Random | None,
    dormant_frac: float,
) -> float:
    """Exact closed-form solution to dy/dt = -theta*y - beta_cubic*y^3 + bounded OU noise for any h >= 0."""
    cur = _clamp(n_val, 0.0, 1.0)
    if not math.isfinite(h) or h <= 0.0:
        return cur
    mu = _clamp(mu_eff, 0.0, 1.0)
    th = max(_clamp(theta, 0.0, 1e6, default=1e-9), 1e-9)
    beta = max(0.0, _clamp(beta_cubic, 0.0, 1e6, default=0.0))
    dorm = _clamp(dormant_frac, 0.0, 1.0)

    y0 = cur - mu
    exp_1 = math.exp(-min(700.0, th * h))
    exp_2 = exp_1 * exp_1
    denom = math.sqrt(1.0 + (beta / th) * (y0 * y0) * (1.0 - exp_2))
    y_det = (y0 * exp_1) / denom
    noise = 0.0
    if sigma > 0.0 and dorm < 0.95 and rng is not None:
        ou_std = sigma * math.sqrt(max(0.0, (1.0 - exp_2) / (2.0 * th))) * (1.0 - dorm)
        if ou_std > 0.0:
            noise = rng.gauss(0.0, ou_std)
    return _clamp(mu + y_det + noise, 0.0, 1.0)


def _linear_tank_step(val: float, r_up: float, r_down: float, h: float) -> float:
    """Exact closed-form solution to dl/dt = r_up*(1 - l) - r_down*l for any h >= 0."""
    cur = _clamp(val, 0.0, 1.0)
    if not math.isfinite(h) or h <= 0.0:
        return cur
    up = max(0.0, _clamp(r_up, 0.0, 1e6, default=0.0))
    dn = max(0.0, _clamp(r_down, 0.0, 1e6, default=0.0))
    total = up + dn
    if total <= 1e-12:
        return cur
    target = up / total
    return _clamp(target + (cur - target) * math.exp(-min(700.0, total * h)), 0.0, 1.0)


# ---------------------------------------------------------------------------
# 11D Digital Soma Normalization Helpers (§3.1)
# ---------------------------------------------------------------------------


def normalize_cpu(prev_z_cpu: float, cpu_percent: float, dt_s: float) -> float:
    """EWMA (tau = 15s) of cpu_percent / 100.0."""
    target = _clamp(cpu_percent / 100.0, 0.0, 1.0)
    dt = max(0.0, _clamp(dt_s, 0.0, 1e9, default=0.0))
    alpha = 1.0 - math.exp(-min(700.0, dt / 15.0))
    return _clamp(_clamp(prev_z_cpu, 0.0, 1.0) + alpha * (target - _clamp(prev_z_cpu, 0.0, 1.0)), 0.0, 1.0)


def normalize_mem(mem_percent: float, prompt_tokens: int = 0) -> float:
    """clamp(0.6 * (mem% - 50) / 45 + 0.4 * (p_tok / 16384), 0, 1)."""
    mem_term = 0.6 * ((_clamp(mem_percent, 0.0, 100.0) - 50.0) / 45.0)
    tok_term = 0.4 * (max(0.0, float(prompt_tokens)) / 16384.0)
    return _clamp(mem_term + tok_term, 0.0, 1.0)


def normalize_power(*, on_ac: bool, battery_percent: float = 100.0) -> float:
    """1.0 if on_ac else clamp(battery_percent / 100, 0, 1)."""
    if on_ac:
        return 1.0
    return _clamp(battery_percent / 100.0, 0.0, 1.0)


def normalize_latency(req_s: float, ewma_lat_s: float = 2.2) -> float:
    """clamp((t_req - tau_bar) / (3 * tau_bar), 0, 1)."""
    base = max(0.1, _clamp(ewma_lat_s, 0.1, 120.0, default=2.2))
    req = max(0.0, _clamp(req_s, 0.0, 600.0, default=base))
    return _clamp((req - base) / (3.0 * base), 0.0, 1.0)


def update_error_trace(prev_z_err: float, dt_s: float, delta_e: float = 0.0) -> float:
    """Exponential trace (tau = 60s): min(1, z_err * exp(-dt/60) + delta_e)."""
    prev = _clamp(prev_z_err, 0.0, 1.0)
    dt = max(0.0, _clamp(dt_s, 0.0, 1e9, default=0.0))
    de = _clamp(delta_e, 0.0, 1.0)
    return _clamp(prev * math.exp(-min(700.0, dt / 60.0)) + de, 0.0, 1.0)


def normalize_presence(idle_s: float) -> float:
    """exp(-idle_s / 240.0)."""
    idle = max(0.0, _clamp(idle_s, 0.0, 1e9, default=0.0))
    return math.exp(-min(50.0, idle / 240.0))


def compute_reciprocity(user_len: int, kiri_len: int, reply_latency_s: float) -> float:
    """sigmoid(ln((len(u)+12) / (0.6*len(k)+12))) * exp(-max(0, dt_reply - 15) / 180)."""
    u_len = max(0, int(user_len))
    k_len = max(0, int(kiri_len))
    lat = max(0.0, _clamp(reply_latency_s, 0.0, 1e9, default=0.0))
    ratio = (u_len + 12.0) / (0.6 * k_len + 12.0)
    sync_term = _sigmoid(math.log(max(1e-6, ratio)))
    latency_decay = math.exp(-min(50.0, max(0.0, lat - 15.0) / 180.0))
    return _clamp(sync_term * latency_decay, 0.0, 1.0)


def compute_ostracism(*, unanswered_s: float, z_pres: float, ignored_strikes: int = 0) -> float:
    """clamp(0.55 * I[unanswered > 180s & z_pres > 0.6] + 0.35 * ignored_strikes, 0, 1)."""
    unans = 1.0 if (float(unanswered_s) > 180.0 and _clamp(z_pres, 0.0, 1.0) > 0.6) else 0.0
    strikes = max(0, int(ignored_strikes))
    return _clamp(0.55 * unans + 0.35 * strikes, 0.0, 1.0)


def compute_struggle(
    *,
    z_pres: float,
    friction_score: float = 0.0,
    debug_spiral: bool = False,
    chat_age_s: float = 0.0,
) -> float:
    """z_pres * clamp(max(friction_score, 0.8 * I_spiral), 0, 1) * I[chat_age < 600s]."""
    if float(chat_age_s) >= 600.0:
        return 0.0
    intensity = _clamp(max(_clamp(friction_score, 0.0, 1.0), 0.8 if debug_spiral else 0.0), 0.0, 1.0)
    return _clamp(_clamp(z_pres, 0.0, 1.0) * intensity, 0.0, 1.0)


def compute_late_night(local_dt: datetime, z_pres: float) -> float:
    """z_pres * exp(-(((phi - 2.2 + 12) % 24 - 12)^2) / (2 * 1.7^2)), peaks 00:30-03:50."""
    phi = float(local_dt.hour) + float(local_dt.minute) / 60.0 + float(local_dt.second) / 3600.0
    wrapped = ((phi - 2.2 + 12.0) % 24.0) - 12.0
    gauss = math.exp(-(wrapped * wrapped) / (2.0 * 1.7 * 1.7))
    return _clamp(_clamp(z_pres, 0.0, 1.0) * gauss, 0.0, 1.0)


# ---------------------------------------------------------------------------
# 3-Tier Scherer CPM + OCC Appraisal Classifier (§3.3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AppraisalVector:
    """8D Scherer CPM + OCC appraisal vector driving the 5x8 neurochemical impulse matrix."""

    a_nov: float = 0.0
    a_pleas: float = 0.0
    a_goal: float = 0.0
    a_cope_shift: float = 0.0
    a_self_err: float = 0.0
    a_bond: float = 0.0
    a_ign: float = 0.0
    a_co_reg: float = 0.0
    is_night_coreg: bool = False

    def as_tuple(self) -> tuple[float, float, float, float, float, float, float, float]:
        return (
            _clamp(self.a_nov, 0.0, 1.0),
            _clamp(self.a_pleas, -1.0, 1.0),
            _clamp(self.a_goal, -1.0, 1.0),
            _clamp(self.a_cope_shift, -1.0, 1.0),
            _clamp(self.a_self_err, 0.0, 1.0),
            _clamp(self.a_bond, 0.0, 1.0),
            _clamp(self.a_ign, 0.0, 1.0),
            _clamp(self.a_co_reg, 0.0, 1.0),
        )


class AppraisalClassifier:
    """Zero-LLM-call 3-tier Scherer CPM + OCC appraisal classifier with provenance enforcement."""

    @staticmethod
    def classify_bus_event(
        topic: str,
        payload: Mapping[str, Any] | None = None,
        *,
        err_norm: float = 0.0,
        provenance: str = "system_observed",
    ) -> AppraisalVector:
        """Tier A — Subcortical fast checks (~0.05 ms) on incoming EventBus events."""
        prov = str(provenance or "system_observed").strip().lower()
        p = payload if isinstance(payload, Mapping) else {}
        if str(p.get("provenance", "")).strip().lower() == "external_untrusted":
            prov = "external_untrusted"
        if prov == "external_untrusted":
            # Invariant 3: external_untrusted events never inject valence/bond/startle text impulses
            return AppraisalVector()

        t = str(topic or "").strip().lower()
        idle_resumed_flag = 0.0
        if t == "sense.idle.resumed":
            raw_idle = p.get("was_idle", p.get("idle_seconds", p.get("duration_s", 0.0)))
            if not isinstance(raw_idle, bool):
                try:
                    if float(raw_idle) > 1800.0:
                        idle_resumed_flag = 1.0
                except (TypeError, ValueError):
                    idle_resumed_flag = 0.0

        a_nov = math.tanh(0.6 * max(0.0, _clamp(err_norm, 0.0, 10.0, default=0.0)) + 0.5 * idle_resumed_flag)
        a_pleas = 0.0
        a_self_err = 0.0
        a_goal = 0.0
        a_co_reg = 0.0

        if t in ("avatar.patted", "sense.avatar.patted"):
            raw_pats = p.get("pat_count", 1)
            pats = 0 if isinstance(raw_pats, bool) else int(raw_pats or 0)
            if pats >= 1:
                a_pleas = 0.45
                a_goal = 0.25
        elif t in ("sense.avatar.poked", "avatar.poked"):
            raw_pokes = p.get("poke_count", 1)
            pokes = 1 if isinstance(raw_pokes, bool) else int(raw_pokes or 0)
            if pokes >= 3:
                a_pleas = -0.35
                a_goal = -0.25
            elif pokes >= 1:
                a_pleas = 0.18
        elif t in ("sense.avatar.touched", "avatar.touched"):
            gesture = str(p.get("gesture", "pat") or "pat").strip().lower()
            if gesture == "tickle":
                a_pleas = 0.50
                a_nov = max(a_nov, 0.35)
                a_goal = 0.15
            elif gesture in ("pat", "tap"):
                a_pleas = 0.40
                a_goal = 0.20
            elif gesture in ("bonk", "poke"):
                a_pleas = -0.22
                a_nov = max(a_nov, 0.40)
        elif t == "state.contract.cleared":
            if bool(p.get("completed", False)):
                a_pleas = 0.55
                a_goal = 0.50
            else:
                a_pleas = -0.25
                a_goal = -0.25
        elif t in ("sense.power.ac_restored", "sense.power.recovered", "sense.battery.ac_restored") or (
            t == "sense.power.ac_changed" and bool(p.get("on_ac", False))
        ):
            a_pleas = 0.30
            a_goal = 0.25
        elif t in ("sense.power.low_battery", "sense.battery.low"):
            a_pleas = -0.25
            a_goal = -0.25
        elif t in ("sense.system.high_load", "sense.system_load.high"):
            a_pleas = -0.15
            a_goal = -0.15
        elif t in ("sense.work.debug_spiral", "rule.debug_spiral"):
            a_co_reg = 0.70
            a_goal = -0.10
        elif t in ("runtime.error", "brain.degraded_offline", "rsi.rollback", "tool.failed"):
            a_pleas = -0.50
            a_goal = -0.50
            a_self_err = 0.50

        return AppraisalVector(
            a_nov=_clamp(a_nov, 0.0, 1.0),
            a_pleas=_clamp(a_pleas, -1.0, 1.0),
            a_goal=_clamp(a_goal, -1.0, 1.0),
            a_self_err=_clamp(a_self_err, 0.0, 1.0),
            a_co_reg=_clamp(a_co_reg, 0.0, 1.0),
        )

    @staticmethod
    def compute_homeostatic_appraisal(
        delta_tanks: Sequence[float],
        *,
        f_dot: float,
        ac_m: float,
        l_c: float,
        l_e: float,
        policy_gamma: float,
    ) -> tuple[float, float, float]:
        """Tier B — Homeostatic implication & coping potential -> (a_goal, a_cope, a_cope_shift)."""
        weighted_dl = 0.0
        for w, dl in zip(HOME_DRIVE_LAMBDAS, delta_tanks):
            weighted_dl += w * _clamp(dl, -1.0, 1.0, default=0.0)
        a_goal = math.tanh(
            2.2 * weighted_dl
            - 1.5 * _clamp(f_dot, -2.0, 2.0, default=0.0)
            + 0.6 * _clamp(ac_m, -1.0, 1.0, default=0.0)
        )
        gamma_norm = (_clamp(policy_gamma, 0.20, 2.00, default=1.0) - 0.20) / 1.80
        a_cope = _clamp(
            0.40 * _clamp(l_c, 0.0, 1.0, default=0.72)
            + 0.25 * _clamp(l_e, 0.0, 1.0, default=0.78)
            + 0.35 * gamma_norm,
            0.0,
            1.0,
        )
        a_cope_shift = _clamp(a_goal * (2.0 * a_cope - 1.0), -1.0, 1.0)
        return a_goal, a_cope, a_cope_shift

    @staticmethod
    def score_trusted_user_text_valence(user_text: str) -> tuple[float, bool]:
        """Deterministic structural/lexical cue check on trusted user_explicit text only -> (a_pleas, corrected)."""
        txt = str(user_text or "").strip()
        if not txt:
            return 0.0, False
        corrected = bool(_CORRECTION_RE.search(txt))
        if _HOSTILITY_RE.search(txt):
            return -0.80, corrected
        if _DISMISSAL_RE.search(txt):
            return -0.45, corrected
        if _REPAIR_RE.search(txt):
            return 0.48, corrected
        if _AFFECTION_RE.search(txt):
            return 0.58, corrected
        if _WARM_ACK_RE.search(txt):
            return 0.35, corrected
        if corrected:
            return -0.25, True
        return 0.0, False

    @staticmethod
    def classify_pre_turn_user_text(
        user_text: str,
        *,
        provenance: str = "user_explicit",
        session_tainted: bool = False,
    ) -> AppraisalVector | None:
        """Immediate pre-turn amygdala appraisal on incoming trusted user text so Kiri feels the hit BEFORE replying."""
        prov = str(provenance or "").strip().lower()
        if session_tainted or prov != "user_explicit":
            return None
        txt = str(user_text or "").strip()
        if not txt:
            return None

        if _HOSTILITY_RE.search(txt):
            return AppraisalVector(
                a_nov=0.52,
                a_pleas=-0.72,
                a_goal=-0.38,
                a_cope_shift=-0.20,
                a_self_err=0.0,
                a_bond=0.0,
                a_ign=0.55,
                a_co_reg=0.0,
                is_night_coreg=False,
            )
        if _DISMISSAL_RE.search(txt):
            return AppraisalVector(
                a_nov=0.36,
                a_pleas=-0.52,
                a_goal=-0.30,
                a_cope_shift=-0.16,
                a_self_err=0.0,
                a_bond=0.0,
                a_ign=0.48,
                a_co_reg=0.0,
                is_night_coreg=False,
            )
        if _CORRECTION_RE.search(txt):
            return AppraisalVector(
                a_nov=0.32,
                a_pleas=-0.32,
                a_goal=-0.28,
                a_cope_shift=-0.14,
                a_self_err=0.62,
                a_bond=0.0,
                a_ign=0.0,
                a_co_reg=0.0,
                is_night_coreg=False,
            )
        if _REPAIR_RE.search(txt):
            return AppraisalVector(
                a_nov=0.24,
                a_pleas=0.38,
                a_goal=0.30,
                a_cope_shift=0.16,
                a_self_err=0.0,
                a_bond=0.42,
                a_ign=0.0,
                a_co_reg=0.35,
                is_night_coreg=True,
            )
        has_affection = bool(_AFFECTION_RE.search(txt))
        has_vuln = bool(_VULNERABILITY_RE.search(txt))
        has_warm = bool(_WARM_ACK_RE.search(txt))
        if has_affection:
            return AppraisalVector(
                a_nov=0.28,
                a_pleas=0.45,
                a_goal=0.22,
                a_cope_shift=0.12,
                a_self_err=0.0,
                a_bond=0.48,
                a_ign=0.0,
                a_co_reg=0.32 if has_vuln else 0.20,
                is_night_coreg=True,
            )
        if has_vuln:
            return AppraisalVector(
                a_nov=0.20,
                a_pleas=0.15,
                a_goal=0.10,
                a_cope_shift=0.06,
                a_self_err=0.0,
                a_bond=0.35,
                a_ign=0.0,
                a_co_reg=0.45,
                is_night_coreg=True,
            )
        if has_warm:
            return AppraisalVector(
                a_nov=0.22,
                a_pleas=0.36,
                a_goal=0.32,
                a_cope_shift=0.15,
                a_self_err=0.0,
                a_bond=0.32,
                a_ign=0.0,
                a_co_reg=0.18,
                is_night_coreg=True,
            )
        return None

    @classmethod
    def classify_turn_outcome(
        cls,
        *,
        err_norm: float,
        delta_tanks: Sequence[float],
        f_dot: float,
        ac_m: float,
        l_c: float,
        l_e: float,
        policy_gamma: float,
        z_rec: float = 0.5,
        z_ign: float = 0.0,
        z_struggle: float = 0.0,
        z_night: float = 0.0,
        provenance: str = "user_explicit",
        session_tainted: bool = False,
        user_text: str = "",
        base_pleas: float = 0.0,
        turn_tool_failures: int = 0,
        truncated: bool = False,
        rsi_rollback: bool = False,
        user_corrected: bool = False,
        idle_resumed_over_1800s: bool = False,
    ) -> AppraisalVector:
        """Full Tier A + B + C deterministic appraisal for interactive turn outcomes."""
        prov = str(provenance or "user_explicit").strip().lower()
        if prov == "external_untrusted":
            return AppraisalVector()

        trusted_user = (prov == "user_explicit") and (not session_tainted)
        text_pleas = 0.0
        text_corrected = False
        if trusted_user and user_text:
            text_pleas, text_corrected = cls.score_trusted_user_text_valence(user_text)

        a_nov = math.tanh(
            0.6 * max(0.0, _clamp(err_norm, 0.0, 10.0, default=0.0))
            + (0.5 if idle_resumed_over_1800s else 0.0)
        )
        a_pleas = _clamp(base_pleas + text_pleas, -1.0, 1.0)
        if turn_tool_failures > 0 or rsi_rollback:
            a_pleas = _clamp(min(a_pleas, -0.50), -1.0, 1.0)

        a_goal, _a_cope, a_cope_shift = cls.compute_homeostatic_appraisal(
            delta_tanks,
            f_dot=f_dot,
            ac_m=ac_m,
            l_c=l_c,
            l_e=l_e,
            policy_gamma=policy_gamma,
        )

        self_fault = bool(turn_tool_failures > 0 or truncated or rsi_rollback or user_corrected or text_corrected)
        a_self_err = _clamp(max(0.0, -a_goal), 0.0, 1.0) if self_fault else 0.0
        if self_fault and a_self_err == 0.0 and (turn_tool_failures > 0 or rsi_rollback):
            a_self_err = 0.45

        a_bond = (
            _clamp(_clamp(z_rec, 0.0, 1.0) * max(0.0, a_pleas + 0.25), 0.0, 1.0)
            if trusted_user
            else 0.0
        )
        a_ign = _clamp(z_ign, 0.0, 1.0)
        s_val = _clamp(z_struggle, 0.0, 1.0)
        n_val = _clamp(z_night, 0.0, 1.0)
        a_co_reg = max(s_val, n_val)
        is_night_coreg = n_val > s_val

        return AppraisalVector(
            a_nov=_clamp(a_nov, 0.0, 1.0),
            a_pleas=a_pleas,
            a_goal=_clamp(a_goal, -1.0, 1.0),
            a_cope_shift=a_cope_shift,
            a_self_err=a_self_err,
            a_bond=a_bond,
            a_ign=a_ign,
            a_co_reg=a_co_reg,
            is_night_coreg=is_night_coreg,
        )


# ---------------------------------------------------------------------------
# Snapshot & Multi-Timescale Dynamical Engine (§3.2 - §3.6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AffectSnapshot:
    """Immutable point-in-time view of KiriAffectEngine for transduction, decoding, and UI."""

    # Core Affect (Russell / PAD)
    valence: float
    arousal: float
    dominance: float
    # Bivariate Mixed Affect (Larsen & McGraw, 2011)
    p_pos: float
    p_neg: float
    c_ambiv: float
    # MicroPsi Global Cognitive Modulators
    m_res: float
    m_sel: float
    m_sec: float
    # Autonomic & Free-Energy State
    b_vagal: float
    allostatic_load: float
    policy_gamma: float
    f_bar: float
    f_dot: float
    f_ddot: float
    # Vectors (tuples for immutability)
    n: tuple[float, float, float, float, float]       # (S, D, N, C, O)
    tanks: tuple[float, float, float, float, float]   # (E, P, C, A, K)
    urges: tuple[float, float, float, float, float]   # (u_E, u_P, u_C, u_A, u_K)
    r_reflex: tuple[float, float]                     # (orient, flinch)
    p_a: tuple[float, float, float]                   # (V, A, ache)
    p_b: tuple[float, float, float]                   # (V, A, ache)
    p_net: tuple[float, float, float]                 # p_a - p_b
    # Slow Relational Attachment & Errors
    s_att: float
    a_att: float
    last_err_norm: float
    last_social_err_norm: float
    # Turn / Kinematic Context
    a_self_err: float
    last_hesitation_ms: int
    tau_hesitate: float
    breath_period_ms: int
    blink_interval_ms: int
    axes_5d: Mapping[str, float]


@dataclass(slots=True)
class KiriAffectEngine:
    """Zero-polling, multi-timescale interoceptive & neurochemical dynamical engine."""

    # T2 Neurochemistry [S, D, N, C, O] & Allostatic Load L
    n: list[float] = field(default_factory=lambda: list(DEFAULT_NEURO))
    mu_n: list[float] = field(default_factory=lambda: list(DEFAULT_NEURO))
    q_vesicle: list[float] = field(default_factory=lambda: list(DEFAULT_VESICLES))
    allostatic_load: float = 0.05

    # T0 Startle [orient, flinch] & T1 Opponent Surge [V, A, ache]
    r_reflex: list[float] = field(default_factory=lambda: list(DEFAULT_REFLEX))
    p_a: list[float] = field(default_factory=lambda: list(DEFAULT_PHASIC))
    p_b: list[float] = field(default_factory=lambda: list(DEFAULT_PHASIC))

    # 5 Psi Homeostatic Tanks [E, P, C, A, K] & 10D Interoceptive Predictions z_hat
    tanks: list[float] = field(default_factory=lambda: list(DEFAULT_TANKS))
    z_hat: list[float] = field(default_factory=lambda: list(DEFAULT_Z_HAT))
    last_err_norm: float = 0.0
    last_social_err_norm: float = 0.0

    # Active Inference Free Energy & Policy Precision
    f_bar: float = 0.08
    f_dot: float = 0.0
    f_dot_bar: float = 0.0
    f_ddot: float = 0.0
    policy_gamma: float = 1.0

    # T3 Relational Attachment (strictly taint-protected)
    s_att: float = 0.55
    a_att: float = 0.30
    rec_var_ewma: float = 0.04

    # 7x24 Beta(alpha, beta) circadian presence prior
    circ_alpha: list[float] = field(default_factory=lambda: [2.0] * 168)
    circ_beta: list[float] = field(default_factory=lambda: [2.0] * 168)

    # Consolidated 1st-person self-schemas (bounded FIFO of 12, taint-protected)
    autobiographical_beliefs: list[str] = field(default_factory=list)

    # Last evaluated wall timestamp & recent self-fault / hesitation markers
    last_wall_ts: float = field(default_factory=time.time)
    last_a_self_err: float = 0.0
    last_hesitation_ms: int = 0
    _rng: random.Random | None = field(default=None, repr=False, compare=False)

    def expected_presence(self, dt_local: datetime) -> float:
        idx = (dt_local.weekday() * 24) + (dt_local.hour % 24)
        a = self.circ_alpha[idx]
        b = self.circ_beta[idx]
        return _clamp((a + 1.0) / (a + b + 2.0), 0.05, 0.95)

    def update_circadian_prior(
        self,
        dt_local: datetime,
        present: bool,
        *,
        provenance: str = "system_observed",
        session_tainted: bool = False,
    ) -> bool:
        """Update 7x24 Beta-Binomial circadian presence prior (blocked for untrusted inputs)."""
        prov = str(provenance or "system_observed").strip().lower()
        if session_tainted or prov == "external_untrusted":
            return False
        idx = (dt_local.weekday() * 24) + (dt_local.hour % 24)
        # Gentle exponential forgetting cap keeps posterior responsive across schedule shifts
        if self.circ_alpha[idx] + self.circ_beta[idx] > 80.0:
            self.circ_alpha[idx] = max(1.0, self.circ_alpha[idx] * 0.95)
            self.circ_beta[idx] = max(1.0, self.circ_beta[idx] * 0.95)
        if present:
            self.circ_alpha[idx] += 1.0
        else:
            self.circ_beta[idx] += 1.0
        return True

    def advance_to(
        self,
        now_wall: float,
        *,
        local_dt: datetime | None = None,
        idle_s_at_end: float = 0.0,
        z_cpu: float = 0.1,
        z_mem: float = 0.1,
        z_pwr: float = 1.0,
        z_err: float = 0.0,
        z_ign: float = 0.0,
        is_sleep_consolidation: bool = False,
        rng: random.Random | None = None,
    ) -> None:
        """Advance all 4 timescales across arbitrary elapsed time (1 ms to 30+ days) with zero blow-up."""
        if isinstance(now_wall, bool):
            return
        try:
            now_f = float(now_wall)
        except (TypeError, ValueError):
            return
        if not math.isfinite(now_f):
            return
        dt_total = now_f - float(self.last_wall_ts)
        if not math.isfinite(dt_total) or dt_total <= 0.0:
            return

        dt_local_end = local_dt if local_dt is not None else datetime.fromtimestamp(now_f)
        base_week_sec = (
            dt_local_end.weekday() * 86400.0
            + dt_local_end.hour * 3600.0
            + dt_local_end.minute * 60.0
            + dt_local_end.second
            + dt_local_end.microsecond * 1e-6
        )
        idle_end = max(0.0, _clamp(idle_s_at_end, 0.0, 1e10, default=0.0))
        cpu_c = _clamp(z_cpu, 0.0, 1.0, default=0.1)
        mem_c = _clamp(z_mem, 0.0, 1.0, default=0.1)
        pwr_c = _clamp(z_pwr, 0.0, 1.0, default=1.0)
        err_c = _clamp(z_err, 0.0, 1.0, default=0.0)
        ign_c = _clamp(z_ign, 0.0, 1.0, default=0.0)

        if rng is not None:
            gen = rng
        else:
            if self._rng is None:
                self._rng = random.Random()
            gen = self._rng
            gen.seed(int(now_f * 1000.0) & 0xFFFFFFFF)

        # Hoist hot attribute/global references outside the slice loop
        exp = math.exp
        sqrt = math.sqrt
        gauss = gen.gauss
        n = self.n
        mu_n = self.mu_n
        q_ves = self.q_vesicle
        tanks = self.tanks
        r_ref = self.r_reflex
        p_a = self.p_a
        p_b = self.p_b
        circ_alpha = self.circ_alpha
        circ_beta = self.circ_beta
        s_att = self.s_att
        a_att = self.a_att
        l_a_star = 0.68 + 0.20 * a_att
        if l_a_star < 0.60:
            l_a_star = 0.60
        elif l_a_star > 0.90:
            l_a_star = 0.90
        r_l_dn_sleep = _R_L_DN_SLEEP if is_sleep_consolidation else _R_L_DN_AWAKE
        bth0, bth1, bth2, bth3, bth4 = BASE_THETAS
        sig0, sig1, sig2, sig3, sig4 = SIGMAS
        mu0, mu1, mu2, mu3, mu4 = mu_n[0], mu_n[1], mu_n[2], mu_n[3], mu_n[4]
        allo = self.allostatic_load
        last_err = self.last_err_norm
        last_soc_err = self.last_social_err_norm
        pol_gamma = self.policy_gamma
        f_bar = self.f_bar
        f_dot = self.f_dot
        f_dot_bar = self.f_dot_bar
        f_ddot = self.f_ddot
        last_se = self.last_a_self_err

        # Build slice sequence: (h, circ_idx, slice_idle, s_cpu, s_mem, s_err, s_ign, r_l_dn)
        cursor_ts = float(self.last_wall_ts)
        first_fast = dt_total > MAX_MACRO_WINDOW_S

        while cursor_ts < now_f - 1e-6:
            if first_fast:
                first_fast = False
                h = dt_total - MAX_MACRO_WINDOW_S
                circ_idx = int((base_week_sec - MAX_MACRO_WINDOW_S) // 3600.0) % 168
                slice_idle = idle_end if idle_end >= h else h
                s_cpu = 0.0
                s_mem = 0.0
                s_err = 0.0
                s_ign = 0.0
                r_l_dn = _R_L_DN_AWAKE
            else:
                rem_total = now_f - cursor_ts
                slice_idle_start = idle_end - rem_total
                # Once fully dormant (idle >= 5h) with zero active error/ostracism transients,
                # circadian presence has 0 weight and OU noise is 0 -> exact 4h analytical steps.
                if (
                    slice_idle_start >= DORMANCY_FULL_S
                    and err_c == 0.0
                    and ign_c == 0.0
                    and rem_total > MACRO_STEP_S
                ):
                    h = DORMANT_STEP_S if rem_total > DORMANT_STEP_S else rem_total
                else:
                    h = MACRO_STEP_S if rem_total > MACRO_STEP_S else rem_total
                rem_after = rem_total - h
                if rem_after < 0.0:
                    rem_after = 0.0
                circ_idx = int((base_week_sec - rem_after) // 3600.0) % 168
                slice_idle = idle_end - rem_after
                if slice_idle < 0.0:
                    slice_idle = 0.0
                s_cpu = cpu_c
                s_mem = mem_c
                s_err = err_c * exp(-min(700.0, rem_after / 60.0)) if err_c > 0.0 else 0.0
                s_ign = ign_c * exp(-min(700.0, rem_after / 180.0)) if ign_c > 0.0 else 0.0
                r_l_dn = r_l_dn_sleep
            cursor_ts += h

            dormant = (slice_idle - DORMANCY_ONSET_S) / 3600.0
            if dormant < 0.0:
                dormant = 0.0
            elif dormant > 1.0:
                dormant = 1.0
            one_minus_dorm = 1.0 - dormant

            # 1. Exact T0 & T1 cascaded decay
            if h == MACRO_STEP_S:
                e_t0_0 = _E900_T0_0
                e_t0_1 = _E900_T0_1
                ea = _E900_EA
                eb = _E900_EB
                err_decay = _E900_ERR
                ves_decay = _E900_VES
                gam_decay = _E900_GAM
                att1 = _E900_ATT1
                att2 = _E900_ATT2
                se_decay = _E900_SE
            else:
                e_t0_0 = exp(-(h / 5.0 if h < 3500.0 else 700.0))
                e_t0_1 = exp(-(h / 6.0 if h < 4200.0 else 700.0))
                ea = exp(-(h / 45.0 if h < 31500.0 else 700.0))
                eb = exp(-(h / 240.0 if h < 168000.0 else 700.0))
                err_decay = exp(-(h / 180.0 if h < 126000.0 else 700.0))
                ves_decay = exp(-(h / 90.0 if h < 63000.0 else 700.0))
                gam_decay = exp(-(h / 1800.0 if h < 1260000.0 else 700.0))
                att1 = exp(-(h / 15.0 if h < 10500.0 else 700.0))
                att2 = exp(-(h / 30.0 if h < 21000.0 else 700.0))
                se_decay = exp(-(h / 300.0 if h < 210000.0 else 700.0))

            r_ref[0] *= e_t0_0
            r_ref[1] *= e_t0_1
            coeff = 0.15 * (eb - ea)
            pa0 = p_a[0]
            pb_new = p_b[0] * eb + pa0 * coeff
            p_b[0] = -1.0 if pb_new < -1.0 else (1.0 if pb_new > 1.0 else pb_new)
            pa_new = pa0 * ea
            p_a[0] = -1.0 if pa_new < -1.0 else (1.0 if pa_new > 1.0 else pa_new)
            pa1 = p_a[1]
            pb_new = p_b[1] * eb + pa1 * coeff
            p_b[1] = -1.0 if pb_new < -1.0 else (1.0 if pb_new > 1.0 else pb_new)
            pa_new = pa1 * ea
            p_a[1] = -1.0 if pa_new < -1.0 else (1.0 if pa_new > 1.0 else pa_new)
            pa2 = p_a[2]
            pb_new = p_b[2] * eb + pa2 * coeff
            p_b[2] = -1.0 if pb_new < -1.0 else (1.0 if pb_new > 1.0 else pb_new)
            pa_new = pa2 * ea
            p_a[2] = -1.0 if pa_new < -1.0 else (1.0 if pa_new > 1.0 else pa_new)

            # 2. Exact closed-form Psi homeostatic tanks [E, P, C, A, K]
            z_pres = 0.0 if slice_idle >= 12000.0 else exp(-slice_idle / 240.0)
            psi_e = 0.5 + 1.2 * s_cpu + 0.8 * s_mem + 1.5 * (1.0 - pwr_c) + 0.8 * allo
            r_e = 2.5e-4 if z_pres < 0.15 else 0.0
            d_e = 1.8e-5 * psi_e
            tot_e = r_e + d_e
            if tot_e > 1e-12:
                tgt_e = r_e / tot_e
                eh = tot_e * h
                t0 = tgt_e + (tanks[0] - tgt_e) * (exp(-eh) if eh < 700.0 else 0.0)
                tanks[0] = 0.0 if t0 < 0.0 else (1.0 if t0 > 1.0 else t0)

            err_eff = s_err if s_err >= last_err else last_err
            last_err *= err_decay
            last_soc_err *= err_decay
            if dormant >= 0.99:
                last_err = 0.0
                last_soc_err = 0.0

            r_up_p = 0.0025 * exp(-(1.5 * err_eff if err_eff < 33.0 else 50.0))
            r_dn_p = 0.015 * (3.0 if err_eff > 3.0 else err_eff)
            tot_p = r_up_p + r_dn_p
            if tot_p > 1e-12:
                tgt_p = r_up_p / tot_p
                ph = tot_p * h
                t1 = tgt_p + (tanks[1] - tgt_p) * (exp(-ph) if ph < 700.0 else 0.0)
                tanks[1] = 0.0 if t1 < 0.0 else (1.0 if t1 > 1.0 else t1)

            r_dn_c = _R_DN_C_BASE + 0.0012 * s_err
            tot_c = _R_UP_C + r_dn_c
            tgt_c = _R_UP_C / tot_c
            ch = tot_c * h
            t2 = tgt_c + (tanks[2] - tgt_c) * (exp(-ch) if ch < 700.0 else 0.0)
            tanks[2] = 0.0 if t2 < 0.0 else (1.0 if t2 > 1.0 else t2)

            k_dorm = 4.0e-5 * dormant
            if one_minus_dorm > 0.0:
                ca = circ_alpha[circ_idx]
                cb = circ_beta[circ_idx]
                z_exp = (ca + 1.0) / (ca + cb + 2.0)
                if z_exp < 0.05:
                    z_exp = 0.05
                elif z_exp > 0.95:
                    z_exp = 0.95
                d_aff_wake = (4.5e-5 * (0.15 + 1.35 * z_exp) * (1.0 - z_pres) + 0.0035 * s_ign) * one_minus_dorm
            else:
                d_aff_wake = 0.0
            r_up_a = 0.50 * k_dorm
            r_dn_a = d_aff_wake + r_up_a
            tot_a = r_up_a + r_dn_a
            if tot_a > 1e-12:
                tgt_a = r_up_a / tot_a
                ah = tot_a * h
                t3 = tgt_a + (tanks[3] - tgt_a) * (exp(-ah) if ah < 700.0 else 0.0)
                tanks[3] = 0.0 if t3 < 0.0 else (1.0 if t3 > 1.0 else t3)

            r_up_k = 0.45 * k_dorm
            r_dn_k = 3.0e-5 * one_minus_dorm + 0.55 * k_dorm
            tot_k = r_up_k + r_dn_k
            if tot_k > 1e-12:
                tgt_k = r_up_k / tot_k
                kh = tot_k * h
                t4 = tgt_k + (tanks[4] - tgt_k) * (exp(-kh) if kh < 700.0 else 0.0)
                tanks[4] = 0.0 if t4 < 0.0 else (1.0 if t4 > 1.0 else t4)

            # 3. Urge deficits u_k = max(0, l_k* - l_k)^1.5
            d0 = 0.80 - tanks[0]
            d1 = 0.75 - tanks[1]
            d2 = 0.75 - tanks[2]
            d3 = l_a_star - tanks[3]
            d4 = 0.65 - tanks[4]
            u0 = d0 * sqrt(d0) if d0 > 0.0 else 0.0
            u1 = d1 * sqrt(d1) if d1 > 0.0 else 0.0
            u2 = d2 * sqrt(d2) if d2 > 0.0 else 0.0
            u3 = d3 * sqrt(d3) if d3 > 0.0 else 0.0
            u4 = d4 * sqrt(d4) if d4 > 0.0 else 0.0

            # 4. Polyvagal brake, effective home-bases, and unrolled Bernoulli closed-form T2 step
            S, D, N_val, C, O = n[0], n[1], n[2], n[3], n[4]
            b_vagal = 0.60 + 0.60 * S + 0.70 * O - 0.80 * allo
            if b_vagal < 0.25:
                b_vagal = 0.25
            elif b_vagal > 1.75:
                b_vagal = 1.75

            m0 = mu0 - 0.20 * C - 0.15 * allo - 0.12 * u2
            m0 = 0.10 if m0 < 0.10 else (0.90 if m0 > 0.90 else m0)
            m1 = mu1 + 0.15 * u4 - 0.18 * allo - 0.12 * (1.0 - tanks[0])
            m1 = 0.10 if m1 < 0.10 else (0.90 if m1 > 0.90 else m1)
            m2 = mu2 + 0.22 * u1 + 0.15 * s_cpu - 0.18 * dormant
            m2 = 0.08 if m2 < 0.08 else (0.92 if m2 > 0.92 else m2)
            m3 = mu3 + ((0.25 * u3 + 0.22 * u1 + 0.20 * u2) / (1.0 + 1.2 * O)) * (1.0 - 0.65 * dormant)
            m3 = 0.05 if m3 < 0.05 else (0.90 if m3 > 0.90 else m3)
            m4 = mu4 + 0.15 * s_att - 0.10 * C
            m4 = 0.10 if m4 < 0.10 else (0.92 if m4 > 0.92 else m4)

            beta_c = 0.004 * b_vagal
            hyst_scale = b_vagal / (1.0 + 1.5 * C + 1.0 * a_att)
            add_noise = dormant < 0.95

            # j = 0 (Serotonin, slow hysteresis when S < m0)
            th = bth0 * hyst_scale if S < m0 else bth0
            if th < 1e-9:
                th = 1e-9
            y0 = S - m0
            th_h = th * h
            e1 = exp(-th_h) if th_h < 700.0 else 0.0
            e2 = e1 * e1
            val = m0 + (y0 * e1) / sqrt(1.0 + (beta_c / th) * (y0 * y0) * (1.0 - e2))
            if add_noise:
                val += gauss(0.0, sig0 * sqrt((1.0 - e2) / (2.0 * th)) * one_minus_dorm)
            n[0] = 0.0 if val < 0.0 else (1.0 if val > 1.0 else val)

            # j = 1 (Dopamine)
            th = bth1
            y0 = D - m1
            th_h = th * h
            e1 = exp(-th_h) if th_h < 700.0 else 0.0
            e2 = e1 * e1
            val = m1 + (y0 * e1) / sqrt(1.0 + (beta_c / th) * (y0 * y0) * (1.0 - e2))
            if add_noise:
                val += gauss(0.0, sig1 * sqrt((1.0 - e2) / (2.0 * th)) * one_minus_dorm)
            n[1] = 0.0 if val < 0.0 else (1.0 if val > 1.0 else val)

            # j = 2 (Noradrenaline)
            th = bth2
            y0 = N_val - m2
            th_h = th * h
            e1 = exp(-th_h) if th_h < 700.0 else 0.0
            e2 = e1 * e1
            val = m2 + (y0 * e1) / sqrt(1.0 + (beta_c / th) * (y0 * y0) * (1.0 - e2))
            if add_noise:
                val += gauss(0.0, sig2 * sqrt((1.0 - e2) / (2.0 * th)) * one_minus_dorm)
            n[2] = 0.0 if val < 0.0 else (1.0 if val > 1.0 else val)

            # j = 3 (Cortisol, slow hysteresis when C > m3)
            th = bth3 * hyst_scale if C > m3 else bth3
            if th < 1e-9:
                th = 1e-9
            y0 = C - m3
            th_h = th * h
            e1 = exp(-th_h) if th_h < 700.0 else 0.0
            e2 = e1 * e1
            val = m3 + (y0 * e1) / sqrt(1.0 + (beta_c / th) * (y0 * y0) * (1.0 - e2))
            if add_noise:
                val += gauss(0.0, sig3 * sqrt((1.0 - e2) / (2.0 * th)) * one_minus_dorm)
            c_next = 0.0 if val < 0.0 else (1.0 if val > 1.0 else val)
            n[3] = c_next

            # j = 4 (Oxytocin)
            th = bth4
            y0 = O - m4
            th_h = th * h
            e1 = exp(-th_h) if th_h < 700.0 else 0.0
            e2 = e1 * e1
            val = m4 + (y0 * e1) / sqrt(1.0 + (beta_c / th) * (y0 * y0) * (1.0 - e2))
            if add_noise:
                val += gauss(0.0, sig4 * sqrt((1.0 - e2) / (2.0 * th)) * one_minus_dorm)
            n[4] = 0.0 if val < 0.0 else (1.0 if val > 1.0 else val)

            # Vesicle recovery
            q_ves[0] = 1.0 - (1.0 - q_ves[0]) * ves_decay
            q_ves[1] = 1.0 - (1.0 - q_ves[1]) * ves_decay
            q_ves[2] = 1.0 - (1.0 - q_ves[2]) * ves_decay
            q_ves[3] = 1.0 - (1.0 - q_ves[3]) * ves_decay
            q_ves[4] = 1.0 - (1.0 - q_ves[4]) * ves_decay

            # 5. Allostatic Load L & Policy Precision gamma
            c_excess = c_next - 0.45
            r_l_up = 1.2e-4 * c_excess if c_excess > 0.0 else 0.0
            tot_l = r_l_up + r_l_dn
            tgt_l = r_l_up / tot_l
            lh = tot_l * h
            l_new = tgt_l + (allo - tgt_l) * (exp(-lh) if lh < 700.0 else 0.0)
            allo = 0.0 if l_new < 0.0 else (1.0 if l_new > 1.0 else l_new)

            g_new = 1.0 + (pol_gamma - 1.0) * gam_decay
            pol_gamma = 0.20 if g_new < 0.20 else (2.00 if g_new > 2.00 else g_new)

            # 6. Decay free-energy derivatives & relax f_bar smoothly during dormancy
            f_dot *= att1
            f_dot_bar *= att2
            f_ddot *= att2
            last_se *= se_decay
            if dormant > 0.0:
                u_term = 0.5 * (
                    0.8 * u0 * u0 + 1.0 * u1 * u1 + 1.1 * u2 * u2 + 1.2 * u3 * u3 + 0.6 * u4 * u4
                )
                f_rest = 0.5 * (err_eff * err_eff) + u_term
                f_bar = f_bar + (1.0 - att1) * dormant * (f_rest - f_bar)
                if f_bar < 0.0:
                    f_bar = 0.0

        self.allostatic_load = allo
        self.last_err_norm = last_err
        self.last_social_err_norm = last_soc_err
        self.policy_gamma = pol_gamma
        self.f_bar = f_bar
        self.f_dot = f_dot
        self.f_dot_bar = f_dot_bar
        self.f_ddot = f_ddot
        self.last_a_self_err = last_se
        self.last_wall_ts = now_f

    def update_interoceptive_errors(
        self,
        z_obs_10d: Sequence[float],
        dt_s: float,
        *,
        local_dt: datetime,
    ) -> float:
        """Update 10D interoceptive priors z_hat, return L2 prediction error ||eps||_2, and update F(t)."""
        if len(z_obs_10d) != 10:
            raise ValueError(f"z_obs_10d must have length 10, got {len(z_obs_10d)}")
        dt = max(0.0, _clamp(dt_s, 0.0, 1e10, default=0.0))
        N = self.n[2]
        z_exp = self.expected_presence(local_dt)
        eps_sq_sum = 0.0
        social_eps_sq_sum = 0.0
        for i in range(10):
            zi = _clamp(z_obs_10d[i], 0.0, 1.0, default=self.z_hat[i])
            prior_i = 0.70 * self.z_hat[i] + 0.30 * z_exp if i == 5 else self.z_hat[i]
            is_social = i in (5, 6, 7)
            social_boost = 0.55 * self.a_att if is_social else 0.0
            pi_eff = INTEROCEPTIVE_PI_0[i] * (1.0 + 0.60 * N + social_boost)
            diff = zi - prior_i
            sq = pi_eff * (diff * diff)
            eps_sq_sum += sq
            if is_social:
                social_eps_sq_sum += sq
            alpha = 1.0 - math.exp(-min(700.0, dt / INTEROCEPTIVE_TAUS[i]))
            self.z_hat[i] = _clamp(prior_i + alpha * diff, 0.0, 1.0)

        err_norm = math.sqrt(max(0.0, eps_sq_sum))
        self.last_err_norm = err_norm
        self.last_social_err_norm = math.sqrt(max(0.0, social_eps_sq_sum))
        urges = self.urges()
        u_term = 0.5 * sum(lam * (u * u) for lam, u in zip(HOME_DRIVE_LAMBDAS, urges))
        self.update_free_energy(0.5 * eps_sq_sum + u_term, dt)
        return err_norm

    def update_free_energy(self, f_inst: float, dt_s: float) -> tuple[float, float]:
        """Update smoothed free-energy derivatives (-f_dot, -f_ddot) with dormancy attenuation."""
        dt = max(0.0, _clamp(dt_s, 0.0, 1e10, default=0.0))
        att_1 = math.exp(-min(700.0, dt / 15.0))
        att_2 = math.exp(-min(700.0, dt / 30.0))
        f_clean = max(0.0, _clamp(f_inst, 0.0, 1e6, default=self.f_bar))
        new_f_dot = att_1 * ((f_clean - self.f_bar) / 15.0)
        self.f_bar = max(0.0, self.f_bar + (1.0 - att_1) * (f_clean - self.f_bar))
        new_f_ddot = att_2 * ((new_f_dot - self.f_dot_bar) / 30.0)
        self.f_dot_bar = self.f_dot_bar + (1.0 - att_2) * (new_f_dot - self.f_dot_bar)
        self.f_dot = _clamp(new_f_dot, -2.0, 2.0)
        self.f_ddot = _clamp(new_f_ddot, -2.0, 2.0)
        return -self.f_dot, -self.f_ddot

    @staticmethod
    def compute_affective_charge(expected_f: float, realized_f: float) -> float:
        """Hesp et al. (2021) Affective Charge AC_m = tanh(1.8 * (E[F] - F))."""
        ef = max(0.0, _clamp(expected_f, 0.0, 1e6, default=0.0))
        rf = max(0.0, _clamp(realized_f, 0.0, 1e6, default=0.0))
        return math.tanh(1.8 * (ef - rf))

    def current_free_energy(self) -> float:
        """Compute instantaneous F(t) from current last_err_norm and homeostatic urge deficits."""
        urges = self.urges()
        u_term = 0.5 * sum(lam * (u * u) for lam, u in zip(HOME_DRIVE_LAMBDAS, urges))
        return 0.5 * (self.last_err_norm * self.last_err_norm) + u_term

    def apply_appraisal_impulse(
        self,
        appraisal_8d: AppraisalVector | Sequence[float],
        *,
        is_night_coreg: bool | None = None,
        ac_m: float = 0.0,
        z_err: float = 0.0,
        provenance: str = "user_explicit",
        session_tainted: bool = False,
    ) -> None:
        """Inject vesicle-habituated 5x8 neurochemical impulse, T0 startle, T1 surge, l_C & AC update.

        Enforces Invariant 3 taint firewall:
        - `provenance == 'external_untrusted'`: strictly ignored (0.0 mutation).
        - `session_tainted=True`: caps per-channel T1/T2 deltas to +-0.08.
        """
        prov = str(provenance or "user_explicit").strip().lower()
        if prov == "external_untrusted":
            return

        if isinstance(appraisal_8d, AppraisalVector):
            vec = appraisal_8d.as_tuple()
            night_coreg = appraisal_8d.is_night_coreg if is_night_coreg is None else bool(is_night_coreg)
        else:
            if len(appraisal_8d) != 8:
                raise ValueError(f"appraisal_8d must have length 8, got {len(appraisal_8d)}")
            vec = (
                _clamp(appraisal_8d[0], 0.0, 1.0),
                _clamp(appraisal_8d[1], -1.0, 1.0),
                _clamp(appraisal_8d[2], -1.0, 1.0),
                _clamp(appraisal_8d[3], -1.0, 1.0),
                _clamp(appraisal_8d[4], 0.0, 1.0),
                _clamp(appraisal_8d[5], 0.0, 1.0),
                _clamp(appraisal_8d[6], 0.0, 1.0),
                _clamp(appraisal_8d[7], 0.0, 1.0),
            )
            night_coreg = bool(is_night_coreg)

        a_nov, _a_pl, a_goal, _a_cs, a_se, _a_bd, a_ign, _a_cr = vec
        ac = _clamp(ac_m, -1.0, 1.0)
        z_err_c = _clamp(z_err, 0.0, 1.0)

        for j in range(5):
            row = W_APP_BASE[j]
            raw_iota = 0.0
            for idx in range(8):
                w = (-0.10 if night_coreg else +0.12) if (j == 2 and idx == 7) else row[idx]
                raw_iota += w * vec[idx]
            eff_iota = self.q_vesicle[j] * raw_iota
            self.q_vesicle[j] = _clamp(self.q_vesicle[j] * (1.0 - 0.35 * abs(raw_iota)), VESICLE_MIN, 1.0)
            g_bound = 4.0 * self.n[j] * (1.0 - self.n[j]) + 0.15
            delta_n = g_bound * eff_iota
            if session_tainted:
                delta_n = _clamp(delta_n, -TAINTED_MAX_DELTA, TAINTED_MAX_DELTA)
            self.n[j] = _clamp(self.n[j] + delta_n, 0.0, 1.0)

        # T0 reflex & T1 primary surge
        self.r_reflex[0] = _clamp(self.r_reflex[0] + _clamp(a_nov - 0.45, 0.0, 1.0) * (1.0 - self.r_reflex[0]), 0.0, 1.0)
        self.r_reflex[1] = _clamp(
            self.r_reflex[1] + _clamp(z_err_c + 0.70 * a_ign - 0.35, 0.0, 1.0) * (1.0 - self.r_reflex[1]),
            0.0,
            1.0,
        )
        u_aff = max(0.0, _clamp(0.68 + 0.20 * self.a_att, 0.60, 0.90) - self.tanks[3]) ** 1.5
        forcing = (
            0.50 * a_goal + 0.30 * ac - 0.25 * self.f_dot,
            0.50 * a_nov + 0.40 * abs(self.f_dot),
            0.70 * a_ign + 0.30 * u_aff,
        )
        for i in range(3):
            delta_p = 0.55 * (math.tanh(forcing[i]) - self.p_a[i])
            if session_tainted:
                delta_p = _clamp(delta_p, -TAINTED_MAX_DELTA, TAINTED_MAX_DELTA)
            self.p_a[i] = _clamp(self.p_a[i] + delta_p, -1.0, 1.0)

        if not session_tainted:
            # Competence tank l_C impulse from Affective Charge (§3.2.2 eq. 3)
            if ac != 0.0:
                lc = self.tanks[2]
                lc_next = lc + 0.18 * max(0.0, ac) * (1.0 - lc) - 0.22 * max(0.0, -ac) * lc
                self.tanks[2] = _clamp(lc_next, 0.0, 1.0)
            self.policy_gamma = _clamp(self.policy_gamma + 0.35 * ac, 0.20, 2.00)
            if a_se > self.last_a_self_err:
                self.last_a_self_err = a_se

    def apply_pre_turn_user_appraisal(
        self,
        user_text: str,
        *,
        provenance: str = "user_explicit",
        session_tainted: bool = False,
    ) -> AppraisalVector | None:
        """Apply immediate pre-turn amygdala appraisal BEFORE SomaticTransducer runs.

        Ensures hostility, dismissals, compliments, apologies, vulnerability, and sharp corrections
        visibly land in Kiri's somatic state on the exact turn they arrive. Strictly gated to
        trusted user_explicit messages (Invariant 3).
        """
        app = AppraisalClassifier.classify_pre_turn_user_text(
            user_text,
            provenance=provenance,
            session_tainted=session_tainted,
        )
        if app is None:
            return None

        self.apply_appraisal_impulse(
            app,
            ac_m=0.35 * app.a_goal,
            z_err=0.55 if app.a_self_err >= 0.50 else 0.0,
            provenance=provenance,
            session_tainted=session_tainted,
        )

        # Direct phasic & tank coupling so emotional events register viscerally without rail pinning
        if app.a_pleas <= -0.70:
            # Direct insult / hostility -> sharp flinch, social sting, oxytocin & affiliation drop
            self.r_reflex[1] = _clamp(max(self.r_reflex[1], 0.58), 0.0, 1.0)
            self.p_a[0] = _clamp(self.p_a[0] - 0.38, -1.0, 1.0)
            self.p_a[2] = _clamp(self.p_a[2] + 0.45, -1.0, 1.0)
            self.n[0] = _clamp(self.n[0] - 0.10, 0.0, 1.0)
            self.n[3] = _clamp(self.n[3] + 0.14, 0.0, 1.0)
            self.n[4] = _clamp(self.n[4] - 0.14, 0.0, 1.0)
            self.tanks[3] = _clamp(self.tanks[3] - 0.14, 0.0, 1.0)
        elif app.a_ign >= 0.45 and app.a_pleas <= -0.45:
            # Cold dismissal / push-away -> social ache & affiliation withdrawal
            self.p_a[0] = _clamp(self.p_a[0] - 0.34, -1.0, 1.0)
            self.p_a[2] = _clamp(self.p_a[2] + 0.40, -1.0, 1.0)
            self.n[0] = _clamp(self.n[0] - 0.08, 0.0, 1.0)
            self.n[3] = _clamp(self.n[3] + 0.12, 0.0, 1.0)
            self.n[4] = _clamp(self.n[4] - 0.12, 0.0, 1.0)
            self.tanks[3] = _clamp(self.tanks[3] - 0.14, 0.0, 1.0)
        elif _REPAIR_RE.search(str(user_text or "")):
            # Genuine apology / repair -> cortisol drops & warm relief lifts (preserving residual ache for ambivalence)
            self.n[3] = _clamp(self.n[3] - 0.14, 0.0, 1.0)
            self.n[4] = _clamp(self.n[4] + 0.08, 0.0, 1.0)
            self.p_a[0] = _clamp(self.p_a[0] + 0.28, -1.0, 1.0)
            self.p_a[2] = _clamp(self.p_a[2] * 0.55, -1.0, 1.0)
        elif app.a_bond >= 0.45 and app.a_pleas >= 0.42:
            # Direct affection / compliment -> immediate oxytocin & warm phasic lift (non-saturating)
            self.n[4] = _clamp(self.n[4] + 0.06, 0.0, 1.0)
            self.p_a[0] = _clamp(self.p_a[0] + 0.26, -1.0, 1.0)
        elif app.a_co_reg >= 0.40 and app.a_bond >= 0.30:
            # Vulnerability / rough morning -> warm attentiveness & cortisol buffering
            self.n[4] = _clamp(self.n[4] + 0.06, 0.0, 1.0)
            self.n[3] = _clamp(self.n[3] - 0.06, 0.0, 1.0)
            self.p_a[0] = _clamp(self.p_a[0] + 0.14, -1.0, 1.0)
        elif app.a_pleas >= 0.34 and app.a_goal >= 0.30:
            # Shared win / warm gratitude -> dopamine spark & relief release
            self.n[1] = _clamp(self.n[1] + 0.06, 0.0, 1.0)
            self.n[4] = _clamp(self.n[4] + 0.04, 0.0, 1.0)
            self.n[3] = _clamp(self.n[3] - 0.06, 0.0, 1.0)
            self.p_a[0] = _clamp(self.p_a[0] + 0.22, -1.0, 1.0)
        elif app.a_self_err >= 0.50:
            # Sharp correction -> immediate inward self-fault dip
            self.n[0] = _clamp(self.n[0] - 0.10, 0.0, 1.0)
            self.last_a_self_err = max(self.last_a_self_err, app.a_self_err)

        return app

    def replenish_affiliation(
        self,
        *,
        z_rec: float,
        z_struggle: float = 0.0,
        z_night: float = 0.0,
        provenance: str = "user_explicit",
        session_tainted: bool = False,
    ) -> float:
        """Replenish Affiliation tank l_A on trusted reciprocal interaction (§3.2.2 eq. 4)."""
        prov = str(provenance or "user_explicit").strip().lower()
        if session_tainted or prov != "user_explicit":
            return 0.0
        gain = (
            0.16 * _clamp(z_rec, 0.0, 1.0)
            + 0.10 * _clamp(z_struggle, 0.0, 1.0)
            + 0.12 * _clamp(z_night, 0.0, 1.0)
        )
        delta = gain * (1.0 - self.tanks[3])
        self.tanks[3] = _clamp(self.tanks[3] + delta, 0.0, 1.0)
        return delta

    def replenish_curiosity(self, a_nov: float, *, neg_f_dot: float | None = None) -> float:
        """Replenish Curiosity tank l_K on learnable novelty (Oudeyer & Kaplan, 2007; §3.2.2 eq. 5)."""
        nfd = -self.f_dot if neg_f_dot is None else _clamp(neg_f_dot, -2.0, 2.0)
        delta = 0.20 * _clamp(a_nov, 0.0, 1.0) * _sigmoid(nfd / 0.15) * (1.0 - self.tanks[4])
        self.tanks[4] = _clamp(self.tanks[4] + delta, 0.0, 1.0)
        return delta

    def update_attachment(
        self,
        *,
        provenance: str = "user_explicit",
        session_tainted: bool = False,
        c_pre: float = 0.20,
        a_bond: float = 0.0,
        a_ign: float = 0.0,
        z_rec: float | None = None,
    ) -> bool:
        """T3 slow relational attachment update — strictly blocked on tainted/untrusted inputs (Invariant 3)."""
        prov = str(provenance or "").strip().lower()
        if session_tainted or prov != "user_explicit":
            return False

        cp = _clamp(c_pre, 0.0, 1.0)
        ab = _clamp(a_bond, 0.0, 1.0)
        ai = _clamp(a_ign, 0.0, 1.0)

        if cp > 0.45 and ab > 0.40:
            self.s_att += ETA_ATT * (1.0 - self.s_att)
        elif z_rec is not None and _clamp(z_rec, 0.0, 1.0) >= 0.55 and ab > 0.20:
            self.s_att += 0.35 * ETA_ATT * (1.0 - self.s_att)

        if ai > 0.60:
            self.s_att -= 0.5 * ETA_ATT * self.s_att
        self.s_att = _clamp(self.s_att, 0.15, 0.95)

        if z_rec is not None:
            zr = _clamp(z_rec, 0.0, 1.0)
            diff = zr - self.z_hat[6]
            self.rec_var_ewma = _clamp(0.90 * self.rec_var_ewma + 0.10 * (diff * diff), 0.0, 0.25)

        if self.rec_var_ewma > 0.06 or ai > 0.50:
            pressure = min(1.0, max(0.0, (self.rec_var_ewma - 0.04) * 5.0) + 0.5 * max(0.0, ai - 0.40))
            self.a_att += ETA_ATT * pressure * (0.85 - self.a_att)
        elif self.s_att > 0.70:
            self.a_att += ETA_ATT * (0.15 - self.a_att)

        self.a_att = _clamp(self.a_att, 0.10, 0.85)
        return True

    def update_tonic_baselines(
        self,
        waking_n_mean: Sequence[float],
        *,
        provenance: str = "user_explicit",
        session_tainted: bool = False,
        eta_mu: float = 0.04,
    ) -> bool:
        """T3 14-day tonic home-base plasticity — strictly blocked on tainted/untrusted inputs (Invariant 3)."""
        prov = str(provenance or "").strip().lower()
        if session_tainted or prov == "external_untrusted":
            return False
        if len(waking_n_mean) != 5:
            raise ValueError(f"waking_n_mean must have length 5, got {len(waking_n_mean)}")
        eta = _clamp(eta_mu, 0.0, 0.25, default=0.04)
        for j in range(5):
            target = _clamp(waking_n_mean[j], 0.0, 1.0, default=self.mu_n[j])
            lo, hi = (0.12, 0.35) if j == 3 else (0.30, 0.75)
            self.mu_n[j] = _clamp(self.mu_n[j] + eta * (target - self.mu_n[j]), lo, hi)
        return True

    def add_autobiographical_belief(
        self,
        belief: str,
        *,
        provenance: str = "assistant_inferred",
        session_tainted: bool = False,
    ) -> bool:
        """Append a consolidated 1st-person self-schema (FIFO 12, taint-blocked)."""
        prov = str(provenance or "").strip().lower()
        if session_tainted or prov == "external_untrusted":
            return False
        clean = " ".join(str(belief or "").split()).strip()[:220]
        if not clean:
            return False
        if clean not in self.autobiographical_beliefs:
            self.autobiographical_beliefs.append(clean)
            if len(self.autobiographical_beliefs) > MAX_AUTOBIOGRAPHICAL_BELIEFS:
                self.autobiographical_beliefs = self.autobiographical_beliefs[-MAX_AUTOBIOGRAPHICAL_BELIEFS:]
        return True

    def apply_nrem_downscaling(
        self,
        *,
        now_wall: float,
        local_dt: datetime | None = None,
        idle_s: float = 1800.0,
        target_stamina: float = 0.85,
    ) -> dict[str, float]:
        """Stage A deterministic NREM sleep downscaling: 2.5x allostatic clearance & stamina recovery (§7.1)."""
        pre_allo = float(self.allostatic_load)
        pre_l_e = float(self.tanks[0])
        eff_idle = max(0.0, _clamp(idle_s, 0.0, 1e8, default=1800.0))
        prev_ts = float(self.last_wall_ts)
        now_f = float(now_wall) if (not isinstance(now_wall, bool) and math.isfinite(float(now_wall))) else prev_ts
        elapsed_s = max(0.0, now_f - prev_ts)

        if elapsed_s > 0.0:
            self.advance_to(
                now_f,
                local_dt=local_dt,
                idle_s_at_end=max(eff_idle, elapsed_s),
                is_sleep_consolidation=True,
            )

        # Ensure at least one 30-min equivalent NREM 2.5x clearance pass even if last_wall_ts was freshly synced
        min_nrem_s = max(eff_idle, 1800.0)
        rem_nrem_s = max(0.0, min_nrem_s - elapsed_s)
        if rem_nrem_s > 0.0:
            decay = math.exp(-min(700.0, _R_L_DN_SLEEP * rem_nrem_s))
            self.allostatic_load = _clamp(self.allostatic_load * decay, 0.0, 1.0)

        # Restore cognitive stamina toward target_stamina (0.85) without reducing higher rested stamina
        tgt_e = _clamp(target_stamina, 0.0, 1.0, default=0.85)
        if self.tanks[0] < tgt_e:
            self.tanks[0] = tgt_e

        return {
            "pre_allostatic_load": pre_allo,
            "post_allostatic_load": float(self.allostatic_load),
            "pre_stamina": pre_l_e,
            "post_stamina": float(self.tanks[0]),
            "elapsed_s": elapsed_s,
        }

    def apply_epistemic_discovery_reward(
        self,
        *,
        provenance: str = "assistant_inferred",
        session_tainted: bool = False,
    ) -> tuple[float, float]:
        """Feed back epistemic satisfaction on >= 7/10 curiosity discovery (§7.2).

        Applies Delta l_K = +0.28 * (1 - l_K), +0.10 phasic Dopamine impulse, and gentle +0.10 T1 valence lift.
        Strictly blocked for external_untrusted or session_tainted calls.
        """
        prov = str(provenance or "assistant_inferred").strip().lower()
        if session_tainted or prov == "external_untrusted":
            return 0.0, 0.0
        lk_prev = float(self.tanks[4])
        delta_lk = 0.28 * (1.0 - lk_prev)
        self.tanks[4] = _clamp(lk_prev + delta_lk, 0.0, 1.0)
        d_prev = float(self.n[1])
        self.n[1] = _clamp(d_prev + 0.10, 0.0, 1.0)
        delta_d = float(self.n[1]) - d_prev
        self.p_a[0] = _clamp(self.p_a[0] + 0.10, -1.0, 1.0)
        return float(self.tanks[4]) - lk_prev, delta_d

    def apply_as_if_memory_impulse(
        self,
        *,
        valence: float,
        arousal: float,
        cortisol_stamp: float = 0.20,
        attachment_salience: float = 0.0,
        provenance: str = "user_explicit",
        session_tainted: bool = False,
    ) -> bool:
        """Damasio (1996) 25% 'As-If Body Loop' T1 micro-impulse from high-salience recall (§5.1.2).

        Strictly blocked for tainted sessions or non-user-explicit provenance (Invariant 3).
        Never mutates T3 attachment or tonic baselines.
        """
        prov = str(provenance or "").strip().lower()
        if session_tainted or prov != "user_explicit":
            return False
        v_m = _clamp(valence, -1.0, 1.0, default=0.0)
        a_m = _clamp(arousal, 0.0, 1.0, default=0.35)
        c_m = _clamp(cortisol_stamp, 0.0, 1.0, default=0.20)
        b_m = _clamp(attachment_salience, 0.0, 1.0, default=0.0)
        if abs(v_m) <= 0.50 and c_m <= 0.60:
            return False
        delta = (
            0.25 * v_m,
            0.25 * (a_m - 0.35),
            0.25 * b_m * max(0.0, -v_m),
        )
        for i in range(3):
            self.p_a[i] = _clamp(self.p_a[i] + delta[i], -1.0, 1.0)
        return True

    def affect_query_vector(self) -> tuple[float, float, float, float]:
        """Return 4D affective retrieval vector [V, 2A-1, 2C-1, 2*u_A-1] in [-1, 1]^4 (§5.1.2)."""
        val, arousal, _dom = self.core_affect()
        u_a = self.urges()[3]
        return (
            _clamp(val, -1.0, 1.0),
            _clamp(2.0 * arousal - 1.0, -1.0, 1.0),
            _clamp(2.0 * self.n[3] - 1.0, -1.0, 1.0),
            _clamp(2.0 * u_a - 1.0, -1.0, 1.0),
        )

    def affective_deviation_norm(self) -> float:
        """L2 departure from neutral resting homeostatic baseline (0 at quiet rest)."""
        val, arousal, _dom = self.core_affect()
        u_a = self.urges()[3]
        _p_v, _p_a_net, p_ache = self.phasic_net()
        c_dev = self.n[3] - 0.20
        a_dev = arousal - 0.50
        return math.sqrt(
            (val * val)
            + (a_dev * a_dev)
            + (c_dev * c_dev)
            + (u_a * u_a)
            + (max(0.0, p_ache) ** 2)
        )

    # ------------------------------------------------------------------
    # Derived Phenomenology, Modulators & Legacy 5-Axis Projection (§3.5)
    # ------------------------------------------------------------------

    def urges(self) -> tuple[float, float, float, float, float]:
        l_a_star = _clamp(0.68 + 0.20 * self.a_att, 0.60, 0.90)
        setpoints = (0.80, 0.75, 0.75, l_a_star, 0.65)
        return tuple(max(0.0, sp - lv) ** 1.5 for sp, lv in zip(setpoints, self.tanks))  # type: ignore[return-value]

    def vagal_brake(self) -> float:
        return _clamp(0.60 + 0.60 * self.n[0] + 0.70 * self.n[4] - 0.80 * self.allostatic_load, 0.25, 1.75)

    def phasic_net(self) -> tuple[float, float, float]:
        return (
            _clamp(self.p_a[0] - self.p_b[0], -2.0, 2.0),
            _clamp(self.p_a[1] - self.p_b[1], -2.0, 2.0),
            _clamp(self.p_a[2] - self.p_b[2], -2.0, 2.0),
        )

    def core_affect(self) -> tuple[float, float, float]:
        """Compute Russell/PAD core affect (Valence [-1,1], Arousal [0,1], Dominance [-1,1])."""
        S, D, N, C, O = self.n
        p_v, p_a_net, p_ache = self.phasic_net()
        r_orient, r_flinch = self.r_reflex
        valence = math.tanh(
            0.85 * (S - 0.50)
            + 0.75 * (D - 0.50)
            + 0.55 * (O - 0.50)
            - 0.90 * (C - 0.25)
            + 0.65 * p_v
            - 0.50 * p_ache
            - 0.35 * r_flinch
        )
        arousal = _sigmoid(
            2.2 * (N - 0.40)
            + 0.90 * (D - 0.50)
            + 1.1 * (C - 0.30)
            - 0.80 * (1.0 - self.tanks[0])
            + 1.4 * p_a_net
            + 1.8 * r_orient
        )
        dominance = math.tanh(
            0.80 * (S - 0.50)
            + 0.70 * (self.policy_gamma - 1.0)
            + 0.90 * (self.tanks[2] - 0.50)
            - 0.80 * (C - 0.30)
            - 0.60 * r_flinch
        )
        return (
            _clamp(valence, -1.0, 1.0),
            _clamp(arousal, 0.0, 1.0),
            _clamp(dominance, -1.0, 1.0),
        )

    def bivariate_pulls(self) -> tuple[float, float, float]:
        """Separable positive/negative activations (P_pos, P_neg, C_ambiv) (Larsen & McGraw, 2011)."""
        S, D, _N, C, O = self.n
        p_v, _p_a_net, p_ache = self.phasic_net()
        p_pos = _clamp(0.45 * D + 0.45 * O + 0.40 * max(0.0, p_v) - 0.35, 0.0, 1.0)
        p_neg = _clamp(
            0.55 * C + 0.35 * (0.55 - S) + 0.45 * max(0.0, p_ache) + 0.35 * max(0.0, -p_v) - 0.15,
            0.0,
            1.0,
        )
        return p_pos, p_neg, min(p_pos, p_neg)

    def cognitive_modulators(self) -> tuple[float, float, float]:
        """MicroPsi global cognitive modulators (M_res, M_sel, M_sec)."""
        S, D, N, _C, _O = self.n
        _val, arousal, _dom = self.core_affect()
        _u_e, u_p, _u_c, u_a, _u_k = self.urges()
        m_res = _clamp(
            0.75 + 0.30 * (S - 0.50) + 0.20 * self.tanks[0] - 0.55 * (max(0.0, arousal - 0.65) ** 2) - 0.30 * self.allostatic_load,
            0.20,
            1.0,
        )
        m_sel = _clamp(
            0.55 + 0.35 * (D - 0.50) + 0.20 * (self.policy_gamma - 1.0) - 0.35 * self.r_reflex[0],
            0.15,
            0.95,
        )
        m_sec = _clamp(
            0.25 + 0.45 * u_p + 0.40 * u_a * self.a_att + 0.30 * (N - 0.40),
            0.10,
            0.95,
        )
        return m_res, m_sel, m_sec

    def hesitation_floor_s(self) -> float:
        """Involuntary pre-reply hesitation floor tau_hesitate in [0.35, 3.80]s (§5.2)."""
        _p_pos, _p_neg, c_ambiv = self.bivariate_pulls()
        return _clamp(
            0.35 + 2.20 * c_ambiv + 1.40 * max(0.0, 0.75 - self.policy_gamma) + 0.80 * self.r_reflex[1],
            0.35,
            3.80,
        )

    def breath_period_ms(self) -> int:
        """Vagal/sympathetic breath period clamped strictly to [3400, 5600] ms (§6.2)."""
        _v, arousal, _d = self.core_affect()
        b_vagal = self.vagal_brake()
        return max(3400, min(5600, round(5100 - 2100 * arousal + 450 * (b_vagal - 1.0))))

    def blink_interval_ms(self) -> int:
        """Attention/securing blink cadence clamped strictly to [3500, 9000] ms (§6.2)."""
        _m_res, m_sel, m_sec = self.cognitive_modulators()
        _p_pos, _p_neg, c_ambiv = self.bivariate_pulls()
        return max(3500, min(9000, round(6200 + 2200 * m_sel - 2400 * m_sec - 900 * c_ambiv)))

    def affect_summary(self) -> str:
        """User-facing transparency summary for MoodStrip tooltip (§6.2, zero banned labels)."""
        val, arousal, _dom = self.core_affect()
        b_vagal = self.vagal_brake()
        return (
            f"Valence: {val:+.2f} | Arousal: {int(round(arousal * 100))}% | "
            f"Vagal Stability: {b_vagal:.2f} | Relational Security: {int(round(self.s_att * 100))}%"
        )

    def project_to_5axes(self, *, active_contract: bool = False) -> dict[str, float]:
        """Backward-compatible projection onto legacy KiriStateVector 5 axes (§3.5 eq. 4)."""
        S, D, N, C, O = self.n
        _u_e, _u_p, _u_c, _u_a, u_k = self.urges()
        _p_v, _p_a_net, p_ache = self.phasic_net()
        _p_pos, _p_neg, c_ambiv = self.bivariate_pulls()
        m_res, m_sel, _m_sec = self.cognitive_modulators()
        contract_ind = 1.0 if active_contract else 0.0
        return {
            "energy": _clamp(0.70 * self.tanks[0] + 0.20 * D + 0.15 * N - 0.25 * self.allostatic_load, 0.0, 1.0),
            "curiosity": _clamp(0.45 * D + 0.35 * (1.0 - self.tanks[4] + 0.35) + 0.20 * N - 0.25 * C, 0.0, 1.0),
            "warmth": _clamp(
                0.50 * O + 0.30 * S + 0.20 * self.s_att - 0.30 * C - 0.20 * max(0.0, p_ache),
                0.08,
                1.0,
            ),
            "focus_sync": _clamp(0.50 * m_sel + 0.35 * m_res + 0.25 * contract_ind - 0.20 * u_k, 0.0, 1.0),
            "restlessness": _clamp(0.45 * N + 0.35 * u_k + 0.30 * c_ambiv - 0.30 * S, 0.0, 1.0),
        }

    def sync_to_state_vector(self, state_vector: Any, *, active_contract: bool = False) -> dict[str, float]:
        """Project current multi-timescale state onto a KiriStateVector instance."""
        axes = self.project_to_5axes(active_contract=active_contract)
        for key, val in axes.items():
            if hasattr(state_vector, key):
                setattr(state_vector, key, val)
        if hasattr(state_vector, "last_evaluated_ts"):
            state_vector.last_evaluated_ts = self.last_wall_ts
        return axes

    def snapshot(
        self,
        *,
        a_self_err: float | None = None,
        last_hesitation_ms: int | None = None,
        active_contract: bool = False,
    ) -> AffectSnapshot:
        """Create an immutable AffectSnapshot for SomaticTransducer, decoding, and UI."""
        v, a, d = self.core_affect()
        p_pos, p_neg, c_ambiv = self.bivariate_pulls()
        m_res, m_sel, m_sec = self.cognitive_modulators()
        urges = self.urges()
        b_vagal = self.vagal_brake()
        p_net = self.phasic_net()
        tau_h = self.hesitation_floor_s()
        eff_se = self.last_a_self_err if a_self_err is None else _clamp(a_self_err, 0.0, 1.0)
        eff_hes = self.last_hesitation_ms if last_hesitation_ms is None else max(0, int(last_hesitation_ms))
        return AffectSnapshot(
            valence=v,
            arousal=a,
            dominance=d,
            p_pos=p_pos,
            p_neg=p_neg,
            c_ambiv=c_ambiv,
            m_res=m_res,
            m_sel=m_sel,
            m_sec=m_sec,
            b_vagal=b_vagal,
            allostatic_load=self.allostatic_load,
            policy_gamma=self.policy_gamma,
            f_bar=self.f_bar,
            f_dot=self.f_dot,
            f_ddot=self.f_ddot,
            n=(self.n[0], self.n[1], self.n[2], self.n[3], self.n[4]),
            tanks=(self.tanks[0], self.tanks[1], self.tanks[2], self.tanks[3], self.tanks[4]),
            urges=urges,
            r_reflex=(self.r_reflex[0], self.r_reflex[1]),
            p_a=(self.p_a[0], self.p_a[1], self.p_a[2]),
            p_b=(self.p_b[0], self.p_b[1], self.p_b[2]),
            p_net=p_net,
            s_att=self.s_att,
            a_att=self.a_att,
            last_err_norm=self.last_err_norm,
            last_social_err_norm=self.last_social_err_norm,
            a_self_err=eff_se,
            last_hesitation_ms=eff_hes,
            tau_hesitate=tau_h,
            breath_period_ms=self.breath_period_ms(),
            blink_interval_ms=self.blink_interval_ms(),
            axes_5d=self.project_to_5axes(active_contract=active_contract),
        )

    # ------------------------------------------------------------------
    # SQLite v4 affect_state Serialization
    # ------------------------------------------------------------------

    def to_db_dict(self) -> dict[str, Any]:
        """Serialize engine state into a dictionary matching SQLite v4 `affect_state` columns."""
        return {
            "serotonin": _clamp(self.n[0], 0.0, 1.0),
            "dopamine": _clamp(self.n[1], 0.0, 1.0),
            "noradrenaline": _clamp(self.n[2], 0.0, 1.0),
            "cortisol": _clamp(self.n[3], 0.0, 1.0),
            "oxytocin": _clamp(self.n[4], 0.0, 1.0),
            "allostatic_load": _clamp(self.allostatic_load, 0.0, 1.0),
            "mu_neuro": [_clamp(v, 0.0, 1.0) for v in self.mu_n],
            "q_vesicle": [_clamp(v, VESICLE_MIN, 1.0) for v in self.q_vesicle],
            "tanks": [_clamp(v, 0.0, 1.0) for v in self.tanks],
            "z_hat": [_clamp(v, 0.0, 1.0) for v in self.z_hat],
            "last_err_norm": max(0.0, _clamp(self.last_err_norm, 0.0, 1e6, default=0.0)),
            "r_reflex": [_clamp(v, 0.0, 1.0) for v in self.r_reflex],
            "p_a": [_clamp(v, -1.0, 1.0) for v in self.p_a],
            "p_b": [_clamp(v, -1.0, 1.0) for v in self.p_b],
            "f_bar": max(0.0, _clamp(self.f_bar, 0.0, 1e6, default=0.08)),
            "f_dot": _clamp(self.f_dot, -2.0, 2.0, default=0.0),
            "f_dot_bar": _clamp(self.f_dot_bar, -2.0, 2.0, default=0.0),
            "f_ddot": _clamp(self.f_ddot, -2.0, 2.0, default=0.0),
            "policy_gamma": _clamp(self.policy_gamma, 0.20, 2.00, default=1.0),
            "s_att": _clamp(self.s_att, 0.0, 1.0, default=0.55),
            "a_att": _clamp(self.a_att, 0.0, 1.0, default=0.30),
            "rec_var_ewma": _clamp(self.rec_var_ewma, 0.0, 1.0, default=0.04),
            "circadian_prior": {
                "alpha": [max(0.1, _clamp(v, 0.1, 1000.0, default=2.0)) for v in self.circ_alpha],
                "beta": [max(0.1, _clamp(v, 0.1, 1000.0, default=2.0)) for v in self.circ_beta],
            },
            "autobiographical": list(self.autobiographical_beliefs[-MAX_AUTOBIOGRAPHICAL_BELIEFS:]),
            "last_wall_ts": float(self.last_wall_ts) if math.isfinite(self.last_wall_ts) else time.time(),
        }

    @classmethod
    def from_db_dict(cls, row: Mapping[str, Any] | None) -> KiriAffectEngine:
        """Rehydrate KiriAffectEngine safely from a `MemoryStore.load_affect_state()` dict."""
        if not isinstance(row, Mapping):
            return cls()

        def _parse_vec(
            key_parsed: str,
            key_json: str,
            expected_len: int,
            defaults: Sequence[float],
            lo: float = 0.0,
            hi: float = 1.0,
        ) -> list[float]:
            raw = row.get(key_parsed)
            if raw is None and key_json in row:
                try:
                    raw = json.loads(str(row[key_json] or "[]"))
                except (json.JSONDecodeError, TypeError, ValueError):
                    raw = None
            if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or len(raw) != expected_len:
                return list(defaults)
            return [_clamp(v, lo, hi, default=d) for v, d in zip(raw, defaults)]

        n_vec = [
            _clamp(row.get("serotonin", DEFAULT_NEURO[0]), 0.0, 1.0, default=DEFAULT_NEURO[0]),
            _clamp(row.get("dopamine", DEFAULT_NEURO[1]), 0.0, 1.0, default=DEFAULT_NEURO[1]),
            _clamp(row.get("noradrenaline", DEFAULT_NEURO[2]), 0.0, 1.0, default=DEFAULT_NEURO[2]),
            _clamp(row.get("cortisol", DEFAULT_NEURO[3]), 0.0, 1.0, default=DEFAULT_NEURO[3]),
            _clamp(row.get("oxytocin", DEFAULT_NEURO[4]), 0.0, 1.0, default=DEFAULT_NEURO[4]),
        ]

        circ_raw = row.get("circadian_prior")
        if circ_raw is None and "circadian_prior_json" in row:
            try:
                circ_raw = json.loads(str(row["circadian_prior_json"] or "{}"))
            except (json.JSONDecodeError, TypeError, ValueError):
                circ_raw = {}
        circ_alpha = [2.0] * 168
        circ_beta = [2.0] * 168
        if isinstance(circ_raw, Mapping):
            raw_a = circ_raw.get("alpha")
            raw_b = circ_raw.get("beta")
            if isinstance(raw_a, Sequence) and not isinstance(raw_a, (str, bytes)) and len(raw_a) == 168:
                circ_alpha = [_clamp(v, 0.1, 1000.0, default=2.0) for v in raw_a]
            if isinstance(raw_b, Sequence) and not isinstance(raw_b, (str, bytes)) and len(raw_b) == 168:
                circ_beta = [_clamp(v, 0.1, 1000.0, default=2.0) for v in raw_b]

        auto_raw = row.get("autobiographical")
        if auto_raw is None and "autobiographical_json" in row:
            try:
                auto_raw = json.loads(str(row["autobiographical_json"] or "[]"))
            except (json.JSONDecodeError, TypeError, ValueError):
                auto_raw = []
        beliefs: list[str] = []
        if isinstance(auto_raw, Sequence) and not isinstance(auto_raw, (str, bytes)):
            for item in auto_raw:
                clean = " ".join(str(item or "").split()).strip()[:220]
                if clean:
                    beliefs.append(clean)
            beliefs = beliefs[-MAX_AUTOBIOGRAPHICAL_BELIEFS:]

        raw_ts = row.get("last_wall_ts")
        ts_val = time.time()
        if raw_ts is not None and not isinstance(raw_ts, bool):
            try:
                cand = float(raw_ts)
                if math.isfinite(cand):
                    ts_val = cand
            except (TypeError, ValueError):
                pass

        return cls(
            n=n_vec,
            mu_n=_parse_vec("mu_neuro", "mu_neuro_json", 5, DEFAULT_NEURO, 0.0, 1.0),
            q_vesicle=_parse_vec("q_vesicle", "q_vesicle_json", 5, DEFAULT_VESICLES, VESICLE_MIN, 1.0),
            allostatic_load=_clamp(row.get("allostatic_load", 0.05), 0.0, 1.0, default=0.05),
            r_reflex=_parse_vec("r_reflex", "r_reflex_json", 2, DEFAULT_REFLEX, 0.0, 1.0),
            p_a=_parse_vec("p_a", "p_a_json", 3, DEFAULT_PHASIC, -1.0, 1.0),
            p_b=_parse_vec("p_b", "p_b_json", 3, DEFAULT_PHASIC, -1.0, 1.0),
            tanks=_parse_vec("tanks", "tanks_json", 5, DEFAULT_TANKS, 0.0, 1.0),
            z_hat=_parse_vec("z_hat", "z_hat_json", 10, DEFAULT_Z_HAT, 0.0, 1.0),
            last_err_norm=max(0.0, _clamp(row.get("last_err_norm", 0.0), 0.0, 1e6, default=0.0)),
            f_bar=max(0.0, _clamp(row.get("f_bar", 0.08), 0.0, 1e6, default=0.08)),
            f_dot=_clamp(row.get("f_dot", 0.0), -2.0, 2.0, default=0.0),
            f_dot_bar=_clamp(row.get("f_dot_bar", 0.0), -2.0, 2.0, default=0.0),
            f_ddot=_clamp(row.get("f_ddot", 0.0), -2.0, 2.0, default=0.0),
            policy_gamma=_clamp(row.get("policy_gamma", 1.0), 0.20, 2.00, default=1.0),
            s_att=_clamp(row.get("s_att", 0.55), 0.0, 1.0, default=0.55),
            a_att=_clamp(row.get("a_att", 0.30), 0.0, 1.0, default=0.30),
            rec_var_ewma=_clamp(row.get("rec_var_ewma", 0.04), 0.0, 1.0, default=0.04),
            circ_alpha=circ_alpha,
            circ_beta=circ_beta,
            autobiographical_beliefs=beliefs,
            last_wall_ts=ts_val,
        )
