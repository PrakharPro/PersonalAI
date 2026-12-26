from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Sequence

from core.bus import Event, EventBus, Priority
from core.rsi.config import (
    assert_git_repo_root,
    filter_diff_forbidden_secrets,
    is_forbidden_secret_path,
    parse_git_porcelain,
    run_git_sync,
    sanitize_rsi_text,
)
from core.tools.workspace import WorkspaceSecurityError

logger = logging.getLogger(__name__)

GIT_WORKTREE_MUTEX = threading.RLock()

EXTERNAL_OVERLAY_ENV = "DESKTOP_FRIEND_EXTERNAL_OVERLAY"
TERMINAL_CHAT_STATUSES: frozenset[str] = frozenset({"idle", "done", "cancelled", "error"})
DEFAULT_RESTART_TURN_WAIT_TIMEOUT_S: float = 30.0
DEFAULT_RESTART_FLUSH_DELAY_S: float = 0.25


def collect_active_chat_threads(state: Any) -> tuple[list[str], list[asyncio.Future[Any]]]:
    """Return `(active_thread_ids, active_futures)` from `state.active_chat_threads`."""
    active_map = getattr(state, "active_chat_threads", None) if state is not None else None
    if not isinstance(active_map, Mapping) or not active_map:
        return [], []
    thread_ids: list[str] = []
    seen_tids: set[str] = set()
    futures: list[asyncio.Future[Any]] = []
    for raw_tid, entry in list(active_map.items()):
        if entry is None:
            continue
        if isinstance(entry, asyncio.Future):
            if entry.done():
                continue
            futures.append(entry)
        tid = str(raw_tid or "default").strip() or "default"
        if tid not in seen_tids:
            seen_tids.add(tid)
            thread_ids.append(tid)
    return thread_ids, futures


def emit_terminal_chat_events(
    bus: EventBus | None,
    thread_ids: Iterable[str],
    *,
    source: str = "rsi_deployer",
    reason: str = "upgrade_restart",
) -> list[str]:
    """Emit terminal `chat.stream.end` and `chat.status(idle)` events for active threads."""
    if bus is None:
        return []
    emitted: list[str] = []
    seen: set[str] = set()
    for raw_tid in thread_ids:
        tid = str(raw_tid or "default").strip() or "default"
        if tid in seen:
            continue
        seen.add(tid)
        bus.emit_nowait(
            Event(
                topic="chat.stream.end",
                payload={
                    "thread_id": tid,
                    "surface": "chat_window",
                    "text": "",
                    "cancelled": True,
                    "reason": reason,
                },
                source=source,
                priority=Priority.HIGH,
            )
        )
        bus.emit_nowait(
            Event(
                topic="chat.status",
                payload={"status": "idle", "detail": "", "thread_id": tid},
                source=source,
                priority=Priority.HIGH,
            )
        )
        emitted.append(tid)
    return emitted


async def wait_for_active_chat_turns(
    state: Any,
    bus: EventBus | None = None,
    *,
    timeout_s: float = DEFAULT_RESTART_TURN_WAIT_TIMEOUT_S,
    stop_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    """Wait (event-driven, zero polling) for active chat turns to finish up to `timeout_s`."""
    active_map = getattr(state, "active_chat_threads", None) if state is not None else None
    if not isinstance(active_map, Mapping) or not active_map:
        return {
            "had_active": False,
            "timed_out": False,
            "interrupted": False,
            "remaining_thread_ids": [],
        }

    pending_futs: set[asyncio.Future[Any]] = set()
    non_future_tids: set[str] = set()
    had_active = False
    for raw_tid, entry in list(active_map.items()):
        if entry is None:
            continue
        tid = str(raw_tid or "default").strip() or "default"
        if isinstance(entry, asyncio.Future):
            if entry.done():
                continue
            pending_futs.add(entry)
            had_active = True
        else:
            non_future_tids.add(tid)
            had_active = True

    if not had_active:
        return {
            "had_active": False,
            "timed_out": False,
            "interrupted": False,
            "remaining_thread_ids": [],
        }

    if stop_event is not None and stop_event.is_set():
        rem_tids, _ = collect_active_chat_threads(state)
        return {
            "had_active": True,
            "timed_out": False,
            "interrupted": True,
            "remaining_thread_ids": rem_tids,
        }

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, float(timeout_s))

    if pending_futs:
        stop_task: asyncio.Task[bool] | None = (
            loop.create_task(stop_event.wait()) if stop_event is not None else None
        )
        try:
            while pending_futs:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                wait_set: set[asyncio.Future[Any]] = set(pending_futs)
                if stop_task is not None:
                    wait_set.add(stop_task)
                done, _ = await asyncio.wait(
                    wait_set,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    break
                if stop_task is not None and stop_task in done:
                    rem_tids, _ = collect_active_chat_threads(state)
                    return {
                        "had_active": True,
                        "timed_out": False,
                        "interrupted": True,
                        "remaining_thread_ids": rem_tids,
                    }
                pending_futs.difference_update(done)
        finally:
            if stop_task is not None and not stop_task.done():
                stop_task.cancel()
                try:
                    await stop_task
                except asyncio.CancelledError:
                    pass

    completed_non_future_tids: set[str] = set()
    if non_future_tids and bus is not None and (stop_event is None or not stop_event.is_set()):
        cur_tids, _ = collect_active_chat_threads(state)
        pending_tids = {tid for tid in non_future_tids if tid in cur_tids}
        if pending_tids:
            remaining = deadline - loop.time()
            if remaining > 0:
                done_ev = asyncio.Event()
                unsubs: list[Any] = []

                def _on_terminal_chat_event(ev: Event) -> None:
                    p = ev.payload or {}
                    tid = str(p.get("thread_id") or "default").strip() or "default"
                    if ev.topic == "chat.status":
                        st_val = str(p.get("status") or "").strip().lower()
                        if st_val not in TERMINAL_CHAT_STATUSES:
                            return
                    if tid in pending_tids:
                        pending_tids.discard(tid)
                        completed_non_future_tids.add(tid)
                    cur_now, _ = collect_active_chat_threads(state)
                    pending_tids.intersection_update(cur_now)
                    if not pending_tids:
                        done_ev.set()

                for topic in ("chat.status", "chat.assistant.reply", "chat.stream.end"):
                    unsubs.append(
                        bus.subscribe(
                            topic,
                            _on_terminal_chat_event,
                            priority=Priority.LOW,
                            name=f"rsi_deployer.wait_chat.{topic}",
                        )
                    )
                done_task = loop.create_task(done_ev.wait())
                stop_task2: asyncio.Task[bool] | None = (
                    loop.create_task(stop_event.wait()) if stop_event is not None else None
                )
                try:
                    wait_set2: set[asyncio.Future[Any]] = {done_task}
                    if stop_task2 is not None:
                        wait_set2.add(stop_task2)
                    done2, _ = await asyncio.wait(
                        wait_set2,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if stop_task2 is not None and stop_task2 in done2:
                        rem_tids, _ = collect_active_chat_threads(state)
                        rem_tids = [t for t in rem_tids if t not in completed_non_future_tids]
                        return {
                            "had_active": True,
                            "timed_out": False,
                            "interrupted": True,
                            "remaining_thread_ids": rem_tids,
                        }
                finally:
                    for unsub in unsubs:
                        try:
                            unsub()
                        except Exception:
                            pass
                    for t_cleanup in (done_task, stop_task2):
                        if t_cleanup is not None and not t_cleanup.done():
                            t_cleanup.cancel()
                            try:
                                await t_cleanup
                            except asyncio.CancelledError:
                                pass

    rem_tids, _ = collect_active_chat_threads(state)
    rem_tids = [t for t in rem_tids if t not in completed_non_future_tids]
    return {
        "had_active": True,
        "timed_out": bool(rem_tids),
        "interrupted": False,
        "remaining_thread_ids": rem_tids,
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _unlink_worktree_node_modules(wt: Path) -> None:
    """Quickly remove a worktree's `web/node_modules` (junction, symlink, or real dir) before git worktree remove."""
    nm = wt / "web" / "node_modules"
    try:
        is_junction = bool(getattr(os.path, "isjunction", None) and os.path.isjunction(nm))
    except OSError:
        is_junction = False
    try:
        is_symlink = nm.is_symlink()
    except OSError:
        is_symlink = False

    try:
        if is_junction:
            os.rmdir(nm)
        elif is_symlink:
            nm.unlink(missing_ok=True)
        elif nm.exists() and nm.is_dir():
            shutil.rmtree(nm, ignore_errors=True)
    except OSError as exc:
        logger.debug("Non-fatal error clearing worktree node_modules at %s: %s", nm, exc)


def remove_worktree_and_branch(
    repo_root: Path,
    *,
    worktree_path: str | Path | None,
    branch_name: str | None = None,
    delete_branch: bool = True,
) -> None:
    """Safely remove an isolated RSI worktree and optionally delete its branch."""
    root = assert_git_repo_root(repo_root)
    with GIT_WORKTREE_MUTEX:
        if worktree_path:
            wt = Path(worktree_path).resolve()
            if wt.exists():
                for attempt in range(3):
                    # Unlink junction/symlink or prune heavy node_modules first so Windows git remove never stalls 30s+
                    _unlink_worktree_node_modules(wt)
                    try:
                        proc = run_git_sync(root, ["worktree", "remove", "--force", str(wt)], timeout_s=60.0)
                        removed_ok = proc.returncode == 0
                    except subprocess.TimeoutExpired:
                        logger.warning("git worktree remove --force timed out for %s; falling back to rmtree + prune", wt)
                        removed_ok = False
                    if not removed_ok and wt.exists():
                        _unlink_worktree_node_modules(wt)
                        shutil.rmtree(wt, ignore_errors=True)
                    if not wt.exists():
                        break
                    if attempt < 2:
                        time.sleep(0.3)
            try:
                run_git_sync(root, ["worktree", "prune"], timeout_s=30.0)
            except subprocess.TimeoutExpired:
                logger.warning("git worktree prune timed out after removing %s", wt)

        if delete_branch and branch_name:
            clean_branch = str(branch_name).strip()
            if clean_branch.startswith("rsi/"):
                try:
                    run_git_sync(root, ["branch", "-D", clean_branch], timeout_s=30.0)
                except subprocess.TimeoutExpired:
                    logger.warning("git branch -D %s timed out during cleanup", clean_branch)


def sweep_orphaned_worktrees(
    repo_root: Path,
    *,
    active_worktree_paths: Sequence[str | Path] = (),
) -> dict[str, Any]:
    """Safely remove orphaned `.rsi_worktrees/*` folders not owned by active/ready_to_merge runs."""
    root = assert_git_repo_root(repo_root)
    wt_root = root.parent / ".rsi_worktrees"
    active_norm = {
        os.path.normcase(str(Path(p).resolve()))
        for p in active_worktree_paths
        if str(p or "").strip()
    }
    removed: list[str] = []
    skipped_active: list[str] = []
    if not wt_root.is_dir():
        return {"ok": True, "removed": removed, "skipped_active": skipped_active}

    for child in sorted(wt_root.iterdir()):
        if not child.is_dir():
            continue
        child_norm = os.path.normcase(str(child.resolve()))
        if child_norm in active_norm:
            skipped_active.append(str(child))
            continue
        _unlink_worktree_node_modules(child)
        nm = child / "web" / "node_modules"
        if nm.exists():
            try:
                st = os.lstat(nm)
                attrs = getattr(st, "st_file_attributes", 0)
                if attrs & 0x400:
                    logger.warning("Skipping orphaned worktree %s because node_modules reparse point remains", child)
                    skipped_active.append(str(child))
                    continue
            except OSError:
                pass
        remove_worktree_and_branch(
            root,
            worktree_path=child,
            branch_name=None,
            delete_branch=False,
        )
        removed.append(str(child))

    try:
        run_git_sync(root, ["worktree", "prune"], timeout_s=30.0)
    except subprocess.TimeoutExpired:
        logger.warning("git worktree prune timed out after orphan sweep")
    return {"ok": True, "removed": removed, "skipped_active": skipped_active}


def _validate_diff_rel_path(rel_path: str) -> str:
    raw = str(rel_path or "")
    if "\x00" in raw:
        raise WorkspaceSecurityError("Path contains NUL byte.")
    clean = raw.strip()
    if not clean:
        raise WorkspaceSecurityError("Path must not be empty.")
    if clean.startswith(("\\\\", "//")):
        raise WorkspaceSecurityError(f"UNC and device namespace paths are blocked: {clean!r}")
    norm = clean.replace("\\", "/")
    if norm.startswith("/") or ":" in clean:
        raise WorkspaceSecurityError(f"Absolute/drive paths are blocked: {clean!r}")
    rel = Path(norm)
    if rel.is_absolute():
        raise WorkspaceSecurityError(f"Absolute paths are blocked: {clean!r}")
    for part in rel.parts:
        if part == ".." or part.strip() == "..":
            raise WorkspaceSecurityError(f"Path traversal '..' is blocked: {clean!r}")
    if is_forbidden_secret_path(rel.as_posix()):
        raise WorkspaceSecurityError(f"Access to forbidden secret/git path is blocked: {clean!r}")
    return rel.as_posix()


class MergePreconditionError(RuntimeError):
    """Raised when `RSIDeployer` refuses a merge due to failed git/verification preconditions."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report: dict[str, Any] = report
        super().__init__(str(report.get("error") or "Merge preconditions failed."))


def check_repo_clean_for_merge(
    repo_root: Path,
    *,
    branch_name: str,
    allow_untracked_files: bool = False,
) -> tuple[bool, str]:
    """Refuse merge if working tree has dirty tracked changes or colliding untracked files."""
    status_proc = run_git_sync(repo_root, ["status", "--porcelain"])
    if status_proc.returncode != 0:
        return False, f"Failed checking git status: {status_proc.stderr.strip()}"
    tracked_dirty, untracked_lines = parse_git_porcelain(status_proc.stdout)

    if not allow_untracked_files:
        total_dirty = len(tracked_dirty) + len(untracked_lines)
        if total_dirty > 0:
            all_lines = [ln.strip() for ln in (*tracked_dirty, *untracked_lines)]
            preview = "; ".join(all_lines[:5])
            return (
                False,
                f"Working tree has {total_dirty} uncommitted changes "
                f"({len(tracked_dirty)} tracked, {len(untracked_lines)} untracked; "
                f"untracked_policy=dirty): {preview}. Commit, clean, or stash before merging.",
            )
        return True, "clean"

    if tracked_dirty:
        preview = "; ".join(ln.strip() for ln in tracked_dirty[:5])
        return (
            False,
            f"Main working tree has {len(tracked_dirty)} uncommitted changes ({preview}). "
            "Commit or stash before merging.",
        )

    untracked_proc = run_git_sync(repo_root, ["ls-files", "--others", "--exclude-standard"])
    untracked = {ln.strip().replace("\\", "/") for ln in untracked_proc.stdout.splitlines() if ln.strip()}
    if untracked:
        branch_files_proc = run_git_sync(repo_root, ["diff", "--name-only", f"HEAD..{branch_name}"])
        branch_files = {ln.strip().replace("\\", "/") for ln in branch_files_proc.stdout.splitlines() if ln.strip()}
        collisions = sorted(untracked & branch_files)
        if collisions:
            return False, f"Untracked files collide with RSI branch: {', '.join(collisions[:5])}"

    return True, "clean"


def ensure_git_on_target_branch_sync(repo_root: Path, *, target_branch: str = "main") -> str:
    """Switch `repo_root` to `target_branch` when tracked files have no uncommitted edits."""
    root = assert_git_repo_root(repo_root)
    target = str(target_branch or "main").strip() or "main"
    target_ref = f"refs/heads/{target}"
    chk_target = run_git_sync(root, ["rev-parse", "--verify", "--quiet", target_ref])
    if chk_target.returncode != 0:
        raise RuntimeError(f"Target branch {target!r} does not exist in {root}.")

    cur_proc = run_git_sync(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    cur_branch = (cur_proc.stdout or "").strip() if cur_proc.returncode == 0 else ""
    if cur_branch == target:
        return target

    status_proc = run_git_sync(root, ["status", "--porcelain"])
    if status_proc.returncode != 0:
        raise RuntimeError(f"Failed checking git status: {status_proc.stderr.strip()}")
    tracked_dirty, _untracked = parse_git_porcelain(status_proc.stdout)
    if tracked_dirty:
        preview = "; ".join(ln.strip() for ln in tracked_dirty[:5])
        raise RuntimeError(
            f"Active branch is {cur_branch or 'HEAD'!r} with {len(tracked_dirty)} uncommitted tracked change(s) "
            f"({preview}); commit or stash before switching to {target!r}."
        )

    co_proc = run_git_sync(root, ["checkout", target])
    if co_proc.returncode != 0:
        err = sanitize_rsi_text(co_proc.stderr or co_proc.stdout, max_len=240, single_line=True)
        raise RuntimeError(f"Failed switching branch from {cur_branch or 'HEAD'!r} to {target!r}: {err}")
    return target


class RSIDeployer:
    """Merger & zero-blink restart trigger for verified RSI worktrees."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        bus: EventBus | None = None,
        state: Any = None,
        upgrade_state_path: Path | None = None,
        expected_target_branch: str | None = "main",
        supervised_override: bool | None = None,
        allow_untracked_files: bool = True,
        auto_checkout_target_branch: bool = True,
        restart_turn_wait_timeout_s: float = DEFAULT_RESTART_TURN_WAIT_TIMEOUT_S,
        restart_flush_delay_s: float = DEFAULT_RESTART_FLUSH_DELAY_S,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.bus = bus
        self.state = state
        self.upgrade_state_path = (
            Path(upgrade_state_path).resolve()
            if upgrade_state_path is not None
            else (self.repo_root / "data" / "upgrade_state.json")
        )
        self.expected_target_branch = expected_target_branch
        self._supervised_override = supervised_override
        self.allow_untracked_files = bool(allow_untracked_files)
        self.auto_checkout_target_branch = bool(auto_checkout_target_branch)
        self.restart_turn_wait_timeout_s = max(0.0, float(restart_turn_wait_timeout_s))
        self.restart_flush_delay_s = max(0.0, float(restart_flush_delay_s))
        self._pending_restart_task: asyncio.Task[None] | None = None
        self._pending_restart_merged_ids: list[int] = []

    def cancel_pending_restart(self) -> None:
        """Cancel any scheduled deferred hot-swap restart task."""
        task = self._pending_restart_task
        self._pending_restart_task = None
        self._pending_restart_merged_ids.clear()
        if task is not None and not task.done():
            task.cancel()

    def _schedule_upgrade_restart(self, payload: dict[str, Any]) -> bool:
        """Schedule a single deduplicated hot-swap restart, deferring while chat turns are active."""
        if self.bus is None:
            return False

        combined_ids: list[int] = list(self._pending_restart_merged_ids)
        for raw_id in payload.get("merged_run_ids") or []:
            if isinstance(raw_id, bool):
                continue
            try:
                val = int(raw_id)
            except (TypeError, ValueError):
                continue
            if val not in combined_ids:
                combined_ids.append(val)
        if not combined_ids and payload.get("run_id") is not None and not isinstance(payload.get("run_id"), bool):
            try:
                combined_ids.append(int(payload["run_id"]))
            except (TypeError, ValueError):
                pass

        eff_payload = dict(payload)
        eff_payload["merged_run_ids"] = list(combined_ids)

        prev = self._pending_restart_task
        if prev is not None and not prev.done():
            prev.cancel()

        self._pending_restart_merged_ids = list(combined_ids)
        active_tids, _ = collect_active_chat_threads(self.state)
        deferred_for_chat = bool(active_tids)
        loop = asyncio.get_running_loop()

        async def _emit_restart_when_chat_idle() -> None:
            current = asyncio.current_task()
            try:
                wait_res = await wait_for_active_chat_turns(
                    self.state,
                    self.bus,
                    timeout_s=self.restart_turn_wait_timeout_s,
                )
                if wait_res.get("timed_out") and wait_res.get("remaining_thread_ids"):
                    emitted = emit_terminal_chat_events(
                        self.bus,
                        wait_res["remaining_thread_ids"],
                        source="rsi_deployer",
                        reason="upgrade_restart",
                    )
                    eff_payload["active_chat_timed_out"] = True
                    eff_payload["terminal_events_emitted"] = bool(emitted)
                if wait_res.get("had_active") and self.bus is not None and hasattr(self.bus, "drain"):
                    await self.bus.drain(timeout=1.0)
                if self.restart_flush_delay_s > 0:
                    await asyncio.sleep(self.restart_flush_delay_s)
                if self.bus is not None:
                    self.bus.emit_nowait(
                        Event(
                            topic="system.upgrade_restart_requested",
                            payload=eff_payload,
                            source="rsi_deployer",
                            priority=Priority.CRITICAL,
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Failed scheduling deferred upgrade restart")
            finally:
                if self._pending_restart_task is current:
                    self._pending_restart_task = None
                    self._pending_restart_merged_ids.clear()

        self._pending_restart_task = loop.create_task(
            _emit_restart_when_chat_idle(),
            name="rsi_deployer:deferred_restart",
        )
        return deferred_for_chat

    def is_supervised(self) -> bool:
        if self._supervised_override is not None:
            return bool(self._supervised_override)
        return os.environ.get(EXTERNAL_OVERLAY_ENV) == "1"

    def read_run_diff_sync(
        self,
        run_id: int,
        *,
        rel_path: str | None = None,
    ) -> dict[str, Any]:
        """Read full unified diff, stat, and changed files for an RSI run (live branch or merged commit)."""
        if self.memory is None or not hasattr(self.memory, "get_rsi_run"):
            raise RuntimeError("RSI ledger (MemoryStore) is unavailable.")
        rid = int(run_id)
        run = self.memory.get_rsi_run(rid)
        if run is None:
            raise LookupError(f"RSI run #{rid} not found.")

        root = assert_git_repo_root(self.repo_root)
        path_args: list[str] = []
        clean_rel_path: str | None = None
        if rel_path is not None and str(rel_path).strip():
            clean_rel_path = _validate_diff_rel_path(str(rel_path))
            path_args = ["--", clean_rel_path]

        branch_name = str(run.get("branch_name") or "").strip()
        merge_sha = str(run.get("merge_commit_sha") or "").strip()
        raw_wt = str(run.get("worktree_path") or "").strip()
        base_sha = str(run.get("base_sha") or "").strip()

        # Case 1: Active uncommitted worktree on disk
        if raw_wt and Path(raw_wt).is_dir():
            wt_dir = Path(raw_wt).resolve()
            base_ref = base_sha if (base_sha and run_git_sync(wt_dir, ["rev-parse", "--verify", "--quiet", base_sha]).returncode == 0) else "HEAD"
            diff_proc = run_git_sync(wt_dir, ["diff", "--no-color", base_ref, *path_args], timeout_s=30.0)
            stat_proc = run_git_sync(wt_dir, ["diff", "--stat", "--no-color", base_ref, *path_args])
            names_proc = run_git_sync(wt_dir, ["diff", "--name-only", base_ref, *path_args])
            raw_files = [ln.strip().replace("\\", "/") for ln in (names_proc.stdout or "").splitlines() if ln.strip()]
            changed_files = [f for f in raw_files if not is_forbidden_secret_path(f)]
            return {
                "ok": True,
                "run_id": rid,
                "slug": run.get("slug"),
                "title": run.get("title"),
                "status": run.get("status"),
                "branch_name": branch_name,
                "base_ref": base_ref,
                "path": clean_rel_path,
                "worktree_workspace": f"rsi_run_{rid}",
                "changed_files": changed_files,
                "diff_stat": (stat_proc.stdout or "").strip() or (run.get("diff_stat") or ""),
                "diff": filter_diff_forbidden_secrets(diff_proc.stdout or ""),
            }

        # Case 2: Already merged commit on target branch (branch deleted after merge)
        if merge_sha and run_git_sync(root, ["rev-parse", "--verify", "--quiet", merge_sha]).returncode == 0:
            diff_proc = run_git_sync(root, ["show", "--no-color", "--format=", "-m", "--first-parent", merge_sha, *path_args], timeout_s=30.0)
            stat_proc = run_git_sync(root, ["show", "--stat", "--no-color", "--format=", "-m", "--first-parent", merge_sha, *path_args])
            names_proc = run_git_sync(root, ["show", "--name-only", "--format=", "-m", "--first-parent", merge_sha, *path_args])
            raw_files = [ln.strip().replace("\\", "/") for ln in (names_proc.stdout or "").splitlines() if ln.strip()]
            changed_files = [f for f in raw_files if not is_forbidden_secret_path(f)]
            return {
                "ok": True,
                "run_id": rid,
                "slug": run.get("slug"),
                "title": run.get("title"),
                "status": run.get("status"),
                "branch_name": branch_name,
                "base_ref": f"{merge_sha}^1",
                "path": clean_rel_path,
                "worktree_workspace": None,
                "changed_files": changed_files,
                "diff_stat": (stat_proc.stdout or "").strip() or (run.get("diff_stat") or ""),
                "diff": filter_diff_forbidden_secrets(diff_proc.stdout or ""),
            }

        # Case 3: Committed unmerged RSI branch
        if not branch_name:
            raise RuntimeError(f"RSI run #{rid} has no active worktree, merge_commit_sha, or branch_name.")

        verify_branch = run_git_sync(root, ["rev-parse", "--verify", "--quiet", branch_name])
        if verify_branch.returncode != 0:
            raise RuntimeError(f"RSI branch {branch_name!r} no longer exists.")

        base_ref = ""
        if base_sha and run_git_sync(root, ["rev-parse", "--verify", "--quiet", base_sha]).returncode == 0:
            base_ref = base_sha
        if not base_ref:
            target_ref = (
                f"refs/heads/{self.expected_target_branch}"
                if self.expected_target_branch
                and run_git_sync(root, ["rev-parse", "--verify", "--quiet", f"refs/heads/{self.expected_target_branch}"]).returncode == 0
                else "HEAD"
            )
            mb_proc = run_git_sync(root, ["merge-base", target_ref, branch_name])
            base_ref = mb_proc.stdout.strip() if (mb_proc.returncode == 0 and mb_proc.stdout.strip()) else target_ref

        diff_proc = run_git_sync(root, ["diff", "--no-color", f"{base_ref}..{branch_name}", *path_args], timeout_s=30.0)
        if diff_proc.returncode != 0:
            err = sanitize_rsi_text(diff_proc.stderr or diff_proc.stdout, max_len=240)
            raise RuntimeError(f"git diff failed for RSI #{rid}: {err}")

        stat_proc = run_git_sync(root, ["diff", "--stat", "--no-color", f"{base_ref}..{branch_name}", *path_args])
        names_proc = run_git_sync(root, ["diff", "--name-only", f"{base_ref}..{branch_name}", *path_args])
        raw_files = [ln.strip().replace("\\", "/") for ln in (names_proc.stdout or "").splitlines() if ln.strip()]
        changed_files = [f for f in raw_files if not is_forbidden_secret_path(f)]

        return {
            "ok": True,
            "run_id": rid,
            "slug": run.get("slug"),
            "title": run.get("title"),
            "status": run.get("status"),
            "branch_name": branch_name,
            "base_ref": base_ref,
            "path": clean_rel_path,
            "worktree_workspace": None,
            "changed_files": changed_files,
            "diff_stat": (stat_proc.stdout or "").strip() or (run.get("diff_stat") or ""),
            "diff": filter_diff_forbidden_secrets(diff_proc.stdout or ""),
        }

    async def read_run_diff(
        self,
        run_id: int,
        *,
        rel_path: str | None = None,
        record_review: bool = False,
        trigger_source: str = "user_chat",
    ) -> dict[str, Any]:
        """Read full unified diff for `run_id`."""
        res = await asyncio.to_thread(self.read_run_diff_sync, int(run_id), rel_path=rel_path)
        if record_review and rel_path is None and self.memory is not None and hasattr(self.memory, "log_activity"):
            src = (
                str(trigger_source or "user_chat").strip().lower()
                if str(trigger_source or "").strip().lower()
                in ("user_chat", "study_copilot", "proactive_rule", "system", "worker", "rsi")
                else "user_chat"
            )
            summary = sanitize_rsi_text(
                f"Read diff for RSI #{int(run_id)} ({res.get('branch_name', '')}, {len(res.get('changed_files', []))} files)",
                max_len=240,
                single_line=True,
            )
            await asyncio.to_thread(
                self.memory.log_activity,
                "rsi_diff_reviewed",
                summary,
                target_ids=[int(run_id)],
                trigger_source=src,
            )
            res["diff_reviewed_recorded"] = True
        else:
            res["diff_reviewed_recorded"] = False
        return res

    def check_merge_preconditions_sync(self, run_id: int) -> dict[str, Any]:
        """Evaluate all ordered git & verification merge preconditions without artificial diff-read ceremony."""
        rid = int(run_id)
        checks: list[dict[str, Any]] = []

        root: Path | None = None
        root_err: str | None = None
        try:
            root = assert_git_repo_root(self.repo_root)
        except Exception as exc:
            root_err = sanitize_rsi_text(str(exc), max_len=240, single_line=True)

        # 1. Integration branch check
        if root is None:
            checks.append(
                {
                    "order": 1,
                    "name": "integration_branch",
                    "code": "WRONG_BRANCH",
                    "passed": False,
                    "detail": f"Git repository check failed: {root_err}",
                    "current_branch": "",
                    "expected_branch": self.expected_target_branch,
                }
            )
        else:
            br_proc = run_git_sync(root, ["rev-parse", "--abbrev-ref", "HEAD"])
            raw_branch = (br_proc.stdout or "").strip() if br_proc.returncode == 0 else ""
            if br_proc.returncode != 0 or not raw_branch or raw_branch == "HEAD":
                checks.append(
                    {
                        "order": 1,
                        "name": "integration_branch",
                        "code": "WRONG_BRANCH",
                        "passed": False,
                        "detail": (
                            f"Active branch is detached/unresolvable ({raw_branch or 'HEAD'}), "
                            f"expected {self.expected_target_branch!r}."
                        ),
                        "current_branch": raw_branch or "HEAD",
                        "expected_branch": self.expected_target_branch,
                    }
                )
            elif self.expected_target_branch and raw_branch != self.expected_target_branch:
                checks.append(
                    {
                        "order": 1,
                        "name": "integration_branch",
                        "code": "WRONG_BRANCH",
                        "passed": False,
                        "detail": (
                            f"Active branch is {raw_branch!r}, expected {self.expected_target_branch!r}. "
                            f"Switch to {self.expected_target_branch!r} before merging."
                        ),
                        "current_branch": raw_branch,
                        "expected_branch": self.expected_target_branch,
                    }
                )
            else:
                checks.append(
                    {
                        "order": 1,
                        "name": "integration_branch",
                        "code": "WRONG_BRANCH",
                        "passed": True,
                        "detail": f"Active branch is {raw_branch!r}.",
                        "current_branch": raw_branch,
                        "expected_branch": self.expected_target_branch,
                    }
                )

        # 2. Clean working tree check
        untracked_policy = "allow_non_colliding" if self.allow_untracked_files else "dirty"
        if root is None:
            checks.append(
                {
                    "order": 2,
                    "name": "clean_working_tree",
                    "code": "DIRTY_WORKING_TREE",
                    "passed": False,
                    "detail": f"Unable to inspect working tree: {root_err}",
                    "dirty_file_count": 0,
                    "tracked_dirty_count": 0,
                    "untracked_count": 0,
                    "untracked_policy": untracked_policy,
                }
            )
        else:
            st_proc = run_git_sync(root, ["status", "--porcelain"])
            if st_proc.returncode != 0:
                checks.append(
                    {
                        "order": 2,
                        "name": "clean_working_tree",
                        "code": "DIRTY_WORKING_TREE",
                        "passed": False,
                        "detail": f"git status --porcelain failed: {sanitize_rsi_text(st_proc.stderr, max_len=160)}",
                        "dirty_file_count": 0,
                        "tracked_dirty_count": 0,
                        "untracked_count": 0,
                        "untracked_policy": untracked_policy,
                    }
                )
            else:
                tracked_dirty, untracked_lines = parse_git_porcelain(st_proc.stdout)
                dirty_total = len(tracked_dirty) + (0 if self.allow_untracked_files else len(untracked_lines))
                if dirty_total > 0:
                    sample_items = [ln.strip() for ln in (*tracked_dirty, *untracked_lines)][:5]
                    checks.append(
                        {
                            "order": 2,
                            "name": "clean_working_tree",
                            "code": "DIRTY_WORKING_TREE",
                            "passed": False,
                            "detail": (
                                f"Working tree has {dirty_total} uncommitted changes "
                                f"({len(tracked_dirty)} tracked, {len(untracked_lines)} untracked; "
                                f"untracked_policy={untracked_policy}): {'; '.join(sample_items)}"
                            ),
                            "dirty_file_count": dirty_total,
                            "tracked_dirty_count": len(tracked_dirty),
                            "untracked_count": len(untracked_lines),
                            "untracked_policy": untracked_policy,
                        }
                    )
                else:
                    checks.append(
                        {
                            "order": 2,
                            "name": "clean_working_tree",
                            "code": "DIRTY_WORKING_TREE",
                            "passed": True,
                            "detail": f"Working tree clean (0 uncommitted files; untracked_policy={untracked_policy}).",
                            "dirty_file_count": 0,
                            "tracked_dirty_count": 0,
                            "untracked_count": len(untracked_lines),
                            "untracked_policy": untracked_policy,
                        }
                    )

        # 3. Target run status == ready_to_merge
        run: dict[str, Any] | None = None
        if self.memory is None or not hasattr(self.memory, "get_rsi_run"):
            checks.append(
                {
                    "order": 3,
                    "name": "run_status",
                    "code": "RUN_NOT_FOUND",
                    "passed": False,
                    "detail": "RSI ledger (MemoryStore) is unavailable.",
                }
            )
        else:
            run = self.memory.get_rsi_run(rid)
            if run is None:
                checks.append(
                    {
                        "order": 3,
                        "name": "run_status",
                        "code": "RUN_NOT_FOUND",
                        "passed": False,
                        "detail": f"RSI run #{rid} not found.",
                    }
                )
            else:
                status_val = str(run.get("status") or "").strip()
                status_ok = status_val == "ready_to_merge"
                checks.append(
                    {
                        "order": 3,
                        "name": "run_status",
                        "code": "INVALID_RUN_STATUS",
                        "passed": status_ok,
                        "detail": (
                            f"RSI run #{rid} status is 'ready_to_merge'."
                            if status_ok
                            else f"RSI run #{rid} status is {status_val!r}, expected 'ready_to_merge'."
                        ),
                        "status": status_val,
                    }
                )

        # 4. Verification scorecard all_passed == true
        ver = run.get("verification") if isinstance(run, Mapping) else None
        all_passed_val = ver.get("all_passed") if isinstance(ver, Mapping) else None
        ver_ok = all_passed_val is True
        checks.append(
            {
                "order": 4,
                "name": "verification_passed",
                "code": "VERIFICATION_NOT_PASSED",
                "passed": ver_ok,
                "detail": (
                    "Verification scorecard has all_passed=true."
                    if ver_ok
                    else f"Verification scorecard all_passed is {all_passed_val!r} (must be true)."
                ),
                "all_passed": all_passed_val is True,
            }
        )

        # 5. Worktree branch exists and merges cleanly
        branch_name = str(run.get("branch_name") or "").strip() if isinstance(run, Mapping) else ""
        if root is None:
            checks.append(
                {
                    "order": 5,
                    "name": "worktree_branch_mergeable",
                    "code": "BRANCH_NOT_MERGEABLE",
                    "passed": False,
                    "detail": f"Cannot verify worktree branch: {root_err}",
                }
            )
        elif not branch_name:
            checks.append(
                {
                    "order": 5,
                    "name": "worktree_branch_mergeable",
                    "code": "BRANCH_NOT_MERGEABLE",
                    "passed": False,
                    "detail": f"RSI run #{rid} has no worktree branch_name recorded.",
                }
            )
        else:
            br_ref = f"refs/heads/{branch_name}"
            verify_br = run_git_sync(root, ["rev-parse", "--verify", "--quiet", br_ref])
            if verify_br.returncode != 0:
                checks.append(
                    {
                        "order": 5,
                        "name": "worktree_branch_mergeable",
                        "code": "BRANCH_NOT_MERGEABLE",
                        "passed": False,
                        "detail": f"Worktree branch {branch_name!r} does not exist.",
                        "branch_name": branch_name,
                    }
                )
            else:
                expected_ref = (
                    f"refs/heads/{self.expected_target_branch}"
                    if self.expected_target_branch
                    and run_git_sync(
                        root,
                        ["rev-parse", "--verify", "--quiet", f"refs/heads/{self.expected_target_branch}"],
                    ).returncode
                    == 0
                    else "HEAD"
                )
                mb_proc = run_git_sync(root, ["merge-base", expected_ref, br_ref])
                if mb_proc.returncode != 0 or not mb_proc.stdout.strip():
                    checks.append(
                        {
                            "order": 5,
                            "name": "worktree_branch_mergeable",
                            "code": "BRANCH_NOT_MERGEABLE",
                            "passed": False,
                            "detail": f"Worktree branch {branch_name!r} shares no common ancestor with {expected_ref!r}.",
                            "branch_name": branch_name,
                        }
                    )
                else:
                    ahead_proc = run_git_sync(root, ["rev-list", "--count", f"{expected_ref}..{br_ref}"])
                    try:
                        ahead_count = int((ahead_proc.stdout or "0").strip()) if ahead_proc.returncode == 0 else 0
                    except ValueError:
                        ahead_count = 0
                    if ahead_count <= 0:
                        checks.append(
                            {
                                "order": 5,
                                "name": "worktree_branch_mergeable",
                                "code": "BRANCH_NOT_MERGEABLE",
                                "passed": False,
                                "detail": f"Worktree branch {branch_name!r} has 0 commits ahead of {expected_ref!r}.",
                                "branch_name": branch_name,
                            }
                        )
                    else:
                        ff_proc = run_git_sync(root, ["merge-base", "--is-ancestor", expected_ref, br_ref])
                        if ff_proc.returncode == 0:
                            merge_kind = "fast_forward"
                            mergeable = True
                            detail = f"Worktree branch {branch_name!r} is a fast-forward merge candidate ({ahead_count} commit(s) ahead)."
                        else:
                            mt_proc = run_git_sync(root, ["merge-tree", "--write-tree", expected_ref, br_ref])
                            if mt_proc.returncode == 0:
                                merge_kind = "three_way_clean"
                                mergeable = True
                                detail = f"Worktree branch {branch_name!r} merges cleanly onto {expected_ref!r} ({ahead_count} commit(s) ahead)."
                            else:
                                merge_kind = "conflict"
                                mergeable = False
                                conflict_info = sanitize_rsi_text(mt_proc.stdout or mt_proc.stderr, max_len=160, single_line=True)
                                detail = f"Worktree branch {branch_name!r} has merge conflicts against {expected_ref!r}: {conflict_info}"
                        checks.append(
                            {
                                "order": 5,
                                "name": "worktree_branch_mergeable",
                                "code": "BRANCH_NOT_MERGEABLE",
                                "passed": mergeable,
                                "detail": detail,
                                "branch_name": branch_name,
                                "merge_kind": merge_kind,
                            }
                        )

        failed_checks = [c for c in checks if not c["passed"]]
        failed_codes = [str(c["code"]) for c in failed_checks]
        if not failed_codes:
            error_code: str | None = None
            error_msg = ""
        else:
            error_code = failed_codes[0] if len(failed_codes) == 1 else "PRECONDITION_FAILED"
            error_msg = "Merge preconditions failed: " + " | ".join(
                f"[{c['code']}] {c['detail']}" for c in failed_checks
            )

        return {
            "ok": len(failed_checks) == 0,
            "run_id": rid,
            "error_code": error_code,
            "failed_codes": failed_codes,
            "checks": checks,
            "failed_checks": failed_checks,
            "error": error_msg,
        }

    async def check_merge_preconditions(self, run_id: int) -> dict[str, Any]:
        """Async wrapper around `check_merge_preconditions_sync`."""
        return await asyncio.to_thread(self.check_merge_preconditions_sync, int(run_id))

    def _merge_sync(
        self,
        run: dict[str, Any],
        *,
        rollback_sha_override: str | None = None,
    ) -> dict[str, Any]:
        root = assert_git_repo_root(self.repo_root)
        run_id = int(run["id"])
        branch_name = str(run.get("branch_name") or "").strip()
        if not branch_name:
            raise ValueError(f"RSI run #{run_id} has no branch_name recorded.")

        cur_branch_proc = run_git_sync(root, ["rev-parse", "--abbrev-ref", "HEAD"])
        target_branch = (cur_branch_proc.stdout or "").strip() if cur_branch_proc.returncode == 0 else ""
        if not target_branch or target_branch == "HEAD":
            raise RuntimeError("Repository is in detached HEAD state; refusing RSI merge.")
        if self.expected_target_branch and target_branch != self.expected_target_branch:
            raise RuntimeError(
                f"Active branch is {target_branch!r}, expected {self.expected_target_branch!r}. "
                "Switch to main before merging."
            )

        verify_branch = run_git_sync(root, ["rev-parse", "--verify", branch_name])
        if verify_branch.returncode != 0:
            raise RuntimeError(f"RSI branch {branch_name!r} no longer exists.")

        clean_ok, clean_reason = check_repo_clean_for_merge(
            root,
            branch_name=branch_name,
            allow_untracked_files=self.allow_untracked_files,
        )
        if not clean_ok:
            raise RuntimeError(clean_reason)

        sha_proc = run_git_sync(root, ["rev-parse", "HEAD"])
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            raise RuntimeError("Unable to resolve rollback_sha via git rev-parse HEAD.")
        current_head_sha = sha_proc.stdout.strip()

        eff_rollback_sha = str(rollback_sha_override or "").strip() or current_head_sha
        existing_merged_ids: list[int] = []
        if self.upgrade_state_path.is_file():
            try:
                existing_state = json.loads(self.upgrade_state_path.read_text(encoding="utf-8"))
                if isinstance(existing_state, Mapping) and not bool(existing_state.get("verified", False)):
                    prev_rb = str(existing_state.get("rollback_sha") or "").strip()
                    if prev_rb and not rollback_sha_override:
                        eff_rollback_sha = prev_rb
                    prev_ids = existing_state.get("merged_run_ids")
                    if isinstance(prev_ids, list):
                        existing_merged_ids = [int(x) for x in prev_ids if not isinstance(x, bool)]
                    elif existing_state.get("run_id") is not None:
                        existing_merged_ids = [int(existing_state["run_id"])]
            except Exception:
                pass
        if run_id not in existing_merged_ids:
            existing_merged_ids.append(run_id)

        title = sanitize_rsi_text(run.get("title", branch_name), max_len=120, single_line=True)
        merge_proc = run_git_sync(
            root,
            ["merge", "--no-ff", branch_name, "-m", f"Merge RSI #{run_id}: {title}"],
            timeout_s=45.0,
        )
        if merge_proc.returncode != 0:
            run_git_sync(root, ["merge", "--abort"])
            err = sanitize_rsi_text(merge_proc.stderr or merge_proc.stdout, max_len=400)
            raise RuntimeError(f"git merge {branch_name} failed and was aborted: {err}")

        new_sha_proc = run_git_sync(root, ["rev-parse", "HEAD"])
        merged_sha = (new_sha_proc.stdout or "").strip()

        started_at = _utc_now_iso()
        upgrade_state = {
            "rollback_sha": eff_rollback_sha,
            "merged_sha": merged_sha,
            "target_branch": target_branch,
            "run_id": run_id,
            "merged_run_ids": existing_merged_ids,
            "started_at": started_at,
            "verified": False,
        }
        # Persist upgrade_state BEFORE cleanup so a slow Windows worktree removal can NEVER
        # leave a completed merge unrecorded in upgrade_state.json / rsi_runs / rsi_backlog.
        _write_json_atomic(self.upgrade_state_path, upgrade_state)

        try:
            remove_worktree_and_branch(
                root,
                worktree_path=run.get("worktree_path"),
                branch_name=branch_name,
                delete_branch=True,
            )
        except Exception as exc:
            logger.warning(
                "Post-merge worktree cleanup failed for RSI #%s (%s); merge commit %s is preserved: %s",
                run_id,
                branch_name,
                merged_sha[:10],
                exc,
            )

        return upgrade_state

    async def request_deferred_restart(self) -> dict[str, Any]:
        """Trigger a single zero-blink hot-swap restart for one or more batched local merges."""
        supervised = self.is_supervised()
        if not self.upgrade_state_path.is_file():
            return {"ok": False, "restart_triggered": False, "reason": "no_pending_upgrade_state"}
        try:
            state_data = json.loads(self.upgrade_state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "restart_triggered": False, "reason": f"invalid_upgrade_state: {exc}"}
        if not isinstance(state_data, Mapping) or bool(state_data.get("verified", False)):
            return {"ok": False, "restart_triggered": False, "reason": "already_verified"}

        restart_triggered = False
        restart_deferred_for_chat = False
        if supervised and self.bus is not None:
            restart_triggered = True
            restart_deferred_for_chat = self._schedule_upgrade_restart(
                {
                    "run_id": state_data.get("run_id"),
                    "merged_run_ids": list(state_data.get("merged_run_ids") or []),
                    "rollback_sha": state_data.get("rollback_sha"),
                    "target_branch": state_data.get("target_branch", self.expected_target_branch or "main"),
                }
            )
        return {
            "ok": True,
            "supervised": supervised,
            "restart_triggered": restart_triggered,
            "restart_deferred_for_chat": restart_deferred_for_chat,
            "rollback_sha": state_data.get("rollback_sha"),
            "merged_run_ids": list(state_data.get("merged_run_ids") or []),
        }

    async def merge_and_activate(
        self,
        run_id: int,
        *,
        defer_restart: bool = False,
        rollback_sha_override: str | None = None,
    ) -> dict[str, Any]:
        """Merge a verified `ready_to_merge` RSI run into main and trigger (or defer) zero-blink restart."""
        if self.memory is None or not hasattr(self.memory, "get_rsi_run"):
            raise RuntimeError("RSI ledger (MemoryStore) is unavailable.")

        rid = int(run_id)
        if self.auto_checkout_target_branch and self.expected_target_branch:
            try:
                await asyncio.to_thread(
                    ensure_git_on_target_branch_sync,
                    self.repo_root,
                    target_branch=self.expected_target_branch,
                )
            except Exception as exc:
                logger.warning("Auto-checkout to %s skipped before merge: %s", self.expected_target_branch, exc)
        pre = await self.check_merge_preconditions(rid)
        if not pre["ok"]:
            raise MergePreconditionError(pre)

        run = await asyncio.to_thread(self.memory.get_rsi_run, rid)
        if run is None:
            raise LookupError(f"RSI run #{rid} not found.")

        upgrade_state = await asyncio.to_thread(
            self._merge_sync,
            run,
            rollback_sha_override=rollback_sha_override,
        )

        await asyncio.to_thread(
            self.memory.update_rsi_run,
            int(run_id),
            status="merged",
            worktree_path=None,
            merge_commit_sha=upgrade_state.get("merged_sha"),
            error=None,
        )
        if hasattr(self.memory, "log_activity"):
            summary = sanitize_rsi_text(
                f"Merged RSI #{run_id} ({run.get('title', '')}) into {upgrade_state['target_branch']} "
                f"(rollback={upgrade_state['rollback_sha'][:10]})",
                max_len=240,
                single_line=True,
            )
            await asyncio.to_thread(
                self.memory.log_activity,
                "rsi_merged",
                summary,
                target_ids=[int(run_id)],
                trigger_source="rsi",
            )

        supervised = self.is_supervised()
        restart_triggered = False
        restart_deferred_for_chat = False
        if supervised and self.bus is not None and not defer_restart:
            restart_triggered = True
            restart_deferred_for_chat = self._schedule_upgrade_restart(
                {
                    "run_id": int(run_id),
                    "merged_run_ids": list(upgrade_state.get("merged_run_ids") or [int(run_id)]),
                    "rollback_sha": upgrade_state["rollback_sha"],
                    "target_branch": upgrade_state["target_branch"],
                }
            )

        return {
            "ok": True,
            "run_id": int(run_id),
            "title": run.get("title", ""),
            "rollback_sha": upgrade_state["rollback_sha"],
            "merged_sha": upgrade_state["merged_sha"],
            "target_branch": upgrade_state["target_branch"],
            "upgrade_state_path": str(self.upgrade_state_path),
            "supervised": supervised,
            "restart_triggered": restart_triggered,
            "restart_deferred": bool(defer_restart),
            "restart_deferred_for_chat": restart_deferred_for_chat,
            "message": (
                f"Merged RSI #{run_id} into {upgrade_state['target_branch']}. Restart deferred until parallel batch finishes."
                if defer_restart
                else (
                    f"Merged RSI #{run_id} into {upgrade_state['target_branch']}. Hot-swap restart will run once this reply finishes (avatar stays live)."
                    if restart_deferred_for_chat
                    else (
                        f"Merged RSI #{run_id} into {upgrade_state['target_branch']}. Hot-swapping backend now (avatar stays live)."
                        if restart_triggered
                        else f"Merged RSI #{run_id} into {upgrade_state['target_branch']}. Restart Desktop Friend (or launch via launcher.py) to activate."
                    )
                )
            ),
        }

    async def reject_run(self, run_id: int, *, reason: str = "Rejected by user") -> dict[str, Any]:
        """Discard a candidate RSI run and cleanly remove its sibling worktree and branch."""
        if self.memory is None or not hasattr(self.memory, "get_rsi_run"):
            raise RuntimeError("RSI ledger (MemoryStore) is unavailable.")

        run = await asyncio.to_thread(self.memory.get_rsi_run, int(run_id))
        if run is None:
            raise LookupError(f"RSI run #{run_id} not found.")
        status = str(run.get("status", ""))
        if status == "merged":
            raise ValueError(f"RSI run #{run_id} is already merged and cannot be rejected.")

        await asyncio.to_thread(
            remove_worktree_and_branch,
            self.repo_root,
            worktree_path=run.get("worktree_path"),
            branch_name=run.get("branch_name"),
            delete_branch=True,
        )
        clean_reason = sanitize_rsi_text(reason, max_len=240, single_line=True) or "Rejected by user"
        await asyncio.to_thread(
            self.memory.update_rsi_run,
            int(run_id),
            status="rejected",
            worktree_path=None,
            error=clean_reason,
        )
        if hasattr(self.memory, "log_activity"):
            await asyncio.to_thread(
                self.memory.log_activity,
                "rsi_rejected",
                sanitize_rsi_text(f"Rejected RSI #{run_id} ({run.get('title', '')}): {clean_reason}", max_len=240, single_line=True),
                target_ids=[int(run_id)],
                trigger_source="rsi",
            )
        return {
            "ok": True,
            "run_id": int(run_id),
            "status": "rejected",
            "title": run.get("title", ""),
        }
