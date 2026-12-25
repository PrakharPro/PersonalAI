from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import io
import json
import logging
import math
import os
from pathlib import Path
import sys
import threading
from typing import Any, Final, TextIO
import uuid

try:
    from core.bus import Event, Priority
except Exception:  # pragma: no cover - defensive fallback for standalone CLI import
    Event = None  # type: ignore[assignment]
    Priority = None  # type: ignore[assignment]

logger = logging.getLogger("desktop_friend.token_budget")

PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
DEFAULT_TOKEN_BUDGET_STATE_PATH: Final[Path] = PROJECT_ROOT / "data" / "token_budget.json"
DEFAULT_DAILY_SOFT_CAP_TOKENS: Final[int] = 600_000
DEFAULT_SOFT_THRESHOLD_RATIO: Final[float] = 0.75
DEFAULT_HARD_THRESHOLD_RATIO: Final[float] = 0.95
DEFAULT_EWMA_ALPHA: Final[float] = 0.35
DEFAULT_TREND_BETA: Final[float] = 0.20
DEFAULT_TREND_DAMPING: Final[float] = 0.80
DEFAULT_FORECAST_HORIZON_TURNS: Final[int] = 3
MAX_RECENT_BURNS: Final[int] = 50

SHADE_BUDGET_ALIASES: Final[dict[str, str]] = {
    "reason": "reason",
    "logos": "reason",
    "space": "space",
    "asmoday": "space",
    "time": "time",
    "istaroth": "time",
    "life": "life",
    "naberius": "life",
    "death": "death",
    "ronova": "death",
    "economy": "economy",
    "gremory": "economy",
}


class ThrottleLevel(str, Enum):
    NONE = "none"
    SOFT = "soft"
    HARD = "hard"
    BLOCKED = "blocked"


_THROTTLE_RANK: Final[dict[ThrottleLevel, int]] = {
    ThrottleLevel.NONE: 0,
    ThrottleLevel.SOFT: 1,
    ThrottleLevel.HARD: 2,
    ThrottleLevel.BLOCKED: 3,
}


def parse_throttle_level(value: ThrottleLevel | str | None) -> ThrottleLevel:
    if isinstance(value, ThrottleLevel):
        return value
    raw = str(value or "none").strip().lower()
    for lvl in ThrottleLevel:
        if lvl.value == raw:
            return lvl
    raise ValueError(f"Invalid throttle level: {value!r} (expected none|soft|hard|blocked)")


def stricter_throttle(a: ThrottleLevel, b: ThrottleLevel) -> ThrottleLevel:
    return a if _THROTTLE_RANK[a] >= _THROTTLE_RANK[b] else b


@dataclass(frozen=True, slots=True)
class ThrottlePolicy:
    level: ThrottleLevel
    rag_top_k: int
    max_rag_chars: int
    max_context_chars: int
    max_volatile_chars: int
    tier_downgrade: int
    max_steps_cap: int | None
    allow_subagents: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level.value,
            "rag_top_k": self.rag_top_k,
            "max_rag_chars": self.max_rag_chars,
            "max_context_chars": self.max_context_chars,
            "max_volatile_chars": self.max_volatile_chars,
            "tier_downgrade": self.tier_downgrade,
            "max_steps_cap": self.max_steps_cap,
            "allow_subagents": self.allow_subagents,
        }


_POLICIES: Final[dict[ThrottleLevel, ThrottlePolicy]] = {
    ThrottleLevel.NONE: ThrottlePolicy(
        level=ThrottleLevel.NONE,
        rag_top_k=5,
        max_rag_chars=8_000,
        max_context_chars=32_000,
        max_volatile_chars=8_000,
        tier_downgrade=0,
        max_steps_cap=None,
        allow_subagents=True,
    ),
    ThrottleLevel.SOFT: ThrottlePolicy(
        level=ThrottleLevel.SOFT,
        rag_top_k=2,
        max_rag_chars=3_000,
        max_context_chars=12_000,
        max_volatile_chars=2_500,
        tier_downgrade=1,
        max_steps_cap=3,
        allow_subagents=False,
    ),
    ThrottleLevel.HARD: ThrottlePolicy(
        level=ThrottleLevel.HARD,
        rag_top_k=0,
        max_rag_chars=0,
        max_context_chars=4_000,
        max_volatile_chars=1_000,
        tier_downgrade=2,
        max_steps_cap=1,
        allow_subagents=False,
    ),
    ThrottleLevel.BLOCKED: ThrottlePolicy(
        level=ThrottleLevel.BLOCKED,
        rag_top_k=0,
        max_rag_chars=0,
        max_context_chars=0,
        max_volatile_chars=0,
        tier_downgrade=3,
        max_steps_cap=0,
        allow_subagents=False,
    ),
}


def policy_for_level(level: ThrottleLevel) -> ThrottlePolicy:
    return _POLICIES[level]


@dataclass(frozen=True, slots=True)
class BurnForecast:
    shade_id: str
    ewma_tokens_per_turn: float
    ewma_variance: float
    ewma_std: float
    trend_per_turn: float
    projected_burn_per_turn: float
    remaining_tokens: int
    turns_to_breach: float | None
    will_breach_within_n: bool
    horizon_turns: int
    confidence: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "shade_id": self.shade_id,
            "ewma_tokens_per_turn": round(self.ewma_tokens_per_turn, 2),
            "ewma_variance": round(self.ewma_variance, 2),
            "ewma_std": round(self.ewma_std, 2),
            "trend_per_turn": round(self.trend_per_turn, 2),
            "projected_burn_per_turn": round(self.projected_burn_per_turn, 2),
            "remaining_tokens": self.remaining_tokens,
            "turns_to_breach": round(self.turns_to_breach, 3) if self.turns_to_breach is not None else None,
            "will_breach_within_n": self.will_breach_within_n,
            "horizon_turns": self.horizon_turns,
            "confidence": round(self.confidence, 3),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    allowed: bool
    shade_id: str
    tokens_requested: int
    tokens_used: int
    daily_cap: int
    effective_cap: int
    remaining_tokens: int
    utilization_ratio: float
    throttle_level: ThrottleLevel
    policy: ThrottlePolicy
    forecast: BurnForecast
    reason: str
    essential_override: bool = False
    void_oversight_blocked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "shade_id": self.shade_id,
            "tokens_requested": self.tokens_requested,
            "tokens_used": self.tokens_used,
            "daily_cap": self.daily_cap,
            "effective_cap": self.effective_cap,
            "remaining_tokens": self.remaining_tokens,
            "utilization_ratio": round(self.utilization_ratio, 4),
            "throttle_level": self.throttle_level.value,
            "policy": self.policy.to_dict(),
            "forecast": self.forecast.to_dict(),
            "reason": self.reason,
            "essential_override": self.essential_override,
            "void_oversight_blocked": self.void_oversight_blocked,
        }


@dataclass(slots=True)
class ShadeBudgetState:
    shade_id: str
    day_str: str
    daily_cap: int
    tokens_used: int = 0
    rollover_tokens: int = 0
    extra_allowance: int = 0
    turns_today: int = 0
    last_burn_tokens: int = 0
    breach_count_today: int = 0
    ewma_level: float = 0.0
    ewma_trend: float = 0.0
    ewma_variance: float = 0.0
    sample_count: int = 0
    recent_burns: list[int] = field(default_factory=list)
    manual_throttle: str | None = None
    manual_throttle_reason: str = ""
    last_throttle_level: str = "none"

    @property
    def effective_cap(self) -> int:
        return max(1, int(self.daily_cap) + int(self.rollover_tokens) + int(self.extra_allowance))

    @property
    def remaining_tokens(self) -> int:
        return max(0, self.effective_cap - int(self.tokens_used))

    def to_dict(self) -> dict[str, Any]:
        return {
            "shade_id": self.shade_id,
            "day_str": self.day_str,
            "daily_cap": int(self.daily_cap),
            "tokens_used": int(self.tokens_used),
            "rollover_tokens": int(self.rollover_tokens),
            "extra_allowance": int(self.extra_allowance),
            "turns_today": int(self.turns_today),
            "last_burn_tokens": int(self.last_burn_tokens),
            "breach_count_today": int(self.breach_count_today),
            "ewma_level": float(self.ewma_level),
            "ewma_trend": float(self.ewma_trend),
            "ewma_variance": float(self.ewma_variance),
            "sample_count": int(self.sample_count),
            "recent_burns": [int(x) for x in self.recent_burns[-MAX_RECENT_BURNS:]],
            "manual_throttle": self.manual_throttle,
            "manual_throttle_reason": self.manual_throttle_reason,
            "last_throttle_level": self.last_throttle_level,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, default_day: str, default_cap: int) -> ShadeBudgetState:
        raw_burns = data.get("recent_burns")
        burns: list[int] = []
        if isinstance(raw_burns, list):
            for x in raw_burns[-MAX_RECENT_BURNS:]:
                try:
                    burns.append(max(0, int(x)))
                except (TypeError, ValueError):
                    continue
        raw_manual = data.get("manual_throttle")
        manual = None
        if raw_manual is not None and str(raw_manual).strip():
            try:
                parsed = parse_throttle_level(str(raw_manual))
                manual = None if parsed == ThrottleLevel.NONE else parsed.value
            except ValueError:
                manual = None
        raw_last = str(data.get("last_throttle_level") or "none").strip().lower()
        try:
            last_lvl = parse_throttle_level(raw_last).value
        except ValueError:
            last_lvl = ThrottleLevel.NONE.value
        return cls(
            shade_id=str(data.get("shade_id") or "").strip().lower(),
            day_str=str(data.get("day_str") or default_day),
            daily_cap=max(1, int(data.get("daily_cap") or default_cap)),
            tokens_used=max(0, int(data.get("tokens_used") or 0)),
            rollover_tokens=max(0, int(data.get("rollover_tokens") or 0)),
            extra_allowance=max(0, int(data.get("extra_allowance") or 0)),
            turns_today=max(0, int(data.get("turns_today") or 0)),
            last_burn_tokens=max(0, int(data.get("last_burn_tokens") or 0)),
            breach_count_today=max(0, int(data.get("breach_count_today") or 0)),
            ewma_level=max(0.0, float(data.get("ewma_level") or 0.0)),
            ewma_trend=float(data.get("ewma_trend") or 0.0),
            ewma_variance=max(0.0, float(data.get("ewma_variance") or 0.0)),
            sample_count=max(0, int(data.get("sample_count") or 0)),
            recent_burns=burns,
            manual_throttle=manual,
            manual_throttle_reason=str(data.get("manual_throttle_reason") or ""),
            last_throttle_level=last_lvl,
        )


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class TokenBudgetManager:
    """Per-shade daily soft-cap guardian with lazy rollover, Holt damped-trend EWMA burn forecasting, and throttling."""

    def __init__(
        self,
        *,
        default_daily_cap: int = DEFAULT_DAILY_SOFT_CAP_TOKENS,
        per_shade_caps: Mapping[str, int] | None = None,
        state_path: Path | str | None = None,
        ewma_alpha: float = DEFAULT_EWMA_ALPHA,
        trend_beta: float = DEFAULT_TREND_BETA,
        trend_damping: float = DEFAULT_TREND_DAMPING,
        soft_threshold_ratio: float = DEFAULT_SOFT_THRESHOLD_RATIO,
        hard_threshold_ratio: float = DEFAULT_HARD_THRESHOLD_RATIO,
        forecast_horizon_turns: int = DEFAULT_FORECAST_HORIZON_TURNS,
        rollover_ratio: float = 0.0,
        max_rollover_ratio: float = 0.25,
        event_bus: Any = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._default_daily_cap = max(1, int(default_daily_cap))
        self._per_shade_caps: dict[str, int] = {}
        if per_shade_caps:
            for k, v in per_shade_caps.items():
                sid = self.resolve_shade_id(k)
                self._per_shade_caps[sid] = max(1, int(v))
        self._state_path = Path(state_path) if state_path is not None else None
        self._ewma_alpha = max(0.01, min(1.0, float(ewma_alpha)))
        self._trend_beta = max(0.0, min(1.0, float(trend_beta)))
        self._trend_damping = max(0.0, min(0.99, float(trend_damping)))
        self._soft_threshold_ratio = max(0.05, min(0.99, float(soft_threshold_ratio)))
        self._hard_threshold_ratio = max(self._soft_threshold_ratio, min(1.0, float(hard_threshold_ratio)))
        self._forecast_horizon_turns = max(1, int(forecast_horizon_turns))
        self._rollover_ratio = max(0.0, min(1.0, float(rollover_ratio)))
        self._max_rollover_ratio = max(0.0, min(1.0, float(max_rollover_ratio)))
        self._event_bus = event_bus
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._shades: dict[str, ShadeBudgetState] = {}
        self._load()

    @staticmethod
    def resolve_shade_id(shade_id: str) -> str:
        clean = str(shade_id or "").strip().lstrip("@").lower()
        if not clean:
            raise ValueError("shade_id must not be empty")
        return SHADE_BUDGET_ALIASES.get(clean, clean)

    def _today_str(self) -> str:
        now = self._clock()
        if now.tzinfo is not None:
            now = now.astimezone(timezone.utc)
        return now.strftime("%Y-%m-%d")

    def _emit(self, topic: str, payload: dict[str, Any], *, high: bool = False) -> None:
        bus = self._event_bus
        if bus is None or Event is None:
            return
        prio = Priority.HIGH if (high and Priority is not None) else (Priority.NORMAL if Priority is not None else 0)
        ev = Event(topic=topic, payload=payload, source="token_budget", priority=prio)
        if hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(bus.publish(ev))
            except Exception:
                pass

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            today = self._today_str()
            if "default_daily_cap" in raw:
                self._default_daily_cap = max(1, int(raw["default_daily_cap"]))
            shades_raw = raw.get("shades")
            if isinstance(shades_raw, dict):
                for raw_sid, sdata in shades_raw.items():
                    if not isinstance(sdata, Mapping):
                        continue
                    sid = self.resolve_shade_id(str(raw_sid))
                    cap_default = self._per_shade_caps.get(sid, self._default_daily_cap)
                    st = ShadeBudgetState.from_dict(sdata, default_day=today, default_cap=cap_default)
                    st.shade_id = sid
                    self._shades[sid] = st
        except Exception:
            logger.warning("Failed loading token budget state from %s", self._state_path, exc_info=True)

    def _persist_locked(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "version": 1,
            "default_daily_cap": self._default_daily_cap,
            "soft_threshold_ratio": self._soft_threshold_ratio,
            "hard_threshold_ratio": self._hard_threshold_ratio,
            "forecast_horizon_turns": self._forecast_horizon_turns,
            "rollover_ratio": self._rollover_ratio,
            "max_rollover_ratio": self._max_rollover_ratio,
            "shades": {sid: st.to_dict() for sid, st in sorted(self._shades.items())},
        }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting token budget state to %s", self._state_path, exc_info=True)

    def _get_or_create_locked(self, shade_id: str) -> ShadeBudgetState:
        sid = self.resolve_shade_id(shade_id)
        st = self._shades.get(sid)
        if st is None:
            cap = self._per_shade_caps.get(sid, self._default_daily_cap)
            st = ShadeBudgetState(shade_id=sid, day_str=self._today_str(), daily_cap=cap)
            self._shades[sid] = st
        return st

    def _rollover_state_locked(self, st: ShadeBudgetState, today: str, *, reset_ewma: bool = False) -> bool:
        if st.day_str == today:
            return False
        unused = max(0, int(st.daily_cap) - int(st.tokens_used))
        if self._rollover_ratio > 0.0:
            carry = min(
                int(unused * self._rollover_ratio),
                int(st.daily_cap * self._max_rollover_ratio),
            )
        else:
            carry = 0
        st.rollover_tokens = carry
        st.tokens_used = 0
        st.extra_allowance = 0
        st.turns_today = 0
        st.last_burn_tokens = 0
        st.breach_count_today = 0
        st.day_str = today
        if reset_ewma:
            st.ewma_level = 0.0
            st.ewma_trend = 0.0
            st.ewma_variance = 0.0
            st.sample_count = 0
            st.recent_burns.clear()
        else:
            st.ewma_level *= 0.5
            st.ewma_trend *= 0.5
        return True

    def rollover_if_needed(self, shade_id: str | None = None) -> list[str]:
        today = self._today_str()
        rolled: list[str] = []
        with self._lock:
            targets = [self.resolve_shade_id(shade_id)] if shade_id is not None else list(self._shades.keys())
            for sid in targets:
                st = self._get_or_create_locked(sid)
                if self._rollover_state_locked(st, today):
                    rolled.append(sid)
            if rolled:
                self._persist_locked()
        return rolled

    def force_rollover(self, new_day: str | None = None, *, reset_ewma: bool = False) -> list[str]:
        target_day = str(new_day).strip() if new_day else self._today_str()
        rolled: list[str] = []
        with self._lock:
            for sid, st in self._shades.items():
                # Ensure rollover executes even if new_day matches st.day_str
                if st.day_str == target_day:
                    st.day_str = "__force_rollover__"
                if self._rollover_state_locked(st, target_day, reset_ewma=reset_ewma):
                    rolled.append(sid)
            self._persist_locked()
        return rolled

    def _update_ewma_locked(self, st: ShadeBudgetState, burn: int) -> None:
        x = float(max(0, burn))
        if st.sample_count == 0:
            st.ewma_level = x
            st.ewma_trend = 0.0
            st.ewma_variance = 0.0
            st.sample_count = 1
        else:
            alpha = self._ewma_alpha
            beta = self._trend_beta
            phi = self._trend_damping
            prev_level = st.ewma_level
            prev_trend = st.ewma_trend
            prev_var = st.ewma_variance

            pred = max(0.0, prev_level + phi * prev_trend)
            err = x - pred
            new_level = alpha * x + (1.0 - alpha) * pred
            raw_trend = beta * (new_level - prev_level) + (1.0 - beta) * phi * prev_trend
            bound = 0.5 * max(new_level, prev_level, 1.0)
            new_trend = max(-bound, min(bound, raw_trend))
            new_var = alpha * (err * err) + (1.0 - alpha) * prev_var

            st.ewma_level = max(0.0, new_level)
            st.ewma_trend = new_trend
            st.ewma_variance = max(0.0, new_var)
            st.sample_count += 1

        st.recent_burns.append(int(burn))
        if len(st.recent_burns) > MAX_RECENT_BURNS:
            del st.recent_burns[:-MAX_RECENT_BURNS]

    def _forecast_locked(self, st: ShadeBudgetState, *, horizon_turns: int | None = None) -> BurnForecast:
        eff_h = max(1, int(horizon_turns if horizon_turns is not None else self._forecast_horizon_turns))
        remaining = st.remaining_tokens
        std = math.sqrt(max(0.0, st.ewma_variance))
        phi = self._trend_damping
        projected_next = max(0.0, st.ewma_level + phi * st.ewma_trend) if st.sample_count > 0 else 0.0

        # Confidence rises with sample count and falls with coefficient of variation
        if st.sample_count <= 0:
            confidence = 0.0
        else:
            sample_factor = min(1.0, st.sample_count / 5.0)
            cv = (std / max(st.ewma_level, 1.0)) if st.ewma_level > 0.0 else 1.0
            stability_factor = 1.0 / (1.0 + min(2.0, cv))
            confidence = max(0.05, min(1.0, sample_factor * (0.4 + 0.6 * stability_factor)))

        if remaining <= 0:
            return BurnForecast(
                shade_id=st.shade_id,
                ewma_tokens_per_turn=st.ewma_level,
                ewma_variance=st.ewma_variance,
                ewma_std=std,
                trend_per_turn=st.ewma_trend,
                projected_burn_per_turn=projected_next,
                remaining_tokens=0,
                turns_to_breach=0.0,
                will_breach_within_n=True,
                horizon_turns=eff_h,
                confidence=confidence,
                sample_count=st.sample_count,
            )

        if st.sample_count <= 0 or (st.ewma_level <= 0.0 and st.ewma_trend <= 0.0):
            return BurnForecast(
                shade_id=st.shade_id,
                ewma_tokens_per_turn=st.ewma_level,
                ewma_variance=st.ewma_variance,
                ewma_std=std,
                trend_per_turn=st.ewma_trend,
                projected_burn_per_turn=projected_next,
                remaining_tokens=remaining,
                turns_to_breach=None,
                will_breach_within_n=False,
                horizon_turns=eff_h,
                confidence=confidence,
                sample_count=st.sample_count,
            )

        max_steps = max(eff_h, 64)
        cum = 0.0
        phi_sum = 0.0
        phi_pow = 1.0
        turns_to_breach: float | None = None
        last_step_burn = projected_next
        for k in range(1, max_steps + 1):
            phi_pow *= phi
            phi_sum += phi_pow
            step_burn = max(0.0, st.ewma_level + st.ewma_trend * phi_sum)
            last_step_burn = step_burn
            if step_burn <= 0.0:
                continue
            if cum + step_burn >= float(remaining):
                frac = (float(remaining) - cum) / step_burn
                turns_to_breach = max(0.0, (k - 1) + frac)
                break
            cum += step_burn

        if turns_to_breach is None:
            steady_rate = max(0.0, st.ewma_level + st.ewma_trend * (phi / max(1e-6, 1.0 - phi)))
            tail_rate = max(steady_rate, last_step_burn)
            if tail_rate > 0.0:
                turns_to_breach = float(max_steps) + (float(remaining) - cum) / tail_rate

        will_breach = turns_to_breach is not None and turns_to_breach <= float(eff_h)
        return BurnForecast(
            shade_id=st.shade_id,
            ewma_tokens_per_turn=st.ewma_level,
            ewma_variance=st.ewma_variance,
            ewma_std=std,
            trend_per_turn=st.ewma_trend,
            projected_burn_per_turn=projected_next,
            remaining_tokens=remaining,
            turns_to_breach=turns_to_breach,
            will_breach_within_n=will_breach,
            horizon_turns=eff_h,
            confidence=confidence,
            sample_count=st.sample_count,
        )

    def forecast_burn(self, shade_id: str, *, horizon_turns: int | None = None) -> BurnForecast:
        today = self._today_str()
        with self._lock:
            st = self._get_or_create_locked(shade_id)
            if self._rollover_state_locked(st, today):
                self._persist_locked()
            return self._forecast_locked(st, horizon_turns=horizon_turns)

    def _compute_throttle_locked(
        self,
        st: ShadeBudgetState,
        forecast: BurnForecast,
        *,
        tokens_requested: int = 0,
    ) -> ThrottleLevel:
        eff_cap = st.effective_cap
        remaining = st.remaining_tokens
        util = float(st.tokens_used) / float(eff_cap)
        projected_util = float(st.tokens_used + max(0, tokens_requested)) / float(eff_cap)

        if (
            remaining <= 0
            or util >= self._hard_threshold_ratio
            or (st.tokens_used + max(0, tokens_requested)) > eff_cap
            or (forecast.turns_to_breach is not None and forecast.turns_to_breach <= 1.0)
        ):
            auto_level = ThrottleLevel.HARD
        elif (
            util >= self._soft_threshold_ratio
            or projected_util >= self._soft_threshold_ratio
            or forecast.will_breach_within_n
        ):
            auto_level = ThrottleLevel.SOFT
        else:
            auto_level = ThrottleLevel.NONE

        if st.manual_throttle:
            manual_lvl = parse_throttle_level(st.manual_throttle)
            return stricter_throttle(auto_level, manual_lvl)
        return auto_level

    def _record_throttle_transition_locked(self, st: ShadeBudgetState, new_level: ThrottleLevel) -> tuple[str, str] | None:
        prev = st.last_throttle_level
        nxt = new_level.value
        if prev != nxt:
            st.last_throttle_level = nxt
            return (prev, nxt)
        return None

    def compute_throttle_level(self, shade_id: str, *, tokens_requested: int = 0) -> ThrottleLevel:
        today = self._today_str()
        with self._lock:
            st = self._get_or_create_locked(shade_id)
            if self._rollover_state_locked(st, today):
                self._persist_locked()
            fc = self._forecast_locked(st)
            return self._compute_throttle_locked(st, fc, tokens_requested=tokens_requested)

    def check_budget(
        self,
        shade_id: str,
        tokens_requested: int,
        *,
        essential: bool = False,
        horizon_turns: int | None = None,
    ) -> BudgetDecision:
        req = max(0, int(tokens_requested))
        today = self._today_str()
        transition: tuple[str, str] | None = None
        sid = self.resolve_shade_id(shade_id)
        with self._lock:
            st = self._get_or_create_locked(sid)
            changed = self._rollover_state_locked(st, today)
            fc = self._forecast_locked(st, horizon_turns=horizon_turns)
            eff_cap = st.effective_cap
            remaining = st.remaining_tokens
            util = float(st.tokens_used) / float(eff_cap)
            throttle = self._compute_throttle_locked(st, fc, tokens_requested=req)
            manual_blocked = st.manual_throttle == ThrottleLevel.BLOCKED.value
            over_cap = req > remaining or st.tokens_used >= eff_cap

            essential_override = False
            if (manual_blocked or over_cap) and not essential:
                allowed = False
                if manual_blocked:
                    throttle = ThrottleLevel.BLOCKED
                    reason = (
                        f"Budget blocked by manual throttle for {sid}"
                        + (f": {st.manual_throttle_reason}" if st.manual_throttle_reason else ".")
                    )
                else:
                    reason = (
                        f"Token budget exceeded for {sid}: requested {req:,} tokens, "
                        f"remaining {remaining:,} ({st.tokens_used:,}/{eff_cap:,} used today)."
                    )
            else:
                allowed = True
                if essential and (manual_blocked or over_cap):
                    essential_override = True
                    reason = (
                        f"Essential workload override for {sid}: allowing {req:,} tokens "
                        f"despite budget state ({st.tokens_used:,}/{eff_cap:,} used)."
                    )
                elif throttle == ThrottleLevel.HARD:
                    reason = (
                        f"Hard throttle active for {sid} ({util * 100:.1f}% used, "
                        f"remaining {remaining:,}/{eff_cap:,})."
                    )
                elif throttle == ThrottleLevel.SOFT:
                    ttb = f"{fc.turns_to_breach:.1f}t" if fc.turns_to_breach is not None else "n/a"
                    reason = (
                        f"Soft throttle active for {sid} ({util * 100:.1f}% used, "
                        f"EWMA {fc.ewma_tokens_per_turn:,.0f}/turn, breach in {ttb})."
                    )
                else:
                    reason = f"Within budget for {sid} ({remaining:,}/{eff_cap:,} remaining)."

            transition = self._record_throttle_transition_locked(st, throttle)
            if changed or transition is not None:
                self._persist_locked()

            decision = BudgetDecision(
                allowed=allowed,
                shade_id=sid,
                tokens_requested=req,
                tokens_used=int(st.tokens_used),
                daily_cap=int(st.daily_cap),
                effective_cap=eff_cap,
                remaining_tokens=remaining,
                utilization_ratio=util,
                throttle_level=throttle,
                policy=policy_for_level(throttle),
                forecast=fc,
                reason=reason,
                essential_override=essential_override,
            )

        if transition is not None:
            self._emit(
                "celestia.token_budget.throttle_changed",
                {
                    "shade_id": sid,
                    "previous_level": transition[0],
                    "new_level": transition[1],
                    "tokens_used": decision.tokens_used,
                    "effective_cap": decision.effective_cap,
                },
                high=(transition[1] in ("hard", "blocked")),
            )
        if not decision.allowed:
            self._emit(
                "celestia.token_budget.rejected",
                decision.to_dict(),
                high=True,
            )
        return decision

    def record_burn(
        self,
        shade_id: str,
        tokens_used: int,
        *,
        turn_increment: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        burn = max(0, int(tokens_used))
        today = self._today_str()
        sid = self.resolve_shade_id(shade_id)
        with self._lock:
            st = self._get_or_create_locked(sid)
            self._rollover_state_locked(st, today)
            prev_used = int(st.tokens_used)
            eff_cap = st.effective_cap
            st.tokens_used = prev_used + burn
            st.last_burn_tokens = burn
            if turn_increment:
                st.turns_today += 1
                self._update_ewma_locked(st, burn)
            if st.tokens_used > eff_cap and prev_used <= eff_cap:
                st.breach_count_today += 1
            elif st.tokens_used > eff_cap and burn > 0:
                st.breach_count_today += 1
            fc = self._forecast_locked(st)
            throttle = self._compute_throttle_locked(st, fc)
            transition = self._record_throttle_transition_locked(st, throttle)
            self._persist_locked()

            receipt = {
                "ok": True,
                "shade_id": sid,
                "tokens_burned": burn,
                "tokens_used": int(st.tokens_used),
                "daily_cap": int(st.daily_cap),
                "effective_cap": eff_cap,
                "remaining_tokens": st.remaining_tokens,
                "utilization_ratio": round(float(st.tokens_used) / float(eff_cap), 4),
                "turns_today": int(st.turns_today),
                "breached": st.tokens_used > eff_cap,
                "breach_count_today": int(st.breach_count_today),
                "throttle_level": throttle.value,
                "policy": policy_for_level(throttle).to_dict(),
                "forecast": fc.to_dict(),
                "metadata": dict(metadata) if metadata else {},
            }

        if transition is not None:
            self._emit(
                "celestia.token_budget.throttle_changed",
                {
                    "shade_id": sid,
                    "previous_level": transition[0],
                    "new_level": transition[1],
                    "tokens_used": receipt["tokens_used"],
                    "effective_cap": receipt["effective_cap"],
                },
                high=(transition[1] in ("hard", "blocked")),
            )
        return receipt

    def set_daily_cap(self, shade_id: str, daily_cap: int) -> dict[str, Any]:
        sid = self.resolve_shade_id(shade_id)
        cap = max(1, int(daily_cap))
        today = self._today_str()
        with self._lock:
            self._per_shade_caps[sid] = cap
            st = self._get_or_create_locked(sid)
            self._rollover_state_locked(st, today)
            st.daily_cap = cap
            self._persist_locked()
        return self.get_shade_status(sid)

    def grant_allowance(self, shade_id: str, extra_tokens: int) -> dict[str, Any]:
        sid = self.resolve_shade_id(shade_id)
        extra = max(0, int(extra_tokens))
        today = self._today_str()
        with self._lock:
            st = self._get_or_create_locked(sid)
            self._rollover_state_locked(st, today)
            st.extra_allowance = int(st.extra_allowance) + extra
            self._persist_locked()
        return self.get_shade_status(sid)

    def set_manual_throttle(
        self,
        shade_id: str,
        level: ThrottleLevel | str,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        sid = self.resolve_shade_id(shade_id)
        parsed = parse_throttle_level(level)
        today = self._today_str()
        with self._lock:
            st = self._get_or_create_locked(sid)
            self._rollover_state_locked(st, today)
            if parsed == ThrottleLevel.NONE:
                st.manual_throttle = None
                st.manual_throttle_reason = ""
            else:
                st.manual_throttle = parsed.value
                st.manual_throttle_reason = str(reason or "").strip()[:240]
            fc = self._forecast_locked(st)
            eff_lvl = self._compute_throttle_locked(st, fc)
            transition = self._record_throttle_transition_locked(st, eff_lvl)
            self._persist_locked()
        if transition is not None:
            self._emit(
                "celestia.token_budget.throttle_changed",
                {
                    "shade_id": sid,
                    "previous_level": transition[0],
                    "new_level": transition[1],
                    "manual": True,
                    "reason": reason,
                },
                high=(transition[1] in ("hard", "blocked")),
            )
        return self.get_shade_status(sid)

    def clear_manual_throttle(self, shade_id: str) -> dict[str, Any]:
        return self.set_manual_throttle(shade_id, ThrottleLevel.NONE, reason="")

    def sync_usage(
        self,
        shade_id: str,
        *,
        tokens_used: int,
        daily_cap: int | None = None,
        extra_allowance: int | None = None,
        day_str: str | None = None,
        reset_ewma: bool = False,
    ) -> dict[str, Any]:
        """Synchronize authoritative external usage/cap counters into this guardian without double-counting."""
        sid = self.resolve_shade_id(shade_id)
        with self._lock:
            st = self._get_or_create_locked(sid)
            if day_str is not None and str(day_str).strip():
                st.day_str = str(day_str).strip()
            if daily_cap is not None:
                st.daily_cap = max(1, int(daily_cap))
            st.tokens_used = max(0, int(tokens_used))
            if extra_allowance is not None:
                st.extra_allowance = max(0, int(extra_allowance))
            if reset_ewma:
                st.ewma_level = 0.0
                st.ewma_trend = 0.0
                st.ewma_variance = 0.0
                st.sample_count = 0
                st.recent_burns.clear()
                st.turns_today = 0
                st.last_burn_tokens = 0
                st.breach_count_today = 0
            fc = self._forecast_locked(st)
            st.last_throttle_level = self._compute_throttle_locked(st, fc).value
            self._persist_locked()
        return self.get_shade_status(sid)

    def reset_shade(self, shade_id: str, *, reset_ewma: bool = True) -> dict[str, Any]:
        sid = self.resolve_shade_id(shade_id)
        with self._lock:
            cap = self._per_shade_caps.get(sid, self._default_daily_cap)
            st = self._get_or_create_locked(sid)
            st.day_str = self._today_str()
            st.daily_cap = cap
            st.tokens_used = 0
            st.rollover_tokens = 0
            st.extra_allowance = 0
            st.turns_today = 0
            st.last_burn_tokens = 0
            st.breach_count_today = 0
            st.manual_throttle = None
            st.manual_throttle_reason = ""
            st.last_throttle_level = ThrottleLevel.NONE.value
            if reset_ewma:
                st.ewma_level = 0.0
                st.ewma_trend = 0.0
                st.ewma_variance = 0.0
                st.sample_count = 0
                st.recent_burns.clear()
            self._persist_locked()
        return self.get_shade_status(sid)

    def reset_all(self, *, reset_ewma: bool = True) -> dict[str, Any]:
        with self._lock:
            for sid in list(self._shades.keys()):
                self.reset_shade(sid, reset_ewma=reset_ewma)
        return self.get_status()

    def known_shades(self) -> list[str]:
        with self._lock:
            return sorted(self._shades.keys())

    def get_shade_status(self, shade_id: str) -> dict[str, Any]:
        sid = self.resolve_shade_id(shade_id)
        today = self._today_str()
        with self._lock:
            st = self._get_or_create_locked(sid)
            if self._rollover_state_locked(st, today):
                self._persist_locked()
            fc = self._forecast_locked(st)
            throttle = self._compute_throttle_locked(st, fc)
            eff_cap = st.effective_cap
            util = float(st.tokens_used) / float(eff_cap)
            return {
                "shade_id": sid,
                "day_str": st.day_str,
                "daily_cap": int(st.daily_cap),
                "rollover_tokens": int(st.rollover_tokens),
                "extra_allowance": int(st.extra_allowance),
                "effective_cap": eff_cap,
                "tokens_used": int(st.tokens_used),
                "remaining_tokens": st.remaining_tokens,
                "utilization_ratio": round(util, 4),
                "utilization_pct": round(util * 100.0, 1),
                "turns_today": int(st.turns_today),
                "last_burn_tokens": int(st.last_burn_tokens),
                "breached": st.tokens_used > eff_cap,
                "breach_count_today": int(st.breach_count_today),
                "manual_throttle": st.manual_throttle,
                "manual_throttle_reason": st.manual_throttle_reason,
                "throttle_level": throttle.value,
                "policy": policy_for_level(throttle).to_dict(),
                "forecast": fc.to_dict(),
            }

    def get_status(self) -> dict[str, Any]:
        today = self._today_str()
        with self._lock:
            changed = False
            for st in self._shades.values():
                if self._rollover_state_locked(st, today):
                    changed = True
            if changed:
                self._persist_locked()
            sids = sorted(self._shades.keys())
        shades_out = {sid: self.get_shade_status(sid) for sid in sids}
        agg_used = sum(s["tokens_used"] for s in shades_out.values())
        agg_cap = sum(s["effective_cap"] for s in shades_out.values())
        agg_util = (float(agg_used) / float(agg_cap)) if agg_cap > 0 else 0.0
        return {
            "ok": True,
            "date": today,
            "default_daily_cap": self._default_daily_cap,
            "soft_threshold_ratio": self._soft_threshold_ratio,
            "hard_threshold_ratio": self._hard_threshold_ratio,
            "forecast_horizon_turns": self._forecast_horizon_turns,
            "aggregate_used_tokens": agg_used,
            "aggregate_effective_cap_tokens": agg_cap,
            "aggregate_utilization_ratio": round(agg_util, 4),
            "shades": shades_out,
        }


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="celestia token-budget",
        description="Inspect or manually throttle per-shade Celestia token soft-cap budgets.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print per-shade token budget usage, EWMA burn forecast, and throttle status.",
    )
    parser.add_argument(
        "--throttle-shade",
        dest="throttle_shade",
        default=None,
        help="Shade name or alias to throttle (e.g. logos, reason, asmoday, istaroth, naberius, ronova, gremory).",
    )
    parser.add_argument(
        "--level",
        default="hard",
        choices=[lvl.value for lvl in ThrottleLevel],
        help="Throttle level to apply with --throttle-shade (default: hard; use 'none' to clear).",
    )
    parser.add_argument(
        "--reason",
        default="",
        help="Optional reason recorded with the manual throttle action.",
    )
    parser.add_argument(
        "--state-path",
        dest="state_path",
        default=None,
        help=f"Path to token budget state JSON (default: {DEFAULT_TOKEN_BUDGET_STATE_PATH}).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _format_status_table(status: Mapping[str, Any]) -> str:
    shades = status.get("shades") or {}
    lines = [
        f"Celestia Token Budget Status ({status.get('date', '')})",
        f"Default Daily Soft Cap: {int(status.get('default_daily_cap') or 0):,} tok "
        f"| Soft: {float(status.get('soft_threshold_ratio') or 0) * 100:.0f}% "
        f"| Hard: {float(status.get('hard_threshold_ratio') or 0) * 100:.0f}%",
        f"Aggregate: {int(status.get('aggregate_used_tokens') or 0):,} / "
        f"{int(status.get('aggregate_effective_cap_tokens') or 0):,} tok "
        f"({float(status.get('aggregate_utilization_ratio') or 0) * 100:.1f}%)",
        "-" * 88,
        f"{'SHADE':<12} {'USED / CAP':>23} {'UTIL':>7} {'EWMA/TURN':>11} {'TTB':>7} {'THROTTLE':<10}",
        "-" * 88,
    ]
    if not shades:
        lines.append("(no shade budget entries recorded yet)")
    for sid, info in shades.items():
        fc = info.get("forecast") or {}
        ttb = fc.get("turns_to_breach")
        ttb_str = f"{float(ttb):.1f}t" if ttb is not None else "-"
        used_cap = f"{int(info.get('tokens_used') or 0):,}/{int(info.get('effective_cap') or 0):,}"
        ewma_str = f"{float(fc.get('ewma_tokens_per_turn') or 0):,.0f}"
        manual_mark = "*" if info.get("manual_throttle") else ""
        lines.append(
            f"{sid:<12} {used_cap:>23} {float(info.get('utilization_pct') or 0):>6.1f}% "
            f"{ewma_str:>11} {ttb_str:>7} {str(info.get('throttle_level') or 'none') + manual_mark:<10}"
        )
    return "\n".join(lines)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    manager: TokenBudgetManager | None = None,
    state_path: Path | str | None = None,
    out: TextIO | None = None,
) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0].lower() == "celestia":
        raw_args = raw_args[1:]
    if raw_args and raw_args[0].lower() == "token-budget":
        raw_args = raw_args[1:]

    parser = build_cli_parser()
    args = parser.parse_args(raw_args)
    eff_path = args.state_path or state_path or DEFAULT_TOKEN_BUDGET_STATE_PATH
    mgr = manager if manager is not None else TokenBudgetManager(state_path=eff_path)
    stream = out if out is not None else sys.stdout

    if args.throttle_shade:
        lvl = parse_throttle_level(args.level)
        if lvl == ThrottleLevel.NONE:
            res = mgr.clear_manual_throttle(args.throttle_shade)
            action = "cleared"
        else:
            res = mgr.set_manual_throttle(args.throttle_shade, lvl, reason=args.reason)
            action = "set"
        if args.as_json:
            stream.write(json.dumps({"ok": True, "action": action, "shade": res}, indent=2) + "\n")
        else:
            stream.write(
                f"Throttle {action} for {res['shade_id']}: level={res['throttle_level']} "
                f"(manual={res['manual_throttle'] or 'none'}, "
                f"usage={res['tokens_used']:,}/{res['effective_cap']:,} tok)\n"
            )
        if not args.status:
            return 0

    status = mgr.get_status()
    if args.as_json:
        stream.write(json.dumps(status, indent=2) + "\n")
    else:
        stream.write(_format_status_table(status) + "\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
