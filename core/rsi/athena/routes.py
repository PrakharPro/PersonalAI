from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core.bus import Priority
from core.rsi.athena.chancellery import ATHENA_ENTITY_ID

ATHENA_ENTITY_ALIASES: frozenset[str] = frozenset({"athena", "prime_minister", "chancellery", "pm"})


def is_athena_entity_id(raw: str | None) -> bool:
    return str(raw or "").strip().lower().lstrip("@") in ATHENA_ENTITY_ALIASES


def _resolve_chancellery(wctx: Any) -> Any:
    st = getattr(wctx, "state", None)
    if st is None:
        return None
    return getattr(st, "athena_chancellery", None) or getattr(st, "architect_conveyor", None)


async def _read_json(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
        return dict(data) if isinstance(data, Mapping) else {}
    except Exception:
        return {}


async def handle_athena_chamber_conversation(wctx: Any, request: Request) -> JSONResponse:
    """Handle `GET`/`DELETE /api/shades/athena/conversation` independently of HeavenlyPrinciples."""
    pm = _resolve_chancellery(wctx)
    if pm is None or not hasattr(pm, "get_chamber_conversation"):
        return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
    if request.method == "DELETE":
        await asyncio.to_thread(pm.clear_chamber_conversation)
        return JSONResponse({"ok": True, "entity_id": ATHENA_ENTITY_ID, "messages": []})
    msgs = await asyncio.to_thread(pm.get_chamber_conversation)
    return JSONResponse({"ok": True, "entity_id": ATHENA_ENTITY_ID, "messages": msgs})


async def handle_athena_chamber_invoke(
    wctx: Any,
    request: Request,
    *,
    jobs: Any,
    to_jsonable: Callable[[Any], Any],
) -> JSONResponse:
    """Handle `POST /api/shades/athena/invoke` using the same Celestia async Chamber streaming contract."""
    pm = _resolve_chancellery(wctx)
    if pm is None or not hasattr(pm, "converse_in_chamber"):
        return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
    body = await _read_json(request)
    task = str(body.get("task") or "").strip()
    if not task:
        return JSONResponse({"ok": False, "error": "task is required"}, status_code=400)
    async_mode = bool(body.get("async_mode", False))
    req_run_id = str(body.get("run_id") or "").strip() or None
    rec_chamber = bool(body.get("record_chamber", True))

    async def _exec(job_obj: Any) -> dict[str, Any]:
        jobs._emit(
            "celestia.stream.start",
            {"run_id": job_obj.run_id, "entity_id": ATHENA_ENTITY_ID, "thread_id": "pantheon_chamber_athena"},
            priority=Priority.HIGH,
        )

        def _on_delta(delta: str) -> None:
            jobs.append_delta(job_obj.run_id, text_delta=delta, entity_id=ATHENA_ENTITY_ID)

        def _on_thinking(delta: str) -> None:
            jobs.append_delta(job_obj.run_id, thinking_delta=delta, entity_id=ATHENA_ENTITY_ID)

        res = await pm.converse_in_chamber(
            task,
            brain=getattr(wctx, "brain", None),
            on_text_delta=_on_delta,
            on_reasoning_delta=_on_thinking,
            cancel_event=job_obj.cancel_event,
            record_chamber=rec_chamber,
        )
        out = to_jsonable(res)
        jobs._emit(
            "celestia.stream.end",
            {
                "run_id": job_obj.run_id,
                "entity_id": ATHENA_ENTITY_ID,
                "reply": out.get("reply", "") if isinstance(out, Mapping) else "",
                "stance": out.get("stance", "sovereign") if isinstance(out, Mapping) else "sovereign",
                "mood_state": out.get("mood_state", "sovereign_pride") if isinstance(out, Mapping) else "sovereign_pride",
                "model": out.get("model") if isinstance(out, Mapping) else None,
            },
            priority=Priority.HIGH,
        )
        return out if isinstance(out, dict) else {"ok": True, "result": out}

    if async_mode:
        job = jobs.create_job(
            "chamber",
            run_id=req_run_id,
            label="Athena · Prime Minister",
            entity_id=ATHENA_ENTITY_ID,
            status_detail="Evaluating Chancellery strategy...",
            partial_data={"entity_id": ATHENA_ENTITY_ID, "task": task[:160]},
        )
        jobs.spawn(job, _exec)
        return JSONResponse(
            {
                "ok": True,
                "accepted": True,
                "run_id": job.run_id,
                "kind": "chamber",
                "entity_id": ATHENA_ENTITY_ID,
                "status": "running",
            },
            status_code=202,
        )

    sync_job = jobs.create_job(
        "chamber",
        run_id=req_run_id,
        label="Athena · Prime Minister",
        entity_id=ATHENA_ENTITY_ID,
        status_detail="Evaluating Chancellery strategy...",
        emit_started=bool(req_run_id),
    )
    try:
        out = await _exec(sync_job)
        jobs.finish(sync_job.run_id, out)
        return JSONResponse(out)
    except ValueError as exc:
        jobs.fail(sync_job.run_id, str(exc))
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        jobs.fail(sync_job.run_id, str(exc))
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


def build_athena_routes(wctx: Any, *, to_jsonable: Callable[[Any], Any] = lambda x: x) -> list[Route]:
    """Return all `/api/athena/*` Starlette routes cleanly isolated outside `core/web_server.py`."""

    async def api_athena_status(_request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "get_status"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        st = await asyncio.to_thread(pm.get_status)
        return JSONResponse({"ok": True, "athena": to_jsonable(st)})

    async def api_athena_config(request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "update_config"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        body = await _read_json(request)
        kw = {
            k: body[k]
            for k in (
                "enabled",
                "auto_summit",
                "auto_refill",
                "auto_drain",
                "low_watermark",
                "high_watermark",
                "max_parallel_per_wave",
                "max_frontend_per_wave",
                "min_review_score",
                "reset_circuit_breaker",
            )
            if k in body
        }
        try:
            st = await asyncio.to_thread(pm.update_config, **kw)
            return JSONResponse({"ok": True, "athena": to_jsonable(st)})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def api_athena_summits_list(request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "summit_runner"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        try:
            limit = int(request.query_params.get("limit") or 12)
        except ValueError:
            limit = 12
        summits = await asyncio.to_thread(pm.summit_runner.list_summits, limit=limit)
        return JSONResponse({"ok": True, "summits": to_jsonable(summits)})

    async def api_athena_summit_convene(request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "convene_upgrade_summit"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        body = await _read_json(request)
        user_pitch = str(body.get("user_pitch") or body.get("pitch") or "").strip()
        async_mode = bool(body.get("async_mode", False))
        if async_mode and hasattr(pm, "_spawn_bg"):
            pm._spawn_bg(
                pm.convene_upgrade_summit(force=True, user_pitch=user_pitch, trigger="user_ui"),
                name="api.athena_summit",
            )
            st = await asyncio.to_thread(pm.get_status)
            return JSONResponse({"ok": True, "accepted": True, "athena": to_jsonable(st)}, status_code=202)
        res = await pm.convene_upgrade_summit(force=True, user_pitch=user_pitch, trigger="user_ui")
        st = await asyncio.to_thread(pm.get_status)
        return JSONResponse({"ok": bool(res.get("ok", True)), "result": to_jsonable(res), "athena": to_jsonable(st)})

    async def api_athena_directives_post(request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "add_directive"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        body = await _read_json(request)
        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "text is required"}, status_code=400)
        entry = await asyncio.to_thread(pm.add_directive, text, source=str(body.get("source") or "user_ui"))
        st = await asyncio.to_thread(pm.get_status)
        return JSONResponse({"ok": True, "directive": to_jsonable(entry), "athena": to_jsonable(st)})

    async def api_athena_directive_delete(request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "delete_directive"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        did = str(request.path_params.get("directive_id") or "").strip()
        removed = await asyncio.to_thread(pm.delete_directive, did)
        st = await asyncio.to_thread(pm.get_status)
        return JSONResponse({"ok": removed, "athena": to_jsonable(st)}, status_code=200 if removed else 404)

    async def api_athena_codebase_map(request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "get_codebase_health"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        refresh = str(request.query_params.get("refresh") or "").strip().lower() in ("1", "true", "yes")
        rep = await asyncio.to_thread(pm.get_codebase_health, force_refresh=refresh)
        return JSONResponse({"ok": True, "codebase_health": to_jsonable(rep)})

    async def api_athena_reviews(_request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None:
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        reviews = list(getattr(pm, "pr_reviews", []) or [])
        return JSONResponse({"ok": True, "reviews": to_jsonable(reviews)})

    async def api_athena_drain(_request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "drain_next_wave"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        res = await pm.drain_next_wave(force=True)
        st = await asyncio.to_thread(pm.get_status)
        return JSONResponse({"ok": bool(res.get("ok", True)), "result": to_jsonable(res), "athena": to_jsonable(st)})

    async def api_athena_item(request: Request) -> JSONResponse:
        pm = _resolve_chancellery(wctx)
        if pm is None or not hasattr(pm, "manage_item"):
            return JSONResponse({"ok": False, "error": "Athena Chancellery unavailable"}, status_code=503)
        try:
            item_id = int(request.path_params.get("item_id") or "0")
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid item_id"}, status_code=400)
        body = await _read_json(request)
        action = str(body.get("action") or "").strip().lower()
        prio = body.get("priority")
        res = await pm.manage_item(item_id, action, priority=int(prio) if prio is not None else None)
        st = await asyncio.to_thread(pm.get_status)
        return JSONResponse(
            {"ok": bool(res.get("ok", False)), "result": to_jsonable(res), "athena": to_jsonable(st)},
            status_code=200 if res.get("ok") else 400,
        )

    return [
        Route("/api/athena/status", api_athena_status, methods=["GET"]),
        Route("/api/athena/config", api_athena_config, methods=["PATCH"]),
        Route("/api/athena/summits", api_athena_summits_list, methods=["GET"]),
        Route("/api/athena/summits/convene", api_athena_summit_convene, methods=["POST"]),
        Route("/api/athena/directives", api_athena_directives_post, methods=["POST"]),
        Route("/api/athena/directives/{directive_id}", api_athena_directive_delete, methods=["DELETE"]),
        Route("/api/athena/codebase-map", api_athena_codebase_map, methods=["GET"]),
        Route("/api/athena/reviews", api_athena_reviews, methods=["GET"]),
        Route("/api/athena/drain", api_athena_drain, methods=["POST"]),
        Route("/api/athena/items/{item_id}", api_athena_item, methods=["POST"]),
    ]
