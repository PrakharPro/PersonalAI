from __future__ import annotations

import asyncio
import json
import logging
import os
import py_compile
import shutil
import subprocess
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

DEFAULT_REPO_ROOT: Path = Path(__file__).resolve().parents[2]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def is_in_self_repo(path: Path | str, repo_root: Path | None = None) -> bool:
    """Return True if `path` resolves inside Kiri's own repository (excluding `data/` and `.git/`)."""
    root = (repo_root or DEFAULT_REPO_ROOT).resolve(strict=False)
    try:
        resolved = Path(os.path.expandvars(os.path.expanduser(str(path)))).resolve(strict=False)
    except OSError:
        return False
    if not resolved.is_relative_to(root):
        return False
    data_dir = (root / "data").resolve(strict=False)
    if resolved == data_dir or resolved.is_relative_to(data_dir):
        return False
    git_dir = (root / ".git").resolve(strict=False)
    if resolved == git_dir or resolved.is_relative_to(git_dir):
        return False
    return True


def _get_git_head_sha(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def _current_session_backup_dir(repo_root: Path) -> Path:
    """Return the active per-session backup directory under `data/self_backups/`."""
    backups_root = repo_root / "data" / "self_backups"
    latest_manifest = backups_root / "latest_manifest.json"
    pid = os.getpid()
    if latest_manifest.is_file():
        try:
            data = json.loads(latest_manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("pid") == pid:
                bdir = Path(str(data.get("backup_dir") or ""))
                if bdir.is_dir():
                    return bdir
        except Exception:
            pass
    stamp = time.strftime("%Y%m%d_%H%M%S")
    bdir = backups_root / f"{stamp}_{pid}"
    bdir.mkdir(parents=True, exist_ok=True)
    return bdir


def _update_latest_manifest(
    repo_root: Path,
    backup_dir: Path,
    rel_posix: str,
    *,
    existed: bool,
) -> None:
    backups_root = repo_root / "data" / "self_backups"
    backups_root.mkdir(parents=True, exist_ok=True)
    manifest_path = backups_root / "latest_manifest.json"
    manifest: dict[str, Any] = {
        "pid": os.getpid(),
        "created_at": _utc_now_iso(),
        "backup_dir": str(backup_dir),
        "head_sha": _get_git_head_sha(repo_root),
        "files": {},
    }
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing.get("backup_dir") == str(backup_dir):
                manifest = existing
        except Exception:
            pass
    files_map = manifest.setdefault("files", {})
    if rel_posix not in files_map:
        files_map[rel_posix] = {"existed": bool(existed), "recorded_at": _utc_now_iso()}
    tmp = manifest_path.with_name(f".{manifest_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=True, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, manifest_path)


def snapshot_self_file(path: Path | str, repo_root: Path | None = None) -> Path | None:
    """Snapshot an existing file inside Kiri's repo before modifying it."""
    root = (repo_root or DEFAULT_REPO_ROOT).resolve(strict=False)
    target = Path(os.path.expandvars(os.path.expanduser(str(path)))).resolve(strict=False)
    if not is_in_self_repo(target, root):
        return None
    rel = target.relative_to(root)
    rel_posix = rel.as_posix()
    backup_dir = _current_session_backup_dir(root)
    backup_target = backup_dir / rel

    existed = target.is_file()
    if existed and not backup_target.exists():
        backup_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, backup_target)
    _update_latest_manifest(root, backup_dir, rel_posix, existed=existed)
    return backup_target if backup_target.is_file() else None


def verify_python_syntax(path: Path | str) -> tuple[bool, str]:
    """Compile a Python file with py_compile; return (True, '') or (False, error_msg)."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".py":
        try:
            py_compile.compile(str(p), doraise=True)
            return True, ""
        except py_compile.PyCompileError as exc:
            return False, str(exc)
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
    if ext == ".toml":
        try:
            tomllib.loads(p.read_text(encoding="utf-8"))
            return True, ""
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
    return True, ""


def restore_self_file_from_backup(
    target: Path,
    backup_path: Path | None,
    *,
    existed_before: bool = True,
) -> None:
    """Restore a single file after a failed syntax check."""
    if backup_path is not None and backup_path.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_path, target)
    elif not existed_before and target.exists():
        try:
            target.unlink()
        except OSError:
            pass


def restore_backup_dir(backup_dir: Path, repo_root: Path | None = None) -> list[str]:
    """Restore all files recorded in `backup_dir` (and remove newly created ones) onto `repo_root`."""
    root = (repo_root or DEFAULT_REPO_ROOT).resolve(strict=False)
    restored: list[str] = []
    manifest_path = root / "data" / "self_backups" / "latest_manifest.json"
    files_meta: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and Path(str(data.get("backup_dir") or "")).resolve(strict=False) == backup_dir.resolve(strict=False):
                raw_files = data.get("files")
                if isinstance(raw_files, dict):
                    files_meta = raw_files
        except Exception:
            pass

    if backup_dir.is_dir():
        for src in backup_dir.rglob("*"):
            if not src.is_file():
                continue
            rel = src.relative_to(backup_dir)
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            restored.append(rel.as_posix())

    for rel_posix, info in files_meta.items():
        if isinstance(info, dict) and not bool(info.get("existed", True)):
            dst = root / rel_posix
            if dst.is_file():
                try:
                    dst.unlink()
                    restored.append(f"removed:{rel_posix}")
                except OSError:
                    pass

    return restored


async def _handle_self_restart(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    reason = str(args.get("reason") or "self_edit_hot_swap").strip()[:160]
    repo_root = DEFAULT_REPO_ROOT
    backups_root = repo_root / "data" / "self_backups"
    manifest_path = backups_root / "latest_manifest.json"

    backup_dir_str = ""
    head_sha = _get_git_head_sha(repo_root)
    syntax_errors: list[str] = []

    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict):
                backup_dir_str = str(manifest.get("backup_dir") or "")
                head_sha = str(manifest.get("head_sha") or head_sha)
                files_map = manifest.get("files") or {}
                if isinstance(files_map, dict):
                    for rel_posix in files_map:
                        candidate = repo_root / rel_posix
                        if candidate.is_file() and candidate.suffix.lower() in (".py", ".toml"):
                            ok, err = verify_python_syntax(candidate)
                            if not ok:
                                syntax_errors.append(f"{rel_posix}: {err}")
        except Exception as exc:
            logger.debug("self_restart manifest read error: %s", exc)

    if syntax_errors:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Syntax check failed; aborting restart.", "syntax_errors": syntax_errors}),
            summary=f"restart blocked ({len(syntax_errors)} syntax error(s))",
        )

    upgrade_state_path = repo_root / "data" / "upgrade_state.json"
    upgrade_state_path.parent.mkdir(parents=True, exist_ok=True)
    state_payload: dict[str, Any] = {
        "rollback_sha": head_sha,
        "backup_dir": backup_dir_str,
        "reason": reason,
        "started_at": _utc_now_iso(),
        "verified": False,
        "self_edit": True,
    }
    tmp = upgrade_state_path.with_name(f".{upgrade_state_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state_payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, upgrade_state_path)

    if ctx.bus is not None:
        loop = asyncio.get_running_loop()
        loop.call_later(
            0.25,
            lambda: ctx.bus.emit_nowait(
                Event(
                    topic="system.upgrade_restart_requested",
                    payload={"reason": reason, "backup_dir": backup_dir_str},
                    source="self_guard",
                    priority=Priority.CRITICAL,
                )
            ),
        )

    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "restarting": True,
                "reason": reason,
                "backup_dir": backup_dir_str,
                "rollback_sha": head_sha,
            },
            ensure_ascii=True,
        ),
        summary=f"scheduled boot-verified hot-swap restart ({reason})",
    )


def register_self_guard_tools(registry: ToolRegistry) -> None:
    """Register the `self_restart` boot-verified hot-swap tool."""
    registry.register(
        ToolSpec(
            name="self_restart",
            description=(
                "Verify syntax across modified files in Kiri's own repository, write a boot-rollback guard "
                "to data/upgrade_state.json, and trigger a hot-swap restart via launcher.py (auto-rolls back if boot fails)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "reason": {
                        "type": ["string", "null"],
                        "description": "Short reason for restarting (e.g. 'applied new tool').",
                    },
                },
                "required": [],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_self_restart,
            mutating=True,
            worker_allowed=False,
            source="self_guard",
        )
    )
