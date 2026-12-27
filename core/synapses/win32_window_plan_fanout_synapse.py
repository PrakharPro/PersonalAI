"""Event-driven synapse bridging win32_window FullscreenSnapshot events into plan_fanout_executor waves."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import inspect, logging, re, threading, time
from typing import Any

from core.belief_graph import BeliefGraph
from core.bus import Event, Priority
from plugins.senses.win32_window import (
    FullscreenDecision, FullscreenSnapshot, evaluate_fullscreen_state, get_last_snapshot,
    register_snapshot_hook as _win32_register_snapshot_hook, unregister_snapshot_hook as _win32_unregister_snapshot_hook,
)

logger = logging.getLogger(__name__)
VALID_WINDOW_EVENT_KINDS: tuple[str, ...] = ("fullscreen_enter", "fullscreen_exit", "fullscreen_active", "window_focus", "any")
VALID_STEP_FULLSCREEN_MODES: tuple[str, ...] = ("any", "require", "suppress", "only_on_exit")


@dataclass(frozen=True, slots=True)
class WindowPlanTriggerSpec:
    """Declarative rule binding a Win32 window/fullscreen event to a dependency-wave plan."""

    trigger_id: str; steps: tuple[Any, ...]; topic: str = "win32_window_branches"
    event_kind: str = "fullscreen_enter"; process_pattern: str = ""; title_pattern: str = ""
    class_pattern: str = ""; primary_monitor_only: bool = False; cooldown_s: float = 5.0
    max_concurrency: int = 4; allow_unknown_deps: bool = False; enabled: bool = True

    def __post_init__(self) -> None:
        kind = str(self.event_kind or "fullscreen_enter").strip().lower()
        if kind not in VALID_WINDOW_EVENT_KINDS:
            raise ValueError(f"Invalid window event_kind {kind!r}; expected one of: {', '.join(VALID_WINDOW_EVENT_KINDS)}")
        object.__setattr__(self, "event_kind", kind)
        object.__setattr__(self, "cooldown_s", max(0.0, float(self.cooldown_s)))
        object.__setattr__(self, "max_concurrency", max(1, int(self.max_concurrency)))
        object.__setattr__(self, "steps", tuple(dict(s) if isinstance(s, Mapping) else s for s in self.steps))

    def to_dict(self) -> dict[str, Any]:
        return {"trigger_id": self.trigger_id, "topic": self.topic, "event_kind": self.event_kind, "process_pattern": self.process_pattern, "title_pattern": self.title_pattern, "class_pattern": self.class_pattern, "primary_monitor_only": self.primary_monitor_only, "cooldown_s": self.cooldown_s, "max_concurrency": self.max_concurrency, "allow_unknown_deps": self.allow_unknown_deps, "enabled": self.enabled, "step_count": len(self.steps)}


@dataclass(frozen=True, slots=True)
class WindowPlanTriggerMatch:
    """Matched plan-fanout trigger with window transition metadata."""

    trigger: WindowPlanTriggerSpec; transition: str; is_fullscreen: bool
    fullscreen_reason: str; window_context: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"trigger_id": self.trigger.trigger_id, "topic": self.trigger.topic, "event_kind": self.trigger.event_kind, "transition": self.transition, "is_fullscreen": self.is_fullscreen, "fullscreen_reason": self.fullscreen_reason, "window_context": dict(self.window_context)}


def _pattern_matches(pattern: str, value: str) -> bool:
    pat, target = str(pattern or "").strip(), str(value or "")
    if not pat:
        return True
    if pat.startswith("re:"):
        try: return re.search(pat[3:], target, flags=re.IGNORECASE) is not None
        except re.error: return False
    return pat.lower() in target.lower()


def match_window_plan_trigger(
    spec: WindowPlanTriggerSpec, snap: FullscreenSnapshot, dec: FullscreenDecision, *, transition: str,
) -> WindowPlanTriggerMatch | None:
    """Return a WindowPlanTriggerMatch when snapshot and transition satisfy spec, else None."""
    if not spec.enabled:
        return None
    k = spec.event_kind
    if (
        (k == "fullscreen_enter" and transition != "fullscreen_enter")
        or (k == "fullscreen_exit" and transition != "fullscreen_exit")
        or (k == "fullscreen_active" and not dec.is_fullscreen)
        or (k == "window_focus" and (transition != "window_focus" or dec.is_fullscreen))
        or (k == "any" and transition == "steady")
        or (spec.primary_monitor_only and not snap.monitor_is_primary)
    ):
        return None
    if not (_pattern_matches(spec.process_pattern, snap.process) and _pattern_matches(spec.title_pattern, snap.title) and _pattern_matches(spec.class_pattern, snap.class_name)):
        return None
    ctx: dict[str, Any] = {"event_kind": spec.event_kind, "transition": transition, "is_fullscreen": bool(dec.is_fullscreen), "fullscreen_reason": str(dec.reason), "hwnd": int(snap.hwnd or 0), "pid": int(snap.pid or 0), "process": str(snap.process or ""), "title": str(snap.title or ""), "class_name": str(snap.class_name or ""), "monitor_is_primary": bool(snap.monitor_is_primary)}
    return WindowPlanTriggerMatch(spec, transition, bool(dec.is_fullscreen), str(dec.reason), ctx)


def filter_steps_for_window_state(
    steps: Sequence[Any], snap: FullscreenSnapshot, dec: FullscreenDecision, *, transition: str = "steady",
) -> list[Any]:
    """Filter candidate plan steps using optional ``when_fullscreen`` and ``window_guard`` metadata."""
    kept: list[Any] = []
    for step in steps:
        guard = step.get("window_guard") if isinstance(step, Mapping) else getattr(step, "window_guard", None)
        g = guard if isinstance(guard, Mapping) else {}
        raw_mode = g.get("when_fullscreen") or (step.get("when_fullscreen") if isinstance(step, Mapping) else getattr(step, "when_fullscreen", None)) or "any"
        mode = str(raw_mode).strip().lower()
        if mode not in VALID_STEP_FULLSCREEN_MODES: mode = "any"
        if (mode == "suppress" and dec.is_fullscreen) or (mode == "require" and not dec.is_fullscreen) or (mode == "only_on_exit" and transition != "fullscreen_exit"):
            continue
        if g and (
            (g.get("primary_monitor_only") and not snap.monitor_is_primary)
            or not _pattern_matches(str(g.get("process_pattern") or ""), snap.process)
            or not _pattern_matches(str(g.get("title_pattern") or ""), snap.title)
            or not _pattern_matches(str(g.get("class_pattern") or ""), snap.class_name)
        ):
            continue
        kept.append(step)
    return kept


def enrich_steps_with_window_context(steps: Sequence[Any], window_context: Mapping[str, Any]) -> list[Any]:
    """Attach a shallow copy of ``window_context`` to each Mapping step."""
    ctx_copy = dict(window_context)
    return [({**step, "window_context": dict(ctx_copy)} if isinstance(step, Mapping) else step) for step in steps]


class Win32WindowPlanFanoutSynapse:
    """Zero-polling event bridge dispatching Win32 window snapshots into plan_fanout_executor waves."""

    def __init__(
        self, *, runner: Callable[[Any], Awaitable[Any]] | None = None, belief_graph: BeliefGraph | None = None,
        bus: Any = None, primary_monitor_only: bool = False, bounds_tolerance_px: int = 2,
        default_cooldown_s: float = 5.0, clock: Callable[[], float] = time.monotonic,
        on_waves: Callable[[WindowPlanTriggerMatch, list[list[Any]]], Any] | None = None,
    ) -> None:
        self._runner, self._belief_graph, self._bus, self._on_waves = runner, belief_graph, bus, on_waves
        self._primary_monitor_only, self._bounds_tolerance_px = bool(primary_monitor_only), max(0, int(bounds_tolerance_px))
        self._default_cooldown_s, self._clock, self._lock = max(0.0, float(default_cooldown_s)), clock, threading.RLock()
        self._triggers: dict[str, WindowPlanTriggerSpec] = {}; self._cooldown_until: dict[str, float] = {}
        self._last_is_fullscreen: bool | None = None; self._last_key: tuple[int, str, str] = (0, "", "")
        self._last_snapshot: FullscreenSnapshot | None = None; self._last_decision: FullscreenDecision | None = None
        self._last_transition: str = "steady"; self._loop: asyncio.AbstractEventLoop | None = None
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._stats = {"snapshots_seen": 0, "fullscreen_enters": 0, "fullscreen_exits": 0, "triggers_matched": 0, "cooldown_skipped": 0, "waves_planned": 0, "waves_executed": 0, "waves_failed": 0, "branches_succeeded": 0, "branches_failed": 0}

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        if loop is not None and not loop.is_closed(): self._loop = loop

    def register_trigger(self, spec: WindowPlanTriggerSpec) -> WindowPlanTriggerSpec:
        with self._lock: self._triggers[spec.trigger_id] = spec
        return spec

    def unregister_trigger(self, trigger_id: str) -> bool:
        key = str(trigger_id or "").strip()
        with self._lock:
            self._cooldown_until.pop(key, None)
            return self._triggers.pop(key, None) is not None

    def list_triggers(self) -> list[dict[str, Any]]:
        with self._lock: return [s.to_dict() for s in self._triggers.values()]

    def filter_steps_for_current_window(self, steps: Sequence[Any], *, snapshot: FullscreenSnapshot | None = None) -> list[Any]:
        with self._lock:
            snap = snapshot if snapshot is not None else (self._last_snapshot or get_last_snapshot())
            trans, cached_dec = (self._last_transition if snapshot is None else "steady"), (self._last_decision if snapshot is None else None)
        if snap is None: return list(steps)
        dec = cached_dec or evaluate_fullscreen_state(snap, primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px)
        return filter_steps_for_window_state(steps, snap, dec, transition=trans)

    def _classify_transition(self, snap: FullscreenSnapshot, dec: FullscreenDecision) -> str:
        cur_fs, cur_key = bool(dec.is_fullscreen), (int(snap.hwnd or 0), str(snap.process or ""), str(snap.title or ""))
        with self._lock:
            prev_fs, prev_key = self._last_is_fullscreen, self._last_key
            self._last_is_fullscreen, self._last_key = cur_fs, cur_key
        if cur_fs and prev_fs is not True: return "fullscreen_enter"
        if not cur_fs and prev_fs is True: return "fullscreen_exit"
        return "fullscreen_active" if cur_fs else ("window_focus" if (cur_key[0] and cur_key != prev_key) else "steady")

    def _evaluate_matches(self, snap: FullscreenSnapshot) -> tuple[FullscreenDecision, str, list[WindowPlanTriggerMatch], int]:
        dec = evaluate_fullscreen_state(snap, primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px)
        trans = self._classify_transition(snap, dec)
        with self._lock:
            self._last_snapshot, self._last_decision, self._last_transition = snap, dec, trans
            self._stats["snapshots_seen"] += 1
            if trans in ("fullscreen_enter", "fullscreen_exit"):
                self._stats["fullscreen_enters" if trans == "fullscreen_enter" else "fullscreen_exits"] += 1
            specs = list(self._triggers.values())
        if (snap.hwnd == 0 or snap.is_shell_or_desktop or (snap.own_pid > 0 and snap.pid == snap.own_pid)) and trans != "fullscreen_exit":
            return dec, trans, [], 0
        now_m, matched, skipped = self._clock(), [], 0
        for spec in specs:
            hit = match_window_plan_trigger(spec, snap, dec, transition=trans)
            if hit is None: continue
            with self._lock:
                eff_cd = spec.cooldown_s if spec.cooldown_s is not None else self._default_cooldown_s
                if eff_cd > 0.0 and now_m < self._cooldown_until.get(spec.trigger_id, 0.0):
                    skipped += 1; self._stats["cooldown_skipped"] += 1; continue
                if eff_cd > 0.0: self._cooldown_until[spec.trigger_id] = now_m + eff_cd
                self._stats["triggers_matched"] += 1
            matched.append(hit)
        return dec, trans, matched, skipped

    def _emit_triggered(self, match: WindowPlanTriggerMatch, outcome: Mapping[str, Any]) -> None:
        if self._bus is None or not hasattr(self._bus, "emit_nowait"): return
        try:
            self._bus.emit_nowait(Event(
                topic="synapse.win32_window_plan_fanout.triggered",
                payload={**match.to_dict(), "ok": bool(outcome.get("ok")), "wave_count": int(outcome.get("wave_count", 0)), "succeeded_ids": list(outcome.get("succeeded_ids") or ()), "failed_ids": list(outcome.get("failed_ids") or ())},
                source="win32_window_plan_fanout_synapse", priority=Priority.HIGH,
            ))
        except Exception:
            logger.debug("Failed emitting win32_window_plan_fanout trigger event", exc_info=True)

    async def execute_matched_waves(
        self, match: WindowPlanTriggerMatch, *, snapshot: FullscreenSnapshot | None = None, decision: FullscreenDecision | None = None,
    ) -> dict[str, Any]:
        """Partition and optionally execute dependency waves for a matched window event."""
        from core.cognition.plan_fanout_executor import execute_independent_wave, partition_dependency_waves

        snap, dec = snapshot or self._last_snapshot, decision or self._last_decision
        filtered = filter_steps_for_window_state(match.trigger.steps, snap, dec, transition=match.transition) if (snap is not None and dec is not None) else list(match.trigger.steps)
        waves = partition_dependency_waves(enrich_steps_with_window_context(filtered, match.window_context), allow_unknown_deps=match.trigger.allow_unknown_deps, register_window_hook=False)
        with self._lock: self._stats["waves_planned"] += len(waves)
        if self._on_waves is not None:
            raw = self._on_waves(match, waves)
            res = await raw if inspect.isawaitable(raw) else raw
            ok = bool(res.get("ok", True)) if isinstance(res, Mapping) else (res is not False)
            with self._lock: self._stats["waves_executed" if ok else "waves_failed"] += len(waves)
            outcome: dict[str, Any] = {"ok": ok, "wave_count": len(waves), "waves": waves, "callback_result": res}
        elif self._runner is not None:
            wave_results, completed_ids, succ_ids, fail_ids, all_ok = [], set(), [], [], True
            for wave_idx, wave in enumerate(waves):
                w_done = None if (wave_idx == 0 and match.trigger.allow_unknown_deps) else set(completed_ids)
                w_res = await execute_independent_wave(
                    wave, self._runner, max_concurrency=match.trigger.max_concurrency, completed_ids=w_done,
                    wave_index=wave_idx, belief_graph=self._belief_graph, belief_topic=match.trigger.topic,
                )
                wave_results.append(w_res); succ_ids.extend(w_res["succeeded_ids"]); fail_ids.extend(w_res["failed_ids"])
                completed_ids.update(w_res["succeeded_ids"]); all_ok = all_ok and bool(w_res["ok"])
                with self._lock:
                    self._stats["waves_executed" if w_res["ok"] else "waves_failed"] += 1
                    self._stats["branches_succeeded"] += len(w_res["succeeded_ids"])
                    self._stats["branches_failed"] += len(w_res["failed_ids"])
            outcome = {"ok": all_ok, "wave_count": len(waves), "waves": waves, "wave_results": wave_results, "succeeded_ids": succ_ids, "failed_ids": fail_ids}
        else:
            outcome = {"ok": True, "planned_only": True, "wave_count": len(waves), "waves": waves}
        self._emit_triggered(match, outcome)
        return outcome

    async def _dispatch_matches(self, matches: list[WindowPlanTriggerMatch], *, snapshot: FullscreenSnapshot, decision: FullscreenDecision) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for match in matches:
            try: res = await self.execute_matched_waves(match, snapshot=snapshot, decision=decision)
            except Exception as exc:
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "wave_count": 0}
                with self._lock: self._stats["waves_failed"] += 1
            results.append({"match": match.to_dict(), "result": res})
        return results

    async def aprocess_snapshot(self, snapshot: FullscreenSnapshot) -> dict[str, Any]:
        self.bind_loop(asyncio.get_running_loop())
        dec, trans, matches, skipped = self._evaluate_matches(snapshot)
        dispatched = await self._dispatch_matches(matches, snapshot=snapshot, decision=dec) if matches else []
        return {"ok": True, "transition": trans, "is_fullscreen": bool(dec.is_fullscreen), "reason": str(dec.reason), "matched": len(matches), "cooldown_skipped": skipped, "dispatched": dispatched}

    def _schedule_dispatch(self, matches: list[WindowPlanTriggerMatch], *, snapshot: FullscreenSnapshot, decision: FullscreenDecision) -> bool:
        try: running = asyncio.get_running_loop()
        except RuntimeError: running = None
        target = running if (running is not None and not running.is_closed()) else self._loop
        if target is None or target.is_closed(): return False

        def _spawn() -> None:
            task = target.create_task(self._dispatch_matches(matches, snapshot=snapshot, decision=decision), name="synapse:win32_window_plan_fanout")
            self._pending_tasks.add(task); task.add_done_callback(self._pending_tasks.discard)

        if target is running: _spawn(); return True
        try: target.call_soon_threadsafe(_spawn); return True
        except RuntimeError: return False

    def on_snapshot_captured(self, snapshot: FullscreenSnapshot) -> dict[str, Any] | None:
        """Fast-path hook invoked after win32_window captures a snapshot; zero tasks if unmatched."""
        dec, trans, matches, _skipped = self._evaluate_matches(snapshot)
        if not matches: return None
        return {"queued": self._schedule_dispatch(matches, snapshot=snapshot, decision=dec), "transition": trans, "matched_triggers": [m.trigger.trigger_id for m in matches]}

    def detach(self) -> None:
        _win32_unregister_snapshot_hook(self.on_snapshot_captured)

    def stats(self) -> dict[str, int]:
        with self._lock: return dict(self._stats)


_DEFAULT_SYNAPSE_LOCK = threading.RLock()
_DEFAULT_SYNAPSE: Win32WindowPlanFanoutSynapse | None = None


def get_active_synapse() -> Win32WindowPlanFanoutSynapse | None:
    """Return the currently registered default synapse instance, if any."""
    with _DEFAULT_SYNAPSE_LOCK: return _DEFAULT_SYNAPSE


def _reset_default_synapse() -> None:
    """Detach and clear the module-level default synapse singleton."""
    global _DEFAULT_SYNAPSE
    with _DEFAULT_SYNAPSE_LOCK: syn, _DEFAULT_SYNAPSE = _DEFAULT_SYNAPSE, None
    if syn is not None: syn.detach()


def register_snapshot_hook(
    *, runner: Callable[[Any], Awaitable[Any]] | None = None, belief_graph: BeliefGraph | None = None,
    bus: Any = None, primary_monitor_only: bool = False, bounds_tolerance_px: int = 2,
    default_cooldown_s: float = 5.0, clock: Callable[[], float] = time.monotonic,
    on_waves: Callable[[WindowPlanTriggerMatch, list[list[Any]]], Any] | None = None,
    replay_last: bool = False, set_default: bool = False,
) -> Win32WindowPlanFanoutSynapse:
    """Idempotently attach the Win32 window snapshot hook to plan_fanout_executor."""
    global _DEFAULT_SYNAPSE
    has_ov = any((runner is not None, belief_graph is not None, bus is not None, on_waves is not None, primary_monitor_only, bounds_tolerance_px != 2, default_cooldown_s != 5.0, clock is not time.monotonic))
    with _DEFAULT_SYNAPSE_LOCK:
        if not has_ov and _DEFAULT_SYNAPSE is not None: syn = _DEFAULT_SYNAPSE
        else:
            syn = Win32WindowPlanFanoutSynapse(runner=runner, belief_graph=belief_graph, bus=bus, primary_monitor_only=primary_monitor_only, bounds_tolerance_px=bounds_tolerance_px, default_cooldown_s=default_cooldown_s, clock=clock, on_waves=on_waves)
            if set_default or _DEFAULT_SYNAPSE is None: _DEFAULT_SYNAPSE = syn
    try: syn.bind_loop(asyncio.get_running_loop())
    except RuntimeError: pass
    _win32_register_snapshot_hook(syn.on_snapshot_captured, replay_last=replay_last)
    return syn


async def default_fullscreen_branch_runner(step: Mapping[str, Any]) -> dict[str, Any]:
    """Execute headless, input-dependent fullscreen branch logic without UI decoration."""
    sid = str(step.get("id") or "step")
    wctx = step.get("window_context") if isinstance(step.get("window_context"), Mapping) else {}
    proc, title = str(wctx.get("process") or ""), str(wctx.get("title") or "")
    reason, is_fs = str(wctx.get("fullscreen_reason") or "unknown"), bool(wctx.get("is_fullscreen"))
    if sid == "suppress_ui_decorations":
        return {"id": sid, "ok": True, "output": f"decorations={'suppressed' if is_fs else 'enabled'} reason={reason}"}
    if sid == "capture_window_profile":
        mon = "primary" if wctx.get("monitor_is_primary", True) else "secondary"
        return {"id": sid, "ok": True, "output": f"profile={proc or 'unknown'} title={title[:48]} monitor={mon} reason={reason}"}
    return {"id": sid, "ok": True, "output": f"plan_ready branch={sid} process={proc or 'unknown'} fullscreen={is_fs}"}


def build_default_fullscreen_trigger() -> WindowPlanTriggerSpec:
    """Return the default 2-wave headless branch plan triggered on fullscreen entry."""
    return WindowPlanTriggerSpec(
        trigger_id="fullscreen_enter_branch_plan", topic="win32_fullscreen_branches", event_kind="fullscreen_enter", cooldown_s=2.0,
        steps=(
            {"id": "capture_window_profile", "title": "Capture Fullscreen Window Profile", "depends_on": [], "when_fullscreen": "require"},
            {"id": "suppress_ui_decorations", "title": "Suppress UI Decorations", "depends_on": [], "when_fullscreen": "require"},
            {"id": "commit_headless_branch_plan", "title": "Commit Headless Branch Plan", "depends_on": ["capture_window_profile", "suppress_ui_decorations"], "when_fullscreen": "require"},
        ),
    )


def bootstrap_win32_plan_fanout_synapse(
    *, bus: Any = None, loop: asyncio.AbstractEventLoop | None = None, belief_graph: BeliefGraph | None = None,
    primary_monitor_only: bool = False, bounds_tolerance_px: int = 2,
) -> Win32WindowPlanFanoutSynapse:
    """Instantiate, loop-bind, and register the default fullscreen plan-fanout synapse."""
    syn = register_snapshot_hook(runner=default_fullscreen_branch_runner, belief_graph=belief_graph, bus=bus, primary_monitor_only=primary_monitor_only, bounds_tolerance_px=bounds_tolerance_px, set_default=True)
    if loop is not None: syn.bind_loop(loop)
    if "fullscreen_enter_branch_plan" not in {t["trigger_id"] for t in syn.list_triggers()}:
        syn.register_trigger(build_default_fullscreen_trigger())
    return syn
