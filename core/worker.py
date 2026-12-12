from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any

from core.brain import BrainContext
from core.bus import Event, EventBus, Priority
from core.gate import ReactionIntent
from core.memory import MemoryStore, VALID_JOB_PRIORITIES, VALID_JOB_STATUSES, VALID_JOB_TYPES
from core.offpeak import is_deepseek_offpeak, next_offpeak_utc
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_text(text: Any, *, max_len: int = 200) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(text or "")).split())
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def _parse_iso_utc(raw: str) -> datetime | None:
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


@dataclass(slots=True)
class WorkerConfig:
    """Configuration for BackgroundWorker loaded from [worker] in plugins.toml."""

    enabled: bool = True
    max_worker_jobs_per_day: int = 10
    max_retries: int = 2
    max_tool_steps: int = 4
    max_tool_calls_per_job: int = 8
    outage_backoff_s: float = 300.0
    offpeak_holidays: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any] | None) -> WorkerConfig:
        raw = dict(cfg or {})
        raw_holidays = raw.get("offpeak_holidays", ())
        holidays = (
            tuple(str(h).strip() for h in raw_holidays if str(h).strip())
            if isinstance(raw_holidays, (list, tuple))
            else ()
        )
        return cls(
            enabled=bool(raw.get("enabled", True)),
            max_worker_jobs_per_day=max(0, int(raw.get("max_worker_jobs_per_day", 10))),
            max_retries=max(0, int(raw.get("max_retries", 2))),
            max_tool_steps=max(1, int(raw.get("max_tool_steps", 4))),
            max_tool_calls_per_job=max(1, int(raw.get("max_tool_calls_per_job", 8))),
            outage_backoff_s=max(5.0, float(raw.get("outage_backoff_s", 300.0))),
            offpeak_holidays=holidays,
        )


def _build_job_prompt(job: Mapping[str, Any]) -> str:
    jtype = str(job.get("job_type", ""))
    payload = job.get("payload") if isinstance(job.get("payload"), Mapping) else {}
    payload_str = json.dumps(dict(payload), ensure_ascii=True, sort_keys=True)
    if jtype == "repo_diff_audit":
        return (
            f"Background job #{job.get('id')} (repo_diff_audit).\n"
            f"Payload: {payload_str}\n"
            "Use your read-only dev_git_status_diff / dev_git_log / dev_read_file_slice tools to audit recent changes "
            "for bugs, risks, or missing tests. Return JSON with a concise 1-line summary in \"bubble\" (<= 160 chars) "
            "or a full markdown audit in \"bubble\"."
        )
    if jtype == "study_notes_quiz":
        return (
            f"Background job #{job.get('id')} (study_notes_quiz).\n"
            f"Payload: {payload_str}\n"
            "Use read-only memory_list / activity_log_read tools to gather recent study topics and produce a short "
            "3-question practice quiz with answers in \"bubble\"."
        )
    if jtype == "episodic_digest":
        return (
            f"Background job #{job.get('id')} (episodic_digest).\n"
            f"Payload: {payload_str}\n"
            "Use read-only activity_log_read / memory_list tools to summarize recent accomplishments and open threads "
            "concisely in \"bubble\"."
        )
    return (
        f"Background job #{job.get('id')} (custom_research_brief).\n"
        f"Payload: {payload_str}\n"
        "Use read-only inspection tools if needed and produce a concise, structured brief in \"bubble\"."
    )


class BackgroundWorker:
    """Zero-polling async worker executing read-only DeepSeek jobs off-peak or on demand."""

    def __init__(
        self,
        *,
        memory: MemoryStore,
        brain: Any,
        registry: ToolRegistry,
        bus: EventBus | None = None,
        state: Any = None,
        workspace_manager: Any = None,
        config: WorkerConfig | Mapping[str, Any] | None = None,
        rsi_orchestrator: Any = None,
        now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.memory = memory
        self.brain = brain
        self.registry = registry
        self.bus = bus
        self.state = state
        self.workspace_manager = workspace_manager
        self.config = config if isinstance(config, WorkerConfig) else WorkerConfig.from_mapping(config)
        self.rsi_orchestrator = rsi_orchestrator
        self._now_utc_provider = now_utc_provider
        self._wake_event = asyncio.Event()
        self._stop_requested = False
        self._task: asyncio.Task[None] | None = None
        self._rsi_backoff_until_utc: datetime | None = None
        self.stats: dict[str, int] = {
            "jobs_completed": 0,
            "jobs_failed": 0,
            "jobs_requeued_outage": 0,
            "recovered_on_boot": 0,
            "sleep_cycles": 0,
        }

    def wake(self) -> None:
        """Wake the zero-polling worker loop immediately (e.g. enqueue, promote, privacy off)."""
        self._wake_event.set()

    def _is_privacy_active(self) -> bool:
        if self.brain is not None and bool(getattr(self.brain, "privacy_mode", False)):
            return True
        if self.state is not None and bool(getattr(self.state, "privacy_mode", False)):
            return True
        return False

    async def start(self) -> None:
        if not self.config.enabled:
            logger.info("BackgroundWorker is disabled in plugins.toml")
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_requested = False
        self._wake_event.clear()
        requeued, _failed = await asyncio.to_thread(
            self.memory.recover_running_jobs,
            max_retries=self.config.max_retries,
            now=self._now_utc_provider(),
        )
        self.stats["recovered_on_boot"] += requeued
        self._task = asyncio.create_task(self._run_loop(), name="desktop_friend:background_worker")

    async def stop(self) -> None:
        self._stop_requested = True
        self._wake_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=3.0)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def process_one_due_job(self) -> str:
        """Attempt to claim and run at most one due job. Returns status tag."""
        if not self.config.enabled:
            return "disabled"
        if self._is_privacy_active():
            return "privacy_paused"
        if self.brain is None:
            return "no_brain"

        now_utc = self._now_utc_provider()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)

        if self.config.max_worker_jobs_per_day <= 0:
            return "daily_cap"
        used_today = await asyncio.to_thread(self.memory.count_jobs_run_today, now_utc=now_utc)
        if used_today >= self.config.max_worker_jobs_per_day:
            return "daily_cap"

        offpeak = is_deepseek_offpeak(now_utc, holidays=self.config.offpeak_holidays)
        job = await asyncio.to_thread(
            self.memory.claim_next_due_job,
            now_utc=now_utc,
            is_offpeak=offpeak,
        )
        if job is None:
            if await self._maybe_run_autonomous_rsi(now_utc=now_utc):
                return "processed_rsi"
            return "idle"

        await self._execute_claimed_job(job, now_utc=now_utc)
        return "processed"

    async def _maybe_run_autonomous_rsi(self, *, now_utc: datetime) -> bool:
        orch = self.rsi_orchestrator
        if orch is None:
            return False
        rsi_cfg = getattr(orch, "config", None)
        if rsi_cfg is None or not bool(getattr(rsi_cfg, "enabled", False)):
            return False
        if not bool(getattr(rsi_cfg, "auto_diagnose_offpeak", False)):
            return False
        if self._rsi_backoff_until_utc is not None and now_utc < self._rsi_backoff_until_utc:
            return False
        if orch.is_busy():
            return False
        allowed, _reason = await orch.check_budget_and_cooldown(
            trigger_source="self_diagnosis",
            now_utc=now_utc,
        )
        if not allowed:
            return False
        res = await orch.run_upgrade(trigger_source="self_diagnosis")
        if isinstance(res, Mapping):
            if res.get("no_upgrade_needed"):
                cooldown_m = max(0, int(getattr(rsi_cfg, "cooldown_minutes", 180)))
                backoff_s = max(float(self.config.outage_backoff_s), float(cooldown_m * 60) if cooldown_m > 0 else 1800.0)
                self._rsi_backoff_until_utc = now_utc + timedelta(seconds=backoff_s)
            elif not res.get("ok"):
                backoff_s = max(60.0, float(self.config.outage_backoff_s))
                self._rsi_backoff_until_utc = now_utc + timedelta(seconds=backoff_s)
            else:
                self._rsi_backoff_until_utc = None
        return True

    async def _execute_claimed_job(self, job: Mapping[str, Any], *, now_utc: datetime) -> None:
        jid = int(job["id"])
        jtype = str(job["job_type"])
        prompt = _build_job_prompt(job)

        snark_locked = bool(getattr(self.state, "snark_locked", False)) if self.state is not None else False
        frustration = bool(getattr(self.state, "frustration_active", False)) if self.state is not None else False
        ctx = BrainContext(
            local_time_str=now_utc.strftime("%Y-%m-%d %H:%M UTC"),
            snark_locked=snark_locked,
            frustration_active=frustration,
            privacy_mode=False,
            actions_allowed=False,
            lookup_allowed=False,
            screen_peek_allowed=False,
            surface="chat_window",
        )
        tool_ctx = ToolContext(
            bus=self.bus,
            state=self.state,
            memory=self.memory,
            brain=self.brain,
            workspace_manager=self.workspace_manager,
            worker=self,
            registry=self.registry,
            trigger_source="worker",
            allow_screen_peek=False,
        )

        try:
            resp = await self.brain.respond_with_tools(
                prompt,
                context=ctx,
                registry=self.registry,
                tool_ctx=tool_ctx,
                mode="tutor",
                allow_tools=True,
                is_user_reply=False,
                is_worker=True,
                scope="worker",
                max_steps=self.config.max_tool_steps,
                max_calls=self.config.max_tool_calls_per_job,
            )
        except Exception as exc:
            logger.warning("Background job #%d (%s) hit exception: %s", jid, jtype, exc)
            await asyncio.to_thread(
                self.memory.requeue_job,
                jid,
                run_after=now_utc + timedelta(seconds=self.config.outage_backoff_s),
                error=f"Deferred due to error: {type(exc).__name__}",
                increment_retry=False,
                now=now_utc,
            )
            self.stats["jobs_requeued_outage"] += 1
            return

        if resp.provider != "deepseek":
            # DeepSeek unreachable / privacy paused -> keep safely queued (NEVER Ollama!)
            await asyncio.to_thread(
                self.memory.requeue_job,
                jid,
                run_after=now_utc + timedelta(seconds=self.config.outage_backoff_s),
                error=resp.bubble or "DeepSeek unreachable; job deferred",
                increment_retry=False,
                now=now_utc,
            )
            self.stats["jobs_requeued_outage"] += 1
            return

        result_md = str(resp.bubble or "").strip()
        if not result_md:
            await asyncio.to_thread(
                self.memory.fail_job,
                jid,
                error="Worker returned empty result",
                now=now_utc,
            )
            self.stats["jobs_failed"] += 1
            return

        first_line = next((ln.strip() for ln in result_md.splitlines() if ln.strip()), result_md)
        summary = _clean_text(first_line, max_len=160)
        usage = {
            "prompt_tokens": int(resp.prompt_tokens),
            "completion_tokens": int(resp.completion_tokens),
            "cache_hit_tokens": int(resp.cache_hit_tokens),
            "tool_calls": int(resp.tool_calls_executed),
        }
        await asyncio.to_thread(
            self.memory.complete_job,
            jid,
            result_summary=summary,
            result_markdown=result_md,
            token_usage=usage,
            now=now_utc,
        )
        self.stats["jobs_completed"] += 1

        if hasattr(self.memory, "log_activity"):
            await asyncio.to_thread(
                self.memory.log_activity,
                "background_job_completed",
                _clean_text(f"Completed job #{jid} ({jtype}): {summary}", max_len=240),
                trigger_source="worker",
                now=now_utc,
            )

        if self.bus is not None:
            intent = ReactionIntent(
                rule_id="background_worker",
                category="background_job_completed",
                pose="grounded" if (snark_locked or frustration) else "chill",
                mood="grounded" if (snark_locked or frustration) else "chill",
                text=f"Finished {jtype} (#{jid}): {_clean_text(summary, max_len=110)}",
                priority=Priority.LOW,
                user_triggered=False,
                require_breakpoint=True,
                preserve_text_when_grounded=True,
            )
            self.bus.emit_nowait(
                Event(
                    topic="reaction.intent",
                    payload=intent.to_payload(),
                    source="background_worker",
                    priority=Priority.LOW,
                )
            )
            await asyncio.to_thread(self.memory.mark_job_notified, jid)

    async def _compute_sleep_seconds(self) -> float | None:
        """Return exact seconds until next wake, or None when idle with empty queue."""
        now_utc = self._now_utc_provider()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)

        if self._is_privacy_active():
            return None

        used_today = await asyncio.to_thread(self.memory.count_jobs_run_today, now_utc=now_utc)
        if used_today >= self.config.max_worker_jobs_per_day:
            next_midnight = datetime.combine(
                now_utc.date() + timedelta(days=1),
                datetime.min.time(),
                tzinfo=timezone.utc,
            )
            return max(1.0, (next_midnight - now_utc).total_seconds())

        now_iso, offpeak_iso = await asyncio.to_thread(self.memory.next_queued_job_time)
        candidates: list[datetime] = []
        if now_iso:
            dt_now = _parse_iso_utc(now_iso)
            if dt_now is not None:
                candidates.append(dt_now)
        if offpeak_iso:
            dt_off = _parse_iso_utc(offpeak_iso)
            if dt_off is not None:
                offpeak_gate = next_offpeak_utc(max(now_utc, dt_off), holidays=self.config.offpeak_holidays)
                candidates.append(offpeak_gate)

        orch = self.rsi_orchestrator
        rsi_cfg = getattr(orch, "config", None) if orch is not None else None
        if (
            orch is not None
            and rsi_cfg is not None
            and bool(getattr(rsi_cfg, "enabled", False))
            and bool(getattr(rsi_cfg, "auto_diagnose_offpeak", False))
            and hasattr(self.memory, "count_rsi_runs_today")
        ):
            used_auto = await asyncio.to_thread(
                self.memory.count_rsi_runs_today,
                trigger_source="self_diagnosis",
                now_utc=now_utc,
            )
            used_total = await asyncio.to_thread(self.memory.count_rsi_runs_today, now_utc=now_utc)
            if (
                used_auto < int(getattr(rsi_cfg, "max_auto_rsi_runs_per_day", 1))
                and used_total < int(getattr(rsi_cfg, "max_rsi_runs_per_day", 2))
            ):
                next_rsi_dt = next_offpeak_utc(now_utc, holidays=getattr(rsi_cfg, "offpeak_holidays", ()))
                cooldown_m = max(0, int(getattr(rsi_cfg, "cooldown_minutes", 180)))
                if cooldown_m > 0 and hasattr(self.memory, "latest_rsi_run_time"):
                    latest_iso = await asyncio.to_thread(self.memory.latest_rsi_run_time)
                    latest_dt = _parse_iso_utc(latest_iso or "")
                    if latest_dt is not None:
                        cd_until = latest_dt + timedelta(minutes=cooldown_m)
                        if cd_until > next_rsi_dt:
                            next_rsi_dt = next_offpeak_utc(cd_until, holidays=getattr(rsi_cfg, "offpeak_holidays", ()))
                if self._rsi_backoff_until_utc is not None and self._rsi_backoff_until_utc > next_rsi_dt:
                    next_rsi_dt = next_offpeak_utc(
                        self._rsi_backoff_until_utc,
                        holidays=getattr(rsi_cfg, "offpeak_holidays", ()),
                    )
                candidates.append(next_rsi_dt)

        if not candidates:
            return None
        earliest = min(candidates)
        return max(0.05, (earliest - now_utc).total_seconds())

    async def _run_loop(self) -> None:
        while not self._stop_requested:
            try:
                outcome = await self.process_one_due_job()
                if outcome == "processed" and not self._stop_requested:
                    continue
                sleep_s = await self._compute_sleep_seconds()
                self._wake_event.clear()
                if self._stop_requested:
                    break
                # Re-check once after clearing event in case wake() fired concurrently.
                if sleep_s is None:
                    self.stats["sleep_cycles"] += 1
                    await self._wake_event.wait()
                else:
                    self.stats["sleep_cycles"] += 1
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_s)
                    except TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error in BackgroundWorker loop")
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=5.0)
                except TimeoutError:
                    pass


# ---------------------------------------------------------------------------
# Trusted Interactive Worker Tools (Chat Scope Only for Mutating Queue Ops)
# ---------------------------------------------------------------------------


async def _handle_queue_job(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "enqueue_job"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Job queue unavailable."}), summary="queue unavailable")
    jtype = str(args.get("job_type") or "").strip().lower()
    if jtype not in VALID_JOB_TYPES:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Invalid job_type: {jtype!r}"}), summary="invalid job_type")
    prio = str(args.get("priority") or "offpeak").strip().lower()
    if prio not in VALID_JOB_PRIORITIES:
        prio = "offpeak"

    raw_prompt = args.get("prompt_or_payload")
    payload: dict[str, Any]
    if isinstance(raw_prompt, Mapping):
        payload = dict(raw_prompt)
    elif isinstance(raw_prompt, str) and raw_prompt.strip():
        try:
            loaded = json.loads(raw_prompt)
            payload = dict(loaded) if isinstance(loaded, Mapping) else {"prompt": raw_prompt.strip()}
        except json.JSONDecodeError:
            payload = {"prompt": raw_prompt.strip()}
    else:
        payload = {}

    job = await asyncio.to_thread(
        ctx.memory.enqueue_job,
        jtype,
        payload=payload,
        priority=prio,
    )
    if ctx.worker is not None and hasattr(ctx.worker, "wake"):
        ctx.worker.wake()
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "job": job}, ensure_ascii=True),
        summary=f"queued job #{job['id']} ({jtype}, {prio})",
    )


async def _handle_list_jobs(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "list_jobs"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Job queue unavailable."}), summary="queue unavailable")
    raw_status = args.get("status")
    status = str(raw_status).strip().lower() if isinstance(raw_status, str) and raw_status.strip() else None
    if status == "all":
        status = None
    if status is not None and status not in VALID_JOB_STATUSES:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Invalid status filter: {status!r}"}), summary="invalid status")
    raw_lim = args.get("limit")
    try:
        limit = max(1, min(50, int(raw_lim))) if raw_lim is not None and not isinstance(raw_lim, bool) else 20
    except (TypeError, ValueError):
        limit = 20

    jobs = await asyncio.to_thread(ctx.memory.list_jobs, status=status, limit=limit)
    compact = [
        {
            "id": j["id"],
            "job_type": j["job_type"],
            "priority": j["priority"],
            "status": j["status"],
            "run_after": j["run_after"],
            "result_summary": j["result_summary"],
            "error": j["error"],
        }
        for j in jobs
    ]
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "count": len(compact), "jobs": compact}, ensure_ascii=True),
        summary=f"listed {len(compact)} jobs",
    )


async def _handle_read_job_result(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "get_job"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Job queue unavailable."}), summary="queue unavailable")
    raw_id = args.get("job_id")
    if isinstance(raw_id, bool) or raw_id is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid job_id."}), summary="invalid job_id")
    try:
        jid = int(raw_id)
    except (TypeError, ValueError):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid job_id."}), summary="invalid job_id")

    job = await asyncio.to_thread(ctx.memory.get_job, jid)
    if job is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Job #{jid} not found."}), summary=f"job #{jid} missing")
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "job": job}, ensure_ascii=True),
        summary=f"read job #{jid} ({job['status']})",
    )


async def _handle_cancel_job(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "cancel_job"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Job queue unavailable."}), summary="queue unavailable")
    raw_id = args.get("job_id")
    if isinstance(raw_id, bool) or raw_id is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid job_id."}), summary="invalid job_id")
    try:
        jid = int(raw_id)
    except (TypeError, ValueError):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid job_id."}), summary="invalid job_id")

    cancelled = await asyncio.to_thread(ctx.memory.cancel_job, jid)
    if not cancelled:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Job #{jid} is not queued/running."}), summary=f"cancel #{jid} noop")
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "cancelled_job_id": jid}, ensure_ascii=True),
        summary=f"cancelled job #{jid}",
    )


def register_worker_tools(registry: ToolRegistry) -> None:
    """Register background job management tools on `registry`."""
    registry.register(
        ToolSpec(
            name="queue_job",
            description="Queue an asynchronous background worker job (off-peak by default, or 'now').",
            parameters={
                "type": "object",
                "properties": {
                    "job_type": {"type": "string", "enum": list(VALID_JOB_TYPES)},
                    "prompt_or_payload": {"type": ["string", "null"], "description": "Optional task description or JSON payload."},
                    "priority": {"type": ["string", "null"], "enum": ["now", "offpeak", None]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_queue_job,
            mutating=True,
            worker_allowed=False,
            source="worker",
        )
    )
    registry.register(
        ToolSpec(
            name="list_jobs",
            description="List queued, running, completed, failed, or cancelled background jobs.",
            parameters={
                "type": "object",
                "properties": {
                    "status": {"type": ["string", "null"], "enum": [*VALID_JOB_STATUSES, "all", None]},
                    "limit": {"type": ["integer", "null"], "description": "Max jobs (1..50)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_list_jobs,
            mutating=False,
            worker_allowed=True,
            source="worker",
        )
    )
    registry.register(
        ToolSpec(
            name="read_job_result",
            description="Read full summary and markdown output for a background job by ID.",
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {"type": "integer"},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_read_job_result,
            mutating=False,
            worker_allowed=True,
            source="worker",
        )
    )
    registry.register(
        ToolSpec(
            name="cancel_job",
            description="Cancel a queued or running background job by ID.",
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {"type": "integer"},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_cancel_job,
            mutating=True,
            worker_allowed=False,
            source="worker",
        )
    )
