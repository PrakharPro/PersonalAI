from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from core.memory import VALID_RSI_STATUSES
from core.rsi.config import sanitize_rsi_text
from core.rsi.deployer import MergePreconditionError
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier


def _parse_iso_utc(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _elapsed_seconds(iso_ts: Any, now_utc: datetime) -> int | None:
    dt = _parse_iso_utc(iso_ts)
    if dt is None:
        return None
    return max(0, int((now_utc - dt).total_seconds()))


def _get_rsi_runtime_info(ctx: ToolContext) -> tuple[datetime, set[int], Any]:
    orch = getattr(ctx, "rsi_orchestrator", None)
    now_fn = getattr(orch, "_now_utc", None) if orch is not None else None
    if callable(now_fn):
        raw_now = now_fn()
        now_utc = raw_now.astimezone(timezone.utc) if raw_now.tzinfo else raw_now.replace(tzinfo=timezone.utc)
    else:
        now_utc = datetime.now(timezone.utc)
    active_ids: set[int] = set()
    if orch is not None:
        active_fn = getattr(orch, "active_run_ids", None)
        if callable(active_fn):
            active_ids = {int(rid) for rid in active_fn()}
        elif bool(getattr(orch, "is_busy", lambda: False)()):
            legacy_rid = getattr(orch, "_active_run_id", None)
            if legacy_rid is not None:
                active_ids.add(int(legacy_rid))
    return now_utc, active_ids, orch


def _parse_run_id(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


async def _handle_rsi_list_runs(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "list_rsi_runs"):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "RSI ledger unavailable."}),
            summary="rsi ledger unavailable",
        )

    raw_status = args.get("status")
    status: str | None = None
    if isinstance(raw_status, str) and raw_status.strip():
        st = raw_status.strip().lower()
        if st != "all":
            if st not in VALID_RSI_STATUSES:
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": f"Invalid status filter: {st!r}"}),
                    summary="invalid rsi status",
                )
            status = st

    raw_limit = args.get("limit")
    try:
        limit = max(1, min(50, int(raw_limit))) if raw_limit is not None and not isinstance(raw_limit, bool) else 15
    except (TypeError, ValueError):
        limit = 15

    now_utc, active_ids, orch = _get_rsi_runtime_info(ctx)
    runs = await asyncio.to_thread(ctx.memory.list_rsi_runs, status=status, limit=limit)
    compact = []
    for r in runs:
        rid = int(r["id"])
        is_act = rid in active_ids
        act_info = (
            orch.get_active_run_info(rid)
            if (is_act and orch is not None and callable(getattr(orch, "get_active_run_info", None)))
            else None
        )
        db_since_upd = _elapsed_seconds(r.get("updated_at"), now_utc)
        live_age = act_info.get("last_step_age_seconds") if isinstance(act_info, dict) else None
        eff_since_upd = (
            min(db_since_upd, int(live_age))
            if (is_act and isinstance(live_age, (int, float)) and db_since_upd is not None)
            else (int(live_age) if (is_act and isinstance(live_age, (int, float))) else db_since_upd)
        )
        compact.append(
            {
                "id": rid,
                "slug": r["slug"],
                "title": r["title"],
                "trigger_source": r["trigger_source"],
                "status": r["status"],
                "is_active": is_act,
                "active_stage": (act_info or {}).get("stage") if is_act else None,
                "live_step_count": int((act_info or {}).get("step_count") or 0) if is_act else 0,
                "last_step_age_seconds": live_age if is_act else None,
                "latest_step": sanitize_rsi_text((act_info or {}).get("latest_step") or "", max_len=160, single_line=True)
                if is_act
                else "",
                "campaign_id": r.get("campaign_id"),
                "builder_backend": r.get("builder_backend", "agy"),
                "branch_name": r.get("branch_name"),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "age_seconds": _elapsed_seconds(r.get("created_at"), now_utc),
                "seconds_since_update": eff_since_upd,
                "verification_summary": (r.get("verification") or {}).get("summary", ""),
                "error": r.get("error"),
            }
        )
    mq = getattr(orch, "merge_queue", None) if orch is not None else None
    campaigns = (
        await asyncio.to_thread(ctx.memory.list_rsi_campaigns, limit=10)
        if hasattr(ctx.memory, "list_rsi_campaigns")
        else []
    )
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "now_utc": now_utc.isoformat().replace("+00:00", "Z"),
                "count": len(compact),
                "active_run_ids": sorted(active_ids),
                "merge_queue": mq.snapshot() if (mq is not None and hasattr(mq, "snapshot")) else None,
                "campaigns": campaigns,
                "runs": compact,
            },
            ensure_ascii=True,
        ),
        summary=f"listed {len(compact)} rsi runs ({len(active_ids)} active)",
    )


async def _handle_rsi_inspect_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "get_rsi_run"):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "RSI ledger unavailable."}),
            summary="rsi ledger unavailable",
        )
    rid = _parse_run_id(args.get("run_id"))
    if rid is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Invalid positive integer run_id."}),
            summary="invalid run_id",
        )

    run = await asyncio.to_thread(ctx.memory.get_rsi_run, rid)
    if run is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"RSI run #{rid} not found."}),
            summary=f"rsi #{rid} missing",
        )

    now_utc, active_ids, orch = _get_rsi_runtime_info(ctx)
    run_id = int(run["id"])
    is_active = run_id in active_ids
    act_info = (
        orch.get_active_run_info(run_id)
        if (is_active and orch is not None and callable(getattr(orch, "get_active_run_info", None)))
        else None
    )
    active_stage = (act_info or {}).get("stage") if is_active else None
    raw_wt = str(run.get("worktree_path") or "").strip()
    worktree_workspace: str | None = None
    if raw_wt:
        try:
            if Path(raw_wt).resolve().is_dir():
                worktree_workspace = f"rsi_run_{run_id}"
        except OSError:
            worktree_workspace = None
    diff_reviewed = bool(
        hasattr(ctx.memory, "has_rsi_diff_reviewed")
        and await asyncio.to_thread(ctx.memory.has_rsi_diff_reviewed, run_id)
    )
    transcript_preview = [
        {
            "role": str(item.get("role", "")),
            "phase": str(item.get("phase", "")),
            "content": sanitize_rsi_text(item.get("content", ""), max_len=500),
        }
        for item in (run.get("transcript") or [])[:12]
        if isinstance(item, dict)
    ]
    raw_live_steps = list((act_info or {}).get("steps") or []) if (is_active and isinstance(act_info, dict)) else []
    recent_live_steps = [
        {
            "step_type": str(st.get("step_type", "")),
            "tool_name": str(st.get("tool_name", "")),
            "state": str(st.get("state", "")),
            "summary": sanitize_rsi_text(st.get("summary", ""), max_len=180, single_line=True),
            "elapsed_ms": st.get("elapsed_ms"),
        }
        for st in raw_live_steps[-10:]
        if isinstance(st, dict)
    ]
    live_step_age = (act_info or {}).get("last_step_age_seconds") if (is_active and isinstance(act_info, dict)) else None
    db_since_upd = _elapsed_seconds(run.get("updated_at"), now_utc)
    eff_since_upd = (
        min(db_since_upd, int(live_step_age))
        if (is_active and isinstance(live_step_age, (int, float)) and db_since_upd is not None)
        else (int(live_step_age) if (is_active and isinstance(live_step_age, (int, float))) else db_since_upd)
    )
    payload = {
        "ok": True,
        "now_utc": now_utc.isoformat().replace("+00:00", "Z"),
        "run": {
            "id": run_id,
            "slug": run["slug"],
            "title": run["title"],
            "trigger_source": run["trigger_source"],
            "status": run["status"],
            "is_active": is_active,
            "active_stage": active_stage,
            "live_step_count": int((act_info or {}).get("step_count") or len(raw_live_steps)) if is_active else 0,
            "last_step_age_seconds": live_step_age,
            "latest_step": sanitize_rsi_text((act_info or {}).get("latest_step") or "", max_len=180, single_line=True)
            if is_active
            else "",
            "recent_live_steps": recent_live_steps,
            "builder_backend": run.get("builder_backend", "agy"),
            "branch_name": run.get("branch_name"),
            "base_sha": run.get("base_sha"),
            "worktree_workspace": worktree_workspace,
            "diff_reviewed": diff_reviewed,
            "agy_conversation_id": run.get("agy_conversation_id"),
            "created_at": run.get("created_at"),
            "updated_at": run.get("updated_at"),
            "age_seconds": _elapsed_seconds(run.get("created_at"), now_utc),
            "seconds_since_update": eff_since_upd,
            "proposal": run.get("proposal") or {},
            "diff_stat": run.get("diff_stat") or "",
            "verification": run.get("verification") or {},
            "transcript": transcript_preview,
            "error": run.get("error"),
        },
    }
    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=True),
        summary=f"inspected rsi #{rid} ({run['status']})",
    )


async def _handle_rsi_read_diff(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    deployer = getattr(ctx, "rsi_deployer", None)
    if deployer is None or not hasattr(deployer, "read_run_diff"):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "RSI deployer diff reader is unavailable."}),
            summary="rsi deployer unavailable",
            is_dev_tool=True,
        )
    rid = _parse_run_id(args.get("run_id"))
    if rid is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Invalid positive integer run_id."}),
            summary="invalid run_id",
            is_dev_tool=True,
        )
    raw_path = args.get("path")
    path_arg = str(raw_path).strip() if isinstance(raw_path, str) and raw_path.strip() else None
    try:
        res = await deployer.read_run_diff(
            rid,
            rel_path=path_arg,
            record_review=False,
            trigger_source=ctx.trigger_source,
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True),
            summary=f"read rsi #{rid} diff failed",
            is_dev_tool=True,
        )
    return ToolResult(
        ok=True,
        output=json.dumps(res, ensure_ascii=True),
        summary=f"read diff for rsi #{rid} ({len(res.get('changed_files', []))} files)",
        is_dev_tool=True,
    )


async def _check_rsi_merge_preconditions(args: dict[str, Any], ctx: ToolContext) -> ToolResult | None:
    rid = _parse_run_id(args.get("run_id"))
    if rid is None:
        return ToolResult(
            ok=False,
            denied=False,
            output=json.dumps(
                {
                    "ok": False,
                    "error_code": "INVALID_RUN_ID",
                    "failed_codes": ["INVALID_RUN_ID"],
                    "error": "Invalid positive integer run_id.",
                },
                ensure_ascii=True,
            ),
            summary="invalid run_id",
            metadata={"precondition_failed": True, "error_code": "INVALID_RUN_ID"},
        )
    deployer = getattr(ctx, "rsi_deployer", None)
    if deployer is None or not hasattr(deployer, "check_merge_preconditions"):
        return ToolResult(
            ok=False,
            denied=False,
            output=json.dumps(
                {
                    "ok": False,
                    "run_id": rid,
                    "error_code": "DEPLOYER_UNAVAILABLE",
                    "failed_codes": ["DEPLOYER_UNAVAILABLE"],
                    "error": "RSI deployer is unavailable.",
                },
                ensure_ascii=True,
            ),
            summary="rsi deployer unavailable",
            metadata={"precondition_failed": True, "error_code": "DEPLOYER_UNAVAILABLE"},
        )
    report = await deployer.check_merge_preconditions(rid)
    if report.get("ok"):
        return None
    failed_codes = list(report.get("failed_codes") or [])
    return ToolResult(
        ok=False,
        denied=False,
        output=json.dumps(report, ensure_ascii=True),
        summary=f"merge preconditions failed for rsi #{rid} ({', '.join(failed_codes)})",
        metadata={
            "precondition_failed": True,
            "error_code": report.get("error_code"),
            "failed_codes": failed_codes,
        },
    )


async def _handle_rsi_start_upgrade(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    orchestrator = getattr(ctx, "rsi_orchestrator", None)
    if orchestrator is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "RSI orchestrator is unavailable."}),
            summary="rsi orchestrator unavailable",
        )

    raw_goal = args.get("goal")
    goal = sanitize_rsi_text(raw_goal, max_len=8000) if isinstance(raw_goal, str) and raw_goal.strip() else None
    thread_id = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"

    res = await orchestrator.start_background_run(
        trigger_source="user_request",
        user_goal=goal,
        thread_id=thread_id,
    )
    if not res.get("ok"):
        return ToolResult(
            ok=False,
            output=json.dumps(res, ensure_ascii=True),
            summary=sanitize_rsi_text(res.get("error", "rsi start rejected"), max_len=120, single_line=True),
        )
    return ToolResult(
        ok=True,
        output=json.dumps(res, ensure_ascii=True),
        summary=f"queued isolated rsi run ({res.get('goal', 'self-diagnosis')})",
    )


async def _handle_rsi_start_campaign(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    orchestrator = getattr(ctx, "rsi_orchestrator", None)
    if orchestrator is None or not hasattr(orchestrator, "start_campaign"):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "RSI campaign orchestrator is unavailable."}),
            summary="rsi campaign unavailable",
        )
    raw_goal = args.get("goal")
    goal = sanitize_rsi_text(raw_goal, max_len=8000) if isinstance(raw_goal, str) and raw_goal.strip() else None
    raw_max = args.get("max_upgrades")
    try:
        max_upgrades = max(1, min(8, int(raw_max))) if raw_max is not None and not isinstance(raw_max, bool) else 5
    except (TypeError, ValueError):
        max_upgrades = 5
    thread_id = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
    res = await orchestrator.start_campaign(
        goal=goal,
        max_items=max_upgrades,
        trigger_source="user_request",
        thread_id=thread_id,
    )
    if not res.get("ok"):
        return ToolResult(
            ok=False,
            output=json.dumps(res, ensure_ascii=True),
            summary=sanitize_rsi_text(res.get("error", "rsi campaign rejected"), max_len=120, single_line=True),
        )
    return ToolResult(
        ok=True,
        output=json.dumps(res, ensure_ascii=True),
        summary=f"started parallel rsi campaign #{res.get('campaign_id')} (up to {max_upgrades} upgrades)",
    )


async def _handle_rsi_manage_backlog(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "list_rsi_backlog"):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "RSI backlog store unavailable."}),
            summary="backlog unavailable",
        )
    action = str(args.get("action") or "list").strip().lower()
    conveyor = (
        getattr(ctx.state, "athena_chancellery", None) or getattr(ctx.state, "architect_conveyor", None)
        if getattr(ctx, "state", None) is not None
        else None
    )
    if action in ("conveyor_status", "athena_status"):
        if conveyor is None or not hasattr(conveyor, "get_status"):
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Athena Chancellery unavailable."}), summary="athena unavailable")
        st = conveyor.get_status()
        return ToolResult(ok=True, output=json.dumps({"ok": True, "athena": st, "conveyor": st}, ensure_ascii=True), summary=f"athena open={st.get('open_count', 0)}/{st.get('high_watermark', 8)}")
    if action in ("refill", "convene_summit", "athena_summit"):
        if conveyor is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Athena Chancellery unavailable."}), summary="athena unavailable")
        if hasattr(conveyor, "convene_upgrade_summit"):
            res = await conveyor.convene_upgrade_summit(force=True, user_pitch=str(args.get("pitch") or args.get("title") or ""), trigger="tool")
        elif hasattr(conveyor, "run_architect_refill"):
            res = await conveyor.run_architect_refill(force=True)
        else:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Summit unavailable."}), summary="summit unavailable")
        return ToolResult(ok=bool(res.get("ok", True)), output=json.dumps(res, ensure_ascii=True), summary=f"athena summit approved {res.get('stocked', 0)}")
    if action == "athena_directive":
        if conveyor is None or not hasattr(conveyor, "add_directive"):
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Athena Chancellery unavailable."}), summary="athena unavailable")
        dtext = str(args.get("title") or args.get("problem_statement") or "").strip()
        if not dtext:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Directive text required in title."}), summary="missing directive")
        entry = conveyor.add_directive(dtext, source="kiri_tool")
        return ToolResult(ok=True, output=json.dumps({"ok": True, "directive": entry}, ensure_ascii=True), summary="recorded Athena directive")
    if action == "drain":
        if conveyor is None or not hasattr(conveyor, "drain_next_wave"):
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Grand Architect conveyor unavailable."}), summary="conveyor unavailable")
        res = await conveyor.drain_next_wave(force=True)
        return ToolResult(ok=bool(res.get("ok", True)), output=json.dumps(res, ensure_ascii=True), summary="triggered conveyor wave drain")
    if action in ("pause_conveyor", "resume_conveyor"):
        if conveyor is None or not hasattr(conveyor, "update_config"):
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Grand Architect conveyor unavailable."}), summary="conveyor unavailable")
        resuming = action == "resume_conveyor"
        st = conveyor.update_config(auto_drain=resuming, auto_refill=resuming, reset_circuit_breaker=resuming)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "conveyor": st}, ensure_ascii=True), summary=f"{'resumed' if resuming else 'paused'} 24/7 conveyor")
    if action == "retry_blocked":
        item_id = _parse_run_id(args.get("item_id"))
        if item_id is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Valid positive integer item_id is required."}), summary="invalid item_id")
        if conveyor is not None and hasattr(conveyor, "manage_item"):
            res = await conveyor.manage_item(item_id, "retry")
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=True), summary=f"reset blocked backlog #{item_id}")
        upd = await asyncio.to_thread(ctx.memory.update_rsi_backlog_item, item_id, status="open", linked_run_id=None)
        return ToolResult(ok=upd is not None, output=json.dumps({"ok": upd is not None, "item": upd}, ensure_ascii=True), summary=f"reopened backlog #{item_id}")
    if action == "list":
        status = str(args.get("status") or "").strip().lower() or None
        items = await asyncio.to_thread(ctx.memory.list_rsi_backlog, status=status, limit=40)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "items": items}, ensure_ascii=True),
            summary=f"listed {len(items)} backlog item(s)",
        )
    if action == "add":
        title = sanitize_rsi_text(args.get("title") or "", max_len=180, single_line=True)
        if not title:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "title is required for action='add'."}),
                summary="missing title",
            )
        prob = sanitize_rsi_text(args.get("problem_statement") or title, max_len=2000)
        prio = max(1, min(10, int(args.get("priority") or 6)))
        files = (
            [str(f).strip() for f in (args.get("suggested_files") or []) if str(f).strip()]
            if isinstance(args.get("suggested_files"), list)
            else []
        )
        ev_add: dict[str, Any] = {}
        raw_dom = str(args.get("domain") or "").strip().lower()
        if raw_dom in ("celestia", "kiri_core"):
            ev_add["domain"] = raw_dom
        raw_arch = sanitize_rsi_text(args.get("proposed_architecture") or "", max_len=2000)
        if raw_arch and files:
            ev_add["blueprint"] = {
                "slug": "-".join(title.lower().split())[:42],
                "title": title,
                "problem_statement": prob,
                "user_value": f"Delivers prioritized upgrade: {title}",
                "proposed_architecture": raw_arch,
                "files_in_scope": files,
                "acceptance_criteria": ["Implementation matches architecture and deterministic unit tests pass."],
                "touches_overlay": any("overlay.py" in f.lower() for f in files),
            }
        item = await asyncio.to_thread(
            ctx.memory.upsert_rsi_backlog_item,
            fingerprint="",
            title=title,
            problem_statement=prob,
            source="user_note",
            priority=prio,
            suggested_files=files,
            evidence=ev_add or None,
        )
        if getattr(ctx, "bus", None) is not None and hasattr(ctx.bus, "emit_nowait"):
            from core.bus import Event
            ctx.bus.emit_nowait(Event(topic="rsi.backlog.updated", payload={"item_id": item["id"], "action": "add"}, source="rsi_tools"))
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "item": item}, ensure_ascii=True),
            summary=f"added backlog #{item['id']}",
        )
    if action in ("prioritize", "dismiss"):
        item_id = _parse_run_id(args.get("item_id"))
        if item_id is None:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "Valid positive integer item_id is required."}),
                summary="invalid item_id",
            )
        if action == "dismiss":
            upd = await asyncio.to_thread(ctx.memory.update_rsi_backlog_item, item_id, status="dismissed")
        else:
            prio = max(1, min(10, int(args.get("priority") or 8)))
            upd = await asyncio.to_thread(ctx.memory.update_rsi_backlog_item, item_id, priority=prio, status="open")
        if upd is None:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Backlog item #{item_id} not found."}),
                summary="not found",
            )
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "item": upd}, ensure_ascii=True),
            summary=f"{action}d backlog #{item_id}",
        )
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": f"Unknown backlog action: {action!r}"}),
        summary="invalid action",
    )


async def _handle_rsi_merge_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    deployer = getattr(ctx, "rsi_deployer", None)
    if deployer is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "RSI deployer is unavailable."}),
            summary="rsi deployer unavailable",
        )
    rid = _parse_run_id(args.get("run_id"))
    if rid is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Invalid positive integer run_id."}),
            summary="invalid run_id",
        )

    try:
        res = await deployer.merge_and_activate(rid)
    except MergePreconditionError as exc:
        failed_codes = list(exc.report.get("failed_codes") or [])
        return ToolResult(
            ok=False,
            denied=False,
            output=json.dumps(exc.report, ensure_ascii=True),
            summary=f"merge preconditions failed for rsi #{rid} ({', '.join(failed_codes)})",
            metadata={
                "precondition_failed": True,
                "error_code": exc.report.get("error_code"),
                "failed_codes": failed_codes,
            },
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True),
            summary=f"merge rsi #{rid} failed",
        )
    return ToolResult(
        ok=True,
        output=json.dumps(res, ensure_ascii=True),
        summary=f"merged rsi #{rid}",
    )


async def _handle_rsi_reject_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    deployer = getattr(ctx, "rsi_deployer", None)
    if deployer is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "RSI deployer is unavailable."}),
            summary="rsi deployer unavailable",
        )
    rid = _parse_run_id(args.get("run_id"))
    if rid is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Invalid positive integer run_id."}),
            summary="invalid run_id",
        )
    raw_reason = args.get("reason")
    reason = (
        sanitize_rsi_text(raw_reason, max_len=200, single_line=True)
        if isinstance(raw_reason, str) and raw_reason.strip()
        else "Rejected by user"
    )
    try:
        orchestrator = getattr(ctx, "rsi_orchestrator", None)
        if orchestrator is not None and callable(getattr(orchestrator, "cancel_active_run", None)):
            await orchestrator.cancel_active_run(rid)
        res = await deployer.reject_run(rid, reason=reason)
    except Exception as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True),
            summary=f"reject rsi #{rid} failed",
        )
    return ToolResult(
        ok=True,
        output=json.dumps(res, ensure_ascii=True),
        summary=f"rejected rsi #{rid}",
    )


def register_rsi_tools(registry: ToolRegistry) -> None:
    """Register consolidated RSI tools (`rsi_run`, `rsi_inspect`, `rsi_decide`, `rsi_backlog`) + hidden legacy aliases."""

    async def _handle_unified_rsi_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_max = args.get("max_upgrades")
        try:
            max_upgrades = int(raw_max) if raw_max is not None and not isinstance(raw_max, bool) else 1
        except (TypeError, ValueError):
            max_upgrades = 1
        if max_upgrades > 1:
            return await _handle_rsi_start_campaign(
                {"goal": args.get("goal"), "max_upgrades": max_upgrades},
                ctx,
            )
        return await _handle_rsi_start_upgrade({"goal": args.get("goal")}, ctx)

    async def _handle_unified_rsi_inspect(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        if not action:
            if _parse_run_id(args.get("run_id")) is not None:
                action = "diff" if args.get("path") else "inspect"
            else:
                action = "list"

        if action == "list":
            return await _handle_rsi_list_runs(args, ctx)
        if action == "inspect":
            return await _handle_rsi_inspect_run(args, ctx)
        if action == "diff":
            return await _handle_rsi_read_diff(args, ctx)
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Unknown rsi_inspect action: {action!r}"}),
            summary="invalid rsi_inspect action",
        )

    async def _handle_unified_rsi_decide(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        if action == "merge":
            gate = await _check_rsi_merge_preconditions(args, ctx)
            if gate is not None:
                return gate
            return await _handle_rsi_merge_run(args, ctx)
        if action == "reject":
            return await _handle_rsi_reject_run(args, ctx)
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Unknown rsi_decide action: {action!r}. Use 'merge' or 'reject'."}),
            summary="invalid rsi_decide action",
        )

    # ── Consolidated LLM-visible RSI Tools (4) ───────────────────────────────

    registry.register(
        ToolSpec(
            name="rsi_run",
            description=(
                "Launch Kiri's self-improvement in isolated sibling git worktree(s) (AGY-Unified with native fallback). "
                "max_upgrades=1 (default) queues a single upgrade; max_upgrades=2..8 launches a parallel scout+build "
                "campaign with disjoint file scopes, serialized LocalMergeQueue landing, and one batched hot-swap. "
                "Only launcher.py, core/tools/catastrophic_fuse.py, real secrets, and deleting existing tests/evals are off-limits."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {
                        "type": ["string", "null"],
                        "description": "Upgrade goal/directive, or null for autonomous self-diagnosis from backlog/telemetry.",
                    },
                    "max_upgrades": {
                        "type": ["integer", "null"],
                        "description": "1 for single run (default), or 2..8 for a parallel multi-upgrade campaign.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_unified_rsi_run,
            mutating=True,
            worker_allowed=False,
            source="rsi",
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_inspect",
            description=(
                "Inspect RSI self-improvement runs. action='list' lists runs/campaigns/merge queue; "
                "action='inspect' shows run details/verification/transcript; action='diff' reads unified git diff "
                "(active worktree, unmerged branch, or merged commit)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "inspect", "diff"]},
                    "status": {
                        "type": ["string", "null"],
                        "enum": [*VALID_RSI_STATUSES, "all", None],
                    },
                    "limit": {"type": ["integer", "null"]},
                    "run_id": {"type": ["integer", "null"]},
                    "path": {"type": ["string", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_unified_rsi_inspect,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="rsi",
            max_output_chars=128_000,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_decide",
            description=(
                "Merge (action='merge') a verified ready_to_merge RSI run onto main or reject/discard (action='reject') it. "
                "Note: active building/verifying AGY runs commonly take 2-8 minutes — wait for completion instead of rejecting mid-build unless genuinely stuck."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["merge", "reject"]},
                    "run_id": {"type": "integer", "description": "Numeric RSI run ID."},
                    "reason": {"type": ["string", "null"], "description": "Optional reason when rejecting."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_unified_rsi_decide,
            mutating=True,
            worker_allowed=False,
            source="rsi",
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_backlog",
            description="List, add, prioritize, dismiss, or operate Kiri's 24/7 Grand Architect RSI backlog conveyor.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "add",
                            "prioritize",
                            "dismiss",
                            "retry_blocked",
                            "conveyor_status",
                            "refill",
                            "drain",
                            "pause_conveyor",
                            "resume_conveyor",
                        ],
                    },
                    "status": {"type": ["string", "null"], "enum": ["open", "in_progress", "blocked", "resolved", "dismissed", "all", None]},
                    "item_id": {"type": ["integer", "null"]},
                    "title": {"type": ["string", "null"]},
                    "problem_statement": {"type": ["string", "null"]},
                    "proposed_architecture": {"type": ["string", "null"]},
                    "domain": {"type": ["string", "null"], "enum": ["celestia", "kiri_core", None]},
                    "priority": {"type": ["integer", "null"]},
                    "suggested_files": {"type": ["array", "null"], "items": {"type": "string"}},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_manage_backlog,
            mutating=False,
            worker_allowed=False,
            source="rsi",
        )
    )

    # ── Hidden Backward-Compat Aliases (8) ───────────────────────────────────

    registry.register(
        ToolSpec(
            name="rsi_list_runs",
            description="Legacy alias for rsi_inspect(action='list', ...).",
            parameters={
                "type": "object",
                "properties": {
                    "status": {"type": ["string", "null"], "enum": [*VALID_RSI_STATUSES, "all", None]},
                    "limit": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_rsi_list_runs,
            mutating=False,
            worker_allowed=True,
            source="rsi",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_inspect_run",
            description="Legacy alias for rsi_inspect(action='inspect', run_id=...).",
            parameters={
                "type": "object",
                "properties": {"run_id": {"type": "integer"}},
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_rsi_inspect_run,
            mutating=False,
            worker_allowed=True,
            source="rsi",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_read_diff",
            description="Legacy alias for rsi_inspect(action='diff', run_id=...).",
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {"type": "integer"},
                    "path": {"type": ["string", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_rsi_read_diff,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="rsi",
            max_output_chars=128_000,
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_start_upgrade",
            description="Legacy alias for rsi_run(goal=..., max_upgrades=1).",
            parameters={
                "type": "object",
                "properties": {"goal": {"type": ["string", "null"]}},
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_start_upgrade,
            mutating=True,
            worker_allowed=False,
            source="rsi",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_start_campaign",
            description="Legacy alias for rsi_run(goal=..., max_upgrades=...).",
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": ["string", "null"]},
                    "max_upgrades": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_start_campaign,
            mutating=True,
            worker_allowed=False,
            source="rsi",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_manage_backlog",
            description="Legacy alias for rsi_backlog(...).",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "add", "prioritize", "dismiss"]},
                    "status": {"type": ["string", "null"], "enum": ["open", "in_progress", "resolved", "dismissed", "all", None]},
                    "item_id": {"type": ["integer", "null"]},
                    "title": {"type": ["string", "null"]},
                    "problem_statement": {"type": ["string", "null"]},
                    "priority": {"type": ["integer", "null"]},
                    "suggested_files": {"type": ["array", "null"], "items": {"type": "string"}},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_manage_backlog,
            mutating=False,
            worker_allowed=False,
            source="rsi",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_merge_run",
            description="Legacy alias for rsi_decide(action='merge', run_id=...).",
            parameters={
                "type": "object",
                "properties": {"run_id": {"type": "integer"}},
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_merge_run,
            mutating=True,
            worker_allowed=False,
            source="rsi",
            precondition_checker=_check_rsi_merge_preconditions,
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_reject_run",
            description="Legacy alias for rsi_decide(action='reject', run_id=...).",
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {"type": "integer"},
                    "reason": {"type": ["string", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_reject_run,
            mutating=True,
            worker_allowed=False,
            source="rsi",
            hidden_from_llm=True,
        )
    )
