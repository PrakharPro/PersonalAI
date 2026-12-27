"""REM consolidation superseding hook for live temporal recall results."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.cognition import memory_consolidation

_SUPERSEDED_STATUSES: frozenset[str] = frozenset(
    {"superseded", "obsolete", "retracted", "debunked"}
)
_PRESERVED_FIELDS: tuple[str, ...] = (
    "cluster_size", "source_ids", "rem_boost", "base_score", "score",
    "causal", "causal_summary", "unique_signals",
    "rem_marker", "rem_consolidated", "rem_salience", "rem_freshness",
)
_RANKING_FIELDS: tuple[str, ...] = (
    "score", "base_score", "rem_boost", "cluster_size", "source_ids",
    "rem_marker", "rem_consolidated", "rem_salience", "rem_freshness",
)


def _check_supersede_mapping(data: Mapping[str, Any]) -> tuple[bool, str]:
    if bool(data.get("superseded")):
        return True, str(data.get("supersede_reason") or "").strip() or "explicit_superseded_state"
    superseded_by = data.get("superseded_by")
    if superseded_by is not None and str(superseded_by).strip() != "":
        return True, str(data.get("supersede_reason") or "").strip() or "superseded_by_reference"
    status = str(data.get("status") or "").strip().lower()
    if status in _SUPERSEDED_STATUSES:
        return True, f"status:{status}"
    return False, ""


def _is_explicitly_superseded(record: Mapping[str, Any]) -> tuple[bool, str]:
    flagged, reason = _check_supersede_mapping(record)
    if flagged:
        return True, reason
    metadata = record.get("metadata")
    if isinstance(metadata, Mapping):
        flagged, reason = _check_supersede_mapping(metadata)
        if flagged:
            return True, reason
    marker = record.get("rem_marker")
    if isinstance(marker, Mapping) and bool(marker.get("superseded")):
        return True, "rem_marker_superseded"
    return False, ""


def _has_non_int_id(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int)):
        return False
    text = str(value).strip()
    if not text:
        return False
    try:
        int(text)
        return False
    except ValueError:
        return True


def _normalize_utc(now: datetime | None) -> datetime | None:
    if now is None:
        return None
    return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)


def _restore_prior_fields(out: dict[str, Any], snap: Mapping[str, Any]) -> dict[str, Any]:
    prior_cluster_size = int(snap.get("cluster_size") or 1)
    has_prior_ranking = ("rem_boost" in snap) or ("base_score" in snap)
    if int(out.get("cluster_size") or 1) > 1 or not (prior_cluster_size > 1 or has_prior_ranking):
        return out
    for key in _RANKING_FIELDS:
        if key in snap:
            out[key] = snap[key]
    if snap.get("causal_summary") and (prior_cluster_size > 1 or not out.get("causal_summary")):
        out["causal_summary"] = snap["causal_summary"]
    prior_causal = snap.get("causal")
    if isinstance(prior_causal, Mapping) and any(str(v or "").strip() for v in prior_causal.values()):
        cur_causal = out.get("causal")
        if prior_cluster_size > 1 or not isinstance(cur_causal, Mapping) or not any(str(v or "").strip() for v in cur_causal.values()):
            out["causal"] = dict(prior_causal)
    prior_signals = snap.get("unique_signals")
    if isinstance(prior_signals, Sequence) and not isinstance(prior_signals, (str, bytes)) and prior_signals:
        if not out.get("unique_signals"):
            out["unique_signals"] = list(prior_signals)
    return out


def filter_superseded_memories(
    memories: Sequence[Mapping[str, Any]],
    *,
    workspace_root: Path | str | None = None,
    include_superseded: bool = False,
    similarity_threshold: float = 0.55,
    now: datetime | None = None,
    belief_graph: Any = None,
    belief_db_path: Path | str | None = None,
    belief_topic: str = "",
) -> list[dict[str, Any]]:
    """Filter stale, debunked, or superseded memories via REM consolidation state."""
    if not memories:
        return []

    pre_superseded: list[dict[str, Any]] = []
    passthrough_active: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    prior_by_id: dict[Any, dict[str, Any]] = {}
    superseded_ids: set[Any] = set()

    for raw in memories:
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        rec_id = item.get("id")
        flagged, reason = _is_explicitly_superseded(item)
        if flagged:
            item.update(
                superseded=True,
                supersede_reason=reason,
                rem_consolidated=False,
                rem_salience=0.0,
                rem_freshness=0.0,
            )
            pre_superseded.append(item)
            if rec_id is not None:
                superseded_ids.add(rec_id)
        elif _has_non_int_id(rec_id):
            passthrough_active.append(item)
        else:
            if rec_id is not None:
                prior_by_id[rec_id] = {k: item[k] for k in _PRESERVED_FIELDS if k in item}
            candidates.append(item)

    if candidates:
        report = memory_consolidation.consolidate_and_supersede(
            candidates,
            workspace_root=workspace_root,
            similarity_threshold=similarity_threshold,
            include_superseded=include_superseded,
            now=_normalize_utc(now),
            belief_graph=belief_graph,
            belief_db_path=belief_db_path,
            belief_topic=belief_topic,
        )
    else:
        report = {"active": [], "superseded": [], "records": []}

    reported_superseded = list(report.get("superseded") or ())
    for rec in reported_superseded:
        if isinstance(rec, Mapping) and rec.get("id") is not None:
            superseded_ids.add(rec["id"])

    raw_active = report["active"] if "active" in report else (report.get("records") or ())
    for rec in raw_active:
        supersedes = rec.get("supersedes") if isinstance(rec, Mapping) else None
        if isinstance(supersedes, Sequence) and not isinstance(supersedes, (str, bytes)):
            superseded_ids.update(sid for sid in supersedes if sid is not None)

    active_records: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for rec in raw_active:
        if not isinstance(rec, Mapping):
            continue
        out = dict(rec)
        rec_id = out.get("id")
        if bool(out.get("superseded")) or out.get("superseded_by") or (rec_id is not None and rec_id in superseded_ids):
            continue
        if rec_id is not None and rec_id in prior_by_id:
            out = _restore_prior_fields(out, prior_by_id[rec_id])
        if rec_id is not None:
            seen_ids.add(rec_id)
        active_records.append(out)

    for item in passthrough_active:
        rec_id = item.get("id")
        if rec_id is not None and (rec_id in superseded_ids or rec_id in seen_ids):
            continue
        if rec_id is not None:
            seen_ids.add(rec_id)
        active_records.append(item)

    if not include_superseded:
        return active_records

    combined = list(active_records)
    for rec in (*reported_superseded, *pre_superseded):
        if not isinstance(rec, Mapping):
            continue
        rec_id = rec.get("id")
        if rec_id is not None:
            if rec_id in seen_ids:
                continue
            seen_ids.add(rec_id)
        combined.append(dict(rec))
    return combined
