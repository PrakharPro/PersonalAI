from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from core.bus import Event, EventBus, Priority
from core.rsi.config import assert_git_repo_root, sanitize_rsi_text

logger = logging.getLogger(__name__)

EXTERNAL_OVERLAY_ENV = "DESKTOP_FRIEND_EXTERNAL_OVERLAY"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _git_sync(repo_root: Path, args: list[str], *, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )


def remove_worktree_and_branch(
    repo_root: Path,
    *,
    worktree_path: str | Path | None,
    branch_name: str | None = None,
    delete_branch: bool = True,
) -> None:
    """Safely remove an isolated RSI worktree and optionally delete its branch."""
    root = assert_git_repo_root(repo_root)
    if worktree_path:
        wt = Path(worktree_path).resolve()
        if wt.exists():
            proc = _git_sync(root, ["worktree", "remove", "--force", str(wt)])
            if proc.returncode != 0 and wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
        _git_sync(root, ["worktree", "prune"])

    if delete_branch and branch_name:
        clean_branch = str(branch_name).strip()
        if clean_branch.startswith("rsi/"):
            _git_sync(root, ["branch", "-D", clean_branch])


def check_repo_clean_for_merge(repo_root: Path, *, branch_name: str) -> tuple[bool, str]:
    """Refuse merge if main has staged/unstaged tracked edits or colliding untracked files."""
    tracked_status = _git_sync(repo_root, ["status", "--porcelain", "--untracked-files=no"])
    if tracked_status.returncode != 0:
        return False, f"Failed checking git status: {tracked_status.stderr.strip()}"
    dirty_lines = [ln.strip() for ln in tracked_status.stdout.splitlines() if ln.strip()]
    if dirty_lines:
        preview = "; ".join(dirty_lines[:5])
        return False, f"Main working tree has uncommitted changes ({preview}). Commit or stash before merging."

    # Check if any untracked file on main collides with files modified/added on the RSI branch.
    untracked_proc = _git_sync(repo_root, ["ls-files", "--others", "--exclude-standard"])
    untracked = {ln.strip().replace("\\", "/") for ln in untracked_proc.stdout.splitlines() if ln.strip()}
    if untracked:
        branch_files_proc = _git_sync(repo_root, ["diff", "--name-only", f"HEAD..{branch_name}"])
        branch_files = {ln.strip().replace("\\", "/") for ln in branch_files_proc.stdout.splitlines() if ln.strip()}
        collisions = sorted(untracked & branch_files)
        if collisions:
            return False, f"Untracked files collide with RSI branch: {', '.join(collisions[:5])}"

    return True, "clean"


class RSIDeployer:
    """Human-gated merger & zero-blink restart trigger for verified RSI worktrees."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        bus: EventBus | None = None,
        upgrade_state_path: Path | None = None,
        expected_target_branch: str | None = "main",
        supervised_override: bool | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.bus = bus
        self.upgrade_state_path = (
            Path(upgrade_state_path).resolve()
            if upgrade_state_path is not None
            else (self.repo_root / "data" / "upgrade_state.json")
        )
        self.expected_target_branch = expected_target_branch
        self._supervised_override = supervised_override

    def is_supervised(self) -> bool:
        if self._supervised_override is not None:
            return bool(self._supervised_override)
        return os.environ.get(EXTERNAL_OVERLAY_ENV) == "1"

    def _merge_sync(self, run: dict[str, Any]) -> dict[str, Any]:
        root = assert_git_repo_root(self.repo_root)
        run_id = int(run["id"])
        branch_name = str(run.get("branch_name") or "").strip()
        if not branch_name:
            raise ValueError(f"RSI run #{run_id} has no branch_name recorded.")

        cur_branch_proc = _git_sync(root, ["branch", "--show-current"])
        target_branch = (cur_branch_proc.stdout or "").strip()
        if not target_branch:
            raise RuntimeError("Repository is in detached HEAD state; refusing RSI merge.")
        if self.expected_target_branch and target_branch != self.expected_target_branch:
            raise RuntimeError(
                f"Active branch is {target_branch!r}, expected {self.expected_target_branch!r}. "
                "Switch to main before merging."
            )

        verify_branch = _git_sync(root, ["rev-parse", "--verify", branch_name])
        if verify_branch.returncode != 0:
            raise RuntimeError(f"RSI branch {branch_name!r} no longer exists.")

        clean_ok, clean_reason = check_repo_clean_for_merge(root, branch_name=branch_name)
        if not clean_ok:
            raise RuntimeError(clean_reason)

        sha_proc = _git_sync(root, ["rev-parse", "HEAD"])
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            raise RuntimeError("Unable to resolve rollback_sha via git rev-parse HEAD.")
        rollback_sha = sha_proc.stdout.strip()

        title = sanitize_rsi_text(run.get("title", branch_name), max_len=120, single_line=True)
        merge_proc = _git_sync(
            root,
            ["merge", "--no-ff", branch_name, "-m", f"Merge RSI #{run_id}: {title}"],
            timeout_s=45.0,
        )
        if merge_proc.returncode != 0:
            _git_sync(root, ["merge", "--abort"])
            err = sanitize_rsi_text(merge_proc.stderr or merge_proc.stdout, max_len=400)
            raise RuntimeError(f"git merge {branch_name} failed and was aborted: {err}")

        new_sha_proc = _git_sync(root, ["rev-parse", "HEAD"])
        merged_sha = (new_sha_proc.stdout or "").strip()

        remove_worktree_and_branch(
            root,
            worktree_path=run.get("worktree_path"),
            branch_name=branch_name,
            delete_branch=True,
        )

        started_at = _utc_now_iso()
        upgrade_state = {
            "rollback_sha": rollback_sha,
            "merged_sha": merged_sha,
            "target_branch": target_branch,
            "run_id": run_id,
            "started_at": started_at,
            "verified": False,
        }
        _write_json_atomic(self.upgrade_state_path, upgrade_state)
        return upgrade_state

    async def merge_and_activate(self, run_id: int) -> dict[str, Any]:
        """Merge a verified `ready_to_merge` RSI run into main and trigger zero-blink restart."""
        if self.memory is None or not hasattr(self.memory, "get_rsi_run"):
            raise RuntimeError("RSI ledger (MemoryStore) is unavailable.")

        run = await asyncio.to_thread(self.memory.get_rsi_run, int(run_id))
        if run is None:
            raise LookupError(f"RSI run #{run_id} not found.")
        if str(run.get("status", "")) != "ready_to_merge":
            raise ValueError(
                f"RSI run #{run_id} is in status {run.get('status')!r}; only 'ready_to_merge' runs can be merged."
            )

        upgrade_state = await asyncio.to_thread(self._merge_sync, run)

        await asyncio.to_thread(
            self.memory.update_rsi_run,
            int(run_id),
            status="merged",
            worktree_path=None,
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
        if supervised and self.bus is not None:
            restart_triggered = True
            loop = asyncio.get_running_loop()

            def _emit_restart() -> None:
                if self.bus is not None:
                    self.bus.emit_nowait(
                        Event(
                            topic="system.upgrade_restart_requested",
                            payload={
                                "run_id": int(run_id),
                                "rollback_sha": upgrade_state["rollback_sha"],
                                "target_branch": upgrade_state["target_branch"],
                            },
                            source="rsi_deployer",
                            priority=Priority.CRITICAL,
                        )
                    )

            # Yield briefly so chat/WS response flushes cleanly before main.py exits with code 42.
            loop.call_later(0.25, _emit_restart)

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
            "message": (
                f"Merged RSI #{run_id} into {upgrade_state['target_branch']}. Hot-swapping backend now (avatar stays live)."
                if restart_triggered
                else f"Merged RSI #{run_id} into {upgrade_state['target_branch']}. Restart Desktop Friend (or launch via launcher.py) to activate."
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
