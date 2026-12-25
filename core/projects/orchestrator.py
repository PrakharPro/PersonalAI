from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Any, Literal
import uuid

from core.bus import Event, EventBus, Priority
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
from core.rsi.config import (
    capture_worktree_diff_sync,
    emit_companion_bubble,
    run_git_sync,
    sanitize_rsi_text,
)
from core.rsi.native_builder import NativeWorktreeBuilder
from core.tools.workspace import WorkspaceSecurityError, hidden_window_creationflags

logger = logging.getLogger(__name__)

_BINARY_CACHE_TTL_S: float = 600.0
_AUTH_CACHE_TTL_S: float = 60.0
_COALESCE_WINDOW_S: float = 0.10
_DIFF_DEBOUNCE_S: float = 1.50
_MAX_EXTRA_DIRS: int = 8
_MAX_TASK_CHARS: int = 128_000
_MAX_STEPS_MEMORY: int = 250
_MAX_STEPS_PERSISTED: int = 250
_STEP_PERSIST_INTERVAL: int = 10
_TERMINAL_RUN_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled", "timed_out", "quota_exhausted", "interrupted"}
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


@dataclass(frozen=True, slots=True)
class ProjectTaskSpec:
    """Task node for `start_plan` / `start_batch` supporting dependency-aware DAG execution."""

    id: str
    task: str
    depends_on: tuple[str, ...] = ()
    mode: str | None = None
    auto_merge: bool = True

    @classmethod
    def from_raw(cls, raw: Any, *, index: int) -> ProjectTaskSpec:
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, Mapping):
            t_text = str(raw.get("task") or raw.get("prompt") or "").strip()
            t_id = str(raw.get("id") or f"task_{index}").strip() or f"task_{index}"
            raw_deps = raw.get("depends_on") or ()
            deps = tuple(str(d).strip() for d in raw_deps if str(d).strip()) if isinstance(raw_deps, (list, tuple)) else ()
            mode_val = str(raw.get("mode") or "").strip().lower() or None
            auto_merge = bool(raw.get("auto_merge", True))
            return cls(id=t_id, task=t_text, depends_on=deps, mode=mode_val, auto_merge=auto_merge)
        return cls(id=f"task_{index}", task=str(raw or "").strip())


def _build_task_preamble(*, extra_dirs: Sequence[Path] = (), work_dir: Path | None = None) -> str:
    parts: list[str] = [
        "Execute the user's software engineering task cleanly and completely.",
    ]
    if work_dir is not None:
        parts.append(f"Primary project directory: {work_dir}.")
    if extra_dirs:
        dirs_str = ", ".join(str(d) for d in extra_dirs)
        parts.append(f"Additional reference directories attached (--add-dir): {dirs_str}.")
    parts.append(
        "You may create safe templates such as `.env.example`. Avoid reading or modifying real `.env` secrets or credentials. "
        "Run relevant tests/builds to verify your changes, then summarize changed files and verification results.\n\n"
    )
    return " ".join(parts)


def _format_version(ver: tuple[int, int, int] | None) -> str:
    if ver is None:
        return ""
    return f"{ver[0]}.{ver[1]}.{ver[2]}"


def _strip_win_extended_prefix(path: Path) -> Path:
    """Strip Windows extended-length prefix (`\\\\?\\`) that Git for Windows rejects in `worktree add`."""
    raw = str(path)
    if raw.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + raw[8:])
    if raw.startswith("\\\\?\\"):
        return Path(raw[4:])
    return path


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
        or "invalid characters" in msg
        or "traversal" in msg
        or "must not be empty" in msg
        or "must not end with" in msg
        or "must be a string" in msg
    ):
        return "INVALID_NAME"
    return "PATH_BLOCKED"


class ProjectOrchestrator:
    """Async background orchestrator for user projects with parallel worktree DAGs, self-repair & live diffs."""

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
        self.data_dir = _strip_win_extended_prefix(Path(data_dir).resolve(strict=False))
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
        self._worktree_dir_lock = threading.Lock()
        self._verifier = ProjectVerifier(max_parallel=max(1, min(4, int(config.max_concurrent_runs))))
        self._create_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._concurrency_sem: asyncio.Semaphore | None = None
        self._starting: set[int] = set()
        self._run_projects: dict[int, int] = {}
        self._run_threads: dict[int, str] = {}
        self._live_steps: dict[int, deque[Any]] = {}
        self._live_tool_errors: dict[int, list[str]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._plan_tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}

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

    def _get_concurrency_sem(self) -> asyncio.Semaphore:
        if self._concurrency_sem is None:
            self._concurrency_sem = asyncio.Semaphore(max(1, int(self.config.max_concurrent_runs)))
        return self._concurrency_sem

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

    def _create_project_worktree_sync(self, project_dir: Path, *, project_id: int, run_id: int) -> tuple[Path, str, str]:
        project_dir = _strip_win_extended_prefix(Path(project_dir))
        sha_proc = run_git_sync(project_dir, ["rev-parse", "HEAD"])
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            run_git_sync(project_dir, ["add", "-A"])
            run_git_sync(
                project_dir,
                ["-c", "user.name=Kiri Projects", "-c", "user.email=projects@desktop-friend.local", "commit", "--allow-empty", "-m", "Initial commit"],
            )
            sha_proc = run_git_sync(project_dir, ["rev-parse", "HEAD"])
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            raise RuntimeError(f"git rev-parse HEAD failed in {project_dir}: {sha_proc.stderr.strip()}")
        base_sha = sha_proc.stdout.strip()
        branch_name = f"kiri/task-{run_id}"
        with self._worktree_dir_lock:
            wt_parent = _strip_win_extended_prefix((self.data_dir / "project_worktrees" / f"project_{project_id}").resolve())
            wt_parent.mkdir(parents=True, exist_ok=True)
            git_dir = project_dir / ".git"
            if git_dir.is_dir():
                (git_dir / "worktrees").mkdir(parents=True, exist_ok=True)
            wt_path = _strip_win_extended_prefix(wt_parent / f"run_{run_id}")
        if wt_path.exists():
            run_git_sync(project_dir, ["worktree", "remove", "--force", str(wt_path)])
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
        proc = run_git_sync(project_dir, ["worktree", "add", "-b", branch_name, str(wt_path), base_sha], timeout_s=45.0)
        for _attempt in range(5):
            if proc.returncode == 0:
                break
            err_txt = (proc.stderr or proc.stdout).strip().lower()
            if not any(
                tok in err_txt
                for tok in (
                    "could not create leading directories",
                    "file exists",
                    "unable to create",
                    "index.lock",
                    "already exists",
                    "failed to read",
                    "commondir",
                    "is already used by worktree",
                )
            ):
                break
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            run_git_sync(project_dir, ["worktree", "prune"])
            time.sleep(0.10 * (_attempt + 1))
            proc = run_git_sync(project_dir, ["worktree", "add", "-B", branch_name, str(wt_path), base_sha], timeout_s=45.0)
        if proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed in {project_dir}: {(proc.stderr or proc.stdout).strip()}")
        return wt_path, branch_name, base_sha

    def _cleanup_project_worktree_sync(self, project_dir: Path, *, wt_path: Path | None, branch_name: str | None) -> None:
        if wt_path is not None and wt_path.exists():
            proc = run_git_sync(project_dir, ["worktree", "remove", "--force", str(wt_path)])
            if proc.returncode != 0 and wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
        try:
            run_git_sync(project_dir, ["worktree", "prune"])
        except Exception:
            pass
        if branch_name and branch_name.startswith("kiri/"):
            try:
                run_git_sync(project_dir, ["branch", "-D", branch_name])
            except Exception:
                pass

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
        st_proc = await asyncio.to_thread(run_git_sync, wt_path, ["status", "--porcelain"])
        if st_proc.returncode == 0 and st_proc.stdout.strip():
            await asyncio.to_thread(run_git_sync, wt_path, ["add", "-A"])
            title = sanitize_rsi_text(task_text, max_len=90, single_line=True)
            c_proc = await asyncio.to_thread(
                run_git_sync,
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
            head_proc = await asyncio.to_thread(run_git_sync, project_dir, ["rev-parse", "HEAD"])
            cur_head = (head_proc.stdout or "").strip()
            if cur_head:
                sync_proc = await asyncio.to_thread(
                    run_git_sync,
                    wt_path,
                    [
                        "-c", "user.name=Kiri Projects",
                        "-c", "user.email=projects@desktop-friend.local",
                        "merge", "--no-edit", cur_head,
                    ],
                )
                if sync_proc.returncode != 0:
                    if self._can_use_native_fallback():
                        diff_proc = await asyncio.to_thread(run_git_sync, wt_path, ["diff"])
                        native = NativeWorktreeBuilder(cwd=wt_path, repo_root=project_dir, brain=self.brain, rsi_mode=False)
                        async with native:
                            rep = await native.send_turn(
                                "Resolve all git merge conflicts in this worktree preserving both sides cleanly:\n"
                                + sanitize_rsi_text(diff_proc.stdout or sync_proc.stderr, max_len=12000)
                            )
                        if rep.status == "success":
                            await asyncio.to_thread(run_git_sync, wt_path, ["add", "-A"])
                            await asyncio.to_thread(
                                run_git_sync,
                                wt_path,
                                ["-c", "user.name=Kiri Projects", "-c", "user.email=projects@desktop-friend.local", "commit", "-m", f"Resolve conflict for task #{run_id}"],
                            )
                        else:
                            await asyncio.to_thread(run_git_sync, wt_path, ["merge", "--abort"])
                            return False, None, "Merge conflict could not be auto-resolved."
                    else:
                        await asyncio.to_thread(run_git_sync, wt_path, ["merge", "--abort"])
                        return False, None, f"Merge conflict with project HEAD: {sync_proc.stderr.strip()}"

            m_proc = await asyncio.to_thread(
                run_git_sync,
                project_dir,
                [
                    "-c", "user.name=Kiri Projects",
                    "-c", "user.email=projects@desktop-friend.local",
                    "merge", "--no-ff", branch_name, "-m", f"Merge project task #{run_id}",
                ],
                timeout_s=45.0,
            )
            if m_proc.returncode != 0:
                await asyncio.to_thread(run_git_sync, project_dir, ["merge", "--abort"])
                return False, None, f"git merge {branch_name} failed: {sanitize_rsi_text(m_proc.stderr or m_proc.stdout, max_len=240)}"
            new_sha_proc = await asyncio.to_thread(run_git_sync, project_dir, ["rev-parse", "HEAD"])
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
        try:
            self.bus.emit_nowait(
                Event(
                    topic=topic,
                    payload=payload,
                    source="project_orchestrator",
                    priority=priority,
                )
            )
        except Exception:
            logger.debug("Failed emitting event %s", topic, exc_info=True)

    def _notify_breakpoint_bubble(self, text: str, *, pose: str = "copilot") -> None:
        emit_companion_bubble(
            self.bus,
            self.state,
            rule_id="project_orchestrator",
            category="project_update",
            text=text,
            pose=pose,
            source="project_orchestrator",
        )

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
        raw_id = payload.get("run_id")
        if isinstance(raw_id, bool):
            return
        try:
            rid = int(raw_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        if rid <= 0:
            return
        await self.cancel_run(rid, reason="cancel_event")

    async def stop(self, *, timeout_s: float = 5.0) -> None:
        eff_timeout = max(0.5, float(timeout_s))
        for pt in list(self._plan_tasks.values()):
            if not pt.done():
                pt.cancel()
        if self._plan_tasks:
            await asyncio.gather(*list(self._plan_tasks.values()), return_exceptions=True)
            self._plan_tasks.clear()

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

        for rid, session in list(self._sessions.items()):
            try:
                await session.close(force=True)
            except Exception:
                logger.debug("Session close failed during stop for run #%d", rid, exc_info=True)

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

        if self._bg_tasks:
            for bt in list(self._bg_tasks):
                bt.cancel()
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            self._bg_tasks.clear()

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
                    detail = f"Could not determine agy CLI version (required >= {_format_version(self.config.min_agy_version)})."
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
            return {"ok": False, "error_code": "INVALID_NAME", "error": f"Invalid if_exists policy: {if_exists!r}"}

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

            origin: Literal["created", "adopted"] = "created"
            if target.exists():
                if not target.is_dir():
                    return {"ok": False, "error_code": "PATH_BLOCKED", "error": f"Target path is not a directory: {target}"}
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
                else:
                    origin = "adopted"
            else:
                if eff_if_exists == "adopt":
                    return {"ok": False, "error_code": "PROJECT_MISSING", "error": f"Directory does not exist to adopt: {target}"}
                try:
                    os.makedirs(target, exist_ok=True)
                except OSError as exc:
                    return {"ok": False, "error_code": "PATH_BLOCKED", "error": f"Failed creating directory: {exc}"}

            try:
                resolved_target = self.jail.revalidate(target, alias)
            except (ProjectJailError, WorkspaceSecurityError, OSError) as exc:
                return {"ok": False, "error_code": "PATH_BLOCKED", "error": str(exc)}

            git_initialized = (resolved_target / ".git").exists()
            if origin == "created":
                if self.config.bootstrap_readme:
                    readme_path = resolved_target / "README.md"
                    readme_body = f"# {Path(slug).name}\n" + (f"\n{clean_desc}\n" if clean_desc else "")
                    try:
                        with open(readme_path, "x", encoding="utf-8") as fh:
                            fh.write(readme_body)
                    except (FileExistsError, OSError):
                        pass

                if self.config.bootstrap_gitignore:
                    gi_path = resolved_target / ".gitignore"
                    try:
                        with open(gi_path, "x", encoding="utf-8") as fh:
                            fh.write(_GITIGNORE_DEFAULT)
                    except (FileExistsError, OSError):
                        pass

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
                                stdin=asyncio.subprocess.DEVNULL,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                                **hidden_window_creationflags(),
                            )
                            try:
                                await asyncio.wait_for(proc.communicate(), timeout=15.0)
                                if proc.returncode == 0 and (resolved_target / ".git").exists():
                                    git_initialized = True
                            except TimeoutError:
                                proc.kill()
                                await proc.wait()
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
        if not cand_path.exists() or not cand_path.is_dir():
            return {"ok": False, "error_code": "PROJECT_MISSING", "error": f"Project directory cannot be adopted: {cand_path}"}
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
        if len(raw) > _MAX_TASK_CHARS:
            return None, {
                "ok": False,
                "error_code": "INVALID_TASK",
                "error": f"Task exceeds maximum length of {_MAX_TASK_CHARS} characters.",
            }
        clean = sanitize_rsi_text(raw, max_len=_MAX_TASK_CHARS)
        if not clean:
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
        wait_for_slot: bool = False,
    ) -> dict[str, Any]:
        if not self.config.enabled:
            return {"ok": False, "error_code": "PROJECTS_DISABLED", "error": "Project execution is disabled."}
        if self.memory is None:
            return {"ok": False, "error_code": "PROJECTS_UNAVAILABLE", "error": "Memory ledger unavailable."}
        if self._is_privacy_active():
            return {"ok": False, "error_code": "PRIVACY_MODE", "error": "Privacy mode is active; cloud project runs are blocked."}

        eff_mode = str(mode or self.config.default_mode).strip().lower()
        if eff_mode not in VALID_AGY_MODES:
            return {"ok": False, "error_code": "MODE_NOT_ALLOWED", "error": f"Invalid agy mode: {mode!r}"}
        if eff_mode == "auto" and not self.config.allow_auto_mode:
            return {"ok": False, "error_code": "MODE_NOT_ALLOWED", "error": "Auto mode is disabled in [projects].allow_auto_mode."}

        clean_task, task_err = self._validate_task_text(task)
        if task_err is not None or clean_task is None:
            return task_err or {"ok": False, "error_code": "INVALID_TASK", "error": "Invalid task."}

        pid = int(project_id)
        if self.config.exclusive_with_rsi and self.rsi_orchestrator is not None:
            is_rsi_busy = getattr(self.rsi_orchestrator, "is_busy", None)
            if callable(is_rsi_busy) and bool(is_rsi_busy()):
                return {"ok": False, "error_code": "RSI_BUSY", "error": "An RSI upgrade run is active and exclusive_with_rsi=true."}

        if not wait_for_slot:
            active_count = sum(1 for t in self._tasks.values() if not t.done()) + len(self._starting)
            if active_count >= self.config.max_concurrent_runs:
                return {"ok": False, "error_code": "BUSY", "error": f"Maximum concurrent project runs reached ({self.config.max_concurrent_runs})."}

        proj_lock = self._get_project_lock(pid)
        if not isolate_worktree and (proj_lock.locked() or self.is_busy(pid)):
            return {"ok": False, "error_code": "BUSY", "error": f"Project #{pid} already has an active run."}

        slot_token = pid if not isolate_worktree else -(pid * 10000 + len(self._starting) + 1)
        self._starting.add(slot_token)
        try:
            async with proj_lock:
                if not isolate_worktree and any(
                    active_pid == pid and (t := self._tasks.get(rid)) is not None and not t.done()
                    for rid, active_pid in self._run_projects.items()
                ):
                    return {"ok": False, "error_code": "BUSY", "error": f"Project #{pid} already has an active run."}

                proj = await asyncio.to_thread(self.memory.get_project, pid)
                if proj is None:
                    return {"ok": False, "error_code": "UNKNOWN_PROJECT", "error": f"Unknown project #{pid}."}
                if str(proj.get("status", "")) != "active":
                    return {"ok": False, "error_code": "PROJECT_MISSING", "error": f"Project #{pid} is not active (status={proj.get('status')})."}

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

                if isinstance(extra_dirs, (str, bytes, os.PathLike)):
                    return {"ok": False, "error_code": "INVALID_EXTRA_DIR", "error": "extra_dirs must be a sequence of paths."}
                dedup_extra: list[Path] = []
                seen_extra: set[str] = {os.path.normcase(str(project_dir.resolve(strict=False)))}
                for raw_dir in extra_dirs:
                    cand_dir = Path(os.path.expandvars(os.path.expanduser(str(raw_dir))))
                    if not cand_dir.is_dir():
                        return {"ok": False, "error_code": "INVALID_EXTRA_DIR", "error": f"Invalid extra directory: {cand_dir}"}
                    res_extra = cand_dir.resolve(strict=True)
                    norm = os.path.normcase(str(res_extra))
                    if norm in seen_extra:
                        continue
                    seen_extra.add(norm)
                    dedup_extra.append(res_extra)
                if len(dedup_extra) > _MAX_EXTRA_DIRS:
                    return {"ok": False, "error_code": "INVALID_EXTRA_DIR", "error": f"At most {_MAX_EXTRA_DIRS} extra directories are allowed."}

                cap = self.config.max_project_runs_per_day
                if cap == 0:
                    return {"ok": False, "error_code": "DAILY_CAP", "error": "Daily project run cap is 0."}
                if cap > 0:
                    now_utc = self._now_utc()
                    day_start = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
                    used_today = await asyncio.to_thread(self.memory.count_project_runs_since, day_start)
                    if used_today >= cap:
                        return {"ok": False, "error_code": "DAILY_CAP", "error": f"Daily project run cap reached ({used_today}/{cap})."}

                pf = await self.preflight()
                use_native = False
                if not pf.ok:
                    if self._can_use_native_fallback() and pf.error_code in ("AGY_NOT_FOUND", "AGY_NOT_LOGGED_IN", "AGY_AUTH_FAILED", "AGY_VERSION_TOO_OLD"):
                        use_native = True
                    else:
                        return {"ok": False, "error_code": pf.error_code or "AGY_NOT_FOUND", "error": pf.detail}

                now_utc = self._now_utc()
                run_row = await asyncio.to_thread(
                    self.memory.create_project_run,
                    project_id=pid,
                    task=clean_task,
                    mode=eff_mode,
                    trigger_source=trigger_source,
                    transport="stream",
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

    async def start_plan(
        self,
        *,
        project_id: int,
        tasks: Sequence[str | Mapping[str, Any] | ProjectTaskSpec],
        mode: str | None = None,
        auto_merge: bool = True,
        trigger_source: str = "user_chat",
        thread_id: str = "default",
    ) -> dict[str, Any]:
        """Launch a dependency-aware DAG of parallel git-worktree tasks without silently truncating tasks."""
        specs = [
            ProjectTaskSpec.from_raw(raw, index=idx)
            for idx, raw in enumerate(tasks)
        ]
        specs = [s for s in specs if s.task]
        if not specs:
            return {"ok": False, "error_code": "INVALID_TASK", "error": "tasks must contain at least one non-empty task."}

        # Validate DAG IDs & detect cycles early
        spec_map: dict[str, ProjectTaskSpec] = {}
        for s in specs:
            tid = s.id
            if tid in spec_map:
                tid = f"{s.id}_{len(spec_map)}"
                s = ProjectTaskSpec(id=tid, task=s.task, depends_on=s.depends_on, mode=s.mode, auto_merge=s.auto_merge)
            spec_map[tid] = s

        def _has_cycle() -> bool:
            visiting: set[str] = set()
            visited: set[str] = set()

            def _dfs(node_id: str) -> bool:
                if node_id in visiting:
                    return True
                if node_id in visited:
                    return False
                visiting.add(node_id)
                for dep in spec_map[node_id].depends_on:
                    if dep in spec_map and _dfs(dep):
                        return True
                visiting.discard(node_id)
                visited.add(node_id)
                return False

            return any(_dfs(nid) for nid in spec_map)

        if _has_cycle():
            return {"ok": False, "error_code": "INVALID_TASK", "error": "Task dependency graph contains a cycle."}

        has_deps = any(bool(s.depends_on) for s in spec_map.values())
        batch_id = f"pbatch_{uuid.uuid4().hex[:8]}"

        # Immediate non-DAG path queues independent worktrees concurrently under concurrency semaphore
        if not has_deps and len(spec_map) <= max(1, int(self.config.max_concurrent_runs)):
            launched: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            for idx, spec in enumerate(spec_map.values()):
                res = await self.start_run(
                    project_id=project_id,
                    task=spec.task,
                    mode=spec.mode or mode,
                    trigger_source=trigger_source,
                    thread_id=thread_id,
                    isolate_worktree=True,
                    batch_id=batch_id,
                    auto_merge_worktree=auto_merge and spec.auto_merge,
                    wait_for_slot=True,
                )
                if res.get("ok"):
                    launched.append(res)
                else:
                    errors.append({"index": idx, "id": spec.id, "error_code": res.get("error_code"), "error": res.get("error")})
            return {
                "ok": len(launched) > 0,
                "batch_id": batch_id,
                "project_id": int(project_id),
                "queued_count": len(launched),
                "total_count": len(spec_map),
                "runs": launched,
                "errors": errors,
            }

        # DAG / over-capacity scheduler runs asynchronously in background without dropping tasks
        async def _execute_dag() -> dict[str, Any]:
            completed_summaries: dict[str, str] = {}
            failed_ids: set[str] = set()
            pending = dict(spec_map)
            launched_runs: dict[str, int] = {}
            running_map: dict[str, asyncio.Task[dict[str, Any]]] = {}

            try:
                while pending or running_map:
                    ready = [
                        s
                        for s in list(pending.values())
                        if all(d not in spec_map or d in completed_summaries for d in s.depends_on)
                    ]
                    blocked_failed = [
                        s
                        for s in list(pending.values())
                        if any(d in failed_ids for d in s.depends_on)
                    ]
                    for bf in blocked_failed:
                        pending.pop(bf.id, None)
                        failed_ids.add(bf.id)

                    for spec in ready:
                        if len(running_map) >= max(1, int(self.config.max_concurrent_runs)):
                            break
                        pending.pop(spec.id, None)
                        dep_context = ""
                        if spec.depends_on:
                            lines = [
                                f"- [{d}]: {completed_summaries[d]}"
                                for d in spec.depends_on
                                if d in completed_summaries
                            ]
                            if lines:
                                dep_context = "[UPSTREAM COMPLETED TASKS]\n" + "\n".join(lines) + "\n\n"
                        res = await self.start_run(
                            project_id=project_id,
                            task=dep_context + spec.task,
                            mode=spec.mode or mode,
                            trigger_source=trigger_source,
                            thread_id=thread_id,
                            isolate_worktree=True,
                            batch_id=batch_id,
                            auto_merge_worktree=auto_merge and spec.auto_merge,
                            wait_for_slot=True,
                        )
                        if not res.get("ok"):
                            failed_ids.add(spec.id)
                            continue
                        rid = int(res["run_id"])
                        launched_runs[spec.id] = rid
                        t_obj = self._tasks.get(rid)
                        if t_obj is not None:
                            running_map[spec.id] = t_obj
                        else:
                            completed_summaries[spec.id] = f"run #{rid} queued"

                    if not running_map:
                        break
                    done_set, _ = await asyncio.wait(
                        set(running_map.values()),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for sid, t_obj in list(running_map.items()):
                        if t_obj in done_set:
                            running_map.pop(sid, None)
                            try:
                                out = t_obj.result()
                            except Exception as exc:
                                failed_ids.add(sid)
                                logger.debug("DAG node %s failed: %s", sid, exc)
                                continue
                            if out.get("ok"):
                                files = out.get("changed_files") or []
                                completed_summaries[sid] = (
                                    f"run #{out.get('run_id')} succeeded; changed: {', '.join(str(f) for f in files[:15]) or 'none'}"
                                )
                            else:
                                failed_ids.add(sid)
                return {
                    "ok": len(failed_ids) == 0,
                    "batch_id": batch_id,
                    "completed": list(completed_summaries.keys()),
                    "failed": sorted(failed_ids),
                    "runs": launched_runs,
                }
            finally:
                self._plan_tasks.pop(batch_id, None)

        self._plan_tasks[batch_id] = asyncio.create_task(_execute_dag(), name=f"desktop_friend:project_dag:{batch_id}")
        return {
            "ok": True,
            "queued": True,
            "dag": True,
            "batch_id": batch_id,
            "project_id": int(project_id),
            "total_count": len(spec_map),
            "queued_count": len(spec_map),
            "task_ids": list(spec_map.keys()),
        }

    async def start_batch(
        self,
        *,
        project_id: int,
        tasks: Sequence[str | Mapping[str, Any] | ProjectTaskSpec],
        mode: str | None = None,
        auto_merge: bool = True,
        trigger_source: str = "user_chat",
        thread_id: str = "default",
    ) -> dict[str, Any]:
        """Queue all tasks concurrently (and with optional `depends_on` DAG order) on a git project."""
        return await self.start_plan(
            project_id=project_id,
            tasks=tasks,
            mode=mode,
            auto_merge=auto_merge,
            trigger_source=trigger_source,
            thread_id=thread_id,
        )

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
            return {"ok": False, "error_code": "RUN_NOT_CONTINUABLE", "error": f"Project run #{rid} is still active (status={parent.get('status')})."}
        conv_id = str(parent.get("agy_conversation_id") or "").strip()
        if not conv_id:
            return {"ok": False, "error_code": "RUN_NOT_CONTINUABLE", "error": f"Project run #{rid} has no conversation_id to resume."}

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
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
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

    async def _emit_live_diff(
        self,
        *,
        run_id: int,
        slug: str,
        work_dir: Path,
        base_ref: str,
        thread_id: str,
    ) -> None:
        if self.bus is None or not work_dir.is_dir():
            return
        try:
            snap = await asyncio.to_thread(
                capture_worktree_diff_sync,
                work_dir,
                base_ref=base_ref,
                max_diff_chars=64_000,
            )
            if snap["changed_files"] or snap["diff"]:
                self._emit_event(
                    "project.run.diff",
                    {
                        "run_id": run_id,
                        "slug": slug,
                        "changed_files": snap["changed_files"],
                        "diff_stat": snap["diff_stat"],
                        "diff": snap["diff"],
                        "thread_id": thread_id,
                    },
                )
        except Exception:
            logger.debug("Failed emitting live project.run.diff for #%d", run_id, exc_info=True)

    def _make_step_handler(
        self,
        run_id: int,
        *,
        slug: str,
        thread_id: str = "default",
        work_dir_getter: Callable[[], Path | None] | None = None,
        base_ref_getter: Callable[[], str] | None = None,
    ) -> tuple[Callable[[AgyStepEvent], None], Callable[[], None]]:
        """100ms lossless event-driven coalescer: preserves every tool transition & streams live diffs."""
        eff_tid = str(thread_id or self._run_threads.get(run_id) or "default").strip() or "default"
        ring = self._live_steps.setdefault(run_id, deque(maxlen=_MAX_STEPS_MEMORY))
        tool_errors = self._live_tool_errors.setdefault(run_id, [])
        pending_thought: list[str] = []
        pending_text: list[str] = []
        flush_handle: list[asyncio.TimerHandle | None] = [None]
        last_diff_ts = [0.0]
        persist_counter = [0]

        def _persist_steps() -> None:
            if self.memory is None:
                return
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
                self._bg_tasks.add(t)
                t.add_done_callback(self._bg_tasks.discard)
            except RuntimeError:
                pass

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
            step_obj: dict[str, Any] = {
                "step_type": "thought" if thought_chunk else "assistant",
                "state": "STREAMING",
                "summary": summary,
            }
            if thought_chunk:
                step_obj["thought_delta"] = thought_chunk
            if text_chunk:
                step_obj["text_delta"] = text_chunk
            if summary:
                ring.append(step_obj)
            self._emit_event(
                "project.run.progress",
                {
                    "run_id": run_id,
                    "index": len(ring),
                    "summary": summary,
                    "step": step_obj,
                    "slug": slug,
                    "thread_id": eff_tid,
                },
            )

        def _schedule_flush() -> None:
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
                summary = sanitize_rsi_text(step_ev.summary, max_len=240, single_line=True) or f"tool:{step_ev.tool_name}"
                step_obj = step_ev.to_dict() if hasattr(step_ev, "to_dict") else {"summary": summary, "index": int(step_ev.index)}
                ring.append(step_obj)

                is_tool_err = step_ev.state.upper() == "ERROR" or ("(error)" in summary.lower())
                if is_tool_err and len(tool_errors) < 30:
                    err_msg = sanitize_rsi_text(getattr(step_ev, "error_message", "") or "", max_len=240, single_line=True)
                    err_entry = f"{summary}: {err_msg}" if err_msg else summary
                    if err_entry not in tool_errors:
                        tool_errors.append(err_entry)

                self._emit_event(
                    "project.run.progress",
                    {
                        "run_id": run_id,
                        "index": int(step_ev.index),
                        "summary": summary,
                        "step": step_obj,
                        "slug": slug,
                        "thread_id": eff_tid,
                    },
                )
                persist_counter[0] += 1
                if persist_counter[0] % _STEP_PERSIST_INTERVAL == 0:
                    _persist_steps()

                if getattr(step_ev, "is_file_mutation", False) and step_ev.state.upper() in ("COMPLETED", "DONE", ""):
                    now_m = time.monotonic()
                    wd = work_dir_getter() if work_dir_getter else None
                    if wd is not None and (now_m - last_diff_ts[0]) >= _DIFF_DEBOUNCE_S:
                        last_diff_ts[0] = now_m
                        b_ref = base_ref_getter() if base_ref_getter else "HEAD"
                        try:
                            loop = asyncio.get_running_loop()
                            dt = loop.create_task(
                                self._emit_live_diff(
                                    run_id=run_id,
                                    slug=slug,
                                    work_dir=wd,
                                    base_ref=b_ref,
                                    thread_id=eff_tid,
                                )
                            )
                            self._bg_tasks.add(dt)
                            dt.add_done_callback(self._bg_tasks.discard)
                        except RuntimeError:
                            pass
                return

            if getattr(step_ev, "thought_delta", "") or getattr(step_ev, "text_delta", ""):
                if getattr(step_ev, "thought_delta", ""):
                    pending_thought.append(step_ev.thought_delta)
                if getattr(step_ev, "text_delta", ""):
                    pending_text.append(step_ev.text_delta)
                _schedule_flush()
            else:
                summary = sanitize_rsi_text(step_ev.summary, max_len=240, single_line=True)
                if not summary:
                    return
                _flush_deltas()
                step_obj = step_ev.to_dict() if hasattr(step_ev, "to_dict") else {"summary": summary, "index": int(step_ev.index)}
                ring.append(step_obj)
                self._emit_event(
                    "project.run.progress",
                    {
                        "run_id": run_id,
                        "index": int(step_ev.index),
                        "summary": summary,
                        "step": step_obj,
                        "slug": slug,
                        "thread_id": eff_tid,
                    },
                )
                persist_counter[0] += 1
                if persist_counter[0] % _STEP_PERSIST_INTERVAL == 0:
                    _persist_steps()

        return _on_step, _flush_deltas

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
            return f"Project run #{run_id} ({slug}) succeeded ({n_files} file(s) changed)."
        if status == "cancelled":
            return f"Project run #{run_id} ({slug}) was cancelled."
        if status == "timed_out":
            return f"Project run #{run_id} ({slug}) timed out."
        if status == "quota_exhausted":
            return f"Project run #{run_id} ({slug}) stopped because agy quota is exhausted."
        err_note = f": {sanitize_rsi_text(error or '', max_len=160, single_line=True)}" if error else "."
        return f"Project run #{run_id} ({slug}) failed{err_note}"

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
        steps: list[Any] | None = None,
        soft_denials: list[str] | None = None,
        response: str | None = None,
        error: str | None = None,
        exit_code: int | None = None,
        duration_s: float | None = None,
        num_turns: int | None = None,
        changed_files: list[str] | None = None,
        verification: dict[str, Any] | None = None,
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
            if verification is not None:
                update_kwargs["verification"] = verification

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
                        sanitize_rsi_text(f"Project run #{run_id} {status} ({slug})", max_len=240, single_line=True),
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
                    "changed_files": list(changed_files or ()),
                    "verification": verification,
                    "duration_s": duration_s,
                    "error": error,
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
        work_dir: Path = project_dir
        builder_backend = "native" if use_native_initial else "agy"
        verification_dict: dict[str, Any] | None = None
        merged_sha: str | None = None

        async with self._get_concurrency_sem():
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

                wrapped_task = _build_task_preamble(extra_dirs=extra_dirs, work_dir=work_dir) + sanitize_rsi_text(task_text, max_len=_MAX_TASK_CHARS)
                step_cb, flush_steps = self._make_step_handler(
                    run_id,
                    slug=slug,
                    thread_id=eff_tid,
                    work_dir_getter=lambda: work_dir,
                    base_ref_getter=lambda: wt_base_sha or "HEAD",
                )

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
                        sandbox=False,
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
                        guard.release()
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

                flush_steps()
                conv_id = getattr(turn_res, "conversation_id", None) or getattr(session, "conversation_id", None) or conv_id
                raw_status = str(getattr(turn_res, "status", "failed") or "failed").strip().lower()
                raw_resp = str(getattr(turn_res, "response", "") or "")
                raw_err = getattr(turn_res, "error", None)
                total_turns = int(getattr(turn_res, "num_turns", 1) or 1)

                # Closed-loop auto-verification & warm-session self-repair while session stays OPEN!
                post_snap = await capture_project_snapshot(work_dir)
                changed_files = diff_project_snapshots(pre_snap, post_snap) if pre_snap is not None else []
                max_repair = max(0, int(getattr(self.config, "max_repair_turns", 2)))
                if raw_status == "success" and mode != "plan" and bool(getattr(self.config, "auto_verify", True)) and changed_files:
                    v_rep = await self._verifier.verify(work_dir, changed_files=changed_files)
                    verification_dict = v_rep.to_dict()
                    repair_attempt = 0
                    while not v_rep.passed and repair_attempt < max_repair and run_id not in self._cancelling_runs:
                        repair_attempt += 1
                        repair_msg = (
                            f"Automated verification failed (attempt {repair_attempt}/{max_repair}): {v_rep.summary}\n\n"
                            f"{sanitize_rsi_text(v_rep.failure_tail, max_len=12000)}\n\n"
                            "Fix the root cause and ensure all checks pass."
                        )
                        self._emit_event(
                            "project.run.progress",
                            {
                                "run_id": run_id,
                                "index": len(self._live_steps.get(run_id, ())),
                                "summary": f"Auto-repair {repair_attempt}/{max_repair}: {v_rep.summary}",
                                "slug": slug,
                                "thread_id": eff_tid,
                            },
                        )
                        rep_turn = await session.send_turn(
                            repair_msg,
                            timeout_s=self.config.turn_timeout_s,
                            on_step=step_cb,
                        )
                        flush_steps()
                        total_turns += int(getattr(rep_turn, "num_turns", 1) or 1)
                        conv_id = getattr(rep_turn, "conversation_id", None) or conv_id
                        if str(getattr(rep_turn, "status", "failed")).strip().lower() != "success":
                            raw_status = "failed"
                            raw_err = getattr(rep_turn, "error", None) or f"Auto-repair failed ({v_rep.summary})"
                            break
                        raw_resp = str(getattr(rep_turn, "response", "") or raw_resp)
                        post_snap = await capture_project_snapshot(work_dir)
                        changed_files = diff_project_snapshots(pre_snap, post_snap) if pre_snap is not None else changed_files
                        v_rep = await self._verifier.verify(work_dir, changed_files=changed_files)
                        verification_dict = v_rep.to_dict()

                    if raw_status == "success" and not v_rep.passed:
                        raw_status = "failed"
                        raw_err = f"Project verification failed: {v_rep.summary}"

                # Close session gracefully now that build & self-repair are complete
                await session.close(force=False)
                session_closed_gracefully = True
                guard.release()

                await self._emit_live_diff(
                    run_id=run_id,
                    slug=slug,
                    work_dir=work_dir,
                    base_ref=wt_base_sha or "HEAD",
                    thread_id=eff_tid,
                )

                soft_denials = scan_soft_denials(log_file) if (log_file is not None and builder_backend == "agy") else []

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
                exit_code = getattr(session, "last_exit_code", None)

                ring = self._live_steps.get(run_id)
                final_steps = list(ring)[-_MAX_STEPS_PERSISTED:] if ring else list(getattr(turn_res, "step_updates", ()))[-_MAX_STEPS_PERSISTED:]

                # Clean terminal status: NEVER falsely fail a run whose final status & verification passed!
                raw_err_str = sanitize_rsi_text(str(raw_err), max_len=600, single_line=True) if raw_err else None
                if run_id in self._cancelling_runs:
                    final_status = "cancelled"
                elif raw_status != "success":
                    final_status = "failed"
                else:
                    final_status = "succeeded"
                final_error = raw_err_str if final_status != "succeeded" else None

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
                    num_turns=total_turns,
                    changed_files=changed_files,
                    verification=verification_dict,
                    notify=(run_id not in self._suppress_notify_runs),
                )
                out_res: dict[str, Any] = {
                    "ok": final_status == "succeeded",
                    "run_id": run_id,
                    "status": final_status,
                    "changed_files": changed_files,
                    "soft_denials": soft_denials,
                    "verification": verification_dict,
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
                # Guarantee zero leaked worktrees/branches when isolated runs fail, cancel, or time out
                if wt_path is not None or wt_branch is not None:
                    try:
                        await asyncio.to_thread(
                            self._cleanup_project_worktree_sync,
                            revalidated_dir,
                            wt_path=wt_path,
                            branch_name=wt_branch,
                        )
                    except Exception:
                        logger.debug("Failed cleaning up failed project worktree for run #%d", run_id, exc_info=True)
                if guard is not None:
                    if session_closed_gracefully:
                        guard.release()
                    else:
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

        self._cancelling_runs.add(rid)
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

        steps: list[Any] = []
        if include_steps:
            live = self._live_steps.get(rid)
            if is_active and live is not None:
                steps = list(live)[-_MAX_STEPS_PERSISTED:]
            else:
                steps = list((row.get("steps") or [])[-_MAX_STEPS_PERSISTED:])

        raw_resp = str(row.get("response") or "")
        if len(raw_resp) > 24_000:
            raw_resp = raw_resp[:24_000] + "\n... [truncated]"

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
            "builder_backend": str(row.get("builder_backend") or "agy"),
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
            "verification": row.get("verification"),
            "soft_denials": row.get("soft_denials") or [],
            "thread_id": self._run_threads.get(rid, "default"),
        }
