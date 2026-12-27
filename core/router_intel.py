from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterator

from core.bus import Event, Priority
from core.cognition import compute_escalator
from core.router import ast_call_graph_instrument
from core.synapses import git_velocity_router_hook
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.router_intel")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TELEMETRY_DB = PROJECT_ROOT / "data" / "telemetry.db"

# Approximate USD per 1M tokens: (input_per_1m, cached_input_per_1m, output_per_1m)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float, float]] = {
    # NVIDIA NIM (Free developer tier)
    "nvidia/nemotron-3.5-super-vl-120b-a12b": (0.0, 0.0, 0.0),
    "nvidia/nemotron-3.5-lightning-30b-a3b": (0.0, 0.0, 0.0),
    "nemotron": (0.0, 0.0, 0.0),
    # Gemini
    "gemini-flash-lite": (0.10, 0.025, 0.40),
    "gemini-2.5-flash-lite": (0.10, 0.025, 0.40),
    "gemini-2.5-flash": (0.15, 0.0375, 0.60),
    "gemini-4-helium": (0.30, 0.075, 1.20),
    "gemini-4-neon": (1.25, 0.31, 5.00),
    "gemini-2.5-pro": (1.25, 0.31, 10.00),
    # DeepSeek
    "deepseek-flash": (0.27, 0.07, 1.10),
    "deepseek-v4-pro": (0.55, 0.14, 2.19),
    "deepseek-chat": (0.27, 0.07, 1.10),
    "deepseek-reasoner": (0.55, 0.14, 2.19),
    # Anthropic
    "claude-3-5-haiku": (0.80, 0.08, 4.00),
    "claude-sonnet-4": (3.00, 0.30, 15.00),
    "claude-3-7-sonnet": (3.00, 0.30, 15.00),
    "claude-opus-4": (15.00, 1.50, 75.00),
    # OpenAI
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4o": (2.50, 1.25, 10.00),
    "o4-mini": (1.10, 0.275, 4.40),
    # Local / Ollama
    "ollama": (0.0, 0.0, 0.0),
    "phi4": (0.0, 0.0, 0.0),
    "llama": (0.0, 0.0, 0.0),
    "qwen": (0.0, 0.0, 0.0),
}

_PROVIDER_DEFAULT_PRICING: dict[str, tuple[float, float, float]] = {
    "nvidia": (0.0, 0.0, 0.0),
    "gemini": (0.30, 0.075, 1.20),
    "deepseek": (0.27, 0.07, 1.10),
    "anthropic": (3.00, 0.30, 15.00),
    "openai": (2.00, 0.50, 8.00),
    "openrouter": (1.00, 0.25, 4.00),
    "custom": (0.50, 0.12, 2.00),
    "ollama": (0.0, 0.0, 0.0),
    "local_fallback": (0.0, 0.0, 0.0),
}

_DEBUG_RE = re.compile(r"\b(traceback|exception|error|bug|crash|failing|pytest|stack\s*trace|fix\s+this|broken|timeout|500|404)\b", re.I)
_CODING_RE = re.compile(r"\b(implement|refactor|code|function|class|api|endpoint|sql|typescript|python|rust|react|component|git|diff|commit|test|build)\b", re.I)
_RESEARCH_RE = re.compile(r"\b(research|compare|benchmark|paper|architecture|trade-?offs|deep\s+dive|survey|sources|citations|explain\s+how)\b", re.I)
_VISION_RE = re.compile(r"\b(screenshot|screen|image|photo|diagram|chart|ui\s+looks|visual|ocr|snip)\b", re.I)
_CREATIVE_RE = re.compile(r"\b(write\s+a\s+story|poem|brainstorm|tagline|copywriting|blog\s+post|essay|creative|script|name\s+ideas)\b", re.I)


def classify_task_kind(user_text: str) -> str:
    """Zero-LLM fast intent classifier returning `coding|debugging|research|vision|creative|chat`."""
    txt = str(user_text or "").strip()
    if not txt:
        return "chat"
    has_code = ast_call_graph_instrument.has_code_context(txt, repo_root=PROJECT_ROOT)
    call_graph = (
        ast_call_graph_instrument.analyze_call_graph_complexity(txt, repo_root=PROJECT_ROOT)
        if has_code
        else None
    )
    if _DEBUG_RE.search(txt):
        kind = "debugging"
    elif _VISION_RE.search(txt):
        kind = "vision"
    elif _RESEARCH_RE.search(txt):
        kind = "research"
    elif _CODING_RE.search(txt):
        kind = "coding"
    elif _CREATIVE_RE.search(txt):
        kind = "creative"
    elif call_graph is not None and call_graph["analyzed"]:
        kind = "coding"
    else:
        kind = "chat"
    try:
        git_velocity_router_hook.emit_thrash_signal(workspace=PROJECT_ROOT, task_kind=kind)
    except Exception as exc:
        logger.debug("git_velocity_router_hook skipped: %s", exc)
    return kind


def estimate_cost_usd(
    provider: str,
    model: str,
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
) -> float:
    prov = str(provider or "").strip().lower()
    mod = str(model or "").strip().lower()
    if prov in ("ollama", "local_fallback"):
        return 0.0

    rates: tuple[float, float, float] | None = None
    for prefix, r in sorted(MODEL_PRICING_PER_1M.items(), key=lambda kv: len(kv[0]), reverse=True):
        if prefix in mod:
            rates = r
            break
    if rates is None:
        rates = _PROVIDER_DEFAULT_PRICING.get(prov, (0.50, 0.12, 2.00))

    in_tok = max(0, int(input_tokens))
    cache_tok = min(in_tok, max(0, int(cached_tokens)))
    uncached_in = max(0, in_tok - cache_tok)
    out_tok = max(0, int(output_tokens))

    cost = (uncached_in * rates[0] + cache_tok * rates[1] + out_tok * rates[2]) / 1_000_000.0
    return round(cost, 6)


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
        tier_by_kind = {
            "debugging": "deep",
            "research": "deep",
            "coding": "agent",
            "vision": "agent",
            "creative": "agent",
            "chat": "fast",
        }
        recommended_tier = tier_by_kind.get(task_kind, "agent")

        candidates = [str(p).strip().lower() for p in (available_providers or ()) if str(p).strip()]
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

        # Aggregate exact task_kind stats and provider-overall fallback stats
        kind_stats: dict[str, dict[str, float]] = {}
        overall_stats: dict[str, dict[str, float]] = {}
        for r in rows:
            p = str(r["provider"]).lower()
            n = float(r["n"])
            entry = {
                "n": n,
                "sr": float(r["sr"] or 0.0),
                "avg_ms": float(r["avg_ms"] or 0.0),
                "avg_ttft": float(r["avg_ttft"] or 0.0),
                "avg_cost": float(r["avg_cost"] or 0.0),
            }
            if str(r["task_kind"]).lower() == task_kind:
                kind_stats[p] = entry
            prev = overall_stats.get(p)
            if prev is None:
                overall_stats[p] = dict(entry)
            else:
                tot = prev["n"] + n
                overall_stats[p] = {
                    "n": tot,
                    "sr": (prev["sr"] * prev["n"] + entry["sr"] * n) / tot,
                    "avg_ms": (prev["avg_ms"] * prev["n"] + entry["avg_ms"] * n) / tot,
                    "avg_ttft": (prev["avg_ttft"] * prev["n"] + entry["avg_ttft"] * n) / tot,
                    "avg_cost": (prev["avg_cost"] * prev["n"] + entry["avg_cost"] * n) / tot,
                }

        if not candidates:
            seen_provs = list(dict.fromkeys([*kind_stats.keys(), *overall_stats.keys()]))
            candidates = seen_provs or ["deepseek", "anthropic", "openai", "gemini"]

        # Score each candidate: strongly reward reliability (success_rate), reward speed, gently prefer lower cost
        scored: list[tuple[float, str, dict[str, Any]]] = []
        stats_used: dict[str, Any] = {}
        for idx, prov in enumerate(candidates):
            st = kind_stats.get(prov) or overall_stats.get(prov)
            if st is None:
                # Cold-start prior preserving candidate order slightly
                score = 0.72 - idx * 0.02
                stats_used[prov] = {"samples": 0, "cold_start": True}
            else:
                sr = st["sr"]
                lat_pen = min(0.45, (st["avg_ms"] / 15000.0) * 0.30)
                cost_pen = min(0.15, st["avg_cost"] * 2.5)
                score = (sr * 1.0) - lat_pen - cost_pen
                stats_used[prov] = {
                    "samples": int(st["n"]),
                    "success_rate": round(sr, 3),
                    "avg_ms": round(st["avg_ms"], 1),
                    "avg_cost_usd": round(st["avg_cost"], 6),
                    "score": round(score, 4),
                }
            scored.append((score, prov, stats_used[prov]))

        scored.sort(key=lambda item: item[0], reverse=True)
        best_score, best_prov, best_meta = scored[0]
        if best_meta.get("cold_start"):
            reason = f"Cold-start default for {task_kind} ({recommended_tier} tier)."
        else:
            reason = (
                f"Highest score ({best_score:.2f}) for {task_kind}: "
                f"{best_meta['success_rate'] * 100:.0f}% success, {best_meta['avg_ms']:.0f}ms avg latency."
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


def _opt_filter_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def _opt_filter_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _opt_filter_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _apply_turn_filters(
    turns: Sequence[Mapping[str, Any]],
    *,
    provider: str | None = None,
    task_kind: str | None = None,
    error_kind: str | None = None,
    ok_only: bool = False,
    since_id: int | None = None,
) -> list[dict[str, Any]]:
    """Filter `recent_turns` rows. All string predicates compare case-insensitively.

    `since_id` is exclusive: only turns with id strictly greater than `since_id`.
    `error_kind` compares against the empty-string success sentinel too, so
    `error_kind="empty_content"` reaches the failure rows the raw payload buries.
    """
    out: list[dict[str, Any]] = []
    for turn in turns:
        if not isinstance(turn, Mapping):
            continue
        if provider is not None and str(turn.get("provider") or "").strip().lower() != provider:
            continue
        if task_kind is not None and str(turn.get("task_kind") or "").strip().lower() != task_kind:
            continue
        if error_kind is not None and str(turn.get("error_kind") or "").strip().lower() != error_kind:
            continue
        if ok_only and not bool(turn.get("ok")):
            continue
        if since_id is not None:
            tid = _opt_filter_int(turn.get("id"))
            if tid is None or tid <= since_id:
                continue
        out.append(dict(turn))
    return out


def _build_filtered_block(
    turns: Sequence[Mapping[str, Any]],
    *,
    provider: str | None = None,
    task_kind: str | None = None,
    error_kind: str | None = None,
    ok_only: bool = False,
    since_id: int | None = None,
    recent_limit: int | None = None,
) -> dict[str, Any]:
    matched = _apply_turn_filters(
        turns,
        provider=provider,
        task_kind=task_kind,
        error_kind=error_kind,
        ok_only=ok_only,
        since_id=since_id,
    )
    histogram: dict[str, int] = {}
    for turn in matched:
        kind = str(turn.get("error_kind") or "").strip()
        if kind:  # "" is the success sentinel and is never a histogram key
            histogram[kind] = histogram.get(kind, 0) + 1
    ok_count = sum(1 for turn in matched if bool(turn.get("ok")))
    return {
        "filters": {
            "provider": provider,
            "task_kind": task_kind,
            "error_kind": error_kind,
            "ok_only": bool(ok_only),
            "since_id": since_id,
            "recent_limit": recent_limit,
        },
        "match_count": len(matched),
        "ok_count": ok_count,
        "failed_count": len(matched) - ok_count,
        "error_kind_histogram": dict(sorted(histogram.items())),
        "turns": matched,
    }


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
