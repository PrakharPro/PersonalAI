"""Secret-redacted telemetry bridge fusing claim falsification with ImmuneSystem."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import logging
from pathlib import Path
import re
from typing import Any

from core.bus import Event, Priority
from core.cognition import claim_verifier
from core.security import arena_local_redact_sense, arena_secret_redactor

logger = logging.getLogger("desktop_friend.arena_claim_bridge")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_FENCED_RE = re.compile(r"```[\s\S]*?```")
_INLINE_TICK_RE = re.compile(r"`([^`\n]+)`")
_CODING_CLAIM_KINDS = frozenset({"code", "claim", "architecture"})


def redact_claim_text(text: str, *, stats: dict[str, int] | None = None) -> str:
    """Apply layered regex and AST secret redaction to claim/telemetry text."""
    raw = str(text or "")
    if not raw:
        return ""
    return arena_secret_redactor.redact_text(arena_local_redact_sense.strip_secrets(raw, stats=stats), stats=stats)


def _redact_obj(value: Any, stats: dict[str, int]) -> Any:
    if isinstance(value, str):
        return redact_claim_text(value, stats=stats)
    if isinstance(value, Mapping):
        traced, report = arena_secret_redactor.redact_trace_with_report(value)
        for key, val in report.categories.items():
            if key != "skipped_password_manager":
                stats[key] = stats.get(key, 0) + int(val)
        return {k: _redact_obj(v, stats) for k, v in traced.items()}
    if isinstance(value, list):
        return [_redact_obj(item, stats) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_obj(item, stats) for item in value)
    return value


def has_backtick_citations(text: str) -> bool:
    """Return True if ``text`` contains inline backtick citations outside code fences."""
    return bool(_INLINE_TICK_RE.search(_FENCED_RE.sub("", str(text or ""))))


def is_coding_claim_candidate(*texts: str, kind: str = "code") -> bool:
    """Return True when ``kind`` is a coding/claim arena run with inline backtick citations."""
    return str(kind or "code").strip().lower() in _CODING_CLAIM_KINDS and any(
        has_backtick_citations(t) for t in texts if t
    )


def _emit_event(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
    if bus is None:
        return
    ev = Event(topic=topic, payload=payload, source="arena_claim_bridge", priority=priority)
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


@dataclass(frozen=True, slots=True)
class ArenaClaimBrief:
    """Redacted claim-falsification and immune-telemetry brief for an arena run."""

    triggered: bool
    run_id: str
    kind: str
    passed: bool
    severity: str
    checked_count: int
    verified_count: int
    falsified_count: int
    verified: tuple[dict[str, Any], ...]
    falsified: tuple[dict[str, Any], ...]
    immune_health_score: int | None
    immune_status: str
    immune_correlated_clusters: tuple[dict[str, Any], ...]
    immune_escalated: bool
    redaction_count: int
    redaction_categories: dict[str, int]
    summary: str
    operator_brief: str
    recommendations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered, "run_id": self.run_id, "kind": self.kind,
            "passed": self.passed, "severity": self.severity,
            "checked_count": self.checked_count, "verified_count": self.verified_count,
            "falsified_count": self.falsified_count,
            "verified": [dict(x) for x in self.verified], "falsified": [dict(x) for x in self.falsified],
            "immune_health_score": self.immune_health_score, "immune_status": self.immune_status,
            "immune_correlated_clusters": [dict(x) for x in self.immune_correlated_clusters],
            "immune_escalated": self.immune_escalated, "redaction_count": self.redaction_count,
            "redaction_categories": dict(self.redaction_categories), "summary": self.summary,
            "operator_brief": self.operator_brief, "recommendations": list(self.recommendations),
        }


def _extract_markers(falsified: Sequence[Mapping[str, Any]]) -> set[str]:
    markers: set[str] = set()
    for item in falsified:
        for raw_val in (item.get("path"), item.get("symbol")):
            val = str(raw_val or "").strip().lower()
            if len(val) >= 3:
                markers.add(val)
                base = Path(val).name.lower()
                if len(base) >= 3:
                    markers.add(base)
    return markers


def _correlate_immune_findings(
    immune_system: Any, falsified: Sequence[Mapping[str, Any]], stats: dict[str, int]
) -> tuple[int | None, str, tuple[dict[str, Any], ...], bool]:
    if immune_system is None or not callable(getattr(immune_system, "get_status", None)):
        return None, "unavailable", (), False
    try:
        status_raw = immune_system.get_status()
    except Exception:
        logger.debug("ImmuneSystem.get_status failed", exc_info=True)
        return None, "unavailable", (), False
    if not isinstance(status_raw, Mapping):
        return None, "unavailable", (), False

    raw_health = status_raw.get("health_score")
    health_score = int(raw_health) if isinstance(raw_health, (int, float)) else None
    immune_status = str(status_raw.get("status") or "unknown")
    markers = _extract_markers(falsified)
    correlated: list[dict[str, Any]] = []
    escalated = False

    for cluster in status_raw.get("error_clusters") or ():
        if not isinstance(cluster, Mapping):
            continue
        sig = str(cluster.get("signature") or "").lower()
        is_esc = bool(cluster.get("escalated")) or int(cluster.get("count", 0) or 0) >= 3
        if markers and (any(m in sig for m in markers) or is_esc):
            correlated.append(_redact_obj(dict(cluster), stats))
            escalated = escalated or is_esc
    if markers:
        for inc in status_raw.get("recent_incidents") or ():
            if isinstance(inc, Mapping) and any(m in str(inc.get("summary") or "").lower() for m in markers):
                correlated.append(_redact_obj({"kind": inc.get("kind"), "summary": inc.get("summary"), "healed": inc.get("healed")}, stats))
    return health_score, immune_status, tuple(correlated[:12]), escalated


def _record_immune_falsification(
    immune_system: Any, *, run_id: str, kind: str, falsified: Sequence[Mapping[str, Any]], stats: dict[str, int]
) -> bool:
    if immune_system is None or not falsified:
        return False
    first = falsified[0]
    target = str(first.get("path") or first.get("symbol") or first.get("raw") or "claim")[:80]
    sig = redact_claim_text(f"arena_claim_falsified:{kind}:{first.get('kind', 'falsified')}:{target}", stats=stats)
    sample = _redact_obj({"run_id": run_id, "kind": kind, "falsified_count": len(falsified), "first_reason": first.get("reason", "")}, stats)
    try:
        if callable(record_fn := getattr(immune_system, "_record_fault_occurrence", None)):
            record_fn(sig, topic="arena.claim.falsified", sample=sample)
        elif callable(append_fn := getattr(immune_system, "_append_incident", None)):
            append_fn("arena_claim_falsified", sig, details=sample, healed=False)
    except Exception:
        logger.debug("Failed to record falsification in ImmuneSystem", exc_info=True)
        return False
    try:
        st = immune_system.get_status() if callable(getattr(immune_system, "get_status", None)) else {}
        return any(
            isinstance(c, Mapping) and str(c.get("signature") or "") == sig
            and (bool(c.get("escalated")) or int(c.get("count", 0) or 0) >= 3)
            for c in (st or {}).get("error_clusters") or ()
        )
    except Exception:
        return False


def _compute_severity(falsified: Sequence[Mapping[str, Any]], *, immune_health: int | None, immune_escalated: bool) -> str:
    if not falsified:
        return "ok"
    if any(str(f.get("kind") or "") == "path_escape" for f in falsified):
        return "critical"
    if len(falsified) >= 3 or immune_escalated or (immune_health is not None and immune_health < 85):
        return "high"
    return "warning"


def _build_recommendations(
    falsified: Sequence[Mapping[str, Any]], *, immune_health: int | None, immune_escalated: bool
) -> tuple[str, ...]:
    kinds = {str(f.get("kind") or "") for f in falsified}
    recs: list[str] = []
    if "path_escape" in kinds:
        recs.append("Reject citations escaping repo_root and review target provenance for path traversal.")
    if kinds & {"missing_path", "missing_module"}:
        recs.append("Verify cited file/module paths exist in the repository before trusting arena conclusions.")
    if "missing_symbol" in kinds:
        recs.append("Cross-check cited AST symbols against current source definitions to remove hallucinated APIs.")
    if "invalid_line" in kinds:
        recs.append("Recompute cited line ranges against the latest file revisions.")
    if immune_escalated:
        recs.append("Inspect escalated ImmuneSystem fault clusters; repeated falsified arena claims were detected.")
    elif immune_health is not None and immune_health < 85:
        recs.append(f"ImmuneSystem health is degraded ({immune_health}/100); review recent incidents alongside arena output.")
    return tuple(recs)


def _render_operator_brief(
    *, run_id: str, kind: str, severity: str, checked_count: int, verified_count: int,
    falsified: Sequence[Mapping[str, Any]], immune_health: int | None, immune_status: str,
    correlated_count: int, redaction_count: int, recommendations: Sequence[str], stats: dict[str, int],
) -> str:
    health_lbl = f"{immune_health}/100" if immune_health is not None else "n/a"
    lines = [
        f"[ARENA CLAIM TELEMETRY | {severity.upper()}] run={run_id or 'n/a'} kind={kind}",
        f"Citations: {verified_count}/{checked_count} verified, {len(falsified)} falsified | Redactions: {redaction_count}",
        f"ImmuneSystem: status={immune_status} health={health_lbl} correlated_clusters={correlated_count}",
    ]
    if falsified:
        lines.append("Top falsified claims:")
        lines.extend(f"- [{i.get('kind', 'unknown')}] {i.get('raw', '')}: {i.get('reason', '')}" for i in falsified[:5])
    if recommendations:
        lines.append("Operator actions:")
        lines.extend(f"- {r}" for r in recommendations)
    return redact_claim_text("\n".join(lines), stats=stats)


def annotate_arena_claims(
    *, target: str = "", blue_defense: str = "", red_attack: str = "", summary_md: str = "",
    vulnerabilities: Sequence[str] = (), hardening_patches: Sequence[str] = (), kind: str = "code",
    run_id: str = "", repo_root: str | Path | None = None, immune_system: Any = None,
    bus: Any = None, record_immune_fault: bool = True,
) -> ArenaClaimBrief:
    """Verify arena backtick citations, fuse ImmuneSystem telemetry, and redact all outputs."""
    stats: dict[str, int] = {}
    eff_kind = str(kind or "code").strip().lower() or "code"
    eff_run_id = redact_claim_text(str(run_id or "").strip(), stats=stats)
    parts = [target, blue_defense, red_attack, summary_md, *vulnerabilities, *hardening_patches]
    combined = "\n\n".join(c for c in (redact_claim_text(p, stats=stats) for p in parts) if c.strip())

    if not has_backtick_citations(combined):
        health, im_status, clusters, escalated = _correlate_immune_findings(immune_system, (), stats)
        total_red = sum(v for k, v in stats.items() if k != "skipped_password_manager")
        brief_txt = _render_operator_brief(
            run_id=eff_run_id, kind=eff_kind, severity="ok", checked_count=0, verified_count=0,
            falsified=(), immune_health=health, immune_status=im_status,
            correlated_count=len(clusters), redaction_count=total_red, recommendations=(), stats=stats,
        )
        return ArenaClaimBrief(
            triggered=False, run_id=eff_run_id, kind=eff_kind, passed=True, severity="ok",
            checked_count=0, verified_count=0, falsified_count=0, verified=(), falsified=(),
            immune_health_score=health, immune_status=im_status, immune_correlated_clusters=clusters,
            immune_escalated=escalated, redaction_count=total_red, redaction_categories=dict(stats),
            summary="No inline backtick citations found; claim verifier skipped.",
            operator_brief=brief_txt, recommendations=(),
        )

    eff_root = Path(repo_root).resolve() if repo_root is not None else PROJECT_ROOT
    report = claim_verifier.verify_draft_claims(combined, repo_root=eff_root)
    verified = tuple(_redact_obj(f.to_dict(), stats) for f in report.verified)
    falsified = tuple(_redact_obj(f.to_dict(), stats) for f in report.falsified)

    escalated = bool(falsified and record_immune_fault and _record_immune_falsification(
        immune_system, run_id=eff_run_id, kind=eff_kind, falsified=falsified, stats=stats
    ))
    health, im_status, clusters, corr_esc = _correlate_immune_findings(immune_system, falsified, stats)
    escalated = escalated or corr_esc
    severity = _compute_severity(falsified, immune_health=health, immune_escalated=escalated)
    recs = tuple(redact_claim_text(r, stats=stats) for r in _build_recommendations(falsified, immune_health=health, immune_escalated=escalated))
    summary = redact_claim_text(report.summary, stats=stats)
    total_red = sum(v for k, v in stats.items() if k != "skipped_password_manager")
    operator_brief = _render_operator_brief(
        run_id=eff_run_id, kind=eff_kind, severity=severity, checked_count=report.checked_count,
        verified_count=len(verified), falsified=falsified, immune_health=health, immune_status=im_status,
        correlated_count=len(clusters), redaction_count=total_red, recommendations=recs, stats=stats,
    )
    brief = ArenaClaimBrief(
        triggered=True, run_id=eff_run_id, kind=eff_kind, passed=report.passed, severity=severity,
        checked_count=report.checked_count, verified_count=len(verified), falsified_count=len(falsified),
        verified=verified, falsified=falsified, immune_health_score=health, immune_status=im_status,
        immune_correlated_clusters=clusters, immune_escalated=escalated, redaction_count=total_red,
        redaction_categories=dict(stats), summary=summary, operator_brief=operator_brief, recommendations=recs,
    )
    payload = brief.to_dict()
    _emit_event(bus, "arena.claim.telemetry", payload, priority=Priority.HIGH if not report.passed else Priority.NORMAL)
    if not report.passed:
        _emit_event(bus, "arena.claim.falsified", payload, priority=Priority.HIGH)
    return brief
