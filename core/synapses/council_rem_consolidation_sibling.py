"""REM consolidation sibling for Council decisions and stale-claim superseding.

Converts CouncilEngine deliberation and stress-test verdicts (plus prior history)
into normalized claim records, routes them through
``core.cognition.memory_consolidation.consolidate_and_supersede()``, builds
directed causal REM edges, and propagates superseding links to memory/belief stores.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import logging
from pathlib import Path
import time
from typing import Any

from core.cognition import memory_consolidation

logger = logging.getLogger("kiri.synapses.council_rem_consolidation")

_MAX_CONTENT_CHARS = 900
_MIN_CLAIM_CHARS = 3


def _iso_utc(raw: Any, *, fallback_ts: float | None = None) -> str:
    if isinstance(raw, datetime):
        return (raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return datetime.fromtimestamp(float(raw), tz=timezone.utc).isoformat()
    text = str(raw or "").strip()
    if text:
        try:
            return datetime.fromtimestamp(float(text), tz=timezone.utc).isoformat()
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    return datetime.fromtimestamp(float(fallback_ts) if fallback_ts is not None else time.time(), tz=timezone.utc).isoformat()


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _derive_verdict_label(verdict: Mapping[str, Any]) -> str:
    explicit = str(verdict.get("verdict") or "").strip().lower()
    if explicit:
        return explicit
    if bool(verdict.get("claim_gated")):
        return "gated"
    try:
        score = int(verdict.get("agreement_score", 70))
    except (TypeError, ValueError):
        score = 70
    return "approved" if score >= 70 else ("caution" if score >= 45 else "contested")


def _emit_rem_event(bus: Any, topic: str, payload: dict[str, Any]) -> None:
    if bus is None:
        return
    try:
        from core.bus import Event, Priority

        bus.emit_nowait(Event(topic=topic, payload=payload, source="council_rem_consolidation_sibling", priority=Priority.LOW))
    except Exception as exc:
        logger.debug("Council REM event emission skipped (%s): %s", topic, exc)


def _extract_entry_claims(entry: Mapping[str, Any], *, is_current: bool) -> list[dict[str, Any]]:
    council_id = str(entry.get("id") or ("current" if is_current else "history")).strip()
    created_at = _iso_utc(entry.get("created_at"))
    topic = str(entry.get("question") or entry.get("title") or entry.get("slug") or "council_decision").strip()
    mem_id = _safe_int(entry.get("memory_id"))
    verdict_label = _derive_verdict_label(entry)
    try:
        agreement = max(0.0, min(100.0, float(entry.get("agreement_score", 70.0))))
    except (TypeError, ValueError):
        agreement = 70.0
    base_score = round(min(1.0, max(0.15, (agreement / 100.0) + (0.04 if is_current else 0.0))), 4)
    items: list[dict[str, Any]] = []

    def _push(kind: str, content: str, *, seat_id: str = "", score: float = base_score) -> None:
        clean = " ".join(str(content or "").split()).strip()
        if len(clean) >= _MIN_CLAIM_CHARS:
            items.append({
                "council_id": council_id, "topic": topic, "kind": kind, "seat_id": seat_id,
                "verdict": verdict_label, "content": clean[:_MAX_CONTENT_CHARS],
                "created_at": created_at, "score": score, "is_current": is_current, "memory_id": mem_id,
            })

    if consensus_md := str(entry.get("consensus_md") or "").strip():
        _push("council_consensus", consensus_md, seat_id="chair", score=min(1.0, base_score + 0.05))
    for agr in entry.get("key_agreements") or ():
        _push("council_agreement", str(agr), seat_id="chair", score=base_score)
    for seat in entry.get("seat_outputs") or ():
        if isinstance(seat, Mapping):
            sid = str(seat.get("seat_id") or seat.get("name") or "seat").strip()
            _push("council_seat_claim", str(seat.get("proposal") or ""), seat_id=sid, score=round(base_score * 0.92, 4))
    for ca in entry.get("counter_arguments") or ():
        if isinstance(ca, Mapping):
            sid = str(ca.get("seat_id") or "skeptic").strip()
            sev = str(ca.get("severity") or "medium").strip().lower()
            arg = str(ca.get("argument") or "").strip()
            mit = str(ca.get("mitigation") or "").strip()
            boost = 0.08 if sev == "high" else (0.04 if sev == "medium" else 0.0)
            _push("council_counter_argument", f"{arg} Fix: {mit}".strip() if mit else arg, seat_id=sid, score=min(1.0, round(0.55 + boost, 4)))
    for dissent in entry.get("dissent_and_risks") or ():
        _push("council_dissent", str(dissent), seat_id="skeptic", score=round(base_score * 0.85, 4))
    return items


def extract_council_claim_records(
    verdict: Mapping[str, Any], *, prior_history: Sequence[Mapping[str, Any]] | None = None, max_history: int = 25
) -> list[dict[str, Any]]:
    """Convert prior council history and current verdict into monotonic claim records."""
    cap = max(0, int(max_history))
    current_id = str(verdict.get("id") or "").strip()
    raw_claims: list[dict[str, Any]] = []
    if prior_history and cap > 0:
        for hist in list(prior_history)[-cap:]:
            if isinstance(hist, Mapping) and (not current_id or str(hist.get("id") or "").strip() != current_id):
                raw_claims.extend(_extract_entry_claims(hist, is_current=False))
    if isinstance(verdict, Mapping) and verdict:
        raw_claims.extend(_extract_entry_claims(verdict, is_current=True))

    seen: set[tuple[str, str, str, str]] = set()
    records: list[dict[str, Any]] = []
    for item in raw_claims:
        key = (item["council_id"], item["kind"], item["seat_id"], item["content"].lower())
        if key not in seen:
            seen.add(key)
            item["id"] = len(records) + 1
            records.append(item)
    return records


def build_causal_rem_edges(
    active_records: Sequence[Mapping[str, Any]], superseded_records: Sequence[Mapping[str, Any]], *, topic: str = ""
) -> list[dict[str, Any]]:
    """Build directed causal REM edges linking superseding, causal slots, and compressions."""
    edges: list[dict[str, Any]] = []
    default_leader = active_records[0].get("id") if active_records else None
    for sup in superseded_records:
        reason = str(sup.get("supersede_reason") or "superseded").strip()
        edges.append({
            "relation": "supersedes", "topic": topic or str(sup.get("topic") or ""),
            "from_id": sup.get("superseded_by") if sup.get("superseded_by") is not None else default_leader,
            "to_id": sup.get("id"), "reason": reason,
            "conflict_subject": str(sup.get("conflict_subject") or ""),
            "stale_paths": list(sup.get("stale_paths") or ()),
            "weight": 0.95 if reason == "claim_verifier_falsified" else (0.9 if reason == "missing_disk_path" else 0.78),
        })

    for act in active_records:
        act_id, act_topic = act.get("id"), topic or str(act.get("topic") or "")
        marker = act.get("rem_marker") if isinstance(act.get("rem_marker"), Mapping) else {}
        ep_key, salience, cluster_size = str(marker.get("episode_key") or ""), float(marker.get("salience") or 0.0), int(act.get("cluster_size") or 1)
        causal = act.get("causal") if isinstance(act.get("causal"), Mapping) else {}
        sym, cause, fix = str(causal.get("symptom") or "").strip(), str(causal.get("root_cause") or "").strip(), str(causal.get("fix") or "").strip()
        if sym and cause:
            edges.append({"relation": "symptom_to_cause", "topic": act_topic, "from_id": act_id, "to_id": act_id, "source_text": sym[:180], "target_text": cause[:180], "episode_key": ep_key, "salience": salience, "cluster_size": cluster_size})
        if cause and fix:
            edges.append({"relation": "cause_to_fix", "topic": act_topic, "from_id": act_id, "to_id": act_id, "source_text": cause[:180], "target_text": fix[:180], "episode_key": ep_key, "salience": salience, "cluster_size": cluster_size})
        if cluster_size > 1:
            for src_id in act.get("source_ids") or ():
                if src_id is not None and src_id != act_id:
                    edges.append({"relation": "compresses", "topic": act_topic, "from_id": act_id, "to_id": src_id, "episode_key": ep_key, "salience": salience, "cluster_size": cluster_size})
    return edges


def _propagate_memory_store(memory_store: Any, superseded: Sequence[Mapping[str, Any]], by_id: Mapping[Any, Mapping[str, Any]]) -> int:
    if memory_store is None or not hasattr(memory_store, "supersede_memory"):
        return 0
    propagated = 0
    for rec in superseded:
        old_mid = _safe_int(rec.get("memory_id"))
        winner = by_id.get(rec.get("superseded_by"))
        new_mid = _safe_int(winner.get("memory_id")) if isinstance(winner, Mapping) else None
        if old_mid is None or new_mid is None or new_mid == old_mid:
            continue
        try:
            memory_store.supersede_memory(old_mid, new_mid)
            propagated += 1
        except Exception as exc:
            logger.debug("memory_store.supersede_memory(%s, %s) failed: %s", old_mid, new_mid, exc)
    return propagated


def supersede_stale_claims(
    records: Sequence[Mapping[str, Any]],
    *,
    workspace_root: Path | str | None = None,
    similarity_threshold: float = 0.55,
    include_superseded: bool = True,
    now: datetime | None = None,
    belief_graph: Any = None,
    belief_db_path: Path | str | None = None,
    belief_topic: str = "",
    memory_store: Any = None,
) -> dict[str, Any]:
    """Run REM consolidation and stale-claim superseding over claim records."""
    normalized: list[dict[str, Any]] = []
    for idx, rec in enumerate(records or (), start=1):
        if isinstance(rec, Mapping):
            item = dict(rec)
            rid = _safe_int(item.get("id"))
            item["id"] = rid if rid is not None else idx
            item["created_at"] = _iso_utc(item.get("created_at"), fallback_ts=time.time() - (len(records) - idx))
            normalized.append(item)

    res = memory_consolidation.supersede_stale_claims(
        normalized, workspace_root=workspace_root, similarity_threshold=similarity_threshold,
        now=now, belief_graph=belief_graph, belief_db_path=belief_db_path, belief_topic=belief_topic,
    )
    active, superseded = list(res.get("active") or ()), list(res.get("superseded") or ())
    stats = dict(res.get("stats") or {})
    by_id = {r.get("id"): r for r in (*active, *superseded) if r.get("id") is not None}
    mem_superseded = _propagate_memory_store(memory_store, superseded, by_id)
    causal_edges = build_causal_rem_edges(active, superseded, topic=belief_topic)
    sal_vals = [float(r.get("rem_salience") or 0.0) for r in active]
    out: dict[str, Any] = {
        "ok": True, "active": active, "superseded": superseded,
        "records": [*active, *superseded] if include_superseded else list(active),
        "causal_edges": causal_edges, "stats": stats,
        "rem_summary": {
            "active_count": len(active), "superseded_count": len(superseded),
            "stale_path_count": int(stats.get("stale_path_count", 0)),
            "contradiction_count": int(stats.get("contradiction_count", 0)),
            "clusters_merged": int(stats.get("clusters_merged", 0)),
            "duplicates_compressed": int(stats.get("duplicates_compressed", 0)),
            "causal_edge_count": len(causal_edges),
            "superseded_ids": [r.get("id") for r in superseded if r.get("id") is not None],
            "mean_salience": round(sum(sal_vals) / len(sal_vals), 4) if sal_vals else 0.0,
            "memory_store_superseded": mem_superseded,
        },
    }
    if "belief_updates" in res:
        out["belief_updates"] = list(res["belief_updates"])
    return out


class CouncilRemConsolidationSibling:
    """Tracks counters and runs REM consolidation on Council decisions."""

    def __init__(self) -> None:
        self.total_runs = 0
        self.total_claims_processed = 0
        self.total_superseded = 0
        self.total_causal_edges = 0
        self.last_report: dict[str, Any] | None = None

    def consolidate(
        self, verdict: Mapping[str, Any], *, prior_history: Sequence[Mapping[str, Any]] | None = None,
        workspace_root: Path | str | None = None, similarity_threshold: float = 0.55,
        now: datetime | None = None, belief_graph: Any = None, belief_db_path: Path | str | None = None,
        bus: Any = None, memory_store: Any = None, max_history: int = 25,
    ) -> dict[str, Any]:
        council_id = str(verdict.get("id") or "council_decision").strip()
        topic = str(verdict.get("question") or verdict.get("title") or verdict.get("slug") or "council_decision").strip()
        verdict_label = _derive_verdict_label(verdict)
        claims = extract_council_claim_records(verdict, prior_history=prior_history, max_history=max_history)
        sup_res = supersede_stale_claims(
            claims, workspace_root=workspace_root, similarity_threshold=similarity_threshold,
            include_superseded=True, now=now, belief_graph=belief_graph,
            belief_db_path=belief_db_path, belief_topic=topic, memory_store=memory_store,
        )
        active, superseded = list(sup_res["active"]), list(sup_res["superseded"])
        causal_edges = list(sup_res["causal_edges"])
        belief_updates = list(sup_res.get("belief_updates") or ())

        cv = verdict.get("claim_verification")
        if isinstance(cv, Mapping) and cv.get("passed") is False:
            next_fid = len(claims) + 1
            for f_item in cv.get("falsified") or ():
                if not isinstance(f_item, Mapping) or not (raw_ref := str(f_item.get("raw") or "").strip()):
                    continue
                reason = str(f_item.get("reason") or "claim verifier falsified").strip()
                f_rec = {
                    "id": next_fid, "council_id": council_id, "topic": topic, "kind": "falsified_citation",
                    "content": f"{raw_ref}: {reason}"[:_MAX_CONTENT_CHARS], "superseded": True,
                    "superseded_by": active[0].get("id") if active else None,
                    "supersede_reason": "claim_verifier_falsified", "stale_paths": [raw_ref],
                    "rem_consolidated": False, "rem_salience": 0.0, "rem_freshness": 0.0,
                }
                next_fid += 1
                superseded.append(f_rec)
                causal_edges.extend(build_causal_rem_edges(active, [f_rec], topic=topic))
                if belief_graph is not None or belief_db_path is not None:
                    belief_updates.append(memory_consolidation.record_evidence(
                        topic=topic, statement=f_rec["content"], polarity="refute",
                        summary=f"Council claim verifier falsified citation '{raw_ref}'.",
                        weight=0.95, source="council_rem_consolidation", is_falsifier=True,
                        belief_graph=belief_graph, db_path=belief_db_path,
                        metadata={"council_id": council_id, "citation": raw_ref},
                    ))

        rem_summary = dict(sup_res["rem_summary"])
        rem_summary.update(
            superseded_count=len(superseded), causal_edge_count=len(causal_edges),
            superseded_ids=[r.get("id") for r in superseded if r.get("id") is not None],
        )
        report: dict[str, Any] = {
            "ok": True, "council_id": council_id, "topic": topic, "verdict_label": verdict_label,
            "claim_records_processed": len(claims), "active": active, "superseded": superseded,
            "active_claims": active, "superseded_claims": superseded,
            "superseded_ids": rem_summary["superseded_ids"], "causal_edges": causal_edges,
            "stats": dict(sup_res["stats"]), "rem_summary": rem_summary,
        }
        if belief_graph is not None or belief_db_path is not None or belief_updates:
            report["belief_updates"] = belief_updates

        self.total_runs += 1
        self.total_claims_processed += len(claims)
        self.total_superseded += len(superseded)
        self.total_causal_edges += len(causal_edges)
        self.last_report = report
        _emit_rem_event(bus, "synapse.council_rem.consolidated", {
            "council_id": council_id, "topic": topic, "verdict_label": verdict_label,
            "claim_records_processed": len(claims), "superseded_count": len(superseded),
            "causal_edge_count": len(causal_edges),
        })
        return report

    def snapshot(self) -> dict[str, Any]:
        return {
            "total_runs": self.total_runs, "total_claims_processed": self.total_claims_processed,
            "total_superseded": self.total_superseded, "total_causal_edges": self.total_causal_edges,
        }


_DEFAULT_SIBLING = CouncilRemConsolidationSibling()


def consolidate_council_claims(
    verdict: Mapping[str, Any], *, prior_history: Sequence[Mapping[str, Any]] | None = None,
    workspace_root: Path | str | None = None, similarity_threshold: float = 0.55,
    now: datetime | None = None, belief_graph: Any = None, belief_db_path: Path | str | None = None,
    bus: Any = None, memory_store: Any = None, max_history: int = 25,
) -> dict[str, Any]:
    """Consolidate council verdict claims and supersede stale/conflicting beliefs."""
    return _DEFAULT_SIBLING.consolidate(
        verdict, prior_history=prior_history, workspace_root=workspace_root,
        similarity_threshold=similarity_threshold, now=now, belief_graph=belief_graph,
        belief_db_path=belief_db_path, bus=bus, memory_store=memory_store, max_history=max_history,
    )
