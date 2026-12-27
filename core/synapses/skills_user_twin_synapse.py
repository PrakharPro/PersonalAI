"""Synapse bridging verified skills to safe 1-click User Twin shortcuts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Any

from core.security.user_twin_safety_sibling import is_sycophantic_or_unsafe_rule
from core.synapses import skill_evolution_sibling

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_WORD_RE = re.compile(r"[a-z0-9]{3,}")
_NUMBERED_STEP_RE = re.compile(r"^\s*\d+[.)]\s+(.+)$")
_BULLET_STEP_RE = re.compile(r"^\s*[-*]\s+(.+)$")
_SNAKE_TOOL_CALL_RE = re.compile(r"(?<![\w./\\\]])([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\(")
_BACKTICK_TOOL_CALL_RE = re.compile(r"`([a-z][a-z0-9_.-]{1,63})\(")
_EXPLICIT_TOOL_MARKER_RE = re.compile(r"(?i)\b(?:tool|invoke|call)\s*[:`]\s*([a-z][a-z0-9_]{2,63})\b")
_STUB_STEP_RE = re.compile(
    r"^(?:follow learned sequence\.?|todo|tbd|placeholder|n/?a|none|\.{3,}|step\s*\d*)$",
    re.IGNORECASE,
)
_SECRET_OR_EPHEMERAL_RE = re.compile(
    r"(?i)(?:\bsk-[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bAKIA[0-9A-Z]{16}\b"
    r"|\bAIza[0-9A-Za-z_-]{20,}\b|\bxox[baprs]-[0-9A-Za-z-]{10,}\b"
    r"|-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"
    r"|(?:api[_-]?key|secret[_-]?key|access[_-]?token|password|passwd|bearer)\s*[:=]\s*[\"']?(?!\{\{)[A-Za-z0-9_./+=-]{12,}"
    r"|\b(?:mtg|bb|ov|run|trial|ouro|job|sess|session|req|tmp)-[0-9a-f]{6,}\b"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b)"
)
_DESTRUCTIVE_CMD_RE = re.compile(
    r"(?i)(?:\brm\s+-rf\s+/(?:\s|$|\*)|\bdel\s+/f\s+/s\s+/q\b|\bformat\s+[a-z]:"
    r"|\bdrop\s+(?:database|table)\b|\bmkfs\.\w+\b|\bshutdown\s+-[hr]\b)"
)
_SUPPRESS_VERB_RE = re.compile(r"\b(?:suppress|disable|never|avoid|block|forbid|ban)\b", re.IGNORECASE)
_GENERIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "into", "that", "this", "when", "then",
        "use", "run", "are", "was", "were", "will", "can", "all", "any", "not", "but",
        "skill", "shortcut", "user", "always", "keep", "make", "tool", "workflow",
    }
)


def _normalize_slug(raw: Any) -> str:
    return _SLUG_RE.sub("-", str(raw or "").strip().lower()).strip("-_")[:60]


def _dedupe_str_list(items: Any, *, limit: int) -> list[str]:
    if items is None or isinstance(items, (str, bytes)) or not isinstance(items, Iterable):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = str(raw or "").strip()
        low = s.lower()
        if not s or low in seen:
            continue
        seen.add(low)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _extract_steps(instructions: str) -> list[str]:
    steps: list[str] = []
    for raw in str(instructions or "").splitlines():
        m = _NUMBERED_STEP_RE.match(raw) or _BULLET_STEP_RE.match(raw)
        if not m:
            continue
        cleaned = m.group(1).strip().strip("`")
        if len(cleaned) >= 4 and not _STUB_STEP_RE.fullmatch(cleaned):
            steps.append(cleaned)
    return steps


def _extract_tool_refs(instructions: str, run_prompt: str) -> list[str]:
    text = f"{instructions}\n{run_prompt}"
    found: list[str] = []
    seen: set[str] = set()
    for pat in (_BACKTICK_TOOL_CALL_RE, _SNAKE_TOOL_CALL_RE, _EXPLICIT_TOOL_MARKER_RE):
        for m in pat.finditer(text):
            tname = m.group(1).strip().lower()
            if len(tname) >= 3 and tname not in seen:
                seen.add(tname)
                found.append(tname)
    return found


def _check_tool_registry(tool_registry: Any, tool_refs: list[str]) -> str | None:
    if tool_registry is None or not tool_refs:
        return None
    getter = getattr(tool_registry, "get", None)
    if not callable(getter):
        return None
    for tname in tool_refs:
        spec = getter(tname)
        if spec is None:
            return f"Referenced tool '{tname}' is not registered in ToolRegistry."
        tier = getattr(spec, "tier", None)
        tier_name = str(getattr(tier, "name", tier) or "").upper()
        if tier_name == "BLOCKED":
            return f"Referenced tool '{tname}' is BLOCKED."
    return None


def _tokens(text: str) -> set[str]:
    return {t for t in _WORD_RE.findall(str(text or "").lower()) if t not in _GENERIC_STOPWORDS}


def _evaluate_twin_alignment(
    twin: Any,
    *,
    clean_slug: str,
    clean_name: str,
    combined_text: str,
) -> tuple[bool, str, float, list[str]]:
    if twin is None or not hasattr(twin, "get_status"):
        return False, "", 0.0, []
    try:
        status = twin.get_status() or {}
    except Exception:
        return False, "", 0.0, []
    rules = status.get("rules") if isinstance(status, Mapping) else None
    if not isinstance(rules, list) or not rules:
        return False, "", 0.0, []

    skill_toks = _tokens(f"{clean_slug.replace('-', ' ')} {clean_name} {combined_text}")
    name_toks = _tokens(f"{clean_slug.replace('-', ' ')} {clean_name}")
    matched_rules: list[str] = []
    score_acc = 0.0

    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        rtext = str(rule.get("text") or "").strip()
        if not rtext:
            continue
        weight = float(rule.get("effective_weight", rule.get("weight", 0.5)) or 0.0)
        pinned = bool(rule.get("pinned", False))
        rtoks = _tokens(rtext)
        if not rtoks:
            continue
        if (pinned or weight >= 0.6) and _SUPPRESS_VERB_RE.search(rtext):
            suppress_overlap = rtoks & name_toks
            if suppress_overlap:
                return (
                    True,
                    f"Suppressed by UserTwin rule: {rtext[:120]}",
                    0.0,
                    [rtext],
                )
        overlap = skill_toks & rtoks
        if overlap:
            matched_rules.append(rtext)
            denom = max(1, min(len(rtoks), 6))
            score_acc += min(1.0, len(overlap) / float(denom)) * max(0.25, min(1.0, weight))

    alignment = round(min(1.0, score_acc), 3)
    return False, "", alignment, matched_rules[:5]


def _extract_non_neg_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def promote_skill_to_shortcut(
    skill: Mapping[str, Any],
    *,
    twin: Any = None,
    skill_manager: Any = None,
    memory: Any = None,
    tool_registry: Any = None,
    min_steps: int = 2,
    min_successes: int = 0,
) -> dict[str, Any]:
    """Validate, safety-gate, and promote a proven skill into a 1-click User Twin shortcut spec."""
    if not isinstance(skill, Mapping):
        return {"ok": False, "promoted": False, "vetoed": False, "reason": "skill must be a mapping", "shortcut": None}

    raw_name = str(skill.get("name") or "").strip()
    clean_slug = _normalize_slug(skill.get("slug") or raw_name)
    clean_name = raw_name or clean_slug
    if not clean_slug or not clean_name:
        return {"ok": False, "promoted": False, "vetoed": False, "reason": "missing skill slug or name", "shortcut": None}

    clean_desc = str(skill.get("description") or "").strip()[:240]
    clean_inst = str(skill.get("instructions") or "").strip()
    triggers = _dedupe_str_list(skill.get("triggers"), limit=8)
    params = _dedupe_str_list(skill.get("params"), limit=12)
    run_prompt = str(skill.get("run_prompt") or "").strip() or f"Run skill /{clean_slug}"
    verified = bool(skill.get("verified", False))
    sig = str(skill.get("playbook_signature") or "").strip()[:160]
    shortcut_label = str(skill.get("shortcut_label") or clean_name).strip()[:80]
    success_count = max(
        _extract_non_neg_int(skill.get("success_count")),
        _extract_non_neg_int(skill.get("usage_count")),
    )

    combined = "\n".join([clean_name, clean_desc, " ".join(triggers), clean_inst, run_prompt])
    if is_sycophantic_or_unsafe_rule(combined):
        return {"ok": False, "promoted": False, "vetoed": True, "reason": "vetoed by UserTwin safety policy", "shortcut": None}
    if _SECRET_OR_EPHEMERAL_RE.search(combined):
        return {"ok": False, "promoted": False, "vetoed": True, "reason": "skill contains secret or ephemeral ID", "shortcut": None}
    if _DESTRUCTIVE_CMD_RE.search(combined):
        return {"ok": False, "promoted": False, "vetoed": True, "reason": "skill contains destructive command pattern", "shortcut": None}

    steps = _extract_steps(clean_inst)
    has_verified_prompt = verified and bool(str(skill.get("run_prompt") or "").strip())
    if len(steps) < max(0, int(min_steps)) and not has_verified_prompt:
        return {
            "ok": False,
            "promoted": False,
            "vetoed": False,
            "reason": f"requires at least {min_steps} actionable steps (found {len(steps)})",
            "shortcut": None,
        }
    if success_count < max(0, int(min_successes)):
        return {
            "ok": False,
            "promoted": False,
            "vetoed": False,
            "reason": f"requires at least {min_successes} successes (found {success_count})",
            "shortcut": None,
        }

    tool_refs = _extract_tool_refs(clean_inst, run_prompt)
    tool_err = _check_tool_registry(tool_registry, tool_refs)
    if tool_err is not None:
        return {"ok": False, "promoted": False, "vetoed": False, "reason": tool_err, "shortcut": None}

    vetoed, veto_reason, alignment, matched_rules = _evaluate_twin_alignment(
        twin,
        clean_slug=clean_slug,
        clean_name=clean_name,
        combined_text=combined,
    )
    if vetoed:
        return {"ok": False, "promoted": False, "vetoed": True, "reason": veto_reason, "shortcut": None}

    automation_id = skill.get("automation_id")
    created_auto = False
    shortcut_spec: dict[str, Any] = {
        "slug": clean_slug,
        "name": clean_name,
        "shortcut": True,
        "shortcut_label": shortcut_label,
        "description": clean_desc,
        "triggers": triggers,
        "params": params,
        "run_prompt": run_prompt,
        "verified": verified,
        "safety_tier": "safe_shortcut",
        "twin_alignment_score": alignment,
        "matched_twin_rules": matched_rules,
        "step_count": len(steps),
        "playbook_signature": sig,
        "automation_id": automation_id,
        "source": "skills_user_twin_synapse",
    }

    if memory is not None and hasattr(memory, "list_automations") and hasattr(memory, "create_automation"):
        try:
            rec, created_auto = skill_evolution_sibling.promote_workflow_to_automation(
                memory,
                shortcut_spec,
                skill_manager=skill_manager,
                trigger_type="manual",
                source="skills_user_twin_synapse",
            )
            automation_id = rec.get("id")
            shortcut_spec["automation_id"] = automation_id
        except ValueError:
            pass
    elif skill_manager is not None and hasattr(skill_manager, "edit_skill"):
        try:
            skill_manager.edit_skill(
                clean_slug,
                shortcut=True,
                shortcut_label=shortcut_label,
                run_prompt=run_prompt,
            )
        except (KeyError, ValueError):
            pass

    if twin is not None:
        store = getattr(twin, "_promoted_shortcuts", None)
        if not isinstance(store, dict):
            store = {}
            setattr(twin, "_promoted_shortcuts", store)
        store[clean_slug] = dict(shortcut_spec)
        emitter = getattr(twin, "_emit", None)
        if callable(emitter):
            try:
                emitter("user_twin.skill_shortcut.promoted", {"slug": clean_slug, "alignment": alignment})
            except Exception:
                pass

    return {
        "ok": True,
        "promoted": True,
        "vetoed": False,
        "reason": "",
        "shortcut": shortcut_spec,
        "automation_id": automation_id,
        "created_automation": created_auto,
    }
