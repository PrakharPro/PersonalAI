from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any

from core.cognition import failure_autopsy

_GEAR_DEFAULTS: dict[str, tuple[int, int, bool]] = {
    "reflex": (2, 1, False),
    "verify": (2, 1, True),
    "branch_and_critic": (3, 2, True),
}

_CODE_FAILURE_TYPES: frozenset[str] = frozenset(
    {
        "KeyError",
        "AttributeError",
        "TypeError",
        "ValueError",
        "SyntaxError",
        "AssertionError",
        "ImportError",
        "ModuleNotFoundError",
    }
)

_COMPUTE_BLOAT_TYPES: frozenset[str] = frozenset(
    {"TimeoutError", "MemoryError", "RecursionError"}
)

_EXACT_GEAR_TOOLS: frozenset[str] = frozenset(
    {
        "reflex",
        "verify",
        "branch_and_critic",
        "compute_gear",
        "celestia_reasoner",
        "celestia_reason",
    }
)

_BRANCH_AND_CRITIC_RE = re.compile(r"\bbranch_and_critic\b", re.I)
_REFLEX_RE = re.compile(r"\breflex\b", re.I)
_EXPLICIT_GEAR_KV_RE = re.compile(
    r"(?:compute_gear|gear)\s*(?:[:=.]|\bis\b)\s*['\"]?(reflex|verify|branch_and_critic)['\"]?\b",
    re.I,
)


@dataclass(frozen=True)
class FailureAwarePlanAdjustment:
    adjusted: bool
    original_gear: str
    effective_gear: str
    avoided_gears: tuple[str, ...]
    triggered_rule_ids: tuple[str, ...]
    reasons: tuple[str, ...]
    estimated_branch_savings: int
    avoidance_token_cost: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "adjusted": self.adjusted,
            "original_gear": self.original_gear,
            "effective_gear": self.effective_gear,
            "avoided_gears": list(self.avoided_gears),
            "triggered_rule_ids": list(self.triggered_rule_ids),
            "reasons": list(self.reasons),
            "estimated_branch_savings": self.estimated_branch_savings,
            "avoidance_token_cost": self.avoidance_token_cost,
        }


def _normalize_rule(item: failure_autopsy.AvoidanceRule | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(item, failure_autopsy.AvoidanceRule):
        return item.to_dict()
    return dict(item)


def _rule_text(rule: Mapping[str, Any]) -> str:
    return " ".join(
        str(rule.get(k) or "")
        for k in ("tool_name", "trigger_pattern", "avoidance_directive", "check_assertion")
    )


def _extract_targeted_gears(rule: Mapping[str, Any]) -> set[str]:
    targeted: set[str] = set()
    tool_name = str(rule.get("tool_name") or "").strip().lower()
    error_type = str(rule.get("error_type") or "").strip()

    if tool_name in ("reflex", "verify", "branch_and_critic"):
        targeted.add(tool_name)
    elif tool_name in ("celestia_reason", "celestia_reasoner") and error_type in _COMPUTE_BLOAT_TYPES:
        targeted.add("branch_and_critic")

    text = _rule_text(rule)
    for match in _EXPLICIT_GEAR_KV_RE.finditer(text):
        targeted.add(match.group(1).lower())
    if _BRANCH_AND_CRITIC_RE.search(text):
        targeted.add("branch_and_critic")
    if _REFLEX_RE.search(text):
        targeted.add("reflex")
    if tool_name in _EXACT_GEAR_TOOLS and re.search(r"(?<!python_)\bverify\b", text, re.I):
        targeted.add("verify")

    return targeted


def _rule_matches_problem(rule: Mapping[str, Any], problem: str) -> bool:
    clean_problem = str(problem or "").strip()
    if not clean_problem:
        return False
    pattern = str(rule.get("trigger_pattern") or "").strip()
    if not pattern:
        return False
    try:
        return bool(re.search(pattern, clean_problem, re.I))
    except re.error:
        return pattern.lower() in clean_problem.lower()


def _resolve_rules(
    *,
    avoidance_rules: Sequence[failure_autopsy.AvoidanceRule | Mapping[str, Any]] | None,
    tool_errors: Sequence[Mapping[str, Any] | str] | None,
    autopsy_engine: failure_autopsy.FailureAutopsyEngine | None,
    mark_rules_injected: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    if avoidance_rules is not None:
        normalized = [_normalize_rule(item) for item in avoidance_rules]
        active = [r for r in normalized if str(r.get("status") or "active") == "active"]
        prompt_block = failure_autopsy.format_avoidance_rules_block(active)
        return active, [], prompt_block

    if autopsy_engine is not None or tool_errors:
        autopsy = failure_autopsy.analyze_and_score_rules(
            tool_errors=tool_errors,
            engine=autopsy_engine,
            mark_injected=mark_rules_injected,
        )
    else:
        autopsy = failure_autopsy.analyze_and_score_rules(
            tool_errors=None,
            engine=None,
            mark_injected=False,
        )
    return (
        list(autopsy.get("active_rules") or ()),
        list(autopsy.get("pruned_rules") or ()),
        str(autopsy.get("prompt_block") or ""),
    )


def apply_avoidance_rules_to_compute_plan(
    plan: Mapping[str, Any],
    *,
    avoidance_rules: Sequence[failure_autopsy.AvoidanceRule | Mapping[str, Any]] | None = None,
    tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
    autopsy_engine: failure_autopsy.FailureAutopsyEngine | None = None,
    mark_rules_injected: bool = False,
    problem: str = "",
    explicit_gear: str | None = None,
    explicit_branches: int | None = None,
    explicit_depth: int | None = None,
    explicit_verify_code: bool | None = None,
) -> dict[str, Any]:
    """Apply failure_autopsy avoidance rules to a compute plan to avoid failing gears and compute bloat."""
    active_rules, pruned_rules, prompt_block = _resolve_rules(
        avoidance_rules=avoidance_rules,
        tool_errors=tool_errors,
        autopsy_engine=autopsy_engine,
        mark_rules_injected=mark_rules_injected,
    )

    updated = dict(plan)
    original_gear = str(updated.get("gear") or "verify").strip().lower()
    orig_branches = int(updated.get("branches", 2))
    orig_depth = int(updated.get("depth", 1))
    orig_verify = bool(updated.get("verify_code", True))

    eff_gear = original_gear
    eff_branches = orig_branches
    eff_depth = orig_depth
    eff_verify = orig_verify

    avoided_gears: list[str] = []
    triggered_ids: list[str] = []
    reasons: list[str] = []

    gear_rule_map: dict[str, list[dict[str, Any]]] = {}
    for rule in active_rules:
        for gear_name in _extract_targeted_gears(rule):
            gear_rule_map.setdefault(gear_name, []).append(rule)

    def _note_rule(rule: Mapping[str, Any]) -> None:
        rid = str(rule.get("rule_id") or "")
        if rid and rid not in triggered_ids:
            triggered_ids.append(rid)

    def _apply_fallback_params(target_gear: str, *, cap_down: bool) -> None:
        nonlocal eff_branches, eff_depth, eff_verify
        def_b, def_d, def_v = _GEAR_DEFAULTS.get(target_gear, (2, 1, True))
        if explicit_branches is None:
            eff_branches = def_b
        elif cap_down:
            eff_branches = min(eff_branches, def_b)
        if explicit_depth is None:
            eff_depth = def_d
        elif cap_down:
            eff_depth = min(eff_depth, def_d)
        if explicit_verify_code is None:
            eff_verify = def_v

    # 1. Gear-targeted avoidance
    targeting_rules = gear_rule_map.get(original_gear, [])
    if targeting_rules:
        for rule in targeting_rules:
            _note_rule(rule)
        avoided_gears.append(original_gear)
        if original_gear == "branch_and_critic":
            fallback = "reflex" if gear_rule_map.get("verify") else "verify"
            if gear_rule_map.get("verify"):
                for rule in gear_rule_map["verify"]:
                    _note_rule(rule)
                if "verify" not in avoided_gears:
                    avoided_gears.append("verify")
            eff_gear = fallback
            _apply_fallback_params(fallback, cap_down=True)
            reasons.append(f"Avoided failing gear 'branch_and_critic'; downgraded to '{fallback}'.")
        elif original_gear == "verify":
            has_bloat = any(
                str(r.get("error_type") or "") in _COMPUTE_BLOAT_TYPES
                or (int(r.get("occurrences") or 1) >= 2 and "timeout" in _rule_text(r).lower())
                for r in targeting_rules
            )
            if has_bloat:
                eff_gear = "reflex"
                _apply_fallback_params("reflex", cap_down=True)
                reasons.append("Avoided failing/bloated gear 'verify'; downgraded to 'reflex'.")
            elif not gear_rule_map.get("branch_and_critic"):
                eff_gear = "branch_and_critic"
                _apply_fallback_params("branch_and_critic", cap_down=False)
                reasons.append("Avoided failing gear 'verify'; escalated to 'branch_and_critic'.")
        elif original_gear == "reflex":
            eff_gear = "verify"
            _apply_fallback_params("verify", cap_down=False)
            reasons.append("Avoided failing gear 'reflex'; escalated to 'verify'.")

    # 2. Verification-subprocess timeout guard
    if orig_verify and explicit_verify_code is not True:
        py_timeout_rules = [
            r
            for r in active_rules
            if str(r.get("tool_name") or "").strip().lower() == "python_verify"
            and str(r.get("error_type") or "") in _COMPUTE_BLOAT_TYPES
            and int(r.get("occurrences") or 1) >= 2
        ]
        if py_timeout_rules:
            for rule in py_timeout_rules:
                _note_rule(rule)
            eff_verify = False
            if explicit_depth is None:
                eff_depth = min(eff_depth, 1)
            if explicit_branches is None:
                eff_branches = min(eff_branches, 2)
            reasons.append("Disabled python_verify and trimmed compute after repeated timeout/bloat errors.")

    # 3. Repeated code-error escalation from reflex (only when gear was not explicitly pinned)
    if eff_gear == "reflex" and not str(explicit_gear or "").strip():
        code_rules = [
            r
            for r in active_rules
            if str(r.get("error_type") or "") in _CODE_FAILURE_TYPES
            and (int(r.get("occurrences") or 1) >= 2 or _rule_matches_problem(r, problem))
        ]
        if code_rules:
            for rule in code_rules:
                _note_rule(rule)
            eff_gear = "verify"
            if explicit_verify_code is None:
                eff_verify = True
            reasons.append("Escalated 'reflex' to 'verify' due to repeated/matching code failure rules.")

    eff_branches = max(2, min(4, int(eff_branches)))
    eff_depth = max(1, min(3, int(eff_depth)))
    adjusted = (
        eff_gear != original_gear
        or eff_branches != orig_branches
        or eff_depth != orig_depth
        or eff_verify != orig_verify
    )
    estimated_branch_savings = max(0, (orig_branches * orig_depth) - (eff_branches * eff_depth))
    avoidance_token_cost = sum(
        int(r.get("token_cost") or max(1, len(str(r.get("avoidance_directive") or "").split())))
        for r in active_rules
    )

    adjustment = FailureAwarePlanAdjustment(
        adjusted=adjusted,
        original_gear=original_gear,
        effective_gear=eff_gear,
        avoided_gears=tuple(avoided_gears),
        triggered_rule_ids=tuple(triggered_ids),
        reasons=tuple(reasons),
        estimated_branch_savings=estimated_branch_savings,
        avoidance_token_cost=avoidance_token_cost,
    )

    updated["gear"] = eff_gear
    updated["branches"] = eff_branches
    updated["depth"] = eff_depth
    updated["verify_code"] = bool(eff_verify)
    updated["avoidance_rules"] = active_rules
    updated["pruned_rules"] = pruned_rules
    updated["avoidance_prompt_block"] = prompt_block
    updated["failure_aware_adjustment"] = adjustment.to_dict()
    return updated
