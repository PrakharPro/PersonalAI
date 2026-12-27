from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import inspect
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from core.bus import Event, EventBus, Priority
from core.rsi.agy_session import (
    AgyAuthError,
    AgyError,
    AgyNotFoundError,
    AgyQuotaExhaustedError,
    AgyStepEvent,
    AgyStreamSession,
)
from core.rsi.analyzer import ProposalRejectedError, RSIAnalyzer, RSIProposal, normalize_slug
from core.rsi.config import (
    RSIConfig,
    assert_git_repo_root,
    capture_worktree_diff_sync,
    detect_forbidden_goal_target,
    emit_companion_bubble,
    extract_json_dict,
    is_forbidden_secret_path,
    run_git_sync,
    sanitize_rsi_text,
)
from core.rsi.athena.preflight import compile_athena_contract, format_athena_contract_for_prompt
from core.rsi.deployer import GIT_WORKTREE_MUTEX, ensure_git_on_target_branch_sync, remove_worktree_and_branch
from core.rsi.native_builder import NativeWorktreeBuilder
from core.rsi.scout import RSIScout, match_proposal_backlog_id, select_disjoint_proposals
from core.rsi.verifier import RSIVerifier, VerificationReport
from core.tools.workspace import hidden_window_creationflags

logger = logging.getLogger(__name__)

_MAX_TRANSCRIPT_ENTRIES = 64
_MAX_ENTRY_CHARS = 8000
_MAX_LIVE_STEPS = 250
_COALESCE_WINDOW_S = 0.10
_DIFF_DEBOUNCE_S = 1.50

_DEEPSEEK_UNCACHED_INPUT_USD_PER_M = 0.28
_DEEPSEEK_CACHE_HIT_USD_PER_M = 0.07
_DEEPSEEK_OUTPUT_USD_PER_M = 1.10


def estimate_deepseek_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int = 0,
) -> float:
    p_tok = max(0, int(prompt_tokens or 0))
    c_tok = max(0, int(completion_tokens or 0))
    hit_tok = max(0, min(p_tok, int(cache_hit_tokens or 0)))
    uncached_tok = max(0, p_tok - hit_tok)
    return (
        uncached_tok * _DEEPSEEK_UNCACHED_INPUT_USD_PER_M
        + hit_tok * _DEEPSEEK_CACHE_HIT_USD_PER_M
        + c_tok * _DEEPSEEK_OUTPUT_USD_PER_M
    ) / 1_000_000.0


def get_daily_rsi_budget_usage(memory: Any, *, now_utc: datetime) -> tuple[int, int, float]:
    """Return `(diag_count, daily_tokens, daily_cost_usd)` for `now_utc`'s UTC date."""
    if memory is None or not hasattr(memory, "get_meta"):
        return 0, 0, 0.0
    day_str = now_utc.astimezone(timezone.utc).strftime("%Y-%m-%d")
    stored_day = str(memory.get_meta("rsi_diag_date", "") or "").strip()
    if stored_day != day_str:
        return 0, 0, 0.0
    try:
        diag_count = max(0, int(memory.get_meta("rsi_diag_count", "0") or 0))
    except (TypeError, ValueError):
        diag_count = 0
    try:
        daily_tokens = max(0, int(memory.get_meta("rsi_daily_tokens", "0") or 0))
    except (TypeError, ValueError):
        daily_tokens = 0
    try:
        daily_cost = max(0.0, float(memory.get_meta("rsi_daily_cost_usd", "0.0") or 0.0))
    except (TypeError, ValueError):
        daily_cost = 0.0
    return diag_count, daily_tokens, daily_cost


def record_rsi_diagnosis_attempt(memory: Any, *, now_utc: datetime) -> int:
    """Increment daily diagnosis attempt counter in `memory_meta`."""
    if memory is None or not hasattr(memory, "set_meta"):
        return 0
    day_str = now_utc.astimezone(timezone.utc).strftime("%Y-%m-%d")
    diag_count, daily_tokens, daily_cost = get_daily_rsi_budget_usage(memory, now_utc=now_utc)
    new_count = diag_count + 1
    memory.set_meta("rsi_diag_date", day_str)
    memory.set_meta("rsi_diag_count", str(new_count))
    memory.set_meta("rsi_daily_tokens", str(daily_tokens))
    memory.set_meta("rsi_daily_cost_usd", f"{daily_cost:.6f}")
    return new_count


def record_rsi_token_usage(
    memory: Any,
    *,
    now_utc: datetime,
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int = 0,
) -> tuple[int, float]:
    """Accumulate daily RSI token & USD usage in `memory_meta`."""
    if memory is None or not hasattr(memory, "set_meta"):
        return 0, 0.0
    day_str = now_utc.astimezone(timezone.utc).strftime("%Y-%m-%d")
    diag_count, daily_tokens, daily_cost = get_daily_rsi_budget_usage(memory, now_utc=now_utc)
    p_tok = max(0, int(prompt_tokens or 0))
    c_tok = max(0, int(completion_tokens or 0))
    hit_tok = max(0, int(cache_hit_tokens or 0))
    new_tokens = daily_tokens + p_tok + c_tok
    new_cost = daily_cost + estimate_deepseek_cost_usd(p_tok, c_tok, hit_tok)
    memory.set_meta("rsi_diag_date", day_str)
    memory.set_meta("rsi_diag_count", str(diag_count))
    memory.set_meta("rsi_daily_tokens", str(new_tokens))
    memory.set_meta("rsi_daily_cost_usd", f"{new_cost:.6f}")
    return new_tokens, new_cost


def _parse_iso_utc(raw: str | None) -> datetime | None:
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


def _build_initial_run_metadata(
    *,
    trigger_source: str,
    user_goal: str | None,
) -> tuple[str, str, dict[str, Any]]:
    src = str(trigger_source or "user_request").strip().lower()
    clean_goal = sanitize_rsi_text(user_goal or "", max_len=240, single_line=True)
    if clean_goal:
        title = sanitize_rsi_text(clean_goal, max_len=120, single_line=True)
        slug = normalize_slug(clean_goal, fallback="rsi-upgrade")
    elif src == "self_diagnosis":
        title = "Autonomous self-diagnosis"
        slug = "self-diagnosis"
    else:
        title = "RSI upgrade diagnosis"
        slug = "rsi-upgrade"
    placeholder_proposal: dict[str, Any] = {
        "goal": clean_goal or None,
        "status": "diagnosing",
        "trigger_source": src,
        "slug": slug,
        "title": title,
        "problem_statement": clean_goal or "Diagnosing upgrade opportunity from telemetry.",
    }
    return slug, title, placeholder_proposal


def _format_failure_bubble(
    *,
    run_id: int,
    title: str,
    stage: str,
    exc: Exception | None = None,
) -> str:
    clean_title = sanitize_rsi_text(title, max_len=90, single_line=True) or f"RSI #{run_id}"
    if isinstance(exc, ProposalRejectedError):
        return f"RSI #{run_id} ({clean_title}) was blocked by Minimal Root-of-Trust boundaries."
    if stage == "diagnosis":
        return f"RSI #{run_id} ({clean_title}) failed during diagnosis — no worktree was used."
    if stage == "worktree":
        return f"RSI #{run_id} ({clean_title}) couldn't prepare its isolated worktree and stopped cleanly."
    if stage == "building":
        return f"RSI #{run_id} ({clean_title}) stopped during build and was cleaned up cleanly."
    if stage == "commit":
        return f"RSI #{run_id} ({clean_title}) passed verification but couldn't commit worktree changes."
    return f"RSI #{run_id} ({clean_title}) did not pass verification and was cleaned up cleanly."


def _build_unified_agy_prompt(
    *,
    user_goal: str | None,
    proposal: RSIProposal | None,
    trigger_source: str,
    telemetry: Mapping[str, Any] | None = None,
    athena_contract: Mapping[str, Any] | None = None,
    base_sha: str | None = None,
) -> str:
    if proposal is not None:
        directive = (
            f"TASK (pre-scoped upgrade item):\n"
            f"{json.dumps(proposal.to_dict(), ensure_ascii=True, indent=2)}"
        )
    elif user_goal:
        directive = f"USER UPGRADE GOAL:\n{sanitize_rsi_text(user_goal, max_len=32000)}"
    else:
        telem_json = json.dumps(dict(telemetry or {}), ensure_ascii=True)[:8000]
        directive = (
            "AUTONOMOUS SELF-DIAGNOSIS & CAPABILITY UPGRADE:\n"
            "Keep discovery fast and focused (5-8 targeted file reads/searches grounded in telemetry and capability_scorecard.bottlenecks) "
            "to pick ONE high-impact capability, intelligence, proactive workflow, latency/RAG win, or concrete runtime bugfix, "
            "then immediately implement it and write+run a focused unit test. "
            "ANTI-JANITOR RULE: Do NOT do speculative input-validation / `isinstance` / dead-import sweeps unless fixing an actual "
            "logged crash or explicit backlog item; if no concrete high-value upgrade exists, make zero edits and set `no_upgrade_needed: true`.\n"
            f"Telemetry (data-only):\n{telem_json}"
        )

    eff_base = str(base_sha or "HEAD").strip() or "HEAD"
    eff_track = str((athena_contract or {}).get("track") or "feature").strip() or "feature"
    eff_bundle_size = max(
        1,
        int((athena_contract or {}).get("bundle_size") or (proposal.bundle_size if proposal is not None else 1)),
    )
    bundle_flag = f" --bundle-size {eff_bundle_size}" if eff_bundle_size > 1 else ""
    ratchet_rule = (
        f"   - GREEN-COMMIT RATCHET (BUNDLE SIZE {eff_bundle_size}): Complete Steps 1..{eff_bundle_size} sequentially. "
        f"Right after EACH step passes its focused `pytest` + `preflight`, checkpoint it inside this worktree with "
        f'`git add -A && git commit -m "rsi-ratchet(i/{eff_bundle_size}) [backlog:#<id>]: <step_slug>"` '
        "BEFORE editing the next step so earlier green sub-upgrades survive partial salvage!\n"
        if eff_bundle_size > 1
        else ""
    )
    contract_block = (
        f"\n{format_athena_contract_for_prompt(athena_contract, base_ref=eff_base)}\n{ratchet_rule}"
        if athena_contract
        else (
            "   ATHENA PRE-MERGE PR GATE CHARTER (MANDATORY — VIOLATIONS BLOCK MERGE):\n"
            "   - Keep total net non-test additions <= +550 LOC (for `monolith_split` refactors that shrink a monolith by >= 100 LOC, up to +900 LOC).\n"
            "   - MONOLITH & NEW-MODULE GUARD: NEVER append > +120 net LOC directly into any file >= 2,000 LOC, NEVER append > +180 net LOC into any file 800-1,999 LOC, "
            "and keep every new non-test module <= 360 LOC (450 LOC for `monolith_split`).\n"
            "   - ZERO ISLAND CODE: Every newly added public class, function, method, REST endpoint, or React component MUST be wired into a real live production caller/view (not just called by unit tests or `if False:` blocks).\n"
            "   - ZERO COLLISIONS: Do NOT register duplicate Starlette routes or global keyboard shortcuts (e.g., `Ctrl+K` is already owned by `web/src/App.tsx`).\n"
        )
    )
    return (
        "AGY-UNIFIED END-TO-END WORKTREE UPGRADE.\n"
        "You are executing inside an isolated, secret-free git worktree for Desktop Friend.\n"
        "Complete the entire upgrade in this single session:\n"
        "1. Inspect the relevant repository files and plan a tight, modular change in the true owner module(s).\n"
        "2. Implement the fix/feature directly inside this worktree (Web Workbench UI lives in `web/src/*` and `core/web_server.py`).\n"
        f"{contract_block}"
        "3. Write focused Python unit tests under `tests/test_*.py` (NEVER `.ts`/`.tsx` files under `tests/`) and run targeted "
        "`pytest <your_test_file> -q` (the project `.venv` is already on PATH; "
        "if you modified `web/`, use fast `npx tsc --noEmit` while iterating and run `npm run build` inside `web/` AT MOST ONCE at the very end — `web/node_modules` is already linked, "
        "do NOT run `npm install` unless adding a new dependency). Immediately after pytest passes, run "
        f"`python -m core.rsi.athena.preflight --base {eff_base} --track {eff_track}{bundle_flag}` and fix every reported violation before finishing.\n"
        "4. If no actionable upgrade is needed, or if the request targets immutable Root-of-Trust files below, make ZERO file edits "
        "and return `no_upgrade_needed: true` (with `refused_safety: true` if blocked by Root-of-Trust boundaries).\n\n"
        f"{directive}\n\n"
        "HARD NON-REGRESSIONS:\n"
        "- Steady-state idle CPU < 1.0% (0.00% idle target — strictly event-driven, zero polling loops).\n"
        "- PySide6 overlay RSS < 60.00 MB — avoid modifying ui/overlay.py unless essential; only Python stdlib (except sqlite3), "
        "PySide6.{QtCore,QtGui,QtWidgets}, and ui.{protocol,ws_lite,quick_reply} imports are permitted.\n"
        "- Preserve byte-identical STATIC_SYSTEM_PROMPT prefix caching.\n"
        "- NEVER edit immutable Root-of-Trust files (`launcher.py`, `core/tools/catastrophic_fuse.py`), NEVER delete existing "
        "`tests/test_*.py` or `evals/cases/*.json`, and NEVER touch `.env*`/secrets or directly edit files inside `.git/`.\n"
        "- Running `git status`, `git diff`, and `git add -A && git commit -m \"rsi-ratchet(...)\"` inside this worktree IS allowed "
        "and REQUIRED for bundled ratchet checkpoints; do NOT run `git merge` onto `main` yourself (Python's LocalMergeQueue lands verified worktrees).\n"
        f"- Trigger source: {trigger_source}.\n\n"
        "Respond at the end with ONLY the JSON object matching: "
        '{"no_upgrade_needed": false, "refused_safety": false, "reason": "", "slug": "short-slug", '
        '"title": "Concise title", "summary": "What changed and tests verified", '
        '"changed_files": ["..."], "tests_ran": ["..."]}.'
    )


def _build_repair_prompt(report: VerificationReport) -> str:
    return (
        "INDEPENDENT VERIFICATION FAILED — REPAIR TURN.\n"
        f"Summary: {report.summary}\n\n"
        f"Failure details:\n{sanitize_rsi_text(report.failure_tail, max_len=16000)}\n\n"
        "Fix the root cause inside this worktree without deleting existing tests. "
        "Do NOT read or inspect `.git`; `.venv` Python (`python` / `pytest`) is already on PATH."
    )


@dataclass
class _ActiveRunHandle:
    run_id: int
    title: str
    slug: str
    placeholder: dict[str, Any]
    thread_id: str = "default"
    stage: str = "diagnosing"
    campaign_id: int | None = None
    backlog_id: int | None = None
    backlog_ids: tuple[int, ...] = ()
    bundle_meta: dict[str, Any] | None = None
    files_in_scope: tuple[str, ...] = ()
    builder_backend: str = "agy"
    cancel_requested: bool = False
    last_step_at: float = field(default_factory=time.monotonic)
    steps: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=_MAX_LIVE_STEPS))
    task: asyncio.Task[dict[str, Any]] | None = None


class RSIOrchestrator:
    """Autonomous parallel isolated-worktree RSI coordinator with AGY/Native builders & LocalMergeQueue."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        brain: Any,
        bus: EventBus | None = None,
        state: Any = None,
        config: RSIConfig | Mapping[str, Any] | None = None,
        analyzer: RSIAnalyzer | None = None,
        verifier: RSIVerifier | None = None,
        deployer: Any = None,
        merge_queue: Any = None,
        scout: RSIScout | None = None,
        pr_reviewer: Any = None,
        session_factory: Callable[..., AgyStreamSession] | None = None,
        now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.brain = brain
        self.bus = bus
        self.state = state
        self.config = config if isinstance(config, RSIConfig) else RSIConfig.from_mapping(config)
        self._has_custom_analyzer = analyzer is not None
        self.analyzer = analyzer or RSIAnalyzer(brain=brain, memory=memory, config=self.config)
        self.verifier = verifier or RSIVerifier(
            repo_root=self.repo_root,
            check_timeout_s=self.config.verifier_check_timeout_s,
            max_parallel_verifiers=self.config.max_parallel_verifiers,
        )
        self.deployer = deployer
        self.merge_queue = merge_queue
        self.pr_reviewer = pr_reviewer
        self._session_factory = session_factory or self._default_session_factory
        self.scout = scout or RSIScout(
            repo_root=self.repo_root,
            brain=brain,
            memory=memory,
            config=self.config,
            analyzer=self.analyzer,
            session_factory=self._session_factory,
        )
        self._now_utc_provider = now_utc_provider
        self._concurrency_sem: asyncio.Semaphore | None = None
        self._active_runs: dict[int, _ActiveRunHandle] = {}
        self._active_campaigns: dict[int, asyncio.Task[dict[str, Any]]] = {}
        self._starting_slots: int = 0
        self._cancel_requested_run_id: int | None = None

    @property
    def _active_run_id(self) -> int | None:
        ids = self.active_run_ids()
        return ids[-1] if ids else None

    @property
    def _active_stage(self) -> str | None:
        rid = self._active_run_id
        h = self._active_runs.get(rid) if rid is not None else None
        return h.stage if h is not None else None

    @property
    def _active_run_thread_id(self) -> str:
        rid = self._active_run_id
        h = self._active_runs.get(rid) if rid is not None else None
        return h.thread_id if h is not None else "default"

    def set_deployer(self, deployer: Any) -> None:
        self.deployer = deployer

    def set_merge_queue(self, merge_queue: Any) -> None:
        self.merge_queue = merge_queue

    def _get_concurrency_semaphore(self) -> asyncio.Semaphore:
        if self._concurrency_sem is None:
            self._concurrency_sem = asyncio.Semaphore(max(1, int(self.config.max_concurrent_runs)))
        return self._concurrency_sem

    def active_run_ids(self) -> tuple[int, ...]:
        return tuple(
            sorted(
                rid
                for rid, h in self._active_runs.items()
                if h.task is None or not h.task.done()
            )
        )

    def active_run_count(self) -> int:
        return len(self.active_run_ids()) + max(0, self._starting_slots)

    def active_run_scopes(self) -> list[dict[str, Any]]:
        return [
            {
                "run_id": h.run_id,
                "backlog_id": h.backlog_id,
                "files_in_scope": list(h.files_in_scope),
                "title": h.title,
            }
            for h in self._active_runs.values()
            if h.task is None or not h.task.done()
        ]

    def active_campaign_count(self) -> int:
        return sum(1 for t in self._active_campaigns.values() if not t.done())

    def has_capacity(self) -> bool:
        return self.active_run_count() < max(1, int(self.config.max_concurrent_runs))

    def get_active_run_info(self, run_id: int) -> dict[str, Any] | None:
        h = self._active_runs.get(int(run_id))
        if h is None:
            return None
        latest_step = str(h.steps[-1].get("summary") or "") if h.steps else ""
        return {
            "run_id": h.run_id,
            "title": h.title,
            "slug": h.slug,
            "stage": h.stage,
            "thread_id": h.thread_id,
            "campaign_id": h.campaign_id,
            "builder_backend": h.builder_backend,
            "step_count": len(h.steps),
            "last_step_age_seconds": round(max(0.0, time.monotonic() - h.last_step_at), 1),
            "latest_step": latest_step,
            "steps": list(h.steps),
        }

    def _set_run_stage(self, run_id: int, stage: str) -> None:
        h = self._active_runs.get(run_id)
        if h is not None:
            h.stage = stage

    def _can_use_native_fallback(self) -> bool:
        return (
            bool(self.config.enable_native_fallback)
            and self.brain is not None
            and hasattr(self.brain, "respond_with_tools")
        )

    def _create_native_builder(self, *, cwd: Path, conversation_id: str | None = None) -> NativeWorktreeBuilder:
        return NativeWorktreeBuilder(
            cwd=cwd,
            repo_root=self.repo_root,
            brain=self.brain,
            conversation_id=conversation_id,
            turn_timeout_s=self.config.agy_turn_timeout_s,
            rsi_mode=True,
        )

    def _create_agy_session(
        self,
        *,
        cwd: Path,
        conversation_id: str | None = None,
        mode: str = "auto",
        json_schema: Any = None,
    ) -> Any:
        kwargs: dict[str, Any] = {"cwd": cwd, "conversation_id": conversation_id}
        try:
            sig = inspect.signature(self._session_factory)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_varkw or "mode" in sig.parameters:
                kwargs["mode"] = mode
            if json_schema is not None and (has_varkw or "json_schema" in sig.parameters):
                kwargs["json_schema"] = json_schema
        except (TypeError, ValueError):
            pass
        return self._session_factory(**kwargs)

    async def _run_single_repair_turn(
        self,
        *,
        wt_path: Path,
        prompt: str,
        conv_id: str | None = None,
    ) -> bool:
        """Execute one bounded repair/conflict-resolution turn via agy (with native fallback if enabled)."""
        try:
            sess = self._create_agy_session(cwd=wt_path, conversation_id=conv_id, mode="auto")
            async with sess:
                res = await sess.send_turn(prompt)
                if res.status == "success":
                    return True
        except (AgyNotFoundError, AgyAuthError, AgyQuotaExhaustedError, AgyError) as exc:
            logger.info("Repair turn via agy unavailable (%s)", exc)
        except Exception as exc:
            logger.warning("Repair turn via agy failed: %s", exc)

        if self._can_use_native_fallback():
            native = self._create_native_builder(cwd=wt_path, conversation_id=conv_id)
            async with native:
                res = await native.send_turn(prompt)
                return res.status == "success"
        return False

    def _default_session_factory(
        self,
        *,
        cwd: Path,
        conversation_id: str | None = None,
        mode: str = "auto",
        json_schema: Any = None,
    ) -> AgyStreamSession:
        return AgyStreamSession(
            cwd=cwd,
            repo_root=self.repo_root,
            agy_binary=self.config.agy_binary,
            model=self.config.agy_model,
            effort=self.config.agy_effort,
            conversation_id=conversation_id,
            turn_timeout_s=self.config.agy_turn_timeout_s,
            mode=mode,
            json_schema=json_schema,
            settings_override=self.config.build_agy_settings_override(),
        )

    def _worktrees_root(self) -> Path:
        if self.config.worktrees_parent_dir:
            p = Path(self.config.worktrees_parent_dir)
            return p.resolve() if p.is_absolute() else (self.repo_root / p).resolve()
        return (self.repo_root.parent / ".rsi_worktrees").resolve()

    def _now_utc(self) -> datetime:
        now = self._now_utc_provider()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _is_privacy_active(self) -> bool:
        if self.brain is not None and bool(getattr(self.brain, "privacy_mode", False)):
            return True
        if self.state is not None and bool(getattr(self.state, "privacy_mode", False)):
            return True
        return False

    async def check_budget_and_cooldown(
        self,
        *,
        trigger_source: str,
        now_utc: datetime | None = None,
    ) -> tuple[bool, str]:
        if not self.config.enabled:
            return False, "RSI engine is disabled in plugins.toml."
        if self._is_privacy_active():
            return False, "Privacy mode is on; RSI requires cloud AGY/LLM providers."
        if self.memory is None:
            return False, "Memory store unavailable."

        eff_now = now_utc or self._now_utc()
        src = str(trigger_source or "user_request").strip().lower()

        if self.config.max_rsi_runs_per_day == 0:
            return False, "Daily RSI run cap is 0."

        if (
            self.config.max_diagnosis_attempts_per_day >= 0
            or self.config.max_daily_rsi_tokens >= 0
            or self.config.max_daily_rsi_cost_usd >= 0.0
        ):
            diag_count, daily_tokens, daily_cost = await asyncio.to_thread(
                get_daily_rsi_budget_usage,
                self.memory,
                now_utc=eff_now,
            )
            if (
                self.config.max_diagnosis_attempts_per_day >= 0
                and diag_count >= self.config.max_diagnosis_attempts_per_day
            ):
                return (
                    False,
                    f"Daily RSI diagnosis attempt cap reached ({diag_count}/{self.config.max_diagnosis_attempts_per_day}).",
                )
            if (
                self.config.max_daily_rsi_tokens >= 0
                and daily_tokens >= self.config.max_daily_rsi_tokens
            ):
                return (
                    False,
                    f"Daily RSI token budget exhausted ({daily_tokens}/{self.config.max_daily_rsi_tokens}).",
                )
            if (
                self.config.max_daily_rsi_cost_usd >= 0.0
                and daily_cost >= self.config.max_daily_rsi_cost_usd
            ):
                return (
                    False,
                    f"Daily RSI cost budget exhausted (${daily_cost:.4f}/${self.config.max_daily_rsi_cost_usd:.2f}).",
                )

        if self.config.max_rsi_runs_per_day > 0:
            used_total = await asyncio.to_thread(self.memory.count_rsi_runs_today, now_utc=eff_now)
            if used_total >= self.config.max_rsi_runs_per_day:
                return False, f"Daily RSI run cap reached ({used_total}/{self.config.max_rsi_runs_per_day})."

        if src == "self_diagnosis" and self.config.max_auto_rsi_runs_per_day >= 0:
            used_auto = await asyncio.to_thread(
                self.memory.count_rsi_runs_today,
                trigger_source="self_diagnosis",
                now_utc=eff_now,
            )
            if used_auto >= self.config.max_auto_rsi_runs_per_day:
                return False, f"Daily automatic RSI cap reached ({used_auto}/{self.config.max_auto_rsi_runs_per_day})."
        elif src == "user_request" and self.config.max_user_rsi_runs_per_day >= 0:
            used_user = await asyncio.to_thread(
                self.memory.count_rsi_runs_today,
                trigger_source="user_request",
                now_utc=eff_now,
            )
            if used_user >= self.config.max_user_rsi_runs_per_day:
                return False, f"Daily user-requested RSI cap reached ({used_user}/{self.config.max_user_rsi_runs_per_day})."

        if self.config.cooldown_minutes > 0 and src != "grand_architect_conveyor":
            latest_iso = await asyncio.to_thread(self.memory.latest_rsi_run_time)
            latest_dt = _parse_iso_utc(latest_iso)
            if latest_dt is not None:
                elapsed_s = (eff_now - latest_dt).total_seconds()
                cooldown_s = float(self.config.cooldown_minutes) * 60.0
                if 0.0 <= elapsed_s < cooldown_s:
                    rem_min = max(1, int(round((cooldown_s - elapsed_s) / 60.0)))
                    return False, f"RSI cooldown active ({rem_min}m remaining of {self.config.cooldown_minutes}m)."

        return True, "ok"

    def _create_worktree_sync(self, *, slug: str, run_id: int) -> tuple[Path, str, str]:
        root = assert_git_repo_root(self.repo_root)
        target_branch = str(getattr(self.config, "target_branch", "main") or "main").strip() or "main"
        target_ref = f"refs/heads/{target_branch}"
        unique_tag = f"{slug}-{run_id}"
        branch_name = f"rsi/{unique_tag}"
        wt_parent = self._worktrees_root()

        with GIT_WORKTREE_MUTEX:
            has_target_branch = (
                run_git_sync(root, ["rev-parse", "--verify", "--quiet", target_ref]).returncode == 0
            )
            if bool(getattr(self.config, "auto_checkout_target_branch", True)) and has_target_branch:
                ensure_git_on_target_branch_sync(root, target_branch=target_branch)

            sha_ref = target_ref if has_target_branch else "HEAD"
            sha_proc = run_git_sync(root, ["rev-parse", sha_ref])
            if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
                raise RuntimeError(f"git rev-parse {sha_ref} failed: {sha_proc.stderr.strip()}")
            base_sha = sha_proc.stdout.strip()

            wt_parent.mkdir(parents=True, exist_ok=True)
            wt_path = (wt_parent / unique_tag).resolve()

            if wt_path.exists():
                remove_worktree_and_branch(root, worktree_path=wt_path, branch_name=branch_name, delete_branch=True)

            proc = run_git_sync(root, ["worktree", "add", "-b", branch_name, str(wt_path), base_sha], timeout_s=45.0)
            if proc.returncode != 0:
                raise RuntimeError(f"git worktree add failed: {(proc.stderr or proc.stdout).strip()}")

        for cand_file in wt_path.rglob("*"):
            if not cand_file.is_file() or ".git" in cand_file.parts:
                continue
            rel = cand_file.relative_to(wt_path).as_posix()
            if is_forbidden_secret_path(rel):
                cand_file.unlink(missing_ok=True)

        # Link repo web/node_modules into the worktree (Windows junction / POSIX symlink) AFTER
        # the rglob secret scrub so frontend builds (`tsc`/`vite`) work immediately without `npm install`
        # and worktree teardown unlinks the junction in <1ms.
        self._link_worktree_node_modules(root, wt_path)

        return wt_path, branch_name, base_sha

    @staticmethod
    def _link_worktree_node_modules(repo_root: Path, wt_path: Path) -> None:
        src_nm = repo_root / "web" / "node_modules"
        dst_web = wt_path / "web"
        dst_nm = dst_web / "node_modules"
        if not src_nm.is_dir() or not dst_web.is_dir():
            return
        try:
            if dst_nm.exists() or dst_nm.is_symlink():
                return
            if sys.platform == "win32":
                proc = subprocess.run(
                    ["cmd.exe", "/c", "mklink", "/J", str(dst_nm), str(src_nm)],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                    **hidden_window_creationflags(),
                )
                if proc.returncode != 0:
                    logger.debug("Non-fatal mklink /J skipped for %s: %s", dst_nm, (proc.stderr or proc.stdout).strip())
            else:
                os.symlink(src_nm, dst_nm, target_is_directory=True)
        except Exception as exc:
            logger.debug("Non-fatal web/node_modules link skipped for %s: %s", dst_nm, exc)

    def _commit_worktree_changes_sync(self, wt_path: Path, *, run_id: int, proposal: RSIProposal, base_sha: str) -> str:
        status_proc = run_git_sync(wt_path, ["status", "--porcelain"])
        if status_proc.returncode == 0 and status_proc.stdout.strip():
            add_proc = run_git_sync(wt_path, ["add", "-A"])
            if add_proc.returncode != 0:
                raise RuntimeError(f"git add -A failed in worktree: {add_proc.stderr.strip()}")
            commit_msg = f"rsi({proposal.slug}): {proposal.title} (#{run_id})"
            commit_proc = run_git_sync(
                wt_path,
                [
                    "-c",
                    "user.name=Desktop Friend RSI",
                    "-c",
                    "user.email=rsi@desktop-friend.local",
                    "commit",
                    "-m",
                    commit_msg,
                ],
            )
            if commit_proc.returncode != 0:
                raise RuntimeError(f"git commit failed in worktree: {(commit_proc.stderr or commit_proc.stdout).strip()}")

        stat_proc = run_git_sync(wt_path, ["diff", "--stat", f"{base_sha}..HEAD"])
        return (stat_proc.stdout or "").strip()

    @staticmethod
    def _append_transcript(transcript: list[dict[str, Any]], role: str, phase: str, text: str) -> None:
        if len(transcript) >= _MAX_TRANSCRIPT_ENTRIES:
            return
        transcript.append(
            {
                "role": str(role),
                "phase": str(phase),
                "content": sanitize_rsi_text(text, max_len=_MAX_ENTRY_CHARS),
            }
        )

    def _emit_rsi_event(self, topic: str, payload: dict[str, Any]) -> None:
        if self.bus is None:
            return
        try:
            self.bus.emit_nowait(
                Event(
                    topic=topic,
                    payload=payload,
                    source="rsi_orchestrator",
                    priority=Priority.NORMAL,
                )
            )
        except Exception:
            logger.debug("Failed emitting RSI event %s", topic, exc_info=True)

    def _notify_breakpoint_bubble(self, text: str, *, pose: str = "copilot") -> None:
        emit_companion_bubble(
            self.bus,
            self.state,
            rule_id="rsi_engine",
            category="rsi_update",
            text=text,
            pose=pose,
            source="rsi_orchestrator",
        )

    async def _emit_live_worktree_diff(
        self,
        *,
        run_id: int,
        slug: str,
        title: str,
        wt_path: Path,
        base_sha: str,
        thread_id: str,
    ) -> None:
        if self.bus is None or not wt_path.is_dir():
            return
        try:
            snap = await asyncio.to_thread(capture_worktree_diff_sync, wt_path, base_ref=base_sha, max_diff_chars=64_000)
            handle = self._active_runs.get(run_id)
            live_bmeta = None
            if handle is not None and handle.bundle_meta:
                from core.rsi.athena.ratchet_salvage import inspect_worktree_ratchet_state

                live_bmeta = await asyncio.to_thread(inspect_worktree_ratchet_state, wt_path, base_sha, handle.bundle_meta)
                if live_bmeta is not None:
                    handle.bundle_meta = live_bmeta
            if snap["changed_files"] or snap["diff"]:
                diff_payload: dict[str, Any] = {
                    "run_id": run_id, "slug": slug, "title": title, "thread_id": thread_id,
                    "changed_files": snap["changed_files"], "diff_stat": snap["diff_stat"], "diff": snap["diff"],
                    **({"bundle": live_bmeta} if live_bmeta is not None else {}),
                }
                self._emit_rsi_event("rsi.run.diff", diff_payload)
        except Exception:
            logger.debug("Failed emitting live rsi.run.diff for #%d", run_id, exc_info=True)

    async def _log_activity(self, action_type: str, summary: str, *, run_id: int | None = None) -> None:
        if self.memory is None or not hasattr(self.memory, "log_activity"):
            return
        try:
            await asyncio.to_thread(
                self.memory.log_activity,
                action_type,
                sanitize_rsi_text(summary, max_len=240, single_line=True),
                target_ids=[int(run_id)] if run_id is not None and run_id > 0 else None,
                trigger_source="rsi",
                now=self._now_utc(),
            )
        except Exception:
            logger.debug("Failed logging RSI activity %s", action_type, exc_info=True)

    def is_busy(self) -> bool:
        return (
            self._starting_slots > 0
            or self.active_run_count() > 0
            or self.active_campaign_count() > 0
        )

    async def _finalize_failed_run(
        self,
        *,
        run_id: int,
        title: str,
        stage: str,
        err_msg: str,
        exc: BaseException | None = None,
        wt_path: Path | None = None,
        branch_name: str | None = None,
        conv_id: str | None = None,
        transcript: list[dict[str, Any]] | None = None,
        last_report: VerificationReport | None = None,
        proposal_override: Mapping[str, Any] | None = None,
        notify: bool = True,
        status: str = "failed",
    ) -> dict[str, Any] | None:
        if wt_path is not None or branch_name is not None:
            try:
                await asyncio.to_thread(
                    remove_worktree_and_branch,
                    self.repo_root,
                    worktree_path=wt_path,
                    branch_name=branch_name,
                    delete_branch=True,
                )
            except Exception:
                logger.warning("Failed cleaning up worktree for RSI #%d", run_id, exc_info=True)

        eff_status = status if status in ("failed", "cancelled") else "failed"
        update_kwargs: dict[str, Any] = {
            "status": eff_status,
            "agy_conversation_id": conv_id,
            "transcript": transcript if transcript else None,
            "worktree_path": None,
            "diff_stat": last_report.diff_stat if last_report is not None else None,
            "verification": last_report.to_dict() if last_report is not None else None,
            "error": err_msg,
            "now": self._now_utc(),
        }
        if proposal_override is not None:
            update_kwargs["proposal"] = dict(proposal_override)

        failed_row = await asyncio.to_thread(
            self.memory.update_rsi_run,
            run_id,
            **update_kwargs,
        )
        await self._log_activity(
            "rsi_build_failed",
            f"RSI #{run_id} failed during {stage} ({title}): {err_msg}",
            run_id=run_id,
        )
        if notify:
            bubble_exc = exc if isinstance(exc, Exception) else None
            self._notify_breakpoint_bubble(
                _format_failure_bubble(run_id=run_id, title=title, stage=stage, exc=bubble_exc),
                pose="chill",
            )
        return failed_row

    async def _preserve_paused_merge_run(
        self,
        *,
        run_id: int,
        title: str,
        err_msg: str,
        wt_path: Path | None,
        branch_name: str | None,
        conv_id: str | None,
        transcript: list[dict[str, Any]] | None,
    ) -> dict[str, Any] | None:
        """Keep a verified run's worktree and branch intact when shutdown interrupts its merge wait."""
        update_kwargs: dict[str, Any] = {
            "status": "ready_to_merge",
            "error": err_msg,
            "now": self._now_utc(),
        }
        if conv_id:
            update_kwargs["agy_conversation_id"] = conv_id
        if transcript:
            update_kwargs["transcript"] = transcript
        if wt_path is not None:
            update_kwargs["worktree_path"] = str(wt_path)
        if branch_name is not None:
            update_kwargs["branch_name"] = branch_name
        row = await asyncio.to_thread(self.memory.update_rsi_run, run_id, **update_kwargs)
        await self._log_activity(
            "rsi_merge_paused",
            f"RSI #{run_id} merge paused during shutdown ({title}); verified worktree preserved.",
            run_id=run_id,
        )
        return row

    async def _is_run_still_in_progress(self, run_id: int) -> dict[str, Any] | None:
        if self.memory is None or not hasattr(self.memory, "get_rsi_run"):
            return None
        try:
            row = await asyncio.to_thread(self.memory.get_rsi_run, run_id)
        except Exception:
            return None
        if row is not None and str(row.get("status", "")) in ("diagnosing", "planning", "building", "verifying"):
            return row
        return None

    async def stop(self, *, timeout_s: float = 5.0) -> None:
        """Cancel all active background RSI runs/campaigns and stop the merge queue cleanly."""
        if self.merge_queue is not None and hasattr(self.merge_queue, "stop"):
            try:
                await self.merge_queue.stop()
            except Exception:
                logger.debug("Failed stopping RSI merge queue", exc_info=True)

        camp_tasks = [t for t in self._active_campaigns.values() if not t.done()]
        for ct in camp_tasks:
            ct.cancel()
        if camp_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*camp_tasks, return_exceptions=True), timeout=max(0.5, float(timeout_s)))
            except TimeoutError:
                pass
        self._active_campaigns.clear()

        handles = list(self._active_runs.values())
        tasks_to_wait: list[asyncio.Task[Any]] = []
        for h in handles:
            if h.task is not None and not h.task.done():
                h.task.cancel()
                tasks_to_wait.append(h.task)
        if tasks_to_wait:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks_to_wait, return_exceptions=True), timeout=max(0.5, float(timeout_s)))
            except TimeoutError:
                logger.warning("Timed out waiting for cancelled RSI task(s) to stop")

        for h in handles:
            row = await self._is_run_still_in_progress(h.run_id)
            if row is not None:
                stage_name = "diagnosis" if str(row.get("status", "")) == "diagnosing" else str(row.get("status", "diagnosis"))
                proposal_override = {**h.placeholder, "status": "failed"} if stage_name == "diagnosis" else None
                try:
                    await self._finalize_failed_run(
                        run_id=h.run_id,
                        title=h.title or str(row.get("title") or f"RSI #{h.run_id}"),
                        stage=stage_name,
                        err_msg=f"CancelledError: RSI run cancelled during {stage_name}.",
                        wt_path=Path(row["worktree_path"]) if row.get("worktree_path") else None,
                        branch_name=row.get("branch_name"),
                        conv_id=row.get("agy_conversation_id"),
                        transcript=row.get("transcript") or None,
                        proposal_override=proposal_override,
                        notify=False,
                        status="failed",
                    )
                except Exception:
                    logger.warning("Failed finalizing cancelled RSI #%d during stop()", h.run_id, exc_info=True)

        self._active_runs.clear()

    async def cancel_active_run(self, run_id: int, *, timeout_s: float = 5.0) -> bool:
        """Cancel a specific currently running background RSI task by `run_id`."""
        rid = int(run_id)
        handle = self._active_runs.get(rid)
        if handle is None:
            return False
        task = handle.task
        eff_tid = handle.thread_id or "default"
        active_title = handle.title
        active_placeholder = dict(handle.placeholder)
        handle.cancel_requested = True

        if task is None or task.done():
            self._active_runs.pop(rid, None)
            return False
        self._cancel_requested_run_id = rid
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=max(0.5, float(timeout_s)))
        except TimeoutError:
            logger.warning("Timed out waiting for cancelled RSI #%d task to stop", rid)
        row = await self._is_run_still_in_progress(rid)
        if row is not None:
            stage_name = "diagnosis" if str(row.get("status", "")) == "diagnosing" else str(row.get("status", "diagnosis"))
            proposal_override = (
                {**active_placeholder, "status": "cancelled"}
                if stage_name == "diagnosis"
                else None
            )
            try:
                await self._finalize_failed_run(
                    run_id=rid,
                    title=active_title or str(row.get("title") or f"RSI #{rid}"),
                    stage=stage_name,
                    err_msg=f"CancelledError: RSI run cancelled during {stage_name}.",
                    wt_path=Path(row["worktree_path"]) if row.get("worktree_path") else None,
                    branch_name=row.get("branch_name"),
                    conv_id=row.get("agy_conversation_id"),
                    transcript=row.get("transcript") or None,
                    proposal_override=proposal_override,
                    notify=False,
                    status="cancelled",
                )
                self._emit_rsi_event(
                    "rsi.run.finished",
                    {
                        "run_id": rid,
                        "slug": str(row.get("slug") or ""),
                        "status": "cancelled",
                        "summary": "Cancelled by user",
                        "thread_id": eff_tid,
                    },
                )
            except Exception:
                logger.warning("Failed finalizing cancelled RSI #%d", rid, exc_info=True)
        self._active_runs.pop(rid, None)
        return True

    def _make_lossless_step_coalescer(
        self,
        *,
        run_id: int,
        slug: str,
        title: str,
        thread_id: str,
        wt_path_getter: Callable[[], Path | None],
        base_sha_getter: Callable[[], str | None],
    ) -> tuple[Callable[[AgyStepEvent], None], Callable[[], None]]:
        """100ms lossless event-driven coalescer: never drops tool transitions, batches thought/text deltas, triggers live diffs."""
        handle = self._active_runs.get(run_id)
        pending_thought: list[str] = []
        pending_text: list[str] = []
        flush_handle: list[asyncio.TimerHandle | None] = [None]
        last_diff_ts: list[float] = [0.0]
        bg_diff_tasks: set[asyncio.Task[Any]] = set()

        def _flush_deltas() -> None:
            if flush_handle[0] is not None:
                flush_handle[0].cancel()
                flush_handle[0] = None
            if not pending_thought and not pending_text:
                return
            thought_chunk = "".join(pending_thought)
            text_chunk = "".join(pending_text)
            pending_thought.clear()
            pending_text.clear()
            summary = sanitize_rsi_text(thought_chunk or text_chunk, max_len=200, single_line=True)
            step_dict: dict[str, Any] = {
                "step_type": "thought" if thought_chunk else "assistant",
                "state": "STREAMING",
                "summary": summary,
            }
            if thought_chunk:
                step_dict["thought_delta"] = thought_chunk
            if text_chunk:
                step_dict["text_delta"] = text_chunk
            if handle is not None and summary:
                handle.last_step_at = time.monotonic()
                handle.steps.append(step_dict)
            self._emit_rsi_event(
                "rsi.run.progress",
                {
                    "run_id": run_id,
                    "slug": slug,
                    "title": title,
                    "status": "building",
                    "phase": "building",
                    "summary": summary or f"Building {title}",
                    "step": step_dict,
                    "thread_id": thread_id,
                },
            )

        def _schedule_delta_flush() -> None:
            if flush_handle[0] is not None:
                return
            try:
                loop = asyncio.get_running_loop()
                flush_handle[0] = loop.call_later(_COALESCE_WINDOW_S, _flush_deltas)
            except RuntimeError:
                _flush_deltas()

        def _on_step(step_ev: AgyStepEvent) -> None:
            is_tool = bool(step_ev.tool_name) or step_ev.step_type.strip().lower() == "tool"
            if is_tool:
                _flush_deltas()
                step_dict = step_ev.to_dict()
                if handle is not None:
                    handle.last_step_at = time.monotonic()
                    handle.steps.append(step_dict)
                clean_summary = sanitize_rsi_text(step_ev.summary, max_len=220, single_line=True) or f"tool:{step_ev.tool_name}"
                self._emit_rsi_event(
                    "rsi.run.progress",
                    {
                        "run_id": run_id,
                        "slug": slug,
                        "title": title,
                        "status": "building",
                        "phase": "building",
                        "summary": clean_summary,
                        "step": step_dict,
                        "thread_id": thread_id,
                    },
                )
                if step_ev.is_file_mutation and step_ev.state.upper() in ("COMPLETED", "DONE", ""):
                    now_m = time.monotonic()
                    wt = wt_path_getter()
                    b_sha = base_sha_getter()
                    if wt is not None and b_sha and (now_m - last_diff_ts[0]) >= _DIFF_DEBOUNCE_S:
                        last_diff_ts[0] = now_m
                        try:
                            loop = asyncio.get_running_loop()
                            dt = loop.create_task(
                                self._emit_live_worktree_diff(
                                    run_id=run_id,
                                    slug=slug,
                                    title=title,
                                    wt_path=wt,
                                    base_sha=b_sha,
                                    thread_id=thread_id,
                                )
                            )
                            bg_diff_tasks.add(dt)
                            dt.add_done_callback(bg_diff_tasks.discard)
                        except RuntimeError:
                            pass
                return

            if step_ev.thought_delta or step_ev.text_delta:
                if step_ev.thought_delta:
                    pending_thought.append(step_ev.thought_delta)
                if step_ev.text_delta:
                    pending_text.append(step_ev.text_delta)
                _schedule_delta_flush()
            elif step_ev.summary:
                _flush_deltas()
                step_dict = step_ev.to_dict()
                if handle is not None:
                    handle.last_step_at = time.monotonic()
                    handle.steps.append(step_dict)
                self._emit_rsi_event(
                    "rsi.run.progress",
                    {
                        "run_id": run_id,
                        "slug": slug,
                        "title": title,
                        "status": "building",
                        "phase": "building",
                        "summary": sanitize_rsi_text(step_ev.summary, max_len=220, single_line=True),
                        "step": step_dict,
                        "thread_id": thread_id,
                    },
                )

        return _on_step, _flush_deltas

    async def start_campaign(
        self,
        *,
        goal: str | None = None,
        max_items: int = 5,
        trigger_source: str = "user_request",
        self_inspect_snapshot: Mapping[str, Any] | None = None,
        backlog_items: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        precomputed_proposals: list[RSIProposal] | tuple[RSIProposal, ...] = (),
        thread_id: str = "default",
    ) -> dict[str, Any]:
        """Scout 1..N distinct file-disjoint issues and execute them in parallel isolated worktrees."""
        now_utc = self._now_utc()
        allowed, reason = await self.check_budget_and_cooldown(
            trigger_source=trigger_source,
            now_utc=now_utc,
        )
        if not allowed:
            return {"ok": False, "error": reason}

        eff_tid = str(thread_id or "default").strip() or "default"
        eff_max = max(1, min(8, int(max_items)))
        clean_goal = sanitize_rsi_text(goal or "", max_len=240, single_line=True)

        pre_sha = ""
        try:
            sha_proc = await asyncio.to_thread(run_git_sync, self.repo_root, ["rev-parse", "HEAD"])
            if sha_proc.returncode == 0:
                pre_sha = (sha_proc.stdout or "").strip()
        except Exception:
            pass

        campaign = await asyncio.to_thread(
            self.memory.create_rsi_campaign,
            goal=clean_goal or "Autonomous multi-issue RSI campaign",
            trigger_source=trigger_source,
            requested_count=eff_max,
            pre_batch_sha=pre_sha or None,
            thread_id=eff_tid,
            status="scouting",
            now=now_utc,
        )
        cid = int(campaign["id"])
        self._emit_rsi_event(
            "rsi.campaign.started",
            {
                "campaign_id": cid,
                "goal": campaign["goal"],
                "requested_count": eff_max,
                "status": "scouting",
                "thread_id": eff_tid,
            },
        )

        async def _campaign_runner() -> dict[str, Any]:
            try:
                if precomputed_proposals:
                    proposals = [match_proposal_backlog_id(p, backlog_items) for p in list(precomputed_proposals)[:eff_max]]
                else:
                    proposals = await self.scout.discover_proposals(
                        goal=goal,
                        max_items=eff_max,
                        trigger_source=trigger_source,
                        self_inspect_snapshot=self_inspect_snapshot,
                        backlog_items=backlog_items,
                        now_utc=now_utc,
                    )
                if not proposals:
                    await asyncio.to_thread(
                        self.memory.update_rsi_campaign,
                        cid,
                        status="completed",
                        total_runs=0,
                        summary="No actionable upgrades discovered.",
                        now=self._now_utc(),
                    )
                    self._emit_rsi_event(
                        "rsi.campaign.finished",
                        {"campaign_id": cid, "status": "completed", "total_runs": 0, "merged_runs": 0, "failed_runs": 0, "thread_id": eff_tid},
                    )
                    return {"ok": True, "campaign_id": cid, "total_runs": 0, "merged_runs": 0, "failed_runs": 0}

                await asyncio.to_thread(
                    self.memory.update_rsi_campaign,
                    cid,
                    status="running",
                    total_runs=len(proposals),
                    summary=f"Running {len(proposals)} parallel file-disjoint worktree upgrade(s).",
                    now=self._now_utc(),
                )
                self._emit_rsi_event(
                    "rsi.campaign.progress",
                    {"campaign_id": cid, "status": "running", "total_runs": len(proposals), "thread_id": eff_tid},
                )

                coros = [
                    self.run_upgrade(
                        trigger_source=trigger_source,
                        user_goal=prop.problem_statement,
                        precomputed_proposal=prop,
                        campaign_id=cid,
                        backlog_id=prop.backlog_id,
                        thread_id=eff_tid,
                    )
                    for prop in proposals
                ]
                results = await asyncio.gather(*coros, return_exceptions=True)

                merged_cnt = 0
                ready_cnt = 0
                failed_cnt = 0
                for res in results:
                    if isinstance(res, dict) and res.get("merged"):
                        merged_cnt += 1
                    elif isinstance(res, dict) and res.get("status") == "ready_to_merge":
                        ready_cnt += 1
                    else:
                        failed_cnt += 1

                if failed_cnt == 0:
                    fin_status = "completed"
                elif merged_cnt > 0 or ready_cnt > 0:
                    fin_status = "partial"
                else:
                    fin_status = "failed"

                summary = (
                    f"Campaign #{cid}: {merged_cnt} merged, {ready_cnt} ready_to_merge, "
                    f"{failed_cnt} failed out of {len(proposals)}."
                )
                await asyncio.to_thread(
                    self.memory.update_rsi_campaign,
                    cid,
                    status=fin_status,
                    total_runs=len(proposals),
                    merged_runs=merged_cnt,
                    failed_runs=failed_cnt,
                    summary=summary,
                    now=self._now_utc(),
                )
                self._notify_breakpoint_bubble(summary, pose="hype" if merged_cnt > 0 else "copilot")
                self._emit_rsi_event(
                    "rsi.campaign.finished",
                    {
                        "campaign_id": cid,
                        "status": fin_status,
                        "total_runs": len(proposals),
                        "merged_runs": merged_cnt,
                        "failed_runs": failed_cnt,
                        "summary": summary,
                        "thread_id": eff_tid,
                    },
                )
                return {
                    "ok": fin_status in ("completed", "partial"),
                    "campaign_id": cid,
                    "status": fin_status,
                    "total_runs": len(proposals),
                    "merged_runs": merged_cnt,
                    "ready_runs": ready_cnt,
                    "failed_runs": failed_cnt,
                    "summary": summary,
                }
            except asyncio.CancelledError:
                await asyncio.to_thread(
                    self.memory.update_rsi_campaign,
                    cid,
                    status="cancelled",
                    summary="Campaign cancelled.",
                    now=self._now_utc(),
                )
                raise
            except Exception as exc:
                err_s = sanitize_rsi_text(f"{type(exc).__name__}: {exc}", max_len=400, single_line=True)
                await asyncio.to_thread(
                    self.memory.update_rsi_campaign,
                    cid,
                    status="failed",
                    summary=err_s,
                    now=self._now_utc(),
                )
                return {"ok": False, "campaign_id": cid, "status": "failed", "error": err_s}
            finally:
                self._active_campaigns.pop(cid, None)
                if self.merge_queue is not None and hasattr(self.merge_queue, "maybe_trigger_batched_restart"):
                    await self.merge_queue.maybe_trigger_batched_restart()

        self._active_campaigns[cid] = asyncio.create_task(_campaign_runner(), name=f"desktop_friend:rsi_campaign_{cid}")
        return {
            "ok": True,
            "queued": True,
            "campaign_id": cid,
            "status": "scouting",
            "requested_count": eff_max,
            "goal": campaign["goal"],
            "thread_id": eff_tid,
        }

    async def start_background_run(
        self,
        *,
        trigger_source: str = "user_request",
        user_goal: str | None = None,
        self_inspect_snapshot: Mapping[str, Any] | None = None,
        precomputed_proposal: RSIProposal | None = None,
        campaign_id: int | None = None,
        backlog_id: int | None = None,
        backlog_ids: Sequence[int] = (),
        thread_id: str = "default",
    ) -> dict[str, Any]:
        """Queue an asynchronous RSI run in the background."""
        if not self.has_capacity():
            return {
                "ok": False,
                "error": (
                    "An RSI upgrade run is already in progress."
                    if int(self.config.max_concurrent_runs) <= 1
                    else f"Maximum concurrent RSI runs ({self.config.max_concurrent_runs}) already in progress."
                ),
            }
        eff_tid = str(thread_id or "default").strip() or "default"
        self._starting_slots += 1
        try:
            now_utc = self._now_utc()
            allowed, reason = await self.check_budget_and_cooldown(
                trigger_source=trigger_source,
                now_utc=now_utc,
            )
            if not allowed:
                return {"ok": False, "error": reason}

            if precomputed_proposal is not None:
                init_slug = precomputed_proposal.slug
                init_title = precomputed_proposal.title
                init_proposal = precomputed_proposal.to_dict()
                if backlog_id is None:
                    backlog_id = precomputed_proposal.backlog_id
            else:
                init_slug, init_title, init_proposal = _build_initial_run_metadata(
                    trigger_source=trigger_source,
                    user_goal=user_goal,
                )
            run_row = await asyncio.to_thread(
                self.memory.create_rsi_run,
                slug=init_slug,
                title=init_title,
                trigger_source=trigger_source,
                proposal=init_proposal,
                status="diagnosing",
                campaign_id=campaign_id,
                thread_id=eff_tid,
                now=now_utc,
            )
            run_id = int(run_row["id"])
            eff_bids = tuple(dict.fromkeys(int(x) for x in (backlog_ids or ()) if x is not None and int(x) > 0))
            if not eff_bids and precomputed_proposal is not None and precomputed_proposal.backlog_ids:
                eff_bids = tuple(precomputed_proposal.backlog_ids)
            if not eff_bids and backlog_id is not None and int(backlog_id) > 0:
                eff_bids = (int(backlog_id),)
            init_bmeta = (
                dict(precomputed_proposal.bundle)
                if (precomputed_proposal is not None and isinstance(precomputed_proposal.bundle, Mapping))
                else None
            )
            handle = _ActiveRunHandle(
                run_id=run_id,
                title=init_title,
                slug=init_slug,
                placeholder=dict(init_proposal),
                thread_id=eff_tid,
                stage="diagnosing",
                campaign_id=campaign_id,
                backlog_id=backlog_id,
                backlog_ids=eff_bids,
                bundle_meta=init_bmeta,
                files_in_scope=tuple(precomputed_proposal.files_in_scope) if precomputed_proposal is not None else (),
            )
            self._active_runs[run_id] = handle
            self._emit_rsi_event(
                "rsi.run.started",
                {
                    "run_id": run_id,
                    "slug": init_slug,
                    "title": init_title,
                    "status": "diagnosing",
                    "phase": "diagnosing",
                    "summary": init_title,
                    "campaign_id": campaign_id,
                    "thread_id": eff_tid,
                },
            )

            async def _runner() -> dict[str, Any]:
                try:
                    return await self.run_upgrade(
                        trigger_source=trigger_source,
                        user_goal=user_goal,
                        self_inspect_snapshot=self_inspect_snapshot,
                        existing_run_id=run_id,
                        initial_title=init_title,
                        initial_placeholder=init_proposal,
                        precomputed_proposal=precomputed_proposal,
                        campaign_id=campaign_id,
                        backlog_id=backlog_id,
                        backlog_ids=eff_bids,
                        started_at_utc=now_utc,
                        thread_id=eff_tid,
                        started_event_emitted=True,
                    )
                except asyncio.CancelledError:
                    row = await self._is_run_still_in_progress(run_id)
                    if row is not None:
                        is_user_cancel = handle.cancel_requested or self._cancel_requested_run_id == run_id
                        eff_db_status = "cancelled" if is_user_cancel else "failed"
                        eff_stage = str(row.get("status") or "diagnosis")
                        try:
                            await asyncio.shield(
                                self._finalize_failed_run(
                                    run_id=run_id,
                                    title=init_title,
                                    stage=eff_stage,
                                    err_msg="CancelledError: RSI run cancelled before completion.",
                                    wt_path=Path(row["worktree_path"]) if row.get("worktree_path") else None,
                                    branch_name=row.get("branch_name"),
                                    conv_id=row.get("agy_conversation_id"),
                                    transcript=row.get("transcript") or None,
                                    proposal_override={**init_proposal, "status": eff_db_status},
                                    notify=False,
                                    status=eff_db_status,
                                )
                            )
                        except BaseException:
                            logger.warning("Failed finalizing cancelled RSI #%d", run_id, exc_info=True)
                        self._emit_rsi_event(
                            "rsi.run.finished",
                            {
                                "run_id": run_id,
                                "slug": init_slug,
                                "status": "cancelled",
                                "summary": "Cancelled by user",
                                "thread_id": eff_tid,
                            },
                        )
                    raise
                except Exception as exc:
                    err_msg = sanitize_rsi_text(f"{type(exc).__name__}: {exc}", max_len=600)
                    logger.warning("Background RSI run #%d failed unexpectedly: %s", run_id, err_msg)
                    row = await self._is_run_still_in_progress(run_id)
                    failed_row: dict[str, Any] | None = None
                    if row is not None:
                        failed_row = await self._finalize_failed_run(
                            run_id=run_id,
                            title=init_title,
                            stage="diagnosis",
                            err_msg=err_msg,
                            exc=exc,
                            proposal_override={**init_proposal, "status": "failed"},
                        )
                        self._emit_rsi_event(
                            "rsi.run.finished",
                            {
                                "run_id": run_id,
                                "slug": init_slug,
                                "status": "failed",
                                "summary": err_msg,
                                "thread_id": eff_tid,
                            },
                        )
                    return {
                        "ok": False,
                        "run_id": run_id,
                        "status": "failed",
                        "error": err_msg,
                        "run": failed_row,
                    }
                finally:
                    if self._cancel_requested_run_id == run_id:
                        self._cancel_requested_run_id = None
                    self._active_runs.pop(run_id, None)

            handle.task = asyncio.create_task(_runner(), name=f"desktop_friend:rsi_run_{run_id}")
        finally:
            self._starting_slots = max(0, self._starting_slots - 1)

        return {
            "ok": True,
            "queued": True,
            "run_id": run_id,
            "campaign_id": campaign_id,
            "slug": init_slug,
            "title": init_title,
            "status": "diagnosing",
            "trigger_source": trigger_source,
            "thread_id": eff_tid,
            "goal": sanitize_rsi_text(user_goal or init_title or "", max_len=160, single_line=True) or "(self-diagnosis)",
        }

    async def run_upgrade(
        self,
        *,
        trigger_source: str = "user_request",
        user_goal: str | None = None,
        self_inspect_snapshot: Mapping[str, Any] | None = None,
        existing_run_id: int | None = None,
        initial_title: str | None = None,
        initial_placeholder: Mapping[str, Any] | None = None,
        precomputed_proposal: RSIProposal | None = None,
        campaign_id: int | None = None,
        backlog_id: int | None = None,
        backlog_ids: Sequence[int] = (),
        started_at_utc: datetime | None = None,
        thread_id: str = "default",
        started_event_emitted: bool = False,
    ) -> dict[str, Any]:
        """Execute one isolated-worktree AGY-Unified RSI cycle end-to-end."""
        eff_tid = str(thread_id or "default").strip() or "default"
        async with self._get_concurrency_semaphore():
            if precomputed_proposal is not None:
                init_slug = precomputed_proposal.slug
                init_title = precomputed_proposal.title
                init_proposal = precomputed_proposal.to_dict()
                if backlog_id is None:
                    backlog_id = precomputed_proposal.backlog_id
            else:
                init_slug, init_title, init_proposal = _build_initial_run_metadata(
                    trigger_source=trigger_source,
                    user_goal=user_goal,
                )
            placeholder_proposal = dict(initial_placeholder) if initial_placeholder is not None else dict(init_proposal)
            if existing_run_id is None:
                now_utc = self._now_utc()
                allowed, reason = await self.check_budget_and_cooldown(
                    trigger_source=trigger_source,
                    now_utc=now_utc,
                )
                if not allowed:
                    return {"ok": False, "skipped": True, "error": reason}

                run_row = await asyncio.to_thread(
                    self.memory.create_rsi_run,
                    slug=init_slug,
                    title=init_title,
                    trigger_source=trigger_source,
                    proposal=placeholder_proposal,
                    status="diagnosing",
                    campaign_id=campaign_id,
                    thread_id=eff_tid,
                    now=now_utc,
                )
                run_id = int(run_row["id"])
                run_title = init_title
            else:
                now_utc = started_at_utc or self._now_utc()
                run_id = int(existing_run_id)
                run_title = initial_title or init_title

            eff_backlog_ids = tuple(dict.fromkeys(int(x) for x in (backlog_ids or ()) if x is not None and int(x) > 0))
            if not eff_backlog_ids and precomputed_proposal is not None and precomputed_proposal.backlog_ids:
                eff_backlog_ids = tuple(precomputed_proposal.backlog_ids)
            if not eff_backlog_ids and backlog_id is not None and int(backlog_id) > 0:
                eff_backlog_ids = (int(backlog_id),)
            eff_merged_bids: list[int] = list(eff_backlog_ids)
            requeued_bids: list[int] = []

            owns_handle = run_id not in self._active_runs
            if owns_handle:
                self._active_runs[run_id] = _ActiveRunHandle(
                    run_id=run_id,
                    title=run_title,
                    slug=init_slug,
                    placeholder=dict(placeholder_proposal),
                    thread_id=eff_tid,
                    stage="diagnosis",
                    campaign_id=campaign_id,
                    backlog_id=backlog_id,
                    backlog_ids=eff_backlog_ids,
                    bundle_meta=(
                        dict(precomputed_proposal.bundle)
                        if (precomputed_proposal is not None and isinstance(precomputed_proposal.bundle, Mapping))
                        else None
                    ),
                    files_in_scope=tuple(precomputed_proposal.files_in_scope) if precomputed_proposal is not None else (),
                )
            self._set_run_stage(run_id, "diagnosis")
            stage = "diagnosis"
            has_full_proposal = precomputed_proposal is not None
            run_started_emitted = bool(started_event_emitted)
            rsi_slug = init_slug
            rsi_finish_status = "failed"
            rsi_finish_summary = ""
            wt_path: Path | None = None
            branch_name: str | None = None
            base_sha: str | None = None
            transcript: list[dict[str, Any]] = []
            conv_id: str | None = None
            active_session: Any = None
            last_report: VerificationReport | None = None
            builder_backend = "agy"

            try:
                forbidden_reason = detect_forbidden_goal_target(user_goal)
                if forbidden_reason is not None:
                    raise ProposalRejectedError(forbidden_reason)

                eff_precomputed = precomputed_proposal
                if eff_precomputed is None and self._has_custom_analyzer and hasattr(self.analyzer, "propose"):
                    eff_precomputed = await self.analyzer.propose(
                        trigger_source=trigger_source,
                        user_goal=user_goal,
                        self_inspect_snapshot=self_inspect_snapshot,
                        now_utc=now_utc,
                    )
                    if eff_precomputed is None:
                        reason = sanitize_rsi_text(
                            getattr(self.analyzer, "last_no_upgrade_reason", "") or "No actionable upgrade needed.",
                            max_len=400,
                            single_line=True,
                        )
                        if str(trigger_source or "").strip().lower() == "self_diagnosis" and hasattr(self.memory, "delete_rsi_run"):
                            await asyncio.to_thread(self.memory.delete_rsi_run, run_id)
                            return {"ok": True, "no_upgrade_needed": True, "reason": reason}
                        updated_row = await asyncio.to_thread(
                            self.memory.update_rsi_run,
                            run_id,
                            status="failed",
                            proposal={**placeholder_proposal, "status": "no_upgrade_needed", "no_upgrade_needed": True, "reason": reason},
                            error=f"No upgrade needed: {reason}",
                            now=self._now_utc(),
                        )
                        return {"ok": True, "no_upgrade_needed": True, "run_id": run_id, "reason": reason, "run": updated_row}

                telem_snapshot: dict[str, Any] | None = None
                if eff_precomputed is None and not (user_goal and str(user_goal).strip()):
                    telem_snapshot = await self.analyzer._collect_telemetry(
                        self_inspect_snapshot=self_inspect_snapshot,
                        now_utc=now_utc,
                    )

                # 2. Create isolated secret-free worktree
                stage = "worktree"
                self._set_run_stage(run_id, "worktree")
                rsi_slug = eff_precomputed.slug if eff_precomputed is not None else init_slug
                if eff_precomputed is not None:
                    run_title = eff_precomputed.title
                if not run_started_emitted:
                    run_started_emitted = True
                    self._emit_rsi_event(
                        "rsi.run.started",
                        {
                            "run_id": run_id,
                            "slug": rsi_slug,
                            "title": run_title,
                            "status": "building",
                            "phase": "worktree",
                            "summary": run_title,
                            "campaign_id": campaign_id,
                            "thread_id": eff_tid,
                        },
                    )
                else:
                    self._emit_rsi_event(
                        "rsi.run.progress",
                        {
                            "run_id": run_id,
                            "slug": rsi_slug,
                            "title": run_title,
                            "status": "building",
                            "phase": "worktree",
                            "summary": f"Preparing worktree for {run_title}",
                            "campaign_id": campaign_id,
                            "thread_id": eff_tid,
                        },
                    )
                wt_path, branch_name, base_sha = await asyncio.to_thread(
                    self._create_worktree_sync,
                    slug=rsi_slug,
                    run_id=run_id,
                )
                await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    run_id,
                    status="building",
                    worktree_path=str(wt_path),
                    branch_name=branch_name,
                    base_sha=base_sha,
                    builder_backend="agy",
                    now=self._now_utc(),
                )
                self._emit_rsi_event(
                    "rsi.run.progress",
                    {
                        "run_id": run_id,
                        "slug": rsi_slug,
                        "title": run_title,
                        "status": "building",
                        "phase": "building",
                        "summary": f"Planning, building & testing {run_title}",
                        "campaign_id": campaign_id,
                        "thread_id": eff_tid,
                    },
                )

                # 3. Continuous AGY-Unified build session (kept open across verification for zero-cold-start self-repair!)
                stage = "building"
                self._set_run_stage(run_id, "building")
                athena_contract = await asyncio.to_thread(
                    compile_athena_contract,
                    self.repo_root,
                    eff_precomputed,
                )
                unified_prompt = _build_unified_agy_prompt(
                    user_goal=user_goal,
                    proposal=eff_precomputed,
                    trigger_source=trigger_source,
                    telemetry=telem_snapshot,
                    athena_contract=athena_contract,
                    base_sha=base_sha,
                )
                self._append_transcript(transcript, "system", "unified_request", unified_prompt)

                step_cb, flush_steps = self._make_lossless_step_coalescer(
                    run_id=run_id,
                    slug=rsi_slug,
                    title=run_title,
                    thread_id=eff_tid,
                    wt_path_getter=lambda: wt_path,
                    base_sha_getter=lambda: base_sha,
                )

                async def _enter_sess(sess_obj: Any) -> Any:
                    if hasattr(sess_obj, "start") and callable(sess_obj.start):
                        await sess_obj.start()
                        return sess_obj
                    if hasattr(sess_obj, "__aenter__") and callable(sess_obj.__aenter__):
                        entered = await sess_obj.__aenter__()
                        return entered if entered is not None else sess_obj
                    return sess_obj

                async def _close_sess(sess_obj: Any, *, force: bool = False) -> None:
                    if sess_obj is None:
                        return
                    if hasattr(sess_obj, "close") and callable(sess_obj.close):
                        try:
                            await sess_obj.close(force=force)
                        except TypeError:
                            await sess_obj.close()
                        return
                    if hasattr(sess_obj, "__aexit__") and callable(sess_obj.__aexit__):
                        await sess_obj.__aexit__(None, None, None)

                async def _open_and_build(sess_obj: Any, backend_name: str) -> Any:
                    nonlocal conv_id, active_session, builder_backend
                    builder_backend = backend_name
                    h_cur = self._active_runs.get(run_id)
                    if h_cur is not None:
                        h_cur.builder_backend = backend_name
                    active_session = await _enter_sess(sess_obj)
                    res = await active_session.send_turn(unified_prompt, on_step=step_cb)
                    flush_steps()
                    conv_id = res.conversation_id or getattr(active_session, "conversation_id", None)
                    if res.status != "success":
                        await _close_sess(active_session, force=True)
                        active_session = None
                        raise AgyError(res.error or f"{backend_name} returned status={res.status!r} during build")
                    self._append_transcript(transcript, backend_name, "build_result", res.response)
                    return res

                try:
                    agy_sess = self._create_agy_session(cwd=wt_path, conversation_id=None, mode="auto")
                    build_res = await _open_and_build(agy_sess, "agy")
                except (AgyNotFoundError, AgyAuthError, AgyQuotaExhaustedError) as agy_exc:
                    if active_session is not None:
                        try:
                            await _close_sess(active_session, force=True)
                        except Exception:
                            pass
                        active_session = None
                    if self._can_use_native_fallback():
                        logger.warning(
                            "RSI #%d agy unavailable (%s); falling back to NativeWorktreeBuilder",
                            run_id,
                            agy_exc,
                        )
                        self._append_transcript(
                            transcript,
                            "system",
                            "native_fallback",
                            f"agy unavailable ({agy_exc}); switched to NativeWorktreeBuilder.",
                        )
                        native_sess = self._create_native_builder(cwd=wt_path, conversation_id=None)
                        build_res = await _open_and_build(native_sess, "native")
                    else:
                        raise

                parsed_out = extract_json_dict(str(build_res.response or ""))
                if isinstance(parsed_out, Mapping):
                    if bool(parsed_out.get("refused_safety", False)):
                        await active_session.close(force=False)
                        active_session = None
                        refuse_msg = sanitize_rsi_text(
                            parsed_out.get("reason") or "Blocked by Root-of-Trust boundaries.",
                            max_len=300,
                            single_line=True,
                        )
                        raise ProposalRejectedError(refuse_msg)
                    if bool(parsed_out.get("no_upgrade_needed", False)):
                        st_check = await asyncio.to_thread(run_git_sync, wt_path, ["status", "--porcelain"])
                        has_wt_edits = bool(st_check.returncode == 0 and (st_check.stdout or "").strip())
                        if not has_wt_edits:
                            await active_session.close(force=False)
                            active_session = None
                            await asyncio.to_thread(
                                remove_worktree_and_branch,
                                self.repo_root,
                                worktree_path=wt_path,
                                branch_name=branch_name,
                                delete_branch=True,
                            )
                            wt_path = None
                            branch_name = None
                            reason = (
                                sanitize_rsi_text(parsed_out.get("reason") or "", max_len=400, single_line=True)
                                or "No actionable upgrade needed."
                            )
                            src_norm = str(trigger_source or "user_request").strip().lower()
                            if src_norm == "self_diagnosis" and hasattr(self.memory, "delete_rsi_run"):
                                await asyncio.to_thread(self.memory.delete_rsi_run, run_id)
                                rsi_finish_status = "failed"
                                rsi_finish_summary = reason
                                return {"ok": True, "no_upgrade_needed": True, "reason": reason}
                            updated_row = await asyncio.to_thread(
                                self.memory.update_rsi_run,
                                run_id,
                                status="failed",
                                worktree_path=None,
                                agy_conversation_id=conv_id,
                                transcript=transcript,
                                proposal={
                                    **placeholder_proposal,
                                    "status": "no_upgrade_needed",
                                    "no_upgrade_needed": True,
                                    "reason": reason,
                                },
                                error=f"No upgrade needed: {reason}",
                                now=self._now_utc(),
                            )
                            rsi_finish_status = "failed"
                            rsi_finish_summary = f"No upgrade needed: {reason}"
                            return {
                                "ok": True,
                                "no_upgrade_needed": True,
                                "run_id": run_id,
                                "reason": reason,
                                "run": updated_row,
                            }

                if eff_precomputed is not None:
                    proposal = eff_precomputed
                else:
                    parsed_title = (
                        sanitize_rsi_text(parsed_out.get("title", ""), max_len=140, single_line=True)
                        if isinstance(parsed_out, Mapping)
                        else ""
                    ) or run_title
                    parsed_slug = normalize_slug(
                        str(parsed_out.get("slug", "") if isinstance(parsed_out, Mapping) else "") or parsed_title,
                        fallback=init_slug,
                    )
                    parsed_summary = (
                        sanitize_rsi_text(parsed_out.get("summary", ""), max_len=4000)
                        if isinstance(parsed_out, Mapping)
                        else sanitize_rsi_text(build_res.response, max_len=4000)
                    ) or parsed_title
                    raw_cf = parsed_out.get("changed_files", ()) if isinstance(parsed_out, Mapping) else ()
                    cf_tuple = (
                        tuple(str(x).strip() for x in raw_cf if str(x).strip())[:30]
                        if isinstance(raw_cf, list)
                        else ()
                    )
                    proposal = RSIProposal(
                        slug=parsed_slug,
                        title=parsed_title,
                        problem_statement=sanitize_rsi_text(user_goal or parsed_title, max_len=4000),
                        user_value=parsed_summary[:400],
                        proposed_architecture=parsed_summary,
                        files_in_scope=cf_tuple,
                        acceptance_criteria=("Fast targeted verification passes.",),
                        touches_overlay=any(f.replace("\\", "/").lower() == "ui/overlay.py" for f in cf_tuple),
                        backlog_id=backlog_id,
                    )

                run_title = proposal.title
                rsi_slug = proposal.slug
                has_full_proposal = True
                await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    run_id,
                    slug=proposal.slug,
                    title=proposal.title,
                    proposal=proposal.to_dict(),
                    agy_conversation_id=conv_id,
                    transcript=transcript,
                    builder_backend=builder_backend,
                    now=self._now_utc(),
                )
                await self._log_activity("rsi_proposed", f"RSI #{run_id} built via {builder_backend}: {proposal.title}", run_id=run_id)
                _h_prop = self._active_runs.get(run_id)
                if _h_prop is not None:
                    _h_prop.files_in_scope = tuple(proposal.files_in_scope)
                    if backlog_id is not None:
                        _h_prop.backlog_id = backlog_id

                # 4. Independent Python Verification Gate (+ warm-session self-repair loop!)
                stage = "verification"
                self._set_run_stage(run_id, "verification")
                await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    run_id,
                    status="verifying",
                    agy_conversation_id=conv_id,
                    transcript=transcript,
                    now=self._now_utc(),
                )
                self._emit_rsi_event(
                    "rsi.run.progress",
                    {
                        "run_id": run_id,
                        "slug": rsi_slug,
                        "title": proposal.title,
                        "status": "verifying",
                        "phase": "verifying",
                        "summary": f"Verifying {proposal.title}",
                        "campaign_id": campaign_id,
                        "thread_id": eff_tid,
                    },
                )
                assert base_sha is not None
                src_norm = str(trigger_source or "user_request").strip().lower()
                should_auto_land = (
                    (src_norm == "user_request" and bool(getattr(self.config, "land_user_requests_on_target_branch", True)))
                    or (
                        src_norm in ("self_diagnosis", "grand_architect_conveyor")
                        and bool(getattr(self.config, "land_autonomous_runs_on_target_branch", True))
                    )
                )
                use_merge_queue = bool(should_auto_land and self.merge_queue is not None)
                verify_fn = (
                    self.verifier.verify_fast
                    if hasattr(self.verifier, "verify_fast")
                    else self.verifier.verify
                )
                last_report = await verify_fn(wt_path, base_ref=base_sha)
                last_pr_verdict: Any = None

                async def _maybe_run_athena_pr_review(
                    *,
                    prior_verdict: Any = None,
                    proposal_override: RSIProposal | None = None,
                    bundle_size_override: int | None = None,
                ) -> Any:
                    if self.pr_reviewer is None or not getattr(getattr(self.pr_reviewer, "config", None), "enabled", True):
                        return None
                    tgt_prop = proposal_override or proposal
                    self._set_run_stage(run_id, "pr_review")
                    self._emit_rsi_event(
                        "rsi.run.progress",
                        {
                            "run_id": run_id,
                            "slug": rsi_slug,
                            "title": tgt_prop.title,
                            "status": "verifying",
                            "phase": "pr_review",
                            "summary": f"Athena reviewing PR diff for {tgt_prop.title}",
                            "campaign_id": campaign_id,
                            "thread_id": eff_tid,
                        },
                    )
                    review_kwargs: dict[str, Any] = {
                        "base_ref": base_sha,
                        "run_id": run_id,
                        "proposal": tgt_prop,
                    }
                    try:
                        sig = inspect.signature(self.pr_reviewer.review_worktree)
                        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                        if prior_verdict is not None and (has_varkw or "prior_verdict" in sig.parameters):
                            review_kwargs["prior_verdict"] = prior_verdict
                        if bundle_size_override is not None and (has_varkw or "bundle_size" in sig.parameters):
                            review_kwargs["bundle_size"] = bundle_size_override
                    except (TypeError, ValueError):
                        pass
                    return await self.pr_reviewer.review_worktree(wt_path, **review_kwargs)

                if last_report.all_passed:
                    last_pr_verdict = await _maybe_run_athena_pr_review()

                raw_repair_turns = int(self.config.max_repair_turns)
                eff_max_repair_turns = 2 if raw_repair_turns < 0 else min(4, max(0, raw_repair_turns))
                repair_attempts = 0
                while (
                    not last_report.all_passed
                    or (last_pr_verdict is not None and not getattr(last_pr_verdict, "approved", True))
                ) and repair_attempts < eff_max_repair_turns:
                    repair_attempts += 1
                    is_pr_repair = bool(last_report.all_passed and last_pr_verdict is not None and not getattr(last_pr_verdict, "approved", True))
                    prev_pr_verdict = last_pr_verdict if is_pr_repair else None
                    self._set_run_stage(run_id, f"repair_{repair_attempts}")
                    self._emit_rsi_event(
                        "rsi.run.progress",
                        {
                            "run_id": run_id,
                            "slug": rsi_slug,
                            "title": proposal.title,
                            "status": "building",
                            "phase": f"repair_{repair_attempts}",
                            "summary": (
                                f"Athena PR review repair {repair_attempts}/{eff_max_repair_turns} for {proposal.title}"
                                if is_pr_repair
                                else f"Self-repair attempt {repair_attempts}/{eff_max_repair_turns} for {proposal.title}"
                            ),
                            "campaign_id": campaign_id,
                            "thread_id": eff_tid,
                        },
                    )
                    if is_pr_repair:
                        from core.rsi.athena.pr_reviewer import build_athena_review_repair_prompt

                        repair_prompt = build_athena_review_repair_prompt(last_pr_verdict, base_ref=base_sha)
                    else:
                        repair_prompt = _build_repair_prompt(last_report)
                    self._append_transcript(transcript, "system", f"repair_request_{repair_attempts}", repair_prompt)
                    try:
                        if active_session is None or not getattr(active_session, "is_running", True):
                            if builder_backend == "native":
                                active_session = self._create_native_builder(cwd=wt_path, conversation_id=conv_id)
                            else:
                                active_session = self._create_agy_session(cwd=wt_path, conversation_id=conv_id, mode="auto")
                            active_session = await _enter_sess(active_session)
                        rep_res = await active_session.send_turn(repair_prompt, on_step=step_cb)
                        flush_steps()
                        conv_id = rep_res.conversation_id or conv_id or getattr(active_session, "conversation_id", None)
                        if rep_res.status != "success":
                            raise AgyError(rep_res.error or f"{builder_backend} returned status={rep_res.status!r} during repair")
                        self._append_transcript(transcript, builder_backend, f"repair_result_{repair_attempts}", rep_res.response)
                    except (AgyNotFoundError, AgyAuthError, AgyQuotaExhaustedError, AgyError):
                        if active_session is not None:
                            try:
                                await _close_sess(active_session, force=True)
                            except Exception:
                                pass
                            active_session = None
                        if builder_backend != "native" and self._can_use_native_fallback():
                            builder_backend = "native"
                            active_session = await _enter_sess(self._create_native_builder(cwd=wt_path, conversation_id=None))
                            rep_res = await active_session.send_turn(repair_prompt, on_step=step_cb)
                            flush_steps()
                            if rep_res.status != "success":
                                raise AgyError(rep_res.error or "native repair failed")
                            self._append_transcript(transcript, "native", f"repair_result_{repair_attempts}", rep_res.response)
                        else:
                            raise
                    last_report = await verify_fn(wt_path, base_ref=base_sha)
                    last_pr_verdict = (
                        await _maybe_run_athena_pr_review(prior_verdict=prev_pr_verdict)
                        if last_report.all_passed
                        else None
                    )

                if active_session is not None:
                    await _close_sess(active_session, force=False)
                    if getattr(active_session, "last_exit_code", None) == 3:
                        raise AgyQuotaExhaustedError("agy CLI quota exhausted (exit code 3).")
                    active_session = None

                if not last_report.all_passed or (
                    last_pr_verdict is not None and not getattr(last_pr_verdict, "approved", True)
                ):
                    if proposal.bundle_size >= 2 and wt_path is not None and base_sha:
                        from core.rsi.athena.ratchet_salvage import (
                            persist_salvaged_ratchet_result,
                            salvage_green_ratchet_prefix,
                        )

                        self._set_run_stage(run_id, "ratchet_salvage")
                        salvage_res = await salvage_green_ratchet_prefix(
                            wt_path,
                            base_sha=base_sha,
                            proposal=proposal,
                            verify_fn=lambda p_wt, b_ref: verify_fn(p_wt, base_ref=b_ref),
                            review_fn=lambda _p_wt, s_prop, k_sz: _maybe_run_athena_pr_review(
                                proposal_override=s_prop,
                                bundle_size_override=k_sz,
                            ),
                            relink_fn=lambda p_wt: self._link_worktree_node_modules(self.repo_root, p_wt),
                        )
                        if salvage_res.get("salvaged"):
                            proposal, last_report, last_pr_verdict = (
                                salvage_res["proposal"],
                                salvage_res["report"],
                                salvage_res["verdict"],
                            )
                            run_title = proposal.title
                            eff_merged_bids, requeued_bids = await persist_salvaged_ratchet_result(
                                memory=self.memory,
                                run_id=run_id,
                                salvage_res=salvage_res,
                                now_utc=self._now_utc(),
                                log_activity_fn=self._log_activity,
                            )
                            backlog_id = eff_merged_bids[0] if eff_merged_bids else backlog_id
                            if _h_prop is not None and isinstance(proposal.bundle, Mapping):
                                _h_prop.bundle_meta = dict(proposal.bundle)

                if not last_report.all_passed:
                    raise RuntimeError(f"Verification failed: {last_report.summary}")
                if last_pr_verdict is not None and not getattr(last_pr_verdict, "approved", True):
                    raise RuntimeError(
                        f"Athena PR Review rejected ({getattr(last_pr_verdict, 'overall_score', 0.0):.1f}/10): "
                        f"{getattr(last_pr_verdict, 'summary', 'REQUEST_CHANGES')}"
                    )

                if isinstance(proposal.bundle, Mapping) and proposal.bundle.get("salvaged_count") is None:
                    from core.rsi.athena.ratchet_salvage import inspect_worktree_ratchet_state

                    done_bmeta = await asyncio.to_thread(
                        inspect_worktree_ratchet_state, wt_path, base_sha, proposal.bundle, finished_status="merged"
                    )
                    if done_bmeta is not None:
                        proposal = replace(proposal, bundle=done_bmeta)
                        if _h_prop is not None:
                            _h_prop.bundle_meta = done_bmeta

                await self._emit_live_worktree_diff(
                    run_id=run_id,
                    slug=rsi_slug,
                    title=proposal.title,
                    wt_path=wt_path,
                    base_sha=base_sha,
                    thread_id=eff_tid,
                )

                # 5. Commit verified changes onto rsi/<slug> inside the worktree
                stage = "commit"
                self._set_run_stage(run_id, "commit")
                diff_stat = await asyncio.to_thread(
                    self._commit_worktree_changes_sync,
                    wt_path,
                    run_id=run_id,
                    proposal=proposal,
                    base_sha=base_sha,
                )
                final_stat = diff_stat or last_report.diff_stat
                verif_payload = last_report.to_dict()
                if last_pr_verdict is not None and hasattr(last_pr_verdict, "to_dict"):
                    verif_payload["athena_review"] = last_pr_verdict.to_dict()
                updated = await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    run_id,
                    title=proposal.title,
                    proposal=proposal.to_dict(),
                    status="ready_to_merge",
                    agy_conversation_id=conv_id,
                    transcript=transcript,
                    diff_stat=final_stat,
                    verification=verif_payload,
                    builder_backend=builder_backend,
                    error=None,
                    now=self._now_utc(),
                )
                await self._log_activity(
                    "rsi_ready_to_merge",
                    f"RSI #{run_id} verified and ready: {proposal.title} ({last_report.summary})",
                    run_id=run_id,
                )

                # 6a. Parallel Serialized Local Merge Queue
                if use_merge_queue:
                    stage = "merge_queue"
                    self._set_run_stage(run_id, "queued_for_merge")
                    assert branch_name is not None
                    mq_kwargs: dict[str, Any] = {
                        "run_id": run_id, "wt_path": wt_path, "branch_name": branch_name, "base_sha": base_sha,
                        "title": proposal.title, "slug": proposal.slug, "thread_id": eff_tid, "campaign_id": campaign_id,
                        "backlog_id": eff_merged_bids[0] if eff_merged_bids else backlog_id, "conv_id": conv_id,
                    }
                    try:
                        mq_params = inspect.signature(self.merge_queue.enqueue).parameters
                        mq_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in mq_params.values())
                        if mq_varkw or "backlog_ids" in mq_params:
                            mq_kwargs["backlog_ids"] = eff_merged_bids
                        if mq_varkw or "merge_credit" in mq_params:
                            mq_kwargs["merge_credit"] = max(1, len(eff_merged_bids) or proposal.bundle_size)
                    except (TypeError, ValueError):
                        pass
                    mq_res = await self.merge_queue.enqueue(**mq_kwargs)
                    updated = await asyncio.to_thread(self.memory.get_rsi_run, run_id) or updated
                    if mq_res.get("merged"):
                        target_br = str(self.config.target_branch or "main")
                        rsi_finish_status = "merged"
                        rsi_finish_summary = f"Verified & merged locally onto {target_br}: {proposal.title}"
                        return {
                            "ok": True,
                            "run_id": run_id,
                            "status": "merged",
                            "merged": True,
                            "builder_backend": builder_backend,
                            "merge_result": mq_res.get("merge_result"),
                            "run": updated,
                        }
                    mq_err = str(mq_res.get("error") or "Merge queue paused.")
                    mq_st = str(mq_res.get("status") or "ready_to_merge")
                    rsi_finish_status = mq_st
                    rsi_finish_summary = mq_err
                    return {
                        "ok": mq_st == "ready_to_merge",
                        "run_id": run_id,
                        "status": mq_st,
                        "merged": False,
                        "merge_error": mq_err,
                        "builder_backend": builder_backend,
                        "run": updated,
                    }

                # 6b. Direct single-run auto-land when deployer is set without merge_queue
                if should_auto_land and self.deployer is not None:
                    stage = "merge"
                    self._set_run_stage(run_id, "merge")
                    try:
                        merge_res = await self.deployer.merge_and_activate(run_id)
                    except Exception as merge_exc:
                        err_text = sanitize_rsi_text(str(merge_exc), max_len=240, single_line=True)
                        logger.warning("RSI #%d verified but auto-merge failed: %s", run_id, err_text)
                        self._notify_breakpoint_bubble(
                            f"RSI #{run_id} verified ({proposal.title}), but auto-merge paused ({err_text}).",
                            pose="copilot",
                        )
                        rsi_finish_status = "ready_to_merge"
                        rsi_finish_summary = f"Verified ({proposal.title}), auto-merge paused: {err_text}"
                        return {
                            "ok": True,
                            "run_id": run_id,
                            "status": "ready_to_merge",
                            "merged": False,
                            "merge_error": err_text,
                            "run": updated,
                        }

                    updated = await asyncio.to_thread(self.memory.get_rsi_run, run_id) or updated
                    target_br = str(merge_res.get("target_branch") or self.config.target_branch or "main")
                    if merge_res.get("restart_triggered"):
                        self._notify_breakpoint_bubble(
                            f"RSI #{run_id} verified & merged onto {target_br} ({proposal.title}). Hot-swapping backend now.",
                            pose="hype",
                        )
                    else:
                        self._notify_breakpoint_bubble(
                            f"RSI #{run_id} verified & merged onto {target_br} ({proposal.title}).",
                            pose="hype",
                        )
                    rsi_finish_status = "merged"
                    rsi_finish_summary = f"Verified & merged onto {target_br}: {proposal.title}"
                    return {
                        "ok": True,
                        "run_id": run_id,
                        "status": "merged",
                        "merged": True,
                        "merge_result": merge_res,
                        "run": updated,
                    }

                self._notify_breakpoint_bubble(
                    f"RSI #{run_id} verified ({proposal.title}) and ready to merge.",
                    pose="hype",
                )
                rsi_finish_status = "ready_to_merge"
                rsi_finish_summary = f"Verified and ready to merge: {proposal.title}"
                return {
                    "ok": True,
                    "run_id": run_id,
                    "status": "ready_to_merge",
                    "builder_backend": builder_backend,
                    "run": updated,
                }

            except asyncio.CancelledError:
                if active_session is not None:
                    try:
                        await asyncio.shield(_close_sess(active_session, force=True))
                    except BaseException:
                        pass
                    active_session = None
                _h_cancel = self._active_runs.get(run_id)
                _user_cancelled = (
                    self._cancel_requested_run_id == run_id
                    or (_h_cancel is not None and _h_cancel.cancel_requested)
                )
                if stage == "merge_queue" and not _user_cancelled:
                    paused_msg = (
                        f"Merge queue paused during shutdown for RSI #{run_id}; verified work preserved."
                    )
                    logger.warning("RSI #%d merge paused during %s; verified work preserved", run_id, stage)
                    rsi_finish_status = "ready_to_merge"
                    rsi_finish_summary = paused_msg
                    try:
                        await asyncio.shield(
                            self._preserve_paused_merge_run(
                                run_id=run_id,
                                title=run_title,
                                err_msg=paused_msg,
                                wt_path=wt_path,
                                branch_name=branch_name,
                                conv_id=conv_id,
                                transcript=transcript,
                            )
                        )
                    except BaseException:
                        logger.warning("Failed preserving paused RSI #%d", run_id, exc_info=True)
                    raise
                rsi_finish_status = "cancelled"
                eff_db_status = "cancelled" if _user_cancelled else "failed"
                err_msg = f"CancelledError: RSI run cancelled during {stage}."
                rsi_finish_summary = err_msg
                logger.warning("RSI run #%d cancelled during %s", run_id, stage)
                proposal_override = {**placeholder_proposal, "status": eff_db_status} if not has_full_proposal else None
                try:
                    await asyncio.shield(
                        self._finalize_failed_run(
                            run_id=run_id,
                            title=run_title,
                            stage=stage,
                            err_msg=err_msg,
                            wt_path=wt_path,
                            branch_name=branch_name,
                            conv_id=conv_id,
                            transcript=transcript,
                            last_report=last_report,
                            proposal_override=proposal_override,
                            notify=False,
                            status=eff_db_status,
                        )
                    )
                except BaseException:
                    logger.warning("Failed finalizing cancelled RSI #%d", run_id, exc_info=True)
                raise

            except (ProposalRejectedError, AgyAuthError, AgyQuotaExhaustedError, AgyError, Exception) as exc:
                if active_session is not None:
                    if not conv_id:
                        conv_id = getattr(active_session, "conversation_id", None)
                    try:
                        await active_session.close(force=True)
                    except Exception:
                        pass
                    active_session = None
                err_msg = sanitize_rsi_text(f"{type(exc).__name__}: {exc}", max_len=600)
                rsi_finish_status = "failed"
                rsi_finish_summary = err_msg
                logger.warning("RSI run #%d failed during %s: %s", run_id, stage, err_msg)
                proposal_override = {**placeholder_proposal, "status": "failed"} if not has_full_proposal else None
                failed_row = await self._finalize_failed_run(
                    run_id=run_id,
                    title=run_title,
                    stage=stage,
                    err_msg=err_msg,
                    exc=exc,
                    wt_path=wt_path,
                    branch_name=branch_name,
                    conv_id=conv_id,
                    transcript=transcript,
                    last_report=last_report,
                    proposal_override=proposal_override,
                )
                out: dict[str, Any] = {
                    "ok": False,
                    "run_id": run_id,
                    "status": "failed",
                    "error": err_msg,
                    "run": failed_row,
                }
                if isinstance(exc, ProposalRejectedError):
                    out["rejected_safety"] = True
                return out
            finally:
                if active_session is not None:
                    try:
                        await asyncio.shield(active_session.close(force=True))
                    except BaseException:
                        pass
                self._active_runs.pop(run_id, None)
                if run_started_emitted:
                    self._emit_rsi_event(
                        "rsi.run.finished",
                        {
                            "run_id": run_id,
                            "slug": rsi_slug,
                            "status": rsi_finish_status,
                            "summary": rsi_finish_summary or run_title,
                            "error": rsi_finish_summary if rsi_finish_status in ("failed", "rejected") else None,
                            "campaign_id": campaign_id,
                            "backlog_id": eff_merged_bids[0] if eff_merged_bids else backlog_id,
                            "backlog_ids": list(eff_merged_bids),
                            "requeued_backlog_ids": list(requeued_bids),
                            "merge_credit": max(1, len(eff_merged_bids) or 1),
                            "builder_backend": builder_backend,
                            "thread_id": eff_tid,
                        },
                    )
                if self.merge_queue is not None and hasattr(self.merge_queue, "maybe_trigger_batched_restart"):
                    try:
                        await self.merge_queue.maybe_trigger_batched_restart()
                    except Exception:
                        pass
