"""Synapse bridging ImmuneSystem quarantine verdicts into secret-redacted FailureAutopsyEngine rules."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
import threading
import time
from typing import Any

from core.cognition.failure_autopsy import FailureAutopsyEngine, get_default_engine
from core.security.arena_secret_redactor import redact_text

_LOCK = threading.RLock()
_RECENT_BRIDGES: deque[dict[str, Any]] = deque(maxlen=50)
_BRIDGE_STATS: dict[str, Any] = {
    "verdicts_processed": 0,
    "rules_recorded": 0,
    "skipped_non_quarantine": 0,
    "total_redactions": 0,
    "redaction_categories": {},
    "last_rule_id": "",
    "last_activity_ts": 0.0,
}

_HIGH_SEVERITIES = frozenset({"high", "critical", "severe"})


def _redact_value(value: Any, stats: dict[str, int]) -> Any:
    """Recursively redact secrets from strings, mappings, and sequences."""
    if isinstance(value, str):
        return redact_text(value, stats=stats)
    if isinstance(value, Mapping):
        return {str(k): _redact_value(v, stats) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, stats) for item in value]
    return value


def _derive_tool_name(payload: Mapping[str, Any]) -> str:
    details = payload.get("details") if isinstance(payload.get("details"), Mapping) else {}
    for candidate in (
        payload.get("tool"),
        payload.get("tool_name"),
        details.get("tool"),
        payload.get("code_path"),
        payload.get("isolation_key"),
    ):
        cleaned = str(candidate or "").strip()
        if cleaned:
            return cleaned[:120]
    return "immune_quarantine"


def _flatten_evidence(evidence: Any, stats: dict[str, int]) -> str:
    if evidence is None:
        return ""
    redacted = _redact_value(evidence, stats)
    if isinstance(redacted, str):
        return redacted.strip()
    if isinstance(redacted, Mapping):
        parts = [f"{k}={v}" for k, v in redacted.items() if str(v).strip()]
        return "; ".join(parts)
    if isinstance(redacted, list):
        return "; ".join(str(item).strip() for item in redacted if str(item).strip())
    return str(redacted).strip()


def _extract_verdict_fields(verdict: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    """Normalize heterogeneous immune quarantine verdicts and redact all string fields."""
    stats: dict[str, int] = {}
    rule_obj = verdict.get("rule") if isinstance(verdict.get("rule"), Mapping) else {}
    details = verdict.get("details") if isinstance(verdict.get("details"), Mapping) else {}

    kind = str(verdict.get("kind") or rule_obj.get("kind") or "").strip().lower()
    severity = str(verdict.get("severity") or rule_obj.get("severity") or "high").strip().lower() or "high"
    sig_id = str(verdict.get("signature_id") or "").strip()
    breach_source = str(verdict.get("breach_source") or "").strip().lower()

    tool_name_raw = _derive_tool_name(verdict)
    tool_name = redact_text(tool_name_raw, stats=stats) or "immune_quarantine"

    text_fragments: list[str] = []
    for raw_field in (
        verdict.get("error"),
        details.get("error"),
        verdict.get("reason"),
        rule_obj.get("reason"),
        verdict.get("summary"),
    ):
        text = str(raw_field or "").strip()
        if text:
            redacted = redact_text(text, stats=stats)
            if redacted and redacted not in text_fragments:
                text_fragments.append(redacted)

    evidence_text = _flatten_evidence(verdict.get("evidence"), stats)
    if evidence_text and evidence_text not in text_fragments:
        text_fragments.append(evidence_text)

    count_raw = verdict.get("count", verdict.get("failure_count", rule_obj.get("failure_count", 1)))
    threshold_raw = verdict.get("threshold", rule_obj.get("threshold", 1))
    try:
        count = max(0, int(count_raw or 0))
    except (TypeError, ValueError):
        count = 1
    try:
        threshold = max(1, int(threshold_raw or 1))
    except (TypeError, ValueError):
        threshold = 1

    explicit_isolated = verdict.get("isolated")
    explicit_quarantined = verdict.get("quarantined")
    if explicit_isolated is None and explicit_quarantined is None:
        is_quarantined = True if kind == "forged_tool_quarantine" else (count >= threshold)
    else:
        is_quarantined = bool(explicit_isolated) or bool(explicit_quarantined) or kind == "forged_tool_quarantine"

    error_text = " | ".join(text_fragments) or f"Immune quarantine triggered for {tool_name} ({severity})"
    normalized = {
        "kind": kind or "immune_quarantine",
        "severity": severity,
        "signature_id": sig_id,
        "breach_source": breach_source,
        "tool_name": tool_name,
        "error": error_text,
        "count": count,
        "threshold": threshold,
        "is_quarantined": is_quarantined,
        "explicit_non_quarantine": (
            explicit_isolated is False
            and explicit_quarantined is False
            and kind != "forged_tool_quarantine"
        ),
    }
    return normalized, stats


def _record_stats(
    *,
    recorded: bool,
    rule_id: str = "",
    tool_name: str = "",
    redaction_stats: Mapping[str, int] | None = None,
) -> None:
    now = time.time()
    cats = dict(redaction_stats or {})
    red_total = sum(int(v) for v in cats.values())
    with _LOCK:
        _BRIDGE_STATS["verdicts_processed"] += 1
        _BRIDGE_STATS["last_activity_ts"] = now
        if recorded:
            _BRIDGE_STATS["rules_recorded"] += 1
            _BRIDGE_STATS["last_rule_id"] = rule_id
        else:
            _BRIDGE_STATS["skipped_non_quarantine"] += 1
        _BRIDGE_STATS["total_redactions"] += red_total
        agg_cats: dict[str, int] = _BRIDGE_STATS["redaction_categories"]
        for k, v in cats.items():
            agg_cats[k] = int(agg_cats.get(k, 0)) + int(v)
        _RECENT_BRIDGES.append(
            {
                "recorded": recorded,
                "rule_id": rule_id,
                "tool_name": tool_name,
                "redacted_count": red_total,
                "ts": now,
            }
        )


def on_quarantine_verdict(
    verdict: Mapping[str, Any] | str,
    *,
    autopsy_engine: FailureAutopsyEngine | None = None,
    verify: bool | None = None,
    clean_controls: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Redact secrets from an immune quarantine verdict and record a FailureAutopsy avoidance rule."""
    if isinstance(verdict, str):
        stripped = verdict.strip()
        if not stripped:
            _record_stats(recorded=False)
            return {"ok": True, "recorded": False, "reason": "empty_verdict"}
        verdict_map: Mapping[str, Any] = {"summary": stripped, "quarantined": True}
    elif isinstance(verdict, Mapping):
        if not verdict:
            _record_stats(recorded=False)
            return {"ok": True, "recorded": False, "reason": "empty_verdict"}
        verdict_map = verdict
    else:
        _record_stats(recorded=False)
        return {"ok": True, "recorded": False, "reason": "unsupported_verdict_type"}

    normalized, stats = _extract_verdict_fields(verdict_map)
    if normalized["explicit_non_quarantine"]:
        _record_stats(
            recorded=False,
            tool_name=normalized["tool_name"],
            redaction_stats=stats,
        )
        return {
            "ok": True,
            "recorded": False,
            "reason": "not_quarantined",
            "tool_name": normalized["tool_name"],
            "redacted_count": sum(stats.values()),
            "redaction_categories": dict(stats),
        }

    should_verify = (
        bool(verify)
        if verify is not None
        else (
            normalized["is_quarantined"]
            or normalized["severity"] in _HIGH_SEVERITIES
            or normalized["count"] >= normalized["threshold"]
        )
    )

    engine = autopsy_engine if autopsy_engine is not None else get_default_engine()
    payload = {
        "tool": normalized["tool_name"],
        "error": normalized["error"],
        "signature_id": normalized["signature_id"],
        "severity": normalized["severity"],
    }
    rule = engine.record_avoidance_rule(
        payload,
        tool_name=normalized["tool_name"],
        verify=should_verify,
        source_kind="immune_quarantine",
        clean_controls=clean_controls,
        redact_secrets=True,
    )

    # Safety pass: guarantee no secret fragments persist in directive, assertion, trigger, or samples.
    lock = getattr(engine, "_lock", None)
    if lock is not None:
        with lock:
            rule.avoidance_directive = redact_text(rule.avoidance_directive, stats=stats)
            rule.check_assertion = redact_text(rule.check_assertion, stats=stats)
            rule.trigger_pattern = redact_text(rule.trigger_pattern, stats=stats)
            rule.raw_samples = [redact_text(s, stats=stats) for s in rule.raw_samples]
            rule.token_cost = max(1, len(rule.avoidance_directive.split()))
            rule_dict = rule.to_dict()
    else:
        rule.avoidance_directive = redact_text(rule.avoidance_directive, stats=stats)
        rule.check_assertion = redact_text(rule.check_assertion, stats=stats)
        rule.trigger_pattern = redact_text(rule.trigger_pattern, stats=stats)
        rule.raw_samples = [redact_text(s, stats=stats) for s in rule.raw_samples]
        rule.token_cost = max(1, len(rule.avoidance_directive.split()))
        rule_dict = rule.to_dict()

    redacted_total = sum(stats.values())
    _record_stats(
        recorded=True,
        rule_id=rule.rule_id,
        tool_name=rule.tool_name,
        redaction_stats=stats,
    )
    return {
        "ok": True,
        "recorded": True,
        "rule_id": rule.rule_id,
        "signature_id": rule.signature_id,
        "tool_name": rule.tool_name,
        "trigger_pattern": rule.trigger_pattern,
        "avoidance_directive": rule.avoidance_directive,
        "verified": rule.verified,
        "redacted_count": redacted_total,
        "redaction_categories": dict(stats),
        "source_kind": rule.source_kind,
        "rule": rule_dict,
    }


def get_bridge_stats() -> dict[str, Any]:
    """Return a snapshot of immune-to-autopsy redaction bridge telemetry."""
    with _LOCK:
        return {
            **_BRIDGE_STATS,
            "redaction_categories": dict(_BRIDGE_STATS["redaction_categories"]),
            "recent": list(_RECENT_BRIDGES),
        }


def _reset_bridge_stats() -> None:
    """Reset in-memory bridge telemetry (intended for tests)."""
    with _LOCK:
        _BRIDGE_STATS["verdicts_processed"] = 0
        _BRIDGE_STATS["rules_recorded"] = 0
        _BRIDGE_STATS["skipped_non_quarantine"] = 0
        _BRIDGE_STATS["total_redactions"] = 0
        _BRIDGE_STATS["redaction_categories"] = {}
        _BRIDGE_STATS["last_rule_id"] = ""
        _BRIDGE_STATS["last_activity_ts"] = 0.0
        _RECENT_BRIDGES.clear()
