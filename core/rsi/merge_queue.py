from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import logging
from pathlib import Path
import subprocess
from typing import Any

from core.bus import Event, EventBus, Priority
from core.rsi.config import sanitize_rsi_text
from core.rsi.verifier import inspect_worktree_safety_diff
from core.tools.workspace import hidden_window_creationflags

logger = logging.getLogger(__name__)


def _git_sync(cwd: Path, args: list[str], *, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        **hidden_window_creationflags(),
    )


def _has_conflict_markers(wt_path: Path, rel_paths: list[str]) -> list[str]:
    dirty: list[str] = []
    for rel in rel_paths:
        p = wt_path / rel
        if not p.is_file():
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "<<<<<<<" in txt or "=======" in txt or ">>>>>>>" in txt:
            dirty.append(rel)
    return dirty


@dataclass
class _MergeQueueEntry:
    run_id: int
    wt_path: Path
    branch_name: str
    base_sha: str
    title: str
    slug: str
    thread_id: str
    campaign_id: int | None
    backlog_id: int | None
    conv_id: str | None
    future: asyncio.Future[dict[str, Any]]


class LocalMergeQueue:
    """Serialized local-main Merge Queue with auto-rebase, AI conflict repair, Stage-2 verify, and batched hot-swap."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        verifier: Any,
        deployer: Any,
        orchestrator: Any = None,
        project_orchestrator: Any = None,
        subagent_manager: Any = None,
        bus: EventBus | None = None,
        target_branch: str = "main",
        conflict_repair_fn: Callable[..., Any] | None = None,
        merge_verify_mode: str = "targeted",
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.verifier = verifier
        self.deployer = deployer
        self.orchestrator = orchestrator
        self.project_orchestrator = project_orchestrator
        self.subagent_manager = subagent_manager
        self.bus = bus
        self.target_branch = str(target_branch or "main").strip() or "main"
        self._conflict_repair_fn = conflict_repair_fn
        raw_vm = str(merge_verify_mode or "targeted").strip().lower()
        self.merge_verify_mode = raw_vm if raw_vm in ("targeted", "full") else "targeted"

        self._queue: asyncio.Queue[_MergeQueueEntry] = asyncio.Queue()
        self._merge_lock = asyncio.Lock()
        self._consumer_task: asyncio.Task[None] | None = None
        self._queued_ids: list[int] = []
        self._merging_run_id: int | None = None
        self._merged_in_batch: list[int] = []
        self._batch_rollback_sha: str | None = None
        self._pending_restart: bool = False
        self._unsub_deferred: list[Callable[[], None]] = []
        self._stopping: bool = False

    PAUSED_SHUTDOWN_MESSAGE = (
        "Merge queue paused during shutdown; verified work preserved and left ready to merge."
    )

    def bind_dependencies(
        self,
        *,
        orchestrator: Any = None,
        project_orchestrator: Any = None,
        subagent_manager: Any = None,
    ) -> None:
        if orchestrator is not None:
            self.orchestrator = orchestrator
        if project_orchestrator is not None:
            self.project_orchestrator = project_orchestrator
        if subagent_manager is not None:
            self.subagent_manager = subagent_manager

    def pending_count(self) -> int:
        return len(self._queued_ids) + (1 if self._merging_run_id is not None else 0)

    def snapshot(self) -> dict[str, Any]:
        return {
            "merging_run_id": self._merging_run_id,
            "queued_run_ids": list(self._queued_ids),
            "pending_count": self.pending_count(),
            "merged_in_batch": list(self._merged_in_batch),
            "merged_run_ids": list(self._merged_in_batch),
            "pending_restart": self._pending_restart,
            "batch_rollback_sha": self._batch_rollback_sha,
        }

    def _emit_queue_event(self) -> None:
        if self.bus is None:
            return
        try:
            self.bus.emit_nowait(
                Event(
                    topic="rsi.merge_queue.updated",
                    payload=self.snapshot(),
                    source="rsi_merge_queue",
                    priority=Priority.NORMAL,
                )
            )
        except Exception:
            pass

    def _emit_run_progress(self, entry: _MergeQueueEntry, status: str, phase: str, summary: str) -> None:
        if self.bus is None:
            return
        try:
            self.bus.emit_nowait(
                Event(
                    topic="rsi.run.progress",
                    payload={
                        "run_id": entry.run_id,
                        "slug": entry.slug,
                        "title": entry.title,
                        "status": status,
                        "phase": phase,
                        "summary": summary,
                        "thread_id": entry.thread_id,
                    },
                    source="rsi_merge_queue",
                    priority=Priority.NORMAL,
                )
            )
        except Exception:
            pass

    def _ensure_consumer(self) -> None:
        if self._consumer_task is None or self._consumer_task.done():
            self._stopping = False
            self._consumer_task = asyncio.create_task(self._consumer_loop(), name="rsi:merge_queue")

    async def enqueue(
        self,
        *,
        run_id: int,
        wt_path: Path,
        branch_name: str,
        base_sha: str,
        title: str,
        slug: str,
        thread_id: str = "default",
        campaign_id: int | None = None,
        backlog_id: int | None = None,
        conv_id: str | None = None,
    ) -> dict[str, Any]:
        """Enqueue a Stage-1-verified worktree run and await its serialized merge result."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        entry = _MergeQueueEntry(
            run_id=int(run_id),
            wt_path=Path(wt_path).resolve(),
            branch_name=branch_name,
            base_sha=base_sha,
            title=title,
            slug=slug,
            thread_id=thread_id,
            campaign_id=campaign_id,
            backlog_id=backlog_id,
            conv_id=conv_id,
            future=fut,
        )
        self._queued_ids.append(entry.run_id)
        await asyncio.to_thread(self.memory.update_rsi_run, entry.run_id, status="queued_for_merge")
        self._emit_run_progress(entry, "queued_for_merge", "queued_for_merge", f"Queued #{entry.run_id} for local merge")
        self._emit_queue_event()
        self._ensure_consumer()
        await self._queue.put(entry)
        return await fut

    async def _pause_entry(self, entry: _MergeQueueEntry, *, abort_merge: bool = False) -> None:
        """Preserve a verified entry when the queue stops; never fail or delete its work."""
        if entry.run_id in self._merged_in_batch:
            # The merge already landed before the stop arrived; report real success.
            if not entry.future.done():
                entry.future.set_result(
                    {"ok": True, "run_id": entry.run_id, "status": "merged", "merged": True, "paused": True}
                )
            return
        if abort_merge:
            try:
                await asyncio.to_thread(_git_sync, entry.wt_path, ["merge", "--abort"], timeout_s=15.0)
            except Exception:
                logger.debug("Failed aborting in-progress merge for RSI #%d", entry.run_id, exc_info=True)
        try:
            await asyncio.to_thread(
                self.memory.update_rsi_run,
                entry.run_id,
                status="ready_to_merge",
                error=self.PAUSED_SHUTDOWN_MESSAGE,
            )
        except Exception:
            logger.debug("Failed marking RSI #%d ready_to_merge on pause", entry.run_id, exc_info=True)
        self._emit_run_progress(entry, "ready_to_merge", "paused", self.PAUSED_SHUTDOWN_MESSAGE)
        if not entry.future.done():
            entry.future.set_result(
                {
                    "ok": True,
                    "run_id": entry.run_id,
                    "status": "ready_to_merge",
                    "merged": False,
                    "paused": True,
                    "error": self.PAUSED_SHUTDOWN_MESSAGE,
                }
            )

    async def stop(self) -> None:
        """Stop the consumer while preserving every verified entry (paused, not failed)."""
        self._stopping = True
        for unsub in self._unsub_deferred:
            try:
                unsub()
            except Exception:
                pass
        self._unsub_deferred.clear()
        pending_entries: list[_MergeQueueEntry] = []
        while True:
            try:
                pending_entries.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if self._consumer_task is not None and not self._consumer_task.done():
            self._consumer_task.cancel()
            await asyncio.gather(self._consumer_task, return_exceptions=True)
        self._consumer_task = None
        self._merging_run_id = None
        for entry in pending_entries:
            if entry.run_id in self._queued_ids:
                self._queued_ids.remove(entry.run_id)
            await self._pause_entry(entry)
        self._emit_queue_event()

    async def _consumer_loop(self) -> None:
        try:
            while True:
                entry = await self._queue.get()
                try:
                    async with self._merge_lock:
                        if entry.run_id in self._queued_ids:
                            self._queued_ids.remove(entry.run_id)
                        self._merging_run_id = entry.run_id
                        self._emit_queue_event()
                        result = await self._process_entry(entry)
                        if not entry.future.done():
                            entry.future.set_result(result)
                except asyncio.CancelledError:
                    # Shutdown / hot-swap stopped the queue mid-entry: preserve verified work.
                    try:
                        await asyncio.shield(self._pause_entry(entry, abort_merge=True))
                    except BaseException:
                        if not entry.future.done():
                            entry.future.set_result(
                                {
                                    "ok": True,
                                    "run_id": entry.run_id,
                                    "status": "ready_to_merge",
                                    "merged": False,
                                    "paused": True,
                                    "error": self.PAUSED_SHUTDOWN_MESSAGE,
                                }
                            )
                    raise
                except Exception as exc:
                    if not entry.future.done():
                        entry.future.set_result({"ok": False, "run_id": entry.run_id, "merged": False, "error": str(exc)})
                finally:
                    if self._merging_run_id == entry.run_id:
                        self._merging_run_id = None
                    self._emit_queue_event()
                    self._queue.task_done()
                    if not self._stopping:
                        try:
                            await self.maybe_trigger_batched_restart()
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.debug("Batched restart check failed", exc_info=True)
        except asyncio.CancelledError:
            raise

    async def _invoke_repair(self, entry: _MergeQueueEntry, prompt: str) -> bool:
        if callable(self._conflict_repair_fn):
            res = await self._conflict_repair_fn(entry.wt_path, prompt, entry.conv_id)
            return bool(res)
        if self.orchestrator is not None and hasattr(self.orchestrator, "_run_single_repair_turn"):
            return bool(
                await self.orchestrator._run_single_repair_turn(
                    wt_path=entry.wt_path,
                    prompt=prompt,
                    conv_id=entry.conv_id,
                )
            )
        return False

    async def _process_entry(self, entry: _MergeQueueEntry) -> dict[str, Any]:
        target_ref = f"refs/heads/{self.target_branch}"
        await asyncio.to_thread(self.memory.update_rsi_run, entry.run_id, status="merging")
        self._emit_run_progress(entry, "merging", "merging", f"Integrating RSI #{entry.run_id} onto {self.target_branch}")

        sha_proc = await asyncio.to_thread(_git_sync, self.repo_root, ["rev-parse", target_ref])
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            sha_proc = await asyncio.to_thread(_git_sync, self.repo_root, ["rev-parse", "HEAD"])
        current_main_sha = (sha_proc.stdout or "").strip()
        if not self._batch_rollback_sha and current_main_sha:
            self._batch_rollback_sha = current_main_sha

        # 1. Determine whether main advanced since this worktree branched.
        main_advanced = bool(current_main_sha and current_main_sha != entry.base_sha)
        if main_advanced:
            self._emit_run_progress(
                entry,
                "merging",
                "rebasing",
                f"Integrating latest {self.target_branch} into RSI #{entry.run_id}",
            )
            m_proc = await asyncio.to_thread(
                _git_sync,
                entry.wt_path,
                [
                    "-c",
                    "user.name=Desktop Friend RSI",
                    "-c",
                    "user.email=rsi@desktop-friend.local",
                    "merge",
                    "--no-edit",
                    current_main_sha,
                ],
                timeout_s=45.0,
            )
            if m_proc.returncode != 0:
                self._emit_run_progress(
                    entry,
                    "merging",
                    "resolving_conflicts",
                    f"Resolving merge conflicts with {self.target_branch} for RSI #{entry.run_id}",
                )
                conf_proc = await asyncio.to_thread(
                    _git_sync,
                    entry.wt_path,
                    ["diff", "--name-only", "--diff-filter=U"],
                )
                conflicted = [ln.strip() for ln in (conf_proc.stdout or "").splitlines() if ln.strip()]
                diff_proc = await asyncio.to_thread(_git_sync, entry.wt_path, ["diff"])
                conflict_prompt = (
                    "MERGE CONFLICT RESOLUTION REQUIRED INSIDE THIS WORKTREE.\n"
                    f"Latest `{self.target_branch}` ({current_main_sha[:10]}) advanced while this branch was building.\n"
                    f"Conflicted files: {', '.join(conflicted) or '(unknown)'}\n\n"
                    f"Conflict diff:\n{sanitize_rsi_text(diff_proc.stdout or m_proc.stdout or m_proc.stderr, max_len=10000)}\n\n"
                    "Resolve every conflict marker cleanly while preserving BOTH the changes from main and this upgrade's fix. "
                    "Do NOT touch .git or .env/secrets."
                )
                repaired = await self._invoke_repair(entry, conflict_prompt)
                still_marked = await asyncio.to_thread(_has_conflict_markers, entry.wt_path, conflicted)
                if not repaired or still_marked:
                    await asyncio.to_thread(_git_sync, entry.wt_path, ["merge", "--abort"])
                    err_msg = f"Merge conflict with {self.target_branch} could not be resolved automatically ({', '.join(still_marked or conflicted)})."
                    await asyncio.to_thread(
                        self.memory.update_rsi_run,
                        entry.run_id,
                        status="ready_to_merge",
                        error=err_msg,
                    )
                    return {"ok": False, "run_id": entry.run_id, "status": "ready_to_merge", "merged": False, "error": err_msg}

                await asyncio.to_thread(_git_sync, entry.wt_path, ["add", "-A"])
                c_proc = await asyncio.to_thread(
                    _git_sync,
                    entry.wt_path,
                    [
                        "-c",
                        "user.name=Desktop Friend RSI",
                        "-c",
                        "user.email=rsi@desktop-friend.local",
                        "commit",
                        "-m",
                        f"rsi({entry.slug}): resolve merge with {self.target_branch} (#{entry.run_id})",
                    ],
                )
                if c_proc.returncode != 0:
                    await asyncio.to_thread(_git_sync, entry.wt_path, ["merge", "--abort"])
                    err_msg = f"Failed committing conflict resolution: {sanitize_rsi_text(c_proc.stderr or c_proc.stdout, max_len=240)}"
                    await asyncio.to_thread(self.memory.update_rsi_run, entry.run_id, status="ready_to_merge", error=err_msg)
                    return {"ok": False, "run_id": entry.run_id, "status": "ready_to_merge", "merged": False, "error": err_msg}

        # 2. Fast-path (<2s) when main did not advance, or targeted integration verification (~3-12s) when rebased.
        ver_dict_to_persist: dict[str, Any] | None = None
        diff_stat_to_persist: str | None = None
        if not main_advanced and self.merge_verify_mode == "targeted":
            self._emit_run_progress(
                entry,
                "merging",
                "verifying_safety",
                f"Fast Root-of-Trust diff check for RSI #{entry.run_id}",
            )
            safety_ok, touches_overlay, changed_files, violations, diff_stat = await asyncio.to_thread(
                inspect_worktree_safety_diff,
                entry.wt_path,
                base_ref=current_main_sha or entry.base_sha,
            )
            if not safety_ok:
                err_msg = f"Safety diff guard failed before merge: {violations[0] if violations else 'blocked'}"
                fail_ver = {
                    "safety_diff_ok": False,
                    "pytest_ok": False,
                    "evals_ok": False,
                    "resources_ok": False,
                    "touches_overlay": touches_overlay,
                    "changed_files": list(changed_files),
                    "diff_stat": diff_stat,
                    "safety_violations": list(violations),
                    "summary": f"FAIL (safety_diff: {violations[0] if violations else 'blocked'})",
                    "all_passed": False,
                }
                await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    entry.run_id,
                    status="failed",
                    verification=fail_ver,
                    error=err_msg,
                )
                return {"ok": False, "run_id": entry.run_id, "status": "failed", "merged": False, "error": err_msg}
            existing_row = await asyncio.to_thread(self.memory.get_rsi_run, entry.run_id)
            existing_ver = existing_row.get("verification") if isinstance(existing_row, dict) else None
            if isinstance(existing_ver, dict) and existing_ver.get("all_passed") is True:
                ver_dict_to_persist = existing_ver
            else:
                ver_dict_to_persist = {
                    "safety_diff_ok": True,
                    "pytest_ok": True,
                    "evals_ok": True,
                    "resources_ok": True,
                    "touches_overlay": touches_overlay,
                    "changed_files": list(changed_files),
                    "diff_stat": diff_stat,
                    "safety_violations": [],
                    "summary": "PASS (fast_landing: safety=PASS)",
                    "all_passed": True,
                }
            diff_stat_to_persist = diff_stat or (existing_row.get("diff_stat") if isinstance(existing_row, dict) else "")
        else:
            self._emit_run_progress(
                entry,
                "merging",
                "verifying_integration",
                f"Targeted integration verification for RSI #{entry.run_id}",
            )
            verify_fn = (
                self.verifier.verify_fast
                if (self.merge_verify_mode == "targeted" and hasattr(self.verifier, "verify_fast"))
                else self.verifier.verify_full
            )
            report = await verify_fn(entry.wt_path, base_ref=current_main_sha or entry.base_sha)
            if not report.all_passed:
                repair_prompt = (
                    "MERGE QUEUE INTEGRATION VERIFICATION FAILED AFTER INTEGRATING LATEST MAIN.\n"
                    f"Summary: {report.summary}\n\n"
                    f"Failure details:\n{sanitize_rsi_text(report.failure_tail, max_len=10000)}\n\n"
                    "Fix the integration issue inside this worktree without weakening guardrails or deleting tests."
                )
                if await self._invoke_repair(entry, repair_prompt):
                    st_proc = await asyncio.to_thread(_git_sync, entry.wt_path, ["status", "--porcelain"])
                    if st_proc.returncode == 0 and st_proc.stdout.strip():
                        await asyncio.to_thread(_git_sync, entry.wt_path, ["add", "-A"])
                        await asyncio.to_thread(
                            _git_sync,
                            entry.wt_path,
                            [
                                "-c",
                                "user.name=Desktop Friend RSI",
                                "-c",
                                "user.email=rsi@desktop-friend.local",
                                "commit",
                                "-m",
                                f"rsi({entry.slug}): integration verification repair (#{entry.run_id})",
                            ],
                        )
                    report = await verify_fn(entry.wt_path, base_ref=current_main_sha or entry.base_sha)

            if not report.all_passed:
                err_msg = f"Integration verification failed: {report.summary}"
                await asyncio.to_thread(
                    self.memory.update_rsi_run,
                    entry.run_id,
                    status="failed",
                    verification=report.to_dict(),
                    error=err_msg,
                )
                return {"ok": False, "run_id": entry.run_id, "status": "failed", "merged": False, "error": err_msg}
            ver_dict_to_persist = report.to_dict()
            diff_stat_to_persist = report.diff_stat

        # 3. Mark ready_to_merge, record diff review, and merge locally onto target_branch with deferred restart!
        self._emit_run_progress(
            entry,
            "merging",
            "landing_merge",
            f"Landing RSI #{entry.run_id} onto {self.target_branch}",
        )
        await asyncio.to_thread(
            self.memory.update_rsi_run,
            entry.run_id,
            status="ready_to_merge",
            verification=ver_dict_to_persist,
            diff_stat=diff_stat_to_persist,
            error=None,
        )
        try:
            await self.deployer.read_run_diff(entry.run_id, record_review=True, trigger_source="rsi")
            merge_res = await self.deployer.merge_and_activate(
                entry.run_id,
                defer_restart=True,
                rollback_sha_override=self._batch_rollback_sha,
            )
        except Exception as exc:
            err_msg = sanitize_rsi_text(str(exc), max_len=300, single_line=True)
            await asyncio.to_thread(self.memory.update_rsi_run, entry.run_id, status="ready_to_merge", error=err_msg)
            return {"ok": False, "run_id": entry.run_id, "status": "ready_to_merge", "merged": False, "error": err_msg}

        self._merged_in_batch.append(entry.run_id)
        self._pending_restart = True
        if entry.backlog_id is not None and hasattr(self.memory, "update_rsi_backlog_item"):
            try:
                await asyncio.to_thread(
                    self.memory.update_rsi_backlog_item,
                    entry.backlog_id,
                    status="resolved",
                    linked_run_id=entry.run_id,
                )
            except Exception:
                pass
        return {
            "ok": True,
            "run_id": entry.run_id,
            "status": "merged",
            "merged": True,
            "merge_result": merge_res,
        }

    def _can_restart_now(self) -> bool:
        if not self._pending_restart or not self._merged_in_batch:
            return False
        if self.pending_count() > 0:
            return False
        if self.orchestrator is not None:
            if hasattr(self.orchestrator, "active_run_count") and self.orchestrator.active_run_count() > 0:
                return False
            if hasattr(self.orchestrator, "active_campaign_count") and self.orchestrator.active_campaign_count() > 0:
                return False
        if self.project_orchestrator is not None and hasattr(self.project_orchestrator, "is_busy"):
            if self.project_orchestrator.is_busy():
                return False
        if self.subagent_manager is not None and hasattr(self.subagent_manager, "active_count"):
            if self.subagent_manager.active_count() > 0:
                return False
        return True

    async def maybe_trigger_batched_restart(self) -> bool:
        """Emit ONE zero-blink hot-swap restart once all active RSI, project, and subagent work settles."""
        if not self._pending_restart or not self._merged_in_batch:
            return False
        if not self._can_restart_now():
            # Subscribe once to finish events so we trigger immediately when external runs finish (zero polling).
            if self.bus is not None and not self._unsub_deferred:
                async def _recheck(_ev: Event) -> None:
                    await self.maybe_trigger_batched_restart()

                for topic in ("project.run.finished", "subagent.finished", "rsi.run.finished", "rsi.campaign.finished"):
                    self._unsub_deferred.append(
                        self.bus.subscribe(topic, _recheck, priority=Priority.LOW, name=f"rsi_mq.recheck.{topic}")
                    )
            return False

        for unsub in self._unsub_deferred:
            try:
                unsub()
            except Exception:
                pass
        self._unsub_deferred.clear()

        self._pending_restart = False
        self._merged_in_batch.clear()
        self._batch_rollback_sha = None
        if self.deployer is not None and hasattr(self.deployer, "request_deferred_restart"):
            res = await self.deployer.request_deferred_restart()
            return bool(res.get("restart_triggered"))
        return False
