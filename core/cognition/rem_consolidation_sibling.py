"""REM consolidation marker builder, episode clustering, and BeliefGraph evidence persistence."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import hashlib
from pathlib import Path
from typing import Any

from core.belief_graph import BeliefGraph, DEFAULT_BELIEF_DB_PATH

DEFAULT_REM_HALF_LIFE_HOURS: float = 48.0


def _parse_ts(raw: Any) -> datetime:
    text = str(raw or "").strip()
    if not text:
        return datetime.fromtimestamp(0.0, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except ValueError:
        return datetime.fromtimestamp(0.0, tz=timezone.utc)


def _compute_freshness(ts: datetime, now: datetime, half_life_hours: float) -> float:
    age_hours = max(0.0, (now - ts).total_seconds() / 3600.0)
    return round(0.5 ** (age_hours / max(1.0, float(half_life_hours))), 5)


def _sort_key(r: Mapping[str, Any]) -> tuple[float, datetime, int]:
    return (float(r.get("score") or 0.0), _parse_ts(r.get("created_at")), int(r.get("id") or 0))


def _seq_count(val: Any, fallback: Any) -> int:
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
        return len(val)
    return int(fallback or 0)


def build_rem_marker(
    record: Mapping[str, Any],
    *,
    now: datetime | None = None,
    half_life_hours: float = DEFAULT_REM_HALF_LIFE_HOURS,
) -> dict[str, Any]:
    """Build a normalized REM consolidation marker for a recall or episode record."""
    ref_now = now if now is not None else datetime.now(timezone.utc)
    ref_now = ref_now.replace(tzinfo=timezone.utc) if ref_now.tzinfo is None else ref_now.astimezone(timezone.utc)
    superseded = bool(record.get("superseded"))
    raw_existing = record.get("rem_marker")
    existing = raw_existing if isinstance(raw_existing, Mapping) else {}

    cluster_size = max(1, int(record.get("cluster_size") or existing.get("cluster_size") or 1))
    supersedes_count = _seq_count(record.get("supersedes"), existing.get("supersedes_count"))
    signals_count = _seq_count(record.get("unique_signals"), existing.get("signals_count"))
    causal = record.get("causal") if isinstance(record.get("causal"), Mapping) else {}
    causal_slots = sum(1 for k in ("symptom", "root_cause", "fix") if str(causal.get(k) or "").strip())

    consolidated_at_raw = str(
        record.get("rem_consolidated_at") or existing.get("consolidated_at") or record.get("created_at") or ""
    ).strip()
    ts = _parse_ts(consolidated_at_raw)
    if ts.timestamp() == 0.0:
        age_hours, freshness = float(half_life_hours), 0.5
    else:
        age_hours = max(0.0, (ref_now - ts).total_seconds() / 3600.0)
        freshness = _compute_freshness(ts, ref_now, half_life_hours)

    explicit_consolidated = bool(record.get("rem_consolidated") or existing.get("consolidated"))
    consolidated = (not superseded) and (
        explicit_consolidated or cluster_size > 1 or causal_slots >= 2 or supersedes_count > 0
        or bool(str(record.get("causal_summary") or "").strip())
    )

    if superseded:
        salience = 0.0
    else:
        computed = min(
            1.0,
            min(0.30, 0.10 * (cluster_size - 1))
            + min(0.36, 0.12 * causal_slots) + (0.08 if causal_slots == 3 else 0.0)
            + min(0.18, 0.09 * supersedes_count)
            + min(0.12, 0.04 * signals_count),
        )
        if explicit_consolidated and computed < 0.35:
            computed = 0.35
        explicit_sal = record.get("rem_salience")
        if explicit_sal is None:
            explicit_sal = existing.get("salience")
        try:
            sal_val = float(explicit_sal) if explicit_sal is not None and not isinstance(explicit_sal, bool) else 0.0
        except (TypeError, ValueError):
            sal_val = 0.0
        salience = round(min(1.0, max(0.0, max(computed, min(1.0, max(0.0, sal_val))))), 5)

    stale = bool(superseded or (not consolidated and age_hours >= float(half_life_hours) * 2.0))
    digest_src = f"{record.get('id', '')}|{record.get('source_ids', '')}|{record.get('causal_summary', '')}|{str(record.get('content', ''))[:160]}"
    episode_key = hashlib.sha256(digest_src.encode("utf-8", errors="replace")).hexdigest()[:12]
    return {
        "consolidated": consolidated, "salience": salience, "freshness": 0.0 if superseded else freshness,
        "stale": stale, "consolidated_at": consolidated_at_raw, "episode_key": episode_key,
        "cluster_size": cluster_size, "causal_slots": causal_slots,
        "supersedes_count": supersedes_count, "signals_count": signals_count,
    }


def extract_rem_marker(
    record: Mapping[str, Any], *, now: datetime | None = None, half_life_hours: float = DEFAULT_REM_HALF_LIFE_HOURS
) -> dict[str, Any]:
    """Extract and normalize a REM consolidation marker from a record."""
    return build_rem_marker(record, now=now, half_life_hours=half_life_hours)


def record_evidence(
    *,
    topic: str,
    statement: str = "",
    hypothesis_id: str = "",
    polarity: str = "support",
    summary: str = "",
    weight: float = 0.5,
    source: str = "rem_consolidation",
    is_falsifier: bool = False,
    belief_graph: BeliefGraph | None = None,
    db_path: Path | str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist support/refute evidence to BeliefGraph, reusing matching hypotheses when present."""
    graph = belief_graph if belief_graph is not None else BeliefGraph(db_path=db_path or DEFAULT_BELIEF_DB_PATH)
    clean_topic = " ".join(str(topic or "").split()).strip() or "rem_consolidation"
    clean_stmt = str(statement or "").strip()
    clean_summary = str(summary or "").strip() or clean_stmt
    if not clean_summary:
        raise ValueError("Evidence summary or statement must not be empty.")

    eff_stmt = clean_stmt or clean_summary
    norm_stmt = " ".join(eff_stmt.split()).lower()
    hid = str(hypothesis_id or "").strip()
    if hid:
        if graph.get_hypothesis(hid) is None:
            graph.add_hypothesis(clean_topic, eff_stmt, hypothesis_id=hid, metadata=metadata)
    else:
        existing = graph.rank_hypotheses(clean_topic, include_disproven=True, limit=50)
        matched = next((h for h in existing if " ".join(h.statement.split()).lower() == norm_stmt), None)
        hid = matched.id if matched is not None else graph.add_hypothesis(clean_topic, eff_stmt, metadata=metadata).id

    updated = graph.record_evidence(
        hid, polarity=polarity, summary=clean_summary, weight=weight, source=source, is_falsifier=is_falsifier
    )
    return {
        "ok": True, "hypothesis_id": updated.id, "topic": updated.topic,
        "polarity": str(polarity).strip().lower(), "status": updated.status,
        "confidence": updated.confidence, "support_count": updated.support_count,
        "refute_count": updated.refute_count, "net_evidence": updated.net_evidence,
        "hypothesis": updated.to_dict(),
    }


def _persist_consolidation_evidence(
    active_out: Sequence[Mapping[str, Any]],
    superseded_out: Sequence[Mapping[str, Any]],
    *,
    belief_graph: BeliefGraph,
    belief_topic: str,
) -> list[dict[str, Any]]:
    updates: list[dict[str, Any]] = []
    topic = " ".join(str(belief_topic or "").split()).strip() or "rem_consolidation"
    for rec in active_out:
        marker = rec.get("rem_marker") if isinstance(rec.get("rem_marker"), Mapping) else {}
        if not bool(marker.get("consolidated")):
            continue
        salience = float(marker.get("salience") or 0.0)
        stmt = str(rec.get("causal_summary") or rec.get("content") or "").strip()[:240]
        if not stmt:
            continue
        updates.append(record_evidence(
            topic=topic, statement=stmt, polarity="support",
            summary=f"REM consolidated cluster (size={marker.get('cluster_size', 1)}, causal_slots={marker.get('causal_slots', 0)}, salience={salience:.2f}).",
            weight=round(max(0.25, min(0.95, 0.30 + 0.50 * salience)), 4),
            source="rem_consolidation", belief_graph=belief_graph,
            metadata={"episode_key": str(marker.get("episode_key") or ""), "record_id": rec.get("id")},
        ))
    for rec in superseded_out:
        marker = rec.get("rem_marker") if isinstance(rec.get("rem_marker"), Mapping) else {}
        reason = str(rec.get("supersede_reason") or "superseded").strip()
        is_missing = reason == "missing_disk_path"
        stmt = str(rec.get("content") or "").strip()[:240]
        if not stmt:
            continue
        updates.append(record_evidence(
            topic=topic, statement=stmt, polarity="refute",
            summary=f"REM superseded record ({reason}).",
            weight=0.9 if is_missing else 0.65, source="rem_consolidation",
            is_falsifier=is_missing, belief_graph=belief_graph,
            metadata={"episode_key": str(marker.get("episode_key") or ""), "record_id": rec.get("id"), "supersede_reason": reason},
        ))
    return updates


def _cluster_and_compress(
    active_items: list[dict[str, Any]],
    *,
    similarity_threshold: float,
    extract_causal: Callable[[Sequence[str]], tuple[dict[str, str], str]],
    extract_unique_signals: Callable[[str, Sequence[str]], list[str]],
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    ordered = sorted(active_items, key=_sort_key, reverse=True)
    clusters: list[list[dict[str, Any]]] = []
    for item in ordered:
        best_idx, best_sim = -1, -1.0
        item_toks: set[str] = item["_tokens"]
        item_claims, item_paths = set(item["_claims"].keys()), item["_paths"]
        item_kind = str(item.get("kind") or "")
        for idx, cluster in enumerate(clusters):
            leader = cluster[0]
            union = len(item_toks | leader["_tokens"])
            sim = (len(item_toks & leader["_tokens"]) / union) if union else 0.0
            shared = item_kind == str(leader.get("kind") or "") and bool(
                (item_claims & set(leader["_claims"].keys())) or (item_paths & leader["_paths"])
            )
            if (sim >= similarity_threshold or (shared and sim >= 0.35)) and sim > best_sim:
                best_sim, best_idx = sim, idx
        if best_idx >= 0:
            clusters[best_idx].append(item)
        else:
            clusters.append([item])

    results: list[dict[str, Any]] = []
    merged, compressed = 0, 0
    for cluster in clusters:
        leader = cluster[0]
        if len(cluster) > 1:
            merged += 1
            compressed += len(cluster) - 1
        chrono = sorted(cluster, key=lambda r: (_parse_ts(r.get("created_at")), int(r.get("id") or 0)))
        causal, summary = extract_causal([str(r.get("content") or "") for r in chrono])
        signals = extract_unique_signals(
            str(leader.get("content") or ""),
            [str(r.get("content") or "") for r in chrono if r is not leader],
        )
        out = {k: v for k, v in leader.items() if not k.startswith("_")}
        out.update(
            cluster_size=len(cluster),
            source_ids=[r.get("id") for r in chrono if r.get("id") is not None],
            causal=causal, causal_summary=summary, unique_signals=signals,
        )
        if len(cluster) > 1 and "score" in out:
            out["score"] = round(min(1.0, float(out["score"] or 0.0) + min(0.08, 0.02 * (len(cluster) - 1))), 5)
        marker = build_rem_marker(out, now=now)
        out.update(
            rem_marker=marker, rem_consolidated=marker["consolidated"],
            rem_salience=marker["salience"], rem_freshness=marker["freshness"],
        )
        results.append(out)
    results.sort(key=_sort_key, reverse=True)
    return results, merged, compressed


def consolidate_and_supersede(
    records: Sequence[Mapping[str, Any]],
    *,
    workspace_root: Path | str | None = None,
    similarity_threshold: float = 0.55,
    include_superseded: bool = False,
    now: datetime | None = None,
    belief_graph: BeliefGraph | None = None,
    belief_db_path: Path | str | None = None,
    belief_topic: str = "",
) -> dict[str, Any]:
    """Cluster duplicate episodes into causal tuples and supersede stale/conflicting facts."""
    from core.cognition import memory_consolidation as _mc

    root = Path(workspace_root) if workspace_root is not None else None
    if not records:
        empty: dict[str, Any] = {
            "active": [], "superseded": [], "records": [],
            "stats": {
                "input_count": 0, "active_count": 0, "superseded_count": 0,
                "stale_path_count": 0, "contradiction_count": 0,
                "clusters_merged": 0, "duplicates_compressed": 0,
            },
        }
        if belief_graph is not None or belief_db_path is not None:
            empty["belief_updates"] = []
        return empty

    working: list[dict[str, Any]] = []
    stale_count = 0
    for rec in records:
        item = dict(rec)
        content = str(item.get("content") or "")
        stale_paths = _mc._find_stale_paths(content, root)
        item.update(
            superseded=bool(stale_paths), superseded_by=None,
            supersede_reason="missing_disk_path" if stale_paths else "",
            stale_paths=stale_paths, supersedes=[],
            _tokens=_mc._sig_tokens(content), _claims=_mc._extract_claims(content),
            _paths={p for p, _cue in _mc._extract_local_paths(content)},
        )
        if stale_paths:
            stale_count += 1
        working.append(item)

    contradictions = _mc._apply_contradiction_superseding(working)
    active_raw = [i for i in working if not i["superseded"]]
    superseded_out: list[dict[str, Any]] = []
    for i in working:
        if i["superseded"]:
            rec_out = {k: v for k, v in i.items() if not k.startswith("_")}
            marker = build_rem_marker(rec_out, now=now)
            rec_out.update(rem_marker=marker, rem_consolidated=False, rem_salience=0.0, rem_freshness=0.0)
            superseded_out.append(rec_out)

    active_out, merged, compressed = _cluster_and_compress(
        active_raw, similarity_threshold=similarity_threshold,
        extract_causal=_mc._extract_causal, extract_unique_signals=_mc._extract_unique_signals, now=now,
    )
    result: dict[str, Any] = {
        "active": active_out, "superseded": superseded_out,
        "records": [*active_out, *superseded_out] if include_superseded else list(active_out),
        "stats": {
            "input_count": len(records), "active_count": len(active_out),
            "superseded_count": len(superseded_out), "stale_path_count": stale_count,
            "contradiction_count": contradictions, "clusters_merged": merged,
            "duplicates_compressed": compressed,
        },
    }
    if belief_graph is not None or belief_db_path is not None:
        graph = belief_graph if belief_graph is not None else BeliefGraph(db_path=belief_db_path or DEFAULT_BELIEF_DB_PATH)
        result["belief_updates"] = _persist_consolidation_evidence(
            active_out, superseded_out, belief_graph=graph, belief_topic=belief_topic
        )
    return result
