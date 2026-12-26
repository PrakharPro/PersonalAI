from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import re
import threading
import time
from typing import Any

from core.synapses import recall_autopsy_hook

_ERROR_TYPE_RE = re.compile(
    r"\b(ModuleNotFoundError|FileNotFoundError|PermissionError|TimeoutError|"
    r"AssertionError|JSONDecodeError|AttributeError|ConnectionError|"
    r"OperationalError|CalledProcessError|ImportError|SyntaxError|"
    r"KeyError|TypeError|ValueError)\b"
)
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_LINE_NUM_RE = re.compile(r"\bline\s+\d+\b", re.I)
_TIMESTAMP_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")
_TEMP_PATH_RE = re.compile(
    r"""['"]?(?:[A-Za-z]:[\\/][^'"]*?[\\/]|/tmp/|/var/tmp/)?(?:tmp[A-Za-z0-9_.-]+\.py)['"]?""",
    re.I,
)
_WS_RE = re.compile(r"\s+")
_QUOTED_TOKEN_RE = re.compile(r"""['"]([A-Za-z0-9_./:-]{2,64})['"]""")
_KEY_DETAIL_RE = re.compile(
    r"(?:KeyError|AttributeError|ModuleNotFoundError|FileNotFoundError|ImportError|No module named)"
    r"[:\s]+['\"]?([A-Za-z0-9_./:-]{2,64})['\"]?",
    re.I,
)
_IDENT_TOKEN_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9_]{3,40}\b")
_STOP_WORDS = frozenset(
    {
        "error", "tool", "failed", "failure", "file", "line", "traceback",
        "most", "recent", "call", "last", "assert", "assertion", "false",
        "none", "true", "from", "with", "that", "this", "into", "module",
        "named", "missing", "exit",
    }
)


def _normalize_message(text: str) -> str:
    msg = str(text or "").strip()
    msg = _TIMESTAMP_RE.sub("<ts>", msg)
    msg = _UUID_RE.sub("<uuid>", msg)
    msg = _HEX_ADDR_RE.sub("<hex>", msg)
    msg = _TEMP_PATH_RE.sub("<tmp_file>", msg)
    msg = _LINE_NUM_RE.sub("line <n>", msg)
    return _WS_RE.sub(" ", msg).strip()[:220]


def _classify_error_type(text: str) -> str:
    matches = _ERROR_TYPE_RE.findall(str(text or ""))
    if not matches:
        return "ToolError"
    for match in matches:
        if match != "AssertionError":
            return match
    return matches[0]


def _extract_trigger_pattern(raw_text: str, normalized: str, error_type: str) -> str:
    detail = _KEY_DETAIL_RE.search(raw_text)
    if detail:
        token = detail.group(1).strip()
        if token and token not in ("<tmp_file>", "<hex>", "<uuid>"):
            return re.escape(token)
    for quoted in _QUOTED_TOKEN_RE.findall(raw_text):
        cleaned = quoted.strip()
        if cleaned and not cleaned.lower().startswith("tmp") and cleaned.lower() not in _STOP_WORDS:
            return re.escape(cleaned)
    tokens = [
        tok.lower()
        for tok in _IDENT_TOKEN_RE.findall(normalized)
        if tok.lower() not in _STOP_WORDS and tok.lower() != error_type.lower()
    ]
    return re.escape(tokens[0]) if tokens else re.escape(error_type.lower())


def _build_directive(tool_name: str, error_type: str, trigger_pattern: str, normalized: str) -> str:
    trig = trigger_pattern.replace("\\", "")
    hints = {
        "KeyError": f"Verify key '{trig}' exists (or use .get()) before invoking {tool_name}.",
        "FileNotFoundError": f"Confirm path '{trig}' exists on disk before calling {tool_name}.",
        "ModuleNotFoundError": f"Check that module '{trig}' is installed/importable before running {tool_name}.",
        "ImportError": f"Verify symbol/module '{trig}' is exported before running {tool_name}.",
        "TimeoutError": f"Bound input size or add early termination before retrying {tool_name}.",
        "PermissionError": f"Avoid restricted paths matching '{trig}' when calling {tool_name}.",
        "TypeError": f"Validate argument types around '{trig}' before invoking {tool_name}.",
        "ValueError": f"Validate value range/format for '{trig}' before invoking {tool_name}.",
        "SyntaxError": f"Check syntax around '{trig}' before submitting to {tool_name}.",
        "JSONDecodeError": f"Validate JSON structure before parsing output from {tool_name}.",
        "AttributeError": f"Guard attribute '{trig}' with hasattr/type check in {tool_name}.",
        "AssertionError": f"Resolve failed invariant '{trig}' before retrying {tool_name}.",
    }
    return hints.get(
        error_type,
        f"Avoid repeating {error_type} in {tool_name} triggered by '{trig}' ({normalized[:96]}).",
    )


@dataclass(frozen=True)
class FailureSignature:
    signature_id: str
    tool_name: str
    error_type: str
    normalized_message: str
    trigger_pattern: str
    raw_sample: str
    recall_trace: dict[str, Any] = field(default_factory=dict)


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
        return round((self.prevented_errors / self.times_injected) / (1.0 + 0.02 * self.token_cost), 4)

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
            "status": self.status,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
            "recall_trace": self.recall_trace,
        }


def format_avoidance_rules_block(rules: Sequence[AvoidanceRule | Mapping[str, Any]]) -> str:
    """Format active avoidance rules into a compact prompt block for test-time injection."""
    if not rules:
        return ""
    lines = ["[AVOIDANCE RULES — TEST-TIME INVARIANTS]"]
    for item in rules:
        data = item.to_dict() if isinstance(item, AvoidanceRule) else item
        lines.append(
            f"- ({data.get('rule_id')}) [{data.get('tool_name')}/{data.get('error_type')}] "
            f"{data.get('avoidance_directive')} | check: {data.get('check_assertion')}"
        )
    return "\n".join(lines)


class FailureAutopsyEngine:
    """Thread-safe failure autopsy engine with replay-checkable avoidance rules and MDL pruning."""

    def __init__(
        self,
        *,
        rent_grace_period: int = 3,
        min_roi: float = 0.1,
        max_active_rules: int = 8,
        recall_engine: Any = None,
    ) -> None:
        self.rent_grace_period = max(1, int(rent_grace_period))
        self.min_roi = max(0.0, float(min_roi))
        self.max_active_rules = max(1, int(max_active_rules))
        self._recall_engine = recall_engine
        self._lock = threading.RLock()
        self._rules: dict[str, AvoidanceRule] = {}

    def extract_failure_signature(
        self,
        error: Mapping[str, Any] | str,
        *,
        recall_engine: Any = None,
    ) -> FailureSignature:
        """Normalize a raw tool error into a FailureSignature linked with a temporal recall trace."""
        if isinstance(error, Mapping):
            tool_name = str(error.get("tool") or error.get("tool_name") or "unknown_tool").strip() or "unknown_tool"
            raw_msg = str(error.get("error") or error.get("message") or error.get("stderr") or error.get("output") or "").strip()
            if not raw_msg and isinstance(error.get("args"), Mapping):
                raw_msg = str(error["args"])
        else:
            tool_name = "unknown_tool"
            raw_msg = str(error or "").strip()

        error_type = _classify_error_type(raw_msg)
        normalized = _normalize_message(raw_msg) or error_type
        trigger_pattern = _extract_trigger_pattern(raw_msg, normalized, error_type)
        digest_src = f"{tool_name.lower()}|{error_type}|{normalized.lower()}"
        signature_id = hashlib.sha1(digest_src.encode("utf-8", errors="replace")).hexdigest()[:12]
        recall_trace = recall_autopsy_hook.attach_recall_to_autopsy(
            {
                "signature_id": signature_id,
                "tool_name": tool_name,
                "error_type": error_type,
                "trigger_pattern": trigger_pattern,
                "normalized_message": normalized,
            },
            recall_engine=recall_engine if recall_engine is not None else self._recall_engine,
        )
        return FailureSignature(
            signature_id=signature_id,
            tool_name=tool_name,
            error_type=error_type,
            normalized_message=normalized,
            trigger_pattern=trigger_pattern,
            raw_sample=raw_msg[:300],
            recall_trace=recall_trace,
        )

    def record_failure(self, error: Mapping[str, Any] | str) -> AvoidanceRule:
        sig = self.extract_failure_signature(error)
        rule_id = f"avoid_{sig.signature_id}"
        now = time.time()
        with self._lock:
            existing = self._rules.get(rule_id)
            if existing is not None:
                existing.occurrences += 1
                existing.last_seen_at = now
                if sig.recall_trace.get("matched_count", 0) > 0:
                    existing.recall_trace = sig.recall_trace
                if existing.status == "pruned":
                    existing.status = "active"
                    existing.times_injected = 0
                    existing.prevented_errors = 0
                return existing
            rule = AvoidanceRule(
                rule_id=rule_id,
                signature_id=sig.signature_id,
                tool_name=sig.tool_name,
                error_type=sig.error_type,
                trigger_pattern=sig.trigger_pattern,
                avoidance_directive=_build_directive(sig.tool_name, sig.error_type, sig.trigger_pattern, sig.normalized_message),
                check_assertion=f"not match({sig.trigger_pattern!r}) before invoking {sig.tool_name}",
                occurrences=1,
                created_at=now,
                last_seen_at=now,
                recall_trace=sig.recall_trace,
            )
            self._rules[rule_id] = rule
            return rule

    def record_outcome(self, rule_ids: Sequence[str], *, prevented_error: bool) -> None:
        if not prevented_error or not rule_ids:
            return
        with self._lock:
            for rid in rule_ids:
                rule = self._rules.get(str(rid))
                if rule is not None and rule.status == "active":
                    rule.prevented_errors += 1

    def prune_zero_roi_rules(self) -> list[dict[str, Any]]:
        pruned: list[dict[str, Any]] = []
        with self._lock:
            for rule in self._rules.values():
                if rule.status != "active":
                    continue
                if rule.times_injected >= self.rent_grace_period and (
                    rule.prevented_errors == 0 or rule.mdl_roi_score() < self.min_roi
                ):
                    rule.status = "pruned"
                    pruned.append(rule.to_dict())
        return pruned

    def test_candidate(self, candidate_text: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                rule.to_dict()
                for rule in self._rules.values()
                if rule.status == "active" and rule.matches_candidate(candidate_text)
            ]

    def analyze_and_score_rules(
        self,
        tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
        *,
        mark_injected: bool = False,
        prevented_rule_ids: Sequence[str] | None = None,
        max_rules: int | None = None,
    ) -> dict[str, Any]:
        new_signatures: list[str] = []
        with self._lock:
            before_ids = set(self._rules.keys())
            for err in tool_errors or ():
                rule = self.record_failure(err)
                if rule.rule_id not in before_ids:
                    new_signatures.append(rule.signature_id)
                    before_ids.add(rule.rule_id)
            if prevented_rule_ids:
                self.record_outcome(prevented_rule_ids, prevented_error=True)
            newly_pruned = self.prune_zero_roi_rules()
            active = sorted(
                (r for r in self._rules.values() if r.status == "active"),
                key=lambda r: (r.occurrences, r.mdl_roi_score(), r.last_seen_at),
                reverse=True,
            )
            cap = max(1, int(max_rules)) if max_rules is not None else self.max_active_rules
            selected = active[:cap]
            if mark_injected:
                for rule in selected:
                    rule.times_injected += 1
            active_dicts = [r.to_dict() for r in selected]
            pruned_count = sum(1 for r in self._rules.values() if r.status == "pruned")
            total_tracked = len(self._rules)
        return {
            "active_rules": active_dicts,
            "pruned_rules": newly_pruned,
            "new_signatures": new_signatures,
            "total_tracked": total_tracked,
            "active_count": len(active_dicts),
            "pruned_count": pruned_count,
            "prompt_block": format_avoidance_rules_block(active_dicts),
        }


_DEFAULT_ENGINE = FailureAutopsyEngine()


def extract_failure_signature(
    error: Mapping[str, Any] | str,
    *,
    recall_engine: Any = None,
) -> FailureSignature:
    """Normalize a raw tool error record or message into a deterministic FailureSignature."""
    return _DEFAULT_ENGINE.extract_failure_signature(error, recall_engine=recall_engine)


def analyze_and_score_rules(
    tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
    *,
    engine: FailureAutopsyEngine | None = None,
    mark_injected: bool = False,
    prevented_rule_ids: Sequence[str] | None = None,
    max_rules: int | None = None,
) -> dict[str, Any]:
    """Ingest tool errors, prune zero-ROI heuristics via MDL rent, and return scored avoidance rules."""
    target = engine if engine is not None else _DEFAULT_ENGINE
    return target.analyze_and_score_rules(
        tool_errors=tool_errors,
        mark_injected=mark_injected,
        prevented_rule_ids=prevented_rule_ids,
        max_rules=max_rules,
    )
