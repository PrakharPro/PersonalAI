from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import math
import re
import threading
import time
from typing import Any

from core.cognition import mdl_metabolic_judge, replay_arena_evaluator
from core.cognition.godel_lineage_archive import GodelLineageArchive, classify_loc_bin
from core.memory_eviction_hook import MemoryEvictionHook
from core.synapses import failure_autopsy_ledger_synapse, recall_autopsy_hook

_OVERBROAD_PATTERNS = frozenset({"", ".", ".*", ".+", "^.*$", r"\s*", r"\w+"})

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
        return round((self.prevented_errors / self.times_injected) / (1.0 + 0.02 * self.token_cost), 4)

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
        max_prompt_tokens: int = 160,
        verify_min_occurrences: int = 2,
        recall_engine: Any = None,
        memory_eviction_hook: MemoryEvictionHook | None = None,
        memory_store: Any = None,
        belief_graph: Any = None,
        belief_db_path: Any = None,
        workspace_root: Any = None,
    ) -> None:
        self.rent_grace_period = max(1, int(rent_grace_period))
        self.min_roi = max(0.0, float(min_roi))
        self.max_active_rules = max(1, int(max_active_rules))
        self.max_prompt_tokens = max(16, int(max_prompt_tokens))
        self.verify_min_occurrences = max(1, int(verify_min_occurrences))
        self._recall_engine = recall_engine
        self._belief_graph = belief_graph
        self._belief_db_path = belief_db_path
        self._workspace_root = workspace_root
        self._memory_eviction_hook = (
            memory_eviction_hook
            if memory_eviction_hook is not None
            else MemoryEvictionHook(memory_store=memory_store, autopsy_engine=self)
        )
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
        sample = sig.raw_sample or sig.normalized_message
        now = time.time()
        with self._lock:
            existing = self._rules.get(rule_id)
            if existing is not None:
                existing.occurrences += 1
                existing.last_seen_at = now
                if sample and sample not in existing.raw_samples and len(existing.raw_samples) < 4:
                    existing.raw_samples.append(sample)
                if sig.recall_trace.get("matched_count", 0) > 0:
                    existing.recall_trace = sig.recall_trace
                if existing.status == "pruned":
                    existing.status = "active"
                    existing.times_injected = 0
                    existing.prevented_errors = 0
                    existing.overbroad = False
                    existing.verified = False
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
                raw_samples=[sample] if sample else [],
            )
            self._rules[rule_id] = rule
            return rule

    def record_avoidance_rule(
        self,
        error: Mapping[str, Any] | str,
        *,
        tool_name: str | None = None,
        replay_outcome: str | bool | None = None,
        verify: bool = False,
        source_kind: str | None = None,
        eviction_hook: MemoryEvictionHook | None = None,
        clean_controls: Sequence[str] | None = None,
        redact_secrets: bool = False,
    ) -> AvoidanceRule:
        """Record an avoidance rule and prune zero-ROI memories on negative replay outcomes."""
        if isinstance(error, Mapping):
            payload: Mapping[str, Any] | str = dict(error)
            if tool_name and not (payload.get("tool") or payload.get("tool_name")):
                payload = {**payload, "tool": tool_name}
        elif tool_name:
            payload = {"tool": tool_name, "error": str(error or "")}
        else:
            payload = error

        if redact_secrets or str(source_kind or "").strip().lower() == "immune_quarantine":
            from core.security.arena_secret_redactor import redact_text

            if isinstance(payload, Mapping):
                payload = {
                    k: redact_text(v) if isinstance(v, str) else v
                    for k, v in payload.items()
                }
            elif isinstance(payload, str):
                payload = redact_text(payload)

        rule = self.record_failure(payload)
        with self._lock:
            if source_kind:
                rule.source_kind = str(source_kind)
        if verify:
            self.verify_rule_replay(rule, clean_controls=clean_controls)

        outcome_norm = str(replay_outcome or "").strip().lower() if not isinstance(replay_outcome, bool) else ""
        is_negative_replay = (
            replay_outcome is False
            or outcome_norm in ("negative", "failed", "fail", "miss", "regression")
            or (verify and not rule.verified)
        )
        if is_negative_replay:
            hook = eviction_hook if eviction_hook is not None else self._memory_eviction_hook
            if hook is not None:
                eviction_res = hook.prune_zero_roi_islands(
                    trigger_pattern=rule.trigger_pattern,
                    error_type=rule.error_type,
                    tool_name=rule.tool_name,
                    negative_replay=True,
                )
                with self._lock:
                    trace = dict(rule.recall_trace) if isinstance(rule.recall_trace, Mapping) else {}
                    trace["memory_eviction"] = eviction_res
                    rule.recall_trace = trace
        return rule

    def record_user_correction(
        self,
        correction_text: str,
        *,
        tool_name: str = "user_correction",
        context_hint: str = "",
    ) -> AvoidanceRule:
        clean = _WS_RE.sub(" ", str(correction_text or "")).strip()
        hint = _WS_RE.sub(" ", str(context_hint or "")).strip()
        err_body = clean if _ERROR_TYPE_RE.search(clean) else f"UserCorrection: {clean}"
        if hint:
            err_body = f"{err_body} ({hint[:80]})"
        rule = self.record_failure({"tool": tool_name, "error": err_body})
        with self._lock:
            rule.source_kind = "user_correction"
            if rule.avoidance_directive.startswith("Avoid repeating ") and clean:
                rule.avoidance_directive = f"Apply user correction for {tool_name}: {clean[:120]}"
                rule.token_cost = max(1, len(rule.avoidance_directive.split()))
        return rule

    def verify_rule_replay(
        self,
        rule: AvoidanceRule,
        *,
        replay_samples: Sequence[str] | None = None,
        clean_controls: Sequence[str] | None = None,
    ) -> ReplayVerificationResult:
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
        if pattern in _OVERBROAD_PATTERNS:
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
        with self._lock:
            rule.verification_runs += 1
            rule.verified = passed
            if passed:
                rule.verification_passed += 1
                rule.overbroad = False
            elif overbroad_flag:
                rule.overbroad = True
        return ReplayVerificationResult(
            rule_id=rule.rule_id, signature_id=rule.signature_id, passed=passed,
            positive_hits=positive_hits, positive_total=len(positives),
            false_positives=false_positives, reason=reason,
        )

    def record_outcome(self, rule_ids: Sequence[str], *, prevented_error: bool) -> int:
        if not prevented_error or not rule_ids:
            return 0
        credited: set[str] = set()
        with self._lock:
            for item in rule_ids:
                key = str(item or "").strip()
                if not key:
                    continue
                direct = self._rules.get(key)
                if direct is not None:
                    if direct.status == "active" and direct.rule_id not in credited:
                        direct.prevented_errors += 1
                        credited.add(direct.rule_id)
                else:
                    key_low = key.lower()
                    for rule in self._rules.values():
                        if (
                            rule.status == "active"
                            and rule.rule_id not in credited
                            and rule.tool_name.lower() == key_low
                            and (rule.verified or rule.times_injected > 0)
                        ):
                            rule.prevented_errors += 1
                            credited.add(rule.rule_id)
        return len(credited)

    def check_tool_invocation(
        self, tool_name: str, args: Mapping[str, Any] | str = ""
    ) -> list[dict[str, Any]]:
        t_low = str(tool_name or "").strip().lower()
        payload = str(args if isinstance(args, str) else dict(args) if isinstance(args, Mapping) else args)
        if not payload:
            return []
        with self._lock:
            return [
                r.to_dict()
                for r in self._rules.values()
                if r.status == "active"
                and r.verified
                and (r.tool_name.lower() == t_low or r.tool_name in ("*", "user_correction"))
                and r.matches_candidate(payload)
            ]

    def prune_zero_roi_rules(self, *, max_prompt_tokens: int | None = None) -> list[dict[str, Any]]:
        pruned: list[dict[str, Any]] = []
        with self._lock:
            for rule in self._rules.values():
                if rule.status != "active":
                    continue
                if rule.overbroad or (
                    rule.times_injected >= self.rent_grace_period
                    and (rule.prevented_errors == 0 or rule.mdl_roi_score() < self.min_roi)
                ):
                    rule.status = "pruned"
                    pruned.append(rule.to_dict())
            if max_prompt_tokens is not None and int(max_prompt_tokens) > 0:
                budget = int(max_prompt_tokens)
                ranked = sorted(
                    (r for r in self._rules.values() if r.status == "active"),
                    key=lambda r: (r.verified, r.mdl_roi_score(), r.occurrences, -r.token_cost, r.last_seen_at),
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

    def _select_active_rules(
        self,
        *,
        verified_only: bool = False,
        max_rules: int | None = None,
        max_prompt_tokens: int | None = None,
    ) -> list[AvoidanceRule]:
        cap = max(1, int(max_rules)) if max_rules is not None else self.max_active_rules
        budget = max(1, int(max_prompt_tokens)) if max_prompt_tokens is not None else self.max_prompt_tokens
        candidates = sorted(
            (
                r
                for r in self._rules.values()
                if r.status == "active" and (not verified_only or r.verified)
            ),
            key=lambda r: (r.verified, r.mdl_roi_score(), r.occurrences, -r.token_cost, r.last_seen_at),
            reverse=True,
        )
        selected: list[AvoidanceRule] = []
        used = 0
        for rule in candidates:
            if len(selected) >= cap:
                break
            if used + rule.token_cost > budget:
                continue
            selected.append(rule)
            used += rule.token_cost
        return selected

    def get_verified_prompt_block(
        self,
        *,
        mark_injected: bool = True,
        max_rules: int | None = None,
        max_prompt_tokens: int | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        with self._lock:
            self.prune_zero_roi_rules(max_prompt_tokens=max_prompt_tokens)
            selected = self._select_active_rules(
                verified_only=True,
                max_rules=max_rules,
                max_prompt_tokens=max_prompt_tokens,
            )
            if not selected:
                return "", []
            if mark_injected:
                for rule in selected:
                    rule.times_injected += 1
            dicts = [r.to_dict() for r in selected]
            return format_avoidance_rules_block(dicts), dicts

    def record_and_prune(
        self,
        tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
        *,
        error: BaseException | Mapping[str, Any] | str | None = None,
        tool_name: str | None = None,
        user_corrections: Sequence[str] | None = None,
        prevented_rule_ids: Sequence[str] | None = None,
        mark_injected: bool = False,
        verify_min_occurrences: int | None = None,
        max_rules: int | None = None,
        max_prompt_tokens: int | None = None,
        clean_controls: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        errors_in: list[Mapping[str, Any] | str] = list(tool_errors or ())
        if error is not None:
            if isinstance(error, BaseException):
                errors_in.append({"tool": tool_name or "tool", "error": f"{type(error).__name__}: {error}"})
            elif isinstance(error, Mapping):
                entry = dict(error)
                if tool_name and not (entry.get("tool") or entry.get("tool_name")):
                    entry["tool"] = tool_name
                errors_in.append(entry)
            else:
                errors_in.append({"tool": tool_name or "tool", "error": str(error)})

        min_occ = max(1, int(verify_min_occurrences)) if verify_min_occurrences is not None else self.verify_min_occurrences
        eff_budget = max(1, int(max_prompt_tokens)) if max_prompt_tokens is not None else self.max_prompt_tokens
        new_signatures: list[str] = []
        touched_rule_ids: list[str] = []
        verification_results: list[dict[str, Any]] = []

        with self._lock:
            before_ids = set(self._rules.keys())
            for err in errors_in:
                rule = self.record_avoidance_rule(err)
                if rule.rule_id not in before_ids:
                    new_signatures.append(rule.signature_id)
                    before_ids.add(rule.rule_id)
                if rule.rule_id not in touched_rule_ids:
                    touched_rule_ids.append(rule.rule_id)
            for corr in user_corrections or ():
                if not str(corr or "").strip():
                    continue
                rule = self.record_user_correction(str(corr), tool_name=tool_name or "user_correction")
                if rule.rule_id not in before_ids:
                    new_signatures.append(rule.signature_id)
                    before_ids.add(rule.rule_id)
                if rule.rule_id not in touched_rule_ids:
                    touched_rule_ids.append(rule.rule_id)

            for rid in touched_rule_ids:
                rule = self._rules.get(rid)
                if rule is not None and rule.status == "active" and (
                    rule.occurrences >= min_occ or rule.source_kind == "user_correction"
                ):
                    vr = self.verify_rule_replay(rule, clean_controls=clean_controls)
                    verification_results.append(vr.to_dict())

            credited_count = (
                self.record_outcome(prevented_rule_ids, prevented_error=True)
                if prevented_rule_ids
                else 0
            )
            newly_pruned = self.prune_zero_roi_rules(max_prompt_tokens=eff_budget)
            selected = self._select_active_rules(max_rules=max_rules, max_prompt_tokens=eff_budget)
            if mark_injected:
                for rule in selected:
                    rule.times_injected += 1
            active_dicts = [r.to_dict() for r in selected]
            verified_dicts = [r for r in active_dicts if r.get("verified")]
            pruned_count = sum(1 for r in self._rules.values() if r.status == "pruned")
            total_tracked = len(self._rules)
            prompt_tokens_used = sum(int(r.get("token_cost") or 0) for r in active_dicts)
            tokens_pruned = sum(int(r.get("token_cost") or 0) for r in newly_pruned)

        mdl_judgment = mdl_metabolic_judge.judge_autopsy_rule_batch(
            active_rules=active_dicts,
            pruned_rules=newly_pruned,
            prevented_credited=credited_count,
            tokens_pruned=tokens_pruned,
            prompt_tokens_used=prompt_tokens_used,
        )

        return {
            "active_rules": active_dicts,
            "verified_rules": verified_dicts,
            "pruned_rules": newly_pruned,
            "verification_results": verification_results,
            "new_signatures": new_signatures,
            "total_tracked": total_tracked,
            "active_count": len(active_dicts),
            "verified_count": len(verified_dicts),
            "pruned_count": pruned_count,
            "prevented_credited": credited_count,
            "prompt_tokens_used": prompt_tokens_used,
            "tokens_pruned": tokens_pruned,
            "prompt_block": format_avoidance_rules_block(active_dicts),
            "mdl_judgment": mdl_judgment,
        }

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

    def post_mortem(
        self, tool_errors: Sequence[Mapping[str, Any] | str] | None = None, *,
        error: BaseException | Mapping[str, Any] | str | None = None, tool_name: str | None = None,
        user_corrections: Sequence[str] | None = None, prevented_rule_ids: Sequence[str] | None = None,
        replay_cases: Sequence[Any] | None = None, tool_traces: Sequence[Any] | None = None,
        case_scores: Sequence[Any] | None = None, clean_controls: Sequence[str] | None = None,
        prompt_text: str = "", mark_injected: bool = False, verify_min_occurrences: int | None = None,
        max_rules: int | None = None, max_prompt_tokens: int | None = None,
        belief_graph: Any = None, belief_db_path: Any = None,
        workspace_root: Any = None, ledger_topic: str = "",
        lineage_archive: GodelLineageArchive | None = None,
        parent_variant_id: str | None = None,
    ) -> dict[str, Any]:
        """Synthesize rules from autopsy inputs, then run replay-arena MDL evaluation and pruning."""
        errors_in: list[Mapping[str, Any] | str] = list(tool_errors or ())
        if error is not None:
            raw_err = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else error
            entry = dict(raw_err) if isinstance(raw_err, Mapping) else {"tool": tool_name or "tool", "error": str(raw_err)}
            if tool_name and not (entry.get("tool") or entry.get("tool_name")):
                entry["tool"] = tool_name
            errors_in.append(entry)
        min_occ = max(1, int(verify_min_occurrences)) if verify_min_occurrences is not None else self.verify_min_occurrences
        cap = max(1, int(max_rules)) if max_rules is not None else self.max_active_rules
        eff_budget = max(1, int(max_prompt_tokens)) if max_prompt_tokens is not None else self.max_prompt_tokens
        with self._lock:
            for err in errors_in:
                self.record_failure(err)
            for corr in user_corrections or ():
                if str(corr or "").strip():
                    self.record_user_correction(str(corr), tool_name=tool_name or "user_correction")
            credited_count = self.record_outcome(prevented_rule_ids, prevented_error=True) if prevented_rule_ids else 0
            report = replay_arena_evaluator.evaluate_and_prune(
                [r for r in self._rules.values() if r.status == "active"],
                replay_cases=replay_cases, tool_traces=tool_traces, case_scores=case_scores,
                prompt_text=prompt_text, clean_controls=clean_controls, min_occurrences=min_occ,
                rent_grace_period=self.rent_grace_period, min_roi=self.min_roi,
                max_active_rules=cap, max_prompt_tokens=eff_budget, sync_rules=True,
            )
            now = time.time()
            for ev in report.kept_rules:
                rule = self._rules.setdefault(ev.rule_id, AvoidanceRule(
                    rule_id=ev.rule_id, signature_id=ev.signature_id, tool_name=ev.tool_name,
                    error_type=ev.error_type, trigger_pattern=ev.trigger_pattern, avoidance_directive=ev.avoidance_directive,
                    check_assertion=f"not match({ev.trigger_pattern!r}) before invoking {ev.tool_name}",
                    occurrences=ev.occurrences, token_cost=ev.token_cost, created_at=now, last_seen_at=now,
                    verified=ev.verified, verification_runs=1, verification_passed=1 if ev.verified else 0, source_kind=ev.source_kind,
                ))
                if mark_injected:
                    rule.times_injected += 1
            active_dicts = [self._rules[ev.rule_id].to_dict() for ev in report.kept_rules if ev.rule_id in self._rules]
            verified_dicts = [d for d in active_dicts if d.get("verified")]
            pruned_count = sum(1 for r in self._rules.values() if r.status == "pruned")
        pruned_dicts = [ev.to_dict() for ev in report.pruned_rules]
        ledger_evidence = failure_autopsy_ledger_synapse.record_autopsy_evidence(
            active_rules=active_dicts,
            pruned_rules=pruned_dicts,
            tool_errors=errors_in,
            tool_traces=tool_traces or (),
            prompt_text=prompt_text,
            topic=ledger_topic,
            belief_graph=belief_graph if belief_graph is not None else self._belief_graph,
            db_path=belief_db_path if belief_db_path is not None else self._belief_db_path,
            workspace_root=workspace_root if workspace_root is not None else self._workspace_root,
        )
        mdl_judgment = mdl_metabolic_judge.judge_autopsy_rule_batch(
            active_rules=active_dicts,
            pruned_rules=pruned_dicts,
            prevented_credited=credited_count,
            tokens_pruned=report.tokens_pruned,
            prompt_tokens_used=report.prompt_tokens_used,
        )
        lineage_variant_id: str | None = None
        if lineage_archive is not None:
            total_rules = max(1, len(active_dicts) + len(pruned_dicts))
            autopsy_score = round((len(verified_dicts) + 0.5 * len(active_dicts)) / (1.5 * total_rules), 4)
            lineage_variant_id = lineage_archive.record_variant(
                domain=ledger_topic or "debugging",
                gear="autopsy",
                loc_bin=classify_loc_bin(report.prompt_tokens_used),
                score=autopsy_score,
                parent_id=parent_variant_id,
                summary=f"autopsy active={len(active_dicts)} verified={len(verified_dicts)} pruned={len(pruned_dicts)}",
                source="failure_autopsy",
                metadata={"active_count": len(active_dicts), "verified_count": len(verified_dicts), "pruned_count": len(pruned_dicts)},
            )
        return {
            "active_rules": active_dicts, "verified_rules": verified_dicts,
            "pruned_rules": pruned_dicts, "evaluation": report.to_dict(),
            "active_count": len(active_dicts), "verified_count": len(verified_dicts),
            "pruned_count": pruned_count, "prevented_credited": credited_count,
            "prompt_tokens_used": report.prompt_tokens_used, "tokens_pruned": report.tokens_pruned,
            "prompt_block": format_avoidance_rules_block(active_dicts),
            "ledger_evidence": ledger_evidence,
            "ast_call_edges": list(ledger_evidence.get("ast_edges") or ()),
            "mdl_judgment": mdl_judgment,
            "lineage_variant_id": lineage_variant_id,
        }


_DEFAULT_ENGINE = FailureAutopsyEngine()


def get_default_engine() -> FailureAutopsyEngine:
    """Return the process-wide default FailureAutopsyEngine instance."""
    return _DEFAULT_ENGINE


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


def record_and_prune(
    tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
    *,
    error: BaseException | Mapping[str, Any] | str | None = None,
    tool_name: str | None = None,
    user_corrections: Sequence[str] | None = None,
    prevented_rule_ids: Sequence[str] | None = None,
    mark_injected: bool = False,
    verify_min_occurrences: int | None = None,
    max_rules: int | None = None,
    max_prompt_tokens: int | None = None,
    clean_controls: Sequence[str] | None = None,
    engine: FailureAutopsyEngine | None = None,
) -> dict[str, Any]:
    """Record tool errors/corrections, replay-verify repeated rules, and prune zero-ROI bloat via MDL."""
    target = engine if engine is not None else _DEFAULT_ENGINE
    return target.record_and_prune(
        tool_errors=tool_errors,
        error=error,
        tool_name=tool_name,
        user_corrections=user_corrections,
        prevented_rule_ids=prevented_rule_ids,
        mark_injected=mark_injected,
        verify_min_occurrences=verify_min_occurrences,
        max_rules=max_rules,
        max_prompt_tokens=max_prompt_tokens,
        clean_controls=clean_controls,
    )
