from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
import re
import threading
import time
from typing import Any

from core.cognition.epistemic_calibrator import EpistemicCalibrator
from core.cognition.escalator_claim_guard_sibling import guard_escalation_with_verification
from core.cognition.mcts_search import (
    get_mcts_telemetry_snapshot,
    run_adaptive_mcts,
    run_compound_autofix_search,
)

GEARS: tuple[str, ...] = ("reflex", "verify", "branch_and_critic")
ESCALATED_GEARS: tuple[str, ...] = ("verify", "branch_and_critic")

_TASK_KIND_ENTROPY: dict[str, float] = {
    "chat": 0.06,
    "creative": 0.18,
    "vision": 0.22,
    "coding": 0.30,
    "research": 0.34,
    "debugging": 0.40,
}

_COMPLEX_TERMS_RE = re.compile(
    r"\b("
    r"architect(?:ure|ural)?|concurren(?:t|cy)|deadlock|race\s+condition|distributed|"
    r"consensus|migration|rollback|dead-?letter|idempoten(?:t|cy)|invariant|"
    r"complexity|big-?o|algorithm|heuristic|optimiz(?:e|ation)|refactor|"
    r"security|auth(?:entication|orization)|sandbox|isolation|memory\s+leak|"
    r"latency|throughput|scale|shard|cache\s+invalidation|transaction|"
    r"trade-?offs?|benchmark|proof|verify|root\s+cause|multi-?step|state\s+machine"
    r")\b",
    re.I,
)

_CONSTRAINT_RE = re.compile(
    r"\b("
    r"without|must\s+not|ensure|guarantee|preserve|backward[- ]compat|"
    r"edge[- ]case|fallback|graceful|strictly|constraint|otherwise|except|unless|"
    r"while\s+keeping|at\s+most|at\s+least|zero\s+regression"
    r")\b",
    re.I,
)

_CODE_OR_TRACE_RE = re.compile(
    r"(```|traceback|exception:|assertionerror|typeerror|keyerror|valueerror|file\s+\".+\",\s+line\s+\d+|def\s+\w+\(|class\s+\w+)",
    re.I,
)

_CLAUSE_SPLIT_RE = re.compile(r"[.;\n?]+|\b(?:and|then|also|additionally|however|because)\b", re.I)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class ComputeDecision:
    gear: str
    entropy: float
    components: dict[str, float]
    thresholds: dict[str, float]
    threshold_deltas: dict[str, float]
    voi_flip_rates: dict[str, float | None]
    celestia_params: dict[str, Any]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "gear": self.gear,
            "entropy": self.entropy,
            "components": dict(self.components),
            "thresholds": dict(self.thresholds),
            "threshold_deltas": dict(self.threshold_deltas),
            "voi_flip_rates": dict(self.voi_flip_rates),
            "celestia_params": dict(self.celestia_params),
            "reason": self.reason,
        }


class ComputeEscalator:
    """Entropy-gated test-time compute escalator with adaptive VoI flip tracking."""

    def __init__(
        self,
        *,
        base_verify_threshold: float = 0.38,
        base_branch_threshold: float = 0.68,
        min_voi_samples: int = 4,
        window_size: int = 32,
        target_flip_rate: float = 0.25,
        high_flip_rate: float = 0.65,
        max_tighten: float = 0.22,
        calibrator: EpistemicCalibrator | None = None,
    ) -> None:
        self.base_verify_threshold = _clamp01(base_verify_threshold)
        self.base_branch_threshold = max(self.base_verify_threshold + 0.12, _clamp01(base_branch_threshold))
        self.min_voi_samples = max(1, int(min_voi_samples))
        self.window_size = max(4, int(window_size))
        self.target_flip_rate = max(0.05, min(0.5, float(target_flip_rate)))
        self.high_flip_rate = max(self.target_flip_rate + 0.1, min(0.95, float(high_flip_rate)))
        self.max_tighten = max(0.02, min(0.35, float(max_tighten)))
        self._calibrator = calibrator
        self._lock = threading.RLock()
        self._history: dict[str, deque[dict[str, Any]]] = {
            gear: deque(maxlen=self.window_size) for gear in ESCALATED_GEARS
        }

    def score_complexity(self, user_text: str) -> float:
        text = str(user_text or "").strip()
        if not text:
            return 0.0
        words = text.split()
        word_count = len(words)
        if word_count <= 5 and not _COMPLEX_TERMS_RE.search(text) and not _CODE_OR_TRACE_RE.search(text):
            return round(min(0.05, word_count * 0.008), 4)

        length_score = min(0.28, max(0.0, (word_count - 6) / 140.0) * 0.28)
        clauses = sum(1 for part in _CLAUSE_SPLIT_RE.split(text) if len(part.strip()) >= 8)
        clause_score = min(0.20, max(0, clauses - 1) * 0.05)
        term_hits = len(set(m.group(0).lower() for m in _COMPLEX_TERMS_RE.finditer(text)))
        term_score = min(0.30, term_hits * 0.08)
        constraint_hits = len(set(m.group(0).lower() for m in _CONSTRAINT_RE.finditer(text)))
        constraint_score = min(0.14, constraint_hits * 0.05)
        code_score = 0.16 if _CODE_OR_TRACE_RE.search(text) else 0.0
        return round(_clamp01(length_score + clause_score + term_score + constraint_score + code_score), 4)

    def score_entropy(
        self,
        user_text: str = "",
        *,
        task_kind: str = "chat",
        complexity: float | None = None,
        error_streak: int = 0,
        failure_rate: float = 0.0,
        failure_samples: int = 0,
        confidence: float | None = None,
        uncertainty: float | None = None,
        domain: str | None = None,
        calibrator: EpistemicCalibrator | None = None,
    ) -> tuple[float, dict[str, float]]:
        kind = str(task_kind or "chat").strip().lower()
        kind_base = _TASK_KIND_ENTROPY.get(kind, 0.16)
        comp_raw = _clamp01(complexity) if complexity is not None else self.score_complexity(user_text)
        comp_contrib = round(0.34 * comp_raw, 4)
        streak_clean = max(0, int(error_streak or 0))
        streak_boost = round(min(0.42, streak_clean * 0.14), 4)
        fail_conf = 1.0 if int(failure_samples or 0) <= 0 else min(1.0, float(failure_samples) / 3.0)
        telemetry_boost = round(min(0.28, _clamp01(failure_rate) * fail_conf * 0.28), 4)
        active_calibrator = calibrator if calibrator is not None else self._calibrator
        eff_domain = domain if domain is not None else kind
        raw_conf: float | None = None
        calibrated_conf: float | None = None
        if confidence is not None:
            raw_conf = _clamp01(confidence)
            if active_calibrator is not None:
                calibrated_conf = active_calibrator.calibrate(eff_domain, raw_conf)
            else:
                calibrated_conf = raw_conf
        epistemic_uncertainty = 0.0
        if calibrated_conf is not None:
            epistemic_uncertainty = max(epistemic_uncertainty, 1.0 - calibrated_conf)
        if uncertainty is not None:
            epistemic_uncertainty = max(epistemic_uncertainty, _clamp01(uncertainty))
        epistemic_boost = round(min(0.85, epistemic_uncertainty * 0.90), 4)
        entropy = round(_clamp01(kind_base + comp_contrib + streak_boost + telemetry_boost + epistemic_boost), 4)
        components = {
            "task_kind_base": round(kind_base, 4),
            "complexity_raw": round(comp_raw, 4),
            "complexity_boost": comp_contrib,
            "error_streak": float(streak_clean),
            "error_streak_boost": streak_boost,
            "failure_rate": round(_clamp01(failure_rate), 4),
            "telemetry_boost": telemetry_boost,
            "epistemic_uncertainty": round(epistemic_uncertainty, 4),
            "epistemic_boost": epistemic_boost,
        }
        if raw_conf is not None and calibrated_conf is not None:
            components["raw_confidence"] = round(raw_conf, 4)
            components["calibrated_confidence"] = round(calibrated_conf, 4)
        return entropy, components

    def _gear_flip_rate_unlocked(self, gear: str) -> tuple[int, int, float | None]:
        hist = self._history[gear]
        n = len(hist)
        flips = sum(1 for item in hist if item["flipped"])
        return n, flips, (round(flips / n, 4) if n > 0 else None)

    def _adjust_threshold_unlocked(self, base: float, gear: str) -> float:
        n, _, flip_rate = self._gear_flip_rate_unlocked(gear)
        if n < self.min_voi_samples or flip_rate is None:
            return base
        if flip_rate < self.target_flip_rate:
            delta = ((self.target_flip_rate - flip_rate) / self.target_flip_rate) * self.max_tighten
            return base + delta
        if flip_rate > self.high_flip_rate:
            delta = ((flip_rate - self.high_flip_rate) / (1.0 - self.high_flip_rate)) * (self.max_tighten * 0.35)
            return base - delta
        return base

    def effective_thresholds(self) -> tuple[float, float]:
        with self._lock:
            v_raw = self._adjust_threshold_unlocked(self.base_verify_threshold, "verify")
            b_raw = self._adjust_threshold_unlocked(self.base_branch_threshold, "branch_and_critic")
        verify_th = round(max(0.25, min(0.72, v_raw)), 4)
        branch_th = round(max(max(verify_th + 0.12, 0.50), min(0.94, b_raw)), 4)
        return verify_th, branch_th

    @staticmethod
    def _celestia_params_for_gear(gear: str) -> dict[str, Any]:
        if gear == "branch_and_critic":
            return {"use_reasoner": True, "branches": 3, "depth": 2, "verify_code": True}
        if gear == "verify":
            return {"use_reasoner": True, "branches": 2, "depth": 1, "verify_code": True}
        return {"use_reasoner": False, "branches": 1, "depth": 1, "verify_code": False}

    def select_compute_gear(
        self,
        user_text: str = "",
        *,
        task_kind: str = "chat",
        complexity: float | None = None,
        error_streak: int = 0,
        failure_rate: float = 0.0,
        failure_samples: int = 0,
        confidence: float | None = None,
        uncertainty: float | None = None,
        domain: str | None = None,
        calibrator: EpistemicCalibrator | None = None,
        candidates: Sequence[Any] | None = None,
        score_fn: Callable[[Any], float] | None = None,
        mode: str = "live",
        max_nodes: int | None = None,
        autofix_repo_root: str | None = None,
        traceback_text: str = "",
        test_cmd: Sequence[str] | str | None = None,
        claim_text: str | None = None,
        claim_repo_root: str | Path | None = None,
        claim_report: Any | None = None,
        verify_claims: bool | None = None,
        require_verified_evidence: bool = False,
    ) -> dict[str, Any]:
        entropy, components = self.score_entropy(
            user_text,
            task_kind=task_kind,
            complexity=complexity,
            error_streak=error_streak,
            failure_rate=failure_rate,
            failure_samples=failure_samples,
            confidence=confidence,
            uncertainty=uncertainty,
            domain=domain,
            calibrator=calibrator,
        )
        with self._lock:
            verify_th, branch_th = self.effective_thresholds()
            flip_rates: dict[str, float | None] = {
                g: self._gear_flip_rate_unlocked(g)[2] for g in ESCALATED_GEARS
            }
        threshold_deltas = {
            "verify": round(verify_th - self.base_verify_threshold, 4),
            "branch_and_critic": round(branch_th - self.base_branch_threshold, 4),
        }

        if entropy >= branch_th:
            gear = "branch_and_critic"
            reason = (
                f"High entropy ({entropy:.2f} >= {branch_th:.2f}) escalated to branch_and_critic "
                f"(streak={int(components['error_streak'])}, fail_rate={components['failure_rate']:.2f})."
            )
        elif entropy >= verify_th:
            gear = "verify"
            reason = (
                f"Elevated entropy ({entropy:.2f} >= {verify_th:.2f}) escalated to verify "
                f"(kind={task_kind}, comp={components['complexity_raw']:.2f})."
            )
        else:
            gear = "reflex"
            reason = f"Low entropy ({entropy:.2f} < {verify_th:.2f}); keeping single-pass reflex gear."

        claim_guard = None
        if gear in ESCALATED_GEARS:
            claim_guard = guard_escalation_with_verification(
                proposed_gear=gear,
                user_text=user_text,
                claim_text=claim_text,
                repo_root=claim_repo_root if claim_repo_root is not None else autofix_repo_root,
                claim_report=claim_report,
                verify_claims=verify_claims,
                require_verified_evidence=require_verified_evidence,
                entropy=entropy,
            )
            if claim_guard.blocked:
                gear = claim_guard.guarded_gear
                reason = f"{reason} {claim_guard.reason}"
            elif claim_guard.checked and claim_guard.verified_count > 0:
                reason = f"{reason} {claim_guard.reason}"

        decision = ComputeDecision(
            gear=gear,
            entropy=entropy,
            components=components,
            thresholds={"verify": verify_th, "branch_and_critic": branch_th},
            threshold_deltas=threshold_deltas,
            voi_flip_rates=flip_rates,
            celestia_params=self._celestia_params_for_gear(gear),
            reason=reason,
        ).to_dict()
        if claim_guard is not None and claim_guard.checked:
            decision["claim_guard"] = claim_guard.to_dict()
            decision["verified_evidence"] = list(claim_guard.evidence)
        if candidates is not None:
            cal_conf = components.get("calibrated_confidence", max(0.0, min(1.0, 1.0 - entropy)))
            decision["mcts_result"] = run_adaptive_mcts(
                candidates,
                score_fn=score_fn,
                calibrated_confidence=cal_conf,
                mode=mode,
                max_nodes=max_nodes,
                gear=gear,
            )
        if autofix_repo_root and traceback_text and gear == "branch_and_critic":
            decision["autofix_result"] = run_compound_autofix_search(
                autofix_repo_root,
                traceback_text,
                test_cmd=test_cmd,
                max_nodes=max(8, int(max_nodes)) if max_nodes is not None else 12,
            )
        return decision

    def record_outcome(
        self,
        gear: str,
        *,
        flipped: bool,
        task_kind: str = "chat",
        latency_ms: float = 0.0,
        note: str = "",
    ) -> dict[str, Any]:
        norm_gear = str(gear or "").strip().lower()
        if norm_gear in self._history:
            with self._lock:
                self._history[norm_gear].append(
                    {
                        "flipped": bool(flipped),
                        "task_kind": str(task_kind or "chat").strip().lower(),
                        "latency_ms": max(0.0, float(latency_ms or 0.0)),
                        "note": str(note or "")[:160],
                        "ts": time.time(),
                    }
                )
        return self.get_voi_stats()

    def get_voi_stats(self) -> dict[str, Any]:
        with self._lock:
            verify_th, branch_th = self.effective_thresholds()
            gears_summary: dict[str, dict[str, Any]] = {}
            total_escalations = 0
            total_flips = 0
            for g in ESCALATED_GEARS:
                n, flips, rate = self._gear_flip_rate_unlocked(g)
                gears_summary[g] = {"samples": n, "flips": flips, "flip_rate": rate}
                total_escalations += n
                total_flips += flips
        return {
            "base_thresholds": {
                "verify": self.base_verify_threshold,
                "branch_and_critic": self.base_branch_threshold,
            },
            "effective_thresholds": {"verify": verify_th, "branch_and_critic": branch_th},
            "threshold_deltas": {
                "verify": round(verify_th - self.base_verify_threshold, 4),
                "branch_and_critic": round(branch_th - self.base_branch_threshold, 4),
            },
            "gears": gears_summary,
            "total_escalations": total_escalations,
            "total_flips": total_flips,
            "mcts": get_mcts_telemetry_snapshot(),
        }


_DEFAULT_ESCALATOR = ComputeEscalator()


def select_compute_gear(
    user_text: str = "",
    *,
    task_kind: str = "chat",
    complexity: float | None = None,
    error_streak: int = 0,
    failure_rate: float = 0.0,
    failure_samples: int = 0,
    confidence: float | None = None,
    uncertainty: float | None = None,
    domain: str | None = None,
    calibrator: EpistemicCalibrator | None = None,
    escalator: ComputeEscalator | None = None,
    candidates: Sequence[Any] | None = None,
    score_fn: Callable[[Any], float] | None = None,
    mode: str = "live",
    max_nodes: int | None = None,
    claim_text: str | None = None,
    claim_repo_root: str | Path | None = None,
    claim_report: Any | None = None,
    verify_claims: bool | None = None,
    require_verified_evidence: bool = False,
) -> dict[str, Any]:
    target = escalator if escalator is not None else _DEFAULT_ESCALATOR
    return target.select_compute_gear(
        user_text,
        task_kind=task_kind,
        complexity=complexity,
        error_streak=error_streak,
        failure_rate=failure_rate,
        failure_samples=failure_samples,
        confidence=confidence,
        uncertainty=uncertainty,
        domain=domain,
        calibrator=calibrator,
        candidates=candidates,
        score_fn=score_fn,
        mode=mode,
        max_nodes=max_nodes,
        claim_text=claim_text,
        claim_repo_root=claim_repo_root,
        claim_report=claim_report,
        verify_claims=verify_claims,
        require_verified_evidence=require_verified_evidence,
    )


def record_voi_outcome(
    gear: str,
    *,
    flipped: bool,
    task_kind: str = "chat",
    latency_ms: float = 0.0,
    note: str = "",
    escalator: ComputeEscalator | None = None,
) -> dict[str, Any]:
    target = escalator if escalator is not None else _DEFAULT_ESCALATOR
    return target.record_outcome(
        gear,
        flipped=flipped,
        task_kind=task_kind,
        latency_ms=latency_ms,
        note=note,
    )
