"""Programmatic Code World Model for deterministic plan simulation and invariant checking."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass
from typing import Any

StateDict = dict[str, Any]
InvariantFn = Callable[[StateDict], bool]


@dataclass(frozen=True, slots=True)
class StepTrace:
    step_index: int
    action_name: str
    ok: bool
    violated_invariants: tuple[str, ...] = ()
    error: str = ""
    delta_keys: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index, "action_name": self.action_name, "ok": self.ok,
            "violated_invariants": list(self.violated_invariants), "error": self.error,
            "delta_keys": list(self.delta_keys),
        }


@dataclass(frozen=True, slots=True)
class PlanSimulationResult:
    plan_name: str
    valid: bool
    completed_steps: int
    total_steps: int
    final_state: StateDict
    score: float
    failure_step: int | None = None
    failure_reason: str = ""
    violated_invariants: tuple[str, ...] = ()
    trace: tuple[StepTrace, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_name": self.plan_name, "valid": self.valid,
            "completed_steps": self.completed_steps, "total_steps": self.total_steps,
            "final_state": copy.deepcopy(self.final_state), "score": self.score,
            "failure_step": self.failure_step, "failure_reason": self.failure_reason,
            "violated_invariants": list(self.violated_invariants),
            "trace": [t.to_dict() for t in self.trace],
        }


def _normalize_invariants(
    invariants: Sequence[InvariantFn] | Mapping[str, InvariantFn] | None,
) -> list[tuple[str, InvariantFn]]:
    if invariants is None:
        return []
    if isinstance(invariants, Mapping):
        return [(str(name), fn) for name, fn in invariants.items() if callable(fn)]
    named: list[tuple[str, InvariantFn]] = []
    for idx, fn in enumerate(invariants):
        if callable(fn):
            raw = str(getattr(fn, "__name__", "") or "")
            named.append((raw if raw and raw != "<lambda>" else f"invariant_{idx}", fn))
    return named


def _check_invariants(state: StateDict, named_invariants: Sequence[tuple[str, InvariantFn]]) -> list[str]:
    violated: list[str] = []
    for name, fn in named_invariants:
        try:
            ok = bool(fn(copy.deepcopy(state)))
        except Exception as exc:
            violated.append(f"{name} (raised {type(exc).__name__}: {exc})")
            continue
        if not ok:
            violated.append(name)
    return violated


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _check_requirement(key: str, actual: Any, expected: Any) -> None:
    if not isinstance(expected, Mapping):
        if actual != expected:
            raise ValueError(f"require failed: {key}=={actual!r} != {expected!r}")
        return
    if "eq" in expected and actual != expected["eq"]:
        raise ValueError(f"require failed: {key}=={actual!r} != {expected['eq']!r}")
    if "ne" in expected and actual == expected["ne"]:
        raise ValueError(f"require failed: {key}=={actual!r} == {expected['ne']!r}")
    if "min" in expected and (not _is_num(actual) or actual < expected["min"]):
        raise ValueError(f"require failed: {key}=={actual!r} < min {expected['min']!r}")
    if "max" in expected and (not _is_num(actual) or actual > expected["max"]):
        raise ValueError(f"require failed: {key}=={actual!r} > max {expected['max']!r}")
    if "in" in expected and actual not in expected["in"]:
        raise ValueError(f"require failed: {key}=={actual!r} not in {expected['in']!r}")


def _apply_declarative_step(state: StateDict, spec: Mapping[str, Any], step_index: int) -> tuple[str, StateDict]:
    action_name = str(spec.get("name") or f"step_{step_index}")
    if isinstance(requires := spec.get("require"), Mapping):
        for key, expected in requires.items():
            _check_requirement(str(key), state.get(key), expected)
    if isinstance(adds := spec.get("add"), Mapping):
        for key, delta in adds.items():
            cur = state.get(key, 0)
            if not _is_num(cur):
                raise TypeError(f"Cannot add numeric delta to non-numeric state key '{key}': {cur!r}")
            state[key] = cur + delta
    if isinstance(sets := spec.get("set"), Mapping):
        for key, value in sets.items():
            state[key] = copy.deepcopy(value)
    dels = spec.get("del") if "del" in spec else spec.get("delete")
    if isinstance(dels, Sequence) and not isinstance(dels, (str, bytes)):
        for key in dels:
            state.pop(key, None)
    return action_name, state


def _apply_step(state: StateDict, step: Any, step_index: int) -> tuple[str, StateDict]:
    explicit_name, target = ("", step)
    if isinstance(step, tuple) and len(step) == 2 and isinstance(step[0], str):
        explicit_name, target = step
    work_state = copy.deepcopy(state)
    if callable(target):
        raw = str(getattr(target, "__name__", "") or "")
        name = explicit_name or (raw if raw and raw != "<lambda>" else f"step_{step_index}")
        res = target(work_state)
        if res is None:
            return name, work_state
        if isinstance(res, Mapping):
            return name, dict(res)
        raise TypeError(f"Transition '{name}' returned {type(res).__name__}; expected Mapping or None")
    if isinstance(target, Mapping):
        decl_name, next_state = _apply_declarative_step(work_state, target, step_index)
        return explicit_name or decl_name, next_state
    raise TypeError(f"Unsupported step type at index {step_index}: {type(target).__name__}")


def _delta_keys(before: StateDict, after: StateDict) -> tuple[str, ...]:
    return tuple(sorted(k for k in (set(before) | set(after)) if (k in before) != (k in after) or before.get(k) != after.get(k)))


def _default_score(final_state: StateDict, total_steps: int) -> float:
    score = (10.0 if final_state.get("done") is True else 0.0)
    score += (1.0 if "locks" in final_state and final_state["locks"] == 0 else 0.0)
    score += 0.01 * sum(float(v) for k, v in final_state.items() if k != "locks" and _is_num(v) and v >= 0)
    return round(score - 0.01 * total_steps, 4)


def _fail_result(
    plan_name: str, completed: int, total: int, state: StateDict, failure_step: int,
    reason: str, violated: Sequence[str] = (), trace: Sequence[StepTrace] = (),
) -> PlanSimulationResult:
    return PlanSimulationResult(
        plan_name=plan_name, valid=False, completed_steps=completed, total_steps=total,
        final_state=state, score=-1e6 + completed, failure_step=failure_step,
        failure_reason=reason, violated_invariants=tuple(violated), trace=tuple(trace),
    )


def _rollout_single_plan(
    plan_name: str, initial_state: Mapping[str, Any], steps: Sequence[Any],
    named_invariants: Sequence[tuple[str, InvariantFn]], *,
    goal_predicate: Callable[[StateDict], bool] | None,
    score_fn: Callable[[StateDict], float] | None,
    max_steps: int, check_initial: bool,
) -> PlanSimulationResult:
    state: StateDict = copy.deepcopy(dict(initial_state))
    step_list = list(steps)
    total_steps = len(step_list)
    trace: list[StepTrace] = []

    if total_steps > max_steps:
        return _fail_result(plan_name, 0, total_steps, state, 0, f"max_steps_exceeded ({total_steps} > {max_steps})")
    if check_initial:
        if init_v := _check_invariants(state, named_invariants):
            return _fail_result(plan_name, 0, total_steps, state, 0, f"initial_invariant_violation: {', '.join(init_v)}", init_v)

    completed = 0
    for idx, step in enumerate(step_list):
        before = copy.deepcopy(state)
        try:
            action_name, next_state = _apply_step(state, step, idx)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            trace.append(StepTrace(idx, f"step_{idx}", False, error=err))
            return _fail_result(plan_name, completed, total_steps, before, idx, f"step_error: {err}", trace=trace)

        changed = _delta_keys(before, next_state)
        if violations := _check_invariants(next_state, named_invariants):
            reason = f"invariant_violation: {', '.join(violations)}"
            trace.append(StepTrace(idx, action_name, False, tuple(violations), reason, changed))
            return _fail_result(plan_name, completed, total_steps, next_state, idx, reason, violations, trace)

        state = next_state
        completed += 1
        trace.append(StepTrace(idx, action_name, True, delta_keys=changed))

    if goal_predicate is not None:
        try:
            goal_ok = bool(goal_predicate(copy.deepcopy(state)))
        except Exception as exc:
            return _fail_result(plan_name, completed, total_steps, state, total_steps, f"goal_predicate_error: {type(exc).__name__}: {exc}", trace=trace)
        if not goal_ok:
            return _fail_result(plan_name, completed, total_steps, state, total_steps, "goal_not_met", trace=trace)

    final_score = float(score_fn(copy.deepcopy(state))) if score_fn is not None else _default_score(state, total_steps)
    return PlanSimulationResult(plan_name, True, completed, total_steps, state, round(final_score, 4), trace=tuple(trace))


def simulate_plan(
    initial_state: Mapping[str, Any],
    candidate_plans: Mapping[str, Sequence[Any]] | Sequence[Sequence[Any]],
    invariants: Sequence[InvariantFn] | Mapping[str, InvariantFn] | None = None,
    *,
    goal_predicate: Callable[[StateDict], bool] | None = None,
    score_fn: Callable[[StateDict], float] | None = None,
    max_steps: int = 256,
    check_initial: bool = True,
) -> dict[str, Any]:
    """Simulate candidate plans against isolated state copies and invariants, returning the best valid plan."""
    named_invariants = _normalize_invariants(invariants)
    plans_map: dict[str, Sequence[Any]] = (
        {str(k): v for k, v in candidate_plans.items()}
        if isinstance(candidate_plans, Mapping)
        else {f"plan_{i}": seq for i, seq in enumerate(candidate_plans)}
    )
    results = [
        _rollout_single_plan(
            name, initial_state, steps, named_invariants,
            goal_predicate=goal_predicate, score_fn=score_fn,
            max_steps=max(1, int(max_steps)), check_initial=check_initial,
        )
        for name, steps in plans_map.items()
    ]
    order = {name: idx for idx, name in enumerate(plans_map)}
    results.sort(key=lambda r: (not r.valid, -r.score, order[r.plan_name]))
    valid_plans = {r.plan_name: r.to_dict() for r in results if r.valid}
    rejected_plans = {r.plan_name: r.to_dict() for r in results if not r.valid}
    selected = results[0] if results and results[0].valid else None
    summary = (
        f"Selected '{selected.plan_name}' (score={selected.score}); {len(valid_plans)} valid, {len(rejected_plans)} rejected."
        if selected is not None
        else f"No valid plan found; {len(rejected_plans)} rejected."
    )
    return {
        "ok": selected is not None,
        "selected_plan": selected.plan_name if selected is not None else None,
        "selected_result": selected.to_dict() if selected is not None else None,
        "valid_plans": valid_plans,
        "rejected_plans": rejected_plans,
        "ranking": [{"plan_name": r.plan_name, "valid": r.valid, "score": r.score, "completed_steps": r.completed_steps} for r in results],
        "summary": summary,
    }


def simulate_goal_plan_execution(plan_dict: Mapping[str, Any], *, max_parallel: int = 3) -> dict[str, Any]:
    """Compile and simulate a GoalPlan DAG as topological-wave vs. declaration-order serial candidates."""
    cap = max(1, int(max_parallel))
    tasks = [
        {
            "id": str(t["id"]).strip(),
            "depends_on": [str(d).strip() for d in (t.get("depends_on") or ()) if str(d).strip()],
            "status": str(t.get("status") or "pending").strip().lower(),
        }
        for m in (plan_dict.get("milestones") or ()) if isinstance(m, Mapping)
        for t in (m.get("tasks") or ()) if isinstance(t, Mapping) and str(t.get("id") or "").strip()
    ]
    task_ids = {t["id"] for t in tasks}
    missing_deps = sorted({f"{t['id']}->{d}" for t in tasks for d in t["depends_on"] if d not in task_ids})
    pre_done = sorted({t["id"] for t in tasks if t["status"] in ("completed", "skipped")})
    init_state: StateDict = {
        "completed": pre_done, "in_flight": 0, "total_tasks": len(tasks),
        "done": len(pre_done) >= len(tasks), "deadlocked": False,
    }

    def _wave_steps() -> list[tuple[str, Callable[[StateDict], StateDict]]]:
        done, pending = set(pre_done), [t for t in tasks if t["id"] not in pre_done]
        steps: list[tuple[str, Callable[[StateDict], StateDict]]] = []
        wave_idx = 0
        while pending:
            ready = [t for t in pending if all(d in done for d in t["depends_on"])]
            if not ready:
                steps.append(("deadlock_detected", lambda s: {**s, "deadlocked": True}))
                break
            batch = [t["id"] for t in ready[:cap]]
            wave_idx += 1
            done.update(batch)
            pending = [t for t in pending if t["id"] not in batch]
            steps.append((f"wave_{wave_idx}_start", lambda s, n=len(batch): {**s, "in_flight": n}))
            steps.append((f"wave_{wave_idx}_finish", lambda s, ids=tuple(batch), fin=not pending: {**s, "completed": sorted(set(s["completed"]) | set(ids)), "in_flight": 0, "done": fin}))
        return steps

    def _serial_steps() -> list[tuple[str, Callable[[StateDict], StateDict]]]:
        pending = [t for t in tasks if t["id"] not in pre_done]
        return [
            (
                f"serial_{t['id']}",
                lambda s, tid=t["id"], req=tuple(t["depends_on"]), fin=(i == len(pending) - 1): (
                    {**s, "deadlocked": True}
                    if any(d not in s["completed"] for d in req)
                    else {**s, "completed": sorted(set(s["completed"]) | {tid}), "in_flight": 0, "done": fin}
                ),
            )
            for i, t in enumerate(pending)
        ]

    report = simulate_plan(
        init_state,
        {"topological_wave": _wave_steps(), "serial_order": _serial_steps()},
        invariants={"concurrency_bound": lambda s: 0 <= int(s.get("in_flight", 0)) <= cap, "no_deadlock": lambda s: not bool(s.get("deadlocked", False))},
        goal_predicate=lambda s: bool(s.get("done")),
    )
    report["total_tasks"] = len(tasks)
    report["missing_dependencies"] = missing_deps
    return report
