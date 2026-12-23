from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

VALID_GOVERNOR_MODES: tuple[str, ...] = ("apex", "balanced", "eco", "survival_offline")
_CHEAPEST_ORDER: tuple[str, ...] = ("nvidia", "deepseek", "gemini", "openrouter", "openai", "anthropic", "custom")


class ComputeGovernor:
    """Self-sustaining compute budget, rate-limit shield, offline survival router & TTL cache."""

    def __init__(
        self,
        *,
        state_path: Path | str = Path("data/governor_state.json"),
        bus: Any = None,
        telemetry_engine: Any = None,
        max_cache_entries: int = 256,
    ) -> None:
        self._state_path = Path(state_path)
        self._bus = bus
        self._telemetry_engine = telemetry_engine
        self._lock = threading.RLock()
        self._state: dict[str, Any] = {}
        self._cache: OrderedDict[str, tuple[float, Any, float]] = OrderedDict()
        self._max_cache_entries = max(16, int(max_cache_entries))
        self._cache_hits = 0
        self._cache_misses = 0
        self._est_usd_saved = 0.0
        self._load_state_unlocked()

    def bind_bus(self, bus: Any) -> None:
        self._bus = bus

    def bind_telemetry(self, telemetry_engine: Any) -> None:
        self._telemetry_engine = telemetry_engine

    def _load_state_unlocked(self) -> None:
        if self._state_path.is_file():
            try:
                raw = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._state = dict(raw)
            except Exception as exc:
                logger.warning("Failed loading governor state %s: %s", self._state_path, exc)
                self._state = {}
        mode = str(self._state.get("mode") or "balanced").strip().lower()
        self._state["mode"] = mode if mode in VALID_GOVERNOR_MODES else "balanced"
        try:
            self._state["daily_budget_usd"] = max(0.0, float(self._state.get("daily_budget_usd", 5.0)))
        except (TypeError, ValueError):
            self._state["daily_budget_usd"] = 5.0
        if not isinstance(self._state.get("provider_limits"), dict):
            self._state["provider_limits"] = {}
        if not self._state_path.is_file():
            self._save_state_unlocked()

    def _save_state_unlocked(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._state_path)

    @property
    def mode(self) -> str:
        with self._lock:
            return str(self._state.get("mode") or "balanced")

    @property
    def daily_budget_usd(self) -> float:
        with self._lock:
            return float(self._state.get("daily_budget_usd", 5.0))

    # ── Rate-Limit Shield ─────────────────────────────────────────────────────

    def record_rate_limit(self, provider: str, *, retry_after_s: float = 60.0, reason: str = "429") -> dict[str, Any]:
        prov = str(provider or "").strip().lower()
        if not prov:
            return {"ok": False, "error": "provider required"}
        now = time.time()
        until = now + max(1.0, float(retry_after_s))
        with self._lock:
            limits = self._state.setdefault("provider_limits", {})
            prev = limits.get(prov) if isinstance(limits.get(prov), dict) else {}
            entry = {
                "cooldown_until": until,
                "hits": int(prev.get("hits", 0)) + 1,
                "reason": str(reason or "429")[:120],
                "updated_at": now,
            }
            limits[prov] = entry
            self._save_state_unlocked()
            return {"ok": True, "provider": prov, **entry}

    def clear_rate_limit(self, provider: str) -> None:
        prov = str(provider or "").strip().lower()
        with self._lock:
            limits = self._state.get("provider_limits")
            if isinstance(limits, dict) and prov in limits:
                limits.pop(prov, None)
                self._save_state_unlocked()

    def is_provider_available(self, provider: str) -> bool:
        prov = str(provider or "").strip().lower()
        if not prov or prov in ("ollama", "local"):
            return True
        now = time.time()
        with self._lock:
            limits = self._state.get("provider_limits") or {}
            entry = limits.get(prov)
            if not isinstance(entry, dict):
                return True
            until = float(entry.get("cooldown_until", 0.0))
            if now >= until:
                limits.pop(prov, None)
                return True
            return False

    # ── In-Memory LRU TTL Response Cache ──────────────────────────────────────

    def cache_get(self, key: str) -> Any | None:
        k = str(key or "")
        if not k:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._cache.get(k)
            if item is None:
                self._cache_misses += 1
                return None
            expires_at, value, est_saved = item
            if now >= expires_at:
                self._cache.pop(k, None)
                self._cache_misses += 1
                return None
            self._cache.move_to_end(k)
            self._cache_hits += 1
            self._est_usd_saved += float(est_saved)
            return value

    def cache_set(
        self,
        key: str,
        value: Any,
        *,
        ttl_s: float = 600.0,
        est_cost_saved_usd: float = 0.004,
    ) -> None:
        k = str(key or "")
        if not k:
            return
        expires_at = time.monotonic() + max(1.0, float(ttl_s))
        with self._lock:
            self._cache[k] = (expires_at, value, max(0.0, float(est_cost_saved_usd)))
            self._cache.move_to_end(k)
            while len(self._cache) > self._max_cache_entries:
                self._cache.popitem(last=False)

    # ── Execution Tier & Survival Router ──────────────────────────────────────

    def select_execution_tier(
        self,
        workload: str = "interactive",
        *,
        available_providers: Sequence[str] | None = None,
        daily_spend_usd: float = 0.0,
    ) -> dict[str, Any]:
        wl = str(workload or "interactive").strip().lower()
        mode = self.mode
        budget = self.daily_budget_usd
        spend = max(0.0, float(daily_spend_usd or 0.0))
        budget_pct = round((spend / budget) * 100.0, 1) if budget > 0 else 0.0

        raw_provs = [str(p).strip().lower() for p in (available_providers or ("nvidia", "deepseek", "ollama")) if str(p).strip()]
        has_ollama = "ollama" in raw_provs or "local" in raw_provs
        cloud_provs = [p for p in raw_provs if p not in ("ollama", "local") and self.is_provider_available(p)]

        # 1) Survival offline mode OR all cloud providers rate-limited/unavailable
        if mode == "survival_offline" or not cloud_provs:
            reason = (
                "Explicit survival_offline mode active; routing locally."
                if mode == "survival_offline"
                else "All cloud providers are currently rate-limited or unavailable; activated automatic offline survival shield."
            )
            return {
                "mode": mode,
                "workload": wl,
                "tier": "local",
                "provider": "ollama" if has_ollama else "local_deterministic",
                "available_cloud_providers": [],
                "survival_active": True,
                "prefer_cache": True,
                "budget_pct": budget_pct,
                "reason": reason,
            }

        def _pick_cheapest() -> str:
            for c in _CHEAPEST_ORDER:
                if c in cloud_provs:
                    return c
            return cloud_provs[0]

        def _pick_primary() -> str:
            return cloud_provs[0]

        is_bg = wl in ("background", "mission", "ouroboros")
        near_budget = budget > 0 and spend >= (budget * 0.8)
        over_budget = budget > 0 and spend >= budget

        if mode == "apex":
            tier = "deep" if not is_bg else "agent"
            return {
                "mode": mode,
                "workload": wl,
                "tier": tier,
                "provider": _pick_primary(),
                "available_cloud_providers": cloud_provs,
                "survival_active": False,
                "prefer_cache": False,
                "budget_pct": budget_pct,
                "reason": f"Apex mode: full-power {tier} tier for {wl}.",
            }

        if mode == "eco":
            if is_bg and has_ollama:
                return {
                    "mode": mode,
                    "workload": wl,
                    "tier": "local",
                    "provider": "ollama",
                    "available_cloud_providers": cloud_provs,
                    "survival_active": False,
                    "prefer_cache": True,
                    "budget_pct": budget_pct,
                    "reason": f"Eco mode: shifted {wl} workload to $0 local ollama.",
                }
            return {
                "mode": mode,
                "workload": wl,
                "tier": "fast",
                "provider": _pick_cheapest(),
                "available_cloud_providers": cloud_provs,
                "survival_active": False,
                "prefer_cache": True,
                "budget_pct": budget_pct,
                "reason": f"Eco mode: lowest-cost fast tier with aggressive caching for {wl}.",
            }

        # Balanced (default)
        if over_budget and has_ollama:
            return {
                "mode": mode,
                "workload": wl,
                "tier": "local",
                "provider": "ollama",
                "available_cloud_providers": cloud_provs,
                "survival_active": True,
                "prefer_cache": True,
                "budget_pct": budget_pct,
                "reason": f"Daily budget exhausted ({budget_pct:.0f}%); shifted {wl} to local ollama survival.",
            }
        if is_bg:
            if near_budget and has_ollama:
                return {
                    "mode": mode,
                    "workload": wl,
                    "tier": "local",
                    "provider": "ollama",
                    "available_cloud_providers": cloud_provs,
                    "survival_active": False,
                    "prefer_cache": True,
                    "budget_pct": budget_pct,
                    "reason": f"Balanced mode ({budget_pct:.0f}% budget used): offloaded {wl} to local ollama.",
                }
            return {
                "mode": mode,
                "workload": wl,
                "tier": "fast",
                "provider": _pick_cheapest(),
                "available_cloud_providers": cloud_provs,
                "survival_active": False,
                "prefer_cache": True,
                "budget_pct": budget_pct,
                "reason": f"Balanced mode: fast tier for {wl} workload.",
            }

        tier = "fast" if near_budget else "agent"
        return {
            "mode": mode,
            "workload": wl,
            "tier": tier,
            "provider": _pick_cheapest() if near_budget else _pick_primary(),
            "available_cloud_providers": cloud_provs,
            "survival_active": False,
            "prefer_cache": near_budget,
            "budget_pct": budget_pct,
            "reason": f"Balanced mode: {tier} tier for interactive workload.",
        }

    def configure(
        self,
        *,
        mode: str | None = None,
        daily_budget_usd: float | None = None,
    ) -> dict[str, Any]:
        changed = False
        with self._lock:
            if mode is not None:
                norm = str(mode).strip().lower()
                if norm not in VALID_GOVERNOR_MODES:
                    return {"ok": False, "error": f"Invalid mode {mode!r}; expected one of {VALID_GOVERNOR_MODES}"}
                if self._state.get("mode") != norm:
                    self._state["mode"] = norm
                    changed = True
            if daily_budget_usd is not None:
                val = max(0.0, float(daily_budget_usd))
                if self._state.get("daily_budget_usd") != val:
                    self._state["daily_budget_usd"] = val
                    changed = True
            if changed:
                self._save_state_unlocked()

        status = self.get_status()
        if changed and self._bus is not None and hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(
                    Event(
                        topic="governor.mode.changed",
                        payload={"mode": status["mode"], "daily_budget_usd": status["daily_budget_usd"]},
                        source="governor",
                        priority=Priority.NORMAL,
                    )
                )
            except Exception:
                pass
        return {"ok": True, **status}

    def get_status(self, *, telemetry_engine: Any = None) -> dict[str, Any]:
        daily_spend = 0.0
        eff_tel = telemetry_engine if telemetry_engine is not None else self._telemetry_engine
        if eff_tel is not None and callable(getattr(eff_tel, "get_analytics", None)):
            try:
                an = eff_tel.get_analytics(hours=24.0)
                if isinstance(an, dict):
                    daily_spend = round(float(an.get("total_cost_usd", 0.0)), 6)
            except Exception:
                pass

        now = time.time()
        with self._lock:
            mode = str(self._state.get("mode") or "balanced")
            budget = float(self._state.get("daily_budget_usd", 5.0))
            active_limits: dict[str, dict[str, Any]] = {}
            raw_limits = self._state.get("provider_limits") or {}
            for prov, entry in list(raw_limits.items()):
                if not isinstance(entry, dict):
                    continue
                rem = float(entry.get("cooldown_until", 0.0)) - now
                if rem > 0:
                    active_limits[prov] = {
                        "remaining_s": round(rem, 1),
                        "hits": int(entry.get("hits", 1)),
                        "reason": str(entry.get("reason", "")),
                    }
                else:
                    raw_limits.pop(prov, None)
            total_lookups = self._cache_hits + self._cache_misses
            hit_rate = round(self._cache_hits / float(total_lookups), 3) if total_lookups else 0.0
            cache_stats = {
                "entries": len(self._cache),
                "hits": self._cache_hits,
                "misses": self._cache_misses,
                "hit_rate": hit_rate,
                "est_usd_saved": round(self._est_usd_saved, 4),
            }

        budget_pct = round((daily_spend / budget) * 100.0, 1) if budget > 0 else 0.0
        return {
            "mode": mode,
            "valid_modes": list(VALID_GOVERNOR_MODES),
            "daily_budget_usd": budget,
            "daily_spend_usd": daily_spend,
            "budget_pct": budget_pct,
            "survival_active": mode == "survival_offline" or (budget > 0 and daily_spend >= budget),
            "provider_limits": active_limits,
            "cache": cache_stats,
        }


_GLOBAL_GOVERNOR: ComputeGovernor | None = None


def get_compute_governor() -> ComputeGovernor:
    global _GLOBAL_GOVERNOR
    if _GLOBAL_GOVERNOR is None:
        _GLOBAL_GOVERNOR = ComputeGovernor()
    return _GLOBAL_GOVERNOR


def register_governor_tools(
    registry: ToolRegistry,
    governor: ComputeGovernor | None = None,
) -> ComputeGovernor:
    """Register `governor_status` and `governor_configure` tools."""
    gov = governor or get_compute_governor()

    async def _handle_status(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        st = gov.get_status(telemetry_engine=getattr(ctx, "telemetry_engine", None))
        return ToolResult(ok=True, output=json.dumps({"ok": True, **st}, ensure_ascii=False), summary=f"governor [{st['mode']}]")

    async def _handle_configure(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.bus is not None and gov._bus is None:
            gov.bind_bus(ctx.bus)
        mode = args.get("mode")
        budget = args.get("daily_budget_usd")
        res = gov.configure(
            mode=str(mode) if mode is not None else None,
            daily_budget_usd=float(budget) if budget is not None else None,
        )
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"governor configured")

    registry.register(
        ToolSpec(
            name="governor_status",
            description="Inspect Compute Governor mode, daily USD budget progress, active provider rate-limit shields, and response cache savings.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_status,
            mutating=False,
            worker_allowed=True,
            source="governor",
        )
    )
    registry.register(
        ToolSpec(
            name="governor_configure",
            description="Configure Kiri's Compute Governor mode ('apex'|'balanced'|'eco'|'survival_offline') and/or daily_budget_usd (0=unlimited).",
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": ["string", "null"], "enum": ["apex", "balanced", "eco", "survival_offline", None]},
                    "daily_budget_usd": {"type": ["number", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_configure,
            mutating=True,
            worker_allowed=False,
            source="governor",
        )
    )
    return gov
