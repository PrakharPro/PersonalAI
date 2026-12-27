from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import contextmanager
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterator

from core.bus import Event, Priority
from core.cognition import compute_escalator
from core.router import ast_call_graph_instrument
from core.synapses import git_velocity_router_hook, router_intel_sibling
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.router_intel")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TELEMETRY_DB = PROJECT_ROOT / "data" / "telemetry.db"

MODEL_PRICING_PER_1M = router_intel_sibling.MODEL_PRICING_PER_1M
_PROVIDER_DEFAULT_PRICING = router_intel_sibling.PROVIDER_DEFAULT_PRICING


def classify_task_kind(user_text: str) -> str:
    """Zero-LLM fast intent classifier returning `coding|debugging|research|vision|creative|chat`."""
    return router_intel_sibling.classify_task_kind(user_text, repo_root=PROJECT_ROOT)


def estimate_cost_usd(
    provider: str,
    model: str,
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
) -> float:
    return router_intel_sibling.estimate_cost_usd(
        provider,
        model,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
    )


class RoutingTelemetryEngine:
    """Adaptive LLM routing intelligence, token/cache/cost analytics, and latency telemetry backed by SQLite WAL."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_TELEMETRY_DB,
        *,
        bus: Any = None,
        clock: Callable[[], float] = time.time,
        escalator: compute_escalator.ComputeEscalator | None = None,
    ) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._is_memory = str(db_path) == ":memory:"
        self._bus = bus
        self._clock = clock
        self._escalator = escalator if escalator is not None else compute_escalator.ComputeEscalator()
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        if self._bus is not None:
            git_velocity_router_hook.configure_hook(bus=self._bus)
        self.initialize()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            ":memory:" if self._is_memory else str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        conn.row_factory = sqlite3.Row
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        self._conn = conn
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def initialize(self) -> None:
        with self._tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS llm_telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    task_kind TEXT NOT NULL DEFAULT 'chat',
                    ttft_ms REAL NOT NULL DEFAULT 0.0,
                    total_ms REAL NOT NULL DEFAULT 0.0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    est_cost_usd REAL NOT NULL DEFAULT 0.0,
                    ok INTEGER NOT NULL DEFAULT 1,
                    error_kind TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_telemetry_created
                    ON llm_telemetry(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_telemetry_prov_kind
                    ON llm_telemetry(provider, task_kind, created_at DESC);
                """
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def _emit(self, topic: str, payload: dict[str, Any]) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="router_intel", priority=Priority.LOW)
        if hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self._bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(self._bus.publish(ev))
            except Exception:
                pass

    def record_turn(
        self,
        provider: str,
        model: str,
        *,
        task_kind: str = "chat",
        ttft_ms: float = 0.0,
        total_ms: float = 0.0,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error_kind: str = "",
    ) -> dict[str, Any]:
        prov = str(provider or "unknown").strip().lower()
        mod = str(model or "").strip()
        kind = str(task_kind or "chat").strip().lower()
        in_tok = max(0, int(input_tokens or 0))
        cache_tok = min(in_tok, max(0, int(cached_tokens or 0)))
        out_tok = max(0, int(output_tokens or 0))
        cost = estimate_cost_usd(prov, mod, input_tokens=in_tok, cached_tokens=cache_tok, output_tokens=out_tok)
        now = float(self._clock())
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO llm_telemetry (
                    provider, model, task_kind, ttft_ms, total_ms,
                    input_tokens, cached_tokens, output_tokens, est_cost_usd,
                    ok, error_kind, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prov,
                    mod,
                    kind,
                    max(0.0, float(ttft_ms or 0.0)),
                    max(0.0, float(total_ms or 0.0)),
                    in_tok,
                    cache_tok,
                    out_tok,
                    cost,
                    1 if ok else 0,
                    str(error_kind or "").strip(),
                    now,
                ),
            )
            rid = int(cur.lastrowid)
        rec = {
            "id": rid,
            "provider": prov,
            "model": mod,
            "task_kind": kind,
            "ttft_ms": max(0.0, float(ttft_ms or 0.0)),
            "total_ms": max(0.0, float(total_ms or 0.0)),
            "input_tokens": in_tok,
            "cached_tokens": cache_tok,
            "output_tokens": out_tok,
            "est_cost_usd": cost,
            "ok": bool(ok),
            "error_kind": str(error_kind or "").strip(),
            "created_at": now,
        }
        self._emit("telemetry.turn.recorded", rec)
        return rec

    def _recent_failure_signals(self, task_kind: str, cutoff: float) -> tuple[int, float, int]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT ok FROM llm_telemetry
                WHERE created_at >= ? AND task_kind = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 12
                """,
                (cutoff, task_kind),
            ).fetchall()
            if not rows:
                rows = conn.execute(
                    """
                    SELECT ok FROM llm_telemetry
                    WHERE created_at >= ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT 12
                    """,
                    (cutoff,),
                ).fetchall()
        if not rows:
            return 0, 0.0, 0
        streak = 0
        for r in rows:
            if not bool(r["ok"]):
                streak += 1
            else:
                break
        failures = sum(1 for r in rows if not bool(r["ok"]))
        return streak, failures / len(rows), len(rows)

    def recommend_route(
        self,
        user_text: str,
        *,
        available_providers: Sequence[str] | None = None,
        lookback_hours: float = 168.0,
        error_streak: int | None = None,
        complexity: float | None = None,
    ) -> dict[str, Any]:
        task_kind = classify_task_kind(user_text)
        call_graph = (
            ast_call_graph_instrument.analyze_call_graph_complexity(user_text, repo_root=PROJECT_ROOT)
            if ast_call_graph_instrument.has_code_context(user_text, repo_root=PROJECT_ROOT)
            else None
        )
        recommended_tier = router_intel_sibling.TIER_BY_TASK_KIND.get(task_kind, "agent")

        cutoff = float(self._clock()) - max(1.0, float(lookback_hours)) * 3600.0

        with self._lock:
            rows = self._connect().execute(
                """
                SELECT provider, task_kind,
                       COUNT(*) AS n,
                       AVG(ok) AS sr,
                       AVG(total_ms) AS avg_ms,
                       AVG(ttft_ms) AS avg_ttft,
                       AVG(est_cost_usd) AS avg_cost
                FROM llm_telemetry
                WHERE created_at >= ?
                GROUP BY provider, task_kind
                """,
                (cutoff,),
            ).fetchall()

        best_prov, _best_score, _best_meta, stats_used, reason = (
            router_intel_sibling.score_provider_candidates(
                rows, task_kind, available_providers=available_providers
            )
        )
        hist_streak, hist_fail_rate, hist_samples = self._recent_failure_signals(task_kind, cutoff)
        eff_streak = max(0, int(error_streak)) if error_streak is not None else hist_streak
        ast_active = call_graph is not None and bool(call_graph["analyzed"])
        effective_complexity = complexity
        if complexity is None and ast_active:
            base_comp = self._escalator.score_complexity(user_text)
            ast_comp = float(call_graph["complexity_score"])
            effective_complexity = round(min(1.0, max(base_comp, ast_comp) + 0.15 * min(base_comp, ast_comp)), 4)
        compute_plan = compute_escalator.select_compute_gear(
            user_text,
            task_kind=task_kind,
            complexity=effective_complexity,
            error_streak=eff_streak,
            failure_rate=hist_fail_rate,
            failure_samples=hist_samples,
            escalator=self._escalator,
        )
        if ast_active:
            compute_plan["components"]["ast_call_graph_depth"] = float(call_graph["max_call_depth"])
            compute_plan["components"]["ast_complexity"] = float(call_graph["complexity_score"])
            if complexity is None:
                gear_rank = {"reflex": 0, "verify": 1, "branch_and_critic": 2}
                ast_gear = str(call_graph["recommended_gear"])
                cur_gear = str(compute_plan["gear"])
                if gear_rank.get(ast_gear, 0) > gear_rank.get(cur_gear, 0):
                    compute_plan["gear"] = ast_gear
                    compute_plan["celestia_params"] = compute_escalator.ComputeEscalator._celestia_params_for_gear(ast_gear)
                    compute_plan["reason"] = (
                        f"{compute_plan['reason']} Escalated by AST call-graph depth "
                        f"{call_graph['max_call_depth']} (score={call_graph['complexity_score']:.2f})."
                    )
                reason = (
                    f"{reason} Call-graph depth={call_graph['max_call_depth']} "
                    f"(files={call_graph['file_count']}, score={call_graph['complexity_score']:.2f})."
                )
        if compute_plan["gear"] == "branch_and_critic":
            recommended_tier = "deep"
        result: dict[str, Any] = {
            "task_kind": task_kind,
            "recommended_provider": best_prov,
            "recommended_tier": recommended_tier,
            "compute_gear": compute_plan["gear"],
            "compute_escalation": compute_plan,
            "reason": reason,
            "stats_used": stats_used,
        }
        if ast_active:
            result["call_graph"] = call_graph
        return result

    def get_analytics(self, *, hours: float = 168.0, recent_limit: int = 30) -> dict[str, Any]:
        cutoff = float(self._clock()) - max(0.1, float(hours)) * 3600.0
        with self._lock:
            conn = self._connect()
            agg = conn.execute(
                """
                SELECT COUNT(*) AS total_turns,
                       COALESCE(SUM(est_cost_usd), 0.0) AS total_cost_usd,
                       COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                       COALESCE(SUM(cached_tokens), 0) AS total_cached_tokens,
                       COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                       COALESCE(AVG(ttft_ms), 0.0) AS avg_ttft_ms,
                       COALESCE(AVG(total_ms), 0.0) AS avg_total_ms,
                       COALESCE(AVG(ok), 1.0) AS success_rate
                FROM llm_telemetry
                WHERE created_at >= ?
                """,
                (cutoff,),
            ).fetchone()

            by_prov_rows = conn.execute(
                """
                SELECT provider,
                       COUNT(*) AS turns,
                       COALESCE(SUM(est_cost_usd), 0.0) AS cost_usd,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(AVG(ttft_ms), 0.0) AS avg_ttft_ms,
                       COALESCE(AVG(total_ms), 0.0) AS avg_total_ms,
                       COALESCE(AVG(ok), 1.0) AS success_rate
                FROM llm_telemetry
                WHERE created_at >= ?
                GROUP BY provider
                ORDER BY turns DESC
                """,
                (cutoff,),
            ).fetchall()

            by_kind_rows = conn.execute(
                """
                SELECT task_kind,
                       COUNT(*) AS turns,
                       COALESCE(SUM(est_cost_usd), 0.0) AS cost_usd,
                       COALESCE(AVG(total_ms), 0.0) AS avg_total_ms,
                       COALESCE(AVG(ok), 1.0) AS success_rate
                FROM llm_telemetry
                WHERE created_at >= ?
                GROUP BY task_kind
                ORDER BY turns DESC
                """,
                (cutoff,),
            ).fetchall()

            recent_rows = conn.execute(
                """
                SELECT * FROM llm_telemetry
                WHERE created_at >= ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (cutoff, max(1, int(recent_limit))),
            ).fetchall()

        total_turns = int(agg["total_turns"] or 0)
        tot_in = int(agg["total_input_tokens"] or 0)
        tot_cache = int(agg["total_cached_tokens"] or 0)
        cache_rate = round((tot_cache / tot_in), 4) if tot_in > 0 else 0.0

        return {
            "hours": float(hours),
            "total_turns": total_turns,
            "total_cost_usd": round(float(agg["total_cost_usd"] or 0.0), 6),
            "total_input_tokens": tot_in,
            "total_cached_tokens": tot_cache,
            "total_output_tokens": int(agg["total_output_tokens"] or 0),
            "cache_hit_rate": cache_rate,
            "avg_ttft_ms": round(float(agg["avg_ttft_ms"] or 0.0), 1),
            "avg_total_ms": round(float(agg["avg_total_ms"] or 0.0), 1),
            "success_rate": round(float(agg["success_rate"] if total_turns > 0 else 1.0), 4),
            "by_provider": [
                {
                    "provider": str(r["provider"]),
                    "turns": int(r["turns"]),
                    "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
                    "input_tokens": int(r["input_tokens"] or 0),
                    "cached_tokens": int(r["cached_tokens"] or 0),
                    "output_tokens": int(r["output_tokens"] or 0),
                    "avg_ttft_ms": round(float(r["avg_ttft_ms"] or 0.0), 1),
                    "avg_total_ms": round(float(r["avg_total_ms"] or 0.0), 1),
                    "success_rate": round(float(r["success_rate"] or 0.0), 4),
                }
                for r in by_prov_rows
            ],
            "by_task_kind": [
                {
                    "task_kind": str(r["task_kind"]),
                    "turns": int(r["turns"]),
                    "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
                    "avg_total_ms": round(float(r["avg_total_ms"] or 0.0), 1),
                    "success_rate": round(float(r["success_rate"] or 0.0), 4),
                }
                for r in by_kind_rows
            ],
            "recent_turns": [
                {
                    "id": int(r["id"]),
                    "provider": str(r["provider"]),
                    "model": str(r["model"]),
                    "task_kind": str(r["task_kind"]),
                    "ttft_ms": float(r["ttft_ms"]),
                    "total_ms": float(r["total_ms"]),
                    "input_tokens": int(r["input_tokens"]),
                    "cached_tokens": int(r["cached_tokens"]),
                    "output_tokens": int(r["output_tokens"]),
                    "est_cost_usd": float(r["est_cost_usd"]),
                    "ok": bool(r["ok"]),
                    "error_kind": str(r["error_kind"] or ""),
                    "created_at": float(r["created_at"]),
                }
                for r in recent_rows
            ],
        }


_opt_filter_text = router_intel_sibling.opt_filter_text
_opt_filter_int = router_intel_sibling.opt_filter_int
_opt_filter_bool = router_intel_sibling.opt_filter_bool
_apply_turn_filters = router_intel_sibling.apply_turn_filters
_build_filtered_block = router_intel_sibling.build_filtered_block


def register_telemetry_tools(registry: ToolRegistry, engine: RoutingTelemetryEngine | None = None) -> None:
    """Register `routing_analytics` (`ToolTier.READ_ONLY`) on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> RoutingTelemetryEngine | None:
        if engine is not None:
            return engine
        if ctx.state is not None:
            cand = getattr(ctx.state, "telemetry_engine", None)
            if isinstance(cand, RoutingTelemetryEngine):
                return cand
        return None

    async def _handle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eng = _resolve(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "RoutingTelemetryEngine unavailable."}), summary="telemetry unavailable")
        hours = float(args.get("hours") or 168.0)
        query_for_route = str(args.get("recommend_for") or "").strip()

        # Six optional params. When ALL SIX are omitted the call below is exactly
        # the pre-change call (hours only) and `filtered` is absent from the payload.
        provider_filter = _opt_filter_text(args.get("provider"))
        task_kind_filter = _opt_filter_text(args.get("task_kind"))
        error_kind_filter = _opt_filter_text(args.get("error_kind"))
        ok_only_filter = _opt_filter_bool(args.get("ok_only"))
        since_id_filter = _opt_filter_int(args.get("since_id"))
        recent_limit_filter = _opt_filter_int(args.get("recent_limit"))
        filter_requested = (
            provider_filter is not None
            or task_kind_filter is not None
            or error_kind_filter is not None
            or ok_only_filter
            or since_id_filter is not None
            or recent_limit_filter is not None
        )

        if recent_limit_filter is None:
            analytics = await asyncio.to_thread(eng.get_analytics, hours=hours)
        else:
            analytics = await asyncio.to_thread(eng.get_analytics, hours=hours, recent_limit=max(1, recent_limit_filter))
        payload: dict[str, Any] = {"ok": True, "analytics": analytics}
        if query_for_route:
            payload["recommendation"] = await asyncio.to_thread(eng.recommend_route, query_for_route)
        if filter_requested:
            payload["filtered"] = _build_filtered_block(
                analytics.get("recent_turns") or [],
                provider=provider_filter,
                task_kind=task_kind_filter,
                error_kind=error_kind_filter,
                ok_only=ok_only_filter,
                since_id=since_id_filter,
                recent_limit=recent_limit_filter,
            )
        return ToolResult(
            ok=True,
            output=json.dumps(payload, ensure_ascii=False),
            summary=f"{analytics['total_turns']} turns, ${analytics['total_cost_usd']:.4f}",
        )

    registry.register(
        ToolSpec(
            name="routing_analytics",
            description="Inspect LLM routing telemetry, token usage, cache hit rate, cost USD, latency by provider/task kind, and get adaptive route recommendations.",
            parameters={
                "type": "object",
                "properties": {
                    "hours": {"type": "number", "description": "Lookback window in hours (default 168 = 7 days)."},
                    "recommend_for": {"type": "string", "description": "Optional user prompt to evaluate recommended provider/tier."},
                    "provider": {"type": "string", "description": "Optional: keep only turns whose provider matches (case-insensitive). Adds a `filtered` block to the payload."},
                    "task_kind": {"type": "string", "description": "Optional: keep only turns whose task_kind matches (chat/coding/debugging/...)."},
                    "error_kind": {"type": "string", "description": "Optional: keep only turns whose error_kind matches (e.g. 'empty_content'); use this to reach failure rows."},
                    "ok_only": {"type": "boolean", "description": "Optional: keep only successful turns (ok=true)."},
                    "since_id": {"type": "integer", "description": "Optional: keep only turns with id strictly greater than since_id."},
                    "recent_limit": {"type": "integer", "description": "Optional: how many recent turns to sample (default 30). Set >= total_turns for a census."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle,
            source="builtin",
            worker_allowed=True,
        )
    )
