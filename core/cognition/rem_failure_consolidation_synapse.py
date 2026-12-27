"""Synapse persisting FailureAutopsyEngine avoidance rules into episodic open-loops with REM markers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import re
import threading
from typing import Any

from core.cognition import memory_consolidation

_STATE = threading.local()
_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]{2,48}")
_REM_TAG_RE = re.compile(r"\[rem:([0-9a-f]{8,16})(?:\s+occ=(\d+))?(?:\s+sal=([0-9.]+))?\]", re.I)
_TOPIC_RE = re.compile(r"^Avoid\s+([^/:]+)/([^:]+):\s*(.+)$", re.I)
_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "what", "when",
    "where", "which", "would", "could", "should", "about", "into", "your", "please",
    "avoid", "before", "after", "invoking", "calling", "running", "tool", "error",
    "check", "verify", "confirm", "validate", "repeating", "unknown_tool", "toolerror",
})
_RULE_FIELDS = (
    "rule_id", "signature_id", "tool_name", "error_type", "trigger_pattern",
    "avoidance_directive", "check_assertion", "occurrences", "times_injected",
    "prevented_errors", "status", "created_at", "last_seen_at", "verified",
    "source_kind", "overbroad", "raw_samples", "recall_trace",
)


def _load_failure_autopsy() -> Any:
    from core.cognition import failure_autopsy
    return failure_autopsy


def _load_episodic() -> Any:
    from core import episodic
    return episodic


def _utc_now(now: datetime | None = None) -> datetime:
    cur = now if now is not None else datetime.now(timezone.utc)
    return cur.replace(tzinfo=timezone.utc) if cur.tzinfo is None else cur.astimezone(timezone.utc)


def _rule_to_dict(rule: Any) -> dict[str, Any]:
    if isinstance(rule, Mapping):
        return dict(rule)
    to_dict = getattr(rule, "to_dict", None)
    if callable(to_dict) and isinstance((data := to_dict()), Mapping):
        return dict(data)
    return {name: getattr(rule, name) for name in _RULE_FIELDS if hasattr(rule, name)}


def _tokenize(text: str) -> set[str]:
    return {
        tok for m in _TOKEN_RE.finditer(str(text or "").lower())
        if len(tok := m.group(0).strip("._-:/")) >= 2 and tok not in _STOPWORDS
    }


def _epoch_to_iso(value: Any, fallback: datetime) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat(timespec="milliseconds")
        except (OSError, OverflowError, ValueError):
            pass
    return value.strip() if isinstance(value, str) and value.strip() else fallback.isoformat(timespec="milliseconds")


def _sort_key(rec: Mapping[str, Any]) -> tuple[float, int, float, str]:
    return (
        float(rec.get("score") or 0.0),
        1 if rec.get("rem_consolidated") else 0,
        float(rec.get("rem_salience") or 0.0),
        str(rec.get("created_at") or ""),
    )


def build_avoidance_rem_marker(
    rule: Mapping[str, Any] | Any,
    *,
    now: datetime | None = None,
    half_life_hours: float = memory_consolidation.DEFAULT_REM_HALF_LIFE_HOURS,
) -> dict[str, Any]:
    """Build a normalized REM consolidation marker for a failure avoidance rule."""
    data, ref_now = _rule_to_dict(rule), _utc_now(now)
    occ = max(1, int(data.get("occurrences") or 1))
    verified = bool(data.get("verified"))
    source_kind = str(data.get("source_kind") or "tool_error").strip().lower()
    tool_name = str(data.get("tool_name") or "unknown_tool").strip()
    error_type = str(data.get("error_type") or "ToolError").strip()
    trigger = str(data.get("trigger_pattern") or "").replace("\\", "").strip()
    directive = str(data.get("avoidance_directive") or "").strip()
    check_assertion = str(data.get("check_assertion") or "").strip()
    try:
        roi = float(data.get("mdl_roi_score", 0.5))
    except (TypeError, ValueError):
        roi = 0.5
    salience = min(
        1.0,
        0.22 + 0.12 * min(occ, 4) + (0.20 if verified else 0.0)
        + (0.14 if source_kind == "user_correction" else 0.0) + 0.10 * max(0.0, min(1.0, roi)),
    )
    created_iso = _epoch_to_iso(data.get("last_seen_at") or data.get("created_at"), ref_now)
    causal = {
        "symptom": f"{error_type} in {tool_name}"[:140],
        "root_cause": (f"trigger '{trigger}'" if trigger else f"{source_kind} in {tool_name}")[:140],
        "fix": (directive or check_assertion or f"Avoid {error_type} in {tool_name}")[:180],
    }
    record: dict[str, Any] = {
        "id": data.get("rule_id") or data.get("signature_id") or "",
        "created_at": created_iso,
        "content": f"{tool_name} {error_type} {trigger} {directive}".strip(),
        "cluster_size": occ,
        "causal": causal,
        "causal_summary": f"{causal['symptom']} -> {causal['root_cause']} -> {causal['fix']}",
        "unique_signals": [s for s in (tool_name, error_type, trigger) if s],
        "rem_consolidated": bool(verified or occ >= 2 or source_kind == "user_correction"),
        "rem_salience": round(salience, 5),
        "rem_consolidated_at": created_iso,
    }
    return memory_consolidation.build_rem_marker(record, now=ref_now, half_life_hours=half_life_hours)


def _extract_active_rules(rules: Sequence[Mapping[str, Any] | Any] | None, autopsy_engine: Any) -> list[dict[str, Any]]:
    raw_items: list[Any] = []
    if rules is not None:
        raw_items = list(rules)
    else:
        engine = autopsy_engine
        if engine is None:
            try:
                engine = _load_failure_autopsy()._DEFAULT_ENGINE
            except Exception:
                return []
        rule_map = getattr(engine, "_rules", None)
        if isinstance(rule_map, Mapping):
            lock = getattr(engine, "_lock", None)
            if lock is not None:
                with lock:
                    raw_items = list(rule_map.values())
            else:
                raw_items = list(rule_map.values())
    active: list[dict[str, Any]] = []
    for item in raw_items:
        data = _rule_to_dict(item)
        if str(data.get("status") or "active").strip().lower() == "active" and not bool(data.get("overbroad")):
            if data.get("rule_id") or data.get("avoidance_directive"):
                active.append(data)
    return active


def _rule_relevance(rule: Mapping[str, Any], query: str, recall_results: Sequence[Mapping[str, Any]] | None) -> float:
    parts = [str(query or "").strip()]
    for item in (recall_results or ())[:8]:
        if isinstance(item, Mapping):
            parts.extend(str(item.get(k) or "").strip() for k in ("content", "snippet", "window_title", "app_name"))
    haystack = " ".join(p for p in parts if p)
    if not haystack:
        return 0.0
    score = 0.0
    trig = str(rule.get("trigger_pattern") or "").strip()
    if trig:
        try:
            score += 0.55 if re.search(trig, haystack, re.I) else 0.0
        except re.error:
            score += 0.45 if trig.replace("\\", "").lower() in haystack.lower() else 0.0
    err_type = str(rule.get("error_type") or "").strip()
    if err_type and err_type != "ToolError" and err_type.lower() in haystack.lower():
        score += 0.25
    rule_toks = _tokenize(" ".join(str(rule.get(k) or "") for k in ("tool_name", "error_type", "trigger_pattern", "avoidance_directive")).replace("\\", " "))
    query_toks = _tokenize(query)
    if rule_toks and query_toks:
        score += 0.35 * (len(rule_toks & query_toks) / len(query_toks))
    return round(min(1.0, score), 5)


def _compute_priority(rule: Mapping[str, Any], marker: Mapping[str, Any]) -> int:
    occ = max(1, int(rule.get("occurrences") or 1))
    base = 4 + min(3, occ - 1) + (1 if bool(rule.get("verified")) else 0)
    base += (1 if str(rule.get("source_kind") or "").lower() == "user_correction" else 0)
    return max(1, min(10, base + (1 if float(marker.get("salience") or 0.0) >= 0.7 else 0)))


def _build_surfaced_entry(
    *, rule_id: str, open_loop_id: Any, tool_name: str, error_type: str, trigger: str,
    directive: str, topic: str, created_iso: str, score: float, marker: Mapping[str, Any],
    occurrences: int, persisted: bool, signature_id: str = "", check_assertion: str = "", verified: bool = False,
) -> dict[str, Any]:
    return {
        "id": f"avoidance:{open_loop_id if persisted else rule_id}", "kind": "avoidance_rule",
        "rule_id": rule_id, "signature_id": signature_id, "open_loop_id": open_loop_id,
        "tool_name": tool_name, "error_type": error_type, "trigger_pattern": trigger,
        "avoidance_directive": directive, "check_assertion": check_assertion,
        "occurrences": occurrences, "verified": verified, "app_name": tool_name, "window_title": topic,
        "content": f"[Avoid {tool_name}/{error_type}] {directive}", "snippet": directive[:220], "url": "",
        "created_at": created_iso, "score": score, "rem_marker": dict(marker),
        "rem_consolidated": bool(marker["consolidated"]), "rem_salience": float(marker["salience"]),
        "rem_freshness": float(marker["freshness"]), "persisted_from_episodic": persisted,
    }


def _load_persisted_avoidance_loops(
    memory_store: Any, query: str, recall_results: Sequence[Mapping[str, Any]] | None,
    seen_keys: set[str], *, now: datetime,
) -> list[dict[str, Any]]:
    if memory_store is None or not hasattr(memory_store, "list_open_loops"):
        return []
    try:
        loops = memory_store.list_open_loops(statuses=("open", "surfaced"), limit=50)
    except Exception:
        return []
    surfaced: list[dict[str, Any]] = []
    for lp in loops or ():
        if not isinstance(lp, Mapping):
            continue
        topic, summary = str(lp.get("topic") or "").strip(), str(lp.get("context_summary") or "").strip()
        tag_m, topic_m = _REM_TAG_RE.search(summary), _TOPIC_RE.match(topic)
        if not tag_m and not topic_m:
            continue
        ep_key = tag_m.group(1).lower() if tag_m else ""
        if ep_key and ep_key in seen_keys:
            continue
        tool_name = topic_m.group(1).strip() if topic_m else "tool"
        error_type = topic_m.group(2).strip() if topic_m else "ToolError"
        trigger = topic_m.group(3).strip() if topic_m else ""
        directive = _REM_TAG_RE.sub("", summary).strip() or topic
        occ = int(tag_m.group(2)) if (tag_m and tag_m.group(2)) else 2
        sal = float(tag_m.group(3)) if (tag_m and tag_m.group(3)) else 0.55
        pseudo = {
            "rule_id": f"episodic_{ep_key or lp.get('id', '')}", "tool_name": tool_name,
            "error_type": error_type, "trigger_pattern": trigger, "avoidance_directive": directive, "occurrences": occ,
        }
        rel = _rule_relevance(pseudo, query, recall_results)
        if rel <= 0.0:
            continue
        created_iso = _epoch_to_iso(lp.get("created_at"), now)
        marker = build_avoidance_rem_marker({**pseudo, "verified": True, "created_at": created_iso, "mdl_roi_score": sal}, now=now)
        score = round(min(1.4, 0.52 + 0.50 * rel + 0.18 * float(marker["salience"])), 5)
        surfaced.append(_build_surfaced_entry(
            rule_id=pseudo["rule_id"], open_loop_id=lp.get("id"), tool_name=tool_name, error_type=error_type,
            trigger=trigger, directive=directive, topic=topic, created_iso=created_iso, score=score,
            marker=marker, occurrences=occ, persisted=True, verified=True,
        ))
    return surfaced


def persist_avoidance_to_episodic(
    *, query: str = "", recall_results: Sequence[Mapping[str, Any]] | None = None,
    rules: Sequence[Mapping[str, Any] | Any] | None = None, autopsy_engine: Any = None,
    memory_store: Any = None, min_occurrences: int = 2, now: datetime | None = None,
    max_persisted: int = 5, max_surfaced: int = 3,
) -> dict[str, Any]:
    """Persist eligible avoidance rules to episodic open-loops and surface matching entries."""
    if getattr(_STATE, "active", False):
        return {"persisted_count": 0, "persisted_loops": [], "surfaced_rules": [], "markers": [], "checked_rules": 0}
    _STATE.active = True
    try:
        ref_now = _utc_now(now)
        active_rules = _extract_active_rules(rules, autopsy_engine)
        episodic_mod = _load_episodic() if (memory_store is not None and hasattr(memory_store, "create_open_loop")) else None
        persisted_loops: list[dict[str, Any]] = []
        surfaced_rules: list[dict[str, Any]] = []
        markers: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        eff_min_occ = max(1, int(min_occurrences))

        for rule in active_rules:
            occ, verified = max(1, int(rule.get("occurrences") or 1)), bool(rule.get("verified"))
            source_kind = str(rule.get("source_kind") or "tool_error").strip().lower()
            if not (occ >= eff_min_occ or verified or source_kind == "user_correction"):
                continue
            marker = build_avoidance_rem_marker(rule, now=ref_now)
            ep_key = str(marker.get("episode_key") or "")
            if ep_key:
                seen_keys.add(ep_key.lower())
            markers.append(marker)
            tool_name = str(rule.get("tool_name") or "unknown_tool").strip()
            error_type = str(rule.get("error_type") or "ToolError").strip()
            trigger = str(rule.get("trigger_pattern") or "").replace("\\", "").strip()
            directive = str(rule.get("avoidance_directive") or "").strip()
            rule_id = str(rule.get("rule_id") or ep_key).strip()
            topic = f"Avoid {tool_name}/{error_type}: {trigger or error_type}"[:100]
            ctx_sum = f"{directive} [rem:{ep_key} occ={occ} sal={float(marker['salience']):.2f}]"[:240]
            open_loop_id: Any = None
            if episodic_mod is not None and len(persisted_loops) < max(1, int(max_persisted)):
                try:
                    lp = episodic_mod.create_open_loop(
                        memory_store, topic=topic, context_summary=ctx_sum,
                        source_type="user_chat" if source_kind == "user_correction" else "diary",
                        source_trust="user_explicit" if source_kind == "user_correction" else "system_observed",
                        priority=_compute_priority(rule, marker), now=ref_now.timestamp(), valence=-0.35,
                        unresolved_tension=round(min(1.0, 0.35 + 0.15 * min(occ, 4)), 3),
                        subvocal_seed=f"REM avoidance {rule_id}: {str(rule.get('check_assertion') or '')}"[:180],
                    )
                    open_loop_id = lp.get("id")
                    persisted_loops.append(lp)
                except Exception:
                    pass
            rel = _rule_relevance(rule, query, recall_results)
            if rel > 0.0:
                score = round(min(1.5, 0.55 + 0.55 * rel + 0.20 * float(marker["salience"])), 5)
                surfaced_rules.append(_build_surfaced_entry(
                    rule_id=rule_id, signature_id=str(rule.get("signature_id") or ""), open_loop_id=open_loop_id,
                    tool_name=tool_name, error_type=error_type, trigger=trigger, directive=directive,
                    check_assertion=str(rule.get("check_assertion") or ""), topic=topic, score=score,
                    created_iso=_epoch_to_iso(rule.get("last_seen_at") or rule.get("created_at"), ref_now),
                    marker=marker, occurrences=occ, persisted=False, verified=verified,
                ))

        surfaced_rules.extend(_load_persisted_avoidance_loops(memory_store, query, recall_results, seen_keys, now=ref_now))
        surfaced_rules.sort(key=_sort_key, reverse=True)
        return {
            "persisted_count": len(persisted_loops), "persisted_loops": persisted_loops,
            "surfaced_rules": surfaced_rules[: max(1, int(max_surfaced))],
            "markers": markers, "checked_rules": len(active_rules),
        }
    finally:
        _STATE.active = False


def merge_surfaced_avoidance(
    recall_results: Sequence[Mapping[str, Any]],
    surfaced_rules: Sequence[Mapping[str, Any]],
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Deduplicate and merge surfaced avoidance rules into ranked temporal recall results."""
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for item in (*surfaced_rules, *recall_results):
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("rule_id") or item.get("content_hash") or item.get("id") or "")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        merged.append(dict(item))
    merged.sort(key=_sort_key, reverse=True)
    return merged[: max(1, int(limit))]
