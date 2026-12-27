from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence, Set as AbstractSet
import hashlib
import math
import time
from typing import Any

from core.belief_graph import BeliefGraph

StepRunnerFn = Callable[[Any], Awaitable[Any]]


def _norm_topic(topic: str | None) -> str:
    clean = " ".join(str(topic or "").split()).strip()
    return clean or "plan_branches"


def _extract_hypothesis_id(step: Any) -> str:
    """Extract an optional explicit ``hypothesis_id`` from a mapping, pair, or object."""
    target = step[1] if isinstance(step, tuple) and len(step) == 2 and (isinstance(step[1], Mapping) or hasattr(step[1], "id")) else step
    raw_hid = target.get("hypothesis_id") if isinstance(target, Mapping) else getattr(target, "hypothesis_id", None)
    return str(raw_hid or "").strip()


def branch_hypothesis_id(topic: str, step_id: str) -> str:
    """Return a deterministic, collision-free BeliefGraph hypothesis ID for a branch."""
    key = f"{_norm_topic(topic)}\0{str(step_id or '').strip()}".encode("utf-8")
    return f"branch_{hashlib.sha256(key).hexdigest()[:12]}"


def _extract_step_meta(step: Any, index: int) -> tuple[str, str, tuple[str, ...]]:
    """Extract normalized ``(step_id, title, depends_on)`` from a mapping, pair, or object."""
    target = step[1] if isinstance(step, tuple) and len(step) == 2 and hasattr(step[1], "id") else step
    if isinstance(target, Mapping):
        raw_id = target.get("id")
        raw_title = target.get("title") or raw_id
        raw_deps = target.get("depends_on") or ()
    else:
        raw_id = getattr(target, "id", None)
        raw_title = getattr(target, "title", None) or raw_id
        raw_deps = getattr(target, "depends_on", None) or ()

    step_id = str(raw_id or f"step_{index + 1}").strip() or f"step_{index + 1}"
    title = str(raw_title or step_id).strip() or step_id
    deps: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_deps, (str, bytes)):
        candidates: Sequence[Any] = (raw_deps,)
    else:
        candidates = raw_deps
    for dep in candidates:
        dep_id = str(dep).strip()
        if dep_id and dep_id not in seen:
            seen.add(dep_id)
            deps.append(dep_id)
    return step_id, title, tuple(deps)


def _truncate(text: str, limit: int = 160) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 3)].rstrip() + "..."


def partition_dependency_waves(
    steps: Sequence[Any],
    *,
    completed_ids: AbstractSet[str] | None = None,
    allow_unknown_deps: bool = False,
    respect_window_state: bool = False,
    window_snapshot: Any = None,
    register_window_hook: bool = False,
) -> list[list[Any]]:
    """Partition ``steps`` into ordered topological waves preserving input order within each wave."""
    synapse = None
    if register_window_hook:
        from core.synapses import win32_window_plan_fanout_synapse

        synapse = win32_window_plan_fanout_synapse.register_snapshot_hook()
    elif respect_window_state or window_snapshot is not None:
        from core.synapses import win32_window_plan_fanout_synapse

        synapse = win32_window_plan_fanout_synapse.get_active_synapse()

    if not steps:
        return []

    if respect_window_state or window_snapshot is not None:
        if synapse is not None:
            steps = synapse.filter_steps_for_current_window(steps, snapshot=window_snapshot)
        else:
            from core.synapses import win32_window_plan_fanout_synapse
            from plugins.senses.win32_window import evaluate_fullscreen_state, get_last_snapshot

            snap = window_snapshot if window_snapshot is not None else get_last_snapshot()
            if snap is not None:
                steps = win32_window_plan_fanout_synapse.filter_steps_for_window_state(
                    steps, snap, evaluate_fullscreen_state(snap)
                )
        if not steps:
            return []

    metas: list[tuple[str, str, tuple[str, ...]]] = []
    known_ids: set[str] = set()
    for idx, step in enumerate(steps):
        sid, title, deps = _extract_step_meta(step, idx)
        if sid in known_ids:
            raise ValueError(f"Duplicate step id detected: {sid!r}")
        known_ids.add(sid)
        metas.append((sid, title, deps))

    done: set[str] = {str(d).strip() for d in (completed_ids or ()) if str(d).strip()}
    remaining = list(range(len(steps)))
    waves: list[list[Any]] = []

    while remaining:
        wave_indices: list[int] = []
        next_remaining: list[int] = []
        for idx in remaining:
            _, _, deps = metas[idx]
            ready = all(
                dep in done or (allow_unknown_deps and dep not in known_ids)
                for dep in deps
            )
            if ready:
                wave_indices.append(idx)
            else:
                next_remaining.append(idx)

        if not wave_indices:
            blocked_ids = [metas[i][0] for i in next_remaining]
            raise ValueError(f"Cyclic or unsatisfiable dependencies for steps: {blocked_ids}")

        waves.append([steps[i] for i in wave_indices])
        for idx in wave_indices:
            done.add(metas[idx][0])
        remaining = next_remaining

    return waves


def merge_wave_results(results: Sequence[Mapping[str, Any]], *, wave_index: int = 0) -> str:
    """Build a deterministic human-readable summary for a wave's ordered step results."""
    total = len(results)
    ok_count = sum(1 for r in results if bool(r.get("ok")))
    label = f"Wave {int(wave_index) + 1} ({ok_count}/{total} ok)"
    if total == 0:
        return f"{label}: no eligible steps"

    parts: list[str] = []
    for res in results:
        sid = str(res.get("id") or "step")
        ok = bool(res.get("ok"))
        status = "ok" if ok else "failed"
        detail = _truncate(str(res.get("output") if ok else (res.get("error") or res.get("output") or "error")))
        if detail:
            parts.append(f"{sid} [{status}]: {detail}")
        else:
            parts.append(f"{sid} [{status}]")
    return f"{label}: " + " | ".join(parts)


def record_branch_outcome(
    belief_graph: BeliefGraph,
    result: Mapping[str, Any],
    *,
    topic: str = "plan_branches",
    wave_index: int = 0,
    support_weight: float = 1.0,
    refute_weight: float = 1.0,
    prior: float = 0.5,
) -> dict[str, Any]:
    """Record a single branch execution outcome into ``belief_graph`` and return the updated hypothesis dict."""
    eff_topic = _norm_topic(topic)
    sid = str(result.get("id") or "step").strip() or "step"
    title = str(result.get("title") or sid).strip() or sid
    ok = bool(result.get("ok"))
    raw = result.get("raw")

    hid = str(result.get("hypothesis_id") or "").strip() or branch_hypothesis_id(eff_topic, sid)
    if belief_graph.get_hypothesis(hid) is None:
        belief_graph.add_hypothesis(
            topic=eff_topic,
            statement=title,
            title=title,
            prior=prior,
            hypothesis_id=hid,
            metadata={"step_id": sid, "wave_index": int(wave_index)},
        )

    polarity = "support" if ok else "refute"
    eff_weight = float(support_weight if ok else refute_weight)
    if not math.isfinite(eff_weight) or eff_weight <= 0.0:
        eff_weight = 1.0
    if isinstance(raw, Mapping) and raw.get("evidence_weight") is not None:
        try:
            candidate_w = float(raw["evidence_weight"])
            if math.isfinite(candidate_w) and candidate_w > 0.0:
                eff_weight = candidate_w
        except (TypeError, ValueError):
            pass

    is_falsifier = False if ok else (bool(raw.get("is_falsifier", False)) if isinstance(raw, Mapping) else False)
    detail = _truncate(str(result.get("output") if ok else (result.get("error") or result.get("output") or "")))
    summary = detail or (f"Branch {sid} succeeded" if ok else f"Branch {sid} failed")

    hyp = belief_graph.record_evidence(
        hid,
        polarity=polarity,
        weight=eff_weight,
        source=f"plan_fanout:wave_{int(wave_index) + 1}",
        summary=summary,
        is_falsifier=is_falsifier,
    )
    return hyp.to_dict()


def score_and_rank_branches(
    belief_graph: BeliefGraph,
    *,
    topic: str = "plan_branches",
    include_disproven: bool = True,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return BeliefGraph-ranked branch hypotheses for ``topic`` as dictionaries."""
    ranked = belief_graph.rank_hypotheses(
        _norm_topic(topic),
        include_disproven=include_disproven,
        limit=limit,
    )
    return [h.to_dict() for h in ranked]


async def execute_independent_wave(
    steps: Sequence[Any],
    runner: StepRunnerFn,
    *,
    max_concurrency: int = 4,
    step_timeout_s: float | None = None,
    completed_ids: AbstractSet[str] | None = None,
    wave_index: int = 0,
    belief_graph: BeliefGraph | None = None,
    belief_topic: str | None = None,
    prune_disproven: bool = True,
    support_weight: float = 1.0,
    refute_weight: float = 1.0,
) -> dict[str, Any]:
    """Execute dependency-ready steps concurrently with bounded parallelism and deterministic merging."""
    eff_max = max(1, int(max_concurrency))
    eff_topic = _norm_topic(belief_topic) if belief_graph is not None else None
    metas = [_extract_step_meta(step, idx) for idx, step in enumerate(steps)]
    all_ids = {sid for sid, _, _ in metas}
    explicit_done = None if completed_ids is None else {str(d).strip() for d in completed_ids if str(d).strip()}

    eligible: list[tuple[int, Any, tuple[str, str, tuple[str, ...]]]] = []
    deferred_ids: list[str] = []
    for idx, (step, meta) in enumerate(zip(steps, metas)):
        sid, _, deps = meta
        if explicit_done is None:
            deps_ok = all(dep not in all_ids for dep in deps)
        else:
            deps_ok = all(dep in explicit_done for dep in deps)
        if deps_ok:
            eligible.append((idx, step, meta))
        else:
            deferred_ids.append(sid)

    pruned_ids: list[str] = []
    runnable: list[tuple[int, Any, tuple[str, str, tuple[str, ...]], str]] = []
    for idx, step, meta in eligible:
        hid = ""
        if eff_topic is not None and belief_graph is not None:
            hid = _extract_hypothesis_id(step) or branch_hypothesis_id(eff_topic, meta[0])
            if prune_disproven:
                existing = belief_graph.get_hypothesis(hid)
                if existing is not None and existing.status == "disproven":
                    pruned_ids.append(meta[0])
                    continue
        runnable.append((idx, step, meta, hid))

    sem = asyncio.Semaphore(eff_max)
    in_flight = 0
    peak_concurrency = 0
    wave_t0 = time.monotonic()

    async def _invoke(step: Any, meta: tuple[str, str, tuple[str, ...]], hid: str) -> dict[str, Any]:
        nonlocal in_flight, peak_concurrency
        sid, title, _ = meta
        async with sem:
            in_flight += 1
            if in_flight > peak_concurrency:
                peak_concurrency = in_flight
            t0 = time.monotonic()
            try:
                coro = runner(step)
                raw = await asyncio.wait_for(coro, timeout=step_timeout_s) if step_timeout_s is not None else await coro
                duration_ms = int((time.monotonic() - t0) * 1000)
                if isinstance(raw, Mapping):
                    ok = bool(raw.get("ok", not raw.get("error")))
                    out = str(raw.get("output") if raw.get("output") is not None else "")
                    err = str(raw.get("error") or "")
                    res_id = str(raw.get("id") or sid)
                else:
                    ok = raw is not False
                    out = "" if raw is None else str(raw)
                    err = "" if ok else "Step returned False"
                    res_id = sid
                res_dict: dict[str, Any] = {
                    "id": res_id,
                    "title": title,
                    "ok": ok,
                    "output": out,
                    "error": err,
                    "duration_ms": duration_ms,
                    "raw": raw,
                }
            except TimeoutError:
                res_dict = {
                    "id": sid,
                    "title": title,
                    "ok": False,
                    "output": "",
                    "error": f"TimeoutError: exceeded {step_timeout_s}s",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "raw": None,
                }
            except Exception as exc:
                res_dict = {
                    "id": sid,
                    "title": title,
                    "ok": False,
                    "output": "",
                    "error": f"{type(exc).__name__}: {exc}",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "raw": None,
                }
            finally:
                in_flight -= 1
            if hid:
                res_dict["hypothesis_id"] = hid
            return res_dict

    ordered_results: list[dict[str, Any]] = []
    if runnable:
        gathered = await asyncio.gather(*(_invoke(step, meta, hid) for _, step, meta, hid in runnable))
        ordered_results = list(gathered)

    belief_ranking: list[dict[str, Any]] = []
    belief_summary: dict[str, Any] | None = None
    if belief_graph is not None and eff_topic is not None:
        for res in ordered_results:
            hyp_dict = record_branch_outcome(
                belief_graph,
                res,
                topic=eff_topic,
                wave_index=wave_index,
                support_weight=support_weight,
                refute_weight=refute_weight,
            )
            res["hypothesis_id"] = hyp_dict["id"]
            res["belief_confidence"] = hyp_dict["confidence"]
            res["belief_status"] = hyp_dict["status"]
        belief_ranking = score_and_rank_branches(belief_graph, topic=eff_topic, include_disproven=True)
        belief_summary = belief_graph.summarize_topic(eff_topic)

    wave_duration_ms = int((time.monotonic() - wave_t0) * 1000)
    succeeded_ids = [r["id"] for r in ordered_results if r["ok"]]
    failed_ids = [r["id"] for r in ordered_results if not r["ok"]]

    return {
        "ok": bool(not failed_ids and len(ordered_results) == len(runnable)),
        "wave_size": len(runnable),
        "max_concurrency": eff_max,
        "peak_concurrency": peak_concurrency,
        "wave_duration_ms": wave_duration_ms,
        "results": ordered_results,
        "succeeded_ids": succeeded_ids,
        "failed_ids": failed_ids,
        "deferred_ids": deferred_ids,
        "pruned_ids": pruned_ids,
        "belief_topic": eff_topic,
        "belief_ranking": belief_ranking,
        "belief_summary": belief_summary,
        "merged_summary": merge_wave_results(ordered_results, wave_index=wave_index),
    }


__all__ = [
    "StepRunnerFn",
    "branch_hypothesis_id",
    "execute_independent_wave",
    "merge_wave_results",
    "partition_dependency_waves",
    "record_branch_outcome",
    "score_and_rank_branches",
]
