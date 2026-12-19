from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
import inspect
import json
import logging
import re
import time
from typing import Any

import httpx

from core.brain import BrainContext, _parse_json_object, _salvage_truncated_brain_json
from core.bus import Event, EventBus, Priority
from core.gate import ReactionIntent
from core.grounding import (
    EMPTY_COMPLETION,
    PROVIDER_UNREACHABLE,
    classify_model_result,
    format_empty_completion_diagnostic,
)
from core.memory import MemoryStore, VALID_JOB_PRIORITIES, VALID_JOB_STATUSES, VALID_JOB_TYPES
from core.offpeak import is_deepseek_offpeak, next_offpeak_utc
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_TRANSIENT_OUTAGE_ERROR_KINDS: frozenset[str] = frozenset(
    {"privacy_paused", "network_error", "timeout", "rate_limited", "server_error"}
)
_CONFIG_AUTH_ERROR_KINDS: frozenset[str] = frozenset(
    {"missing_api_key", "auth_error", "billing_error"}
)
_NON_RETRYABLE_ERROR_KINDS: frozenset[str] = frozenset({"bad_request"})
_ALLOWED_CLOUD_PROVIDERS: frozenset[str] = frozenset({"gemini", "deepseek"})


def _clean_text(text: Any, *, max_len: int = 200) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(text or "")).split())
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def _extract_response_telemetry(resp: Any) -> dict[str, Any]:
    """Extract provider/model/finish_reason/usage/transport telemetry from a BrainResponse-like object."""
    provider = str(getattr(resp, "provider", "") or "").strip().lower()
    raw_provider = str(getattr(resp, "raw_provider", "") or provider or "unknown").strip().lower()
    raw_model = str(getattr(resp, "raw_model", "") or getattr(resp, "model", "") or "unknown").strip()
    finish_reason = str(getattr(resp, "finish_reason", "") or "unknown").strip()
    error = str(getattr(resp, "error", "") or "").strip()
    error_kind = str(getattr(resp, "error_kind", "") or "").strip().lower()

    raw_usage = getattr(resp, "usage", None)
    if isinstance(raw_usage, Mapping):
        p_tok = int(raw_usage.get("prompt_tokens", getattr(resp, "prompt_tokens", 0)) or 0)
        c_tok = int(raw_usage.get("completion_tokens", getattr(resp, "completion_tokens", 0)) or 0)
        h_tok = int(raw_usage.get("cache_hit_tokens", getattr(resp, "cache_hit_tokens", 0)) or 0)
    else:
        p_tok = int(getattr(resp, "prompt_tokens", 0) or 0)
        c_tok = int(getattr(resp, "completion_tokens", 0) or 0)
        h_tok = int(getattr(resp, "cache_hit_tokens", 0) or 0)

    usage = {
        "prompt_tokens": max(0, p_tok),
        "completion_tokens": max(0, c_tok),
        "cache_hit_tokens": max(0, h_tok),
        "tool_calls": int(getattr(resp, "tool_calls_executed", 0) or 0),
    }

    explicit_te = getattr(resp, "transport_error", None)
    has_explicit_te = bool(explicit_te.strip()) if isinstance(explicit_te, str) else bool(explicit_te)
    if has_explicit_te:
        actual_transport_error: Any = explicit_te
    elif error_kind in ("network_error", "timeout", "rate_limited", "server_error"):
        actual_transport_error = error or error_kind
    else:
        actual_transport_error = None

    raw_bubble = getattr(resp, "bubble", None)
    raw_content = getattr(resp, "content", None)
    raw_text_attr = getattr(resp, "raw_text", None)
    if error_kind == "empty_content":
        raw_text_for_classify = ""
    elif raw_bubble is not None and str(raw_bubble) != "":
        raw_text_for_classify = str(raw_bubble)
    elif raw_content is not None:
        raw_text_for_classify = str(raw_content)
    elif error_kind == "parse_error" and raw_text_attr is not None and str(raw_text_attr).strip():
        raw_text_for_classify = str(raw_text_attr)
    else:
        raw_text_for_classify = str(raw_bubble or "")

    return {
        "provider": provider,
        "raw_provider": raw_provider,
        "raw_model": raw_model,
        "finish_reason": finish_reason,
        "error": error,
        "error_kind": error_kind,
        "prompt_tokens": usage["prompt_tokens"],
        "completion_tokens": usage["completion_tokens"],
        "cache_hit_tokens": usage["cache_hit_tokens"],
        "usage": usage,
        "actual_transport_error": actual_transport_error,
        "raw_text_for_classify": raw_text_for_classify,
        "bubble": str(raw_bubble or "").strip(),
    }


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


_UNLIMITED_WORKER_CAP_STRINGS: frozenset[str] = frozenset(
    {"unlimited", "inf", "infinity", "none", "no_limit", "nolimit", "off", "disabled"}
)


def _parse_worker_cap_int(raw_val: Any, default: int, *, min_positive: int = 0) -> int:
    """Parse a worker limit; negative or unlimited string returns -1 (unlimited)."""
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().lower()
        if not cleaned:
            return default
        if cleaned in _UNLIMITED_WORKER_CAP_STRINGS:
            return -1
        raw_val = cleaned
    try:
        val = int(raw_val)
    except (TypeError, ValueError):
        return default
    return -1 if val < 0 else max(min_positive, val)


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
    curiosity_enabled: bool = False
    max_curiosity_wonderings_per_day: int = 1
    max_curiosity_tokens_per_day: int = 4000

    @classmethod
    def from_mapping(
        cls,
        cfg: Mapping[str, Any] | None,
        *,
        rsi_cfg: Mapping[str, Any] | None = None,
    ) -> WorkerConfig:
        raw = dict(cfg or {})
        r_raw = dict(rsi_cfg or {})
        raw_holidays = raw.get("offpeak_holidays", ())
        holidays = (
            tuple(str(h).strip() for h in raw_holidays if str(h).strip())
            if isinstance(raw_holidays, (list, tuple))
            else ()
        )
        return cls(
            enabled=bool(raw.get("enabled", True)),
            max_worker_jobs_per_day=_parse_worker_cap_int(raw.get("max_worker_jobs_per_day"), 10, min_positive=0),
            max_retries=max(0, int(raw.get("max_retries", 2))),
            max_tool_steps=_parse_worker_cap_int(raw.get("max_tool_steps"), 4, min_positive=1),
            max_tool_calls_per_job=_parse_worker_cap_int(raw.get("max_tool_calls_per_job"), 8, min_positive=1),
            outage_backoff_s=max(5.0, float(raw.get("outage_backoff_s", 300.0))),
            offpeak_holidays=holidays,
            curiosity_enabled=bool(raw.get("curiosity_enabled", False)),
            max_curiosity_wonderings_per_day=_parse_worker_cap_int(
                raw.get("max_curiosity_wonderings_per_day", r_raw.get("max_curiosity_wonderings_per_day")),
                1,
                min_positive=0,
            ),
            max_curiosity_tokens_per_day=_parse_worker_cap_int(
                raw.get("max_curiosity_tokens_per_day", r_raw.get("max_curiosity_tokens_per_day")),
                4000,
                min_positive=0,
            ),
        )


def get_daily_curiosity_usage(memory: Any, *, now_utc: datetime) -> tuple[int, int]:
    """Return (wonderings_count, daily_tokens) for `now_utc`'s UTC date from memory_meta."""
    if memory is None or not hasattr(memory, "get_meta"):
        return 0, 0
    day_str = now_utc.astimezone(timezone.utc).strftime("%Y-%m-%d")
    stored_day = str(memory.get_meta("curiosity_date", "") or "").strip()
    if stored_day != day_str:
        return 0, 0
    try:
        count = max(0, int(memory.get_meta("curiosity_wonderings_count", "0") or 0))
    except (TypeError, ValueError):
        count = 0
    try:
        tokens = max(0, int(memory.get_meta("curiosity_daily_tokens", "0") or 0))
    except (TypeError, ValueError):
        tokens = 0
    return count, tokens


def record_curiosity_attempt(memory: Any, *, now_utc: datetime) -> int:
    if memory is None or not hasattr(memory, "set_meta"):
        return 0
    day_str = now_utc.astimezone(timezone.utc).strftime("%Y-%m-%d")
    count, tokens = get_daily_curiosity_usage(memory, now_utc=now_utc)
    new_count = count + 1
    memory.set_meta("curiosity_date", day_str)
    memory.set_meta("curiosity_wonderings_count", str(new_count))
    memory.set_meta("curiosity_daily_tokens", str(tokens))
    return new_count


def record_curiosity_tokens(memory: Any, *, now_utc: datetime, tokens: int) -> int:
    if memory is None or not hasattr(memory, "set_meta"):
        return 0
    day_str = now_utc.astimezone(timezone.utc).strftime("%Y-%m-%d")
    count, cur_tokens = get_daily_curiosity_usage(memory, now_utc=now_utc)
    new_tokens = cur_tokens + max(0, int(tokens or 0))
    memory.set_meta("curiosity_date", day_str)
    memory.set_meta("curiosity_wonderings_count", str(count))
    memory.set_meta("curiosity_daily_tokens", str(new_tokens))
    return new_tokens


def _build_job_prompt(job: Mapping[str, Any]) -> str:
    jtype = str(job.get("job_type", ""))
    payload = job.get("payload") if isinstance(job.get("payload"), Mapping) else {}
    payload_str = json.dumps(dict(payload), ensure_ascii=True, sort_keys=True)
    if jtype == "repo_diff_audit":
        return (
            f"Background job #{job.get('id')} (repo_diff_audit).\n"
            f"Payload: {payload_str}\n"
            "Use your read-only dev_git_status_diff / dev_git_log / dev_read_file_slice tools to audit recent changes "
            "for bugs, risks, or missing tests. Respond in plain Markdown (start with a concise '# ...' heading or "
            "1-line summary, followed by findings). Do NOT wrap your response in JSON."
        )
    if jtype == "study_notes_quiz":
        return (
            f"Background job #{job.get('id')} (study_notes_quiz).\n"
            f"Payload: {payload_str}\n"
            "Use read-only memory_list / activity_log_read tools to gather recent study topics and produce a short "
            "3-question practice quiz with answers in plain Markdown. Do NOT wrap your response in JSON."
        )
    if jtype == "episodic_digest":
        return (
            f"Background job #{job.get('id')} (episodic_digest).\n"
            f"Payload: {payload_str}\n"
            "Use read-only activity_log_read / memory_list tools to summarize recent accomplishments and open threads "
            "concisely in plain Markdown. Do NOT wrap your response in JSON."
        )
    if jtype == "curiosity_wondering" or (
        jtype == "custom_research_brief" and str(payload.get("kind", "")).strip().lower() == "curiosity_wondering"
    ):
        return (
            f"Background curiosity wondering #{job.get('id', 0)} (curiosity_wondering).\n"
            f"Trusted context: {payload_str}\n"
            "You are in Track A strictly read-only off-peak wondering mode (zero worktrees, zero file writes, "
            "zero memory mutations, actions_allowed=False). Use only READ_ONLY worker-eligible tools "
            "(memory_list, activity_log_read, dev_git_log, dev_search_code) if helpful to notice one recurring "
            "user interest or open thread and formulate one thoughtful, concise observation or morning question "
            "in plain Markdown. End with a line `Interest Score: X/10` (1..10) rating how genuinely worthwhile "
            "this discovery is to bring up later. Do NOT wrap your response in JSON."
        )
    if jtype == "agent_task":
        task_prompt = str(payload.get("prompt") or payload.get("task") or "").strip()
        title = str(payload.get("title") or payload.get("name") or f"Background Task #{job.get('id')}").strip()
        return (
            f"Background agent task #{job.get('id')} ({title}).\n"
            f"Instructions: {task_prompt}\n"
            "You have full laptop tools available (shell, filesystem, OS, browser, web, GUI; catastrophic mass-wipe actions are blocked unattended). "
            "Execute the user's request thoroughly and report the concrete result concisely in Markdown (staying in your active persona voice). "
            "Do NOT wrap your response in JSON."
        )
    return (
        f"Background job #{job.get('id')} (custom_research_brief).\n"
        f"Payload: {payload_str}\n"
        "Use read-only inspection tools if needed and produce a concise, structured brief in plain Markdown. "
        "Do NOT wrap your response in JSON."
    )


_OUTER_MD_FENCE_RE = re.compile(
    r"^```(?:markdown|md)\s*\r?\n([\s\S]*?)\r?\n```\s*$",
    flags=re.IGNORECASE,
)
_CURIOSITY_SCORE_LABELED_RE = re.compile(
    r"(?:interest|novelty|discovery|worth|curiosity|rating|score)[^\r\n0-9]{0,20}\b(10|[1-9])\s*/\s*10\b",
    flags=re.IGNORECASE,
)
_CURIOSITY_SCORE_PLAIN_RE = re.compile(r"\b(10|[1-9])\s*/\s*10\b")


def _parse_curiosity_score(markdown: str) -> int | None:
    """Extract an integer 1..10 curiosity discovery score from Markdown output, or None if absent."""
    text = str(markdown or "")
    if not text:
        return None
    m = _CURIOSITY_SCORE_LABELED_RE.search(text)
    if m is None:
        m = _CURIOSITY_SCORE_PLAIN_RE.search(text)
    if m is None:
        return None
    try:
        val = int(m.group(1))
    except (TypeError, ValueError):
        return None
    return val if 1 <= val <= 10 else None


def _extract_worker_markdown_and_summary(raw_text: Any) -> tuple[str, str]:
    """Extract clean Markdown and <=160-char summary from worker output, salvaging JSON wrappers."""
    raw = str(raw_text or "").strip()
    if not raw:
        return "", ""

    extracted = ""
    parsed_obj = _parse_json_object(raw)
    if isinstance(parsed_obj, Mapping):
        for key in ("bubble", "text", "response", "markdown", "result", "summary"):
            val = parsed_obj.get(key)
            if isinstance(val, str) and val.strip():
                extracted = val.strip()
                break
        if not extracted:
            return "", ""
    else:
        salvaged = _salvage_truncated_brain_json(raw)
        if salvaged:
            extracted = salvaged.strip()
        else:
            md_match = _OUTER_MD_FENCE_RE.match(raw)
            candidate = md_match.group(1).strip() if md_match else raw
            if candidate.lstrip().startswith("{"):
                return "", ""
            extracted = candidate

    if not extracted or extracted in ("{", "}", "{}", "[", "]", "[]"):
        return "", ""

    summary_line = ""
    for raw_ln in extracted.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        bare = ln.lstrip("#").strip()
        if not bare or bare in ("{", "}", "{}", "[", "]", "[]", "```", "```json", "---", "==="):
            continue
        summary_line = ln
        break

    if not summary_line:
        return "", ""

    summary = _clean_text(summary_line, max_len=160)
    if not summary or summary in ("{", "}", "{}"):
        return "", ""
    return extracted, summary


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
        global_config: Mapping[str, Any] | None = None,
        mcp_manager: Any = None,
        rsi_orchestrator: Any = None,
        rsi_deployer: Any = None,
        project_orchestrator: Any = None,
        loaded_plugins: Mapping[str, Any] | None = None,
        load_errors: Sequence[str] | None = None,
        now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        idle_provider: Callable[[], float] | None = None,
        clock: Callable[[], float] = time.monotonic,
        curiosity_min_idle_s: float = 300.0,
        curiosity_boot_grace_s: float = 60.0,
    ) -> None:
        self.memory = memory
        self.brain = brain
        self.registry = registry
        self.bus = bus
        self.state = state
        self.workspace_manager = workspace_manager
        self.global_config: dict[str, Any] = dict(global_config or {})
        rsi_cfg = self.global_config.get("rsi") if isinstance(self.global_config.get("rsi"), Mapping) else None
        self.config = (
            config
            if isinstance(config, WorkerConfig)
            else WorkerConfig.from_mapping(config, rsi_cfg=rsi_cfg)
        )
        self.mcp_manager = mcp_manager
        self.rsi_orchestrator = rsi_orchestrator
        self.rsi_deployer = rsi_deployer
        self.project_orchestrator = project_orchestrator
        self.loaded_plugins: Mapping[str, Any] | None = loaded_plugins
        self.load_errors: tuple[str, ...] = tuple(load_errors or ())
        self._now_utc_provider = now_utc_provider
        self._idle_provider = idle_provider
        self._clock = clock
        self._curiosity_min_idle_s = max(0.0, float(curiosity_min_idle_s))
        self._curiosity_boot_grace_s = max(0.0, float(curiosity_boot_grace_s))
        self._started_at_mono: float | None = None
        self._wake_event = asyncio.Event()
        self._stop_requested = False
        self._task: asyncio.Task[None] | None = None
        self._active_job_id: int | None = None
        self._active_job_task: asyncio.Task[None] | None = None
        self._cancelled_job_ids: set[int] = set()
        self._rsi_backoff_until_utc: datetime | None = None
        self.stats: dict[str, int] = {
            "jobs_completed": 0,
            "jobs_failed": 0,
            "jobs_requeued_outage": 0,
            "jobs_requeued_error": 0,
            "recovered_on_boot": 0,
            "sleep_cycles": 0,
        }

    async def _requeue_or_fail_non_outage(
        self,
        jid: int,
        *,
        retry_count: int,
        error: str,
        now_utc: datetime,
        allow_retry: bool = True,
    ) -> str:
        """Bounded retry for non-outage errors so parse/schema bugs never masquerade as infinite outages."""
        if allow_retry and retry_count < self.config.max_retries:
            await asyncio.to_thread(
                self.memory.requeue_job,
                jid,
                run_after=now_utc + timedelta(seconds=self.config.outage_backoff_s),
                error=error,
                increment_retry=True,
                now=now_utc,
            )
            self.stats["jobs_requeued_error"] += 1
            return "requeued"
        await asyncio.to_thread(
            self.memory.fail_job,
            jid,
            error=error,
            now=now_utc,
        )
        self.stats["jobs_failed"] += 1
        return "failed"

    def wake(self) -> None:
        """Wake the zero-polling worker loop immediately (e.g. enqueue, promote, privacy off)."""
        self._wake_event.set()

    def cancel_active_job(self, job_id: int) -> bool:
        """Cancel an in-flight worker execution task matching `job_id`."""
        jid = int(job_id)
        task = self._active_job_task
        if self._active_job_id == jid and task is not None and not task.done():
            self._cancelled_job_ids.add(jid)
            task.cancel()
            return True
        return False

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
        self._started_at_mono = float(self._clock())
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
        active_job_task = self._active_job_task
        if active_job_task is not None and not active_job_task.done():
            active_job_task.cancel()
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

        if self.config.max_worker_jobs_per_day == 0:
            return "daily_cap"
        if self.config.max_worker_jobs_per_day > 0:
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
            if await self._maybe_run_curiosity_wondering(now_utc=now_utc):
                return "processed_curiosity"
            return "idle"

        jid = int(job["id"])
        exec_task = asyncio.create_task(
            self._execute_claimed_job(job, now_utc=now_utc),
            name=f"desktop_friend:worker_job:{jid}",
        )
        self._active_job_id = jid
        self._active_job_task = exec_task
        try:
            await exec_task
        finally:
            if self._active_job_task is exec_task:
                self._active_job_task = None
            if self._active_job_id == jid:
                self._active_job_id = None
            self._cancelled_job_ids.discard(jid)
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

    def _gather_curiosity_context(self) -> tuple[bool, dict[str, Any]]:
        """Collect strictly trusted local signals (open_loops, diary, title-free app usage)."""
        loops_out: list[dict[str, Any]] = []
        diary_out: list[dict[str, Any]] = []
        usage_out: dict[str, Any] = {}

        if self.memory is not None:
            if hasattr(self.memory, "list_open_loops"):
                try:
                    for lp in self.memory.list_open_loops(statuses=("open", "surfaced"), limit=5):
                        trust = str(lp.get("source_trust", "") or "").strip().lower()
                        if trust not in ("user_explicit", "system_observed", "assistant_inferred"):
                            continue
                        loops_out.append(
                            {
                                "topic": _clean_text(lp.get("topic", ""), max_len=80),
                                "summary": _clean_text(lp.get("context_summary", ""), max_len=140),
                                "source_type": str(lp.get("source_type", "")),
                            }
                        )
                except Exception:
                    logger.debug("Failed reading open_loops for curiosity", exc_info=True)

            if hasattr(self.memory, "list_episodic_diary"):
                try:
                    for entry in self.memory.list_episodic_diary(limit=3):
                        diary_out.append(
                            {
                                "date": str(entry.get("diary_date", "")),
                                "entry": _clean_text(entry.get("entry_text", ""), max_len=200),
                            }
                        )
                except Exception:
                    logger.debug("Failed reading episodic_diary for curiosity", exc_info=True)

            if hasattr(self.memory, "query_app_usage_summary"):
                try:
                    summary = self.memory.query_app_usage_summary(days=3, limit=8)
                    if isinstance(summary, Mapping) and int(summary.get("total_active_seconds", 0) or 0) > 0:
                        usage_out = {
                            "by_bucket": dict(summary.get("by_bucket") or {}),
                            "top_apps": [
                                {
                                    "process_name": str(a.get("process_name", "")),
                                    "bucket": str(a.get("bucket", "")),
                                    "active_seconds": int(a.get("active_seconds", 0) or 0),
                                }
                                for a in (summary.get("top_apps") or [])[:5]
                                if isinstance(a, Mapping)
                            ],
                        }
                except Exception:
                    logger.debug("Failed reading app_usage_daily for curiosity", exc_info=True)

        has_signal = bool(loops_out or diary_out or usage_out)
        return has_signal, {
            "open_loops": loops_out,
            "recent_diary": diary_out,
            "app_usage_buckets": usage_out,
        }

    def _is_affect_curiosity_ready(self) -> bool:
        """Gate autonomous curiosity wondering on affective epistemic readiness (§7.2).

        Requires (u_K >= 0.08 or D >= 0.48) and stamina l_E >= 0.35 and Cortisol C < 0.62.
        """
        if self.state is None:
            return True
        aff_eng = getattr(self.state, "affect_engine", None)
        if aff_eng is None or not hasattr(aff_eng, "urges"):
            return True
        try:
            u_k = float(aff_eng.urges()[4])
            d_val = float(aff_eng.n[1])
            l_e = float(aff_eng.tanks[0])
            c_val = float(aff_eng.n[3])
        except (IndexError, TypeError, ValueError, AttributeError):
            return True
        epistemic_drive = (u_k >= 0.08) or (d_val >= 0.48)
        return bool(epistemic_drive and (l_e >= 0.35) and (c_val < 0.62))

    async def _maybe_run_curiosity_wondering(self, *, now_utc: datetime) -> bool:
        if not self.config.curiosity_enabled:
            return False
        if not is_deepseek_offpeak(now_utc, holidays=self.config.offpeak_holidays):
            return False
        if (
            self._started_at_mono is not None
            and self._curiosity_boot_grace_s > 0.0
            and (float(self._clock()) - self._started_at_mono) < self._curiosity_boot_grace_s
        ):
            return False
        if self._idle_provider is not None and self._curiosity_min_idle_s > 0.0:
            try:
                if float(self._idle_provider()) < self._curiosity_min_idle_s:
                    return False
            except Exception:
                return False
        if not self._is_affect_curiosity_ready():
            return False
        if self.config.max_curiosity_wonderings_per_day == 0 or self.config.max_curiosity_tokens_per_day == 0:
            return False
        if self.config.max_curiosity_wonderings_per_day > 0 or self.config.max_curiosity_tokens_per_day > 0:
            count_today, tokens_today = await asyncio.to_thread(
                get_daily_curiosity_usage,
                self.memory,
                now_utc=now_utc,
            )
            if (
                self.config.max_curiosity_wonderings_per_day > 0
                and count_today >= self.config.max_curiosity_wonderings_per_day
            ):
                return False
            if (
                self.config.max_curiosity_tokens_per_day > 0
                and tokens_today >= self.config.max_curiosity_tokens_per_day
            ):
                return False
        has_signal, _ = await asyncio.to_thread(self._gather_curiosity_context)
        if not has_signal:
            return False
        res = await self.run_curiosity_wondering(now_utc=now_utc)
        return bool(res.get("ok") or res.get("deferred"))

    async def run_curiosity_wondering(
        self,
        *,
        now_utc: datetime | None = None,
        topic_hint: str = "",
    ) -> dict[str, Any]:
        """Track A: Bounded off-peak read-only epistemic curiosity (zero worktrees/Ollama/mutations)."""
        if not self.config.enabled:
            return {"ok": False, "skipped": True, "reason": "worker_disabled"}
        if self._is_privacy_active():
            return {"ok": False, "skipped": True, "reason": "privacy_paused"}
        if self.brain is None:
            return {"ok": False, "skipped": True, "reason": "no_brain"}

        eff_now = now_utc or self._now_utc_provider()
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=timezone.utc)

        if not is_deepseek_offpeak(eff_now, holidays=self.config.offpeak_holidays):
            return {"ok": False, "skipped": True, "reason": "offpeak_only"}

        if self.config.max_worker_jobs_per_day == 0:
            return {"ok": False, "skipped": True, "reason": "daily_worker_cap"}
        if self.config.max_worker_jobs_per_day > 0:
            used_today = await asyncio.to_thread(self.memory.count_jobs_run_today, now_utc=eff_now)
            if used_today >= self.config.max_worker_jobs_per_day:
                return {"ok": False, "skipped": True, "reason": "daily_worker_cap"}

        if self.config.max_curiosity_wonderings_per_day == 0:
            return {"ok": False, "skipped": True, "reason": "daily_curiosity_cap"}
        if self.config.max_curiosity_tokens_per_day == 0:
            return {"ok": False, "skipped": True, "reason": "daily_curiosity_token_cap"}
        if self.config.max_curiosity_wonderings_per_day > 0 or self.config.max_curiosity_tokens_per_day > 0:
            count_today, tokens_today = await asyncio.to_thread(
                get_daily_curiosity_usage,
                self.memory,
                now_utc=eff_now,
            )
            if (
                self.config.max_curiosity_wonderings_per_day > 0
                and count_today >= self.config.max_curiosity_wonderings_per_day
            ):
                return {"ok": False, "skipped": True, "reason": "daily_curiosity_cap"}
            if (
                self.config.max_curiosity_tokens_per_day > 0
                and tokens_today >= self.config.max_curiosity_tokens_per_day
            ):
                return {"ok": False, "skipped": True, "reason": "daily_curiosity_token_cap"}

        _has_sig, trusted_payload = await asyncio.to_thread(self._gather_curiosity_context)
        if topic_hint and str(topic_hint).strip():
            trusted_payload["topic_hint"] = _clean_text(topic_hint, max_len=140)

        await asyncio.to_thread(record_curiosity_attempt, self.memory, now_utc=eff_now)

        synthetic_job = {
            "id": 0,
            "job_type": "curiosity_wondering",
            "payload": trusted_payload,
        }
        prompt = _build_job_prompt(synthetic_job)

        snark_locked = bool(getattr(self.state, "snark_locked", False)) if self.state is not None else False
        frustration = bool(getattr(self.state, "frustration_active", False)) if self.state is not None else False
        is_grounded_fn = getattr(self.state, "is_grounded_locked", None) if self.state is not None else None
        grounded_locked = (
            bool(is_grounded_fn())
            if callable(is_grounded_fn)
            else bool(snark_locked or frustration or getattr(self.state, "auto_grounded", False))
            if self.state is not None
            else False
        )
        ctx = BrainContext(
            local_time_str=eff_now.strftime("%Y-%m-%d %H:%M UTC"),
            snark_locked=snark_locked,
            frustration_active=frustration,
            auto_grounded=grounded_locked,
            privacy_mode=False,
            actions_allowed=False,
            lookup_allowed=False,
            screen_peek_allowed=False,
            surface="chat_window",
        )
        tool_ctx_kwargs: dict[str, Any] = {
            "bus": self.bus,
            "state": self.state,
            "memory": self.memory,
            "brain": self.brain,
            "global_config": dict(self.global_config),
            "workspace_manager": self.workspace_manager,
            "worker": self,
            "mcp_manager": None,
            "registry": self.registry,
            "rsi_orchestrator": None,
            "rsi_deployer": None,
            "trigger_source": "worker",
            "allow_screen_peek": False,
        }
        valid_ctx_fields = {f.name for f in fields(ToolContext)}
        if "project_orchestrator" in valid_ctx_fields:
            tool_ctx_kwargs["project_orchestrator"] = self.project_orchestrator
        if "loaded_plugins" in valid_ctx_fields:
            tool_ctx_kwargs["loaded_plugins"] = self.loaded_plugins
        if "load_errors" in valid_ctx_fields:
            tool_ctx_kwargs["load_errors"] = tuple(self.load_errors or ())
        tool_ctx = ToolContext(**tool_ctx_kwargs)

        curiosity_steps = -1 if int(self.config.max_tool_steps) < 0 else min(int(self.config.max_tool_steps), 3)
        curiosity_calls = -1 if int(self.config.max_tool_calls_per_job) < 0 else min(int(self.config.max_tool_calls_per_job), 6)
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
                max_steps=curiosity_steps,
                max_calls=curiosity_calls,
            )
        except Exception as exc:
            logger.warning("Curiosity wondering hit exception: %s", exc)
            return {
                "ok": False,
                "deferred": True,
                "reason": f"error:{type(exc).__name__}",
                "actions_allowed": False,
                "memory_candidate": None,
                "ollama_calls": 0,
            }

        if resp is None:
            return {
                "ok": False,
                "deferred": False,
                "reason": "no_response",
                "error": "Model call returned no response (None)",
                "actions_allowed": False,
                "memory_candidate": None,
                "ollama_calls": 0,
            }

        tel = _extract_response_telemetry(resp)
        resp_provider = tel["provider"]
        resp_error = tel["error"]
        resp_error_kind = tel["error_kind"]
        resp_bubble = tel["bubble"]
        classification = classify_model_result(
            raw_text=tel["raw_text_for_classify"],
            finish_reason=tel["finish_reason"],
            usage=tel["usage"],
            transport_error=tel["actual_transport_error"],
        )

        if resp_error_kind == "privacy_paused" or tel["raw_model"].lower() == "privacy_paused":
            return {
                "ok": False,
                "deferred": True,
                "reason": "privacy_paused",
                "error": resp_error or "Privacy mode active; job deferred",
                "actions_allowed": False,
                "memory_candidate": None,
                "ollama_calls": 0,
            }

        if classification == PROVIDER_UNREACHABLE:
            return {
                "ok": False,
                "deferred": True,
                "reason": resp_error_kind or PROVIDER_UNREACHABLE,
                "error": resp_error or resp_bubble or f"{PROVIDER_UNREACHABLE}",
                "actions_allowed": False,
                "memory_candidate": None,
                "ollama_calls": 0,
            }

        if classification == EMPTY_COMPLETION:
            diag = format_empty_completion_diagnostic(
                provider=tel["raw_provider"],
                model=tel["raw_model"],
                finish_reason=tel["finish_reason"],
                prompt_tokens=tel["prompt_tokens"],
                completion_tokens=tel["completion_tokens"],
                cache_hit_tokens=tel["cache_hit_tokens"],
            )
            logger.error(
                "Curiosity wondering hit %s: provider=%s model=%s finish_reason=%s "
                "prompt_tokens=%d completion_tokens=%d cache_hit_tokens=%d",
                EMPTY_COMPLETION,
                tel["raw_provider"],
                tel["raw_model"],
                tel["finish_reason"],
                tel["prompt_tokens"],
                tel["completion_tokens"],
                tel["cache_hit_tokens"],
            )
            return {
                "ok": False,
                "deferred": False,
                "reason": EMPTY_COMPLETION,
                "error": diag,
                "actions_allowed": False,
                "memory_candidate": None,
                "ollama_calls": 0,
            }

        if resp_provider not in _ALLOWED_CLOUD_PROVIDERS or resp_error:
            reason = resp_error_kind or "non_cloud_provider"
            return {
                "ok": False,
                "deferred": False,
                "reason": reason,
                "error": resp_error or f"Non-cloud provider ({resp_provider or 'unknown'})",
                "actions_allowed": False,
                "memory_candidate": None,
                "ollama_calls": 0,
            }

        tokens_used = int(getattr(resp, "prompt_tokens", 0) or 0) + int(getattr(resp, "completion_tokens", 0) or 0)
        if tokens_used > 0:
            await asyncio.to_thread(
                record_curiosity_tokens,
                self.memory,
                now_utc=eff_now,
                tokens=tokens_used,
            )

        result_md, summary = _extract_worker_markdown_and_summary(resp_bubble)
        if not result_md:
            return {
                "ok": False,
                "reason": "empty_output",
                "actions_allowed": False,
                "memory_candidate": None,
                "tokens_used": tokens_used,
                "ollama_calls": 0,
            }

        curiosity_score = _parse_curiosity_score(result_md)
        turn_tainted = bool(getattr(resp, "session_tainted", False))
        created_open_loop: dict[str, Any] | None = None
        epistemic_reward_applied = False
        epistemic_deltas: dict[str, float] = {"delta_l_k": 0.0, "delta_dopamine": 0.0}

        if curiosity_score is not None and curiosity_score >= 7 and not turn_tainted:
            topic_clean = _clean_text(summary.lstrip("#").strip() or "Curiosity thread", max_len=100)
            ctx_clean = _clean_text(result_md, max_len=240)
            if self.memory is not None and hasattr(self.memory, "create_open_loop"):
                def _persist_curiosity_loop() -> dict[str, Any] | None:
                    try:
                        loop_params = inspect.signature(self.memory.create_open_loop).parameters
                    except (TypeError, ValueError):
                        loop_params = {}
                    kw: dict[str, Any] = {
                        "topic": topic_clean,
                        "context_summary": ctx_clean or topic_clean,
                        "source_type": "curiosity",
                        "source_trust": "assistant_inferred",
                        "priority": max(5, min(8, curiosity_score - 1)),
                        "now": eff_now,
                    }
                    if "valence" in loop_params:
                        kw["valence"] = 0.35
                    if "unresolved_tension" in loop_params:
                        kw["unresolved_tension"] = 0.35
                    return self.memory.create_open_loop(**kw)

                try:
                    created_open_loop = await asyncio.to_thread(_persist_curiosity_loop)
                except Exception:
                    logger.debug("Failed creating curiosity open_loop", exc_info=True)

            if created_open_loop is not None and self.state is not None:
                aff_eng = getattr(self.state, "affect_engine", None)
                if aff_eng is not None and hasattr(aff_eng, "apply_epistemic_discovery_reward"):
                    d_lk, d_d = aff_eng.apply_epistemic_discovery_reward(
                        provenance="assistant_inferred",
                        session_tainted=False,
                    )
                    epistemic_reward_applied = True
                    epistemic_deltas = {"delta_l_k": d_lk, "delta_dopamine": d_d}
                    if hasattr(self.state, "sync_to_state_vector"):
                        try:
                            self.state.sync_to_state_vector()
                        except Exception:
                            pass
                    if self.memory is not None and hasattr(self.memory, "save_affect_state"):
                        try:
                            await asyncio.to_thread(self.memory.save_affect_state, aff_eng, now=eff_now)
                        except Exception:
                            logger.debug("Failed saving affect_state after curiosity reward", exc_info=True)

        if self.memory is not None and hasattr(self.memory, "log_activity"):
            await asyncio.to_thread(
                self.memory.log_activity,
                "background_job_completed",
                _clean_text(f"Curiosity wondering: {summary}", max_len=240),
                trigger_source="worker",
                source_trust="assistant_inferred",
                now=eff_now,
            )

        if self.bus is not None:
            eff_pose = "grounded" if grounded_locked else "chill"
            if grounded_locked or eff_pose in ("side_eye", "exasperated"):
                eff_pose = "grounded" if grounded_locked else "chill"
            intent = ReactionIntent(
                rule_id="curiosity_wondering",
                category="curiosity_wondering",
                pose=eff_pose,
                mood=eff_pose,
                text=_clean_text(summary, max_len=140),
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

        return {
            "ok": True,
            "job_type": "curiosity_wondering",
            "summary": summary,
            "markdown": result_md,
            "actions_allowed": False,
            "memory_candidate": None,
            "tokens_used": tokens_used,
            "ollama_calls": 0,
            "curiosity_score": curiosity_score,
            "created_open_loop": created_open_loop,
            "epistemic_reward_applied": epistemic_reward_applied,
            "epistemic_deltas": epistemic_deltas,
        }

    async def _execute_claimed_job(self, job: Mapping[str, Any], *, now_utc: datetime) -> None:
        jid = int(job["id"])
        jtype = str(job["job_type"])
        retry_count = int(job.get("retry_count", 0) or 0)
        payload = job.get("payload") if isinstance(job.get("payload"), Mapping) else {}
        thread_id = str(payload.get("thread_id") or "default").strip() or "default"
        job_title = str(
            payload.get("title")
            or payload.get("name")
            or payload.get("prompt")
            or payload.get("task")
            or jtype
        ).strip()[:120]
        prompt = _build_job_prompt(job)
        t0 = time.monotonic()

        if self.bus is not None:
            self.bus.emit_nowait(
                Event(
                    topic="worker.job.started",
                    payload={
                        "job_id": jid,
                        "job_type": jtype,
                        "title": job_title,
                        "thread_id": thread_id,
                    },
                    source="background_worker",
                    priority=Priority.NORMAL,
                )
            )

        finish_status = "failed"
        result_summary = ""
        error_str = ""
        try:
            snark_locked = bool(getattr(self.state, "snark_locked", False)) if self.state is not None else False
            frustration = bool(getattr(self.state, "frustration_active", False)) if self.state is not None else False
            is_grounded_fn = getattr(self.state, "is_grounded_locked", None) if self.state is not None else None
            grounded_locked = (
                bool(is_grounded_fn())
                if callable(is_grounded_fn)
                else bool(snark_locked or frustration or getattr(self.state, "auto_grounded", False))
                if self.state is not None
                else False
            )
            is_agent_task = jtype == "agent_task"
            eff_scope = "agent" if is_agent_task else "worker"
            personality = str(getattr(self.state, "personality", "normal") or "normal") if self.state is not None else "normal"
            active_outfit = str(getattr(self.state, "outfit", "casual") or "casual") if self.state is not None else "casual"
            persona_settings = getattr(self.state, "persona_settings", None) if self.state is not None else None
            ctx_kwargs: dict[str, Any] = {
                "local_time_str": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
                "snark_locked": snark_locked,
                "frustration_active": frustration,
                "auto_grounded": grounded_locked,
                "privacy_mode": False,
                "actions_allowed": False,
                "lookup_allowed": False,
                "screen_peek_allowed": is_agent_task,
                "surface": "chat_window",
                "personality": personality,
                "active_outfit": active_outfit,
            }
            valid_bctx_fields = {f.name for f in fields(BrainContext)}
            if "thread_id" in valid_bctx_fields:
                ctx_kwargs["thread_id"] = thread_id
            ctx = BrainContext(**ctx_kwargs)
            if hasattr(ctx, "persona_settings"):
                object.__setattr__(ctx, "persona_settings", persona_settings)
            tool_ctx_kwargs: dict[str, Any] = {
                "bus": self.bus,
                "state": self.state,
                "memory": self.memory,
                "brain": self.brain,
                "global_config": dict(self.global_config),
                "workspace_manager": self.workspace_manager,
                "worker": self,
                "mcp_manager": self.mcp_manager,
                "registry": self.registry,
                "rsi_orchestrator": self.rsi_orchestrator,
                "rsi_deployer": self.rsi_deployer,
                "trigger_source": "worker",
                "allow_screen_peek": is_agent_task,
            }
            valid_ctx_fields = {f.name for f in fields(ToolContext)}
            if "thread_id" in valid_ctx_fields:
                tool_ctx_kwargs["thread_id"] = thread_id
            if "project_orchestrator" in valid_ctx_fields:
                tool_ctx_kwargs["project_orchestrator"] = self.project_orchestrator
            if "loaded_plugins" in valid_ctx_fields:
                tool_ctx_kwargs["loaded_plugins"] = self.loaded_plugins
            if "load_errors" in valid_ctx_fields:
                tool_ctx_kwargs["load_errors"] = tuple(self.load_errors or ())
            tool_ctx = ToolContext(**tool_ctx_kwargs)

            try:
                resp = await self.brain.respond_with_tools(
                    prompt,
                    context=ctx,
                    registry=self.registry,
                    tool_ctx=tool_ctx,
                    mode="tutor",
                    allow_tools=True,
                    is_user_reply=False,
                    is_worker=not is_agent_task,
                    scope=eff_scope,
                    max_steps=self.config.max_tool_steps,
                    max_calls=self.config.max_tool_calls_per_job,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background job #%d (%s) hit exception: %s", jid, jtype, exc)
                is_transient = isinstance(exc, (httpx.TimeoutException, TimeoutError, httpx.RequestError))
                is_bad_request = False
                http_code = 0
                if isinstance(exc, httpx.HTTPStatusError):
                    http_code = exc.response.status_code if exc.response is not None else 0
                    if http_code == 429 or 500 <= http_code <= 599:
                        is_transient = True
                    elif http_code in (400, 422):
                        is_bad_request = True
                if is_transient:
                    error_str = f"DeepSeek transient error ({type(exc).__name__}): {_clean_text(exc, max_len=160)}"
                    await asyncio.to_thread(
                        self.memory.requeue_job,
                        jid,
                        run_after=now_utc + timedelta(seconds=self.config.outage_backoff_s),
                        error=error_str,
                        increment_retry=False,
                        now=now_utc,
                    )
                    self.stats["jobs_requeued_outage"] += 1
                    finish_status = "requeued"
                elif is_bad_request:
                    error_str = f"Model request rejected (HTTP {http_code}, not network): {_clean_text(exc, max_len=160)}"
                    finish_status = await self._requeue_or_fail_non_outage(
                        jid,
                        retry_count=retry_count,
                        error=error_str,
                        now_utc=now_utc,
                        allow_retry=False,
                    )
                else:
                    error_str = f"Worker execution error ({type(exc).__name__}, not network): {_clean_text(exc, max_len=160)}"
                    finish_status = await self._requeue_or_fail_non_outage(
                        jid,
                        retry_count=retry_count,
                        error=error_str,
                        now_utc=now_utc,
                        allow_retry=True,
                    )
                return

            if resp is None:
                error_str = "Model call returned no response (None, not a confirmed network outage)"
                finish_status = await self._requeue_or_fail_non_outage(
                    jid,
                    retry_count=retry_count,
                    error=error_str,
                    now_utc=now_utc,
                    allow_retry=True,
                )
                return

            tel = _extract_response_telemetry(resp)
            resp_provider = tel["provider"]
            resp_model = tel["raw_model"].lower()
            resp_error = tel["error"]
            resp_error_kind = tel["error_kind"]
            resp_bubble = tel["bubble"]
            classification = classify_model_result(
                raw_text=tel["raw_text_for_classify"],
                finish_reason=tel["finish_reason"],
                usage=tel["usage"],
                transport_error=tel["actual_transport_error"],
            )

            if resp_error_kind == "privacy_paused" or resp_model == "privacy_paused":
                error_str = resp_error or "Privacy mode active; job deferred"
                await asyncio.to_thread(
                    self.memory.requeue_job,
                    jid,
                    run_after=now_utc + timedelta(seconds=self.config.outage_backoff_s),
                    error=error_str,
                    increment_retry=False,
                    now=now_utc,
                )
                self.stats["jobs_requeued_outage"] += 1
                finish_status = "requeued"
                return

            if resp_error_kind in _CONFIG_AUTH_ERROR_KINDS:
                error_str = f"Model auth/config error [{resp_error_kind}] (not network): {resp_error or resp_bubble}"
                await asyncio.to_thread(
                    self.memory.requeue_job,
                    jid,
                    run_after=now_utc + timedelta(seconds=self.config.outage_backoff_s),
                    error=error_str,
                    increment_retry=False,
                    now=now_utc,
                )
                self.stats["jobs_requeued_error"] += 1
                finish_status = "requeued"
                return

            if classification == PROVIDER_UNREACHABLE:
                detail = resp_error or str(tel["actual_transport_error"] or resp_error_kind or "transport error")
                error_str = f"{PROVIDER_UNREACHABLE} [{resp_error_kind or 'transport'}]: {_clean_text(detail, max_len=160)}"
                await asyncio.to_thread(
                    self.memory.requeue_job,
                    jid,
                    run_after=now_utc + timedelta(seconds=self.config.outage_backoff_s),
                    error=error_str,
                    increment_retry=False,
                    now=now_utc,
                )
                self.stats["jobs_requeued_outage"] += 1
                finish_status = "requeued"
                return

            if classification == EMPTY_COMPLETION:
                diag = format_empty_completion_diagnostic(
                    provider=tel["raw_provider"],
                    model=tel["raw_model"],
                    finish_reason=tel["finish_reason"],
                    prompt_tokens=tel["prompt_tokens"],
                    completion_tokens=tel["completion_tokens"],
                    cache_hit_tokens=tel["cache_hit_tokens"],
                )
                logger.error(
                    "Background job #%d (%s) hit %s: provider=%s model=%s finish_reason=%s "
                    "prompt_tokens=%d completion_tokens=%d cache_hit_tokens=%d",
                    jid,
                    jtype,
                    EMPTY_COMPLETION,
                    tel["raw_provider"],
                    tel["raw_model"],
                    tel["finish_reason"],
                    tel["prompt_tokens"],
                    tel["completion_tokens"],
                    tel["cache_hit_tokens"],
                )
                error_str = diag
                await asyncio.to_thread(
                    self.memory.fail_job,
                    jid,
                    error=diag,
                    now=now_utc,
                )
                self.stats["jobs_failed"] += 1
                finish_status = "failed"
                return

            if resp_provider not in _ALLOWED_CLOUD_PROVIDERS:
                if resp_error_kind in _NON_RETRYABLE_ERROR_KINDS:
                    error_str = f"Model request rejected [{resp_error_kind}] (not network): {resp_error or resp_bubble}"
                    finish_status = await self._requeue_or_fail_non_outage(
                        jid,
                        retry_count=retry_count,
                        error=error_str,
                        now_utc=now_utc,
                        allow_retry=False,
                    )
                    return
                if resp_error_kind:
                    error_str = f"Model call failed [{resp_error_kind}] (not network): {resp_error or resp_bubble}"
                    finish_status = await self._requeue_or_fail_non_outage(
                        jid,
                        retry_count=retry_count,
                        error=error_str,
                        now_utc=now_utc,
                        allow_retry=True,
                    )
                    return
                if resp_error:
                    error_str = f"Model call failed ({resp_provider or 'unknown'}): {resp_error}"
                    finish_status = await self._requeue_or_fail_non_outage(
                        jid,
                        retry_count=retry_count,
                        error=error_str,
                        now_utc=now_utc,
                        allow_retry=True,
                    )
                    return
                error_str = f"Deferred: non-DeepSeek provider ({resp_provider or 'unknown'})"
                finish_status = await self._requeue_or_fail_non_outage(
                    jid,
                    retry_count=retry_count,
                    error=error_str,
                    now_utc=now_utc,
                    allow_retry=True,
                )
                return

            if resp_error:
                error_str = f"Model output error [{resp_error_kind or 'parse_error'}] (not network): {resp_error}"
                finish_status = await self._requeue_or_fail_non_outage(
                    jid,
                    retry_count=retry_count,
                    error=error_str,
                    now_utc=now_utc,
                    allow_retry=(resp_error_kind not in _NON_RETRYABLE_ERROR_KINDS),
                )
                return

            result_md, summary = _extract_worker_markdown_and_summary(resp_bubble)
            if not result_md:
                error_str = "Worker returned unparseable or truncated JSON result (not network)"
                await asyncio.to_thread(
                    self.memory.fail_job,
                    jid,
                    error=error_str,
                    now=now_utc,
                )
                self.stats["jobs_failed"] += 1
                finish_status = "failed"
                return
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
            finish_status = "completed"
            result_summary = summary

            if hasattr(self.memory, "log_activity"):
                await asyncio.to_thread(
                    self.memory.log_activity,
                    "background_job_completed",
                    _clean_text(f"Completed job #{jid} ({jtype}): {summary}", max_len=240),
                    trigger_source="worker",
                    now=now_utc,
                )

            if self.bus is not None:
                eff_pose = "grounded" if grounded_locked else "chill"
                if jtype == "agent_task":
                    self.bus.emit_nowait(
                        Event(
                            topic="chat.assistant.reply",
                            payload={
                                "text": result_md or summary,
                                "pose": eff_pose,
                                "mood": eff_pose,
                                "source": "background_agent_task",
                                "provider": resp_provider,
                                "model": str(getattr(resp, "model", "") or ""),
                                "used_vision": False,
                                "thread_id": thread_id,
                            },
                            source="background_worker",
                            priority=Priority.HIGH,
                        )
                    )
                intent = ReactionIntent(
                    rule_id="background_worker",
                    category="background_job_completed",
                    pose=eff_pose,
                    mood=eff_pose,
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
        except asyncio.CancelledError:
            finish_status = "cancelled"
            error_str = "Cancelled by user"
            try:
                await asyncio.shield(asyncio.to_thread(self.memory.cancel_job, jid))
            except Exception:
                pass
            if self._stop_requested or jid not in self._cancelled_job_ids:
                raise
        finally:
            if self.bus is not None:
                duration_ms = max(0, int((time.monotonic() - t0) * 1000))
                self.bus.emit_nowait(
                    Event(
                        topic="worker.job.finished",
                        payload={
                            "job_id": jid,
                            "job_type": jtype,
                            "title": job_title,
                            "status": finish_status,
                            "result_summary": result_summary,
                            "error": error_str,
                            "duration_ms": duration_ms,
                            "thread_id": thread_id,
                        },
                        source="background_worker",
                        priority=Priority.NORMAL,
                    )
                )

    async def _compute_sleep_seconds(self) -> float | None:
        """Return exact seconds until next wake, or None when idle with empty queue."""
        now_utc = self._now_utc_provider()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)

        if self._is_privacy_active():
            return None

        if self.config.max_worker_jobs_per_day == 0:
            next_midnight = datetime.combine(
                now_utc.date() + timedelta(days=1),
                datetime.min.time(),
                tzinfo=timezone.utc,
            )
            return max(1.0, (next_midnight - now_utc).total_seconds())
        if self.config.max_worker_jobs_per_day > 0:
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
            max_auto = int(getattr(rsi_cfg, "max_auto_rsi_runs_per_day", 1))
            max_total = int(getattr(rsi_cfg, "max_rsi_runs_per_day", 2))
            if (max_auto < 0 or used_auto < max_auto) and (max_total < 0 or used_total < max_total):
                require_offpeak = bool(getattr(rsi_cfg, "require_offpeak_for_self_diagnosis", True))
                next_rsi_dt = (
                    next_offpeak_utc(now_utc, holidays=getattr(rsi_cfg, "offpeak_holidays", ()))
                    if require_offpeak
                    else now_utc
                )
                cooldown_m = max(0, int(getattr(rsi_cfg, "cooldown_minutes", 180)))
                if cooldown_m > 0 and hasattr(self.memory, "latest_rsi_run_time"):
                    latest_iso = await asyncio.to_thread(self.memory.latest_rsi_run_time)
                    latest_dt = _parse_iso_utc(latest_iso or "")
                    if latest_dt is not None:
                        cd_until = latest_dt + timedelta(minutes=cooldown_m)
                        if cd_until > next_rsi_dt:
                            next_rsi_dt = (
                                next_offpeak_utc(cd_until, holidays=getattr(rsi_cfg, "offpeak_holidays", ()))
                                if require_offpeak
                                else cd_until
                            )
                if self._rsi_backoff_until_utc is not None and self._rsi_backoff_until_utc > next_rsi_dt:
                    next_rsi_dt = (
                        next_offpeak_utc(
                            self._rsi_backoff_until_utc,
                            holidays=getattr(rsi_cfg, "offpeak_holidays", ()),
                        )
                        if require_offpeak
                        else self._rsi_backoff_until_utc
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

    thread_id = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
    payload.setdefault("thread_id", thread_id)
    if not str(payload.get("thread_id") or "").strip():
        payload["thread_id"] = thread_id

    job = await asyncio.to_thread(
        ctx.memory.enqueue_job,
        jtype,
        payload=payload,
        priority=prio,
    )
    job_title = str(
        payload.get("title")
        or payload.get("name")
        or payload.get("prompt")
        or payload.get("task")
        or jtype
    ).strip()[:120]
    if ctx.bus is not None:
        ctx.bus.emit_nowait(
            Event(
                topic="worker.job.queued",
                payload={
                    "job_id": int(job["id"]),
                    "job_type": jtype,
                    "title": job_title,
                    "status": "queued",
                    "thread_id": str(payload.get("thread_id") or thread_id),
                },
                source="background_worker",
                priority=Priority.NORMAL,
            )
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

    was_active = bool(
        ctx.worker is not None
        and getattr(ctx.worker, "_active_job_id", None) == jid
    )
    if ctx.worker is not None and hasattr(ctx.worker, "cancel_active_job"):
        if ctx.worker.cancel_active_job(jid):
            was_active = True
    cancelled = await asyncio.to_thread(ctx.memory.cancel_job, jid)
    if not cancelled:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Job #{jid} is not queued/running."}), summary=f"cancel #{jid} noop")
    if ctx.bus is not None and not was_active:
        job_row = await asyncio.to_thread(ctx.memory.get_job, jid)
        if job_row is not None:
            p_j = job_row.get("payload") if isinstance(job_row.get("payload"), Mapping) else {}
            ctx.bus.emit_nowait(
                Event(
                    topic="worker.job.finished",
                    payload={
                        "job_id": jid,
                        "job_type": str(job_row.get("job_type") or ""),
                        "title": str(p_j.get("title") or p_j.get("name") or p_j.get("prompt") or job_row.get("job_type") or "")[:120],
                        "status": "cancelled",
                        "error": "Cancelled by user",
                        "thread_id": str(p_j.get("thread_id") or "default"),
                    },
                    source="background_worker",
                    priority=Priority.NORMAL,
                )
            )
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
            tier=ToolTier.SAFE_WRITE,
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
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_cancel_job,
            mutating=True,
            worker_allowed=False,
            source="worker",
        )
    )
