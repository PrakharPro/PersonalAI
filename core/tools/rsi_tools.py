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


def _get_rsi_runtime_info(ctx: ToolContext) -> tuple[datetime, int | None, str | None]:
    orch = getattr(ctx, "rsi_orchestrator", None)
    now_fn = getattr(orch, "_now_utc", None) if orch is not None else None
    if callable(now_fn):
        raw_now = now_fn()
        now_utc = raw_now.astimezone(timezone.utc) if raw_now.tzinfo else raw_now.replace(tzinfo=timezone.utc)
    else:
        now_utc = datetime.now(timezone.utc)
    is_busy = bool(orch.is_busy()) if orch is not None and callable(getattr(orch, "is_busy", None)) else False
    active_run_id = getattr(orch, "_active_run_id", None) if is_busy else None
    active_stage = getattr(orch, "_active_stage", None) if is_busy else None
    return now_utc, active_run_id, active_stage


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

    now_utc, active_run_id, active_stage = _get_rsi_runtime_info(ctx)
    orch = getattr(ctx, "rsi_orchestrator", None)
    active_ids = set(orch.active_run_ids()) if (orch is not None and callable(getattr(orch, "active_run_ids", None))) else (
        {active_run_id} if active_run_id is not None else set()
    )
    runs = await asyncio.to_thread(ctx.memory.list_rsi_runs, status=status, limit=limit)
    compact = []
    for r in runs:
        rid = int(r["id"])
        is_act = rid in active_ids
        act_info = orch.get_active_run_info(rid) if (is_act and orch is not None and hasattr(orch, "get_active_run_info")) else None
        compact.append(
            {
                "id": rid,
                "slug": r["slug"],
                "title": r["title"],
                "trigger_source": r["trigger_source"],
                "status": r["status"],
                "is_active": is_act,
                "active_stage": (act_info or {}).get("stage") or (active_stage if is_act else None),
                "campaign_id": r.get("campaign_id"),
                "builder_backend": r.get("builder_backend", "agy"),
                "branch_name": r.get("branch_name"),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "age_seconds": _elapsed_seconds(r.get("created_at"), now_utc),
                "seconds_since_update": _elapsed_seconds(r.get("updated_at"), now_utc),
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

    now_utc, active_run_id, active_stage = _get_rsi_runtime_info(ctx)
    run_id = int(run["id"])
    is_active = bool(active_run_id is not None and run_id == active_run_id)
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
            "active_stage": active_stage if is_active else None,
            "branch_name": run.get("branch_name"),
            "base_sha": run.get("base_sha"),
            "worktree_workspace": worktree_workspace,
            "diff_reviewed": diff_reviewed,
            "agy_conversation_id": run.get("agy_conversation_id"),
            "created_at": run.get("created_at"),
            "updated_at": run.get("updated_at"),
            "age_seconds": _elapsed_seconds(run.get("created_at"), now_utc),
            "seconds_since_update": _elapsed_seconds(run.get("updated_at"), now_utc),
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
            record_review=True,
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
    if ctx.trigger_source != "user_chat":
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "rsi_start_upgrade is only permitted from trusted user chat."}),
            summary="rsi_start_upgrade denied (untrusted source)",
            denied=True,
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
    if ctx.trigger_source != "user_chat":
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "rsi_start_campaign is only permitted from trusted user chat."}),
            summary="rsi_start_campaign denied (untrusted source)",
            denied=True,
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
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "RSI backlog store unavailable."}), summary="backlog unavailable")
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        status = str(args.get("status") or "").strip().lower() or None
        items = await asyncio.to_thread(ctx.memory.list_rsi_backlog, status=status, limit=40)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(items), "items": items}, ensure_ascii=True), summary=f"listed {len(items)} backlog item(s)")
    if action == "add":
        title = sanitize_rsi_text(args.get("title") or "", max_len=180, single_line=True)
        if not title:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "title is required for action='add'."}), summary="missing title")
        prob = sanitize_rsi_text(args.get("problem_statement") or title, max_len=2000)
        prio = max(1, min(10, int(args.get("priority") or 6)))
        files = [str(f).strip() for f in (args.get("suggested_files") or []) if str(f).strip()] if isinstance(args.get("suggested_files"), list) else []
        item = await asyncio.to_thread(
            ctx.memory.upsert_rsi_backlog_item,
            fingerprint="",
            title=title,
            problem_statement=prob,
            source="user_note",
            priority=prio,
            suggested_files=files,
        )
        return ToolResult(ok=True, output=json.dumps({"ok": True, "item": item}, ensure_ascii=True), summary=f"added backlog #{item['id']}")
    if action in ("prioritize", "dismiss"):
        item_id = _parse_run_id(args.get("item_id"))
        if item_id is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Valid positive integer item_id is required."}), summary="invalid item_id")
        if action == "dismiss":
            upd = await asyncio.to_thread(ctx.memory.update_rsi_backlog_item, item_id, status="dismissed")
        else:
            prio = max(1, min(10, int(args.get("priority") or 8)))
            upd = await asyncio.to_thread(ctx.memory.update_rsi_backlog_item, item_id, priority=prio, status="open")
        if upd is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Backlog item #{item_id} not found."}), summary="not found")
        return ToolResult(ok=True, output=json.dumps({"ok": True, "item": upd}, ensure_ascii=True), summary=f"{action}d backlog #{item_id}")
    return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown backlog action: {action!r}"}), summary="invalid action")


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
    """Register Safe Autonomous Self-Improvement (RSI) tools on `registry`."""
    registry.register(
        ToolSpec(
            name="rsi_list_runs",
            description="List recent autonomous self-improvement (RSI) proposals, builds, and verification scorecards.",
            parameters={
                "type": "object",
                "properties": {
                    "status": {
                        "type": ["string", "null"],
                        "enum": [*VALID_RSI_STATUSES, "all", None],
                        "description": "Optional RSI status filter or null for all.",
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": "Max rows (1..50).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_rsi_list_runs,
            mutating=False,
            worker_allowed=True,
            source="rsi",
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_inspect_run",
            description="Inspect an RSI upgrade run's proposal, DeepSeek-agy plan summary, diff stat, and verification details.",
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "integer",
                        "description": "Numeric RSI run ID.",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_rsi_inspect_run,
            mutating=False,
            worker_allowed=True,
            source="rsi",
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_read_diff",
            description=(
                "Read the full unified git diff, diff stat, changed files, and worktree workspace alias "
                "(rsi_run_<id>) for an RSI upgrade run. Records a diff-review audit entry when reading the full diff."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "integer",
                        "description": "Numeric RSI run ID.",
                    },
                    "path": {
                        "type": ["string", "null"],
                        "description": "Optional relative file path filter inside the RSI branch.",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_rsi_read_diff,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="rsi",
            max_output_chars=128_000,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_start_upgrade",
            description=(
                "Queue an asynchronous RSI upgrade run anchored to main inside an isolated verification worktree "
                "(supports up to max_concurrent_runs in parallel with serialized local Merge Queue landing onto main). "
                "Pre-flight: call skill_read('rsi-playbook') if rules are uncertain. NEVER target immutable Root-of-Trust files "
                "(launcher.py, core/tools/catastrophic_fuse.py) or .env/secret files."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {
                        "type": ["string", "null"],
                        "description": (
                            "Optional user-requested upgrade goal scoped to 1-5 editable files plus unit tests "
                            "(must not target launcher.py, core/tools/catastrophic_fuse.py, or .env/secrets), or null to run self-diagnosis."
                        ),
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_start_upgrade,
            mutating=True,
            worker_allowed=False,
            source="rsi",
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_start_campaign",
            description=(
                "Launch a parallel multi-upgrade RSI campaign (e.g. 'find 5 bugs within yourself and fix them in parallel'). "
                "Scouts the codebase for 1..8 distinct issues, builds them concurrently in isolated git worktrees (agy with native fallback), "
                "verifies each, merges them serially onto local main with AI conflict repair, and performs one batched zero-blink hot-swap."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {
                        "type": ["string", "null"],
                        "description": "High-level discovery/upgrade directive (e.g. 'Find 5 bugs in yourself and fix them'), or null for autonomous audit.",
                    },
                    "max_upgrades": {
                        "type": ["integer", "null"],
                        "description": "Maximum number of parallel upgrades to scout and run concurrently (1..8, default 5).",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_start_campaign,
            mutating=True,
            worker_allowed=False,
            source="rsi",
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_manage_backlog",
            description="List, add, prioritize, or dismiss items in Kiri's persistent autonomous RSI self-improvement backlog.",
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
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_merge_run",
            description=(
                "Merge a verified ready_to_merge RSI worktree branch into main and trigger a zero-blink "
                "backend hot-swap restart. Strictly requires explicit user approval."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "integer",
                        "description": "Numeric RSI run ID in ready_to_merge status.",
                    },
                },
            },
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=_handle_rsi_merge_run,
            mutating=True,
            worker_allowed=False,
            source="rsi",
            precondition_checker=_check_rsi_merge_preconditions,
        )
    )
    registry.register(
        ToolSpec(
            name="rsi_reject_run",
            description="Reject an RSI upgrade candidate and cleanly remove its isolated worktree and temporary branch.",
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "integer",
                        "description": "Numeric RSI run ID to discard.",
                    },
                    "reason": {
                        "type": ["string", "null"],
                        "description": "Optional short rejection reason.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_rsi_reject_run,
            mutating=True,
            worker_allowed=False,
            source="rsi",
        )
    )
