"""Entropy-gated compute escalation and claim-verification synapse for CelestiaReasoner.

Bridges ``CelestiaReasoner.resolve_compute_plan`` and final synthesis with:
- ``core.cognition.compute_escalator.select_compute_gear``
- ``core.cognition.claim_verifier.verify_draft_claims``
- ``core.cognition.compute_escalator.record_voi_outcome``

When falsified inline citations are detected in an escalated draft, the synapse
actually sanitizes those citations out of non-fenced prose and appends a plain-text
verification notice so hallucinated references do not leak into the final output.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import re
import time
from typing import Any

from core.cognition import compute_escalator
from core.cognition.claim_verifier import ClaimFinding, verify_draft_claims

_FENCED_SPLIT_RE = re.compile(r"(```[\s\S]*?```)")
ESCALATED_GEARS: frozenset[str] = frozenset(compute_escalator.ESCALATED_GEARS)


@dataclass(frozen=True, slots=True)
class ReasonerCognitionResult:
    """Structured result emitted by ``maybe_escalate_and_verify``."""

    escalated: bool
    gear: str
    entropy: float
    reason: str
    celestia_params: dict[str, Any]
    decision: dict[str, Any]
    draft_verified: bool
    adjusted_draft: str
    draft_mutated: bool
    verified_claims: int
    falsified_claims: int
    falsified_details: tuple[dict[str, Any], ...]
    claim_summary: str
    voi_recorded: bool
    voi_flipped: bool
    voi_stats: dict[str, Any] | None
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "escalated": self.escalated,
            "gear": self.gear,
            "entropy": self.entropy,
            "reason": self.reason,
            "celestia_params": dict(self.celestia_params),
            "decision": dict(self.decision),
            "draft_verified": self.draft_verified,
            "adjusted_draft": self.adjusted_draft,
            "draft_mutated": self.draft_mutated,
            "verified_claims": self.verified_claims,
            "falsified_claims": self.falsified_claims,
            "falsified_details": [dict(item) for item in self.falsified_details],
            "claim_summary": self.claim_summary,
            "voi_recorded": self.voi_recorded,
            "voi_flipped": self.voi_flipped,
            "voi_stats": dict(self.voi_stats) if isinstance(self.voi_stats, Mapping) else None,
            "elapsed_ms": self.elapsed_ms,
        }


def _sanitize_falsified_draft(draft_text: str, falsified: Sequence[ClaimFinding]) -> str:
    """Replace falsified backtick citations outside fenced code blocks with plain markers."""
    if not falsified:
        return draft_text

    segments = _FENCED_SPLIT_RE.split(draft_text)
    patterns = [
        (re.compile(rf"`{re.escape(finding.raw)}(?:\(\))?`"), f"[unverified ref: {finding.raw}]")
        for finding in falsified
        if str(finding.raw or "").strip()
    ]
    for idx in range(0, len(segments), 2):
        seg = segments[idx]
        for pattern, replacement in patterns:
            seg = pattern.sub(replacement, seg)
        segments[idx] = seg

    sanitized = "".join(segments)
    summary_items = "; ".join(f"{f.raw} ({f.reason})" for f in falsified[:4])
    notice = (
        f"\n\n[Claim Verification: sanitized {len(falsified)} unverified citation(s): "
        f"{summary_items}]"
    )
    return f"{sanitized}{notice}"


def _resolve_effective_gear(
    decision_gear: str,
    *,
    explicit_gear: str | None = None,
    route_recommendation: Mapping[str, Any] | None = None,
) -> str:
    raw_explicit = str(explicit_gear or "").strip().lower()
    if raw_explicit:
        return raw_explicit
    rec = route_recommendation if isinstance(route_recommendation, Mapping) else {}
    esc_block = rec.get("compute_escalation") if isinstance(rec.get("compute_escalation"), Mapping) else {}
    rec_gear = str(rec.get("compute_gear") or esc_block.get("gear") or "").strip().lower()
    if rec_gear:
        return rec_gear
    return str(decision_gear or "reflex").strip().lower()


class CelestiaReasonerCognitionSynapse:
    """Coordinates entropy-gated escalation, claim verification, draft sanitization, and VoI logging."""

    def __init__(
        self,
        *,
        escalator: compute_escalator.ComputeEscalator | None = None,
        repo_root: str | Path | None = None,
    ) -> None:
        self._escalator = escalator
        self._repo_root = Path(repo_root).resolve() if repo_root is not None else None
        self.total_runs: int = 0
        self.total_escalated: int = 0
        self.total_verified: int = 0
        self.total_falsified: int = 0
        self.total_sanitized: int = 0
        self.last_result: dict[str, Any] | None = None

    def maybe_escalate_and_verify(
        self,
        *,
        problem: str,
        draft_text: str = "",
        task_kind: str = "coding",
        complexity: float | None = None,
        error_streak: int = 0,
        failure_rate: float = 0.0,
        failure_samples: int = 0,
        explicit_gear: str | None = None,
        route_recommendation: Mapping[str, Any] | None = None,
        repo_root: str | Path | None = None,
        escalator: compute_escalator.ComputeEscalator | None = None,
        record_voi: bool = True,
        flipped_override: bool | None = None,
        force_verify: bool = False,
    ) -> ReasonerCognitionResult:
        """Select compute gear by entropy, verify/sanitize draft claims, and log VoI outcome."""
        t0 = time.perf_counter()
        self.total_runs += 1

        eff_escalator = escalator if escalator is not None else self._escalator
        decision = compute_escalator.select_compute_gear(
            str(problem or ""),
            task_kind=task_kind,
            complexity=complexity,
            error_streak=error_streak,
            failure_rate=failure_rate,
            failure_samples=failure_samples,
            escalator=eff_escalator,
        )
        eff_gear = _resolve_effective_gear(
            str(decision.get("gear") or "reflex"),
            explicit_gear=explicit_gear,
            route_recommendation=route_recommendation,
        )
        escalated = eff_gear in ESCALATED_GEARS
        if escalated:
            self.total_escalated += 1

        draft = str(draft_text or "")
        adjusted_draft = draft
        draft_mutated = False
        draft_verified = False
        verified_claims = 0
        falsified_claims = 0
        falsified_details: tuple[dict[str, Any], ...] = ()
        claim_summary = "Skipped claim verification."

        if (escalated or force_verify) and draft.strip():
            eff_root = (
                Path(repo_root).resolve()
                if repo_root is not None
                else (self._repo_root if self._repo_root is not None else Path.cwd().resolve())
            )
            report = verify_draft_claims(draft, repo_root=eff_root)
            draft_verified = True
            self.total_verified += 1
            verified_claims = len(report.verified)
            falsified_claims = len(report.falsified)
            falsified_details = tuple(f.to_dict() for f in report.falsified)
            claim_summary = report.summary
            if report.falsified:
                self.total_falsified += falsified_claims
                adjusted_draft = _sanitize_falsified_draft(draft, report.falsified)
                draft_mutated = adjusted_draft != draft
                if draft_mutated:
                    self.total_sanitized += 1

        entropy = float(decision.get("entropy", 0.0))
        voi_flipped = bool(flipped_override) if flipped_override is not None else bool(falsified_claims > 0)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        voi_recorded = False
        voi_stats: dict[str, Any] | None = None
        if record_voi and escalated:
            note = (
                f"entropy={entropy:.3f} gear={eff_gear} "
                f"verified={verified_claims} falsified={falsified_claims} mutated={draft_mutated}"
            )
            voi_stats = compute_escalator.record_voi_outcome(
                eff_gear,
                flipped=voi_flipped,
                task_kind=task_kind,
                latency_ms=elapsed_ms,
                note=note,
                escalator=eff_escalator,
            )
            voi_recorded = True

        result = ReasonerCognitionResult(
            escalated=escalated,
            gear=eff_gear,
            entropy=entropy,
            reason=str(decision.get("reason") or ""),
            celestia_params=dict(decision.get("celestia_params") or {}),
            decision=dict(decision),
            draft_verified=draft_verified,
            adjusted_draft=adjusted_draft,
            draft_mutated=draft_mutated,
            verified_claims=verified_claims,
            falsified_claims=falsified_claims,
            falsified_details=falsified_details,
            claim_summary=claim_summary,
            voi_recorded=voi_recorded,
            voi_flipped=voi_flipped,
            voi_stats=voi_stats,
            elapsed_ms=elapsed_ms,
        )
        self.last_result = result.to_dict()
        return result


_DEFAULT_SYNAPSE = CelestiaReasonerCognitionSynapse()


def maybe_escalate_and_verify(**kwargs: Any) -> ReasonerCognitionResult:
    """Invoke the default ``CelestiaReasonerCognitionSynapse`` instance."""
    return _DEFAULT_SYNAPSE.maybe_escalate_and_verify(**kwargs)
