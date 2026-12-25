from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
import logging
import math
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import hidden_window_creationflags

logger = logging.getLogger(__name__)

_MAX_HISTORY_RUNS = 50
_CORE_TOOL_SAMPLES: tuple[str, ...] = ("fs_read", "shell_exec", "python_exec")


class CapabilitySentinel:
    """Fast local capability regression benchmark suite with persistent trend history."""

    def __init__(
        self,
        *,
        history_path: Path | str = Path("data/sentinel_history.json"),
        bus: Any = None,
    ) -> None:
        if isinstance(history_path, bool) or not isinstance(history_path, (str, Path)):
            raise ValueError("history_path must be a valid non-empty path")
        hp_str = str(history_path)
        if not hp_str.strip() or "\x00" in hp_str:
            raise ValueError("history_path must be a valid non-empty path")
        self._history_path = Path(hp_str)
        self._bus = bus
        self._lock = threading.RLock()
        self._runs: list[dict[str, Any]] = []
        self._load_history_unlocked()

    def bind_bus(self, bus: Any) -> None:
        self._bus = bus

    def _load_history_unlocked(self) -> None:
        if not self._history_path.is_file():
            self._runs = []
            return
        try:
            raw = json.loads(self._history_path.read_text(encoding="utf-8"))
            items = raw.get("runs", raw) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                self._runs = [dict(r) for r in items if isinstance(r, dict)][-_MAX_HISTORY_RUNS:]
        except Exception as exc:
            logger.warning("Failed reading sentinel history %s: %s", self._history_path, exc)
            self._runs = []

    def _save_history_unlocked(self) -> None:
        self._history_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "updated_at": time.time(), "runs": self._runs[-_MAX_HISTORY_RUNS:]}
        tmp = self._history_path.with_name(f".{self._history_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._history_path)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

    async def _probe_memory_recall(self, memory_store: Any) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            if memory_store is not None:
                if callable(getattr(memory_store, "count_active_memories", None)):
                    cnt = int(await asyncio.to_thread(memory_store.count_active_memories))
                    return {"name": "memory_recall", "ok": True, "score": 100.0, "detail": f"Active memories: {cnt}", "ms": int((time.monotonic() - t0) * 1000)}
                if callable(getattr(memory_store, "list_active_compact", None)):
                    items = await asyncio.to_thread(memory_store.list_active_compact, 5)
                    items_list = list(items) if items is not None else []
                    return {"name": "memory_recall", "ok": True, "score": 100.0, "detail": f"Listed {len(items_list)} memories", "ms": int((time.monotonic() - t0) * 1000)}
            # Standalone SQLite FTS5 self-check
            def _fts_check() -> str:
                conn = sqlite3.connect(":memory:")
                try:
                    conn.execute("CREATE VIRTUAL TABLE t USING fts5(body, tokenize='porter unicode61')")
                    conn.execute("INSERT INTO t(body) VALUES ('ouroboros capability sentinel verification')")
                    row = conn.execute("SELECT body FROM t WHERE t MATCH 'verif*'").fetchone()
                    assert row is not None
                    return "In-memory FTS5 Porter verified"
                finally:
                    conn.close()

            msg = await asyncio.to_thread(_fts_check)
            return {"name": "memory_recall", "ok": True, "score": 100.0, "detail": msg, "ms": int((time.monotonic() - t0) * 1000)}
        except Exception as exc:
            return {"name": "memory_recall", "ok": False, "score": 0.0, "detail": f"Error: {exc}", "ms": int((time.monotonic() - t0) * 1000)}

    async def _probe_experience_graph(self, experience_engine: Any) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            if experience_engine is not None:
                snap = await asyncio.to_thread(experience_engine.get_graph_snapshot, 15)
                fixes = await asyncio.to_thread(experience_engine.list_fixes, 5)
                is_map = isinstance(snap, Mapping)
                raw_nodes = snap.get("nodes") if is_map else None
                nodes = len(raw_nodes) if isinstance(raw_nodes, (list, tuple, set)) else 0
                fix_count = len(fixes) if isinstance(fixes, (list, tuple, set)) else 0
                return {
                    "name": "experience_graph",
                    "ok": is_map,
                    "score": 100.0 if is_map else 0.0,
                    "detail": f"{nodes} graph nodes, {fix_count} learned fixes",
                    "ms": int((time.monotonic() - t0) * 1000),
                }
            return {"name": "experience_graph", "ok": True, "score": 100.0, "detail": "Experience engine standby", "ms": int((time.monotonic() - t0) * 1000)}
        except Exception as exc:
            return {"name": "experience_graph", "ok": False, "score": 0.0, "detail": f"Error: {exc}", "ms": int((time.monotonic() - t0) * 1000)}

    async def _probe_prompt_evolver(self, prompt_evolver: Any) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            from core.prompt_evolver import EVOLVER_DOMAINS

            if prompt_evolver is not None:
                st = await asyncio.to_thread(prompt_evolver.get_status)
                if not isinstance(st, Mapping):
                    return {
                        "name": "prompt_evolver",
                        "ok": False,
                        "score": 0.0,
                        "detail": "Invalid evolver status response",
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                raw_champs = st.get("champions")
                champs = raw_champs if isinstance(raw_champs, (list, tuple)) else []
                doms: set[str] = set()
                for c in champs:
                    if not isinstance(c, Mapping):
                        continue
                    dom = c.get("domain")
                    if not isinstance(dom, str) or not dom.strip():
                        continue
                    raw_fit = c.get("fitness_score", 0.0)
                    if isinstance(raw_fit, bool) or raw_fit is None:
                        continue
                    try:
                        fit_val = float(raw_fit)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(fit_val) and fit_val > 0.0:
                        doms.add(dom)
                ok = set(EVOLVER_DOMAINS).issubset(doms)
                score = round(100.0 * (len(doms & set(EVOLVER_DOMAINS)) / float(len(EVOLVER_DOMAINS))), 1)
                return {
                    "name": "prompt_evolver",
                    "ok": ok,
                    "score": score,
                    "detail": f"{len(doms)}/{len(EVOLVER_DOMAINS)} domain champions active",
                    "ms": int((time.monotonic() - t0) * 1000),
                }
            return {"name": "prompt_evolver", "ok": True, "score": 100.0, "detail": f"{len(EVOLVER_DOMAINS)} evolver domains available", "ms": int((time.monotonic() - t0) * 1000)}
        except Exception as exc:
            return {"name": "prompt_evolver", "ok": False, "score": 0.0, "detail": f"Error: {exc}", "ms": int((time.monotonic() - t0) * 1000)}

    async def _probe_tool_registry(self, tool_registry: Any) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            if tool_registry is None:
                return {"name": "tool_registry", "ok": True, "score": 100.0, "detail": "ToolRegistry standby", "ms": int((time.monotonic() - t0) * 1000)}
            schemas = tool_registry.get_openai_tools(scope="chat")
            schema_list = schemas if isinstance(schemas, (list, tuple)) else []
            names: set[str] = set()
            for s in schema_list:
                if not isinstance(s, Mapping):
                    continue
                fn = s.get("function")
                if not isinstance(fn, Mapping):
                    continue
                name = fn.get("name")
                if isinstance(name, str) and name:
                    names.add(name)
            present_core = [t for t in _CORE_TOOL_SAMPLES if t in names]
            if len(present_core) == len(_CORE_TOOL_SAMPLES):
                return {
                    "name": "tool_registry",
                    "ok": True,
                    "score": 100.0,
                    "detail": f"{len(names)} visible LLM tools ({', '.join(present_core)} verified)",
                    "ms": int((time.monotonic() - t0) * 1000),
                }
            missing = [t for t in _CORE_TOOL_SAMPLES if t not in names]
            score = round(100.0 * (len(present_core) / float(len(_CORE_TOOL_SAMPLES))), 1)
            return {
                "name": "tool_registry",
                "ok": False,
                "score": score,
                "detail": f"Missing core tools: {', '.join(missing)} (visible={len(names)})",
                "ms": int((time.monotonic() - t0) * 1000),
            }
        except Exception as exc:
            return {"name": "tool_registry", "ok": False, "score": 0.0, "detail": f"Error: {exc}", "ms": int((time.monotonic() - t0) * 1000)}

    async def _probe_immune_health(self, immune_system: Any) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            if immune_system is not None and callable(getattr(immune_system, "check_health", None)):
                res = immune_system.check_health()
                health = await res if asyncio.iscoroutine(res) else res
                if isinstance(health, Mapping):
                    raw_score = health.get("health_score")
                    if raw_score is None:
                        raw_score = health.get("score")
                    if raw_score is None:
                        h_score = 100.0
                    elif isinstance(raw_score, bool):
                        return {"name": "immune_health", "ok": False, "score": 0.0, "detail": "Invalid immune health score", "ms": int((time.monotonic() - t0) * 1000)}
                    else:
                        h_score = float(raw_score)
                        if not math.isfinite(h_score):
                            return {"name": "immune_health", "ok": False, "score": 0.0, "detail": "Non-finite immune health score", "ms": int((time.monotonic() - t0) * 1000)}
                else:
                    h_score = 100.0
                ok = h_score >= 50.0
                return {
                    "name": "immune_health",
                    "ok": ok,
                    "score": round(max(0.0, min(100.0, h_score)), 1),
                    "detail": f"Immune health score {h_score:.0f}/100",
                    "ms": int((time.monotonic() - t0) * 1000),
                }
            return {"name": "immune_health", "ok": True, "score": 100.0, "detail": "Immune system nominal", "ms": int((time.monotonic() - t0) * 1000)}
        except Exception as exc:
            return {"name": "immune_health", "ok": False, "score": 0.0, "detail": f"Error: {exc}", "ms": int((time.monotonic() - t0) * 1000)}

    async def _probe_python_sandbox(self) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            def _exec() -> tuple[int, str]:
                proc = subprocess.run(
                    [sys.executable, "-c", "print(6 * 7)"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    **hidden_window_creationflags(),
                )
                return proc.returncode, (proc.stdout or "").strip()

            rc, out = await asyncio.to_thread(_exec)
            ok = rc == 0 and out == "42"
            return {
                "name": "python_sandbox",
                "ok": ok,
                "score": 100.0 if ok else 0.0,
                "detail": "Isolated Python probe returned 42" if ok else f"Unexpected rc={rc} out={out!r}",
                "ms": int((time.monotonic() - t0) * 1000),
            }
        except Exception as exc:
            return {"name": "python_sandbox", "ok": False, "score": 0.0, "detail": f"Error: {exc}", "ms": int((time.monotonic() - t0) * 1000)}

    async def run_suite(
        self,
        *,
        memory_store: Any = None,
        indexer: Any = None,
        experience_engine: Any = None,
        foresight_engine: Any = None,
        prompt_evolver: Any = None,
        tool_registry: Any = None,
        immune_system: Any = None,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Run all 6 fast capability probes, detect regressions, persist history, and emit sentinel.run.finished."""
        _ = (indexer, foresight_engine)
        t0 = time.monotonic()
        probe_pairs = (
            ("memory_recall", self._probe_memory_recall(memory_store)),
            ("experience_graph", self._probe_experience_graph(experience_engine)),
            ("prompt_evolver", self._probe_prompt_evolver(prompt_evolver)),
            ("tool_registry", self._probe_tool_registry(tool_registry)),
            ("immune_health", self._probe_immune_health(immune_system)),
            ("python_sandbox", self._probe_python_sandbox()),
        )
        raw_probes = await asyncio.gather(*(c for _, c in probe_pairs), return_exceptions=True)
        probes: list[dict[str, Any]] = []
        for (probe_name, _), res in zip(probe_pairs, raw_probes):
            if isinstance(res, BaseException) and not isinstance(res, Exception):
                raise res
            if isinstance(res, Exception):
                probes.append({"name": probe_name, "ok": False, "score": 0.0, "detail": f"Error: {res}", "ms": 0})
            elif not isinstance(res, Mapping):
                probes.append({"name": probe_name, "ok": False, "score": 0.0, "detail": "Invalid probe result", "ms": 0})
            else:
                probes.append(dict(res))
        total = len(probes)
        passed = sum(1 for p in probes if p.get("ok"))
        failed = total - passed
        score = round(sum(float(p.get("score", 0.0)) for p in probes) / float(max(1, total)), 1)

        with self._lock:
            self._load_history_unlocked()
            prev_score = float(self._runs[-1]["score"]) if self._runs else score
            delta_score = round(score - prev_score, 1)
            regression_detected = bool(delta_score <= -5.0 or failed > 0)
            run_record: dict[str, Any] = {
                "run_id": f"sent_{int(time.time())}_{uuid.uuid4().hex[:6]}",
                "score": score,
                "delta_score": delta_score,
                "regression_detected": regression_detected,
                "passed": passed,
                "failed": failed,
                "total": total,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "probes": probes,
                "ts": time.time(),
            }
            self._runs.append(run_record)
            self._runs = self._runs[-_MAX_HISTORY_RUNS:]
            self._save_history_unlocked()

        eff_bus = bus or self._bus
        if eff_bus is not None and hasattr(eff_bus, "emit_nowait"):
            try:
                eff_bus.emit_nowait(
                    Event(
                        topic="sentinel.run.finished",
                        payload={
                            "run_id": run_record["run_id"],
                            "score": score,
                            "delta_score": delta_score,
                            "regression_detected": regression_detected,
                            "passed": passed,
                            "failed": failed,
                            "total": total,
                        },
                        source="sentinel",
                        priority=Priority.NORMAL,
                    )
                )
            except Exception:
                pass

        return {"ok": not regression_detected, **run_record}

    def get_history(self, *, limit: int = 25) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        with self._lock:
            self._load_history_unlocked()
            subset = self._runs[-limit:]
            latest = dict(subset[-1]) if subset else None
            trend = [
                {
                    "run_id": r.get("run_id"),
                    "score": r.get("score"),
                    "passed": r.get("passed"),
                    "total": r.get("total"),
                    "ts": r.get("ts"),
                }
                for r in subset
            ]
            return {"ok": True, "latest": latest, "trend": trend, "runs": list(reversed(subset))}


_GLOBAL_SENTINEL: CapabilitySentinel | None = None


def get_capability_sentinel() -> CapabilitySentinel:
    global _GLOBAL_SENTINEL
    if _GLOBAL_SENTINEL is None:
        _GLOBAL_SENTINEL = CapabilitySentinel()
    return _GLOBAL_SENTINEL


def register_sentinel_tools(
    registry: ToolRegistry,
    sentinel: CapabilitySentinel | None = None,
) -> CapabilitySentinel:
    """Register `sentinel_run` and `sentinel_history` tools."""
    if registry is None or not callable(getattr(registry, "register", None)):
        raise ValueError("registry must be a valid ToolRegistry")
    sent = sentinel or get_capability_sentinel()

    async def _handle_run(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        res = await sent.run_suite(
            memory_store=ctx.memory,
            experience_engine=getattr(ctx, "experience_engine", None),
            prompt_evolver=getattr(ctx, "prompt_evolver", None),
            tool_registry=ctx.registry or registry,
            immune_system=getattr(ctx, "immune_system", None),
            bus=ctx.bus,
        )
        return ToolResult(
            ok=True,
            output=json.dumps(res, ensure_ascii=False),
            summary=f"sentinel IQ {res['score']}/100 ({res['passed']}/{res['total']} passed)",
        )

    async def _handle_history(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        raw_lim = args.get("limit")
        if raw_lim is None:
            lim = 25
        elif isinstance(raw_lim, bool) or isinstance(raw_lim, float):
            err = {"ok": False, "error": "limit must be a positive integer"}
            return ToolResult(ok=False, output=json.dumps(err, ensure_ascii=False), summary="invalid limit")
        elif isinstance(raw_lim, int):
            lim = raw_lim
        elif isinstance(raw_lim, str):
            try:
                lim = int(raw_lim.strip())
            except ValueError:
                err = {"ok": False, "error": "limit must be a positive integer"}
                return ToolResult(ok=False, output=json.dumps(err, ensure_ascii=False), summary="invalid limit")
        else:
            err = {"ok": False, "error": "limit must be a positive integer"}
            return ToolResult(ok=False, output=json.dumps(err, ensure_ascii=False), summary="invalid limit")
        if lim < 1:
            err = {"ok": False, "error": "limit must be a positive integer"}
            return ToolResult(ok=False, output=json.dumps(err, ensure_ascii=False), summary="invalid limit")
        lim = min(50, lim)
        hist = sent.get_history(limit=lim)
        return ToolResult(ok=True, output=json.dumps(hist, ensure_ascii=False), summary=f"sentinel history ({len(hist['runs'])} runs)")

    registry.register(
        ToolSpec(
            name="sentinel_run",
            description="Run Kiri's 6-probe Capability Regression Sentinel benchmark suite and compute composite Vitality/IQ score (0-100).",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_run,
            mutating=False,
            worker_allowed=True,
            source="sentinel",
        )
    )
    registry.register(
        ToolSpec(
            name="sentinel_history",
            description="Fetch recent Capability Sentinel benchmark runs and Vitality/IQ score trend.",
            parameters={
                "type": "object",
                "properties": {"limit": {"type": ["integer", "null"]}},
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_history,
            mutating=False,
            worker_allowed=True,
            source="sentinel",
        )
    )
    return sent
