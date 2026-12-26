from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence, Set as AbstractSet
import time
from typing import Any

StepRunnerFn = Callable[[Any], Awaitable[Any]]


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
) -> list[list[Any]]:
    """Partition ``steps`` into ordered topological waves preserving input order within each wave."""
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


async def execute_independent_wave(
    steps: Sequence[Any],
    runner: StepRunnerFn,
    *,
    max_concurrency: int = 4,
    step_timeout_s: float | None = None,
    completed_ids: AbstractSet[str] | None = None,
    wave_index: int = 0,
) -> dict[str, Any]:
    """Execute dependency-ready steps concurrently with bounded parallelism and deterministic merging."""
    eff_max = max(1, int(max_concurrency))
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

    sem = asyncio.Semaphore(eff_max)
    in_flight = 0
    peak_concurrency = 0
    wave_t0 = time.monotonic()

    async def _invoke(step: Any, meta: tuple[str, str, tuple[str, ...]]) -> dict[str, Any]:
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
                return {
                    "id": res_id,
                    "title": title,
                    "ok": ok,
                    "output": out,
                    "error": err,
                    "duration_ms": duration_ms,
                    "raw": raw,
                }
            except TimeoutError:
                return {
                    "id": sid,
                    "title": title,
                    "ok": False,
                    "output": "",
                    "error": f"TimeoutError: exceeded {step_timeout_s}s",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "raw": None,
                }
            except Exception as exc:
                return {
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

    ordered_results: list[dict[str, Any]] = []
    if eligible:
        gathered = await asyncio.gather(*(_invoke(step, meta) for _, step, meta in eligible))
        ordered_results = list(gathered)

    wave_duration_ms = int((time.monotonic() - wave_t0) * 1000)
    succeeded_ids = [r["id"] for r in ordered_results if r["ok"]]
    failed_ids = [r["id"] for r in ordered_results if not r["ok"]]

    return {
        "ok": bool(not failed_ids and len(ordered_results) == len(eligible)),
        "wave_size": len(eligible),
        "max_concurrency": eff_max,
        "peak_concurrency": peak_concurrency,
        "wave_duration_ms": wave_duration_ms,
        "results": ordered_results,
        "succeeded_ids": succeeded_ids,
        "failed_ids": failed_ids,
        "deferred_ids": deferred_ids,
        "merged_summary": merge_wave_results(ordered_results, wave_index=wave_index),
    }


__all__ = [
    "StepRunnerFn",
    "execute_independent_wave",
    "merge_wave_results",
    "partition_dependency_waves",
]
