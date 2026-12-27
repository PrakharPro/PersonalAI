"""Synapse hook linking TemporalRecallEngine context traces into FailureAutopsyEngine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import logging
import re
import threading
from typing import Any

from core.recall import DEFAULT_RECALL_DB_PATH, TemporalRecallEngine

logger = logging.getLogger("kiri.synapses.recall_autopsy_hook")

_LOCK = threading.RLock()
_DEFAULT_RECALL_ENGINE: Any | None = None
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{2,48}")
_IGNORED_TOKENS = frozenset(
    {"error", "tool", "failed", "failure", "file", "line", "none", "true", "false", "unknown_tool", "toolerror"}
)


def _resolve_default_engine() -> Any | None:
    global _DEFAULT_RECALL_ENGINE
    with _LOCK:
        if _DEFAULT_RECALL_ENGINE is not None:
            return _DEFAULT_RECALL_ENGINE
        if DEFAULT_RECALL_DB_PATH.is_file():
            try:
                _DEFAULT_RECALL_ENGINE = TemporalRecallEngine(DEFAULT_RECALL_DB_PATH)
            except Exception as exc:
                logger.debug("Failed to open default recall DB: %s", exc)
                return None
        return _DEFAULT_RECALL_ENGINE


def _build_recall_query(
    tool_name: str,
    error_type: str,
    trigger_pattern: str,
    normalized_message: str,
) -> str:
    """Extract deduplicated high-signal search tokens (max 8) from failure signature fields."""
    candidates: list[str] = []
    trig = str(trigger_pattern or "").replace("\\", "").strip()
    if trig:
        candidates.append(trig)
    if tool_name and tool_name != "unknown_tool":
        candidates.append(tool_name)
    if error_type and error_type != "ToolError":
        candidates.append(error_type)
    candidates.extend(_TOKEN_RE.findall(str(normalized_message or "")))

    seen: set[str] = set()
    terms: list[str] = []
    for raw in candidates:
        tok = raw.strip()
        key = tok.lower()
        if not tok or key in seen or key in _IGNORED_TOKENS:
            continue
        seen.add(key)
        terms.append(tok)
        if len(terms) >= 8:
            break
    return " ".join(terms)


def _query_recall_engine(
    engine: Any,
    query: str,
    *,
    limit: int,
    since_hours: float,
) -> list[dict[str, Any]]:
    """Query a recall engine via query_context, retrieve_context, or search."""
    if callable(getattr(engine, "query_context", None)):
        raw = engine.query_context(query, limit=limit, since_hours=since_hours)
    elif callable(getattr(engine, "recall", None)):
        raw = engine.recall(query, limit=limit, since_hours=since_hours, consolidate=True)
    elif callable(getattr(engine, "retrieve", None)):
        raw = engine.retrieve(query, limit=limit, since_hours=since_hours, consolidate=True)
    elif callable(getattr(engine, "retrieve_context", None)):
        raw = engine.retrieve_context(query, limit=limit, since_hours=since_hours, consolidate=True)
    elif callable(getattr(engine, "search", None)):
        raw = engine.search(query, limit=limit, since_hours=since_hours)
    else:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _normalize_snapshot(item: Mapping[str, Any]) -> dict[str, Any]:
    snippet = str(item.get("snippet") or item.get("content") or "").strip()[:160]
    raw_id = item.get("id", item.get("snapshot_id"))
    score = item.get("score", 0.0)
    try:
        score_f = round(float(score), 4)
    except (TypeError, ValueError):
        score_f = 0.0
    return {
        "snapshot_id": raw_id,
        "kind": str(item.get("kind") or ""),
        "app_name": str(item.get("app_name") or ""),
        "window_title": str(item.get("window_title") or ""),
        "snippet": snippet,
        "created_at": str(item.get("created_at") or ""),
        "score": score_f,
    }


def attach_recall_to_autopsy(
    signature_fields: Mapping[str, Any],
    *,
    recall_engine: Any = None,
    limit: int = 3,
    since_hours: float = 168.0,
) -> dict[str, Any]:
    """Attach an indexed temporal recall trace to a failure signature payload."""
    sig_id = str(signature_fields.get("signature_id") or "")
    tool_name = str(signature_fields.get("tool_name") or "unknown_tool")
    error_type = str(signature_fields.get("error_type") or "ToolError")
    trigger_pattern = str(signature_fields.get("trigger_pattern") or "")
    normalized = str(signature_fields.get("normalized_message") or "")
    eff_limit = max(1, int(limit))
    query = _build_recall_query(tool_name, error_type, trigger_pattern, normalized)

    engine = recall_engine if recall_engine is not None else _resolve_default_engine()
    snapshots: list[dict[str, Any]] = []
    if engine is None:
        status = "no_engine"
    elif not query:
        status = "no_matches"
    else:
        try:
            hits = _query_recall_engine(engine, query, limit=eff_limit, since_hours=since_hours)
            snapshots = [_normalize_snapshot(item) for item in hits[:eff_limit]]
            status = "linked" if snapshots else "no_matches"
        except Exception as exc:
            logger.debug("Recall query failed during autopsy trace: %s", exc)
            status = "error"

    top_trigger_context = ""
    if snapshots:
        top = snapshots[0]
        label = top["app_name"] or top["window_title"] or top["kind"] or "recall"
        top_trigger_context = f"[{top['kind'] or 'context'}] {label}: {top['snippet']}"[:180]

    snap_ids = ",".join(str(s["snapshot_id"]) for s in snapshots)
    trace_src = f"{sig_id}|{query}|{snap_ids}"
    trace_id = hashlib.sha1(trace_src.encode("utf-8", errors="replace")).hexdigest()[:12]
    trace: dict[str, Any] = {
        "trace_id": trace_id,
        "signature_id": sig_id,
        "query": query,
        "matched_count": len(snapshots),
        "top_trigger_context": top_trigger_context,
        "snapshots": snapshots,
        "status": status,
    }
    inv_report = getattr(engine, "_last_invalidation_report", None)
    if isinstance(inv_report, Mapping) and "reason" in inv_report:
        trace["invalidation_reason"] = str(inv_report.get("reason") or "")
    return trace
