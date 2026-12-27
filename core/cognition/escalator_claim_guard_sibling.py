"""Claim-verifier falsification guard for ``ComputeEscalator`` gear selection.

Evaluates inline code/path/line/AST claims (or a pre-computed
``ClaimVerificationReport``) before ``ComputeEscalator`` commits to high-gear
compute (``verify`` or ``branch_and_critic``). Falsified claims are scored by
severity, pruned from the candidate prompt text, and demoted to ``reflex`` so
unverified or hallucinated premises do not consume high-gear reasoning budgets.
Verified claims proceed with structured evidence attached.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from core.cognition.claim_verifier import (
    ClaimFinding,
    ClaimVerificationReport,
    verify_draft_claims,
)

ESCALATED_GEARS: frozenset[str] = frozenset({"verify", "branch_and_critic"})
_CRITICAL_FALSIFICATION_KINDS: frozenset[str] = frozenset({
    "path_escape", "missing_path", "missing_module", "unreachable_symbol",
})
_SEVERITY_WEIGHTS: dict[str, float] = {
    "path_escape": 1.0,
    "missing_path": 0.9,
    "missing_module": 0.9,
    "unreachable_symbol": 0.85,
    "missing_symbol": 0.75,
    "invalid_line": 0.65,
}
_DEFAULT_SEVERITY: float = 0.70
_PRUNED_PLACEHOLDER: str = "[pruned-falsified-claim]"


@dataclass(frozen=True, slots=True)
class EscalationClaimGuardResult:
    """Structured outcome returned by ``guard_escalation_with_verification()``."""

    checked: bool
    allowed: bool
    blocked: bool
    original_gear: str
    guarded_gear: str
    passed: bool
    checked_count: int
    verified_count: int
    falsified_count: int
    falsification_ratio: float
    evidence_ratio: float
    max_severity: float
    evidence: tuple[dict[str, Any], ...]
    pruned_claims: tuple[dict[str, Any], ...]
    pruned_text: str
    summary: str
    reason: str
    repo_root: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "allowed": self.allowed,
            "blocked": self.blocked,
            "original_gear": self.original_gear,
            "guarded_gear": self.guarded_gear,
            "passed": self.passed,
            "checked_count": self.checked_count,
            "verified_count": self.verified_count,
            "falsified_count": self.falsified_count,
            "falsification_ratio": self.falsification_ratio,
            "evidence_ratio": self.evidence_ratio,
            "max_severity": self.max_severity,
            "evidence": [dict(item) for item in self.evidence],
            "pruned_claims": [dict(item) for item in self.pruned_claims],
            "pruned_text": self.pruned_text,
            "summary": self.summary,
            "reason": self.reason,
            "repo_root": self.repo_root,
        }


def _normalize_finding(
    item: ClaimFinding | Mapping[str, Any], *, default_status: str,
) -> dict[str, Any]:
    if isinstance(item, ClaimFinding):
        return item.to_dict()
    if isinstance(item, Mapping):
        return {
            "kind": str(item.get("kind") or "claim"),
            "raw": str(item.get("raw") or ""),
            "status": str(item.get("status") or default_status),
            "path": str(item.get("path") or ""),
            "symbol": str(item.get("symbol") or ""),
            "line_start": item.get("line_start"),
            "line_end": item.get("line_end"),
            "reason": str(item.get("reason") or ""),
        }
    return {
        "kind": "claim", "raw": str(item or ""), "status": default_status,
        "path": "", "symbol": "", "line_start": None, "line_end": None, "reason": "",
    }


def _normalize_report(
    report: ClaimVerificationReport | Mapping[str, Any],
) -> tuple[str, int, tuple[dict[str, Any], ...], tuple[dict[str, Any], ...], bool, str]:
    if isinstance(report, ClaimVerificationReport):
        verified = tuple(_normalize_finding(f, default_status="verified") for f in report.verified)
        falsified = tuple(_normalize_finding(f, default_status="falsified") for f in report.falsified)
        checked_count = max(int(report.checked_count), len(verified) + len(falsified))
        return report.repo_root, checked_count, verified, falsified, bool(report.passed) and not falsified, report.summary

    repo_root = str(report.get("repo_root") or "")
    verified = tuple(_normalize_finding(f, default_status="verified") for f in (report.get("verified") or ()))
    falsified = tuple(_normalize_finding(f, default_status="falsified") for f in (report.get("falsified") or ()))
    raw_checked = report.get("checked_count")
    checked_count = max(int(raw_checked) if raw_checked is not None else 0, len(verified) + len(falsified))
    raw_passed = report.get("passed")
    passed = (bool(raw_passed) if raw_passed is not None else True) and not falsified
    summary = str(report.get("summary") or (
        f"Verified {len(verified)}/{checked_count} citation(s); 0 falsified."
        if passed else
        f"Falsified {len(falsified)}/{checked_count} citation(s) ({len(verified)} verified)."
    ))
    return repo_root, checked_count, verified, falsified, passed, summary


def _score_falsification(
    pruned_claims: tuple[dict[str, Any], ...], checked_count: int,
) -> tuple[float, float, bool]:
    if not pruned_claims:
        return 0.0, 0.0, False
    denom = max(1, checked_count, len(pruned_claims))
    ratio = round(min(1.0, len(pruned_claims) / denom), 4)
    max_sev = max(float(c.get("severity") or _DEFAULT_SEVERITY) for c in pruned_claims)
    has_critical = any(bool(c.get("critical")) for c in pruned_claims)
    return ratio, round(max_sev, 4), has_critical


def _prune_falsified_citations(text: str, pruned_claims: tuple[dict[str, Any], ...]) -> str:
    if not text or not pruned_claims:
        return text
    raw_tokens = sorted(
        {str(c.get("raw") or "").strip() for c in pruned_claims if str(c.get("raw") or "").strip()},
        key=len, reverse=True,
    )
    out = text
    for tok in raw_tokens:
        out = re.compile(r"`" + re.escape(tok) + r"`").sub(_PRUNED_PLACEHOLDER, out)
    return out


def _annotate_falsified(falsified: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
    annotated: list[dict[str, Any]] = []
    for item in falsified:
        kind = str(item.get("kind") or "claim")
        enriched = dict(item)
        enriched["severity"] = _SEVERITY_WEIGHTS.get(kind, _DEFAULT_SEVERITY)
        enriched["critical"] = kind in _CRITICAL_FALSIFICATION_KINDS
        annotated.append(enriched)
    return tuple(annotated)


def _passthrough(
    norm_gear: str, target_text: str, *, summary: str, reason: str, repo_root: str = "",
) -> EscalationClaimGuardResult:
    return EscalationClaimGuardResult(
        checked=False, allowed=True, blocked=False,
        original_gear=norm_gear, guarded_gear=norm_gear, passed=True,
        checked_count=0, verified_count=0, falsified_count=0,
        falsification_ratio=0.0, evidence_ratio=0.0, max_severity=0.0,
        evidence=(), pruned_claims=(), pruned_text=target_text,
        summary=summary, reason=reason, repo_root=repo_root,
    )


def guard_escalation_with_verification(
    *,
    proposed_gear: str,
    user_text: str = "",
    claim_text: str | None = None,
    repo_root: str | Path | None = None,
    claim_report: ClaimVerificationReport | Mapping[str, Any] | None = None,
    verify_claims: bool | None = None,
    require_verified_evidence: bool = False,
    entropy: float = 0.0,
) -> EscalationClaimGuardResult:
    """Block high-gear escalation on falsified claims and attach verified evidence."""
    norm_gear = str(proposed_gear or "reflex").strip().lower() or "reflex"
    target_text = str(claim_text) if claim_text is not None else str(user_text or "")

    if norm_gear not in ESCALATED_GEARS:
        return _passthrough(
            norm_gear, target_text,
            summary="Skipped claim verification (non-escalated gear).",
            reason=f"Gear '{norm_gear}' does not require claim verification guard.",
        )
    if verify_claims is False:
        return _passthrough(
            norm_gear, target_text,
            summary="Claim verification disabled by caller.",
            reason=f"Claim guard bypassed for gear '{norm_gear}' (verify_claims=False).",
        )
    has_context = (
        (claim_report is not None) or (claim_text is not None)
        or (repo_root is not None) or (verify_claims is True)
    )
    if not has_context:
        return _passthrough(
            norm_gear, target_text,
            summary="Skipped claim verification (no claim context provided).",
            reason=f"No claim context provided; preserving gear '{norm_gear}'.",
        )

    if claim_report is not None:
        report_root, checked_count, evidence, raw_falsified, report_passed, summary = _normalize_report(claim_report)
    else:
        eff_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        report_root, checked_count, evidence, raw_falsified, report_passed, summary = _normalize_report(
            verify_draft_claims(target_text, repo_root=eff_root)
        )

    pruned_claims = _annotate_falsified(raw_falsified)
    falsification_ratio, max_severity, has_critical = _score_falsification(pruned_claims, checked_count)
    denom = max(1, checked_count, len(evidence) + len(pruned_claims))
    evidence_ratio = round(min(1.0, len(evidence) / denom), 4) if evidence else 0.0

    if pruned_claims or not report_passed:
        pruned_text = _prune_falsified_citations(target_text, pruned_claims)
        sample_raw = ", ".join(f"`{c['raw']}`" for c in pruned_claims[:3] if c.get("raw"))
        crit_note = " (critical)" if has_critical else ""
        detail = f": {sample_raw}" if sample_raw else ""
        reason = (
            f"Claim guard blocked {norm_gear} -> reflex at entropy={float(entropy):.2f}: "
            f"{len(pruned_claims)} falsified claim(s){crit_note} "
            f"(ratio={falsification_ratio:.2f}, max_severity={max_severity:.2f}){detail}."
        )
        return EscalationClaimGuardResult(
            checked=True, allowed=False, blocked=True,
            original_gear=norm_gear, guarded_gear="reflex", passed=False,
            checked_count=checked_count, verified_count=len(evidence), falsified_count=len(pruned_claims),
            falsification_ratio=falsification_ratio, evidence_ratio=evidence_ratio, max_severity=max_severity,
            evidence=evidence, pruned_claims=pruned_claims, pruned_text=pruned_text,
            summary=summary, reason=reason, repo_root=report_root,
        )

    if require_verified_evidence and not evidence:
        reason = (
            f"Claim guard blocked {norm_gear} -> reflex at entropy={float(entropy):.2f}: "
            "no verified evidence found (require_verified_evidence=True)."
        )
        return EscalationClaimGuardResult(
            checked=True, allowed=False, blocked=True,
            original_gear=norm_gear, guarded_gear="reflex", passed=False,
            checked_count=checked_count, verified_count=0, falsified_count=0,
            falsification_ratio=0.0, evidence_ratio=0.0, max_severity=0.0,
            evidence=(), pruned_claims=(), pruned_text=target_text,
            summary="No verified citations available for high-gear escalation.",
            reason=reason, repo_root=report_root,
        )

    reason = (
        f"Claim guard verified {len(evidence)}/{checked_count} citation(s) "
        f"(evidence_ratio={evidence_ratio:.2f}); allowing gear '{norm_gear}'."
        if evidence else f"Claim guard found 0 falsified claim(s); allowing gear '{norm_gear}'."
    )
    return EscalationClaimGuardResult(
        checked=True, allowed=True, blocked=False,
        original_gear=norm_gear, guarded_gear=norm_gear, passed=True,
        checked_count=checked_count, verified_count=len(evidence), falsified_count=0,
        falsification_ratio=0.0, evidence_ratio=evidence_ratio, max_severity=0.0,
        evidence=evidence, pruned_claims=(), pruned_text=target_text,
        summary=summary, reason=reason, repo_root=report_root,
    )
