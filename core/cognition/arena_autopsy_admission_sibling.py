"""Autopsy avoidance rule admission gate for Nemesis Arena exams."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import re
from typing import Any

from core.cognition.failure_autopsy import AvoidanceRule, FailureAutopsyEngine, get_default_engine
from core.cognition.nemesis_arena import DEFAULT_MAX_ELAPSED_S, redact_nemesis_payload, redact_nemesis_text

_WS_RE = re.compile(r"\s+")
_EXAM_TEXT_FIELDS: tuple[str, ...] = (
    "exam_id", "title", "problem_statement", "sanitized_error", "error_type",
    "target_file", "source", "category", "probe_template", "code_snippet",
)


@dataclass(frozen=True)
class AutopsyAdmissionDecision:
    """Structured decision emitted before Nemesis Dual-Oracle exam admission."""

    admitted: bool
    blocked: bool
    verdict: str
    rule_id: str
    matched_rule_ids: tuple[str, ...]
    matched_rules: tuple[dict[str, Any], ...]
    reason: str
    candidate_fingerprint: str
    consulted_rule_count: int
    verified_rule_count: int
    prevented_credited: int
    synthesized_rule_ids: tuple[str, ...]
    redacted_excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted, "blocked": self.blocked, "verdict": self.verdict,
            "rule_id": self.rule_id, "matched_rule_ids": list(self.matched_rule_ids),
            "matched_rules": list(self.matched_rules), "reason": self.reason,
            "candidate_fingerprint": self.candidate_fingerprint,
            "consulted_rule_count": self.consulted_rule_count,
            "verified_rule_count": self.verified_rule_count,
            "prevented_credited": self.prevented_credited,
            "synthesized_rule_ids": list(self.synthesized_rule_ids),
            "redacted_excerpt": self.redacted_excerpt,
        }


def _extract_ast_tokens(code_snippet: str) -> list[str]:
    """Extract identifiers, attributes, defs, and short constants from Python code."""
    clean = str(code_snippet or "").strip()
    if not clean:
        return []
    try:
        tree = ast.parse(clean)
    except SyntaxError:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        item = val.strip()
        if item and item not in seen:
            seen.add(item)
            tokens.append(item)

    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            _add(node.id)
        elif isinstance(node, ast.Attribute):
            _add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _add(node.name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) <= 120:
            _add(node.value)
    return tokens


def collect_exam_candidate_text(
    *, exam: Mapping[str, Any] | None = None, exam_id: str = "", title: str = "",
    code_snippet: str = "", target: str = "",
) -> tuple[str, str]:
    """Build secret-redacted exam text and a deterministic 16-char SHA-256 fingerprint."""
    parts: list[str] = []
    code_sources: list[str] = []
    if isinstance(exam, Mapping):
        for field_name in _EXAM_TEXT_FIELDS:
            val = exam.get(field_name)
            if val is not None and str(val).strip():
                parts.append(redact_nemesis_text(str(val).strip()))
                if field_name in ("probe_template", "code_snippet"):
                    code_sources.append(str(val))
    for explicit in (exam_id, title, code_snippet, target):
        if str(explicit or "").strip():
            parts.append(redact_nemesis_text(str(explicit).strip()))
    if str(code_snippet or "").strip():
        code_sources.append(str(code_snippet))
    ast_tokens: list[str] = []
    seen_tokens: set[str] = set()
    for src in code_sources:
        for tok in _extract_ast_tokens(src):
            redacted_tok = redact_nemesis_text(tok)
            if redacted_tok and redacted_tok not in seen_tokens:
                seen_tokens.add(redacted_tok)
                ast_tokens.append(redacted_tok)
    if ast_tokens:
        parts.append(" ".join(ast_tokens))
    candidate_text = "\n".join(parts).strip()
    norm = _WS_RE.sub(" ", candidate_text).strip().lower()
    return candidate_text, hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


def _match_rule_dict(rule: Mapping[str, Any], candidate_text: str) -> bool:
    """Return True if an active, non-overbroad avoidance rule matches candidate_text."""
    if not candidate_text or str(rule.get("status") or "active") != "active" or bool(rule.get("overbroad")):
        return False
    pattern = str(rule.get("trigger_pattern") or "").strip()
    if pattern:
        try:
            if re.search(pattern, candidate_text, re.I):
                return True
        except re.error:
            if pattern.lower() in candidate_text.lower():
                return True
    err_type = str(rule.get("error_type") or "").strip()
    return bool(err_type and err_type != "ToolError" and err_type.lower() in candidate_text.lower())


def _rule_rank_key(rule: Mapping[str, Any]) -> tuple[bool, int, float, str]:
    return (
        bool(rule.get("verified")),
        int(rule.get("occurrences", 1) or 1),
        float(rule.get("mdl_roi_score", 0.0) or 0.0),
        str(rule.get("rule_id") or ""),
    )


def apply_autopsy_admission_rules(
    *,
    exam: Mapping[str, Any] | None = None,
    exam_id: str = "",
    title: str = "",
    code_snippet: str = "",
    target: str = "",
    autopsy_engine: FailureAutopsyEngine | None = None,
    autopsy_bridge: Any = None,
    extra_rules: Sequence[AvoidanceRule | Mapping[str, Any]] | None = None,
    tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
    user_corrections: Sequence[str] | None = None,
    verified_only: bool = False,
    credit_prevented: bool = True,
) -> dict[str, Any]:
    """Consult FailureAutopsyEngine avoidance rules before Nemesis exam admission."""
    engines: list[FailureAutopsyEngine] = []
    seen_engine_ids: set[int] = set()

    def _add_engine(eng: Any) -> None:
        if eng is not None and id(eng) not in seen_engine_ids and hasattr(eng, "_rules"):
            seen_engine_ids.add(id(eng))
            engines.append(eng)

    _add_engine(autopsy_engine)
    if autopsy_bridge is not None:
        _add_engine(getattr(autopsy_bridge, "_engine", None))

    synthesized_ids: list[str] = []
    if tool_errors or user_corrections:
        target_engine = engines[0] if engines else FailureAutopsyEngine()
        _add_engine(target_engine)
        res = target_engine.record_and_prune(
            tool_errors=tool_errors, user_corrections=user_corrections, verify_min_occurrences=1
        )
        for item in res.get("active_rules") or ():
            rid = str(item.get("rule_id") or "").strip()
            if rid and rid not in synthesized_ids:
                synthesized_ids.append(rid)
    if not engines and extra_rules is None:
        _add_engine(get_default_engine())

    candidate_text, candidate_fp = collect_exam_candidate_text(
        exam=exam, exam_id=exam_id, title=title, code_snippet=code_snippet, target=target
    )
    consulted_rule_count = 0
    verified_rule_count = 0
    matched_by_id: dict[str, dict[str, Any]] = {}
    engine_match_map: dict[int, tuple[FailureAutopsyEngine, list[str]]] = {}

    bridge_fp_ids: set[str] = set()
    if autopsy_bridge is not None:
        raw_fps = getattr(autopsy_bridge, "_target_fingerprints", None)
        if isinstance(raw_fps, Mapping):
            fp_hits = raw_fps.get(candidate_fp)
            if isinstance(fp_hits, (set, list, tuple)):
                bridge_fp_ids = {str(x) for x in fp_hits if str(x).strip()}

    for eng in engines:
        with (getattr(eng, "_lock", None) or nullcontext()):
            rule_objs = list(eng._rules.values())
        owned_hits: list[str] = []
        for rule_obj in rule_objs:
            if rule_obj.status != "active" or getattr(rule_obj, "overbroad", False):
                continue
            consulted_rule_count += 1
            if rule_obj.verified:
                verified_rule_count += 1
            if verified_only and not rule_obj.verified:
                continue
            rule_dict = rule_obj.to_dict()
            if _match_rule_dict(rule_dict, candidate_text) or rule_obj.rule_id in bridge_fp_ids:
                matched_by_id.setdefault(rule_obj.rule_id, rule_dict)
                owned_hits.append(rule_obj.rule_id)
        if owned_hits:
            engine_match_map[id(eng)] = (eng, owned_hits)

    for raw in extra_rules or ():
        rule_dict = raw.to_dict() if isinstance(raw, AvoidanceRule) else dict(raw)
        if str(rule_dict.get("status") or "active") != "active" or bool(rule_dict.get("overbroad")):
            continue
        consulted_rule_count += 1
        if bool(rule_dict.get("verified")):
            verified_rule_count += 1
        if verified_only and not bool(rule_dict.get("verified")):
            continue
        if _match_rule_dict(rule_dict, candidate_text):
            rid = str(rule_dict.get("rule_id") or "").strip()
            if rid:
                matched_by_id.setdefault(rid, rule_dict)

    blocked = bool(matched_by_id)
    primary_rule_id = ""
    matched_ids: tuple[str, ...] = ()
    redacted_matches: tuple[dict[str, Any], ...] = ()
    prevented_credited = 0
    reason = "no_matching_autopsy_rules"

    if blocked:
        ranked = sorted(matched_by_id.values(), key=_rule_rank_key, reverse=True)
        primary_rule_id = str(ranked[0]["rule_id"])
        matched_ids = tuple(str(r["rule_id"]) for r in ranked)
        if credit_prevented and engine_match_map:
            for eng, owned_ids in engine_match_map.values():
                with (getattr(eng, "_lock", None) or nullcontext()):
                    for rid in owned_ids:
                        rule_obj = eng._rules.get(rid)
                        if rule_obj is not None:
                            rule_obj.times_injected += 1
                prevented_credited += eng.record_outcome(owned_ids, prevented_error=True)
            if autopsy_bridge is not None and hasattr(autopsy_bridge, "_persist"):
                autopsy_bridge._persist()
        redacted_matches = tuple(redact_nemesis_payload(dict(r)) for r in ranked)
        reason = f"Blocked repeat failure pattern by autopsy rule {primary_rule_id} ({len(matched_ids)} matched)"

    return AutopsyAdmissionDecision(
        admitted=not blocked, blocked=blocked, verdict="BLOCKED" if blocked else "ALLOWED",
        rule_id=primary_rule_id, matched_rule_ids=matched_ids, matched_rules=redacted_matches,
        reason=reason, candidate_fingerprint=candidate_fp, consulted_rule_count=consulted_rule_count,
        verified_rule_count=verified_rule_count, prevented_credited=prevented_credited,
        synthesized_rule_ids=tuple(synthesized_ids), redacted_excerpt=candidate_text[:240],
    ).to_dict()


def build_blocked_dual_oracle_gate(
    decision: Mapping[str, Any], *, exam_id: str = "", oracle_passed: bool = False,
    baseline_passed: bool = False, elapsed_s: float = 0.0,
    max_elapsed_s: float = DEFAULT_MAX_ELAPSED_S, has_external_io: bool = False,
) -> dict[str, Any]:
    """Build a Dual-Oracle-compatible rejected gate payload from a blocked decision."""
    rule_id = str(decision.get("rule_id") or "").strip()
    matched_ids = [str(r) for r in (decision.get("matched_rule_ids") or ()) if str(r).strip()]
    return {
        "admitted": False, "verdict": "BLOCKED", "rule_id": rule_id, "matched_rule_ids": matched_ids,
        "reasons": ["autopsy_avoidance_rule_blocked", f"rule:{rule_id}"] if rule_id else ["autopsy_avoidance_rule_blocked"],
        "reason": str(decision.get("reason") or f"Blocked repeat failure pattern by autopsy rule {rule_id}"),
        "autopsy_blocked": True, "oracle_passed": bool(oracle_passed), "baseline_passed": bool(baseline_passed),
        "elapsed_s": float(elapsed_s), "max_elapsed_s": float(max_elapsed_s),
        "has_external_io": bool(has_external_io), "external_io_modules": [],
        "quality_score": 0.0, "exam_id": str(exam_id or "").strip(),
    }
