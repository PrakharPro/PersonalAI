"""Consolidated Verify-Before-Speak claim guard synapse extracted from ``core/brain.py``.

Orchestrates the three live reply verification stages in order:
1. REM consolidated hypothesis supersession check (``rem_claim_guard_synapse``)
2. High-entropy cognition recall verification (``brain_cognition_recall_synapse``)
3. Inline AST/path/probe citation guard + ``BeliefGraph.record_evidence()`` persistence
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import time
from typing import Any

from core.belief_graph import BeliefGraph, DEFAULT_BELIEF_DB_PATH
from core.cognition import brain_claim_guard, rem_claim_guard_synapse
from core.synapses import brain_cognition_recall_synapse

logger = logging.getLogger("desktop_friend.synapses.brain_claim_guard")


@dataclass(frozen=True, slots=True)
class ConsolidatedReplyGuardResult:
    """Structured outcome returned by ``verify_consolidated_reply``."""

    reply: str
    passed: bool
    checked: bool
    mutated: bool
    verified_count: int
    falsified_count: int
    superseded_count: int
    belief_rows_recorded: int
    hypothesis_ids: tuple[str, ...]
    belief_error: str
    rem_timed_out: bool
    recall_triggered: bool
    failures: tuple[str, ...]
    summary: str
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply, "passed": self.passed, "checked": self.checked, "mutated": self.mutated,
            "verified_count": self.verified_count, "falsified_count": self.falsified_count,
            "superseded_count": self.superseded_count, "belief_rows_recorded": self.belief_rows_recorded,
            "hypothesis_ids": list(self.hypothesis_ids), "belief_error": self.belief_error,
            "rem_timed_out": self.rem_timed_out, "recall_triggered": self.recall_triggered,
            "failures": list(self.failures), "summary": self.summary, "elapsed_ms": self.elapsed_ms,
        }


def _bump_stat(brain: Any, key: str, delta: int = 1) -> None:
    if brain is None or delta == 0:
        return
    stats = getattr(brain, "stats", None)
    if isinstance(stats, dict):
        stats[key] = int(stats.get(key, 0)) + int(delta)


def _resolve_belief_graph(
    belief_graph: BeliefGraph | None,
    belief_db_path: Path | str | None,
    brain: Any,
) -> BeliefGraph:
    if isinstance(belief_graph, BeliefGraph):
        return belief_graph
    if belief_db_path is not None:
        return BeliefGraph(db_path=belief_db_path)
    if brain is not None:
        existing = getattr(brain, "_belief_graph", None)
        if isinstance(existing, BeliefGraph):
            return existing
        db_attr = getattr(brain, "_belief_db_path", None)
        if db_attr:
            return BeliefGraph(db_path=db_attr)
    return BeliefGraph(db_path=DEFAULT_BELIEF_DB_PATH)


def _derive_topic(problem: str, thread_id: str) -> str:
    norm = " ".join(str(problem or "").split()).strip()
    if norm:
        return norm[:120]
    clean_tid = str(thread_id or "").strip() or "default"
    return f"live_chat:{clean_tid}"


def _superseded_hypothesis_id(topic: str, raw: str, kind: str) -> str:
    digest = hashlib.sha1(
        f"{topic}|{kind}|{raw}".encode("utf-8", errors="replace")
    ).hexdigest()[:10]
    return f"sup_{digest}"


def _record_superseded_belief_evidence(
    superseded: Sequence[Mapping[str, Any]],
    *,
    topic: str,
    thread_id: str,
    belief_graph: BeliefGraph | None,
    belief_db_path: Path | str | None,
    brain: Any,
) -> tuple[int, tuple[str, ...], str]:
    """Persist superseded REM findings into ``BeliefGraph`` via ``record_evidence()``."""
    if not superseded:
        return 0, (), ""
    clean_topic = " ".join(str(topic or "").split()).strip() or _derive_topic("", thread_id)
    recorded = 0
    hyp_ids: list[str] = []
    seen_ids: set[str] = set()
    try:
        bg = _resolve_belief_graph(belief_graph, belief_db_path, brain)
        for item in superseded:
            raw = str(item.get("raw") or "").strip()
            if not raw:
                continue
            kind = str(item.get("kind") or "superseded_hypothesis").strip() or "superseded_hypothesis"
            hid = _superseded_hypothesis_id(clean_topic, raw, kind)
            if bg.get_hypothesis(hid) is None:
                statement = f"Citation `{raw}` ({kind}) remains current against consolidated memory."
                bg.add_hypothesis(
                    topic=clean_topic,
                    statement=statement,
                    title=raw[:120],
                    prior=0.5,
                    hypothesis_id=hid,
                    source_run_id=str(thread_id or "live_chat"),
                    metadata={
                        "channel": "live_chat_rem_guard",
                        "kind": kind,
                        "path": str(item.get("path") or ""),
                        "symbol": str(item.get("symbol") or ""),
                    },
                )
            summary = str(item.get("reason") or "").strip() or (
                f"Superseded {kind} citation `{raw}` rejected before emission."
            )
            bg.record_evidence(
                hid,
                polarity="refute",
                weight=1.35,
                source="brain_claim_guard_synapse",
                is_falsifier=True,
                summary=summary,
            )
            recorded += 1
            if hid not in seen_ids:
                seen_ids.add(hid)
                hyp_ids.append(hid)
        return recorded, tuple(hyp_ids), ""
    except Exception as exc:
        logger.warning("brain_claim_guard_synapse BeliefGraph superseded persistence failed: %s", exc, exc_info=True)
        return recorded, tuple(hyp_ids), f"{type(exc).__name__}: {exc}"


def _append_unique(target: list[str], seen: set[str], items: Sequence[str]) -> None:
    for item in items:
        if item and item not in seen:
            seen.add(item)
            target.append(item)


def verify_consolidated_reply(
    reply_text: str,
    *,
    problem: str = "",
    context: Any = None,
    brain: Any = None,
    mode: str = "banter",
    thread_id: str = "default",
    finish_reason: str = "",
    task_kind: str | None = None,
    repo_root: str | Path | None = None,
    records: Sequence[Mapping[str, Any] | str] | None = None,
    belief_graph: BeliefGraph | None = None,
    belief_db_path: Path | str | None = None,
    persist_beliefs: bool = True,
    max_latency_ms: float = 150.0,
    run_recall: bool = True,
) -> ConsolidatedReplyGuardResult:
    """Run REM supersession, cognition recall, and AST claim guard before speaking."""
    t0 = time.perf_counter()
    original_reply = str(reply_text or "")
    current_reply = original_reply
    eff_task_kind = task_kind if task_kind is not None else ("coding" if str(mode or "").strip().lower() == "tutor" else "")
    topic = _derive_topic(problem, thread_id)

    rem_checked = False
    rem_timed_out = False
    recall_triggered = False
    guard_checked = False
    verified_count = 0
    falsified_count = 0
    superseded_count = 0
    belief_rows_recorded = 0
    hyp_ids: list[str] = []
    seen_hyp_ids: set[str] = set()
    belief_errors: list[str] = []
    failures: list[str] = []

    # Stage 1: REM consolidated hypothesis supersession check
    try:
        rem_guard_res = rem_claim_guard_synapse.verify_consolidated_reply(
            current_reply,
            repo_root=repo_root,
            problem=problem,
            task_kind=eff_task_kind,
            records=records,
            context=context,
            brain=brain,
            max_latency_ms=max_latency_ms,
            defer_unverified_rewrite=True,
        )
        rem_checked = bool(rem_guard_res.checked)
        rem_timed_out = bool(rem_guard_res.timed_out)
        superseded_count = int(rem_guard_res.superseded_count or 0)
        if rem_guard_res.checked:
            _bump_stat(brain, "rem_claim_guard_runs", 1)
        if rem_guard_res.timed_out:
            _bump_stat(brain, "rem_claim_guard_timeouts", 1)
        if rem_guard_res.superseded_count:
            _bump_stat(brain, "rem_claim_guard_superseded", rem_guard_res.superseded_count)
        if rem_guard_res.mutated and rem_guard_res.reply:
            current_reply = rem_guard_res.reply
        if persist_beliefs and rem_guard_res.superseded:
            sup_rows, sup_hids, sup_err = _record_superseded_belief_evidence(
                rem_guard_res.superseded,
                topic=topic,
                thread_id=thread_id,
                belief_graph=belief_graph,
                belief_db_path=belief_db_path,
                brain=brain,
            )
            if sup_rows:
                belief_rows_recorded += sup_rows
                _bump_stat(brain, "rem_claim_guard_belief_rows", sup_rows)
                _bump_stat(brain, "brain_claim_guard_belief_rows", sup_rows)
            _append_unique(hyp_ids, seen_hyp_ids, sup_hids)
            if sup_err:
                belief_errors.append(sup_err)
    except Exception as exc:
        failures.append("rem_claim_guard")
        _bump_stat(brain, "rem_claim_guard_failures", 1)
        logger.warning("rem_claim_guard_synapse verification failed: %s", exc, exc_info=True)
        if current_reply and "[rem claim guard unavailable]" not in current_reply:
            current_reply = f"{current_reply}\n\n[rem claim guard unavailable]"

    # Stage 2: Cognition recall verification on high-entropy turns
    if run_recall and brain is not None:
        try:
            verify_res = brain_cognition_recall_synapse.recall_into_verification(
                brain,
                user_text=problem,
                draft_text=current_reply,
                context=context,
                mode=mode,
                thread_id=thread_id,
                finish_reason=finish_reason,
                repo_root=repo_root,
            )
            recall_triggered = bool(verify_res.triggered)
            if verify_res.triggered and verify_res.adjusted_bubble:
                current_reply = verify_res.adjusted_bubble
        except Exception as exc:
            failures.append("cognition_recall")
            _bump_stat(brain, "verification_failure", 1)
            logger.warning("brain_cognition_recall_synapse verification failed: %s", exc, exc_info=True)
            if current_reply and "[verification unavailable]" not in current_reply:
                current_reply = f"{current_reply}\n\n[verification unavailable]"

    # Stage 3: Live AST/probe claim guard & BeliefGraph persistence
    try:
        guard_res = brain_claim_guard.verify_and_annotate_reply(
            current_reply,
            repo_root=repo_root,
            problem=problem,
            task_kind=eff_task_kind,
            context=context,
            brain=brain,
            thread_id=thread_id,
            belief_graph=belief_graph,
            belief_db_path=belief_db_path,
            persist_beliefs=persist_beliefs,
            max_latency_ms=max_latency_ms,
        )
        guard_checked = bool(guard_res.checked)
        verified_count = int(guard_res.verified_count or 0)
        falsified_count = int(guard_res.falsified_count or 0)
        if guard_res.checked:
            _bump_stat(brain, "brain_claim_guard_runs", 1)
        if guard_res.falsified_count:
            _bump_stat(brain, "brain_claim_guard_falsified", guard_res.falsified_count)
        if guard_res.belief_rows_recorded:
            belief_rows_recorded += int(guard_res.belief_rows_recorded)
            _bump_stat(brain, "brain_claim_guard_belief_rows", guard_res.belief_rows_recorded)
        _append_unique(hyp_ids, seen_hyp_ids, guard_res.hypothesis_ids)
        if guard_res.belief_error:
            belief_errors.append(str(guard_res.belief_error))
        if guard_res.mutated and guard_res.reply:
            current_reply = guard_res.reply
    except Exception as exc:
        failures.append("brain_claim_guard")
        _bump_stat(brain, "brain_claim_guard_failures", 1)
        logger.warning("brain_claim_guard verification failed: %s", exc, exc_info=True)

    passed = falsified_count == 0 and superseded_count == 0 and not failures
    checked = rem_checked or recall_triggered or guard_checked
    mutated = current_reply != original_reply
    if failures:
        summary = f"Claim guard degraded ({', '.join(failures)}); {verified_count} verified, {falsified_count} falsified, {superseded_count} superseded."
    elif not checked:
        summary = "Consolidated claim guard skipped (no verifiable coding citations)."
    elif passed:
        summary = f"Verified {verified_count} citation(s); 0 falsified, 0 superseded."
    else:
        summary = f"Flagged {falsified_count} falsified and {superseded_count} superseded citation(s) ({verified_count} verified)."

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return ConsolidatedReplyGuardResult(
        reply=current_reply,
        passed=passed,
        checked=checked,
        mutated=mutated,
        verified_count=verified_count,
        falsified_count=falsified_count,
        superseded_count=superseded_count,
        belief_rows_recorded=belief_rows_recorded,
        hypothesis_ids=tuple(hyp_ids),
        belief_error="; ".join(belief_errors),
        rem_timed_out=rem_timed_out,
        recall_triggered=recall_triggered,
        failures=tuple(failures),
        summary=summary,
        elapsed_ms=elapsed_ms,
    )
