"""Domain-level Brier-score and ECE epistemic confidence calibrator."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time
from typing import Any


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _norm_domain(domain: str) -> str:
    cleaned = str(domain or "").strip().lower()
    return cleaned if cleaned else "general"


@dataclass(frozen=True)
class CalibrationObservation:
    predicted_confidence: float
    outcome: float
    ts: float


class EpistemicCalibrator:
    """Tracks per-domain Brier score and ECE to shrink overconfident estimates."""

    def __init__(
        self,
        *,
        window_size: int = 128,
        num_bins: int = 10,
        prior_strength: float = 2.0,
        min_samples: int = 1,
        brier_alert_threshold: float = 0.25,
    ) -> None:
        self.window_size = max(4, int(window_size))
        self.num_bins = max(2, min(50, int(num_bins)))
        self.prior_strength = max(0.0, float(prior_strength))
        self.min_samples = max(1, int(min_samples))
        self.brier_alert_threshold = _clamp01(brier_alert_threshold)
        self._lock = threading.RLock()
        self._history: dict[str, deque[CalibrationObservation]] = {}

    def record_outcome(
        self,
        domain: str,
        predicted_confidence: float,
        outcome: int | float | bool,
    ) -> dict[str, Any]:
        dom = _norm_domain(domain)
        conf = _clamp01(predicted_confidence)
        y = (1.0 if outcome else 0.0) if isinstance(outcome, bool) else _clamp01(float(outcome))
        obs = CalibrationObservation(predicted_confidence=conf, outcome=y, ts=time.time())
        with self._lock:
            buf = self._history.get(dom)
            if buf is None:
                buf = deque(maxlen=self.window_size)
                self._history[dom] = buf
            buf.append(obs)
            return self._compute_domain_stats_unlocked(dom, list(buf))

    def _compute_ece(
        self,
        obs: list[CalibrationObservation],
    ) -> tuple[float, list[dict[str, Any]]]:
        n = len(obs)
        if n == 0:
            return 0.0, []
        k = self.num_bins
        buckets: list[list[CalibrationObservation]] = [[] for _ in range(k)]
        for item in obs:
            idx = int(item.predicted_confidence * k)
            if idx >= k:
                idx = k - 1
            buckets[idx].append(item)

        ece = 0.0
        bins_out: list[dict[str, Any]] = []
        for idx, bucket in enumerate(buckets):
            count = len(bucket)
            if count == 0:
                continue
            mean_conf = sum(o.predicted_confidence for o in bucket) / count
            mean_acc = sum(o.outcome for o in bucket) / count
            gap = abs(mean_acc - mean_conf)
            ece += (count / n) * gap
            low = idx / k
            high = (idx + 1) / k
            bins_out.append(
                {
                    "range": [round(low, 4), round(high, 4)],
                    "count": count,
                    "mean_confidence": round(mean_conf, 4),
                    "accuracy": round(mean_acc, 4),
                    "gap": round(gap, 4),
                }
            )
        return ece, bins_out

    def _compute_domain_stats_unlocked(
        self,
        dom: str,
        obs: list[CalibrationObservation],
    ) -> dict[str, Any]:
        n = len(obs)
        if n == 0:
            return {
                "domain": dom,
                "samples": 0,
                "brier_score": 0.0,
                "ece": 0.0,
                "mean_confidence": 0.0,
                "empirical_accuracy": 0.0,
                "calibration_gap": 0.0,
                "overconfidence": 0.0,
                "reliability_ratio": 1.0,
                "is_overconfident": False,
                "is_blind_spot": False,
                "bins": [],
            }

        brier = sum((o.predicted_confidence - o.outcome) ** 2 for o in obs) / n
        mean_conf = sum(o.predicted_confidence for o in obs) / n
        emp_acc = sum(o.outcome for o in obs) / n
        cal_gap = mean_conf - emp_acc
        overconf = max(0.0, cal_gap)
        reliability_ratio = (emp_acc / mean_conf) if mean_conf > 1e-6 else 1.0
        ece, bins_out = self._compute_ece(obs)
        is_overconfident = n >= 3 and overconf >= 0.12
        is_blind_spot = n >= 3 and brier >= self.brier_alert_threshold and overconf >= 0.15
        return {
            "domain": dom,
            "samples": n,
            "brier_score": round(brier, 4),
            "ece": round(ece, 4),
            "mean_confidence": round(mean_conf, 4),
            "empirical_accuracy": round(emp_acc, 4),
            "calibration_gap": round(cal_gap, 4),
            "overconfidence": round(overconf, 4),
            "reliability_ratio": round(reliability_ratio, 4),
            "is_overconfident": bool(is_overconfident),
            "is_blind_spot": bool(is_blind_spot),
            "bins": bins_out,
        }

    def domain_stats(self, domain: str) -> dict[str, Any]:
        dom = _norm_domain(domain)
        with self._lock:
            buf = self._history.get(dom)
            obs = list(buf) if buf is not None else []
            return self._compute_domain_stats_unlocked(dom, obs)

    def calibrate(self, domain: str, raw_confidence: float) -> float:
        dom = _norm_domain(domain)
        raw = _clamp01(raw_confidence)
        with self._lock:
            buf = self._history.get(dom)
            obs = list(buf) if buf is not None else []
        n = len(obs)
        if n < self.min_samples or n == 0:
            return round(raw, 4)

        brier = sum((o.predicted_confidence - o.outcome) ** 2 for o in obs) / n
        mean_conf = sum(o.predicted_confidence for o in obs) / n
        emp_acc = sum(o.outcome for o in obs) / n
        overconf = max(0.0, mean_conf - emp_acc)
        w = n / (n + self.prior_strength)
        scale = (emp_acc / mean_conf) if mean_conf > 1e-6 else 1.0
        if overconf > 0.0:
            target = raw * scale
        else:
            target = min(1.0, raw * min(scale, 1.15))
        blended = (1.0 - w) * raw + w * target
        if overconf > 0.0 and brier > self.brier_alert_threshold:
            brier_penalty = min(0.5, (brier - self.brier_alert_threshold) * w * 0.5)
            calibrated = blended * (1.0 - brier_penalty)
        else:
            calibrated = blended
        return round(_clamp01(calibrated), 4)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            snapshot = {dom: list(buf) for dom, buf in self._history.items()}
        domains_out: dict[str, dict[str, Any]] = {}
        total_samples = 0
        weighted_brier = 0.0
        weighted_ece = 0.0
        blind_spots: list[str] = []
        worst_domain: str | None = None
        worst_brier = -1.0

        for dom in sorted(snapshot):
            obs = snapshot[dom]
            stats = self._compute_domain_stats_unlocked(dom, obs)
            domains_out[dom] = stats
            n = int(stats["samples"])
            if n > 0:
                total_samples += n
                brier = float(stats["brier_score"])
                weighted_brier += brier * n
                weighted_ece += float(stats["ece"]) * n
                if brier > worst_brier:
                    worst_brier = brier
                    worst_domain = dom
            if stats["is_blind_spot"]:
                blind_spots.append(dom)

        overall_brier = round(weighted_brier / total_samples, 4) if total_samples > 0 else 0.0
        overall_ece = round(weighted_ece / total_samples, 4) if total_samples > 0 else 0.0
        return {
            "domains": domains_out,
            "total_samples": total_samples,
            "overall_brier_score": overall_brier,
            "overall_ece": overall_ece,
            "blind_spots": sorted(blind_spots),
            "worst_domain": worst_domain,
        }

    def reset(self, domain: str | None = None) -> None:
        with self._lock:
            if domain is None:
                self._history.clear()
            else:
                self._history.pop(_norm_domain(domain), None)
