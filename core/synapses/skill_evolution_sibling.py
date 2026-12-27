"""Skill evolution sibling bridging proven workflows into automation records."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import math
import re
from typing import Any

_VALID_TRIGGERS: frozenset[str] = frozenset({"cron", "file_created", "app_event", "system_threshold", "manual"})
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_DIGITS_RE = re.compile(r"^\d+$")
_CRON_BOUNDS: tuple[tuple[int, int], ...] = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_SECRET_OR_EPHEMERAL_RE = re.compile(
    r"(?i)(?:\bsk-[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bAKIA[0-9A-Z]{16}\b"
    r"|\bAIza[0-9A-Za-z_-]{20,}\b|\bxox[baprs]-[0-9A-Za-z-]{10,}\b"
    r"|-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"
    r"|(?:api[_-]?key|secret[_-]?key|access[_-]?token|password|passwd|bearer)\s*[:=]\s*[\"']?(?!\{\{)[A-Za-z0-9_./+=-]{12,}"
    r"|\b(?:mtg|bb|ov|run|trial|ouro|job|sess|session|req|tmp)-[0-9a-f]{6,}\b"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b)"
)


def _normalize_slug(raw: Any) -> str:
    return _SLUG_RE.sub("-", str(raw or "").strip().lower()).strip("-_")[:60]


def _dedupe_strings(items: Iterable[str] | None, *, limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or ():
        s = str(raw or "").strip()
        low = s.lower()
        if s and low not in seen:
            seen.add(low)
            out.append(s)
            if len(out) >= limit:
                break
    return out


def _parse_positive_id(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        return int(raw) if int(raw) > 0 else None
    if isinstance(raw, str) and _DIGITS_RE.fullmatch(raw.strip()):
        return int(raw.strip()) if int(raw.strip()) > 0 else None
    return None


def _is_valid_cron(expr: Any) -> bool:
    if not isinstance(expr, str) or len(expr.strip().split()) != 5:
        return False
    for field, (lo, hi) in zip(expr.strip().split(), _CRON_BOUNDS):
        for tok in field.split(","):
            tok = tok.strip()
            if not tok:
                return False
            has_step = "/" in tok
            if has_step:
                base, step_s = tok.split("/", 1)
                if not _DIGITS_RE.fullmatch(step_s.strip()) or int(step_s.strip()) <= 0:
                    return False
            else:
                base = tok
            base = base.strip()
            if base == "*":
                continue
            if "-" in base:
                lo_s, hi_s = (p.strip() for p in base.split("-", 1))
                if not (_DIGITS_RE.fullmatch(lo_s) and _DIGITS_RE.fullmatch(hi_s)) or not (lo <= int(lo_s) <= int(hi_s) <= hi):
                    return False
            elif has_step or not _DIGITS_RE.fullmatch(base) or not (lo <= int(base) <= hi):
                return False
    return True


def _infer_trigger_spec(
    workflow: Mapping[str, Any],
    *,
    clean_slug: str,
    clean_name: str,
    explicit_type: str | None,
    explicit_config: Mapping[str, Any] | None,
    clean_sig: str,
    clean_source: str,
) -> tuple[str, dict[str, Any]]:
    cfg: dict[str, Any] = dict(explicit_config) if isinstance(explicit_config, Mapping) else {}
    if explicit_type is not None:
        eff_type = str(explicit_type).strip()
        if eff_type not in _VALID_TRIGGERS:
            raise ValueError(f"Invalid trigger_type (expected one of: {', '.join(sorted(_VALID_TRIGGERS))}).")
    else:
        cron_cand = workflow.get("cron_expr") or workflow.get("schedule") or cfg.get("expr")
        file_pat, watch_path, app_pat = workflow.get("file_pattern"), workflow.get("watch_path"), workflow.get("app_event_pattern")
        if _is_valid_cron(cron_cand):
            eff_type, cfg["expr"] = "cron", str(cron_cand).strip()
        elif (isinstance(file_pat, str) and file_pat.strip()) or (isinstance(watch_path, str) and watch_path.strip()):
            eff_type = "file_created"
            if isinstance(file_pat, str) and file_pat.strip():
                cfg.setdefault("pattern", file_pat.strip())
            if isinstance(watch_path, str) and watch_path.strip():
                cfg.setdefault("path", watch_path.strip())
        elif isinstance(app_pat, str) and app_pat.strip():
            eff_type = "app_event"
            cfg.setdefault("pattern", app_pat.strip())
        else:
            eff_type = "manual"

    if eff_type == "manual":
        if clean_slug:
            cfg.setdefault("skill_slug", clean_slug)
        cfg.setdefault("shortcut_label", str(workflow.get("shortcut_label") or clean_name).strip()[:80])
        cfg.setdefault("one_click", True)
        if workflow.get("description") is not None:
            cfg.setdefault("description", str(workflow.get("description") or "").strip()[:240])
        if workflow.get("triggers") is not None and not isinstance(workflow.get("triggers"), (str, bytes)):
            cfg.setdefault("triggers", _dedupe_strings(workflow.get("triggers"), limit=8))
        if workflow.get("params") is not None and not isinstance(workflow.get("params"), (str, bytes)):
            cfg.setdefault("params", _dedupe_strings(workflow.get("params"), limit=12))
        if clean_sig:
            cfg.setdefault("playbook_signature", clean_sig)
    else:
        if clean_source:
            cfg.setdefault("source", clean_source)
        if clean_sig:
            cfg.setdefault("steward_signature", clean_sig)
    return eff_type, cfg


def _find_matching_automation(
    existing: Iterable[Any], *, trigger_type: str, clean_name: str, clean_slug: str, clean_sig: str
) -> Mapping[str, Any] | None:
    name_match = sig_match = None
    name_low = clean_name.lower()
    for item in existing or ():
        if not isinstance(item, Mapping):
            continue
        item_trig = str(item.get("trigger_type") or "").strip()
        cfg = item.get("trigger_config") if isinstance(item.get("trigger_config"), Mapping) else {}
        if trigger_type == "manual":
            if item_trig != "manual":
                continue
            if clean_slug and str(cfg.get("skill_slug") or "").strip().lower() == clean_slug:
                return item
            if clean_sig and sig_match is None and str(cfg.get("playbook_signature") or "").strip() == clean_sig:
                sig_match = item
        else:
            if clean_sig and str(cfg.get("steward_signature") or "").strip() == clean_sig:
                return item
            if name_match is None and item_trig == trigger_type and str(item.get("name") or "").strip().lower() == name_low:
                name_match = item
    return sig_match or name_match


def promote_workflow_to_automation(
    memory: Any,
    workflow: Mapping[str, Any],
    *,
    skill_manager: Any = None,
    trigger_type: str | None = None,
    trigger_config: Mapping[str, Any] | None = None,
    dedupe_signature: str = "",
    source: str = "skill_evolution",
    enabled: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Idempotently promote a validated workflow/skill payload into an automation record."""
    if memory is None or not (hasattr(memory, "list_automations") and hasattr(memory, "create_automation")):
        raise ValueError("memory store with list_automations/create_automation is required.")
    if not isinstance(workflow, Mapping):
        raise ValueError("workflow must be a mapping.")
    raw_slug = workflow.get("slug") or workflow.get("skill_slug") or (
        trigger_config.get("skill_slug") if isinstance(trigger_config, Mapping) else ""
    )
    clean_slug = _normalize_slug(raw_slug)
    clean_name = str(workflow.get("name") or clean_slug or "").strip()[:120]
    if not clean_name:
        raise ValueError("name must be a non-empty string.")
    clean_prompt = str(
        workflow.get("action_prompt") or workflow.get("run_prompt") or workflow.get("instructions")
        or (f"Run skill /{clean_slug}" if clean_slug else "")
    ).strip()
    if not clean_prompt:
        raise ValueError("action_prompt must be a non-empty string.")
    clean_source = str(source or "skill_evolution").strip()[:40]
    clean_sig = str(dedupe_signature or workflow.get("playbook_signature") or "").strip()[:160]
    if clean_source == "skill_evolution":
        combined = f"{clean_name}\n{workflow.get('description') or ''}\n{clean_prompt}\n{workflow.get('instructions') or ''}"
        if _SECRET_OR_EPHEMERAL_RE.search(combined):
            raise ValueError("Workflow contains secret or ephemeral content and cannot be promoted.")

    eff_trigger, cfg = _infer_trigger_spec(
        workflow, clean_slug=clean_slug, clean_name=clean_name, explicit_type=trigger_type,
        explicit_config=trigger_config, clean_sig=clean_sig, clean_source=clean_source,
    )
    target = _find_matching_automation(
        memory.list_automations(enabled_only=False),
        trigger_type=eff_trigger, clean_name=clean_name, clean_slug=clean_slug, clean_sig=clean_sig,
    )
    aid_existing = _parse_positive_id(target.get("id")) if target is not None else None
    updated = (
        memory.update_automation(
            aid_existing, name=clean_name, trigger_type=eff_trigger,
            trigger_config=cfg, action_prompt=clean_prompt, enabled=bool(enabled),
        )
        if aid_existing is not None and hasattr(memory, "update_automation")
        else None
    )
    if isinstance(updated, Mapping):
        record, created = dict(updated), False
    else:
        record, created = dict(memory.create_automation(
            name=clean_name, trigger_type=eff_trigger,
            trigger_config=cfg, action_prompt=clean_prompt, enabled=bool(enabled),
        )), True

    aid = _parse_positive_id(record.get("id"))
    if aid is not None and clean_slug and skill_manager is not None and hasattr(skill_manager, "edit_skill"):
        try:
            skill_manager.edit_skill(clean_slug, automation_id=aid, shortcut=(eff_trigger == "manual"))
        except (KeyError, ValueError):
            pass
    return record, created
