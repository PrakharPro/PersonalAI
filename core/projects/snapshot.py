from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import os
from pathlib import Path
from typing import Any

from core.tools.workspace import build_sanitized_subprocess_env, is_reparse_or_junction

_SKIP_FS_DIRS: frozenset[str] = frozenset({".git", "node_modules", ".venv", "__pycache__"})
_MAX_FS_ENTRIES: int = 5_000


async def _run_git_bytes(project_dir: Path, *args: str, timeout_s: float = 10.0) -> tuple[int, bytes]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=str(project_dir),
            env=build_sanitized_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return -1, b""
    try:
        stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=max(0.5, float(timeout_s)))
        return int(proc.returncode or 0), stdout_b or b""
    except TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return -1, b""


def _walk_fs_snapshot(root: Path) -> dict[str, list[int]]:
    files: dict[str, list[int]] = {}
    stack: list[Path] = [root]
    while stack and len(files) < _MAX_FS_ENTRIES:
        cur = stack.pop()
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if len(files) >= _MAX_FS_ENTRIES:
                break
            entry_path = Path(entry.path)
            if is_reparse_or_junction(entry_path):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in _SKIP_FS_DIRS:
                        continue
                    stack.append(entry_path)
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    rel = entry_path.relative_to(root).as_posix()
                    files[rel] = [int(st.st_size), int(st.st_mtime_ns)]
            except OSError:
                continue
    return files


def _stat_dirty_paths(root: Path, rel_paths: Sequence[str]) -> dict[str, list[int]]:
    stats: dict[str, list[int]] = {}
    for rel in rel_paths:
        if not rel:
            continue
        cand = root / rel
        if is_reparse_or_junction(cand):
            continue
        try:
            if cand.is_file():
                st = cand.stat(follow_symlinks=False)
                stats[str(rel)] = [int(st.st_size), int(st.st_mtime_ns)]
        except OSError:
            continue
    return stats


async def capture_project_snapshot(project_dir: Path) -> dict[str, Any]:
    """Capture a pre- or post-run snapshot scoped strictly to `project_dir`."""
    root = Path(project_dir).resolve(strict=False)
    if (root / ".git").exists():
        rc_head, out_head = await _run_git_bytes(root, "rev-parse", "--verify", "HEAD")
        head: str | None = out_head.decode("utf-8", errors="replace").strip() or None if rc_head == 0 else None

        tracked_hashes: dict[str, str] = {}
        if head is not None:
            rc_tree, out_tree = await _run_git_bytes(root, "ls-tree", "-r", "-z", "HEAD")
            if rc_tree == 0 and out_tree:
                for rec in out_tree.split(b"\x00"):
                    if not rec or b"\t" not in rec:
                        continue
                    meta_b, rel_b = rec.split(b"\t", 1)
                    meta_parts = meta_b.decode("utf-8", errors="replace").split()
                    if not meta_parts:
                        continue
                    sha = meta_parts[-1]
                    rel = rel_b.decode("utf-8", errors="replace").replace("\\", "/")
                    if rel:
                        tracked_hashes[rel] = sha

        porcelain: dict[str, str] = {}
        rc_st, out_st = await _run_git_bytes(root, "status", "--porcelain=v1", "-uall", "-z")
        if rc_st == 0 and out_st:
            records = out_st.split(b"\x00")
            idx = 0
            while idx < len(records):
                rec = records[idx]
                idx += 1
                if not rec or len(rec) < 4:
                    continue
                xy = rec[:2].decode("utf-8", errors="replace")
                path1 = rec[3:].decode("utf-8", errors="replace").replace("\\", "/")
                if path1:
                    porcelain[path1] = xy
                if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
                    if idx < len(records):
                        old_path = records[idx].decode("utf-8", errors="replace").replace("\\", "/")
                        idx += 1
                        if old_path:
                            porcelain[old_path] = f"{xy}:old"

        dirty_stats = await asyncio.to_thread(_stat_dirty_paths, root, list(porcelain.keys()))
        return {
            "kind": "git",
            "head": head,
            "tracked_hashes": tracked_hashes,
            "porcelain": porcelain,
            "dirty_stats": dirty_stats,
        }

    files = await asyncio.to_thread(_walk_fs_snapshot, root)
    return {
        "kind": "fs",
        "files": files,
    }


def _snapshot_file_map(snap: Mapping[str, Any]) -> dict[str, Any]:
    if snap.get("kind") == "fs":
        raw_files = snap.get("files")
        if isinstance(raw_files, Mapping):
            return {str(k): v for k, v in raw_files.items()}
        return {}
    if snap.get("kind") == "git":
        tracked = snap.get("tracked_hashes")
        porc = snap.get("porcelain")
        t_map = dict(tracked) if isinstance(tracked, Mapping) else {}
        p_map = dict(porc) if isinstance(porc, Mapping) else {}
        keys = set(t_map.keys()) | set(p_map.keys())
        return {str(k): (t_map.get(k), p_map.get(k)) for k in keys}
    return {}


def diff_project_snapshots(pre: Mapping[str, Any], post: Mapping[str, Any]) -> list[str]:
    """Pure diff between two snapshots returned by `capture_project_snapshot`."""
    if pre.get("kind") == "git" and post.get("kind") == "git":
        pre_tracked = pre.get("tracked_hashes") or {}
        post_tracked = post.get("tracked_hashes") or {}
        pre_porc = pre.get("porcelain") or {}
        post_porc = post.get("porcelain") or {}
        pre_stats = pre.get("dirty_stats")
        post_stats = post.get("dirty_stats")
        has_dirty_stats = isinstance(pre_stats, Mapping) and isinstance(post_stats, Mapping)

        changed: set[str] = set()
        for path in set(pre_tracked.keys()) | set(post_tracked.keys()):
            if pre_tracked.get(path) != post_tracked.get(path):
                changed.add(str(path))
        for path, status_xy in post_porc.items():
            if pre_porc.get(path) != status_xy:
                changed.add(str(path))
            elif has_dirty_stats:
                if pre_stats.get(path) != post_stats.get(path):
                    changed.add(str(path))
            elif status_xy:
                changed.add(str(path))
        for path in pre_porc:
            if path not in post_porc and path not in post_tracked:
                changed.add(str(path))
        return sorted(p for p in changed if p)

    pre_map = _snapshot_file_map(pre)
    post_map = _snapshot_file_map(post)
    changed_fs = [
        k for k in (set(pre_map.keys()) | set(post_map.keys())) if k and pre_map.get(k) != post_map.get(k)
    ]
    return sorted(changed_fs)
