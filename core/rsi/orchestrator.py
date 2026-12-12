from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import subprocess
from typing import Any

from core.bus import Event, EventBus, Priority
from core.gate import ReactionIntent
from core.offpeak import is_deepseek_offpeak
from core.rsi.agy_session import (
    AgyAuthError,
    AgyError,
    AgyQuotaExhaustedError,
    AgyStreamSession,
)
from core.rsi.analyzer import ProposalRejectedError, RSIAnalyzer, RSIProposal, normalize_slug
from core.rsi.config import RSIConfig, assert_git_repo_root, sanitize_rsi_text
from core.rsi.deployer import remove_worktree_and_branch
from core.rsi.verifier import RSIVerifier, VerificationReport

logger = logging.getLogger(__name__)

_MAX_TRANSCRIPT_ENTRIES = 24
_MAX_ENTRY_CHARS = 2000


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


def _git_sync(cwd: Path, args: list[str], *, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )


def _build_plan_turn_prompt(proposal: RSIProposal) -> str:
    return (
        "PLAN ONLY — DO NOT EDIT, CREATE, OR DELETE ANY FILES YET.\n\n"
        "You are collaborating on an isolated worktree upgrade for Desktop Friend.\n"
        f"Proposal:\n{json.dumps(proposal.to_dict(), ensure_ascii=True, indent=2)}\n\n"
        "HARD NON-REGRESSIONS:\n"
        "- Steady-state idle CPU < 1.0% (0.00% idle target — zero polling loops).\n"
        "- PySide6 overlay RSS < 60.00 MB — avoid modifying ui/overlay.py and NEVER add new imports to ui/overlay.py.\n"
        "- Preserve byte-identical STATIC_SYSTEM_PROMPT prefix caching.\n"
        "- Preserve external_untrusted provenance blocks, APPROVAL_REQUIRED gates, and workspace security jail.\n"
        "- Never touch .env, secrets, or OAuth tokens.\n\n"
        "Inspect the relevant repository files in this worktree and respond with a concise, file-level "
        "implementation and unit-test plan. Wait for plan approval before editing any files."
    )


def _build_revision_prompt(critique: str, issues: tuple[str, ...]) -> str:
    issue_block = "\n".join(f"- {it}" for it in issues) if issues else ""
    parts = [
        "PLAN REVISION REQUIRED — STILL DO NOT EDIT ANY FILES YET.",
        f"Reviewer critique: {critique}",
    ]
    if issue_block:
        parts.append(f"Specific issues to address:\n{issue_block}")
    parts.append("Revise the file-level plan concisely so it satisfies every non-regression.")
    return "\n\n".join(parts)


def _build_implement_prompt(proposal: RSIProposal) -> str:
    return (
        "PLAN APPROVED — IMPLEMENT NOW.\n"
        f"Implement '{proposal.title}' inside this isolated worktree strictly following the approved plan.\n"
        "Write focused unit tests covering the new behavior and non-regressions.\n"
        "Do NOT touch .env or any secret files, do NOT add imports to ui/overlay.py, and do NOT merge to main.\n"
        "Summarize the changed files and test coverage in your final response."
    )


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
        return f"RSI #{run_id} ({clean_title}) was blocked by safety guardrails during diagnosis."
    if stage == "diagnosis":
        return (
            f"RSI #{run_id} ({clean_title}) failed during diagnosis — "
            "no worktree or daily quota was used. Check 'rsi status'."
        )
    if stage == "worktree":
        return f"RSI #{run_id} ({clean_title}) couldn't prepare its isolated worktree and stopped cleanly."
    if stage == "agy_preflight":
        return (
            f"RSI #{run_id} ({clean_title}) stopped during agy pre-flight and was cleaned up cleanly. "
            "Check 'rsi status'."
        )
    if stage == "planning":
        return f"RSI #{run_id} ({clean_title}) stopped during planning and was cleaned up cleanly."
    if stage == "building":
        return f"RSI #{run_id} ({clean_title}) stopped during build and was cleaned up cleanly."
    if stage == "commit":
        return f"RSI #{run_id} ({clean_title}) passed verification but couldn't commit its worktree changes and was cleaned up cleanly."
    return f"RSI #{run_id} ({clean_title}) did not pass verification and was cleaned up cleanly."


def _build_repair_prompt(report: VerificationReport) -> str:
    return (
        "INDEPENDENT VERIFICATION FAILED — SINGLE REPAIR TURN.\n"
        f"Summary: {report.summary}\n\n"
        f"Failure details:\n{sanitize_rsi_text(report.failure_tail, max_len=3200)}\n\n"
        "Fix the root cause inside this worktree without weakening any security guardrail or deleting existing tests."
    )


class RSIOrchestrator:
    """Autonomous isolated-worktree RSI coordinator: DeepSeek Flash <-> agy -> Independent Verifier."""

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
        session_factory: Callable[..., AgyStreamSession] | None = None,
        now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.brain = brain
        self.bus = bus
        self.state = state
        self.config = config if isinstance(config, RSIConfig) else RSIConfig.from_mapping(config)
        self.analyzer = analyzer or RSIAnalyzer(brain=brain, memory=memory, config=self.config)
        self.verifier = verifier or RSIVerifier(repo_root=self.repo_root)
        self._session_factory = session_factory or self._default_session_factory
        self._now_utc_provider = now_utc_provider
        self._run_lock = asyncio.Lock()
        self._active_task: asyncio.Task[dict[str, Any]] | None = None
        self._active_run_id: int | None = None
        self._active_run_title: str = ""
        self._active_run_placeholder: dict[str, Any] | None = None
        self._starting: bool = False

    def _default_session_factory(
        self,
        *,
        cwd: Path,
        conversation_id: str | None = None,
    ) -> AgyStreamSession:
        return AgyStreamSession(
            cwd=cwd,
            agy_binary=self.config.agy_binary,
            model=self.config.agy_model,
            conversation_id=conversation_id,
            turn_timeout_s=self.config.agy_turn_timeout_s,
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
            return False, "Privacy mode is on; RSI requires DeepSeek (Ollama is forbidden)."
        if self.memory is None:
            return False, "Memory store unavailable."

        eff_now = now_utc or self._now_utc()
        src = str(trigger_source or "user_request").strip().lower()
        if src == "self_diagnosis":
            if not is_deepseek_offpeak(eff_now, holidays=self.config.offpeak_holidays):
                return False, "Autonomous RSI self-diagnosis only runs during DeepSeek off-peak hours."

        if self.config.max_rsi_runs_per_day <= 0:
            return False, "Daily RSI run cap is 0."

        used_total = await asyncio.to_thread(self.memory.count_rsi_runs_today, now_utc=eff_now)
        if used_total >= self.config.max_rsi_runs_per_day:
            return False, f"Daily RSI run cap reached ({used_total}/{self.config.max_rsi_runs_per_day})."

        if src == "self_diagnosis":
            used_auto = await asyncio.to_thread(
                self.memory.count_rsi_runs_today,
                trigger_source="self_diagnosis",
                now_utc=eff_now,
            )
            if used_auto >= self.config.max_auto_rsi_runs_per_day:
                return False, f"Daily automatic RSI cap reached ({used_auto}/{self.config.max_auto_rsi_runs_per_day})."
        elif src == "user_request":
            used_user = await asyncio.to_thread(
                self.memory.count_rsi_runs_today,
                trigger_source="user_request",
                now_utc=eff_now,
            )
            if used_user >= self.config.max_user_rsi_runs_per_day:
                return False, f"Daily user-requested RSI cap reached ({used_user}/{self.config.max_user_rsi_runs_per_day})."

        if self.config.cooldown_minutes > 0:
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
        sha_proc = _git_sync(root, ["rev-parse", "HEAD"])
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            raise RuntimeError(f"git rev-parse HEAD failed: {sha_proc.stderr.strip()}")
        base_sha = sha_proc.stdout.strip()

        unique_tag = f"{slug}-{run_id}"
        branch_name = f"rsi/{unique_tag}"
        wt_parent = self._worktrees_root()
        wt_parent.mkdir(parents=True, exist_ok=True)
        wt_path = (wt_parent / unique_tag).resolve()

        if wt_path.exists():
            remove_worktree_and_branch(root, worktree_path=wt_path, branch_name=branch_name, delete_branch=True)

        proc = _git_sync(root, ["worktree", "add", "-b", branch_name, str(wt_path), base_sha], timeout_s=45.0)
        if proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {(proc.stderr or proc.stdout).strip()}")

        # Explicitly guarantee no .env file exists inside the isolated worktree.
        for env_file in wt_path.glob(".env*"):
            if env_file.is_file():
                env_file.unlink(missing_ok=True)

        return wt_path, branch_name, base_sha

    def _commit_worktree_changes_sync(self, wt_path: Path, *, run_id: int, proposal: RSIProposal, base_sha: str) -> str:
        status_proc = _git_sync(wt_path, ["status", "--porcelain"])
        if status_proc.returncode == 0 and status_proc.stdout.strip():
            add_proc = _git_sync(wt_path, ["add", "-A"])
            if add_proc.returncode != 0:
                raise RuntimeError(f"git add -A failed in worktree: {add_proc.stderr.strip()}")
            commit_msg = f"rsi({proposal.slug}): {proposal.title} (#{run_id})"
            commit_proc = _git_sync(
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

        stat_proc = _git_sync(wt_path, ["diff", "--stat", f"{base_sha}..HEAD"])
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

    def _notify_breakpoint_bubble(self, text: str, *, pose: str = "copilot") -> None:
        if self.bus is None:
            return
        snark_locked = bool(getattr(self.state, "snark_locked", False)) if self.state is not None else False
        frustration = bool(getattr(self.state, "frustration_active", False)) if self.state is not None else False
        eff_pose = "grounded" if (snark_locked or frustration) else pose
        intent = ReactionIntent(
            rule_id="rsi_engine",
            category="rsi_update",
            pose=eff_pose,
            mood=eff_pose,
            text=sanitize_rsi_text(text, max_len=240, single_line=True),
            priority=Priority.LOW,
            user_triggered=False,
            require_breakpoint=True,
            preserve_text_when_grounded=True,
        )
        self.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="rsi_orchestrator",
                priority=Priority.LOW,
            )
        )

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
            self._starting
            or self._run_lock.locked()
            or (self._active_task is not None and not self._active_task.done())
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

        update_kwargs: dict[str, Any] = {
            "status": "failed",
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
        """Cancel any active background RSI run and ensure no zombie in-progress row remains."""
        task = self._active_task
        active_id = self._active_run_id
        active_title = self._active_run_title
        active_placeholder = dict(self._active_run_placeholder) if self._active_run_placeholder else None

        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=max(0.5, float(timeout_s)))
            except TimeoutError:
                logger.warning("Timed out waiting for cancelled RSI task to stop")

        if active_id is not None:
            row = await self._is_run_still_in_progress(active_id)
            if row is not None:
                stage_name = "diagnosis" if str(row.get("status", "")) == "diagnosing" else str(row.get("status", "diagnosis"))
                proposal_override = (
                    {**active_placeholder, "status": "failed"}
                    if (active_placeholder is not None and stage_name == "diagnosis")
                    else None
                )
                try:
                    await self._finalize_failed_run(
                        run_id=active_id,
                        title=active_title or str(row.get("title") or f"RSI #{active_id}"),
                        stage=stage_name,
                        err_msg=f"CancelledError: RSI run cancelled during {stage_name}.",
                        wt_path=Path(row["worktree_path"]) if row.get("worktree_path") else None,
                        branch_name=row.get("branch_name"),
                        conv_id=row.get("agy_conversation_id"),
                        transcript=row.get("transcript") or None,
                        proposal_override=proposal_override,
                        notify=False,
                    )
                except Exception:
                    logger.warning("Failed finalizing cancelled RSI #%d during stop()", active_id, exc_info=True)

        self._active_task = None
        self._active_run_id = None
        self._active_run_title = ""
        self._active_run_placeholder = None

    async def start_background_run(
        self,
        *,
        trigger_source: str = "user_request",
        user_goal: str | None = None,
        self_inspect_snapshot: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Queue an asynchronous RSI run in the background after checking budgets & cooldown."""
        if self.is_busy():
            return {"ok": False, "error": "An RSI upgrade run is already in progress."}
        self._starting = True
        try:
            now_utc = self._now_utc()
            allowed, reason = await self.check_budget_and_cooldown(
                trigger_source=trigger_source,
                now_utc=now_utc,
            )
            if not allowed:
                return {"ok": False, "error": reason}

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
                now=now_utc,
            )
            run_id = int(run_row["id"])
            self._active_run_id = run_id
            self._active_run_title = init_title
            self._active_run_placeholder = dict(init_proposal)

            async def _runner() -> dict[str, Any]:
                try:
                    return await self.run_upgrade(
                        trigger_source=trigger_source,
                        user_goal=user_goal,
                        self_inspect_snapshot=self_inspect_snapshot,
                        existing_run_id=run_id,
                        initial_title=init_title,
                        initial_placeholder=init_proposal,
                        started_at_utc=now_utc,
                    )
                except asyncio.CancelledError:
                    row = await self._is_run_still_in_progress(run_id)
                    if row is not None:
                        try:
                            await asyncio.shield(
                                self._finalize_failed_run(
                                    run_id=run_id,
                                    title=init_title,
                                    stage="diagnosis",
                                    err_msg="CancelledError: RSI run cancelled before completion.",
                                    proposal_override={**init_proposal, "status": "failed"},
                                    notify=False,
                                )
                            )
                        except BaseException:
                            logger.warning("Failed finalizing cancelled RSI #%d", run_id, exc_info=True)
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
                    return {
                        "ok": False,
                        "run_id": run_id,
                        "status": "failed",
                        "error": err_msg,
                        "run": failed_row,
                    }
                finally:
                    if self._active_run_id == run_id:
                        self._active_run_id = None
                        self._active_run_title = ""
                        self._active_run_placeholder = None

            self._active_task = asyncio.create_task(_runner(), name="desktop_friend:rsi_run")
        finally:
            self._starting = False

        return {
            "ok": True,
            "queued": True,
            "run_id": run_id,
            "slug": init_slug,
            "title": init_title,
            "status": "diagnosing",
            "trigger_source": trigger_source,
            "goal": sanitize_rsi_text(user_goal or "", max_len=160, single_line=True) or "(self-diagnosis)",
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
        started_at_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Execute one full isolated-worktree RSI cycle end-to-end (never touching main)."""
        async with self._run_lock:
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
                    now=now_utc,
                )
                run_id = int(run_row["id"])
                run_title = init_title
            else:
                now_utc = started_at_utc or self._now_utc()
                run_id = int(existing_run_id)
                run_title = initial_title or init_title

            stage = "diagnosis"
            has_full_proposal = False
            wt_path: Path | None = None
            branch_name: str | None = None
            base_sha: str | None = None
            transcript: list[dict[str, Any]] = []
            conv_id: str | None = None
            active_session: AgyStreamSession | None = None
            last_report: VerificationReport | None = None

            try:
                # 1. Self-Diagnosis / Proposal Generation (DeepSeek Flash only; never Ollama)
                proposal = await self.analyzer.propose(
                    trigger_source=trigger_source,
                    user_goal=user_goal,
                    self_inspect_snapshot=self_inspect_snapshot,
                    now_utc=now_utc,
                )

                if proposal is None:
                    if hasattr(self.memory, "delete_rsi_run"):
                        await asyncio.to_thread(self.memory.delete_rsi_run, run_id)
                    else:
                        await asyncio.to_thread(
                            self.memory.update_rsi_run,
                            run_id,
                            status="failed",
                            proposal={**placeholder_proposal, "status": "failed"},
                            error="No actionable upgrade needed.",
                            now=self._now_utc(),
                        )
                    return {"ok": True, "no_upgrade_needed": True}

                run_title = proposal.title
                await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    run_id,
                    slug=proposal.slug,
                    title=proposal.title,
                    proposal=proposal.to_dict(),
                    status="diagnosing",
                    now=self._now_utc(),
                )
                has_full_proposal = True
                await self._log_activity("rsi_proposed", f"RSI #{run_id} proposed: {proposal.title}", run_id=run_id)

                # 2. Create isolated sibling worktree (strict repo-root assertion inside)
                stage = "worktree"
                wt_path, branch_name, base_sha = await asyncio.to_thread(
                    self._create_worktree_sync,
                    slug=proposal.slug,
                    run_id=run_id,
                )
                await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    run_id,
                    status="planning",
                    worktree_path=str(wt_path),
                    branch_name=branch_name,
                    base_sha=base_sha,
                    now=self._now_utc(),
                )

                # 3. Collaborative DeepSeek Flash <-> agy Session (Plan -> Critique -> Build)
                stage = "agy_preflight"
                session = self._session_factory(cwd=wt_path, conversation_id=None)
                active_session = session
                async with session:
                    stage = "planning"
                    plan_prompt = _build_plan_turn_prompt(proposal)
                    self._append_transcript(transcript, "deepseek", "plan_request", plan_prompt)
                    turn_res = await session.send_turn(plan_prompt)
                    conv_id = turn_res.conversation_id or session.conversation_id
                    if turn_res.status == "error":
                        raise AgyError(turn_res.error or "agy returned error during planning")
                    self._append_transcript(transcript, "agy", "plan_turn_1", turn_res.response)

                    await asyncio.to_thread(
                        self.memory.update_rsi_run,
                        run_id,
                        agy_conversation_id=conv_id,
                        transcript=transcript,
                        now=self._now_utc(),
                    )

                    approved = False
                    plan_text = turn_res.response
                    for plan_turn in range(1, self.config.max_plan_turns + 1):
                        review = await self.analyzer.review_plan(
                            proposal,
                            plan_text,
                            turn_index=plan_turn,
                        )
                        self._append_transcript(
                            transcript,
                            "deepseek",
                            f"plan_review_{plan_turn}",
                            f"verdict={review.verdict}: {review.critique}",
                        )
                        if review.verdict == "APPROVE_BUILD":
                            approved = True
                            break
                        if review.verdict == "REJECT":
                            raise RuntimeError(f"Plan rejected by reviewer: {review.critique}")
                        if plan_turn >= self.config.max_plan_turns:
                            raise RuntimeError(
                                f"Plan not approved within max_plan_turns={self.config.max_plan_turns}: {review.critique}"
                            )

                        rev_prompt = _build_revision_prompt(review.critique, review.issues)
                        rev_res = await session.send_turn(rev_prompt)
                        conv_id = rev_res.conversation_id or conv_id or session.conversation_id
                        if rev_res.status == "error":
                            raise AgyError(rev_res.error or "agy returned error during plan revision")
                        plan_text = rev_res.response
                        self._append_transcript(transcript, "agy", f"plan_turn_{plan_turn + 1}", plan_text)

                    if not approved:
                        raise RuntimeError("Plan was not approved for build.")

                    # Build Turn in the SAME open stream-json session
                    stage = "building"
                    await asyncio.to_thread(
                        self.memory.update_rsi_run,
                        run_id,
                        status="building",
                        agy_conversation_id=conv_id,
                        transcript=transcript,
                        now=self._now_utc(),
                    )
                    build_prompt = _build_implement_prompt(proposal)
                    self._append_transcript(transcript, "deepseek", "build_request", build_prompt)
                    build_res = await session.send_turn(build_prompt)
                    conv_id = build_res.conversation_id or conv_id or session.conversation_id
                    if build_res.status == "error":
                        raise AgyError(build_res.error or "agy returned error during build")
                    self._append_transcript(transcript, "agy", "build_result", build_res.response)

                if session.last_exit_code == 3:
                    raise AgyQuotaExhaustedError("agy CLI quota exhausted (exit code 3).")

                # 4. Independent Python Verification Gate (+ single bounded repair loop)
                stage = "verification"
                await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    run_id,
                    status="verifying",
                    agy_conversation_id=conv_id,
                    transcript=transcript,
                    now=self._now_utc(),
                )
                assert base_sha is not None
                last_report = await self.verifier.verify(wt_path, base_ref=base_sha)

                repair_attempts = 0
                while not last_report.all_passed and repair_attempts < self.config.max_repair_turns:
                    repair_attempts += 1
                    repair_prompt = _build_repair_prompt(last_report)
                    self._append_transcript(transcript, "deepseek", f"repair_request_{repair_attempts}", repair_prompt)
                    repair_sess = self._session_factory(cwd=wt_path, conversation_id=conv_id)
                    active_session = repair_sess
                    async with repair_sess:
                        rep_res = await repair_sess.send_turn(repair_prompt)
                        conv_id = rep_res.conversation_id or conv_id or repair_sess.conversation_id
                        if rep_res.status == "error":
                            raise AgyError(rep_res.error or "agy returned error during repair")
                        self._append_transcript(transcript, "agy", f"repair_result_{repair_attempts}", rep_res.response)
                    if repair_sess.last_exit_code == 3:
                        raise AgyQuotaExhaustedError("agy CLI quota exhausted (exit code 3).")
                    last_report = await self.verifier.verify(wt_path, base_ref=base_sha)

                if not last_report.all_passed:
                    raise RuntimeError(f"Verification failed: {last_report.summary}")

                # 5. Commit verified changes onto rsi/<slug> inside the worktree and mark ready_to_merge
                stage = "commit"
                diff_stat = await asyncio.to_thread(
                    self._commit_worktree_changes_sync,
                    wt_path,
                    run_id=run_id,
                    proposal=proposal,
                    base_sha=base_sha,
                )
                final_stat = diff_stat or last_report.diff_stat
                updated = await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    run_id,
                    status="ready_to_merge",
                    agy_conversation_id=conv_id,
                    transcript=transcript,
                    diff_stat=final_stat,
                    verification=last_report.to_dict(),
                    error=None,
                    now=self._now_utc(),
                )
                await self._log_activity(
                    "rsi_ready_to_merge",
                    f"RSI #{run_id} verified and ready: {proposal.title} ({last_report.summary})",
                    run_id=run_id,
                )
                self._notify_breakpoint_bubble(
                    f"RSI #{run_id} verified ({proposal.title}). All checks passed — reply 'merge rsi {run_id}' or 'reject rsi {run_id}'.",
                    pose="hype",
                )
                return {
                    "ok": True,
                    "run_id": run_id,
                    "status": "ready_to_merge",
                    "run": updated,
                }

            except asyncio.CancelledError:
                if not conv_id and active_session is not None:
                    conv_id = active_session.conversation_id
                err_msg = f"CancelledError: RSI run cancelled during {stage}."
                logger.warning("RSI run #%d cancelled during %s", run_id, stage)
                proposal_override = {**placeholder_proposal, "status": "failed"} if not has_full_proposal else None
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
                        )
                    )
                except BaseException:
                    logger.warning("Failed finalizing cancelled RSI #%d", run_id, exc_info=True)
                raise

            except (ProposalRejectedError, AgyAuthError, AgyQuotaExhaustedError, AgyError, Exception) as exc:
                if not conv_id and active_session is not None:
                    conv_id = active_session.conversation_id
                err_msg = sanitize_rsi_text(f"{type(exc).__name__}: {exc}", max_len=600)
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
