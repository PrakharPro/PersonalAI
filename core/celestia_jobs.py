from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Any, Final
import uuid

from core.bus import Event, Priority

logger = logging.getLogger("desktop_friend.celestia_jobs")

TERMINAL_PHASES: Final[frozenset[str]] = frozenset({"completed", "cancelled", "errored", "timed_out"})

JOB_CEILINGS_S: Final[dict[str, float]] = {
    "chamber": 180.0,
    "tot": 180.0,
    "arena": 180.0,
    "evolver": 180.0,
    "trial": 180.0,
    "immune": 180.0,
    "sentinel": 180.0,
    "oversight": 180.0,
    "pulse": 180.0,
    "conclave_action": 180.0,
    "decree": 420.0,
    "conclave": 420.0,
    "audience": 420.0,
    "ouroboros": 420.0,
}

DEFAULT_CEILING_S: Final[float] = 180.0


def _sanitize_json(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return str(obj)


@dataclass
class CelestiaJob:
    run_id: str
    kind: str
    label: str
    phase: str = "connecting"
    entity_id: str | None = None
    meeting_id: str | None = None
    domain: str | None = None
    started_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    status_detail: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    traces: list[dict[str, Any]] = field(default_factory=list)
    stream_text: str = ""
    stream_thinking: str = ""
    partial_data: dict[str, Any] = field(default_factory=dict)
    result: Any = None
    error: str | None = None
    cancellable: bool = True
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[Any] | None = None

    def to_snapshot(self, *, include_result: bool = True) -> dict[str, Any]:
        snap: dict[str, Any] = {
            "run_id": self.run_id,
            "kind": self.kind,
            "label": self.label,
            "phase": self.phase,
            "entity_id": self.entity_id,
            "meeting_id": self.meeting_id,
            "domain": self.domain,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "status_detail": self.status_detail,
            "steps": _sanitize_json(list(self.steps)),
            "traces": _sanitize_json(list(self.traces)),
            "stream_text": self.stream_text,
            "stream_thinking": self.stream_thinking,
            "partial_data": _sanitize_json(dict(self.partial_data)),
            "error": self.error,
            "cancellable": self.cancellable and self.phase not in TERMINAL_PHASES,
        }
        if include_result:
            snap["result"] = _sanitize_json(self.result)
        return snap


class CelestiaJobRegistry:
    """Thread-safe registry for long-running Celestia operations with streaming, snapshots, and cooperative cancellation."""

    def __init__(self, *, bus: Any = None, max_history: int = 30) -> None:
        self._bus = bus
        self._bound_bus_id: int | None = None
        self._bus_unsubs: list[Any] = []
        self._max_history = max(10, int(max_history))
        self._lock = threading.RLock()
        self._jobs: dict[str, CelestiaJob] = {}
        self._order: list[str] = []
        if bus is not None:
            self.bind_bus(bus)

    def bind_bus(self, bus: Any) -> None:
        self._bus = bus
        if bus is None or not hasattr(bus, "subscribe"):
            return
        bid = id(bus)
        if self._bound_bus_id == bid:
            return
        for u in self._bus_unsubs:
            try:
                u()
            except Exception:
                pass
        self._bus_unsubs.clear()
        self._bound_bus_id = bid

        def _on_domain_evt(evt: Any) -> None:
            topic = str(getattr(evt, "topic", "") or "")
            p = getattr(evt, "payload", None)
            if not isinstance(p, Mapping):
                return
            rid = str(p.get("run_id") or "").strip()
            with self._lock:
                job = self._jobs.get(rid) if rid else None
                if job is None and topic == "ouroboros.cycle.progress":
                    for cand_id in reversed(self._order):
                        cand = self._jobs.get(cand_id)
                        if cand and cand.kind == "ouroboros" and cand.phase not in TERMINAL_PHASES:
                            job = cand
                            break
                if job is None or job.phase in TERMINAL_PHASES:
                    return
                now = time.time()
                job.updated_at = now
                if topic == "celestia.shade.decree_stage_started":
                    idx = int(p.get("stage_index", 0) or 0)
                    tot = int(p.get("total_stages", len(job.steps) or 5) or 5)
                    sid = str(p.get("shade_id") or "")
                    nm = str(p.get("name") or sid)
                    if p.get("decree_id"):
                        job.partial_data["decree_id"] = str(p["decree_id"])
                    job.phase = "shade_stage"
                    job.status_detail = f"Stage {idx + 1}/{tot} · {nm}"
                    job.partial_data["active_stage_index"] = idx
                    job.partial_data["active_stage_shade_id"] = sid
                    job.partial_data["active_stage_stream_text"] = ""
                    job.partial_data["active_stage_thinking"] = ""
                    for i, st in enumerate(job.steps):
                        if i < idx and st.get("status") != "completed":
                            st["status"] = "completed"
                        elif i == idx:
                            st["status"] = "running"
                            st["started_at_ms"] = int(now * 1000)
                elif topic == "celestia.shade.decree_stage":
                    idx = int(p.get("stage_index", 0) or 0)
                    stages = list(job.partial_data.get("stages") or [])
                    stage_rec = {k: v for k, v in p.items() if k not in ("run_id", "thread_id", "decree_id")}
                    stages = [s for s in stages if int(s.get("stage_index", -1)) != idx]
                    stages.append(stage_rec)
                    stages.sort(key=lambda s: int(s.get("stage_index", 0)))
                    job.partial_data["stages"] = stages
                    job.partial_data["active_stage_stream_text"] = ""
                    job.partial_data["active_stage_thinking"] = ""
                    if 0 <= idx < len(job.steps):
                        job.steps[idx]["status"] = "completed"
                elif topic == "celestia.tree.update":
                    ph = str(p.get("phase") or "expand")
                    job.phase = "tree_phase"
                    job.status_detail = f"Tree-of-Thought · {ph} (depth {p.get('depth', 1)})"
                    job.partial_data["tree_phase"] = ph
                    if isinstance(p.get("nodes"), list):
                        job.partial_data["nodes"] = list(p["nodes"])
                elif topic == "celestia.tree.branch_done":
                    node = p.get("node")
                    if isinstance(node, Mapping):
                        nodes = list(job.partial_data.get("nodes") or [])
                        nid = str(node.get("id") or "")
                        nodes = [n for n in nodes if str(n.get("id") or "") != nid]
                        nodes.append(dict(node))
                        job.partial_data["nodes"] = nodes
                        job.phase = "tree_phase"
                        job.status_detail = f"Branch verified · {node.get('title') or nid} ({round(float(node.get('score') or 0))})"
                elif topic == "arena.round.update":
                    rnd = str(p.get("round") or "blue_vs_red")
                    job.phase = "arena_round"
                    job.status_detail = f"Arena · {rnd.replace('_', ' ')}"
                    job.partial_data["round"] = rnd
                elif topic == "arena.role.done":
                    role = str(p.get("role") or "")
                    txt = str(p.get("text") or p.get("summary") or "")
                    if role == "blue":
                        job.partial_data["blue_done"] = True
                        job.partial_data["blue_defense"] = txt
                        job.status_detail = "Blue-Team Advocate complete"
                    elif role == "red":
                        job.partial_data["red_done"] = True
                        job.partial_data["red_attack"] = txt
                        job.status_detail = "Red-Team Stress-Tester complete"
                elif topic == "ouroboros.cycle.progress":
                    ph = str(p.get("phase") or "digest")
                    st = str(p.get("status") or "running")
                    job.phase = "cycle_phase"
                    job.status_detail = f"Ouroboros · {ph} ({st})"
                    phases_map = dict(job.partial_data.get("phases") or {})
                    phases_map[ph] = st
                    job.partial_data["phases"] = phases_map
                    job.partial_data["active_phase"] = ph

        for tp in (
            "celestia.shade.decree_stage_started",
            "celestia.shade.decree_stage",
            "celestia.tree.update",
            "celestia.tree.branch_done",
            "arena.round.update",
            "arena.role.done",
            "ouroboros.cycle.progress",
        ):
            try:
                u = bus.subscribe(tp, _on_domain_evt)
                if callable(u):
                    self._bus_unsubs.append(u)
            except Exception:
                pass

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        bus = self._bus
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="celestia_jobs", priority=priority)
        if hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(bus.publish(ev))
            except Exception:
                pass

    def _prune_locked(self) -> None:
        terminal_ids = [rid for rid in self._order if rid in self._jobs and self._jobs[rid].phase in TERMINAL_PHASES]
        excess = len(terminal_ids) - self._max_history
        if excess <= 0:
            return
        for rid in terminal_ids[:excess]:
            self._jobs.pop(rid, None)
            try:
                self._order.remove(rid)
            except ValueError:
                pass

    def create_job(
        self,
        kind: str,
        *,
        run_id: str | None = None,
        label: str = "",
        entity_id: str | None = None,
        meeting_id: str | None = None,
        domain: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        partial_data: dict[str, Any] | None = None,
        status_detail: str = "",
        cancellable: bool = True,
        emit_started: bool = True,
    ) -> CelestiaJob:
        clean_rid = str(run_id or "").strip() or f"cel_{uuid.uuid4().hex[:10]}"
        now = time.time()
        job = CelestiaJob(
            run_id=clean_rid,
            kind=str(kind or "chamber").strip(),
            label=str(label or kind or "Celestia Operation").strip(),
            phase="connecting",
            entity_id=(str(entity_id).strip() if entity_id else None),
            meeting_id=(str(meeting_id).strip() if meeting_id else None),
            domain=(str(domain).strip() if domain else None),
            started_at=now,
            updated_at=now,
            status_detail=str(status_detail or "Initializing...").strip(),
            steps=list(steps or []),
            partial_data=dict(partial_data or {}),
            cancellable=bool(cancellable),
        )
        with self._lock:
            self._jobs[clean_rid] = job
            if clean_rid in self._order:
                self._order.remove(clean_rid)
            self._order.append(clean_rid)
            self._prune_locked()
            snap = job.to_snapshot(include_result=False)
        if emit_started:
            self._emit("celestia.job.started", snap, priority=Priority.HIGH)
        return job

    def get_job(self, run_id: str) -> CelestiaJob | None:
        with self._lock:
            return self._jobs.get(str(run_id or "").strip())

    def is_terminal(self, run_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(str(run_id or "").strip())
            return job is None or job.phase in TERMINAL_PHASES

    def update_phase(
        self,
        run_id: str,
        phase: str,
        *,
        status_detail: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        partial_patch: Mapping[str, Any] | None = None,
        meeting_id: str | None = None,
        emit: bool = True,
    ) -> bool:
        rid = str(run_id or "").strip()
        with self._lock:
            job = self._jobs.get(rid)
            if job is None or job.phase in TERMINAL_PHASES:
                return False
            job.phase = str(phase or job.phase)
            job.updated_at = time.time()
            if status_detail is not None:
                job.status_detail = str(status_detail)
            if steps is not None:
                job.steps = list(steps)
            if meeting_id:
                job.meeting_id = str(meeting_id)
            if partial_patch:
                job.partial_data.update(dict(partial_patch))
            snap = job.to_snapshot(include_result=False)
        if emit:
            self._emit("celestia.job.progress", snap)
        return True

    def append_delta(
        self,
        run_id: str,
        *,
        text_delta: str = "",
        thinking_delta: str = "",
        stage_index: int | None = None,
        entity_id: str | None = None,
    ) -> bool:
        rid = str(run_id or "").strip()
        with self._lock:
            job = self._jobs.get(rid)
            if job is None or job.phase in TERMINAL_PHASES:
                return False
            now = time.time()
            job.updated_at = now
            if text_delta:
                job.stream_text += text_delta
                if stage_index is not None:
                    job.partial_data["active_stage_index"] = stage_index
                    job.partial_data["active_stage_stream_text"] = (
                        str(job.partial_data.get("active_stage_stream_text") or "") + text_delta
                    )
                if job.phase in ("queued", "connecting", "thinking", "tool_activity"):
                    job.phase = "streaming"
            if thinking_delta:
                job.stream_thinking += thinking_delta
                if stage_index is not None:
                    job.partial_data["active_stage_thinking"] = (
                        str(job.partial_data.get("active_stage_thinking") or "") + thinking_delta
                    )
                if job.phase in ("queued", "connecting"):
                    job.phase = "thinking"
            eff_ent = entity_id or job.entity_id

        if text_delta:
            self._emit(
                "celestia.stream.delta",
                {
                    "run_id": rid,
                    "entity_id": eff_ent,
                    "stage_index": stage_index,
                    "delta": text_delta,
                },
                priority=Priority.HIGH,
            )
        if thinking_delta:
            self._emit(
                "celestia.stream.thinking",
                {
                    "run_id": rid,
                    "entity_id": eff_ent,
                    "stage_index": stage_index,
                    "delta": thinking_delta,
                },
                priority=Priority.HIGH,
            )
        return True

    def record_tool(
        self,
        run_id: str,
        tool_name: str,
        *,
        trace_id: str | None = None,
        status: str = "running",
        args_preview: str = "",
        summary: str = "",
        output_preview: str = "",
        duration_ms: int = 0,
        entity_id: str | None = None,
        stage_index: int | None = None,
    ) -> dict[str, Any] | None:
        rid = str(run_id or "").strip()
        tid = str(trace_id or "").strip() or f"tr_{uuid.uuid4().hex[:8]}"
        trace: dict[str, Any] = {
            "trace_id": tid,
            "tool_name": str(tool_name or "tool"),
            "status": str(status or "running"),
            "args_preview": str(args_preview or ""),
            "summary": str(summary or ""),
            "output_preview": str(output_preview or ""),
            "duration_ms": int(duration_ms or 0),
            "ts": time.time(),
        }
        with self._lock:
            job = self._jobs.get(rid)
            if job is None or job.phase in TERMINAL_PHASES:
                return None
            idx = next((i for i, t in enumerate(job.traces) if t.get("trace_id") == tid), -1)
            if idx >= 0:
                job.traces[idx] = trace
            else:
                job.traces.append(trace)
            job.updated_at = time.time()
            if status == "running":
                if job.phase not in ("shade_stage", "meeting_round"):
                    job.phase = "tool_activity"
                job.status_detail = f"Running {tool_name}..."
            eff_ent = entity_id or job.entity_id

        self._emit(
            "celestia.stream.tool",
            {
                "run_id": rid,
                "entity_id": eff_ent,
                "stage_index": stage_index,
                "trace": trace,
            },
            priority=Priority.HIGH,
        )
        return trace

    def finish(self, run_id: str, result: Any, *, status_detail: str = "Completed") -> bool:
        rid = str(run_id or "").strip()
        with self._lock:
            job = self._jobs.get(rid)
            if job is None or job.phase in TERMINAL_PHASES:
                return False
            now = time.time()
            job.phase = "completed"
            job.finished_at = now
            job.updated_at = now
            job.status_detail = str(status_detail or "Completed")
            job.result = result
            job.cancellable = False
            for t in job.traces:
                if t.get("status") == "running":
                    t["status"] = "ok"
            snap = job.to_snapshot(include_result=True)
            self._prune_locked()
        self._emit("celestia.job.finished", snap, priority=Priority.HIGH)
        return True

    def fail(self, run_id: str, error: str, *, phase: str = "errored") -> bool:
        rid = str(run_id or "").strip()
        eff_phase = "timed_out" if phase == "timed_out" else "errored"
        with self._lock:
            job = self._jobs.get(rid)
            if job is None or job.phase in TERMINAL_PHASES:
                return False
            now = time.time()
            job.phase = eff_phase
            job.finished_at = now
            job.updated_at = now
            job.error = str(error or "Operation failed")
            job.status_detail = job.error[:160]
            job.cancellable = False
            snap = job.to_snapshot(include_result=False)
            self._prune_locked()
        self._emit("celestia.job.failed", snap, priority=Priority.HIGH)
        return True

    def cancel(self, run_id: str, *, reason: str = "Cancelled by user") -> dict[str, Any]:
        rid = str(run_id or "").strip()
        task_to_cancel: asyncio.Task[Any] | None = None
        snap: dict[str, Any] | None = None
        with self._lock:
            job = self._jobs.get(rid)
            if job is None:
                return {"ok": False, "not_found": True, "run_id": rid, "cancelled": False, "error": f"Job '{rid}' not found"}
            if job.phase in TERMINAL_PHASES:
                return {"ok": True, "run_id": rid, "cancelled": False, "status": job.phase}
            now = time.time()
            job.phase = "cancelled"
            job.finished_at = now
            job.updated_at = now
            job.status_detail = str(reason or "Cancelled by user")
            job.cancellable = False
            job.cancel_event.set()
            task_to_cancel = job.task
            snap = job.to_snapshot(include_result=False)
            self._prune_locked()

        if task_to_cancel is not None and not task_to_cancel.done():
            try:
                task_to_cancel.cancel()
            except Exception:
                pass
        if snap is not None:
            self._emit("celestia.job.cancelled", snap, priority=Priority.HIGH)
        return {"ok": True, "run_id": rid, "cancelled": True, "status": "cancelled"}

    def spawn(
        self,
        job: CelestiaJob,
        coro_factory: Callable[[CelestiaJob], Awaitable[Any]],
        *,
        ceiling_s: float | None = None,
    ) -> asyncio.Task[Any]:
        eff_ceiling = float(ceiling_s if ceiling_s is not None else JOB_CEILINGS_S.get(job.kind, DEFAULT_CEILING_S))

        async def _runner() -> Any:
            try:
                res = await asyncio.wait_for(coro_factory(job), timeout=eff_ceiling)
                if job.cancel_event.is_set() or self.is_terminal(job.run_id):
                    return None
                self.finish(job.run_id, res)
                return res
            except asyncio.CancelledError:
                self.cancel(job.run_id, reason="Cancelled")
                return None
            except (TimeoutError, asyncio.TimeoutError):
                job.cancel_event.set()
                self.fail(
                    job.run_id,
                    f"Operation exceeded server ceiling ({int(round(eff_ceiling))}s).",
                    phase="timed_out",
                )
                return None
            except Exception as exc:
                logger.warning("Celestia job %s (%s) failed: %s", job.run_id, job.kind, exc, exc_info=True)
                self.fail(job.run_id, str(exc))
                return None

        task = asyncio.create_task(_runner(), name=f"celestia_job:{job.kind}:{job.run_id}")
        with self._lock:
            job.task = task
        return task

    def snapshot_all(self, *, limit: int = 40) -> list[dict[str, Any]]:
        eff_limit = max(1, min(100, int(limit or 40)))
        with self._lock:
            active: list[dict[str, Any]] = []
            recent: list[dict[str, Any]] = []
            for rid in reversed(self._order):
                job = self._jobs.get(rid)
                if job is None:
                    continue
                snap = job.to_snapshot(include_result=True)
                if job.phase not in TERMINAL_PHASES:
                    active.append(snap)
                else:
                    recent.append(snap)
            return (active + recent)[:eff_limit]
