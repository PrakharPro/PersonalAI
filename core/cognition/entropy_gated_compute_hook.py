"""Entropy-gated test-time compute hook for ``HybridBrain.respond()``.

Evaluates turn complexity, draft uncertainty, and live error signals via
``core.cognition.compute_escalator.ComputeEscalator`` before final answer
emission so high-entropy turns trigger verification or Tree-of-Thought
refinement while low-entropy turns stay on the fast reflex path.
"""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
import logging
import re
import time
from typing import Any

from core.cognition.compute_escalator import ComputeEscalator

logger = logging.getLogger("desktop_friend.cognition.entropy_gated_compute_hook")

_DEBUG_RE = re.compile(
    r"(?:\btraceback\b|\bexception\b|\bassertionerror\b|\btypeerror\b|\bkeyerror\b|"
    r"\bvalueerror\b|\battributeerror\b|\bcrash(?:ed|ing)?\b|\bbug\b|\bdebug\b|"
    r"\bfailed\b|\bstack\s*trace\b|\broot\s+cause\b|file\s+\".+\",\s+line\s+\d+)",
    re.IGNORECASE,
)
_CODING_RE = re.compile(
    r"(```|\bdef\s+\w+\(|\bclass\s+\w+|\brefactor\b|\balgorithm\b|\barchitect(?:ure)?\b|"
    r"\bimplement\b|\bpatch\b|\bfunction\b|\bmodule\b|\bpytest\b|\bunit\s+test\b|"
    r"\bconcurren(?:t|cy)\b|\bdeadlock\b|\brace\s+condition\b|\bmigration\b)",
    re.IGNORECASE,
)
_RESEARCH_RE = re.compile(
    r"\b(?:compare|trade-?offs?|benchmark|survey|analyze|analyse|evaluate|explain\s+why|"
    r"prove|derive|cite|evidence|sources?|literature)\b",
    re.IGNORECASE,
)
_HEDGE_RE = re.compile(
    r"\b(?:might\s+be|not\s+sure|probably|i\s+think|possibly|unclear|perhaps|"
    r"could\s+be|unsure|maybe|guess(?:ing)?|unverified|rough(?:ly)?)\b",
    re.IGNORECASE,
)
_INLINE_TICK_RE = re.compile(r"`([^`\n]+)`")

_MODULE_DEFAULT_ESCALATOR = ComputeEscalator()


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True, slots=True)
class EntropyGateDecision:
    """Structured outcome produced by ``entropy_gate_decision``."""

    gear: str
    entropy: float
    escalated: bool
    trigger_verify: bool
    trigger_tot: bool
    tot_branches: int
    tot_depth: int
    task_kind: str
    draft_uncertainty: float
    thresholds: dict[str, float]
    celestia_params: dict[str, Any]
    reason: str
    annotated_reply: str
    mutated: bool
    latency_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "gear": self.gear,
            "entropy": self.entropy,
            "escalated": self.escalated,
            "trigger_verify": self.trigger_verify,
            "trigger_tot": self.trigger_tot,
            "tot_branches": self.tot_branches,
            "tot_depth": self.tot_depth,
            "task_kind": self.task_kind,
            "draft_uncertainty": self.draft_uncertainty,
            "thresholds": dict(self.thresholds),
            "celestia_params": dict(self.celestia_params),
            "reason": self.reason,
            "annotated_reply": self.annotated_reply,
            "mutated": self.mutated,
            "latency_ms": self.latency_ms,
        }


def infer_task_kind(
    user_text: str,
    *,
    mode: str = "banter",
    tools_required: bool = False,
) -> str:
    """Classify turn intent into ``debugging``, ``coding``, ``research``, or ``chat``."""
    text = str(user_text or "").strip()
    if text and _DEBUG_RE.search(text):
        return "debugging"
    if text and _CODING_RE.search(text):
        return "coding"
    if text and _RESEARCH_RE.search(text):
        return "research"
    if str(mode or "").strip().lower() == "tutor" or tools_required:
        return "coding"
    return "chat"


def score_draft_uncertainty(
    draft_reply: str,
    *,
    finish_reason: str = "",
) -> tuple[float, dict[str, Any]]:
    """Estimate epistemic uncertainty of a candidate reply before emission."""
    text = str(draft_reply or "").strip()
    if not text:
        truncated = str(finish_reason or "").strip().lower() == "length"
        score = 0.35 if truncated else 0.0
        return round(score, 4), {
            "hedge_hits": 0,
            "hedge_score": 0.0,
            "citation_count": 0,
            "citation_score": 0.0,
            "truncated": truncated,
            "truncation_score": score,
        }

    hedge_matches = _HEDGE_RE.findall(text)
    hedge_hits = len(hedge_matches)
    hedge_score = min(0.45, hedge_hits * 0.14)

    citations = _INLINE_TICK_RE.findall(text)
    citation_count = len(citations)
    citation_score = min(0.18, citation_count * 0.03) if citation_count >= 2 else 0.0

    truncated = str(finish_reason or "").strip().lower() == "length"
    truncation_score = 0.25 if truncated else 0.0

    total = round(_clamp01(hedge_score + citation_score + truncation_score), 4)
    return total, {
        "hedge_hits": hedge_hits,
        "hedge_score": round(hedge_score, 4),
        "citation_count": citation_count,
        "citation_score": round(citation_score, 4),
        "truncated": truncated,
        "truncation_score": round(truncation_score, 4),
    }


def extract_brain_error_signals(brain: Any) -> tuple[int, float, int]:
    """Read live error streak and failure telemetry from ``brain``."""
    if brain is None:
        return 0, 0.0, 0
    raw_streak = getattr(brain, "_entropy_error_streak", 0)
    try:
        error_streak = max(0, int(raw_streak or 0))
    except (TypeError, ValueError):
        error_streak = 0

    stats = getattr(brain, "stats", None)
    if not isinstance(stats, MutableMapping):
        return error_streak, 0.0, 0

    blocked = max(0, int(stats.get("failure_autopsy_blocked", 0) or 0))
    ollama_fails = max(0, int(stats.get("ollama_failures", 0) or 0))
    failures = blocked + ollama_fails
    requests = max(0, int(stats.get("requests", 0) or 0))
    if requests <= 0:
        return error_streak, 0.0, 0
    failure_rate = round(_clamp01(failures / float(requests)), 4)
    return error_streak, failure_rate, requests


def get_or_create_escalator(brain: Any) -> ComputeEscalator:
    """Return the per-brain ``ComputeEscalator`` instance, initializing lazily."""
    if brain is None:
        return _MODULE_DEFAULT_ESCALATOR
    existing = getattr(brain, "_compute_escalator", None)
    if isinstance(existing, ComputeEscalator):
        return existing
    esc = ComputeEscalator()
    try:
        setattr(brain, "_compute_escalator", esc)
    except Exception:
        return _MODULE_DEFAULT_ESCALATOR
    return esc


def _bump_stat(brain: Any, key: str, delta: int = 1) -> None:
    stats = getattr(brain, "stats", None)
    if delta and isinstance(stats, MutableMapping):
        stats[key] = int(stats.get(key, 0) or 0) + delta


def entropy_gate_decision(
    brain: Any,
    *,
    user_text: str = "",
    draft_reply: str = "",
    mode: str = "banter",
    finish_reason: str = "",
    tools_required: bool = False,
    context: Any = None,
    error_streak: int | None = None,
    failure_rate: float | None = None,
    confidence: float | None = None,
    escalator: ComputeEscalator | None = None,
    verifier_fn: Callable[[str, str, dict[str, Any]], str] | None = None,
    tot_fn: Callable[[str, str, dict[str, Any]], str] | None = None,
) -> EntropyGateDecision:
    """Run adaptive entropy-gated compute selection and optional refinement."""
    started = time.perf_counter()
    del context

    esc = escalator if escalator is not None else get_or_create_escalator(brain)
    task_kind = infer_task_kind(user_text, mode=mode, tools_required=tools_required)
    draft_uncertainty, _ = score_draft_uncertainty(draft_reply, finish_reason=finish_reason)

    sig_streak, sig_fail_rate, sig_samples = extract_brain_error_signals(brain)
    eff_streak = max(0, int(error_streak)) if error_streak is not None else sig_streak
    eff_fail_rate = _clamp01(failure_rate) if failure_rate is not None else sig_fail_rate
    eff_samples = sig_samples if failure_rate is None else max(sig_samples, 3)

    raw_decision = esc.select_compute_gear(
        user_text,
        task_kind=task_kind,
        error_streak=eff_streak,
        failure_rate=eff_fail_rate,
        failure_samples=eff_samples,
        confidence=confidence,
        uncertainty=draft_uncertainty,
    )
    gear = str(raw_decision.get("gear") or "reflex")
    entropy = float(raw_decision.get("entropy") or 0.0)
    celestia_params = dict(raw_decision.get("celestia_params") or {})
    thresholds = {
        k: float(v) for k, v in dict(raw_decision.get("thresholds") or {}).items()
    }
    trigger_verify = gear in ("verify", "branch_and_critic")
    trigger_tot = gear == "branch_and_critic"
    escalated = trigger_verify
    tot_branches = int(celestia_params.get("branches", 1) or 1)
    tot_depth = int(celestia_params.get("depth", 1) or 1)
    reason = str(raw_decision.get("reason") or "")

    annotated_reply = str(draft_reply or "")
    mutated = False
    refinement_meta = {
        "gear": gear,
        "entropy": entropy,
        "task_kind": task_kind,
        "branches": tot_branches,
        "depth": tot_depth,
        "draft_uncertainty": draft_uncertainty,
    }

    if trigger_tot:
        eff_tot_fn = tot_fn if callable(tot_fn) else getattr(brain, "_run_tot_refinement", None)
        if callable(eff_tot_fn):
            refined = eff_tot_fn(user_text, annotated_reply, refinement_meta)
            if isinstance(refined, str) and refined and refined != annotated_reply:
                annotated_reply = refined
                mutated = True
            esc.record_outcome(
                "branch_and_critic",
                flipped=mutated,
                task_kind=task_kind,
                latency_ms=max(0.0, (time.perf_counter() - started) * 1000.0),
                note="entropy_gate_tot",
            )
    elif trigger_verify:
        eff_verify_fn = (
            verifier_fn if callable(verifier_fn) else getattr(brain, "_run_verify_refinement", None)
        )
        if callable(eff_verify_fn):
            refined = eff_verify_fn(user_text, annotated_reply, refinement_meta)
            if isinstance(refined, str) and refined and refined != annotated_reply:
                annotated_reply = refined
                mutated = True
            esc.record_outcome(
                "verify",
                flipped=mutated,
                task_kind=task_kind,
                latency_ms=max(0.0, (time.perf_counter() - started) * 1000.0),
                note="entropy_gate_verify",
            )

    latency_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 4)
    decision = EntropyGateDecision(
        gear=gear,
        entropy=entropy,
        escalated=escalated,
        trigger_verify=trigger_verify,
        trigger_tot=trigger_tot,
        tot_branches=tot_branches,
        tot_depth=tot_depth,
        task_kind=task_kind,
        draft_uncertainty=draft_uncertainty,
        thresholds=thresholds,
        celestia_params=celestia_params,
        reason=reason,
        annotated_reply=annotated_reply,
        mutated=mutated,
        latency_ms=latency_ms,
    )

    _bump_stat(brain, "entropy_gate_checks", 1)
    if escalated:
        _bump_stat(brain, "entropy_gate_escalations", 1)
    if trigger_verify:
        _bump_stat(brain, "entropy_gate_verify_triggers", 1)
    if trigger_tot:
        _bump_stat(brain, "entropy_gate_tot_triggers", 1)
    if brain is not None:
        try:
            setattr(brain, "_last_entropy_gate_decision", decision.to_dict())
        except Exception:
            logger.debug("Unable to store _last_entropy_gate_decision", exc_info=True)
    return decision
