"""Synapse wiring REM memory consolidation markers into TemporalRecallEngine ranking."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from core.cognition import memory_consolidation

DEFAULT_REM_BOOST_WEIGHT: float = 0.35
DEFAULT_STALE_PENALTY: float = 0.25
DEFAULT_HALF_LIFE_HOURS: float = memory_consolidation.DEFAULT_REM_HALF_LIFE_HOURS

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "have", "what", "when",
        "where", "which", "would", "could", "should", "about", "into", "your", "please",
        "was", "were", "been", "being", "will", "just", "then", "than", "them", "they",
    }
)


def _tokenize_query(query: str) -> set[str]:
    return {
        tok
        for m in _TOKEN_RE.finditer(str(query or "").lower())
        if len(tok := m.group(0).strip("_")) >= 3 and tok not in _STOPWORDS
    }


def _query_alignment(record: Mapping[str, Any], query_tokens: set[str]) -> float:
    if not query_tokens:
        return 1.0
    parts = [str(record.get("content") or ""), str(record.get("causal_summary") or "")]
    signals = record.get("unique_signals")
    if isinstance(signals, Sequence) and not isinstance(signals, (str, bytes)):
        parts.extend(str(s) for s in signals)
    rec_tokens = _tokenize_query(" ".join(parts))
    overlap = len(query_tokens & rec_tokens) / len(query_tokens)
    return 0.65 + 0.35 * overlap


def _score_with_rem_marker(
    record: Mapping[str, Any],
    marker: Mapping[str, Any],
    query_tokens: set[str],
    *,
    boost_weight: float,
    stale_penalty: float,
) -> tuple[float, float]:
    base_score = float(record.get("score") or 0.0)
    if bool(record.get("superseded")):
        adjusted = max(0.0, base_score - stale_penalty)
    elif bool(marker.get("consolidated")):
        salience = float(marker.get("salience") or 0.0)
        freshness = float(marker.get("freshness") or 0.0)
        causal_slots = int(marker.get("causal_slots") or 0)
        alignment = _query_alignment(record, query_tokens)
        boost = boost_weight * salience * (0.40 + 0.60 * freshness) * alignment
        if causal_slots >= 2:
            boost += 0.04 * causal_slots
        adjusted = min(1.5, base_score + boost)
    else:
        freshness = float(marker.get("freshness") or 0.0)
        if bool(marker.get("stale")) or freshness < 0.25:
            decay = (
                stale_penalty * (1.0 - min(1.0, freshness / 0.25))
                if freshness < 0.25
                else stale_penalty * 0.5
            )
            adjusted = max(0.0, base_score - decay)
        else:
            adjusted = base_score
    adjusted = round(adjusted, 5)
    delta = round(adjusted - base_score, 5)
    return adjusted, delta


def surface_consolidated_recall(
    candidates: Sequence[Mapping[str, Any]],
    *,
    query: str = "",
    workspace_root: Path | str | None = None,
    include_superseded: bool = False,
    similarity_threshold: float = 0.55,
    boost_weight: float = DEFAULT_REM_BOOST_WEIGHT,
    stale_penalty: float = DEFAULT_STALE_PENALTY,
    half_life_hours: float = DEFAULT_HALF_LIFE_HOURS,
    now: datetime | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Consolidate recall candidates with REM markers and rerank before final recall."""
    if not candidates:
        return []
    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    else:
        ref_now = ref_now.astimezone(timezone.utc)

    report = memory_consolidation.consolidate_and_supersede(
        candidates,
        workspace_root=workspace_root,
        similarity_threshold=similarity_threshold,
        include_superseded=include_superseded,
        now=ref_now,
    )
    query_tokens = _tokenize_query(query)
    reranked: list[dict[str, Any]] = []
    for rec in report["records"]:
        item = dict(rec)
        marker = memory_consolidation.extract_rem_marker(
            item,
            now=ref_now,
            half_life_hours=half_life_hours,
        )
        base_score = round(float(item.get("score") or 0.0), 5)
        new_score, delta = _score_with_rem_marker(
            item,
            marker,
            query_tokens,
            boost_weight=boost_weight,
            stale_penalty=stale_penalty,
        )
        item["base_score"] = base_score
        item["score"] = new_score
        item["rem_boost"] = delta
        item["rem_marker"] = marker
        item["rem_consolidated"] = bool(marker["consolidated"])
        item["rem_salience"] = float(marker["salience"])
        item["rem_freshness"] = float(marker["freshness"])
        reranked.append(item)

    reranked.sort(
        key=lambda r: (
            float(r["score"]),
            1 if r["rem_consolidated"] else 0,
            float(r["rem_salience"]),
            str(r.get("created_at") or ""),
            int(r.get("id") or 0),
        ),
        reverse=True,
    )
    if limit is not None:
        return reranked[: max(1, int(limit))]
    return reranked
