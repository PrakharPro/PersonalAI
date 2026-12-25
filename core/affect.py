from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

INTEROCEPTIVE_CHANNELS: Final[tuple[str, ...]] = (
    "cpu", "mem", "pwr", "lat", "err", "pres", "rec", "ign", "struggle", "night",
)
DEFAULT_NEURO: Final[tuple[float, ...]] = (0.60, 0.55, 0.35, 0.15, 0.60)
DEFAULT_TANKS: Final[tuple[float, ...]] = (0.82, 0.80, 0.80, 0.80, 0.72)
DEFAULT_Z_HAT: Final[tuple[float, ...]] = (0.10, 0.10, 1.00, 0.15, 0.00, 0.50, 0.50, 0.00, 0.00, 0.00)
MAX_AUTOBIOGRAPHICAL_BELIEFS: Final[int] = 12

_POSITIVE_RE = re.compile(
    r"\b(?:thanks|thank\s+you|thx|appreciate|awesome|brilliant|helpful|great|nice\s+catch|"
    r"love\s+(?:it|that|you)|fixed\s+it|it\s+works|nailed\s+it|sweet|adorable)\b",
    flags=re.IGNORECASE,
)
_FRICTION_RE = re.compile(
    r"\b(?:wrong|didn't\s+work|didnt\s+work|broke|broken|stuck|frustrated|exhausted|overwhelmed)\b",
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


class _CallableInt(int):
    """Int value usable both as a property (`eng.breath_period_ms`) and method (`eng.breath_period_ms()`)."""

    def __call__(self) -> int:
        return int(self)


def normalize_cpu(prev_z_cpu: float, cpu_percent: float, dt_s: float) -> float:
    alpha = 1.0 - math.exp(-min(50.0, max(0.0, _clamp(dt_s, 0.0, 1e9)) / 15.0))
    prev = _clamp(prev_z_cpu, 0.0, 1.0)
    return _clamp(prev + alpha * (_clamp(cpu_percent / 100.0, 0.0, 1.0) - prev), 0.0, 1.0)


def normalize_mem(mem_percent: float, prompt_tokens: int = 0) -> float:
    return _clamp(0.6 * ((_clamp(mem_percent, 0.0, 100.0) - 50.0) / 45.0) + 0.4 * (max(0.0, float(prompt_tokens)) / 16384.0))


def normalize_power(*, on_ac: bool, battery_percent: float = 100.0) -> float:
    return 1.0 if on_ac else _clamp(battery_percent / 100.0, 0.0, 1.0)


def normalize_latency(req_s: float, ewma_lat_s: float = 2.2) -> float:
    base = max(0.1, _clamp(ewma_lat_s, 0.1, 120.0, default=2.2))
    return _clamp((max(0.0, _clamp(req_s, 0.0, 600.0, default=base)) - base) / (3.0 * base), 0.0, 1.0)


def update_error_trace(prev_z_err: float, dt_s: float, delta_e: float = 0.0) -> float:
    return _clamp(_clamp(prev_z_err) * math.exp(-min(50.0, max(0.0, _clamp(dt_s, 0.0, 1e9)) / 60.0)) + _clamp(delta_e))


def normalize_presence(idle_s: float) -> float:
    return math.exp(-min(50.0, max(0.0, _clamp(idle_s, 0.0, 1e9)) / 240.0))


def compute_reciprocity(user_len: int, kiri_len: int, reply_latency_s: float) -> float:
    ratio = (max(0, int(user_len)) + 12.0) / (0.6 * max(0, int(kiri_len)) + 12.0)
    sync = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, math.log(max(1e-6, ratio))))))
    decay = math.exp(-min(50.0, max(0.0, _clamp(reply_latency_s, 0.0, 1e9) - 15.0) / 180.0))
    return _clamp(sync * decay, 0.0, 1.0)


def compute_ostracism(*, unanswered_s: float = 0.0, z_pres: float = 0.0, ignored_strikes: int = 0) -> float:
    return 0.0


def compute_struggle(*, z_pres: float, friction_score: float = 0.0, debug_spiral: bool = False, chat_age_s: float = 0.0) -> float:
    if float(chat_age_s) >= 600.0:
        return 0.0
    return _clamp(_clamp(z_pres) * max(_clamp(friction_score), 0.8 if debug_spiral else 0.0))


def compute_late_night(local_dt: datetime, z_pres: float) -> float:
    phi = float(local_dt.hour) + float(local_dt.minute) / 60.0
    wrapped = ((phi - 2.2 + 12.0) % 24.0) - 12.0
    return _clamp(_clamp(z_pres) * math.exp(-(wrapped * wrapped) / (2.0 * 1.7 * 1.7)))


@dataclass(frozen=True, slots=True)
class InteroceptiveObservation:
    cpu: float = 0.0
    mem: float = 0.0
    pwr: float = 1.0
    lat: float = 0.0
    err: float = 0.0
    pres: float = 0.5
    rec: float = 0.5
    ign: float = 0.0
    struggle: float = 0.0
    night: float = 0.0
    user_text: str = ""
    provenance: str = "user_explicit"


@dataclass(frozen=True, slots=True)
class AutobiographicalBelief:
    text: str
    created_at: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class AppraisalVector:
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
            _clamp(self.a_nov), _clamp(self.a_pleas, -1.0, 1.0), _clamp(self.a_goal, -1.0, 1.0),
            _clamp(self.a_cope_shift, -1.0, 1.0), _clamp(self.a_self_err), _clamp(self.a_bond),
            0.0, _clamp(self.a_co_reg),
        )


class AppraisalClassifier:
    @staticmethod
    def score_trusted_user_text_valence(text: str) -> tuple[float, bool]:
        raw = str(text or "")
        pos = 0.25 if _POSITIVE_RE.search(raw) else 0.0
        neg = -0.15 if _FRICTION_RE.search(raw) else 0.0
        return _clamp(pos + neg, -1.0, 1.0), bool(neg < 0.0)

    @staticmethod
    def classify_bus_event(topic: str, payload: Mapping[str, Any] | None = None, **_: Any) -> AppraisalVector:
        """Lightweight appraisal for avatar touches and ambient bus events (always returns a vector)."""
        t = str(topic or "")
        data = payload if isinstance(payload, Mapping) else {}
        if "touch" in t or "headpat" in t:
            gesture = str(data.get("gesture", "pat") or "pat").strip().lower()
            if gesture == "pat":
                return AppraisalVector(a_pleas=0.35, a_bond=0.30)
            if gesture == "tickle":
                return AppraisalVector(a_nov=0.40, a_pleas=0.30, a_bond=0.15)
            if gesture == "bonk":
                return AppraisalVector(a_nov=0.30, a_pleas=-0.15)
            if gesture == "poke":
                return AppraisalVector(a_nov=0.20, a_pleas=-0.05)
            return AppraisalVector(a_nov=0.10, a_pleas=0.10, a_bond=0.08)
        if "spiral" in t:
            return AppraisalVector(a_nov=0.25, a_co_reg=0.30)
        return AppraisalVector()

    @classmethod
    def classify_sensory_event(cls, topic: str, payload: Mapping[str, Any] | None = None, **kw: Any) -> AppraisalVector | None:
        t = str(topic or "")
        if "touch" in t or "headpat" in t or "spiral" in t:
            return cls.classify_bus_event(t, payload, **kw)
        return None

    @staticmethod
    def compute_homeostatic_appraisal(*_: Any, **__: Any) -> tuple[float, float, float]:
        return (0.1, 0.8, 0.0)

    @classmethod
    def classify_turn_outcome(cls, *, user_text: str = "", base_pleas: float = 0.0, **_: Any) -> AppraisalVector:
        pleas, corrected = cls.score_trusted_user_text_valence(user_text)
        return AppraisalVector(
            a_pleas=_clamp(base_pleas + pleas, -1.0, 1.0),
            a_goal=-0.15 if corrected else 0.15,
            a_bond=0.20 if pleas > 0 else 0.05,
        )


@dataclass(frozen=True, slots=True)
class AffectSnapshot:
    valence: float = 0.15
    arousal: float = 0.40
    dominance: float = 0.45
    p_pos: float = 0.20
    p_neg: float = 0.0
    c_ambiv: float = 0.0
    m_res: float = 0.85
    m_sel: float = 0.70
    m_sec: float = 0.25
    b_vagal: float = 1.0
    allostatic_load: float = 0.05
    policy_gamma: float = 1.0
    f_bar: float = 0.05
    f_dot: float = 0.0
    f_ddot: float = 0.0
    n: tuple[float, float, float, float, float] = DEFAULT_NEURO
    tanks: tuple[float, float, float, float, float] = DEFAULT_TANKS
    urges: tuple[float, float, float, float, float] = (0.0, 0.0, 0.0, 0.0, 0.0)
    r_reflex: tuple[float, float] = (0.0, 0.0)
    p_a: tuple[float, float, float] = (0.0, 0.0, 0.0)
    p_b: tuple[float, float, float] = (0.0, 0.0, 0.0)
    p_net: tuple[float, float, float] = (0.0, 0.0, 0.0)
    s_att: float = 0.60
    a_att: float = 0.20
    last_err_norm: float = 0.0
    last_social_err_norm: float = 0.0
    a_self_err: float = 0.0
    last_hesitation_ms: int = 0
    tau_hesitate: float = 0.0
    breath_period_ms: int = 4400
    blink_interval_ms: int = 5800
    axes_5d: Mapping[str, float] = field(default_factory=dict)
    energy: float = 0.82
    rapport: float = 0.60
    brevity_cap_tokens: int | None = None
    effort_delta: int = 0
    hesitation_s: float = 0.0


class CompanionMood:
    """Lightweight companion mood tracker for sprite kinematics and subtle warmth.

    Never delays responses (hesitation = 0.0), never caps output tokens (None),
    and never downgrades model reasoning effort (0).
    """

    def __init__(
        self,
        *,
        valence: float = 0.15,
        arousal: float = 0.40,
        energy: float = 0.82,
        rapport: float = 0.60,
        autobiographical_beliefs: Sequence[str] | None = None,
        last_wall_ts: float | None = None,
        **legacy: Any,
    ) -> None:
        self.valence: float = _clamp(valence, -1.0, 1.0, default=0.15)
        self.arousal: float = _clamp(arousal, 0.0, 1.0, default=0.40)
        self.energy: float = _clamp(energy, 0.40, 1.0, default=0.82)
        if "s_att" in legacy and rapport == 0.60:
            rapport = _clamp(legacy["s_att"], 0.0, 1.0, default=0.60)
        self.rapport: float = _clamp(rapport, 0.0, 1.0, default=0.60)
        self.autobiographical_beliefs: list[str] = [
            " ".join(str(b).split())[:220] for b in (autobiographical_beliefs or ()) if str(b).strip()
        ][-MAX_AUTOBIOGRAPHICAL_BELIEFS:]
        self.last_wall_ts: float = float(last_wall_ts) if last_wall_ts is not None else time.time()

        # Legacy attribute compatibility
        self.allostatic_load: float = 0.05
        self.policy_gamma: float = 1.0
        self.a_att: float = 0.20
        self.f_bar: float = 0.05
        self.f_dot: float = 0.0
        self.f_dot_bar: float = 0.0
        self.f_ddot: float = 0.0
        self.last_err_norm: float = 0.0
        self.last_social_err_norm: float = 0.0
        self.last_a_self_err: float = 0.0
        self.last_hesitation_ms: int = 0
        self.rec_var_ewma: float = 0.04
        self.n: list[float] = list(legacy.get("n") or DEFAULT_NEURO)
        self.mu_n: list[float] = list(DEFAULT_NEURO)
        self.q_vesicle: list[float] = [1.0, 1.0, 1.0, 1.0, 1.0]
        self.tanks: list[float] = [max(0.55, self.energy), 0.80, 0.80, 0.80, 0.72]
        self.z_hat: list[float] = list(legacy.get("z_hat") or DEFAULT_Z_HAT)
        self.r_reflex: list[float] = [0.0, 0.0]
        self.p_a: list[float] = [0.0, 0.0, 0.0]
        self.p_b: list[float] = [0.0, 0.0, 0.0]
        self.circ_alpha: list[float] = [2.0] * 168
        self.circ_beta: list[float] = [2.0] * 168

    @property
    def s_att(self) -> float:
        return self.rapport

    @s_att.setter
    def s_att(self, value: float) -> None:
        self.rapport = _clamp(value, 0.0, 1.0, default=self.rapport)

    @property
    def brevity_cap_tokens(self) -> None:
        return None

    @property
    def effort_delta(self) -> int:
        return 0

    def hesitation_floor_s(self) -> float:
        return 0.0

    @property
    def breath_period_ms(self) -> _CallableInt:
        ms = round(5000 - 1400 * self.arousal + 250 * self.rapport)
        return _CallableInt(max(3500, min(5500, ms)))

    @property
    def blink_interval_ms(self) -> _CallableInt:
        ms = round(6400 - 1600 * self.arousal + 400 * self.energy)
        return _CallableInt(max(3800, min(8500, ms)))

    def advance_to(self, now_wall: float | None = None, **kwargs: Any) -> None:
        now_f = float(time.time() if now_wall is None else now_wall)
        dt = max(0.0, now_f - self.last_wall_ts)
        self.last_wall_ts = now_f
        if dt <= 0.0:
            return
        decay = math.exp(-min(50.0, dt / 1800.0))
        self.valence = _clamp(0.15 + (self.valence - 0.15) * decay, -1.0, 1.0)
        self.arousal = _clamp(0.38 + (self.arousal - 0.38) * decay, 0.0, 1.0)
        idle_s = float(kwargs.get("idle_s", 0.0) or 0.0)
        target_energy = 0.88 if idle_s > 600.0 else 0.80
        self.energy = _clamp(target_energy + (self.energy - target_energy) * decay, 0.45, 1.0)
        self.tanks[0] = max(0.55, self.energy)

    def observe(self, obs: InteroceptiveObservation | Mapping[str, Any] | None = None, **kwargs: Any) -> None:
        self.advance_to(kwargs.pop("now_wall", None), idle_s=kwargs.get("idle_s", 0.0))
        data: dict[str, Any] = {}
        if isinstance(obs, InteroceptiveObservation):
            data = {
                "pres": obs.pres, "struggle": obs.struggle, "err": obs.err,
                "user_text": obs.user_text, "rec": obs.rec,
            }
        elif isinstance(obs, Mapping):
            data.update(obs)
        data.update(kwargs)

        user_text = str(data.get("user_text") or "")
        if user_text:
            dv, _ = AppraisalClassifier.score_trusted_user_text_valence(user_text)
            self.valence = _clamp(self.valence + 0.35 * dv, -1.0, 1.0)
            self.arousal = _clamp(self.arousal + 0.06, 0.15, 0.85)
            self.rapport = _clamp(self.rapport + (0.015 if dv >= 0 else 0.002), 0.0, 1.0)
        if float(data.get("struggle", 0.0) or 0.0) > 0.4:
            self.arousal = _clamp(self.arousal + 0.08, 0.20, 0.85)
        if float(data.get("err", 0.0) or 0.0) > 0.3:
            self.valence = _clamp(self.valence - 0.05, -0.6, 1.0)
        self.tanks[0] = max(0.55, self.energy)

    def apply_appraisal_impulse(self, appraisal: AppraisalVector | None, **_: Any) -> None:
        if appraisal is None:
            return
        self.valence = _clamp(self.valence + 0.25 * appraisal.a_pleas + 0.15 * appraisal.a_goal, -1.0, 1.0)
        self.arousal = _clamp(self.arousal + 0.12 * appraisal.a_nov + 0.08 * appraisal.a_co_reg, 0.15, 0.85)
        self.rapport = _clamp(self.rapport + 0.02 * appraisal.a_bond, 0.0, 1.0)

    def apply_pre_turn_user_appraisal(self, user_text: str, *, provenance: str = "user_explicit", **_: Any) -> AppraisalVector:
        self.observe(user_text=user_text, provenance=provenance)
        pleas, _ = AppraisalClassifier.score_trusted_user_text_valence(user_text)
        return AppraisalVector(a_pleas=pleas, a_bond=0.15 if pleas > 0 else 0.05)

    def update_interoceptive_errors(self, z_obs: Sequence[float] | Mapping[str, float], dt_s: float = 1.0, **_: Any) -> float:
        if isinstance(z_obs, Mapping):
            self.observe(z_obs)
        return 0.0

    def replenish_affiliation(self, amount: float = 0.08, **_: Any) -> None:
        self.rapport = _clamp(self.rapport + 0.05 * _clamp(amount, 0.0, 1.0), 0.0, 1.0)

    def replenish_curiosity(self, amount: float = 0.08, **_: Any) -> None:
        self.arousal = _clamp(self.arousal + 0.04 * _clamp(amount, 0.0, 1.0), 0.15, 0.85)

    def update_attachment(self, z_rec: float = 0.5, z_ign: float = 0.0, **_: Any) -> None:
        self.rapport = _clamp(self.rapport + 0.01 * (_clamp(z_rec) - 0.35), 0.0, 1.0)

    def update_tonic_baselines(self, *_: Any, **__: Any) -> None:
        return None

    def update_circadian_prior(self, *_: Any, **__: Any) -> None:
        return None

    def expected_presence(self, *_: Any, **__: Any) -> float:
        return 0.5

    def apply_nrem_downscaling(self, *_: Any, **__: Any) -> None:
        self.valence = _clamp(0.15 + 0.5 * (self.valence - 0.15), -1.0, 1.0)
        self.arousal = 0.35
        self.energy = 0.90
        self.tanks[0] = 0.90

    def apply_epistemic_discovery_reward(self, novelty: float = 0.2, **_: Any) -> None:
        self.valence = _clamp(self.valence + 0.08 * _clamp(novelty), -1.0, 1.0)

    def apply_as_if_memory_impulse(self, *_: Any, **__: Any) -> None:
        return None

    def current_free_energy(self) -> float:
        return 0.05

    @staticmethod
    def compute_affective_charge(*_: Any, **__: Any) -> float:
        return 0.0

    def add_autobiographical_belief(self, belief: str) -> None:
        clean = " ".join(str(belief or "").split()).strip()[:220]
        if clean and clean not in self.autobiographical_beliefs:
            self.autobiographical_beliefs.append(clean)
            del self.autobiographical_beliefs[:-MAX_AUTOBIOGRAPHICAL_BELIEFS]

    def core_affect(self) -> tuple[float, float, float]:
        return (self.valence, self.arousal, _clamp(0.25 + 0.45 * self.energy, -1.0, 1.0))

    def bivariate_pulls(self) -> tuple[float, float, float]:
        return (max(0.0, self.valence), max(0.0, -self.valence), 0.0)

    def cognitive_modulators(self) -> tuple[float, float, float]:
        return (0.85, 0.72, 0.22)

    def urges(self) -> tuple[float, float, float, float, float]:
        return (0.0, 0.0, 0.0, 0.0, 0.0)

    def vagal_brake(self) -> float:
        return _clamp(0.85 + 0.30 * self.rapport, 0.5, 1.5)

    def phasic_net(self) -> tuple[float, float, float]:
        return (0.0, 0.0, 0.0)

    def affect_query_vector(self) -> tuple[float, float, float, float]:
        return (self.valence, _clamp(2.0 * self.arousal - 1.0, -1.0, 1.0), -0.7, -1.0)

    def affective_deviation_norm(self) -> float:
        return 0.0

    def affect_summary(self) -> str:
        return (
            f"Valence: {self.valence:+.2f} | Arousal: {int(round(self.arousal * 100))}% | "
            f"Energy: {int(round(self.energy * 100))}% | Rapport: {int(round(self.rapport * 100))}%"
        )

    def project_to_5axes(self, *, active_contract: bool = False) -> dict[str, float]:
        return {
            "energy": _clamp(self.energy, 0.45, 1.0),
            "curiosity": _clamp(0.45 + 0.35 * self.arousal, 0.0, 1.0),
            "warmth": _clamp(0.45 + 0.35 * self.rapport + 0.20 * max(0.0, self.valence), 0.15, 1.0),
            "focus_sync": _clamp(0.82 if active_contract else 0.65 + 0.20 * self.energy, 0.0, 1.0),
            "restlessness": _clamp(0.35 * self.arousal, 0.0, 0.65),
        }

    def sync_to_state_vector(self, state_vector: Any, *, active_contract: bool = False) -> dict[str, float]:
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
        v, a, d = self.core_affect()
        p_pos, p_neg, _ = self.bivariate_pulls()
        return AffectSnapshot(
            valence=v,
            arousal=a,
            dominance=d,
            p_pos=p_pos,
            p_neg=p_neg,
            c_ambiv=0.0,
            m_res=0.85,
            m_sel=0.72,
            m_sec=0.22,
            b_vagal=self.vagal_brake(),
            tanks=(max(0.55, self.energy), 0.80, 0.80, 0.80, 0.72),
            urges=(0.0, 0.0, 0.0, 0.0, 0.0),
            s_att=self.rapport,
            a_att=self.a_att,
            a_self_err=0.0 if a_self_err is None else _clamp(a_self_err),
            last_hesitation_ms=0,
            tau_hesitate=0.0,
            breath_period_ms=int(self.breath_period_ms),
            blink_interval_ms=int(self.blink_interval_ms),
            axes_5d=self.project_to_5axes(active_contract=active_contract),
            energy=self.energy,
            rapport=self.rapport,
            brevity_cap_tokens=None,
            effort_delta=0,
            hesitation_s=0.0,
        )

    def to_dict(self) -> dict[str, Any]:
        serotonin = _clamp(0.55 + 0.30 * self.valence)
        dopamine = _clamp(0.50 + 0.25 * self.valence + 0.15 * self.arousal)
        noradrenaline = _clamp(0.25 + 0.45 * self.arousal)
        oxytocin = _clamp(0.40 + 0.45 * self.rapport)
        return {
            "valence": self.valence,
            "arousal": self.arousal,
            "energy": self.energy,
            "rapport": self.rapport,
            "serotonin": serotonin,
            "dopamine": dopamine,
            "noradrenaline": noradrenaline,
            "cortisol": 0.15,
            "oxytocin": oxytocin,
            "allostatic_load": 0.05,
            "mu_neuro": list(DEFAULT_NEURO),
            "q_vesicle": [1.0, 1.0, 1.0, 1.0, 1.0],
            "tanks": [max(0.55, self.energy), 0.80, 0.80, 0.80, 0.72],
            "z_hat": list(self.z_hat),
            "last_err_norm": 0.0,
            "r_reflex": [0.0, 0.0],
            "p_a": [0.0, 0.0, 0.0],
            "p_b": [0.0, 0.0, 0.0],
            "f_bar": 0.05,
            "f_dot": 0.0,
            "f_dot_bar": 0.0,
            "f_ddot": 0.0,
            "policy_gamma": 1.0,
            "s_att": self.rapport,
            "a_att": 0.20,
            "rec_var_ewma": 0.04,
            "circadian_prior": {"alpha": [2.0] * 168, "beta": [2.0] * 168},
            "autobiographical": list(self.autobiographical_beliefs[-MAX_AUTOBIOGRAPHICAL_BELIEFS:]),
            "last_wall_ts": float(self.last_wall_ts),
        }

    to_db_dict = to_dict

    @classmethod
    def from_dict(cls, row: Mapping[str, Any] | None) -> CompanionMood:
        if not isinstance(row, Mapping):
            return cls()
        if "valence" in row and "arousal" in row:
            valence = _clamp(row.get("valence"), -1.0, 1.0, default=0.15)
            arousal = _clamp(row.get("arousal"), 0.0, 1.0, default=0.40)
            energy = _clamp(row.get("energy", 0.82), 0.45, 1.0, default=0.82)
            rapport = _clamp(row.get("rapport", row.get("s_att", 0.60)), 0.0, 1.0, default=0.60)
        else:
            s = _clamp(row.get("serotonin", 0.55), 0.0, 1.0, default=0.55)
            d = _clamp(row.get("dopamine", 0.55), 0.0, 1.0, default=0.55)
            n = _clamp(row.get("noradrenaline", 0.35), 0.0, 1.0, default=0.35)
            c = _clamp(row.get("cortisol", 0.15), 0.0, 1.0, default=0.15)
            valence = _clamp(0.8 * (s - 0.50) + 0.6 * (d - 0.50) - 0.5 * (c - 0.20), -1.0, 1.0)
            arousal = _clamp(0.30 + 0.55 * n, 0.15, 0.85)
            tanks_raw = row.get("tanks")
            if tanks_raw is None and "tanks_json" in row:
                try:
                    tanks_raw = json.loads(str(row["tanks_json"] or "[]"))
                except (json.JSONDecodeError, TypeError, ValueError):
                    tanks_raw = None
            energy = _clamp(tanks_raw[0], 0.45, 1.0, default=0.82) if isinstance(tanks_raw, Sequence) and tanks_raw else 0.82
            rapport = _clamp(row.get("s_att", 0.60), 0.0, 1.0, default=0.60)

        auto_raw = row.get("autobiographical")
        if auto_raw is None and "autobiographical_json" in row:
            try:
                auto_raw = json.loads(str(row["autobiographical_json"] or "[]"))
            except (json.JSONDecodeError, TypeError, ValueError):
                auto_raw = []
        beliefs = (
            [str(x) for x in auto_raw if str(x).strip()]
            if isinstance(auto_raw, Sequence) and not isinstance(auto_raw, (str, bytes))
            else []
        )
        ts = _clamp(row.get("last_wall_ts"), 0.0, 1e13, default=time.time())
        return cls(valence=valence, arousal=arousal, energy=energy, rapport=rapport, autobiographical_beliefs=beliefs, last_wall_ts=ts)

    from_db_dict = from_dict

    def compute_vagus_modulation(
        self,
        *,
        struggle: float = 0.0,
        late_night: bool = False,
        error_streak: int = 0,
        frustration_active: bool = False,
    ) -> VagusNeuromodulation:
        """Compute additive neuromodulatory routing policy without capping output tokens or adding hesitation."""
        st_val = _clamp(struggle, 0.0, 1.0, default=0.0)
        errs = max(0, int(error_streak or 0))
        if bool(late_night) and (st_val >= 0.45 or errs >= 2 or bool(frustration_active)):
            return VagusNeuromodulation(
                regime="night_guardian",
                temp_offset=-0.18,
                min_effort="high",
                verify_before_patch=True,
                directive=(
                    "Late-night high-friction state: cut conversational filler by 60%, verify every file path, "
                    "kwarg, and test with tools before emitting code, and offer a clean checkpointed stopping point."
                ),
            )
        if bool(frustration_active) or st_val >= 0.55 or errs >= 3:
            return VagusNeuromodulation(
                regime="surgical_precision",
                temp_offset=-0.15,
                min_effort="high",
                verify_before_patch=True,
                directive=(
                    "High-friction debugging state: lead directly with verified root cause and minimal patch; "
                    "verify syntax, kwargs, and tests with tools before claiming resolution."
                ),
            )
        return VagusNeuromodulation(regime="baseline")


@dataclass(frozen=True, slots=True)
class VagusNeuromodulation:
    """Additive interoceptive compute modulation (preserves CompanionMood zero-handicap invariants)."""

    regime: str = "baseline"
    temp_offset: float = 0.0
    min_effort: str = ""
    verify_before_patch: bool = False
    directive: str = ""


KiriAffectEngine = CompanionMood
