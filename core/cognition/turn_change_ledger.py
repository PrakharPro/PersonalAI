"""Per-turn workspace file-change diff ledger with atomic 1-click undo snapshots."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import difflib
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Final
import uuid

TURN_CHANGES_TRACE_NAME: Final[str] = "__turn_changes__"
_MAX_FILES_SCANNED: Final[int] = 2000
_MAX_FILE_BYTES: Final[int] = 2 * 1024 * 1024
_MAX_CACHE_FILE_BYTES: Final[int] = 512 * 1024
_MAX_TOTAL_CACHE_BYTES: Final[int] = 24 * 1024 * 1024
_MAX_DIFF_CHARS: Final[int] = 12_000
_SKIP_DIRS: Final[frozenset[str]] = frozenset({
    ".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".rsi_worktrees", ".subagent_worktrees", "data",
})


@dataclass(slots=True)
class FileFingerprint:
    rel_path: str
    mtime_ns: int
    size: int
    sha256: str
    cached_bytes: bytes | None = None


@dataclass(slots=True)
class WorkspacePreSnapshot:
    workspace_root: Path
    files: dict[str, FileFingerprint] = field(default_factory=dict)
    truncated: bool = False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iter_workspace_files(root: Path) -> tuple[list[tuple[str, Path]], bool]:
    results: list[tuple[str, Path]] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS]
        for fname in sorted(filenames):
            if len(results) >= _MAX_FILES_SCANNED:
                truncated = True
                return results, truncated
            full = Path(dirpath) / fname
            if not full.is_file():
                continue
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            results.append((rel, full))
    return results, truncated


def capture_workspace_pre_snapshot(workspace_path: str) -> WorkspacePreSnapshot | None:
    """Capture a lightweight pre-turn snapshot of non-ignored workspace files."""
    raw = str(workspace_path or "").strip()
    if not raw:
        return None
    root = Path(raw).resolve()
    if not root.is_dir():
        return None

    entries, truncated = _iter_workspace_files(root)
    files: dict[str, FileFingerprint] = {}
    cached_total = 0

    for rel, full in entries:
        try:
            st = full.stat()
        except OSError:
            continue
        if st.st_size > _MAX_FILE_BYTES:
            continue
        try:
            data = full.read_bytes()
        except OSError:
            continue
        cached: bytes | None = None
        if len(data) <= _MAX_CACHE_FILE_BYTES and (cached_total + len(data)) <= _MAX_TOTAL_CACHE_BYTES:
            cached = data
            cached_total += len(data)
        files[rel] = FileFingerprint(rel, int(st.st_mtime_ns), int(st.st_size), _sha256_bytes(data), cached)
    return WorkspacePreSnapshot(workspace_root=root, files=files, truncated=truncated)


def _decode_text_safe(data: bytes) -> str | None:
    if b"\x00" in data[:4096]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode("latin-1")
        except Exception:
            return None


def _compute_unified_diff(rel: str, old_bytes: bytes | None, new_bytes: bytes | None) -> tuple[int, int, str]:
    old_txt = _decode_text_safe(old_bytes) if old_bytes is not None else ""
    new_txt = _decode_text_safe(new_bytes) if new_bytes is not None else ""
    if old_txt is None or new_txt is None:
        return 0, 0, "(binary file changed)"
    old_lines = old_txt.splitlines(keepends=True)
    new_lines = new_txt.splitlines(keepends=True)
    diff_lines = list(difflib.unified_diff(
        old_lines, new_lines,
        fromfile=f"a/{rel}" if old_bytes is not None else "/dev/null",
        tofile=f"b/{rel}" if new_bytes is not None else "/dev/null",
        n=3,
    ))
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    joined = "".join(diff_lines)
    if len(joined) > _MAX_DIFF_CHARS:
        joined = joined[:_MAX_DIFF_CHARS] + "\n... (diff truncated)\n"
    return added, removed, joined


def _safe_id_segment(val: str) -> str:
    cleaned = "".join(ch for ch in str(val or "") if ch.isalnum() or ch in ("_", "-", "."))
    return cleaned[:96] or "default"


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def finalize_turn_changes(
    pre: WorkspacePreSnapshot | None,
    *,
    thread_id: str,
    turn_id: str,
    snapshot_root: Path,
) -> dict[str, Any] | None:
    """Compare post-turn workspace state against `pre`, persist revert snapshot, and return summary."""
    if pre is None or not pre.workspace_root.is_dir():
        return None
    root = pre.workspace_root
    post_entries, _ = _iter_workspace_files(root)
    post_map: dict[str, Path] = dict(post_entries)

    changed_ui: list[dict[str, Any]] = []
    revert_files: list[dict[str, Any]] = []
    total_added = 0
    total_removed = 0

    all_paths = sorted(set(pre.files.keys()) | set(post_map.keys()))
    for rel in all_paths:
        old_fp = pre.files.get(rel)
        post_path = post_map.get(rel)

        if old_fp is None and post_path is not None:
            try:
                st = post_path.stat()
                if st.st_size > _MAX_FILE_BYTES:
                    continue
                new_bytes = post_path.read_bytes()
            except OSError:
                continue
            added, removed, diff_txt = _compute_unified_diff(rel, None, new_bytes)
            total_added += added
            total_removed += removed
            changed_ui.append({"path": rel, "status": "created", "added": added, "removed": removed, "diff": diff_txt})
            revert_files.append({"path": rel, "existed": False, "content_b64": None})
            continue

        if old_fp is not None and post_path is None:
            old_bytes = old_fp.cached_bytes
            if old_bytes is None:
                continue
            added, removed, diff_txt = _compute_unified_diff(rel, old_bytes, None)
            total_added += added
            total_removed += removed
            changed_ui.append({"path": rel, "status": "deleted", "added": added, "removed": removed, "diff": diff_txt})
            revert_files.append(
                {
                    "path": rel,
                    "existed": True,
                    "content_b64": base64.b64encode(old_bytes).decode("ascii"),
                }
            )
            continue

        if old_fp is not None and post_path is not None:
            try:
                st = post_path.stat()
                if st.st_size > _MAX_FILE_BYTES:
                    continue
                if int(st.st_mtime_ns) == old_fp.mtime_ns and int(st.st_size) == old_fp.size:
                    continue
                new_bytes = post_path.read_bytes()
            except OSError:
                continue
            if _sha256_bytes(new_bytes) == old_fp.sha256:
                continue
            old_bytes = old_fp.cached_bytes
            added, removed, diff_txt = _compute_unified_diff(rel, old_bytes, new_bytes)
            total_added += added
            total_removed += removed
            changed_ui.append({"path": rel, "status": "modified", "added": added, "removed": removed, "diff": diff_txt})
            if old_bytes is not None:
                revert_files.append(
                    {
                        "path": rel,
                        "existed": True,
                        "content_b64": base64.b64encode(old_bytes).decode("ascii"),
                    }
                )

    if not changed_ui:
        return None

    safe_tid = _safe_id_segment(thread_id)
    safe_turn = _safe_id_segment(turn_id)
    snap_path = Path(snapshot_root) / safe_tid / f"{safe_turn}.json"
    _write_json_atomic(snap_path, {
        "thread_id": safe_tid, "turn_id": safe_turn,
        "workspace_path": str(root), "reverted": False, "files": revert_files,
    })
    return {
        "turn_id": safe_turn, "thread_id": safe_tid, "workspace_path": str(root),
        "total_added": total_added, "total_removed": total_removed,
        "reverted": False, "files": changed_ui,
    }


def build_turn_changes_trace(summary: dict[str, Any]) -> dict[str, Any]:
    """Pack a turn-changes summary into a standard `tool_traces` entry (zero DB migration)."""
    files = list(summary.get("files") or ())
    return {
        "trace_id": f"turn_changes:{summary.get('turn_id', '')}",
        "tool_name": TURN_CHANGES_TRACE_NAME,
        "status": "ok",
        "args_preview": str(summary.get("workspace_path") or "")[:160],
        "summary": (
            f"{len(files)} file{'s' if len(files) != 1 else ''} changed "
            f"(+{int(summary.get('total_added') or 0)}/-{int(summary.get('total_removed') or 0)})"
        ),
        "output_preview": json.dumps(summary, ensure_ascii=False),
        "duration_ms": 0,
    }


def _resolve_jailed(root: Path, rel_path: str) -> Path | None:
    rel_clean = str(rel_path or "").replace("\\", "/").strip()
    if not rel_clean or rel_clean.startswith("/") or ".." in Path(rel_clean).parts:
        return None
    target = (root / rel_clean).resolve(strict=False)
    try:
        target.relative_to(root.resolve(strict=False))
    except ValueError:
        return None
    return target


def revert_turn_changes(
    snapshot_root: Path,
    *,
    thread_id: str,
    turn_id: str,
) -> dict[str, Any]:
    """Restore workspace files touched during `turn_id` to their exact pre-turn bytes."""
    safe_tid = _safe_id_segment(thread_id)
    safe_turn = _safe_id_segment(turn_id)
    snap_path = Path(snapshot_root) / safe_tid / f"{safe_turn}.json"
    if not snap_path.is_file():
        return {"ok": False, "error": f"Snapshot not found for turn '{safe_turn}'."}
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": f"Failed reading snapshot: {exc}"}
    if data.get("reverted"):
        return {"ok": True, "already_reverted": True, "restored": [], "deleted": []}

    ws_root = Path(str(data.get("workspace_path") or "")).resolve()
    if not ws_root.is_dir():
        return {"ok": False, "error": "Original workspace directory no longer exists."}

    restored: list[str] = []
    deleted: list[str] = []
    errors: list[str] = []

    for entry in data.get("files") or ():
        rel = str(entry.get("path") or "")
        target = _resolve_jailed(ws_root, rel)
        if target is None:
            errors.append(f"Refused unsafe path: {rel}")
            continue
        try:
            if not entry.get("existed"):
                if target.is_file():
                    target.unlink()
                    deleted.append(rel)
            else:
                b64 = entry.get("content_b64")
                if not isinstance(b64, str):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(base64.b64decode(b64.encode("ascii")))
                restored.append(rel)
        except Exception as exc:
            errors.append(f"{rel}: {exc}")

    if not errors:
        data["reverted"] = True
        _write_json_atomic(snap_path, data)
    return {
        "ok": len(errors) == 0, "thread_id": safe_tid, "turn_id": safe_turn,
        "restored": restored, "deleted": deleted, "errors": errors,
    }
