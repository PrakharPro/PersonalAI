"""Mandatory secret-redaction and claim-falsification admission gate for SimulationArena.

Consolidates multi-channel secret redaction (target, proof probe, traceback,
git context, and clipboard with password-manager skipping) and pre-entry AST/path
claim falsification via ``core.cognition.claim_verifier`` into a single
admission boundary called by ``SimulationArena.admit()`` before any simulation
round or proof probe executes.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Any

from core.cognition import claim_verifier
from core.security import (
    arena_admission_redact_hook,
    arena_claim_bridge,
    arena_local_redact_sense,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
VALID_ARENA_KINDS: tuple[str, ...] = ("code", "architecture", "claim")

_SECTION_LABELS: tuple[tuple[str, str], ...] = (
    ("target", "[TARGET]"),
    ("traceback", "[TRACEBACK]"),
    ("git_context", "[GIT CONTEXT]"),
    ("clipboard", "[CLIPBOARD]"),
)

_AUDIT_LOCK = threading.RLock()
_EMPTY_METRICS: dict[str, Any] = {
    "total_admissions": 0, "admitted_count": 0, "blocked_count": 0,
    "redacted_admissions": 0, "total_redactions": 0,
    "falsified_claim_blocks": 0, "last_verdict": "", "last_ts": 0.0,
}
_AUDIT_METRICS: dict[str, Any] = dict(_EMPTY_METRICS)


@dataclass(frozen=True, slots=True)
class AdmissionValidationResult:
    """Immutable outcome returned by ``validate_admission``."""

    admitted: bool
    blocked: bool
    verdict: str
    reason: str
    reasons: tuple[str, ...]
    kind: str
    safe_target: str
    safe_test_code: str
    safe_traceback: str
    safe_git_context: str
    safe_clipboard: str
    diagnostic_brief: str
    redaction_summary: dict[str, Any]
    redacted: bool
    claim_checked: bool
    claim_passed: bool
    claim_severity: str
    verified_claims: tuple[dict[str, Any], ...]
    falsified_claims: tuple[dict[str, Any], ...]
    claim_summary: str
    claim_report: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted, "blocked": self.blocked,
            "verdict": self.verdict, "reason": self.reason,
            "reasons": list(self.reasons), "kind": self.kind,
            "safe_target": self.safe_target,
            "redaction_summary": dict(self.redaction_summary),
            "redacted": self.redacted, "claim_checked": self.claim_checked,
            "claim_passed": self.claim_passed, "claim_severity": self.claim_severity,
            "verified_count": len(self.verified_claims),
            "falsified_count": len(self.falsified_claims),
            "verified_claims": [dict(c) for c in self.verified_claims],
            "falsified_claims": [dict(c) for c in self.falsified_claims],
            "claim_summary": self.claim_summary,
        }


def _merge_counts(dest: dict[str, int], src: Mapping[str, int]) -> None:
    for key, val in src.items():
        if val:
            dest[key] = dest.get(key, 0) + int(val)


def _parses_as_python(source: str) -> bool:
    try:
        ast.parse(source)
        return True
    except SyntaxError:
        return False


def _redact_probe_code(test_code: str, stats: dict[str, int], stage: str) -> str:
    """Redact secrets from Python proof probe code while preserving valid syntax."""
    raw = str(test_code or "")
    if not raw.strip():
        return ""
    was_valid_py = _parses_as_python(raw)
    cleaned, report = arena_admission_redact_hook.redact_arena_admission_with_report(
        raw, stage=f"{stage}:probe"
    )
    cleaned_str = str(cleaned)
    if not was_valid_py or _parses_as_python(cleaned_str):
        _merge_counts(stats, report.categories)
        return cleaned_str

    # Bare KV regex inside string literals (e.g. print("password=foo")) can break quotes;
    # fall back to AST literal redaction plus token-only regexes to keep syntax valid.
    fallback_stats: dict[str, int] = {}
    safe = arena_admission_redact_hook._redact_python_ast(raw, fallback_stats)
    for regex, cat, placeholder in (
        (arena_admission_redact_hook._PEM_RE, "private_key", arena_admission_redact_hook.REDACTED_PRIVATE_KEY),
        (arena_admission_redact_hook._JWT_RE, "jwt", arena_admission_redact_hook.REDACTED_JWT),
        (arena_admission_redact_hook._PROVIDER_KEY_RE, "api_key", arena_admission_redact_hook.REDACTED_API_KEY),
    ):
        def _sub(_match: Any, _cat: str = cat, _ph: str = placeholder) -> str:
            fallback_stats[_cat] = fallback_stats.get(_cat, 0) + 1
            return _ph
        safe = regex.sub(_sub, safe)
    _merge_counts(stats, fallback_stats)
    return safe


def _build_diagnostic_brief_text(sections: Mapping[str, str]) -> str:
    if set(sections) == {"target"}:
        return sections["target"]
    return "\n\n".join(
        f"{label}\n{sections[key]}" for key, label in _SECTION_LABELS if key in sections and sections[key]
    )


def _compute_claim_severity(falsified: list[dict[str, Any]]) -> str:
    if not falsified:
        return "ok"
    if any(str(item.get("kind") or "") == "path_escape" for item in falsified):
        return "critical"
    return "high" if len(falsified) >= 3 else "warning"


def _record_audit(decision: AdmissionValidationResult) -> None:
    total_red = int(decision.redaction_summary.get("total_redactions", 0) or 0)
    with _AUDIT_LOCK:
        _AUDIT_METRICS["total_admissions"] += 1
        if decision.admitted:
            _AUDIT_METRICS["admitted_count"] += 1
        else:
            _AUDIT_METRICS["blocked_count"] += 1
            if decision.claim_checked and not decision.claim_passed:
                _AUDIT_METRICS["falsified_claim_blocks"] += 1
        if decision.redacted:
            _AUDIT_METRICS["redacted_admissions"] += 1
            _AUDIT_METRICS["total_redactions"] += total_red
        _AUDIT_METRICS["last_verdict"] = decision.verdict
        _AUDIT_METRICS["last_ts"] = time.time()


def get_admission_audit_stats() -> dict[str, Any]:
    """Return a snapshot of admission gate audit metrics."""
    with _AUDIT_LOCK:
        return dict(_AUDIT_METRICS)


def _reset_admission_audit_stats() -> None:
    """Reset in-memory admission audit metrics (intended for tests)."""
    with _AUDIT_LOCK:
        _AUDIT_METRICS.clear()
        _AUDIT_METRICS.update(_EMPTY_METRICS)


def validate_admission(
    target: str,
    *,
    kind: str = "code",
    test_code: str = "",
    traceback_text: str = "",
    git_context: str = "",
    clipboard_text: str = "",
    clipboard_app: str = "",
    clipboard_window_title: str = "",
    clipboard_process: str = "",
    repo_root: Path | str | None = None,
    block_on_falsified_claims: bool = True,
    extra_pm_markers: tuple[str, ...] = (),
    stage: str = "arena_admission",
) -> AdmissionValidationResult:
    """Redact all admission channels and falsify inline code/path claims before entry."""
    clean_target = str(target or "").strip()
    if not clean_target:
        raise ValueError("Arena stress_test target must not be empty.")

    eff_kind = str(kind or "code").strip().lower()
    if eff_kind not in VALID_ARENA_KINDS:
        eff_kind = "code"
    eff_root = Path(repo_root).resolve() if repo_root is not None else PROJECT_ROOT

    merged_counts: dict[str, int] = {}
    redacted_target, target_report = arena_admission_redact_hook.redact_arena_admission_with_report(
        clean_target, stage=stage
    )
    _merge_counts(merged_counts, target_report.categories)
    safe_target = arena_local_redact_sense.strip_secrets(str(redacted_target), stats=merged_counts)

    brief = arena_local_redact_sense.build_redacted_diagnostic_brief(
        target=safe_target, traceback_text=traceback_text, git_context=git_context,
        clipboard_text=clipboard_text, clipboard_app=clipboard_app,
        clipboard_window_title=clipboard_window_title, clipboard_process=clipboard_process,
        extra_pm_markers=extra_pm_markers,
    )
    _merge_counts(merged_counts, brief.redaction_counts)

    sections = dict(brief.sections)
    brief_changed = False
    for sec_key in ("traceback", "git_context", "clipboard"):
        sec_val = sections.get(sec_key)
        if not sec_val:
            continue
        ast_cleaned, sec_report = arena_admission_redact_hook.redact_arena_admission_with_report(
            sec_val, stage=f"{stage}:{sec_key}"
        )
        ast_str = str(ast_cleaned)
        if sec_report.redacted:
            _merge_counts(merged_counts, sec_report.categories)
        if ast_str != sec_val:
            sections[sec_key] = ast_str
            brief_changed = True

    safe_traceback = sections.get("traceback", "")
    safe_git_context = sections.get("git_context", "")
    safe_clipboard = sections.get("clipboard", "")
    diagnostic_brief = (_build_diagnostic_brief_text(sections) if brief_changed else brief.brief_text) or safe_target
    safe_test_code = _redact_probe_code(test_code, merged_counts, stage)

    total_redactions = sum(v for k, v in merged_counts.items() if k != "skipped_password_manager")
    redaction_summary: dict[str, Any] = {
        "total_redactions": total_redactions,
        "categories": dict(merged_counts),
        "skipped_sources": list(brief.skipped_sources),
    }

    claim_checked = False
    claim_passed = True
    claim_severity = "ok"
    verified_list: list[dict[str, Any]] = []
    falsified_list: list[dict[str, Any]] = []
    claim_summary = ""
    claim_report_dict: dict[str, Any] | None = None
    admitted, blocked, verdict, reasons, reason = True, False, "ADMITTED", (), "admission_passed"

    if arena_claim_bridge.is_coding_claim_candidate(
        safe_target, safe_traceback, safe_git_context, safe_clipboard, kind=eff_kind
    ):
        claim_checked = True
        combined_claims = "\n\n".join(
            part for part in (safe_target, safe_traceback, safe_git_context, safe_clipboard) if part.strip()
        )
        report = claim_verifier.verify_draft_claims(combined_claims, repo_root=eff_root)
        claim_passed = bool(report.passed)
        verified_list = [
            dict(arena_admission_redact_hook.redact_arena_admission(f.to_dict(), stage=f"{stage}:claim"))
            for f in report.verified
        ]
        falsified_list = [
            dict(arena_admission_redact_hook.redact_arena_admission(f.to_dict(), stage=f"{stage}:claim"))
            for f in report.falsified
        ]
        claim_severity = _compute_claim_severity(falsified_list)
        claim_summary = str(
            arena_admission_redact_hook.redact_arena_admission(report.summary, stage=f"{stage}:claim")
        )
        claim_report_dict = {
            "triggered": True, "passed": claim_passed, "severity": claim_severity,
            "checked_count": report.checked_count, "verified_count": len(verified_list),
            "falsified_count": len(falsified_list), "verified": verified_list,
            "falsified": falsified_list, "summary": claim_summary,
        }
        if block_on_falsified_claims and not claim_passed:
            admitted, blocked, verdict = False, True, "BLOCKED"
            reasons = tuple(sorted({f"claim_falsified:{f.get('kind', 'unknown')}" for f in falsified_list}))
            reason = (
                f"Admission blocked: {len(falsified_list)} falsified claim(s) "
                f"before simulation entry ({claim_summary})"
            )

    decision = AdmissionValidationResult(
        admitted=admitted, blocked=blocked, verdict=verdict, reason=reason, reasons=reasons,
        kind=eff_kind, safe_target=safe_target, safe_test_code=safe_test_code,
        safe_traceback=safe_traceback, safe_git_context=safe_git_context,
        safe_clipboard=safe_clipboard, diagnostic_brief=diagnostic_brief,
        redaction_summary=redaction_summary, redacted=total_redactions > 0,
        claim_checked=claim_checked, claim_passed=claim_passed,
        claim_severity=claim_severity, verified_claims=tuple(verified_list),
        falsified_claims=tuple(falsified_list), claim_summary=claim_summary,
        claim_report=claim_report_dict,
    )
    _record_audit(decision)
    return decision


def build_blocked_admission_result(
    admission: AdmissionValidationResult,
    *,
    run_id: str,
    duration_ms: int,
    claim_avoidance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the standardized SimulationArena result dict for a blocked admission."""
    vulns = [admission.reason]
    for item in admission.falsified_claims[:5]:
        raw_ref = str(item.get("raw") or item.get("path") or item.get("symbol") or "").strip()
        detail = str(item.get("reason") or item.get("kind") or "falsified claim").strip()
        entry = f"Falsified claim `{raw_ref}`: {detail}" if raw_ref else f"Falsified claim: {detail}"
        if entry not in vulns:
            vulns.append(entry)

    payload: dict[str, Any] = {
        "ok": True, "blocked": True, "admitted": False, "run_id": run_id,
        "target": admission.safe_target, "kind": admission.kind, "verdict": "BLOCKED",
        "confidence": 100, "blue_defense": "", "red_attack": "",
        "blue_summary": "", "red_summary": "", "probe_passed": None, "probe_output": "",
        "vulnerabilities": vulns, "hardening_patches": [], "summary_md": admission.reason,
        "reason": admission.reason, "blocked_reasons": list(admission.reasons),
        "redaction_summary": dict(admission.redaction_summary),
        "admission": admission.to_dict(), "duration_ms": int(duration_ms), "created_at": time.time(),
    }
    if admission.claim_report is not None:
        payload["claim_telemetry"] = dict(admission.claim_report)
    if claim_avoidance is not None:
        payload["claim_avoidance"] = dict(claim_avoidance)
    return payload
