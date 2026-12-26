"""Pre-escalation claim-verification gate synapse for ``CelestiaReasoner``.

Bridges ``CelestiaReasoner.resolve_compute_plan()`` with
``core.cognition.claim_verifier.verify_draft_claims()`` and
``core.cognition.compute_escalator.select_compute_gear()``.

On high-entropy turns, inline file/line/AST claims are verified *before*
escalating compute. If unverified claims are detected on an implicit
``branch_and_critic`` escalation, the gate caps compute down to ``verify``
(2 branches, depth 1, code verification enabled) so hallucinated premises do
not trigger expensive multi-branch reasoning.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.cognition import compute_escalator
from core.cognition.claim_verifier import (
    ClaimFinding,
    ClaimVerificationReport,
    verify_draft_claims,
)

_CAPPED_VERIFY_PARAMS: dict[str, Any] = {
    "use_reasoner": True,
    "branches": 2,
    "depth": 1,
    "verify_code": True,
}


@dataclass(frozen=True, slots=True)
class ComputePlanClaimGate:
    """Structured result emitted by ``gate_compute_plan()``."""

    triggered: bool
    high_entropy: bool
    entropy: float
    verify_threshold: float
    original_gear: str
    gated_gear: str
    escalation_capped: bool
    passed: bool
    checked_count: int
    verified: tuple[ClaimFinding, ...]
    falsified: tuple[ClaimFinding, ...]
    summary: str
    reason: str
    route_override: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered,
            "high_entropy": self.high_entropy,
            "entropy": self.entropy,
            "verify_threshold": self.verify_threshold,
            "original_gear": self.original_gear,
            "gated_gear": self.gated_gear,
            "escalation_capped": self.escalation_capped,
            "passed": self.passed,
            "checked_count": self.checked_count,
            "verified_count": len(self.verified),
            "falsified_count": len(self.falsified),
            "verified": [f.to_dict() for f in self.verified],
            "falsified": [f.to_dict() for f in self.falsified],
            "summary": self.summary,
            "reason": self.reason,
            "route_override": dict(self.route_override) if isinstance(self.route_override, Mapping) else None,
        }


def _resolve_requested_gear(
    *,
    explicit_gear: str | None = None,
    route_recommendation: Mapping[str, Any] | None = None,
) -> str:
    raw_explicit = str(explicit_gear or "").strip().lower()
    if raw_explicit:
        return raw_explicit
    rec = route_recommendation if isinstance(route_recommendation, Mapping) else {}
    esc_block = rec.get("compute_escalation") if isinstance(rec.get("compute_escalation"), Mapping) else {}
    return str(rec.get("compute_gear") or esc_block.get("gear") or "").strip().lower()


def gate_compute_plan(
    *,
    problem: str = "",
    draft_text: str = "",
    repo_root: str | Path | None = None,
    task_kind: str = "coding",
    error_streak: int = 0,
    failure_rate: float = 0.0,
    failure_samples: int = 0,
    explicit_gear: str | None = None,
    route_recommendation: Mapping[str, Any] | None = None,
    escalator: compute_escalator.ComputeEscalator | None = None,
    entropy_threshold: float | None = None,
) -> ComputePlanClaimGate:
    """Verify inline claims via ``verify_draft_claims()`` before compute escalation on high-entropy turns."""
    decision = compute_escalator.select_compute_gear(
        str(problem or ""),
        task_kind=task_kind,
        error_streak=error_streak,
        failure_rate=failure_rate,
        failure_samples=failure_samples,
        escalator=escalator,
    )
    entropy = float(decision.get("entropy", 0.0))
    thresholds = decision.get("thresholds") if isinstance(decision.get("thresholds"), Mapping) else {}
    verify_th = (
        float(entropy_threshold)
        if entropy_threshold is not None
        else float(thresholds.get("verify", 0.38))
    )

    requested_gear = _resolve_requested_gear(
        explicit_gear=explicit_gear,
        route_recommendation=route_recommendation,
    )
    original_gear = requested_gear or str(decision.get("gear") or "reflex").strip().lower()

    if requested_gear == "reflex":
        high_entropy = False
    else:
        high_entropy = (entropy >= verify_th) or (original_gear in compute_escalator.ESCALATED_GEARS)

    if not high_entropy:
        return ComputePlanClaimGate(
            triggered=False,
            high_entropy=False,
            entropy=entropy,
            verify_threshold=verify_th,
            original_gear=original_gear,
            gated_gear=original_gear,
            escalation_capped=False,
            passed=True,
            checked_count=0,
            verified=(),
            falsified=(),
            summary="Skipped pre-escalation claim gate (low entropy).",
            reason=f"entropy={entropy:.3f} < threshold={verify_th:.3f} (gear={original_gear}).",
            route_override=None,
        )

    candidate_text = str(draft_text or "").strip() or str(problem or "").strip()
    if not candidate_text:
        return ComputePlanClaimGate(
            triggered=False,
            high_entropy=True,
            entropy=entropy,
            verify_threshold=verify_th,
            original_gear=original_gear,
            gated_gear=original_gear,
            escalation_capped=False,
            passed=True,
            checked_count=0,
            verified=(),
            falsified=(),
            summary="No draft or problem text to verify before escalation.",
            reason="High entropy turn had empty candidate text.",
            route_override=None,
        )

    eff_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    report: ClaimVerificationReport = verify_draft_claims(candidate_text, repo_root=eff_root)

    escalation_capped = False
    gated_gear = original_gear
    route_override: dict[str, Any] | None = None
    if not report.passed and original_gear == "branch_and_critic" and not str(explicit_gear or "").strip():
        gated_gear = "verify"
        escalation_capped = True
        route_override = {
            "compute_escalation": {
                "gear": "verify",
                "celestia_params": dict(_CAPPED_VERIFY_PARAMS),
            }
        }
        reason = (
            f"Pre-escalation claim gate falsified {len(report.falsified)} citation(s) at "
            f"entropy={entropy:.3f}; capped branch_and_critic -> verify."
        )
    elif not report.passed:
        reason = (
            f"Pre-escalation claim gate falsified {len(report.falsified)} citation(s) at "
            f"entropy={entropy:.3f}; keeping gear={gated_gear}."
        )
    else:
        reason = (
            f"Pre-escalation claim gate passed ({len(report.verified)} verified) at "
            f"entropy={entropy:.3f}; allowing gear={gated_gear}."
        )

    return ComputePlanClaimGate(
        triggered=True,
        high_entropy=True,
        entropy=entropy,
        verify_threshold=verify_th,
        original_gear=original_gear,
        gated_gear=gated_gear,
        escalation_capped=escalation_capped,
        passed=report.passed,
        checked_count=report.checked_count,
        verified=report.verified,
        falsified=report.falsified,
        summary=report.summary,
        reason=reason,
        route_override=route_override,
    )
