from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import inspect
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
from typing import Any, Literal
import uuid

from core.bus import Event, EventBus, Priority
from core.gate import ReactionIntent
from core.projects.agy_policy import (
    AgyPreflight,
    build_agy_session_policy,
    probe_agy_version,
    resolve_project_agy_prefix,
    scan_soft_denials,
    write_session_settings,
)
from core.projects.config import ProjectsConfig
from core.projects.jail import ProjectJail, ProjectJailError
from core.projects.proc_guard import ProcessTreeGuard
from core.projects.snapshot import capture_project_snapshot, diff_project_snapshots
from core.projects.verifier import ProjectVerifier
from core.rsi.native_builder import NativeWorktreeBuilder
from core.rsi.agy_session import (
    VALID_AGY_MODES,
    AgyAuthError,
    AgyError,
    AgyNotFoundError,
    AgyQuotaExhaustedError,
    AgyStepEvent,
    AgyStreamSession,
    AgyTimeoutError,
    check_agy_login_status,
)
from core.rsi.config import sanitize_rsi_text
from core.tools.workspace import (
    WorkspaceSecurityError,
    build_sanitized_subprocess_env,
    is_reparse_or_junction,
)

logger = logging.getLogger(__name__)

_BINARY_CACHE_TTL_S: float = 600.0
_AUTH_CACHE_TTL_S: float = 60.0
_PROGRESS_THROTTLE_S: float = 0.75
_MAX_EXTRA_DIRS: int = 4
_MAX_STEPS_MEMORY: int = 200
_MAX_STEPS_PERSISTED: int = 40
_STEP_PERSIST_INTERVAL: int = 10
_TERMINAL_RUN_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled", "timed_out", "quota_exhausted", "interrupted"}
)

_TASK_PREAMBLE: str = (
    "Work only inside the current project folder. Do not read or modify files outside it, "
    "and do not touch .env/secret files. When done, list the files you changed and summarize.\n\n"
)

_GITIGNORE_DEFAULT: str = (
    ".env*\n"
    "*.key\n"
    "*.pem\n"
    ".venv/\n"
    "node_modules/\n"
    "__pycache__/\n"
    "dist/\n"
    "build/\n"
)


def _format_version(ver: tuple[int, int, int] | None) -> str:
    if ver is None:
        return ""
    return f"{ver[0]}.{ver[1]}.{ver[2]}"


def _classify_jail_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if "no [projects.roots]" in msg or "no project roots" in msg:
        return "NO_PROJECT_ROOTS"
    if "was rejected" in msg:
        return "ROOT_REJECTED"
    if "unknown project root" in msg:
        return "UNKNOWN_ROOT"
    if "does not exist" in msg or "not a directory" in msg:
        if "project root" in msg:
            return "ROOT_REJECTED"
        return "PROJECT_MISSING"
    if (
        "must match" in msg
        or "reserved windows" in msg
        or "single safe folder" in msg
        or "must not be empty" in msg
        or "must not end with" in msg
        or "must be a string" in msg
    ):
        return "INVALID_NAME"
    return "PATH_BLOCKED"


class ProjectOrchestrator:
    """Async background orchestrator for user-owned project folders and sandboxed `agy` runs."""

    def __init__(
        self,
        *,
        config: ProjectsConfig,
        jail: ProjectJail,
        memory: Any,
        bus: EventBus | None = None,
        state: Any = None,
        brain: Any = None,
        rsi_orchestrator: Any = None,
        data_dir: Path,
        session_factory: Callable[..., Any] | None = None,
        now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        command_prefix: Sequence[str] | None = None,
    ) -> None:
        self.config = config
        self.jail = jail
        self.memory = memory
        self.bus = bus
        self.state = state
        self.brain = brain
        self.rsi_orchestrator = rsi_orchestrator
        self.data_dir = Path(data_dir).resolve(strict=False)
        self._custom_session_factory = session_factory
        self._now_utc_provider = now_utc_provider
        self._command_prefix = [str(p) for p in command_prefix] if command_prefix is not None else None
        self._companion_repo = Path(
            getattr(jail, "_project_root", Path(__file__).resolve().parents[2])
        ).resolve(strict=False)

        self._tasks: dict[int, asyncio.Task[dict[str, Any]]] = {}
        self._sessions: dict[int, Any] = {}
        self._guards: dict[int, ProcessTreeGuard] = {}
        self._project_locks: dict[int, asyncio.Lock] = {}
        self._project_merge_locks: dict[int, asyncio.Lock] = {}
        self._verifier = ProjectVerifier(max_parallel=2)
        self._create_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._starting: set[int] = set()
        self._run_projects: dict[int, int] = {}
        self._run_threads: dict[int, str] = {}
        self._live_steps: dict[int, deque[str]] = {}
        self._live_tool_errors: dict[int, list[str]] = {}
        self._bg_db_tasks: set[asyncio.Task[Any]] = set()

        self._finalized_runs: set[int] = set()
        self._finalize_lock = asyncio.Lock()
        self._cancelling_runs: set[int] = set()
        self._suppress_notify_runs: set[int] = set()
        self._bus_subscribed = False

        self._preflight_lock = asyncio.Lock()
        self._cached_bin_prefix: tuple[str, ...] | None = None
        self._cached_version: tuple[int, int, int] | None = None
        self._cached_bin_error: tuple[str, str] | None = None
        self._bin_cache_ts: float | None = None
        self._cached_auth_ok: bool | None = None
        self._cached_auth_detail: str = ""
        self._auth_cache_ts: float | None = None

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

    def _get_project_lock(self, project_id: int) -> asyncio.Lock:
        pid = int(project_id)
        lock = self._project_locks.get(pid)
        if lock is None:
            lock = asyncio.Lock()
            self._project_locks[pid] = lock
        return lock

    def _get_project_merge_lock(self, project_id: int) -> asyncio.Lock:
        pid = int(project_id)
        lock = self._project_merge_locks.get(pid)
        if lock is None:
            lock = asyncio.Lock()
            self._project_merge_locks[pid] = lock
        return lock

    def _can_use_native_fallback(self) -> bool:
        if not bool(getattr(self.config, "enable_native_fallback", True)):
            return False
        if self.brain is None or not hasattr(self.brain, "respond_with_tools"):
            return False
        if hasattr(self.brain, "_ordered_cloud_providers"):
            try:
                return bool(self.brain._ordered_cloud_providers(count_cooldown_skip=False))
            except Exception:
                return False
        return True

    @staticmethod
    def _git_project_sync(cwd: Path, args: list[str], *, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )

    def _create_project_worktree_sync(self, project_dir: Path, *, project_id: int, run_id: int) -> tuple[Path, str, str]:
        sha_proc = self._git_project_sync(project_dir, ["rev-parse", "HEAD"])
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            # Ensure initial commit exists if git repo was just initialized with no commits
            self._git_project_sync(project_dir, ["add", "-A"])
            self._git_project_sync(
                project_dir,
                ["-c", "user.name=Kiri Projects", "-c", "user.email=projects@desktop-friend.local", "commit", "--allow-empty", "-m", "Initial commit"],
            )
            sha_proc = self._git_project_sync(project_dir, ["rev-parse", "HEAD"])
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            raise RuntimeError(f"git rev-parse HEAD failed in {project_dir}: {sha_proc.stderr.strip()}")
        base_sha = sha_proc.stdout.strip()
        branch_name = f"kiri/task-{run_id}"
        wt_parent = (self.data_dir / "project_worktrees" / f"project_{project_id}").resolve()
        wt_parent.mkdir(parents=True, exist_ok=True)
        wt_path = (wt_parent / f"run_{run_id}").resolve()
        if wt_path.exists():
            self._git_project_sync(project_dir, ["worktree", "remove", "--force", str(wt_path)])
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
        proc = self._git_project_sync(project_dir, ["worktree", "add", "-b", branch_name, str(wt_path), base_sha], timeout_s=45.0)
        if proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed in {project_dir}: {(proc.stderr or proc.stdout).strip()}")
        return wt_path, branch_name, base_sha

    def _cleanup_project_worktree_sync(self, project_dir: Path, *, wt_path: Path | None, branch_name: str | None) -> None:
        if wt_path is not None and wt_path.exists():
            proc = self._git_project_sync(project_dir, ["worktree", "remove", "--force", str(wt_path)])
            if proc.returncode != 0 and wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            self._git_project_sync(project_dir, ["worktree", "prune"])
        if branch_name and branch_name.startswith("kiri/"):
            self._git_project_sync(project_dir, ["branch", "-D", branch_name])

    async def _merge_project_worktree(
        self,
        *,
        project_id: int,
        project_dir: Path,
        wt_path: Path,
        branch_name: str,
        run_id: int,
        task_text: str,
    ) -> tuple[bool, str | None, str | None]:
        """Commit worktree changes and serialize merge back onto project_dir's active branch."""
        st_proc = await asyncio.to_thread(self._git_project_sync, wt_path, ["status", "--porcelain"])
        if st_proc.returncode == 0 and st_proc.stdout.strip():
            await asyncio.to_thread(self._git_project_sync, wt_path, ["add", "-A"])
            title = sanitize_rsi_text(task_text, max_len=90, single_line=True)
            c_proc = await asyncio.to_thread(
                self._git_project_sync,
                wt_path,
                [
                    "-c", "user.name=Kiri Projects",
                    "-c", "user.email=projects@desktop-friend.local",
                    "commit", "-m", f"kiri(task-{run_id}): {title}",
                ],
            )
            if c_proc.returncode != 0:
                return False, None, f"git commit in worktree failed: {c_proc.stderr.strip()}"

        async with self._get_project_merge_lock(project_id):
            # Rebase/merge latest project HEAD into worktree first if HEAD moved
            head_proc = await asyncio.to_thread(self._git_project_sync, project_dir, ["rev-parse", "HEAD"])
            cur_head = (head_proc.stdout or "").strip()
            if cur_head:
                sync_proc = await asyncio.to_thread(
                    self._git_project_sync,
                    wt_path,
                    [
                        "-c", "user.name=Kiri Projects",
                        "-c", "user.email=projects@desktop-friend.local",
                        "merge", "--no-edit", cur_head,
                    ],
                )
                if sync_proc.returncode != 0:
                    if self._can_use_native_fallback():
                        diff_proc = await asyncio.to_thread(self._git_project_sync, wt_path, ["diff"])
                        native = NativeWorktreeBuilder(cwd=wt_path, repo_root=project_dir, brain=self.brain, rsi_mode=False)
                        async with native:
                            rep = await native.send_turn(
                                "Resolve all git merge conflicts in this worktree preserving both sides cleanly:\n"
                                + sanitize_rsi_text(diff_proc.stdout or sync_proc.stderr, max_len=8000)
                            )
                        if rep.status == "success":
                            await asyncio.to_thread(self._git_project_sync, wt_path, ["add", "-A"])
                            await asyncio.to_thread(
                                self._git_project_sync,
                                wt_path,
                                ["-c", "user.name=Kiri Projects", "-c", "user.email=projects@desktop-friend.local", "commit", "-m", f"Resolve conflict for task #{run_id}"],
                            )
                        else:
                            await asyncio.to_thread(self._git_project_sync, wt_path, ["merge", "--abort"])
                            return False, None, "Merge conflict could not be auto-resolved."
                    else:
                        await asyncio.to_thread(self._git_project_sync, wt_path, ["merge", "--abort"])
                        return False, None, f"Merge conflict with project HEAD: {sync_proc.stderr.strip()}"

            m_proc = await asyncio.to_thread(
                self._git_project_sync,
                project_dir,
                [
                    "-c", "user.name=Kiri Projects",
                    "-c", "user.email=projects@desktop-friend.local",
                    "merge", "--no-ff", branch_name, "-m", f"Merge project task #{run_id}",
                ],
                timeout_s=45.0,
            )
            if m_proc.returncode != 0:
                await asyncio.to_thread(self._git_project_sync, project_dir, ["merge", "--abort"])
                return False, None, f"git merge {branch_name} failed: {sanitize_rsi_text(m_proc.stderr or m_proc.stdout, max_len=240)}"
            new_sha_proc = await asyncio.to_thread(self._git_project_sync, project_dir, ["rev-parse", "HEAD"])
            merged_sha = (new_sha_proc.stdout or "").strip() or None
            await asyncio.to_thread(self._cleanup_project_worktree_sync, project_dir, wt_path=wt_path, branch_name=branch_name)
            return True, merged_sha, None

    def _get_create_lock(self, root_alias: str, slug: str) -> asyncio.Lock:
        key = (str(root_alias).strip().lower(), str(slug).strip().lower())
        lock = self._create_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._create_locks[key] = lock
        return lock

    def _find_existing_project_sync(
        self,
        root_alias: str,
        slug: str,
        target: Path,
    ) -> dict[str, Any] | None:
        if self.memory is None:
            return None
        exact = self.memory.get_project_by_slug(root_alias, slug)
        if exact is not None:
            return exact
        if not hasattr(self.memory, "list_projects"):
            return None
        alias_low = str(root_alias).strip().lower()
        slug_low = str(slug).strip().lower()
        target_norm = os.path.normcase(str(Path(target).resolve(strict=False)))
        is_nt = os.name == "nt"
        for row in self.memory.list_projects(status=None, limit=10_000):
            row_alias = str(row.get("root_alias", "")).strip().lower()
            row_slug = str(row.get("slug", "")).strip().lower()
            row_path_norm = os.path.normcase(str(Path(str(row.get("abs_path", ""))).resolve(strict=False)))
            if is_nt and row_alias == alias_low and row_slug == slug_low:
                return row
            if row_path_norm == target_norm:
                return row
        return None

    def is_busy(self, project_id: int | None = None) -> bool:
        if project_id is None:
            return bool(self._starting or any(not t.done() for t in self._tasks.values()))
        pid = int(project_id)
        if pid in self._starting:
            return True
        for rid, active_pid in self._run_projects.items():
            if active_pid == pid:
                task = self._tasks.get(rid)
                if task is not None and not task.done():
                    return True
        return False

    def active_run_ids(self) -> tuple[int, ...]:
        return tuple(sorted(rid for rid, task in self._tasks.items() if not task.done()))

    def _emit_event(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        priority: Priority = Priority.NORMAL,
    ) -> None:
        if self.bus is None:
            return
        self.bus.emit_nowait(
            Event(
                topic=topic,
                payload=payload,
                source="project_orchestrator",
                priority=priority,
            )
        )

    def _notify_breakpoint_bubble(self, text: str, *, pose: str = "copilot") -> None:
        if self.bus is None:
            return
        snark_locked = bool(getattr(self.state, "snark_locked", False)) if self.state is not None else False
        frustration = bool(getattr(self.state, "frustration_active", False)) if self.state is not None else False
        eff_pose = "grounded" if (snark_locked or frustration) else pose
        intent = ReactionIntent(
            rule_id="project_orchestrator",
            category="project_update",
            pose=eff_pose,
            mood=eff_pose,
            text=sanitize_rsi_text(text, max_len=240, single_line=True),
            priority=Priority.LOW,
            user_triggered=False,
            require_breakpoint=True,
            preserve_text_when_grounded=True,
        )
        self._emit_event("reaction.intent", intent.to_payload(), priority=Priority.LOW)

    async def start(self) -> None:
        if self.memory is not None and hasattr(self.memory, "recover_interrupted_project_runs"):
            recovered = await asyncio.to_thread(
                self.memory.recover_interrupted_project_runs,
                self._now_utc(),
            )
            if recovered:
                logger.info("Recovered %d interrupted project run(s) at startup", recovered)

        if self.bus is not None and not self._bus_subscribed:
            self.bus.subscribe(
                "project.cancel.requested",
                self._on_cancel_requested,
                priority=Priority.HIGH,
                name="project_orchestrator.cancel_requested",
            )
            self._bus_subscribed = True

    async def _on_cancel_requested(self, ev: Event) -> None:
        payload = ev.payload if isinstance(ev.payload, Mapping) else {}
        if str(payload.get("provenance", "")).strip() != "user_explicit":
            logger.warning("Ignoring project.cancel.requested without user_explicit provenance")
            return
        raw_id = payload.get("run_id")
        if isinstance(raw_id, bool):
            return
        try:
            rid = int(raw_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        if rid <= 0:
            return
        await self.cancel_run(rid, reason="user_cancel_event")

    async def stop(self, *, timeout_s: float = 5.0) -> None:
        eff_timeout = max(0.5, float(timeout_s))
        active_items = list(self._tasks.items())
        for rid, _task in active_items:
            self._cancelling_runs.add(rid)
            self._suppress_notify_runs.add(rid)

        for rid, _task in active_items:
            guard = self._guards.get(rid)
            if guard is not None:
                try:
                    await guard.kill_tree(timeout_s=eff_timeout)
                except Exception:
                    logger.debug("Guard kill_tree failed during stop for run #%d", rid, exc_info=True)

        pending_tasks = [task for _rid, task in active_items if not task.done()]
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending_tasks, return_exceptions=True),
                    timeout=eff_timeout,
                )
            except TimeoutError:
                logger.warning("Timed out waiting for %d cancelled project task(s) to stop", len(pending_tasks))

        # Close any sessions still lingering if tasks timed out
        for rid, session in list(self._sessions.items()):
            try:
                await session.close(force=True)
            except Exception:
                logger.debug("Session close failed during stop for run #%d", rid, exc_info=True)

        # Ensure no queued/starting/running rows remain in the ledger
        for rid, _task in active_items:
            await self._ensure_cancelled_finalized(rid, reason="Shutdown", notify=False)

        if self.memory is not None and hasattr(self.memory, "list_project_runs"):
            try:
                recent = await asyncio.to_thread(self.memory.list_project_runs, limit=50)
                for row in recent:
                    if str(row.get("status", "")) in ("queued", "starting", "running"):
                        await self._ensure_cancelled_finalized(
                            int(row["id"]),
                            reason="Shutdown",
                            notify=False,
                        )
            except Exception:
                logger.debug("Failed sweeping active DB project runs during stop()", exc_info=True)

        if self._bg_db_tasks:
            for bt in list(self._bg_db_tasks):
                bt.cancel()
            await asyncio.gather(*list(self._bg_db_tasks), return_exceptions=True)
            self._bg_db_tasks.clear()

        self._tasks.clear()
        self._sessions.clear()
        self._guards.clear()
        self._run_projects.clear()
        self._starting.clear()
        self._live_steps.clear()
        self._live_tool_errors.clear()

    async def preflight(self, *, force: bool = False) -> AgyPreflight:
        async with self._preflight_lock:
            now_mono = time.monotonic()

            bin_fresh = (
                not force
                and self._bin_cache_ts is not None
                and (now_mono - self._bin_cache_ts) < _BINARY_CACHE_TTL_S
            )
            if not bin_fresh:
                self._cached_bin_error = None
                rsi_cfg = getattr(self.rsi_orchestrator, "config", None)
                try:
                    if self._command_prefix is not None:
                        prefix_list = list(self._command_prefix)
                    else:
                        prefix_list = resolve_project_agy_prefix(self.config, rsi_cfg=rsi_cfg)
                    self._cached_bin_prefix = tuple(prefix_list)
                except AgyNotFoundError as exc:
                    self._cached_bin_prefix = ()
                    self._cached_version = None
                    self._cached_bin_error = ("AGY_NOT_FOUND", str(exc))
                    self._bin_cache_ts = now_mono
                    self._auth_cache_ts = None
                    return AgyPreflight(
                        ok=False,
                        binary_prefix=(),
                        version=None,
                        version_str="",
                        auth_ok=False,
                        error_code="AGY_NOT_FOUND",
                        detail=str(exc),
                    )

                ver = await probe_agy_version(self._cached_bin_prefix, timeout_s=5.0)
                self._cached_version = ver
                if ver is None:
                    detail = (
                        f"Could not determine agy CLI version (required >= {_format_version(self.config.min_agy_version)})."
                    )
                    self._cached_bin_error = ("AGY_VERSION_TOO_OLD", detail)
                elif ver < self.config.min_agy_version:
                    detail = (
                        f"agy CLI version {_format_version(ver)} is below minimum "
                        f"{_format_version(self.config.min_agy_version)}."
                    )
                    self._cached_bin_error = ("AGY_VERSION_TOO_OLD", detail)
                self._bin_cache_ts = now_mono

            if self._cached_bin_error is not None:
                err_code, err_detail = self._cached_bin_error
                return AgyPreflight(
                    ok=False,
                    binary_prefix=self._cached_bin_prefix or (),
                    version=self._cached_version,
                    version_str=_format_version(self._cached_version),
                    auth_ok=False,
                    error_code=err_code,
                    detail=err_detail,
                )

            auth_fresh = (
                not force
                and self._auth_cache_ts is not None
                and (now_mono - self._auth_cache_ts) < _AUTH_CACHE_TTL_S
            )
            if not auth_fresh:
                prefix = self._cached_bin_prefix or ()
                auth_ok, auth_detail = await check_agy_login_status(
                    agy_binary=self.config.agy_binary,
                    command_prefix=list(prefix) if prefix else None,
                    timeout_s=5.0,
                )
                self._cached_auth_ok = bool(auth_ok)
                self._cached_auth_detail = str(auth_detail or "")
                self._auth_cache_ts = now_mono

            ver_str = _format_version(self._cached_version)
            if not self._cached_auth_ok:
                return AgyPreflight(
                    ok=False,
                    binary_prefix=self._cached_bin_prefix or (),
                    version=self._cached_version,
                    version_str=ver_str,
                    auth_ok=False,
                    error_code="AGY_NOT_LOGGED_IN",
                    detail=self._cached_auth_detail or "agy CLI is not logged in.",
                )

            return AgyPreflight(
                ok=True,
                binary_prefix=self._cached_bin_prefix or (),
                version=self._cached_version,
                version_str=ver_str,
                auth_ok=True,
                error_code=None,
                detail=self._cached_auth_detail or "authenticated",
            )

    async def create_project(
        self,
        *,
        root_alias: str = "",
        name: str = "",
        abs_path: str | None = None,
        description: str | None = None,
        if_exists: Literal["fail", "adopt"] = "fail",
    ) -> dict[str, Any]:
        if not self.config.enabled:
            return {"ok": False, "error_code": "PROJECTS_DISABLED", "error": "Project execution is disabled."}
        if self.memory is None:
            return {"ok": False, "error_code": "PROJECTS_UNAVAILABLE", "error": "Memory ledger unavailable."}

        eff_if_exists = str(if_exists or "fail").strip().lower()
        if eff_if_exists not in ("fail", "adopt"):
            return {
                "ok": False,
                "error_code": "INVALID_NAME",
                "error": f"Invalid if_exists policy: {if_exists!r}",
            }

        try:
            if isinstance(abs_path, str) and abs_path.strip():
                alias, root_path, target, slug = self.jail.resolve_direct_path(abs_path)
                if name and name.strip():
                    slug = name.strip()
            else:
                slug = self.jail.validate_slug(name)
                alias, root_path, target = self.jail.resolve_new(root_alias, slug)
        except (ProjectJailError, WorkspaceSecurityError) as exc:
            return {"ok": False, "error_code": _classify_jail_error(exc), "error": str(exc)}

        clean_desc = (
            sanitize_rsi_text(description, max_len=2000)
            if isinstance(description, str) and description.strip()
            else ""
        )

        async with self._get_create_lock(alias, slug):
            # Check DB ledger BEFORE any disk mutation (including NTFS case-collisions)
            existing_db = await asyncio.to_thread(self._find_existing_project_sync, alias, slug, target)
            if existing_db is not None:
                if eff_if_exists == "fail":
                    return {
                        "ok": False,
                        "error_code": "EXISTS_NOT_EMPTY",
                        "error": f"Project '{alias}/{slug}' already exists in the projects ledger.",
                    }
                return await self._adopt_existing_db_row(
                    existing_db,
                    fallback_target=target,
                    alias=alias,
                    clean_desc=clean_desc,
                )

            created_on_disk = False
            origin: Literal["created", "adopted"] = "created"

            if target.exists() or is_reparse_or_junction(target):
                if is_reparse_or_junction(target) or not target.is_dir():
                    return {
                        "ok": False,
                        "error_code": "PATH_BLOCKED",
                        "error": f"Target path is not a safe directory: {target}",
                    }
                if eff_if_exists == "fail":
                    try:
                        has_entries = any(target.iterdir())
                    except OSError as exc:
                        return {"ok": False, "error_code": "PATH_BLOCKED", "error": str(exc)}
                    if has_entries:
                        return {
                            "ok": False,
                            "error_code": "EXISTS_NOT_EMPTY",
                            "error": f"Directory '{target}' already exists and is not empty.",
                        }
                    origin = "created"
                else:
                    origin = "adopted"
            else:
                if eff_if_exists == "adopt":
                    return {
                        "ok": False,
                        "error_code": "PROJECT_MISSING",
                        "error": f"Directory does not exist to adopt: {target}",
                    }
                try:
                    os.makedirs(target, exist_ok=True)
                    created_on_disk = True
                except FileExistsError:
                    if is_reparse_or_junction(target) or not target.is_dir():
                        return {
                            "ok": False,
                            "error_code": "PATH_BLOCKED",
                            "error": f"Target path is blocked: {target}",
                        }
                    try:
                        if any(target.iterdir()):
                            return {
                                "ok": False,
                                "error_code": "EXISTS_NOT_EMPTY",
                                "error": f"Directory '{target}' already exists and is not empty.",
                            }
                    except OSError as exc:
                        return {"ok": False, "error_code": "PATH_BLOCKED", "error": str(exc)}
                except OSError as exc:
                    return {"ok": False, "error_code": "PATH_BLOCKED", "error": f"Failed creating directory: {exc}"}

            # Post-mkdir TOCTOU verification
            try:
                resolved_disk = target.resolve(strict=True)
                if resolved_disk.parent != root_path.resolve(strict=True):
                    raise ProjectJailError(f"Project directory escaped root: {resolved_disk}")
                if is_reparse_or_junction(target) or is_reparse_or_junction(resolved_disk):
                    raise ProjectJailError(f"Symlink/junction detected at {target}")
                if not os.path.samefile(target, resolved_disk):
                    raise ProjectJailError(f"Target identity mismatch: {target}")
                resolved_target = self.jail.revalidate(target, alias)
            except (ProjectJailError, WorkspaceSecurityError, OSError) as exc:
                if created_on_disk:
                    try:
                        if target.is_dir() and not any(target.iterdir()):
                            os.rmdir(target)
                    except OSError:
                        pass
                return {"ok": False, "error_code": "PATH_BLOCKED", "error": str(exc)}

            git_initialized = (resolved_target / ".git").exists()
            if origin == "created":
                if self.config.bootstrap_readme:
                    readme_path = resolved_target / "README.md"
                    readme_body = f"# {slug}\n"
                    if clean_desc:
                        readme_body += f"\n{clean_desc}\n"
                    try:
                        with open(readme_path, "x", encoding="utf-8") as fh:
                            fh.write(readme_body)
                    except FileExistsError:
                        pass
                    except OSError as exc:
                        logger.warning("Failed writing bootstrap README.md in %s: %s", resolved_target, exc)

                if self.config.bootstrap_gitignore:
                    gi_path = resolved_target / ".gitignore"
                    try:
                        with open(gi_path, "x", encoding="utf-8") as fh:
                            fh.write(_GITIGNORE_DEFAULT)
                    except FileExistsError:
                        pass
                    except OSError as exc:
                        logger.warning("Failed writing bootstrap .gitignore in %s: %s", resolved_target, exc)

                if self.config.bootstrap_git_init and not git_initialized:
                    git_bin = shutil.which("git")
                    if git_bin:
                        try:
                            proc = await asyncio.create_subprocess_exec(
                                git_bin,
                                "init",
                                "-b",
                                "main",
                                cwd=str(resolved_target),
                                env=build_sanitized_subprocess_env(),
                                stdin=asyncio.subprocess.DEVNULL,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )
                            try:
                                await asyncio.wait_for(proc.communicate(), timeout=15.0)
                                if proc.returncode == 0 and (resolved_target / ".git").exists():
                                    git_initialized = True
                            except TimeoutError:
                                try:
                                    proc.kill()
                                    await proc.wait()
                                except Exception:
                                    pass
                        except OSError:
                            pass

            try:
                row = await asyncio.to_thread(
                    self.memory.create_project,
                    root_alias=alias,
                    slug=slug,
                    abs_path=str(resolved_target),
                    description=clean_desc,
                    origin=origin,
                    git_initialized=git_initialized,
                    status="active",
                    now=self._now_utc(),
                )
            except sqlite3.IntegrityError:
                existing_after = await asyncio.to_thread(self._find_existing_project_sync, alias, slug, target)
                if eff_if_exists == "adopt" and existing_after is not None:
                    return await self._adopt_existing_db_row(
                        existing_after,
                        fallback_target=target,
                        alias=alias,
                        clean_desc=clean_desc,
                    )
                return {
                    "ok": False,
                    "error_code": "EXISTS_NOT_EMPTY",
                    "error": f"Project '{alias}/{slug}' already exists in the projects ledger.",
                }

            pid = int(row["id"])
            return {
                "ok": True,
                "project_id": pid,
                "root": alias,
                "slug": str(row["slug"]),
                "path": str(resolved_target),
                "workspace_alias": f"project_{pid}",
                "origin": origin,
                "git_initialized": bool(git_initialized),
            }

    async def _adopt_existing_db_row(
        self,
        existing_db: Mapping[str, Any],
        *,
        fallback_target: Path,
        alias: str,
        clean_desc: str,
    ) -> dict[str, Any]:
        cand_path = Path(str(existing_db.get("abs_path") or fallback_target))
        if is_reparse_or_junction(cand_path) or not cand_path.exists() or not cand_path.is_dir():
            return {
                "ok": False,
                "error_code": "PATH_BLOCKED" if is_reparse_or_junction(cand_path) else "PROJECT_MISSING",
                "error": f"Project directory cannot be adopted: {cand_path}",
            }
        try:
            resolved_target = self.jail.revalidate(cand_path, str(existing_db.get("root_alias") or alias))
        except (ProjectJailError, WorkspaceSecurityError) as exc:
            return {"ok": False, "error_code": _classify_jail_error(exc), "error": str(exc)}

        git_init = (resolved_target / ".git").exists()
        upd_kwargs: dict[str, Any] = {
            "abs_path": str(resolved_target),
            "git_initialized": git_init,
            "status": "active",
            "now": self._now_utc(),
        }
        if clean_desc:
            upd_kwargs["description"] = clean_desc
        row = await asyncio.to_thread(self.memory.update_project, int(existing_db["id"]), **upd_kwargs)
        assert row is not None
        pid = int(row["id"])
        return {
            "ok": True,
            "project_id": pid,
            "root": str(row["root_alias"]),
            "slug": str(row["slug"]),
            "path": str(resolved_target),
            "workspace_alias": f"project_{pid}",
            "origin": row["origin"],
            "git_initialized": bool(row["git_initialized"]),
        }

    def _validate_task_text(self, task: str) -> tuple[str | None, dict[str, Any] | None]:
        if isinstance(task, bool) or not isinstance(task, str):
            return None, {"ok": False, "error_code": "INVALID_TASK", "error": "Task must be a non-empty string."}
        raw = task.strip()
        if not raw:
            return None, {"ok": False, "error_code": "INVALID_TASK", "error": "Task must not be empty."}
        if len(raw) > 8000:
            return None, {
                "ok": False,
                "error_code": "INVALID_TASK",
                "error": "Task exceeds maximum length of 8000 characters.",
            }
        if raw.startswith("/"):
            return None, {
                "ok": False,
                "error_code": "INVALID_TASK",
                "error": "Slash commands (starting with '/') are forbidden in agy tasks.",
            }
        clean = sanitize_rsi_text(raw, max_len=8000)
        if not clean or clean.startswith("/"):
            return None, {"ok": False, "error_code": "INVALID_TASK", "error": "Task is invalid after sanitization."}
        return clean, None

    async def start_run(
        self,
        *,
        project_id: int,
        task: str,
        mode: str | None = None,
        trigger_source: str = "user_chat",
        extra_dirs: Sequence[Path | str] = (),
        parent_run_id: int | None = None,
        conversation_id: str | None = None,
        thread_id: str = "default",
        isolate_worktree: bool = False,
        batch_id: str | None = None,
        auto_merge_worktree: bool = True,
    ) -> dict[str, Any]:
        if not self.config.enabled:
            return {"ok": False, "error_code": "PROJECTS_DISABLED", "error": "Project execution is disabled."}
        if self.config.transport != "stream":
            return {
                "ok": False,
                "error_code": "UNSUPPORTED_TRANSPORT",
                "error": "ACP transport requires Phase B after spike V5 passes.",
            }
        if self.memory is None:
            return {"ok": False, "error_code": "PROJECTS_UNAVAILABLE", "error": "Memory ledger unavailable."}
        if self._is_privacy_active():
            return {
                "ok": False,
                "error_code": "PRIVACY_MODE",
                "error": "Privacy mode is active; cloud agy project runs are blocked.",
            }

        eff_mode = str(mode or self.config.default_mode).strip().lower()
        if eff_mode not in VALID_AGY_MODES:
            return {"ok": False, "error_code": "MODE_NOT_ALLOWED", "error": f"Invalid agy mode: {mode!r}"}
        if eff_mode == "auto" and not self.config.allow_auto_mode:
            return {
                "ok": False,
                "error_code": "MODE_NOT_ALLOWED",
                "error": "Auto mode is disabled in [projects].allow_auto_mode.",
            }

        clean_task, task_err = self._validate_task_text(task)
        if task_err is not None or clean_task is None:
            return task_err or {"ok": False, "error_code": "INVALID_TASK", "error": "Invalid task."}

        pid = int(project_id)
        if self.config.exclusive_with_rsi and self.rsi_orchestrator is not None:
            is_rsi_busy = getattr(self.rsi_orchestrator, "is_busy", None)
            if callable(is_rsi_busy) and bool(is_rsi_busy()):
                return {
                    "ok": False,
                    "error_code": "RSI_BUSY",
                    "error": "An RSI upgrade run is currently active and exclusive_with_rsi=true.",
                }

        active_count = sum(1 for t in self._tasks.values() if not t.done()) + len(self._starting)
        if active_count >= self.config.max_concurrent_runs:
            return {
                "ok": False,
                "error_code": "BUSY",
                "error": f"Maximum concurrent project runs reached ({self.config.max_concurrent_runs}).",
            }

        proj_lock = self._get_project_lock(pid)
        if not isolate_worktree and (proj_lock.locked() or self.is_busy(pid)):
            return {
                "ok": False,
                "error_code": "BUSY",
                "error": f"Project #{pid} already has an active run.",
            }

        # Reserve concurrency slot before first await to avoid race conditions
        slot_token = pid if not isolate_worktree else -(pid * 10000 + len(self._starting) + 1)
        self._starting.add(slot_token)
        try:
            async with proj_lock:
                if not isolate_worktree and self.is_busy(project_id=None) and (
                    any(
                        active_pid == pid and (t := self._tasks.get(rid)) is not None and not t.done()
                        for rid, active_pid in self._run_projects.items()
                    )
                ):
                    return {
                        "ok": False,
                        "error_code": "BUSY",
                        "error": f"Project #{pid} already has an active run.",
                    }

                proj = await asyncio.to_thread(self.memory.get_project, pid)
                if proj is None:
                    return {"ok": False, "error_code": "UNKNOWN_PROJECT", "error": f"Unknown project #{pid}."}
                if str(proj.get("status", "")) != "active":
                    return {
                        "ok": False,
                        "error_code": "PROJECT_MISSING",
                        "error": f"Project #{pid} is not active (status={proj.get('status')}).",
                    }

                try:
                    project_dir = self.jail.revalidate(Path(str(proj["abs_path"])), str(proj["root_alias"]))
                except (ProjectJailError, WorkspaceSecurityError) as exc:
                    return {
                        "ok": False,
                        "error_code": "PROJECT_MISSING" if "does not exist" in str(exc).lower() else "PATH_BLOCKED",
                        "error": str(exc),
                    }

                if isolate_worktree and not (project_dir / ".git").exists():
                    return {
                        "ok": False,
                        "error_code": "NOT_A_GIT_REPO",
                        "error": f"Project #{pid} is not git-initialized; parallel worktree isolation requires git.",
                    }

                # Validate & deduplicate extra_dirs (max 4, excluding project_dir)
                if isinstance(extra_dirs, (str, bytes, os.PathLike)):
                    return {
                        "ok": False,
                        "error_code": "INVALID_EXTRA_DIR",
                        "error": "extra_dirs must be a sequence of paths.",
                    }
                dedup_extra: list[Path] = []
                seen_extra: set[str] = {os.path.normcase(str(project_dir.resolve(strict=False)))}
                for raw_dir in extra_dirs:
                    cand_dir = Path(raw_dir)
                    if not cand_dir.is_dir() or is_reparse_or_junction(cand_dir):
                        return {
                            "ok": False,
                            "error_code": "INVALID_EXTRA_DIR",
                            "error": f"Invalid extra directory: {cand_dir}",
                        }
                    res_extra = cand_dir.resolve(strict=True)
                    norm = os.path.normcase(str(res_extra))
                    if norm in seen_extra:
                        continue
                    seen_extra.add(norm)
                    dedup_extra.append(res_extra)
                if len(dedup_extra) > _MAX_EXTRA_DIRS:
                    return {
                        "ok": False,
                        "error_code": "INVALID_EXTRA_DIR",
                        "error": f"At most {_MAX_EXTRA_DIRS} extra directories are allowed.",
                    }

                # Daily cap check
                cap = self.config.max_project_runs_per_day
                if cap == 0:
                    return {
                        "ok": False,
                        "error_code": "DAILY_CAP",
                        "error": "Daily project run cap is 0.",
                    }
                if cap > 0:
                    now_utc = self._now_utc()
                    day_start = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
                    used_today = await asyncio.to_thread(self.memory.count_project_runs_since, day_start)
                    if used_today >= cap:
                        return {
                            "ok": False,
                            "error_code": "DAILY_CAP",
                            "error": f"Daily project run cap reached ({used_today}/{cap}).",
                        }

                # Preflight check (allow native fallback if agy is unavailable and cloud brain is configured)
                pf = await self.preflight()
                use_native = False
                if not pf.ok:
                    if self._can_use_native_fallback() and pf.error_code in ("AGY_NOT_FOUND", "AGY_AUTH_FAILED", "AGY_VERSION_TOO_OLD"):
                        use_native = True
                    else:
                        return {
                            "ok": False,
                            "error_code": pf.error_code or "AGY_NOT_FOUND",
                            "error": pf.detail,
                        }

                now_utc = self._now_utc()
                run_row = await asyncio.to_thread(
                    self.memory.create_project_run,
                    project_id=pid,
                    task=clean_task,
                    mode=eff_mode,
                    trigger_source=trigger_source,
                    transport=self.config.transport,
                    status="queued",
                    parent_run_id=parent_run_id,
                    agy_conversation_id=conversation_id,
                    batch_id=batch_id,
                    builder_backend="native" if use_native else "agy",
                    now=now_utc,
                )
                run_id = int(run_row["id"])
                slug = str(proj["slug"])
                eff_tid = str(thread_id or "default").strip() or "default"

                self._run_projects[run_id] = pid
                self._run_threads[run_id] = eff_tid
                if len(self._run_threads) > 500:
                    oldest_rid = next(iter(self._run_threads))
                    if oldest_rid != run_id:
                        self._run_threads.pop(oldest_rid, None)
                self._live_steps[run_id] = deque(maxlen=_MAX_STEPS_MEMORY)
                task_obj = asyncio.create_task(
                    self._run_body(
                        run_id=run_id,
                        project_id=pid,
                        root_alias=str(proj["root_alias"]),
                        slug=slug,
                        project_dir=project_dir,
                        task_text=clean_task,
                        mode=eff_mode,
                        extra_dirs=tuple(dedup_extra),
                        conversation_id=conversation_id,
                        preflight=pf,
                        thread_id=eff_tid,
                        isolate_worktree=isolate_worktree,
                        auto_merge_worktree=auto_merge_worktree,
                        use_native_initial=use_native,
                    ),
                    name=f"desktop_friend:project_run:{run_id}",
                )
                self._tasks[run_id] = task_obj
        finally:
            self._starting.discard(slot_token)

        out: dict[str, Any] = {
            "ok": True,
            "queued": True,
            "run_id": run_id,
            "project_id": pid,
            "slug": slug,
            "mode": eff_mode,
            "status": "queued",
            "isolate_worktree": bool(isolate_worktree),
            "batch_id": batch_id,
            "builder_backend": "native" if use_native else "agy",
            "thread_id": self._run_threads.get(run_id, "default"),
        }
        if parent_run_id is not None:
            out["parent_run_id"] = int(parent_run_id)
        return out

    async def start_batch(
        self,
        *,
        project_id: int,
        tasks: Sequence[str],
        mode: str | None = None,
        auto_merge: bool = True,
        trigger_source: str = "user_chat",
        thread_id: str = "default",
    ) -> dict[str, Any]:
        """Launch up to max_worktrees_per_project parallel git-worktree tasks on a single git project."""
        clean_tasks = [str(t).strip() for t in tasks if str(t).strip()]
        if not clean_tasks:
            return {"ok": False, "error_code": "INVALID_TASK", "error": "tasks must contain at least one non-empty task."}
        cap = min(int(self.config.max_concurrent_runs), int(getattr(self.config, "max_worktrees_per_project", 5)))
        if len(clean_tasks) > cap:
            clean_tasks = clean_tasks[:cap]
        batch_id = f"pbatch_{uuid.uuid4().hex[:8]}"
        launched: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for idx, t_text in enumerate(clean_tasks):
            res = await self.start_run(
                project_id=project_id,
                task=t_text,
                mode=mode,
                trigger_source=trigger_source,
                thread_id=thread_id,
                isolate_worktree=True,
                batch_id=batch_id,
                auto_merge_worktree=auto_merge,
            )
            if res.get("ok"):
                launched.append(res)
            else:
                errors.append({"index": idx, "error_code": res.get("error_code"), "error": res.get("error")})
        return {
            "ok": len(launched) > 0,
            "batch_id": batch_id,
            "project_id": int(project_id),
            "queued_count": len(launched),
            "runs": launched,
            "errors": errors,
        }

    async def continue_run(
        self,
        *,
        run_id: int,
        task: str,
        mode: str | None = None,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.config.enabled:
            return {"ok": False, "error_code": "PROJECTS_DISABLED", "error": "Project execution is disabled."}
        if self.memory is None:
            return {"ok": False, "error_code": "PROJECTS_UNAVAILABLE", "error": "Memory ledger unavailable."}

        rid = int(run_id)
        parent = await asyncio.to_thread(self.memory.get_project_run, rid)
        if parent is None:
            return {"ok": False, "error_code": "UNKNOWN_RUN", "error": f"Project run #{rid} not found."}
        if str(parent.get("status", "")) not in _TERMINAL_RUN_STATUSES:
            return {
                "ok": False,
                "error_code": "RUN_NOT_CONTINUABLE",
                "error": f"Project run #{rid} is still active (status={parent.get('status')}).",
            }
        conv_id = str(parent.get("agy_conversation_id") or "").strip()
        if not conv_id:
            return {
                "ok": False,
                "error_code": "RUN_NOT_CONTINUABLE",
                "error": f"Project run #{rid} has no agy_conversation_id to resume.",
            }

        eff_mode = str(mode).strip().lower() if mode is not None and str(mode).strip() else str(parent["mode"])
        eff_tid = str(thread_id or self._run_threads.get(rid) or "default").strip() or "default"
        return await self.start_run(
            project_id=int(parent["project_id"]),
            task=task,
            mode=eff_mode,
            trigger_source="user_chat",
            parent_run_id=rid,
            conversation_id=conv_id,
            thread_id=eff_tid,
        )

    def _create_session(
        self,
        *,
        project_dir: Path,
        mode: str,
        conversation_id: str | None,
        settings_path: Path,
        add_dirs: Sequence[Path],
        log_file: Path | None,
        preflight: AgyPreflight,
        sandbox: bool = False,
    ) -> Any:
        eff_agy_binary = self.config.agy_binary
        if not eff_agy_binary and preflight.binary_prefix:
            eff_agy_binary = preflight.binary_prefix[-1]

        if self._custom_session_factory is not None:
            factory_kwargs: dict[str, Any] = {
                "cwd": project_dir,
                "agy_binary": eff_agy_binary,
                "model": self.config.agy_model,
                "conversation_id": conversation_id,
                "turn_timeout_s": self.config.turn_timeout_s,
                "mode": mode,
                "settings_path": settings_path,
                "add_dirs": tuple(add_dirs),
                "log_file": log_file,
            }
            try:
                sig_params = inspect.signature(self._custom_session_factory).parameters
            except (TypeError, ValueError):
                sig_params = {}
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
            )
            if accepts_var_kw or "sandbox" in sig_params:
                factory_kwargs["sandbox"] = bool(sandbox)
            return self._custom_session_factory(**factory_kwargs)

        cmd_prefix: Sequence[str] | None = (
            self._command_prefix
            if self._command_prefix is not None
            else (list(preflight.binary_prefix) if preflight.binary_prefix else None)
        )
        return AgyStreamSession(
            cwd=project_dir,
            repo_root=self._companion_repo,
            agy_binary=eff_agy_binary,
            model=self.config.agy_model,
            conversation_id=conversation_id,
            turn_timeout_s=self.config.turn_timeout_s,
            command_prefix=cmd_prefix,
            skip_auth_preflight=True,
            mode=mode,
            settings_path=settings_path,
            add_dirs=tuple(add_dirs),
            log_file=log_file,
            sandbox=bool(sandbox),
        )

    def _make_step_handler(
        self,
        run_id: int,
        *,
        slug: str,
        thread_id: str = "default",
    ) -> Callable[[AgyStepEvent], None]:
        eff_tid = str(thread_id or self._run_threads.get(run_id) or "default").strip() or "default"
        ring = self._live_steps.setdefault(run_id, deque(maxlen=_MAX_STEPS_MEMORY))
        tool_errors = self._live_tool_errors.setdefault(run_id, [])
        last_emit_ts = [0.0]

        def _on_step(step_ev: AgyStepEvent) -> None:
            summary = sanitize_rsi_text(step_ev.summary, max_len=200, single_line=True)
            if not summary:
                return
            if not (ring and ring[-1] == summary):
                ring.append(summary)

            is_tool_err = (
                step_ev.state.upper() == "ERROR"
                and (bool(step_ev.tool_name) or step_ev.step_type.lower() == "tool")
            ) or (
                summary.lower().startswith("tool:")
                and "(error)" in summary.lower()
            )
            if is_tool_err and len(tool_errors) < 20:
                err_msg = sanitize_rsi_text(getattr(step_ev, "error_message", "") or "", max_len=240, single_line=True)
                err_entry = f"{summary}: {err_msg}" if err_msg else summary
                if err_entry not in tool_errors:
                    tool_errors.append(err_entry)

            now_mono = time.monotonic()
            if (now_mono - last_emit_ts[0]) >= _PROGRESS_THROTTLE_S:
                last_emit_ts[0] = now_mono
                self._emit_event(
                    "project.run.progress",
                    {
                        "run_id": run_id,
                        "index": int(step_ev.index),
                        "summary": summary,
                        "slug": slug,
                        "thread_id": eff_tid,
                    },
                )

            if step_ev.index % _STEP_PERSIST_INTERVAL == 0 and self.memory is not None:
                snapshot_steps = list(ring)[-_MAX_STEPS_PERSISTED:]
                try:
                    loop = asyncio.get_running_loop()
                    t = loop.create_task(
                        asyncio.to_thread(
                            self.memory.update_project_run,
                            run_id,
                            steps=snapshot_steps,
                            now=self._now_utc(),
                        )
                    )
                    self._bg_db_tasks.add(t)
                    t.add_done_callback(self._bg_db_tasks.discard)
                except RuntimeError:
                    pass

        return _on_step

    def _build_reply_text(
        self,
        *,
        run_id: int,
        slug: str,
        status: str,
        changed_files: list[str] | None,
        soft_denials: list[str],
        error: str | None,
    ) -> str:
        if status == "succeeded":
            n_files = len(changed_files) if changed_files is not None else 0
            base = f"Project run #{run_id} ({slug}) succeeded ({n_files} file(s) changed)."
            if soft_denials:
                first_sd = sanitize_rsi_text(soft_denials[0], max_len=100, single_line=True)
                base += (
                    f" agy wanted to run {len(soft_denials)} action(s) that policy denied "
                    f"(e.g. `{first_sd}`). Re-run with auto mode or allow them in [projects.policy]."
                )
            return base
        if status == "cancelled":
            return f"Project run #{run_id} ({slug}) was cancelled."
        if status == "timed_out":
            return f"Project run #{run_id} ({slug}) timed out."
        if status == "quota_exhausted":
            return f"Project run #{run_id} ({slug}) stopped because agy quota is exhausted."
        err_note = f": {sanitize_rsi_text(error or '', max_len=140, single_line=True)}" if error else "."
        base = f"Project run #{run_id} ({slug}) failed{err_note}"
        if soft_denials and not error:
            first_sd = sanitize_rsi_text(soft_denials[0], max_len=100, single_line=True)
            base += (
                f" ({len(soft_denials)} soft-denied action(s), e.g. `{first_sd}`). "
                "Enable allow_test_commands + allow_auto_mode or allow them in [projects.policy]."
            )
        elif soft_denials:
            base += " Enable allow_test_commands + allow_auto_mode or allow them in [projects.policy]."
        return base

    async def _finalize_run(
        self,
        run_id: int,
        *,
        project_id: int,
        slug: str,
        status: str,
        finished_at: datetime | None = None,
        agy_conversation_id: str | None = None,
        agy_version: str | None = None,
        steps: list[str] | None = None,
        soft_denials: list[str] | None = None,
        response: str | None = None,
        error: str | None = None,
        exit_code: int | None = None,
        duration_s: float | None = None,
        num_turns: int | None = None,
        changed_files: list[str] | None = None,
        notify: bool = True,
        thread_id: str | None = None,
    ) -> dict[str, Any] | None:
        async with self._finalize_lock:
            if run_id in self._finalized_runs:
                return None
            existing = await asyncio.to_thread(self.memory.get_project_run, run_id)
            if existing is not None and str(existing.get("status", "")) in _TERMINAL_RUN_STATUSES:
                self._finalized_runs.add(run_id)
                return existing
            self._finalized_runs.add(run_id)

            eff_finished = finished_at or self._now_utc()
            ring = self._live_steps.get(run_id)
            eff_steps = steps if steps is not None else (list(ring)[-_MAX_STEPS_PERSISTED:] if ring is not None else [])
            eff_denials = soft_denials if soft_denials is not None else []

            update_kwargs: dict[str, Any] = {
                "status": status,
                "finished_at": eff_finished,
                "steps": eff_steps[-_MAX_STEPS_PERSISTED:],
                "soft_denials": eff_denials,
                "notified": bool(notify),
                "now": eff_finished,
            }
            if agy_conversation_id is not None:
                update_kwargs["agy_conversation_id"] = agy_conversation_id
            if agy_version is not None:
                update_kwargs["agy_version"] = agy_version
            if response is not None:
                update_kwargs["response"] = response
            if error is not None:
                update_kwargs["error"] = error
            if exit_code is not None:
                update_kwargs["exit_code"] = exit_code
            if duration_s is not None:
                update_kwargs["duration_s"] = duration_s
            if num_turns is not None:
                update_kwargs["num_turns"] = num_turns
            if changed_files is not None:
                update_kwargs["changed_files"] = changed_files

            updated_row = await asyncio.to_thread(
                self.memory.update_project_run,
                run_id,
                **update_kwargs,
            )

            if self.memory is not None and hasattr(self.memory, "log_activity"):
                try:
                    await asyncio.to_thread(
                        self.memory.log_activity,
                        "background_job_completed",
                        sanitize_rsi_text(
                            f"Project run #{run_id} {status} ({slug})",
                            max_len=240,
                            single_line=True,
                        ),
                        target_ids=[int(run_id)],
                        trigger_source="system",
                        now=eff_finished,
                    )
                except Exception:
                    logger.debug("Failed logging project run completion activity for #%d", run_id, exc_info=True)

            eff_tid = str(thread_id or self._run_threads.get(run_id) or "default").strip() or "default"
            self._emit_event(
                "project.run.finished",
                {
                    "run_id": int(run_id),
                    "project_id": int(project_id),
                    "slug": slug,
                    "status": status,
                    "thread_id": eff_tid,
                },
            )

            if notify:
                reply_text = self._build_reply_text(
                    run_id=run_id,
                    slug=slug,
                    status=status,
                    changed_files=changed_files,
                    soft_denials=eff_denials,
                    error=error,
                )
                self._emit_event(
                    "chat.assistant.reply",
                    {
                        "text": reply_text,
                        "source": "project",
                        "pose": "copilot",
                        "thread_id": eff_tid,
                    },
                )
                self._notify_breakpoint_bubble(reply_text, pose="copilot")

            return updated_row

    async def _ensure_cancelled_finalized(
        self,
        run_id: int,
        *,
        reason: str = "user",
        notify: bool = False,
    ) -> dict[str, Any] | None:
        if self.memory is None:
            return None
        row = await asyncio.to_thread(self.memory.get_project_run, run_id)
        if row is None:
            return None
        pid = int(row["project_id"])
        proj = await asyncio.to_thread(self.memory.get_project, pid)
        slug = str(proj["slug"]) if proj is not None else f"project_{pid}"
        return await self._finalize_run(
            run_id,
            project_id=pid,
            slug=slug,
            status="cancelled",
            error=f"Cancelled ({reason}).",
            notify=notify,
            thread_id=self._run_threads.get(run_id, "default"),
        )

    async def _run_body(
        self,
        *,
        run_id: int,
        project_id: int,
        root_alias: str,
        slug: str,
        project_dir: Path,
        task_text: str,
        mode: str,
        extra_dirs: tuple[Path, ...],
        conversation_id: str | None,
        preflight: AgyPreflight,
        thread_id: str = "default",
        isolate_worktree: bool = False,
        auto_merge_worktree: bool = True,
        use_native_initial: bool = False,
    ) -> dict[str, Any]:
        eff_tid = str(thread_id or self._run_threads.get(run_id) or "default").strip() or "default"
        t0 = time.monotonic()
        started_at = self._now_utc()
        session: Any = None
        guard: ProcessTreeGuard | None = None
        session_closed_gracefully = False
        log_file: Path | None = None
        pre_snap: dict[str, Any] | None = None
        conv_id: str | None = conversation_id
        agy_ver_str: str = preflight.version_str
        wt_path: Path | None = None
        wt_branch: str | None = None
        wt_base_sha: str | None = None
        revalidated_dir: Path = project_dir
        builder_backend = "native" if use_native_initial else "agy"

        try:
            await asyncio.to_thread(
                self.memory.update_project_run,
                run_id,
                status="starting",
                started_at=started_at,
                agy_version=agy_ver_str,
                builder_backend=builder_backend,
                now=started_at,
            )
            self._emit_event(
                "project.run.started",
                {
                    "run_id": int(run_id),
                    "project_id": int(project_id),
                    "slug": slug,
                    "mode": mode,
                    "thread_id": eff_tid,
                },
            )

            # Revalidate jail (TOCTOU) and prepare optional isolated git worktree
            revalidated_dir = self.jail.revalidate(project_dir, root_alias)
            work_dir = revalidated_dir
            if isolate_worktree:
                wt_path, wt_branch, wt_base_sha = await asyncio.to_thread(
                    self._create_project_worktree_sync,
                    revalidated_dir,
                    project_id=project_id,
                    run_id=run_id,
                )
                work_dir = wt_path
                await asyncio.to_thread(
                    self.memory.update_project_run,
                    run_id,
                    worktree_path=str(wt_path),
                    branch_name=wt_branch,
                    base_sha=wt_base_sha,
                    now=self._now_utc(),
                )

            pf = preflight
            if not use_native_initial:
                pf = await self.preflight()
                if not pf.ok:
                    if self._can_use_native_fallback():
                        use_native_initial = True
                        builder_backend = "native"
                    else:
                        raise AgyError(f"{pf.error_code}: {pf.detail}")
                else:
                    agy_ver_str = pf.version_str or agy_ver_str

            pre_snap = await capture_project_snapshot(work_dir)
            run_dir = self.data_dir / "project_runs" / str(run_id)
            settings_dict = build_agy_session_policy(
                mode=mode,
                project_dir=work_dir,
                companion_repo=self._companion_repo,
                policy=self.config.policy,
                allow_auto_mode=self.config.allow_auto_mode,
            )
            settings_path = write_session_settings(run_dir, settings_dict)
            if self.config.capture_agy_log:
                log_file = (run_dir / "agy.log").resolve(strict=False)

            await asyncio.to_thread(
                self.memory.update_project_run,
                run_id,
                settings_json=settings_dict,
                pre_snapshot=pre_snap,
                agy_version=agy_ver_str,
                builder_backend=builder_backend,
                now=self._now_utc(),
            )

            wrapped_task = _TASK_PREAMBLE + sanitize_rsi_text(task_text, max_len=8000)
            step_cb = self._make_step_handler(run_id, slug=slug, thread_id=eff_tid)

            if use_native_initial:
                session = NativeWorktreeBuilder(
                    cwd=work_dir,
                    repo_root=revalidated_dir,
                    extra_dirs=extra_dirs,
                    brain=self.brain,
                    conversation_id=conversation_id,
                    turn_timeout_s=self.config.turn_timeout_s,
                    rsi_mode=False,
                    mode=mode,
                )
            else:
                session = self._create_session(
                    project_dir=work_dir,
                    mode=mode,
                    conversation_id=conversation_id,
                    settings_path=settings_path,
                    add_dirs=extra_dirs,
                    log_file=log_file,
                    preflight=pf,
                    sandbox=bool(settings_dict.get("enableTerminalSandbox", False)),
                )
            self._sessions[run_id] = session
            guard = ProcessTreeGuard()
            self._guards[run_id] = guard

            await session.start()
            guard.attach(getattr(session, "pid", None))

            await asyncio.to_thread(
                self.memory.update_project_run,
                run_id,
                status="running",
                now=self._now_utc(),
            )

            try:
                turn_res = await session.send_turn(
                    wrapped_task,
                    timeout_s=self.config.turn_timeout_s,
                    on_step=step_cb,
                )
            except (AgyQuotaExhaustedError, AgyAuthError, AgyNotFoundError):
                if builder_backend != "native" and self._can_use_native_fallback():
                    await session.close(force=True)
                    builder_backend = "native"
                    session = NativeWorktreeBuilder(
                        cwd=work_dir,
                        repo_root=revalidated_dir,
                        extra_dirs=extra_dirs,
                        brain=self.brain,
                        conversation_id=None,
                        turn_timeout_s=self.config.turn_timeout_s,
                        rsi_mode=False,
                        mode=mode,
                    )
                    self._sessions[run_id] = session
                    await session.start()
                    turn_res = await session.send_turn(wrapped_task, timeout_s=self.config.turn_timeout_s, on_step=step_cb)
                else:
                    raise

            conv_id = getattr(turn_res, "conversation_id", None) or getattr(session, "conversation_id", None) or conv_id

            await session.close(force=False)
            session_closed_gracefully = True

            post_snap = await capture_project_snapshot(work_dir)
            changed_files = diff_project_snapshots(pre_snap, post_snap) if pre_snap is not None else []
            soft_denials = scan_soft_denials(log_file) if (log_file is not None and builder_backend == "agy") else []

            verification_dict: dict[str, Any] | None = None
            merged_sha: str | None = None
            raw_status = str(getattr(turn_res, "status", "failed") or "failed").strip().lower()
            raw_resp = str(getattr(turn_res, "response", "") or "")
            raw_err = getattr(turn_res, "error", None)
            if raw_status == "success" and mode != "plan" and bool(getattr(self.config, "auto_verify", True)) and changed_files:
                v_rep = await self._verifier.verify(work_dir, changed_files=changed_files)
                verification_dict = v_rep.to_dict()
                if not v_rep.passed:
                    raw_status = "failed"
                    raw_err = f"Project verification failed: {v_rep.summary}"

            if raw_status == "success" and isolate_worktree and wt_path is not None and wt_branch is not None:
                if auto_merge_worktree:
                    m_ok, merged_sha, m_err = await self._merge_project_worktree(
                        project_id=project_id,
                        project_dir=revalidated_dir,
                        wt_path=wt_path,
                        branch_name=wt_branch,
                        run_id=run_id,
                        task_text=task_text,
                    )
                    if not m_ok:
                        raw_status = "failed"
                        raw_err = m_err or "Failed merging isolated project worktree."
                    else:
                        wt_path = None
                        wt_branch = None

            if verification_dict is not None or merged_sha is not None or builder_backend != "agy":
                await asyncio.to_thread(
                    self.memory.update_project_run,
                    run_id,
                    builder_backend=builder_backend,
                    verification=verification_dict,
                    merged_sha=merged_sha,
                    worktree_path=str(wt_path) if wt_path is not None else None,
                    now=self._now_utc(),
                )
            dur = float(getattr(turn_res, "duration_seconds", 0.0) or (time.monotonic() - t0))
            num_turns = int(getattr(turn_res, "num_turns", 1) or 1)
            exit_code = getattr(session, "last_exit_code", None)

            ring = self._live_steps.get(run_id)
            final_steps = list(ring)[-_MAX_STEPS_PERSISTED:] if ring else list(getattr(turn_res, "step_updates", ()))[-_MAX_STEPS_PERSISTED:]

            tool_error_entries: list[str] = []
            seen_tool_errs: set[str] = set()
            for item in (
                *tuple(getattr(turn_res, "tool_error_steps", ()) or ()),
                *tuple(self._live_tool_errors.get(run_id, ())),
            ):
                clean_item = sanitize_rsi_text(str(item), max_len=240, single_line=True)
                if clean_item and clean_item.lower() not in seen_tool_errs:
                    seen_tool_errs.add(clean_item.lower())
                    tool_error_entries.append(clean_item)
            for step_item in final_steps:
                low_step = str(step_item).strip().lower()
                if low_step.startswith("tool:") and "(error)" in low_step:
                    if not any(existing.lower().startswith(low_step) for existing in tool_error_entries):
                        clean_step_err = sanitize_rsi_text(str(step_item), max_len=240, single_line=True)
                        if clean_step_err and clean_step_err.lower() not in seen_tool_errs:
                            seen_tool_errs.add(clean_step_err.lower())
                            tool_error_entries.append(clean_step_err)

            raw_err_str = sanitize_rsi_text(str(raw_err), max_len=600, single_line=True) if raw_err else None
            err_parts: list[str] = [raw_err_str] if raw_err_str else []
            if run_id in self._cancelling_runs:
                final_status = "cancelled"
            elif raw_status != "success":
                final_status = "failed"
                if soft_denials:
                    err_parts.append(
                        f"Soft-denied {len(soft_denials)} tool confirmation(s): {'; '.join(soft_denials[:3])}"
                    )
                if tool_error_entries:
                    err_parts.append(
                        f"Tool error step(s): {'; '.join(tool_error_entries[:3])}"
                    )
            elif soft_denials or tool_error_entries:
                final_status = "failed"
                if soft_denials:
                    err_parts.append(
                        f"Soft-denied {len(soft_denials)} tool confirmation(s): {'; '.join(soft_denials[:3])}"
                    )
                if tool_error_entries:
                    err_parts.append(
                        f"Tool error step(s): {'; '.join(tool_error_entries[:3])}"
                    )
            else:
                final_status = "succeeded"
            final_error = sanitize_rsi_text(" | ".join(err_parts), max_len=600) if err_parts else None

            await self._finalize_run(
                run_id,
                project_id=project_id,
                slug=slug,
                status=final_status,
                agy_conversation_id=conv_id,
                agy_version=agy_ver_str,
                steps=final_steps,
                soft_denials=soft_denials,
                response=raw_resp,
                error=final_error,
                exit_code=exit_code,
                duration_s=dur,
                num_turns=num_turns,
                changed_files=changed_files,
                notify=(run_id not in self._suppress_notify_runs),
            )
            out_res: dict[str, Any] = {
                "ok": final_status == "succeeded",
                "run_id": run_id,
                "status": final_status,
                "changed_files": changed_files,
                "soft_denials": soft_denials,
            }
            if final_error:
                out_res["error"] = final_error
            return out_res

        except asyncio.CancelledError:
            conv_id = getattr(session, "conversation_id", None) or conv_id
            exit_code = getattr(session, "last_exit_code", None)
            soft_denials = scan_soft_denials(log_file) if log_file is not None else []
            notify = run_id not in self._suppress_notify_runs
            try:
                await asyncio.shield(
                    self._finalize_run(
                        run_id,
                        project_id=project_id,
                        slug=slug,
                        status="cancelled",
                        agy_conversation_id=conv_id,
                        agy_version=agy_ver_str,
                        soft_denials=soft_denials,
                        error="Cancelled before completion.",
                        exit_code=exit_code,
                        duration_s=time.monotonic() - t0,
                        notify=notify,
                    )
                )
            except BaseException:
                logger.debug("Shielded cancel finalize failed for run #%d", run_id, exc_info=True)
            raise

        except AgyTimeoutError as exc:
            conv_id = getattr(session, "conversation_id", None) or conv_id
            exit_code = getattr(session, "last_exit_code", None)
            soft_denials = scan_soft_denials(log_file) if log_file is not None else []
            is_cancelled = run_id in self._cancelling_runs
            eff_status = "cancelled" if is_cancelled else "timed_out"
            err_msg = "Cancelled before completion." if is_cancelled else sanitize_rsi_text(str(exc), max_len=600)
            await self._finalize_run(
                run_id,
                project_id=project_id,
                slug=slug,
                status=eff_status,
                agy_conversation_id=conv_id,
                agy_version=agy_ver_str,
                soft_denials=soft_denials,
                error=err_msg,
                exit_code=exit_code,
                duration_s=time.monotonic() - t0,
                notify=(run_id not in self._suppress_notify_runs),
            )
            return {"ok": False, "run_id": run_id, "status": eff_status, "error": err_msg}

        except AgyQuotaExhaustedError as exc:
            conv_id = getattr(session, "conversation_id", None) or conv_id
            exit_code = getattr(session, "last_exit_code", None)
            soft_denials = scan_soft_denials(log_file) if log_file is not None else []
            is_cancelled = run_id in self._cancelling_runs
            eff_status = "cancelled" if is_cancelled else "quota_exhausted"
            err_msg = "Cancelled before completion." if is_cancelled else sanitize_rsi_text(str(exc), max_len=600)
            await self._finalize_run(
                run_id,
                project_id=project_id,
                slug=slug,
                status=eff_status,
                agy_conversation_id=conv_id,
                agy_version=agy_ver_str,
                soft_denials=soft_denials,
                error=err_msg,
                exit_code=exit_code,
                duration_s=time.monotonic() - t0,
                notify=(run_id not in self._suppress_notify_runs),
            )
            return {"ok": False, "run_id": run_id, "status": eff_status, "error": err_msg}

        except (AgyAuthError, AgyNotFoundError, AgyError, Exception) as exc:
            conv_id = getattr(session, "conversation_id", None) or conv_id
            exit_code = getattr(session, "last_exit_code", None)
            soft_denials = scan_soft_denials(log_file) if log_file is not None else []
            is_cancelled = run_id in self._cancelling_runs
            eff_status = "cancelled" if is_cancelled else "failed"
            err_msg = (
                "Cancelled before completion."
                if is_cancelled
                else sanitize_rsi_text(f"{type(exc).__name__}: {exc}", max_len=600)
            )
            if not is_cancelled:
                logger.warning("Project run #%d failed: %s", run_id, err_msg)
            await self._finalize_run(
                run_id,
                project_id=project_id,
                slug=slug,
                status=eff_status,
                agy_conversation_id=conv_id,
                agy_version=agy_ver_str,
                soft_denials=soft_denials,
                error=err_msg,
                exit_code=exit_code,
                duration_s=time.monotonic() - t0,
                notify=(run_id not in self._suppress_notify_runs),
            )
            return {"ok": False, "run_id": run_id, "status": eff_status, "error": err_msg}

        finally:
            if guard is not None:
                try:
                    await asyncio.shield(guard.kill_tree())
                except BaseException:
                    logger.debug("guard.kill_tree failed in finally for run #%d", run_id, exc_info=True)
            if session is not None and not session_closed_gracefully:
                try:
                    await asyncio.shield(session.close(force=True))
                except BaseException:
                    logger.debug("session.close failed in finally for run #%d", run_id, exc_info=True)
            self._guards.pop(run_id, None)
            self._sessions.pop(run_id, None)
            self._tasks.pop(run_id, None)
            self._run_projects.pop(run_id, None)
            self._live_steps.pop(run_id, None)
            self._live_tool_errors.pop(run_id, None)
            self._cancelling_runs.discard(run_id)
            self._suppress_notify_runs.discard(run_id)

    async def cancel_run(self, run_id: int, *, reason: str = "user", timeout_s: float = 5.0) -> bool:
        rid = int(run_id)
        eff_timeout = max(0.5, float(timeout_s))
        task = self._tasks.get(rid)
        guard = self._guards.get(rid)
        session = self._sessions.get(rid)

        if task is None or task.done():
            # Check if DB row is still stuck in non-terminal state
            row = await asyncio.to_thread(self.memory.get_project_run, rid) if self.memory is not None else None
            if row is not None and str(row.get("status", "")) in ("queued", "starting", "running"):
                if guard is not None:
                    try:
                        await guard.kill_tree(timeout_s=eff_timeout)
                    except Exception:
                        pass
                if session is not None:
                    try:
                        await session.close(force=True)
                    except Exception:
                        pass
                await self._ensure_cancelled_finalized(rid, reason=reason, notify=True)
                return True
            return False

        # Record cancellation synchronously before killing process tree
        self._cancelling_runs.add(rid)
        # Kill process tree FIRST while root PID is still alive
        if guard is not None:
            try:
                await guard.kill_tree(timeout_s=eff_timeout)
            except Exception:
                logger.debug("guard.kill_tree failed in cancel_run for #%d", rid, exc_info=True)

        task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=eff_timeout)
        except TimeoutError:
            logger.warning("Timed out waiting for cancelled project run #%d task", rid)
            if session is not None:
                try:
                    await session.close(force=True)
                except Exception:
                    pass

        await self._ensure_cancelled_finalized(rid, reason=reason, notify=True)
        return True

    async def inspect_run(self, run_id: int, *, include_steps: bool = True) -> dict[str, Any] | None:
        if self.memory is None:
            return None
        rid = int(run_id)
        row = await asyncio.to_thread(self.memory.get_project_run, rid)
        if row is None:
            return None
        proj = await asyncio.to_thread(self.memory.get_project, int(row["project_id"]))
        active_task = self._tasks.get(rid)
        is_active = bool(active_task is not None and not active_task.done())

        steps: list[str] = []
        if include_steps:
            live = self._live_steps.get(rid)
            if is_active and live is not None:
                steps = list(live)[-_MAX_STEPS_PERSISTED:]
            else:
                steps = [str(s) for s in (row.get("steps") or [])[-_MAX_STEPS_PERSISTED:]]

        raw_resp = str(row.get("response") or "")
        if len(raw_resp) > 12_000:
            raw_resp = raw_resp[:12_000] + "\n... [truncated]"

        return {
            "run_id": rid,
            "project_id": int(row["project_id"]),
            "parent_run_id": row.get("parent_run_id"),
            "root": str(proj["root_alias"]) if proj is not None else None,
            "slug": str(proj["slug"]) if proj is not None else None,
            "workspace_alias": f"project_{row['project_id']}",
            "status": str(row["status"]),
            "is_active": is_active,
            "mode": str(row["mode"]),
            "transport": str(row["transport"]),
            "trigger_source": str(row["trigger_source"]),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
            "duration_s": row.get("duration_s"),
            "num_turns": row.get("num_turns"),
            "exit_code": row.get("exit_code"),
            "agy_conversation_id": row.get("agy_conversation_id"),
            "agy_version": row.get("agy_version"),
            "steps": steps,
            "response": raw_resp,
            "error": row.get("error"),
            "changed_files": row.get("changed_files"),
            "soft_denials": row.get("soft_denials") or [],
            "thread_id": self._run_threads.get(rid, "default"),
        }
