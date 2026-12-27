"""Replay Arena Evaluator with MDL heuristic pruning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
import hashlib
import math
import re
from typing import Any

from core.cognition.replay_arena import CaseScore, ReplayCase, ReplayScoreReport, ToolTrace, _approx_tokens, score_candidate

_OVERBROAD_PATTERNS = frozenset({"", ".", ".*", ".+", "^.*$", r"\s*", r"\w+"})
_ERROR_TYPE_RE = re.compile(
    r"\b(ModuleNotFoundError|FileNotFoundError|PermissionError|TimeoutError|"
    r"AssertionError|JSONDecodeError|AttributeError|ConnectionError|"
    r"OperationalError|CalledProcessError|ImportError|SyntaxError|"
    r"KeyError|TypeError|ValueError)\b"
)
_QUOTED_RE = re.compile(r"""['"]([A-Za-z0-9_./:-]{2,64})['"]""")
_DETAIL_RE = re.compile(
    r"(?:KeyError|AttributeError|ModuleNotFoundError|FileNotFoundError|ImportError|No module named)"
    r"[:\s]+['\"]?([A-Za-z0-9_./:-]{2,64})['\"]?",
    re.I,
)
_FILE_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_.-]+\.(?:py|json|yaml|yml|toml|cfg|txt|md|js|ts|tsx)\b")
_IDENT_RE = re.compile(r"\b[a-zA-Z_][a-zA-Z0-9_]{3,40}\b")
_WS_RE = re.compile(r"\s+")
_STOP_WORDS = frozenset({
    "error", "tool", "failed", "failure", "file", "line", "traceback", "most",
    "recent", "call", "last", "assert", "assertion", "false", "none", "true",
    "from", "with", "that", "this", "into", "module", "named", "missing",
    "exit", "passed", "denied", "skipped",
})
_HINTS = {
    "KeyError": "Verify key '{t}' exists before invoking {tool}.",
    "FileNotFoundError": "Confirm path '{t}' exists before calling {tool}.",
    "ModuleNotFoundError": "Check module '{t}' is installed before running {tool}.",
    "ImportError": "Verify symbol '{t}' is exported before running {tool}.",
    "TimeoutError": "Bound input size before retrying {tool}.",
    "PermissionError": "Avoid restricted path '{t}' when calling {tool}.",
    "TypeError": "Validate argument types around '{t}' for {tool}.",
    "ValueError": "Validate value format for '{t}' in {tool}.",
    "SyntaxError": "Check syntax around '{t}' before submitting to {tool}.",
    "JSONDecodeError": "Validate JSON structure before parsing output from {tool}.",
    "AttributeError": "Guard attribute '{t}' with hasattr before using {tool}.",
    "AssertionError": "Resolve failed assertion '{t}' before retrying {tool}.",
}


@dataclass(frozen=True)
class RuleEvaluation:
    rule_id: str; signature_id: str; tool_name: str; error_type: str
    trigger_pattern: str; avoidance_directive: str; occurrences: int
    times_injected: int; prevented_errors: int; verified: bool
    replay_hits: int; replay_total: int; false_positives: int
    token_cost: int; description_bits: float; mdl_roi: float
    mdl_net_gain: float; status: str; prune_reason: str = ""
    source_kind: str = "tool_error"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ArenaEvaluationReport:
    evaluated_count: int; verified_rules: tuple[RuleEvaluation, ...]
    kept_rules: tuple[RuleEvaluation, ...]; pruned_rules: tuple[RuleEvaluation, ...]
    extracted_error_traces: int; repeated_error_groups: int
    prompt_tokens_used: int; tokens_pruned: int
    replay_case_scores: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_count": self.evaluated_count,
            "verified_rules": [r.to_dict() for r in self.verified_rules],
            "kept_rules": [r.to_dict() for r in self.kept_rules],
            "pruned_rules": [r.to_dict() for r in self.pruned_rules],
            "extracted_error_traces": self.extracted_error_traces,
            "repeated_error_groups": self.repeated_error_groups,
            "prompt_tokens_used": self.prompt_tokens_used,
            "tokens_pruned": self.tokens_pruned,
            "replay_case_scores": list(self.replay_case_scores),
        }


def _norm_msg(text: str) -> str:
    return _WS_RE.sub(" ", str(text or "").strip())[:220]


def _classify_error(text: str) -> str:
    matches = _ERROR_TYPE_RE.findall(str(text or ""))
    if not matches:
        return "ToolError"
    return next((m for m in matches if m != "AssertionError"), matches[0])


def _extract_trigger(raw: str, error_type: str, tool_name: str = "") -> str:
    skip = set(_STOP_WORDS) | {error_type.lower()}
    if tool_name:
        skip.add(tool_name.strip().lower())
    detail = _DETAIL_RE.search(raw)
    if detail and (tok := detail.group(1).strip()) and tok.lower() not in skip:
        return re.escape(tok)
    for quoted in _QUOTED_RE.findall(raw):
        if (cleaned := quoted.strip()) and cleaned.lower() not in skip:
            return re.escape(cleaned)
    for ftok in _FILE_TOKEN_RE.findall(raw):
        if ftok.lower() not in skip:
            return re.escape(ftok)
    idents = [t.lower() for t in _IDENT_RE.findall(raw) if t.lower() not in skip]
    return re.escape(idents[0]) if idents else re.escape(error_type.lower())


def _build_directive(tool_name: str, error_type: str, trigger_pattern: str, summary: str) -> str:
    trig = trigger_pattern.replace("\\", "")
    tmpl = _HINTS.get(error_type)
    if tmpl:
        return tmpl.format(t=trig, tool=tool_name)
    return f"Avoid {error_type} in {tool_name} triggered by '{trig}' ({summary[:72]})."


def _match_rule(pattern: str, error_type: str, text: str) -> bool:
    candidate = str(text or "")
    if not candidate:
        return False
    try:
        if re.search(pattern, candidate, re.I):
            return True
    except re.error:
        if pattern and pattern.lower() in candidate.lower():
            return True
    return error_type != "ToolError" and error_type.lower() in candidate.lower()


def _rf(rule: Any, name: str, default: Any = None) -> Any:
    return rule.get(name, default) if isinstance(rule, Mapping) else getattr(rule, name, default)


def compute_mdl_metrics(
    *, token_cost: int, trigger_pattern: str, occurrences: int, times_injected: int,
    prevented_errors: int, replay_hits: int, verified: bool,
) -> tuple[float, float, float]:
    """Return (description_bits, mdl_roi, mdl_net_gain) for an avoidance rule."""
    tok = max(1, int(token_cost))
    desc_bits = round(tok * math.log2(max(2, len(trigger_pattern) + 2)), 4)
    mdl_roi = (1.0 if verified else 0.75) if times_injected <= 0 else round(
        (prevented_errors / times_injected) / (1.0 + 0.02 * tok), 4
    )
    confidence = 1.0 if verified else 0.5
    benefit = (prevented_errors * 12.0 + max(0, occurrences - 1) * 2.5 + replay_hits * 1.0) * confidence
    rent = times_injected * (1.0 + 0.15 * tok)
    return desc_bits, mdl_roi, round(benefit - rent - 0.1 * desc_bits, 4)


def extract_traces(
    replay_cases: Sequence[ReplayCase] | None = None, tool_traces: Sequence[ToolTrace] | None = None,
    case_scores: Sequence[CaseScore] | None = None, score_reports: Sequence[ReplayScoreReport] | None = None,
    prompt_text: str = "",
) -> tuple[list[ToolTrace], list[ToolTrace], dict[tuple[str, str, str], list[ToolTrace]], list[dict[str, Any]]]:
    """Collect live/supplied ToolTraces, split failures vs clean controls, and group repeated errors."""
    all_traces: list[ToolTrace] = list(tool_traces or ())
    cs_dicts: list[dict[str, Any]] = []
    scores_in = list(case_scores or ())
    if replay_cases:
        eff_prompt = str(prompt_text or "Inspect code, apply minimal edit, compile, and test.").strip()
        scores_in.extend(score_candidate(eff_prompt, cases=tuple(replay_cases)).case_scores)
    for rep in score_reports or ():
        scores_in.extend(rep.case_scores)
    for cs in scores_in:
        cs_dicts.append(cs.to_dict())
        all_traces.extend(cs.traces)

    failed: list[ToolTrace] = []
    clean: list[ToolTrace] = []
    groups: dict[tuple[str, str, str], list[ToolTrace]] = {}
    for tr in all_traces:
        if tr.ok and not tr.denied:
            clean.append(tr)
            continue
        failed.append(tr)
        summary = _norm_msg(tr.summary)
        err_type = _classify_error(summary)
        tool = tr.tool.strip() or "unknown_tool"
        trigger = _extract_trigger(summary, err_type, tool_name=tool)
        groups.setdefault((tool, err_type, trigger), []).append(tr)
    return failed, clean, groups, cs_dicts


def synthesize_trace_rules(
    failed_groups: Mapping[tuple[str, str, str], Sequence[ToolTrace]], existing_rules: Sequence[Any], *, min_occurrences: int = 2,
) -> list[dict[str, Any]]:
    """Convert repeated failed ToolTrace groups not already covered into candidate rule dicts."""
    existing_keys = {
        (str(_rf(r, "tool_name", "")).strip().lower(), str(_rf(r, "error_type", "")).strip(), str(_rf(r, "trigger_pattern", "")).strip())
        for r in existing_rules
    }
    synthesized: list[dict[str, Any]] = []
    for (tool_name, err_type, trigger), traces in sorted(failed_groups.items()):
        if len(traces) < min_occurrences or (tool_name.lower(), err_type, trigger) in existing_keys:
            continue
        digest = hashlib.sha1(f"{tool_name.lower()}|{err_type}|{trigger}".encode("utf-8", errors="replace")).hexdigest()[:12]
        directive = _build_directive(tool_name, err_type, trigger, _norm_msg(traces[0].summary))
        synthesized.append({
            "rule_id": f"avoid_{digest}", "signature_id": digest, "tool_name": tool_name,
            "error_type": err_type, "trigger_pattern": trigger, "avoidance_directive": directive,
            "check_assertion": f"not match({trigger!r}) before invoking {tool_name}",
            "occurrences": len(traces), "times_injected": 0, "prevented_errors": 0,
            "token_cost": max(1, _approx_tokens(directive) or len(directive.split())),
            "source_kind": "replay_trace", "raw_samples": [t.summary for t in traces if t.summary][:4],
        })
    return synthesized


class ReplayArenaEvaluator:
    """Scores replay cases/traces, verifies avoidance rules, and prunes zero-ROI bloat via MDL."""

    def __init__(
        self, *, min_occurrences: int = 2, rent_grace_period: int = 3, min_roi: float = 0.1,
        min_net_gain: float = 0.0, max_active_rules: int = 8, max_prompt_tokens: int = 160,
        max_rule_tokens: int = 45,
    ) -> None:
        self.min_occurrences = max(1, int(min_occurrences))
        self.rent_grace_period = max(1, int(rent_grace_period))
        self.min_roi = max(0.0, float(min_roi))
        self.min_net_gain = float(min_net_gain)
        self.max_active_rules = max(1, int(max_active_rules))
        self.max_prompt_tokens = max(16, int(max_prompt_tokens))
        self.max_rule_tokens = max(8, int(max_rule_tokens))

    def _evaluate_single(self, rule: Any, failed_traces: Sequence[ToolTrace], clean_controls: Sequence[str]) -> tuple[RuleEvaluation, Any]:
        rule_id = str(_rf(rule, "rule_id", "") or "avoid_unknown")
        sig_id = str(_rf(rule, "signature_id", "") or rule_id.removeprefix("avoid_"))
        tool_name = str(_rf(rule, "tool_name", "unknown_tool") or "unknown_tool")
        err_type = str(_rf(rule, "error_type", "ToolError") or "ToolError")
        pattern = str(_rf(rule, "trigger_pattern", "") or "").strip()
        directive = str(_rf(rule, "avoidance_directive", "") or "").strip()
        occurrences, times_injected = max(1, int(_rf(rule, "occurrences", 1) or 1)), max(0, int(_rf(rule, "times_injected", 0) or 0))
        prevented, source_kind = max(0, int(_rf(rule, "prevented_errors", 0) or 0)), str(_rf(rule, "source_kind", "tool_error") or "tool_error")
        tok_cost = int(_rf(rule, "token_cost", 0) or 0) or max(1, len(directive.split()))
        positives = [str(s) for s in (_rf(rule, "raw_samples", ()) or ()) if str(s or "").strip()]
        positives.extend(tr.summary for tr in failed_traces if (tr.tool.strip().lower() == tool_name.lower() or tool_name in ("*", "user_correction")) and tr.summary and tr.summary not in positives)
        if not positives and (fb := pattern.replace("\\", "").strip()):
            positives.append(fb)
        controls = [f"{tool_name}({{'status': 'ok', 'safe_check': True}})", "Operation completed successfully with valid parameters.", *clean_controls]
        invalid_pat = pattern in _OVERBROAD_PATTERNS
        if not invalid_pat:
            try:
                re.compile(pattern, re.I)
            except re.error:
                invalid_pat = True
        if invalid_pat:
            hits, fp, verified, prune_reason = 0, len(controls), False, "overbroad_false_positive"
        else:
            hits = sum(1 for s in positives if _match_rule(pattern, err_type, s))
            fp = sum(1 for c in controls if _match_rule(pattern, err_type, c))
            verified = fp == 0 and bool(positives) and hits > 0 and (occurrences >= self.min_occurrences or source_kind == "user_correction") and tok_cost <= self.max_rule_tokens
            prune_reason = "overbroad_false_positive" if fp > 0 else ""
        desc_bits, mdl_roi, mdl_net_gain = compute_mdl_metrics(
            token_cost=tok_cost, trigger_pattern=pattern, occurrences=occurrences,
            times_injected=times_injected, prevented_errors=prevented, replay_hits=hits, verified=verified,
        )
        if not prune_reason:
            if times_injected >= self.rent_grace_period and (prevented == 0 or mdl_roi < self.min_roi):
                prune_reason = "zero_roi_rent"
            elif times_injected >= 1 and prevented == 0 and mdl_net_gain < self.min_net_gain:
                prune_reason = "negative_mdl_gain"
        status = "pruned" if prune_reason else ("verified" if verified else "candidate")
        return RuleEvaluation(
            rule_id, sig_id, tool_name, err_type, pattern, directive, occurrences, times_injected, prevented,
            verified and not prune_reason, hits, len(positives), fp, tok_cost, desc_bits, mdl_roi, mdl_net_gain, status, prune_reason, source_kind,
        ), rule

    def evaluate_and_prune(
        self, rules: Sequence[Any] = (), *, replay_cases: Sequence[ReplayCase] | None = None,
        tool_traces: Sequence[ToolTrace] | None = None, case_scores: Sequence[CaseScore] | None = None,
        score_reports: Sequence[ReplayScoreReport] | None = None, prompt_text: str = "",
        clean_controls: Sequence[str] | None = None, sync_rules: bool = True,
    ) -> ArenaEvaluationReport:
        failed, clean, groups, cs_dicts = extract_traces(replay_cases, tool_traces, case_scores, score_reports, prompt_text)
        repeated_groups = sum(1 for grp in groups.values() if len(grp) >= self.min_occurrences)
        extra_controls = [tr.summary for tr in clean if tr.summary] + [str(c) for c in (clean_controls or ()) if str(c or "").strip()]
        combined = list(rules) + synthesize_trace_rules(groups, rules, min_occurrences=self.min_occurrences)

        survivors, pruned, pruned_pairs = [], [], []
        for rule in combined:
            ev, ref = self._evaluate_single(rule, failed, extra_controls)
            if ev.status == "pruned":
                pruned.append(ev)
                pruned_pairs.append((ev, ref))
            else:
                survivors.append((ev, ref))

        survivors.sort(key=lambda item: (item[0].verified, item[0].mdl_net_gain, item[0].mdl_roi, item[0].occurrences, -item[0].token_cost, item[0].rule_id), reverse=True)
        kept, kept_pairs, used_tokens = [], [], 0
        for ev, ref in survivors:
            if len(kept) < self.max_active_rules and used_tokens + ev.token_cost <= self.max_prompt_tokens:
                kept.append(ev)
                kept_pairs.append((ev, ref))
                used_tokens += ev.token_cost
            else:
                starved = RuleEvaluation(**{**ev.to_dict(), "status": "pruned", "prune_reason": "token_budget_starved", "verified": False})
                pruned.append(starved)
                pruned_pairs.append((starved, ref))

        if sync_rules:
            for ev, ref in kept_pairs:
                if not isinstance(ref, Mapping) and hasattr(ref, "verified"):
                    ref.verified, ref.overbroad = ev.verified, False
                    ref.verification_runs = int(getattr(ref, "verification_runs", 0)) + 1
                    if ev.verified:
                        ref.verification_passed = int(getattr(ref, "verification_passed", 0)) + 1
            for ev, ref in pruned_pairs:
                if not isinstance(ref, Mapping) and hasattr(ref, "status"):
                    ref.status, ref.verified = "pruned", False
                    ref.verification_runs = int(getattr(ref, "verification_runs", 0)) + 1
                    if ev.prune_reason == "overbroad_false_positive":
                        ref.overbroad = True

        return ArenaEvaluationReport(
            evaluated_count=len(combined), verified_rules=tuple(e for e in kept if e.verified),
            kept_rules=tuple(kept), pruned_rules=tuple(pruned), extracted_error_traces=len(failed),
            repeated_error_groups=repeated_groups, prompt_tokens_used=used_tokens,
            tokens_pruned=sum(e.token_cost for e in pruned), replay_case_scores=tuple(cs_dicts),
        )


def evaluate_and_prune(
    rules: Sequence[Any] = (), *, replay_cases: Sequence[ReplayCase] | None = None,
    tool_traces: Sequence[ToolTrace] | None = None, case_scores: Sequence[CaseScore] | None = None,
    score_reports: Sequence[ReplayScoreReport] | None = None, prompt_text: str = "",
    clean_controls: Sequence[str] | None = None, min_occurrences: int = 2,
    rent_grace_period: int = 3, min_roi: float = 0.1, min_net_gain: float = 0.0,
    max_active_rules: int = 8, max_prompt_tokens: int = 160, max_rule_tokens: int = 45,
    sync_rules: bool = True,
) -> ArenaEvaluationReport:
    """Evaluate rules against replay cases/traces and prune zero-ROI bloat via MDL."""
    return ReplayArenaEvaluator(
        min_occurrences=min_occurrences, rent_grace_period=rent_grace_period, min_roi=min_roi,
        min_net_gain=min_net_gain, max_active_rules=max_active_rules,
        max_prompt_tokens=max_prompt_tokens, max_rule_tokens=max_rule_tokens,
    ).evaluate_and_prune(
        rules, replay_cases=replay_cases, tool_traces=tool_traces, case_scores=case_scores,
        score_reports=score_reports, prompt_text=prompt_text, clean_controls=clean_controls,
        sync_rules=sync_rules,
    )
