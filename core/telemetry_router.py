"""Telemetry & token-savings REST API routes extracted from core/web_server.py."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse


def _empty_analytics() -> dict[str, Any]:
    return {
        "total_turns": 0,
        "total_cost_usd": 0.0,
        "total_input_tokens": 0,
        "total_cached_tokens": 0,
        "total_output_tokens": 0,
        "cache_hit_rate": 0.0,
        "avg_ttft_ms": 0.0,
        "avg_total_ms": 0.0,
        "success_rate": 1.0,
        "by_provider": [],
        "by_task_kind": [],
        "recent_turns": [],
    }


def _default_to_jsonable(obj: Any) -> Any:
    return obj


async def _default_json_body(request: Request) -> dict[str, Any]:
    try:
        raw = await request.json()
        return dict(raw) if isinstance(raw, Mapping) else {}
    except Exception:
        return {}


def _default_safe_float_param(
    raw: Any,
    *,
    default: float,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        val = default
    elif isinstance(raw, str) and not raw.strip():
        val = default
    else:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            val = default
        if not math.isfinite(val):
            val = default
    if min_value is not None:
        val = max(min_value, val)
    if max_value is not None:
        val = min(max_value, val)
    return val


def build_telemetry_handlers(
    wctx: Any,
    *,
    resolve_telemetry_engine: Callable[[Any], Any],
    get_token_optimizer: Callable[[Any], Any],
    to_jsonable: Callable[[Any], Any] = _default_to_jsonable,
    json_body: Callable[[Request], Awaitable[dict[str, Any]]] = _default_json_body,
    safe_float_param: Callable[..., float] = _default_safe_float_param,
) -> dict[str, Callable[[Request], Awaitable[JSONResponse]]]:
    """Build Starlette handlers for `/api/telemetry/*` without importing `core.web_server`."""

    async def api_telemetry_analytics(request: Request) -> JSONResponse:
        tel = resolve_telemetry_engine(wctx)
        if tel is None:
            return JSONResponse(
                {
                    "ok": True,
                    "available": False,
                    "analytics": _empty_analytics(),
                }
            )
        hours = safe_float_param(
            request.query_params.get("hours"),
            default=168.0,
            min_value=1.0,
            max_value=24.0 * 365,
        )
        analytics = await asyncio.to_thread(tel.get_analytics, hours=hours)
        return JSONResponse({"ok": True, "available": True, "analytics": to_jsonable(analytics)})

    async def api_telemetry_recommend(request: Request) -> JSONResponse:
        tel = resolve_telemetry_engine(wctx)
        if tel is None:
            return JSONResponse({"ok": False, "error": "RoutingTelemetryEngine unavailable"}, status_code=503)
        body = await json_body(request)
        text = str(body.get("text") or body.get("prompt") or "").strip()
        avail = body.get("available_providers") if isinstance(body.get("available_providers"), list) else None
        rec = await asyncio.to_thread(tel.recommend_route, text, available_providers=avail)
        return JSONResponse({"ok": True, "recommendation": to_jsonable(rec)})

    async def api_telemetry_token_savings(request: Request) -> JSONResponse:
        opt = get_token_optimizer(wctx)
        if opt is None:
            return JSONResponse({"ok": False, "error": "TokenOptimizer unavailable"}, status_code=503)
        if request.method == "PATCH":
            body = await json_body(request)
            stats = opt.configure(
                enabled=body.get("enabled") if "enabled" in body else None,
                prefer_cheapest_for_easy=body.get("prefer_cheapest_for_easy") if "prefer_cheapest_for_easy" in body else None,
                dynamic_schema_pruning=body.get("dynamic_schema_pruning") if "dynamic_schema_pruning" in body else None,
                tool_output_compression=body.get("tool_output_compression") if "tool_output_compression" in body else None,
            )
            return JSONResponse({"ok": True, "stats": to_jsonable(stats)})
        return JSONResponse({"ok": True, "stats": to_jsonable(opt.get_stats())})

    return {
        "analytics": api_telemetry_analytics,
        "recommend": api_telemetry_recommend,
        "token_savings": api_telemetry_token_savings,
    }
