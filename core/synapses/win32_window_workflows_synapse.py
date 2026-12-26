"""Event-driven synapse bridging win32_window FullscreenSnapshot events into WorkflowEngine."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import json, logging, re, threading, time, weakref
from typing import Any

from core.bus import Event, Priority
from plugins.senses.win32_window import (
    FullscreenDecision,
    FullscreenSnapshot,
    evaluate_fullscreen_state,
    register_snapshot_hook as _win32_register_snapshot_hook,
    unregister_snapshot_hook as _win32_unregister_snapshot_hook,
)

logger = logging.getLogger(__name__)
VALID_WINDOW_EVENT_KINDS: tuple[str, ...] = ("fullscreen_enter", "fullscreen_exit", "fullscreen_active", "window_focus", "any")
_TEMPLATE_BRACE_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


@dataclass(frozen=True, slots=True)
class WindowTriggerSpec:
    """Declarative rule binding a Win32 window/fullscreen event to a workflow or node."""
    trigger_id: str; workflow_id: str; node_id: str = ""; event_kind: str = "fullscreen_enter"
    process_pattern: str = ""; title_pattern: str = ""; class_pattern: str = ""
    primary_monitor_only: bool = False; cooldown_s: float = 5.0; enabled: bool = True; input_template: str = ""

    def __post_init__(self) -> None:
        kind = str(self.event_kind or "fullscreen_enter").strip().lower()
        if kind not in VALID_WINDOW_EVENT_KINDS:
            raise ValueError(f"Invalid window event_kind {kind!r}; expected one of: {', '.join(VALID_WINDOW_EVENT_KINDS)}")
        object.__setattr__(self, "event_kind", kind)
        object.__setattr__(self, "cooldown_s", max(0.0, float(self.cooldown_s)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger_id": self.trigger_id, "workflow_id": self.workflow_id, "node_id": self.node_id,
            "event_kind": self.event_kind, "process_pattern": self.process_pattern,
            "title_pattern": self.title_pattern, "class_pattern": self.class_pattern,
            "primary_monitor_only": self.primary_monitor_only, "cooldown_s": self.cooldown_s,
            "enabled": self.enabled, "input_template": self.input_template,
        }


@dataclass(frozen=True, slots=True)
class WindowTriggerMatch:
    """Matched trigger along with transition metadata and rendered workflow input."""
    trigger: WindowTriggerSpec; transition: str; is_fullscreen: bool; fullscreen_reason: str; rendered_input: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger_id": self.trigger.trigger_id, "workflow_id": self.trigger.workflow_id,
            "node_id": self.trigger.node_id, "event_kind": self.trigger.event_kind,
            "transition": self.transition, "is_fullscreen": self.is_fullscreen,
            "fullscreen_reason": self.fullscreen_reason, "rendered_input": self.rendered_input,
        }


def _pattern_matches(pattern: str, value: str) -> bool:
    pat, target = str(pattern or "").strip(), str(value or "")
    if not pat:
        return True
    if pat.startswith("re:"):
        try:
            return re.search(pat[3:], target, flags=re.IGNORECASE) is not None
        except re.error:
            return False
    return pat.lower() in target.lower()


def _render_trigger_input(spec: WindowTriggerSpec, snap: FullscreenSnapshot, dec: FullscreenDecision, trans: str) -> str:
    ctx: dict[str, Any] = {
        "event_kind": spec.event_kind, "transition": trans, "is_fullscreen": bool(dec.is_fullscreen),
        "fullscreen_reason": str(dec.reason), "hwnd": int(snap.hwnd or 0), "pid": int(snap.pid or 0),
        "process": str(snap.process or ""), "title": str(snap.title or ""),
        "class_name": str(snap.class_name or ""), "monitor_is_primary": bool(snap.monitor_is_primary),
    }
    tpl = str(spec.input_template or "").strip()
    if not tpl:
        return json.dumps(ctx, ensure_ascii=False)
    return _TEMPLATE_BRACE_RE.sub(lambda m: str(ctx[m.group(1)]) if m.group(1) in ctx else m.group(0), tpl)


def extract_workflow_window_triggers(workflows: Sequence[Mapping[str, Any]], *, default_cooldown_s: float = 5.0) -> list[WindowTriggerSpec]:
    """Discover window/fullscreen triggers declared in workflow node configs or tags."""
    specs: list[WindowTriggerSpec] = []
    seen: set[str] = set()
    for wf in workflows:
        wf_id = str(wf.get("id") or "").strip() if isinstance(wf, Mapping) else ""
        if not wf_id:
            continue
        raw_nodes = wf.get("nodes")
        if isinstance(raw_nodes, Sequence) and not isinstance(raw_nodes, (str, bytes)):
            for idx, node in enumerate(raw_nodes):
                cfg = node.get("config") if isinstance(node, Mapping) else None
                rt = cfg.get("window_trigger") if isinstance(cfg, Mapping) else None
                if not isinstance(rt, Mapping):
                    continue
                nid = str(node.get("id") or f"step_{idx + 1}").strip()
                tid = str(rt.get("trigger_id") or f"wf:{wf_id}:node:{nid}").strip()
                kind = str(rt.get("event_kind") or "fullscreen_enter").strip().lower()
                if tid in seen or kind not in VALID_WINDOW_EVENT_KINDS:
                    continue
                seen.add(tid)
                specs.append(WindowTriggerSpec(
                    trigger_id=tid, workflow_id=wf_id, node_id=nid if bool(rt.get("single_node", False)) else "",
                    event_kind=kind, process_pattern=str(rt.get("process_pattern") or ""),
                    title_pattern=str(rt.get("title_pattern") or ""), class_pattern=str(rt.get("class_pattern") or ""),
                    primary_monitor_only=bool(rt.get("primary_monitor_only", False)),
                    cooldown_s=float(rt.get("cooldown_s", default_cooldown_s)),
                    enabled=bool(rt.get("enabled", True)), input_template=str(rt.get("input_template") or ""),
                ))
        raw_tags = wf.get("tags")
        if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes)):
            t_ev = t_proc = t_title = t_cls = ""
            for raw_tag in raw_tags:
                tag = str(raw_tag or "").strip()
                if not tag.lower().startswith("trigger:"):
                    continue
                rest = tag[8:].strip()
                low = rest.lower()
                if low in VALID_WINDOW_EVENT_KINDS: t_ev = low
                elif low.startswith("process:"): t_proc = rest[8:].strip()
                elif low.startswith("title:"): t_title = rest[6:].strip()
                elif low.startswith("class:"): t_cls = rest[6:].strip()
            if t_ev and (tid := f"wf:{wf_id}:tag:{t_ev}") not in seen:
                seen.add(tid)
                specs.append(WindowTriggerSpec(
                    trigger_id=tid, workflow_id=wf_id, event_kind=t_ev, process_pattern=t_proc,
                    title_pattern=t_title, class_pattern=t_cls, cooldown_s=default_cooldown_s,
                ))
    return specs


def match_window_trigger(
    spec: WindowTriggerSpec, snap: FullscreenSnapshot, dec: FullscreenDecision, *, transition: str,
) -> WindowTriggerMatch | None:
    """Return a WindowTriggerMatch when snapshot and transition satisfy spec, else None."""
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
    return WindowTriggerMatch(spec, transition, bool(dec.is_fullscreen), str(dec.reason), _render_trigger_input(spec, snap, dec, transition))


class Win32WindowWorkflowsSynapse:
    """Zero-polling event bridge dispatching Win32 window snapshots to WorkflowEngine."""

    def __init__(
        self, *, engine: Any = None, bus: Any = None, primary_monitor_only: bool = False,
        bounds_tolerance_px: int = 2, default_cooldown_s: float = 5.0, clock: Callable[[], float] = time.monotonic,
        on_match: Callable[[WindowTriggerMatch, Any], Awaitable[Mapping[str, Any]]] | None = None,
    ) -> None:
        self._engine_ref: weakref.ReferenceType[Any] | None = weakref.ref(engine) if engine is not None else None
        self._bus, self._on_match, self._primary_monitor_only = bus, on_match, bool(primary_monitor_only)
        self._bounds_tolerance_px, self._default_cooldown_s = max(0, int(bounds_tolerance_px)), max(0.0, float(default_cooldown_s))
        self._clock, self._lock = clock, threading.RLock()
        self._triggers: dict[str, WindowTriggerSpec] = {}; self._node_bindings: dict[str, Any] = {}; self._cooldown_until: dict[str, float] = {}
        self._last_is_fullscreen: bool | None = None; self._last_key: tuple[int, str, str] = (0, "", "")
        self._loop: asyncio.AbstractEventLoop | None = None; self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._stats = {"snapshots_seen": 0, "fullscreen_enters": 0, "fullscreen_exits": 0, "triggers_matched": 0, "cooldown_skipped": 0, "workflows_triggered": 0, "workflows_failed": 0}

    def _get_engine(self) -> Any:
        return self._engine_ref() if self._engine_ref is not None else None

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        if loop is not None and not loop.is_closed():
            self._loop = loop

    def register_trigger(self, spec: WindowTriggerSpec, *, node: Any = None) -> WindowTriggerSpec:
        with self._lock:
            self._triggers[spec.trigger_id] = spec
            if node is not None: self._node_bindings[spec.trigger_id] = node
            else: self._node_bindings.pop(spec.trigger_id, None)
        return spec

    def unregister_trigger(self, trigger_id: str) -> bool:
        key = str(trigger_id or "").strip()
        with self._lock:
            self._node_bindings.pop(key, None)
            self._cooldown_until.pop(key, None)
            return self._triggers.pop(key, None) is not None

    def list_triggers(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self._collect_triggers()]

    def _collect_triggers(self) -> list[WindowTriggerSpec]:
        with self._lock:
            out = list(self._triggers.values())
            seen = {s.trigger_id for s in out}
        engine = self._get_engine()
        if engine is not None and hasattr(engine, "list_workflows"):
            try:
                discovered = extract_workflow_window_triggers(engine.list_workflows(), default_cooldown_s=self._default_cooldown_s)
            except Exception:
                discovered = []
            for spec in discovered:
                if spec.trigger_id not in seen:
                    seen.add(spec.trigger_id)
                    out.append(spec)
        return out

    def _classify_transition(self, snap: FullscreenSnapshot, dec: FullscreenDecision) -> str:
        cur_fs, cur_key = bool(dec.is_fullscreen), (int(snap.hwnd or 0), str(snap.process or ""), str(snap.title or ""))
        with self._lock:
            prev_fs, prev_key = self._last_is_fullscreen, self._last_key
            self._last_is_fullscreen, self._last_key = cur_fs, cur_key
        if cur_fs and prev_fs is not True: return "fullscreen_enter"
        if not cur_fs and prev_fs is True: return "fullscreen_exit"
        return "fullscreen_active" if cur_fs else ("window_focus" if (cur_key[0] and cur_key != prev_key) else "steady")

    def _evaluate_matches(self, snap: FullscreenSnapshot) -> tuple[FullscreenDecision, str, list[WindowTriggerMatch], int]:
        dec = evaluate_fullscreen_state(snap, primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px)
        trans = self._classify_transition(snap, dec)
        with self._lock:
            self._stats["snapshots_seen"] += 1
            if trans in ("fullscreen_enter", "fullscreen_exit"):
                self._stats["fullscreen_enters" if trans == "fullscreen_enter" else "fullscreen_exits"] += 1
        ignored = snap.hwnd == 0 or snap.is_shell_or_desktop or (snap.own_pid > 0 and snap.pid == snap.own_pid)
        if ignored and trans != "fullscreen_exit":
            return dec, trans, [], 0
        now_m, matched, skipped = self._clock(), [], 0
        for spec in self._collect_triggers():
            hit = match_window_trigger(spec, snap, dec, transition=trans)
            if hit is None:
                continue
            with self._lock:
                if spec.cooldown_s > 0.0 and now_m < self._cooldown_until.get(spec.trigger_id, 0.0):
                    skipped += 1; self._stats["cooldown_skipped"] += 1; continue
                if spec.cooldown_s > 0.0: self._cooldown_until[spec.trigger_id] = now_m + spec.cooldown_s
                self._stats["triggers_matched"] += 1
            matched.append(hit)
        return dec, trans, matched, skipped

    def _emit_triggered(self, match: WindowTriggerMatch, result: Mapping[str, Any]) -> None:
        bus = self._bus or getattr(self._get_engine(), "_bus", None)
        if bus is None or not hasattr(bus, "emit_nowait"):
            return
        try:
            bus.emit_nowait(Event(
                topic="synapse.win32_window_workflows.triggered",
                payload={**match.to_dict(), "ok": bool(result.get("ok")), "run_id": result.get("id"), "status": result.get("status")},
                source="win32_window_workflows_synapse", priority=Priority.HIGH,
            ))
        except Exception:
            logger.debug("Failed emitting win32_window_workflows trigger event", exc_info=True)

    async def _dispatch_matches(self, matches: list[WindowTriggerMatch]) -> list[dict[str, Any]]:
        engine, on_match = self._get_engine(), self._on_match
        if on_match is None and engine is None:
            return []
        results: list[dict[str, Any]] = []
        for match in matches:
            spec, tid = match.trigger, f"win32:{match.trigger.trigger_id}"
            with self._lock:
                bound = self._node_bindings.get(spec.trigger_id)
            try:
                if on_match is not None:
                    res = await on_match(match, bound)
                elif bound is not None and hasattr(engine, "run_node"):
                    res = await engine.run_node(bound, initial_input=match.rendered_input, thread_id=tid, workflow_id=spec.workflow_id or f"win32_node_{spec.trigger_id}", workflow_name=f"Window Trigger: {spec.trigger_id}")
                elif spec.node_id and hasattr(engine, "run_node") and hasattr(engine, "get_workflow"):
                    wf = engine.get_workflow(spec.workflow_id)
                    target = next((n for n in (wf or {}).get("nodes", ()) if isinstance(n, Mapping) and n.get("id") == spec.node_id), None)
                    res = await engine.run_node(target, initial_input=match.rendered_input, thread_id=tid, workflow_id=spec.workflow_id, workflow_name=str((wf or {}).get("name") or spec.workflow_id)) if target is not None else await engine.run_workflow(spec.workflow_id, initial_input=match.rendered_input, thread_id=tid)
                else:
                    res = await engine.run_workflow(spec.workflow_id, initial_input=match.rendered_input, thread_id=tid)
            except Exception as exc:
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "status": "failed"}
            with self._lock:
                self._stats["workflows_triggered" if res.get("ok") else "workflows_failed"] += 1
            self._emit_triggered(match, res)
            results.append({"match": match.to_dict(), "result": res})
        return results

    async def aprocess_snapshot(self, snapshot: FullscreenSnapshot) -> dict[str, Any]:
        self.bind_loop(asyncio.get_running_loop())
        dec, trans, matches, skipped = self._evaluate_matches(snapshot)
        dispatched = await self._dispatch_matches(matches) if matches else []
        return {"ok": True, "transition": trans, "is_fullscreen": bool(dec.is_fullscreen), "reason": str(dec.reason), "matched": len(matches), "cooldown_skipped": skipped, "dispatched": dispatched}

    def _schedule_dispatch(self, matches: list[WindowTriggerMatch]) -> bool:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        target = running if (running is not None and not running.is_closed()) else self._loop
        if target is None or target.is_closed():
            return False

        def _spawn() -> None:
            task = target.create_task(self._dispatch_matches(matches), name="synapse:win32_window_workflows")
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)

        if target is running:
            _spawn()
            return True
        try:
            target.call_soon_threadsafe(_spawn)
            return True
        except RuntimeError:
            return False

    def on_snapshot_captured(self, snapshot: FullscreenSnapshot) -> dict[str, Any] | None:
        """Fast-path hook invoked after win32_window captures a snapshot; zero tasks if unmatched."""
        _dec, trans, matches, _skipped = self._evaluate_matches(snapshot)
        if not matches:
            return None
        return {"queued": self._schedule_dispatch(matches), "transition": trans, "matched_triggers": [m.trigger.trigger_id for m in matches]}

    def detach(self) -> None:
        _win32_unregister_snapshot_hook(self.on_snapshot_captured)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)


def register_snapshot_hook(
    engine: Any = None, *, bus: Any = None, primary_monitor_only: bool = False,
    bounds_tolerance_px: int = 2, default_cooldown_s: float = 5.0, clock: Callable[[], float] = time.monotonic,
    on_match: Callable[[WindowTriggerMatch, Any], Awaitable[Mapping[str, Any]]] | None = None,
) -> Win32WindowWorkflowsSynapse:
    """Idempotently attach the Win32 window snapshot hook to a WorkflowEngine or on_match callback."""
    has_ov = on_match is not None or bus is not None or primary_monitor_only or bounds_tolerance_px != 2 or default_cooldown_s != 5.0 or clock is not time.monotonic
    existing = getattr(engine, "_win32_window_synapse", None) if engine is not None else None
    if isinstance(existing, Win32WindowWorkflowsSynapse) and not has_ov:
        try: existing.bind_loop(asyncio.get_running_loop())
        except RuntimeError: pass
        _win32_register_snapshot_hook(existing.on_snapshot_captured)
        return existing
    synapse = Win32WindowWorkflowsSynapse(
        engine=engine, bus=bus if bus is not None else (getattr(engine, "_bus", None) if engine is not None else None),
        primary_monitor_only=primary_monitor_only, bounds_tolerance_px=bounds_tolerance_px,
        default_cooldown_s=default_cooldown_s, clock=clock, on_match=on_match,
    )
    try: synapse.bind_loop(asyncio.get_running_loop())
    except RuntimeError: pass
    if engine is not None:
        setattr(engine, "_win32_window_synapse", synapse)
        weakref.finalize(engine, _win32_unregister_snapshot_hook, synapse.on_snapshot_captured)
    _win32_register_snapshot_hook(synapse.on_snapshot_captured)
    return synapse
