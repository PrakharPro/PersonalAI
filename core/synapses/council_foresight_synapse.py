"""Event-driven synapse linking ForesightEngine upgrade candidates with CouncilEngine scrutiny."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
import logging
from pathlib import Path
import time
from typing import Any

from core.council import CouncilEngine

logger = logging.getLogger("kiri.synapses.council_foresight")

_VERDICT_RANK: dict[str, int] = {
    "cleared": 2,
    "caution": 1,
    "error": 1,
    "challenged": 0,
}


class CouncilForesightSynapse:
    """Bridge running deterministic Council counter-argument stress tests on Foresight candidates."""

    def __init__(self) -> None:
        self.total_runs: int = 0
        self.total_candidates_checked: int = 0
        self.total_challenged: int = 0
        self.total_failures: int = 0
        self.dead_letters: deque[dict[str, Any]] = deque(maxlen=32)
        self.last_report: dict[str, Any] | None = None

    @staticmethod
    def _emit_event(bus: Any, topic: str, payload: dict[str, Any]) -> None:
        if bus is None:
            return
        try:
            from core.bus import Event, Priority

            bus.emit_nowait(
                Event(
                    topic=topic,
                    payload=payload,
                    source="council_foresight_synapse",
                    priority=Priority.LOW,
                )
            )
        except Exception as exc:
            logger.warning("CouncilForesightSynapse failed to emit event %s: %s", topic, exc)

    def review_candidates(
        self,
        candidates: Sequence[Mapping[str, Any]],
        *,
        council_engine: Any = None,
        repo_root: Path | str | None = None,
        min_priority: int = 1,
        min_gap_score: float = 0.0,
        reorder: bool = True,
        bus: Any = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Attach Council counter-argument reviews to candidates and optionally re-rank within priority."""
        t0 = time.perf_counter()
        if not candidates:
            empty_report: dict[str, Any] = {
                "status": "no_candidates",
                "candidate_count": 0,
                "reviewed_count": 0,
                "cleared_count": 0,
                "caution_count": 0,
                "challenged_count": 0,
                "mean_agreement_score": 0.0,
                "mean_risk_score": 0.0,
                "reordered": False,
                "challenged_slugs": [],
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            self.last_report = empty_report
            return [], empty_report

        engine = council_engine if council_engine is not None else CouncilEngine(bus=bus)
        orig_slugs: list[str] = []
        enriched: list[tuple[int, dict[str, Any]]] = []
        agreement_scores: list[int] = []
        risk_scores: list[float] = []
        cleared_count = 0
        caution_count = 0
        challenged_count = 0
        reviewed_count = 0
        challenged_slugs: list[str] = []

        for idx, cand in enumerate(candidates):
            item = dict(cand) if isinstance(cand, Mapping) else {}
            slug = str(item.get("slug") or "")
            orig_slugs.append(slug)

            try:
                priority = int(item.get("priority", 5))
            except (TypeError, ValueError):
                priority = 5
            try:
                raw_gap = float(item.get("gap_score", 0.5))
            except (TypeError, ValueError):
                raw_gap = 0.5

            eligible = priority >= int(min_priority) or raw_gap >= float(min_gap_score)
            if not eligible:
                enriched.append((idx, item))
                continue

            try:
                review = engine.stress_test_proposal(
                    item,
                    mode="adversarial",
                    repo_root=repo_root,
                    bus=bus,
                )
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                self.total_failures += 1
                self.dead_letters.append(
                    {
                        "slug": slug,
                        "error": err_msg,
                        "ts": time.time(),
                    }
                )
                logger.warning("Council stress test failed for candidate '%s': %s", slug, err_msg)
                item["council_review"] = {
                    "verdict": "error",
                    "agreement_score": 50,
                    "risk_score": 0.5,
                    "adjusted_gap_score": round(raw_gap, 3),
                    "counter_arguments": [],
                    "dissent_and_risks": [f"Council review failed: {err_msg}"],
                    "mitigations": [],
                    "checked_by": "council_foresight_synapse",
                }
                enriched.append((idx, item))
                continue

            reviewed_count += 1
            verdict = str(review.get("verdict") or "cleared").strip().lower()
            if verdict not in _VERDICT_RANK:
                verdict = "caution"
            agr = int(review.get("agreement_score", 75))
            risk = float(review.get("risk_score", 0.0))
            adj = float(review.get("confidence_adjustment", 0.0))
            adjusted_gap = round(max(0.0, min(1.0, raw_gap + adj)), 3)

            counter_args = list(review.get("counter_arguments") or [])
            dissent = [str(d) for d in (review.get("dissent_and_risks") or [])]
            mitigations = [
                str(ca.get("mitigation") or "").strip()
                for ca in counter_args
                if isinstance(ca, Mapping) and str(ca.get("mitigation") or "").strip()
            ]

            item["council_review"] = {
                "verdict": verdict,
                "agreement_score": agr,
                "risk_score": round(risk, 3),
                "adjusted_gap_score": adjusted_gap,
                "counter_arguments": counter_args,
                "dissent_and_risks": dissent,
                "mitigations": mitigations,
                "checked_by": "council_foresight_synapse",
            }
            existing_signals = list(item.get("source_signals") or ())
            if "council" not in existing_signals:
                existing_signals.append("council")
            item["source_signals"] = existing_signals

            agreement_scores.append(agr)
            risk_scores.append(risk)
            if verdict == "cleared":
                cleared_count += 1
            elif verdict == "challenged":
                challenged_count += 1
                challenged_slugs.append(slug)
            else:
                caution_count += 1

            enriched.append((idx, item))

        reordered = False
        if reorder and len(enriched) > 1:
            def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, float, int]:
                orig_idx, entry = pair
                try:
                    prio = int(entry.get("priority", 5))
                except (TypeError, ValueError):
                    prio = 5
                crev = entry.get("council_review")
                if isinstance(crev, Mapping):
                    v_rank = _VERDICT_RANK.get(str(crev.get("verdict") or "caution"), 1)
                    adj_gap = float(crev.get("adjusted_gap_score", entry.get("gap_score", 0.5)))
                else:
                    v_rank = 1
                    try:
                        adj_gap = float(entry.get("gap_score", 0.5))
                    except (TypeError, ValueError):
                        adj_gap = 0.5
                return (prio, v_rank, adj_gap, -orig_idx)

            enriched.sort(key=_sort_key, reverse=True)
            new_slugs = [str(entry.get("slug") or "") for _idx, entry in enriched]
            reordered = new_slugs != orig_slugs

        reviewed_items = [entry for _idx, entry in enriched]
        mean_agr = round(sum(agreement_scores) / len(agreement_scores), 2) if agreement_scores else 0.0
        mean_risk = round(sum(risk_scores) / len(risk_scores), 3) if risk_scores else 0.0

        report: dict[str, Any] = {
            "status": "reviewed" if reviewed_count > 0 else "skipped",
            "candidate_count": len(candidates),
            "reviewed_count": reviewed_count,
            "cleared_count": cleared_count,
            "caution_count": caution_count,
            "challenged_count": challenged_count,
            "mean_agreement_score": mean_agr,
            "mean_risk_score": mean_risk,
            "reordered": reordered,
            "challenged_slugs": challenged_slugs,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
        self.total_runs += 1
        self.total_candidates_checked += reviewed_count
        self.total_challenged += challenged_count
        self.last_report = report
        self._emit_event(bus, "synapse.council_foresight.reviewed", report)
        return reviewed_items, report


_DEFAULT_SYNAPSE = CouncilForesightSynapse()


def council_foresight_synapse(
    candidates: Sequence[Mapping[str, Any]],
    *,
    council_engine: Any = None,
    repo_root: Path | str | None = None,
    min_priority: int = 1,
    min_gap_score: float = 0.0,
    reorder: bool = True,
    bus: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run deterministic Council counter-argument checks over Foresight upgrade candidates."""
    return _DEFAULT_SYNAPSE.review_candidates(
        candidates,
        council_engine=council_engine,
        repo_root=repo_root,
        min_priority=min_priority,
        min_gap_score=min_gap_score,
        reorder=reorder,
        bus=bus,
    )
