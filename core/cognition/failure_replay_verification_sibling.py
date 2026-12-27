"""Replay verification, avoidance-rule synthesis, and MDL zero-ROI pruning."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import math
import re
import time
from typing import Any

OVERBROAD_PATTERNS = frozenset({"", ".", ".*", ".+", "^.*$", r"\s*", r"\w+"})

_DIRECTIVE_HINTS = {
    "KeyError": "Verify key '{trig}' exists (or use .get()) before invoking {tool_name}.",
    "FileNotFoundError": "Confirm path '{trig}' exists on disk before calling {tool_name}.",
    "ModuleNotFoundError": "Check that module '{trig}' is installed/importable before running {tool_name}.",
    "ImportError": "Verify symbol/module '{trig}' is exported before running {tool_name}.",
    "TimeoutError": "Bound input size or add early termination before retrying {tool_name}.",
    "PermissionError": "Avoid restricted paths matching '{trig}' when calling {tool_name}.",
    "TypeError": "Validate argument types around '{trig}' before invoking {tool_name}.",
    "ValueError": "Validate value range/format for '{trig}' before invoking {tool_name}.",
    "SyntaxError": "Check syntax around '{trig}' before submitting to {tool_name}.",
    "JSONDecodeError": "Validate JSON structure before parsing output from {tool_name}.",
    "AttributeError": "Guard attribute '{trig}' with hasattr/type check in {tool_name}.",
    "AssertionError": "Resolve failed invariant '{trig}' before retrying {tool_name}.",
}


def build_avoidance_directive(
    tool_name: str, error_type: str, trigger_pattern: str, normalized: str
) -> str:
    """Build a concise, actionable avoidance directive for a failure signature."""
    trig = trigger_pattern.replace("\\", "")
    template = _DIRECTIVE_HINTS.get(error_type)
    if template is not None:
        return template.format(trig=trig, tool_name=tool_name)
    return (
        f"Avoid repeating {error_type} in {tool_name} "
        f"triggered by '{trig}' ({normalized[:96]})."
    )


def build_check_assertion(trigger_pattern: str, tool_name: str) -> str:
    """Build a falsifiable pre-invocation check assertion string."""
    return f"not match({trigger_pattern!r}) before invoking {tool_name}"


@dataclass(frozen=True)
class ReplayVerificationResult:
    rule_id: str
    signature_id: str
    passed: bool
    positive_hits: int
    positive_total: int
    false_positives: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "signature_id": self.signature_id,
            "passed": self.passed,
            "positive_hits": self.positive_hits,
            "positive_total": self.positive_total,
            "false_positives": self.false_positives,
            "reason": self.reason,
        }


@dataclass
class AvoidanceRule:
    rule_id: str
    signature_id: str
    tool_name: str
    error_type: str
    trigger_pattern: str
    avoidance_directive: str
    check_assertion: str
    occurrences: int = 1
    times_injected: int = 0
    prevented_errors: int = 0
    token_cost: int = 0
    status: str = "active"
    created_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    recall_trace: dict[str, Any] = field(default_factory=dict)
    verified: bool = False
    verification_runs: int = 0
    verification_passed: int = 0
    source_kind: str = "tool_error"
    raw_samples: list[str] = field(default_factory=list)
    overbroad: bool = False

    def __post_init__(self) -> None:
        if self.token_cost <= 0:
            self.token_cost = max(1, len(self.avoidance_directive.split()))

    def matches_candidate(self, text: str) -> bool:
        candidate = str(text or "")
        if not candidate:
            return False
        try:
            if re.search(self.trigger_pattern, candidate, re.I):
                return True
        except re.error:
            if self.trigger_pattern.lower() in candidate.lower():
                return True
        return self.error_type != "ToolError" and self.error_type.lower() in candidate.lower()

    def mdl_roi_score(self) -> float:
        if self.times_injected <= 0:
            return 1.0
        return round(
            (self.prevented_errors / self.times_injected) / (1.0 + 0.02 * self.token_cost),
            4,
        )

    def mdl_description_cost(self) -> float:
        return round(self.token_cost * math.log2(max(2, len(self.trigger_pattern) + 2)), 4)

    def mdl_net_gain(self) -> float:
        confidence = 1.0 if self.verified else 0.5
        benefit = (self.prevented_errors * 12.0 + max(0, self.occurrences - 1) * 2.5) * confidence
        rent = self.times_injected * (1.0 + 0.15 * self.token_cost)
        return round(benefit - rent - 0.1 * self.mdl_description_cost(), 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "signature_id": self.signature_id,
            "tool_name": self.tool_name,
            "error_type": self.error_type,
            "trigger_pattern": self.trigger_pattern,
            "avoidance_directive": self.avoidance_directive,
            "check_assertion": self.check_assertion,
            "occurrences": self.occurrences,
            "times_injected": self.times_injected,
            "prevented_errors": self.prevented_errors,
            "token_cost": self.token_cost,
            "mdl_roi_score": self.mdl_roi_score(),
            "mdl_description_cost": self.mdl_description_cost(),
            "mdl_net_gain": self.mdl_net_gain(),
            "verified": self.verified,
            "verification_runs": self.verification_runs,
            "verification_passed": self.verification_passed,
            "source_kind": self.source_kind,
            "overbroad": self.overbroad,
            "status": self.status,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
            "recall_trace": self.recall_trace,
        }


def _read_sig_field(signature: Any, key: str, default: Any = "") -> Any:
    if isinstance(signature, Mapping):
        return signature.get(key, default)
    return getattr(signature, key, default)


def synthesize_avoidance_rule(
    signature: Any,
    *,
    existing_rule: AvoidanceRule | None = None,
    source_kind: str = "tool_error",
    directive_override: str = "",
    verify: bool = False,
    replay_samples: Sequence[str] | None = None,
    clean_controls: Sequence[str] | None = None,
    now: float | None = None,
) -> AvoidanceRule:
    """Synthesize or update a falsifiable AvoidanceRule from a matched FailureSignature."""
    signature_id = str(_read_sig_field(signature, "signature_id", "")).strip()
    tool_name = str(_read_sig_field(signature, "tool_name", "unknown_tool")).strip() or "unknown_tool"
    error_type = str(_read_sig_field(signature, "error_type", "ToolError")).strip() or "ToolError"
    normalized_message = str(_read_sig_field(signature, "normalized_message", error_type))
    trigger_pattern = str(_read_sig_field(signature, "trigger_pattern", "")).strip()
    raw_sample = str(_read_sig_field(signature, "raw_sample", "")).strip()
    raw_trace = _read_sig_field(signature, "recall_trace", {})
    recall_trace = dict(raw_trace) if isinstance(raw_trace, Mapping) else {}

    ts = time.time() if now is None else float(now)
    sample = raw_sample or normalized_message

    if existing_rule is not None:
        existing_rule.occurrences += 1
        existing_rule.last_seen_at = ts
        if sample and sample not in existing_rule.raw_samples and len(existing_rule.raw_samples) < 4:
            existing_rule.raw_samples.append(sample)
        if recall_trace.get("matched_count", 0) > 0:
            existing_rule.recall_trace = recall_trace
        if existing_rule.status == "pruned":
            existing_rule.status = "active"
            existing_rule.times_injected = 0
            existing_rule.prevented_errors = 0
            existing_rule.overbroad = False
            existing_rule.verified = False
        rule = existing_rule
    else:
        directive = directive_override or build_avoidance_directive(
            tool_name, error_type, trigger_pattern, normalized_message
        )
        rule = AvoidanceRule(
            rule_id=f"avoid_{signature_id}",
            signature_id=signature_id,
            tool_name=tool_name,
            error_type=error_type,
            trigger_pattern=trigger_pattern,
            avoidance_directive=directive,
            check_assertion=build_check_assertion(trigger_pattern, tool_name),
            occurrences=1,
            created_at=ts,
            last_seen_at=ts,
            recall_trace=recall_trace,
            source_kind=source_kind,
            raw_samples=[sample] if sample else [],
        )

    if verify:
        verify_rule_replay(rule, replay_samples=replay_samples, clean_controls=clean_controls)
    return rule


def verify_rule_replay(
    rule: AvoidanceRule,
    *,
    replay_samples: Sequence[str] | None = None,
    clean_controls: Sequence[str] | None = None,
) -> ReplayVerificationResult:
    """Replay-verify an AvoidanceRule against positive samples and clean controls."""
    pattern = str(rule.trigger_pattern or "").strip()
    positives = [
        str(s)
        for s in (replay_samples if replay_samples is not None else rule.raw_samples)
        if str(s or "").strip()
    ]
    if not positives:
        fallback = pattern.replace("\\", "").strip()
        positives = [fallback] if fallback else []

    controls = [
        f"{rule.tool_name}({{'status': 'ok', 'safe_check': True}})",
        "Operation completed successfully with valid parameters.",
    ]
    if clean_controls:
        controls.extend(str(c) for c in clean_controls if str(c or "").strip())

    positive_hits, false_positives, reason, overbroad_flag = 0, 0, "", False
    if pattern in OVERBROAD_PATTERNS:
        false_positives, reason, overbroad_flag = len(controls), "overbroad_pattern", True
    else:
        try:
            re.compile(pattern, re.I)
        except re.error:
            reason, overbroad_flag = "invalid_regex", True

    if not reason:
        positive_hits = sum(1 for s in positives if rule.matches_candidate(s))
        false_positives = sum(1 for c in controls if rule.matches_candidate(c))
        concise = rule.token_cost <= 45
        if bool(positives) and positive_hits == len(positives) and false_positives == 0 and concise:
            reason = "verified"
        elif false_positives > 0:
            reason, overbroad_flag = "false_positive_on_clean_control", True
        else:
            reason = "directive_too_verbose" if not concise else "missed_replay_sample"

    passed = reason == "verified"
    rule.verification_runs += 1
    rule.verified = passed
    if passed:
        rule.verification_passed += 1
        rule.overbroad = False
    elif overbroad_flag:
        rule.overbroad = True

    return ReplayVerificationResult(
        rule_id=rule.rule_id,
        signature_id=rule.signature_id,
        passed=passed,
        positive_hits=positive_hits,
        positive_total=len(positives),
        false_positives=false_positives,
        reason=reason,
    )


def prune_zero_roi_rules(
    rules: Iterable[AvoidanceRule],
    *,
    rent_grace_period: int = 3,
    min_roi: float = 0.1,
    max_prompt_tokens: int | None = None,
) -> list[dict[str, Any]]:
    """Mark overbroad and zero-ROI rules as pruned and enforce an optional token budget."""
    rule_list = list(rules)
    pruned: list[dict[str, Any]] = []
    for rule in rule_list:
        if rule.status != "active":
            continue
        if rule.overbroad or (
            rule.times_injected >= rent_grace_period
            and (rule.prevented_errors == 0 or rule.mdl_roi_score() < min_roi)
        ):
            rule.status = "pruned"
            pruned.append(rule.to_dict())

    if max_prompt_tokens is not None and int(max_prompt_tokens) > 0:
        budget = int(max_prompt_tokens)
        ranked = sorted(
            (r for r in rule_list if r.status == "active"),
            key=lambda r: (
                r.verified,
                r.mdl_roi_score(),
                r.occurrences,
                -r.token_cost,
                r.last_seen_at,
            ),
            reverse=True,
        )
        used = 0
        for rule in ranked:
            if used + rule.token_cost <= budget:
                used += rule.token_cost
            elif rule.times_injected >= 1 and rule.prevented_errors == 0:
                rule.status = "pruned"
                pruned.append(rule.to_dict())

    return pruned
