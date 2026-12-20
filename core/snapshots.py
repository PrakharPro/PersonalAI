from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Sequence

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "data",
        ".rsi_worktrees",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iter_workspace_files(root: Path, *, max_file_bytes: int = _MAX_FILE_BYTES) -> dict[str, Path]:
    out: dict[str, Path] = {}
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        cur = Path(dirpath)
        for fname in sorted(filenames):
            fp = cur / fname
            try:
                if fp.is_symlink() or not fp.is_file():
                    continue
                if fp.stat().st_size > max_file_bytes:
                    continue
                rel = fp.relative_to(root).as_posix()
                out[rel] = fp
            except OSError:
                continue
    return out


def _decode_for_diff(data: bytes) -> list[str] | None:
    if b"\x00" in data[:4096]:
        return None
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


class CheckpointManager:
    """Content-addressed workspace snapshot & time-travel restore engine."""

    def __init__(
        self,
        *,
        store_dir: Path | str = Path("data/checkpoints"),
        bus: Any = None,
    ) -> None:
        self._store_dir = Path(store_dir)
        self._blobs_dir = self._store_dir / "blobs"
        self._index_path = self._store_dir / "index.json"
        self._bus = bus
        self._lock = threading.RLock()
        self._checkpoints: dict[str, dict[str, Any]] = {}
        self._load_index_unlocked()

    def bind_bus(self, bus: Any) -> None:
        self._bus = bus

    def _load_index_unlocked(self) -> None:
        if not self._index_path.is_file():
            self._checkpoints = {}
            return
        try:
            raw = json.loads(self._index_path.read_text(encoding="utf-8"))
            items = raw.get("checkpoints", raw) if isinstance(raw, dict) else {}
            if isinstance(items, dict):
                self._checkpoints = {str(k): dict(v) for k, v in items.items() if isinstance(v, dict)}
        except Exception as exc:
            logger.warning("Failed reading checkpoints index %s: %s", self._index_path, exc)
            self._checkpoints = {}

    def _save_index_unlocked(self) -> None:
        self._store_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "updated_at": time.time(), "checkpoints": self._checkpoints}
        tmp = self._index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._index_path)

    def _write_blob_unlocked(self, data: bytes) -> tuple[str, bool]:
        digest = _sha256_bytes(data)
        self._blobs_dir.mkdir(parents=True, exist_ok=True)
        blob_path = self._blobs_dir / digest
        if blob_path.is_file():
            return digest, False
        tmp = blob_path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, blob_path)
        return digest, True

    def _read_blob_unlocked(self, digest: str) -> bytes | None:
        p = self._blobs_dir / digest
        if not p.is_file():
            return None
        return p.read_bytes()

    def _emit(self, topic: str, payload: dict[str, Any]) -> None:
        if self._bus is None or not hasattr(self._bus, "emit_nowait"):
            return
        try:
            self._bus.emit_nowait(
                Event(topic=topic, payload=payload, source="snapshots", priority=Priority.NORMAL)
            )
        except Exception:
            pass

    @staticmethod
    def _summary_entry(entry: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in entry.items() if k != "files"}

    def create_checkpoint(
        self,
        workspace_path: str | Path,
        label: str = "",
        *,
        files: Sequence[str] | None = None,
        source: str = "manual",
    ) -> dict[str, Any]:
        root = Path(os.path.expandvars(os.path.expanduser(str(workspace_path)))).resolve(strict=False)
        if not root.is_dir():
            return {"ok": False, "error": f"Workspace directory not found: {root}"}

        full_workspace = files is None
        targets: dict[str, Path] = {}
        if files is not None:
            for raw_f in files:
                p = Path(raw_f)
                abs_p = (root / p).resolve(strict=False) if not p.is_absolute() else p.resolve(strict=False)
                if not abs_p.is_file():
                    continue
                try:
                    if abs_p.stat().st_size > _MAX_FILE_BYTES:
                        continue
                    rel = abs_p.relative_to(root).as_posix()
                except ValueError:
                    rel = abs_p.name
                targets[rel] = abs_p
        else:
            targets = _iter_workspace_files(root)

        with self._lock:
            self._load_index_unlocked()
            file_map: dict[str, dict[str, Any]] = {}
            total_bytes = 0
            new_blobs = 0
            for rel, fp in sorted(targets.items()):
                try:
                    data = fp.read_bytes()
                except OSError:
                    continue
                digest, created_new = self._write_blob_unlocked(data)
                if created_new:
                    new_blobs += 1
                total_bytes += len(data)
                file_map[rel] = {"sha256": digest, "size": len(data)}

            cp_id = f"cp_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            entry: dict[str, Any] = {
                "id": cp_id,
                "workspace_path": str(root),
                "label": str(label or f"Checkpoint {cp_id}").strip(),
                "source": str(source or "manual").strip(),
                "full_workspace": full_workspace,
                "created_at": time.time(),
                "file_count": len(file_map),
                "total_bytes": total_bytes,
                "new_blobs": new_blobs,
                "files": file_map,
            }
            self._checkpoints[cp_id] = entry
            self._save_index_unlocked()

        summary = self._summary_entry(entry)
        self._emit("checkpoint.created", dict(summary))
        return {"ok": True, "checkpoint": summary}

    def list_checkpoints(
        self,
        workspace_path: str | Path | None = None,
        *,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        norm_ws = (
            str(Path(os.path.expandvars(os.path.expanduser(str(workspace_path)))).resolve(strict=False)).lower()
            if workspace_path
            else None
        )
        with self._lock:
            self._load_index_unlocked()
            rows: list[dict[str, Any]] = []
            for entry in self._checkpoints.values():
                if norm_ws is not None and str(entry.get("workspace_path", "")).lower() != norm_ws:
                    continue
                rows.append(self._summary_entry(entry))
            rows.sort(key=lambda r: float(r.get("created_at", 0.0)), reverse=True)
            return rows[: max(1, int(limit or 30))]

    def diff_checkpoint(self, checkpoint_id: str, *, max_diff_chars: int = 40_000) -> dict[str, Any]:
        with self._lock:
            self._load_index_unlocked()
            entry = self._checkpoints.get(str(checkpoint_id or "").strip())
            if entry is None:
                return {"ok": False, "error": f"Checkpoint not found: {checkpoint_id!r}"}

            root = Path(entry["workspace_path"])
            snap_files: dict[str, dict[str, Any]] = dict(entry.get("files") or {})
            full_ws = bool(entry.get("full_workspace", True))
            cur_files = _iter_workspace_files(root) if full_ws else {
                rel: root / rel for rel in snap_files if (root / rel).is_file()
            }

            added: list[str] = []
            modified: list[str] = []
            deleted: list[str] = []
            unchanged = 0
            diff_chunks: list[str] = []

            all_rels = sorted(set(snap_files.keys()) | set(cur_files.keys()))
            for rel in all_rels:
                in_snap = rel in snap_files
                in_cur = rel in cur_files
                if in_cur and not in_snap:
                    added.append(rel)
                    try:
                        cur_b = cur_files[rel].read_bytes()
                        cur_lines = _decode_for_diff(cur_b)
                        if cur_lines is not None:
                            diff_chunks.extend(
                                difflib.unified_diff([], cur_lines, fromfile="/dev/null", tofile=f"b/{rel}")
                            )
                    except OSError:
                        pass
                elif in_snap and not in_cur:
                    deleted.append(rel)
                    old_b = self._read_blob_unlocked(snap_files[rel]["sha256"]) or b""
                    old_lines = _decode_for_diff(old_b)
                    if old_lines is not None:
                        diff_chunks.extend(
                            difflib.unified_diff(old_lines, [], fromfile=f"a/{rel}", tofile="/dev/null")
                        )
                else:
                    try:
                        cur_b = cur_files[rel].read_bytes()
                    except OSError:
                        deleted.append(rel)
                        continue
                    cur_sha = _sha256_bytes(cur_b)
                    old_sha = snap_files[rel]["sha256"]
                    if cur_sha == old_sha:
                        unchanged += 1
                    else:
                        modified.append(rel)
                        old_b = self._read_blob_unlocked(old_sha) or b""
                        old_lines = _decode_for_diff(old_b)
                        cur_lines = _decode_for_diff(cur_b)
                        if old_lines is not None and cur_lines is not None:
                            diff_chunks.extend(
                                difflib.unified_diff(old_lines, cur_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}")
                            )
                        else:
                            diff_chunks.append(f"Binary files a/{rel} and b/{rel} differ\n")

            unified = "".join(diff_chunks)
            if len(unified) > max_diff_chars:
                unified = unified[:max_diff_chars] + "\n... [diff truncated]"
            return {
                "ok": True,
                "checkpoint_id": entry["id"],
                "label": entry.get("label", ""),
                "workspace_path": str(root),
                "added": added,
                "modified": modified,
                "deleted": deleted,
                "unchanged_count": unchanged,
                "unified_diff": unified,
            }

    def restore_checkpoint(
        self,
        checkpoint_id: str,
        *,
        create_safety_backup: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            self._load_index_unlocked()
            entry = self._checkpoints.get(str(checkpoint_id or "").strip())
            if entry is None:
                return {"ok": False, "error": f"Checkpoint not found: {checkpoint_id!r}"}
            root = Path(entry["workspace_path"])
            snap_files: dict[str, dict[str, Any]] = dict(entry.get("files") or {})
            full_ws = bool(entry.get("full_workspace", True))
            cp_label = str(entry.get("label") or entry["id"])

        safety_id: str | None = None
        if create_safety_backup and root.is_dir():
            backup_res = self.create_checkpoint(
                root,
                label=f"pre_restore before {cp_label}",
                files=None if full_ws else list(snap_files.keys()),
                source="pre_restore",
            )
            if backup_res.get("ok"):
                safety_id = backup_res["checkpoint"]["id"]

        restored: list[str] = []
        removed: list[str] = []
        with self._lock:
            root.mkdir(parents=True, exist_ok=True)
            # Remove files added since full workspace checkpoint
            if full_ws:
                cur_files = _iter_workspace_files(root)
                for rel, fp in cur_files.items():
                    if rel not in snap_files:
                        try:
                            fp.unlink(missing_ok=True)
                            removed.append(rel)
                        except OSError:
                            pass

            # Restore exact snapshot bytes
            for rel, meta in snap_files.items():
                blob = self._read_blob_unlocked(meta["sha256"])
                if blob is None:
                    continue
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(blob)
                restored.append(rel)

        payload = {
            "ok": True,
            "checkpoint_id": str(checkpoint_id),
            "safety_checkpoint_id": safety_id,
            "workspace_path": str(root),
            "restored_count": len(restored),
            "removed_count": len(removed),
            "restored_files": restored[:100],
            "removed_files": removed[:100],
        }
        self._emit("checkpoint.restored", dict(payload))
        return payload

    def delete_checkpoint(self, checkpoint_id: str) -> bool:
        with self._lock:
            self._load_index_unlocked()
            removed = self._checkpoints.pop(str(checkpoint_id or "").strip(), None)
            if removed is None:
                return False
            self._save_index_unlocked()
            # Garbage-collect unreferenced blobs
            referenced: set[str] = set()
            for entry in self._checkpoints.values():
                for fmeta in (entry.get("files") or {}).values():
                    sha = fmeta.get("sha256")
                    if sha:
                        referenced.add(str(sha))
            for fmeta in (removed.get("files") or {}).values():
                sha = str(fmeta.get("sha256") or "")
                if sha and sha not in referenced:
                    try:
                        (self._blobs_dir / sha).unlink(missing_ok=True)
                    except OSError:
                        pass
            return True


_GLOBAL_CHECKPOINT_MGR: CheckpointManager | None = None


def get_checkpoint_manager() -> CheckpointManager:
    global _GLOBAL_CHECKPOINT_MGR
    if _GLOBAL_CHECKPOINT_MGR is None:
        _GLOBAL_CHECKPOINT_MGR = CheckpointManager()
    return _GLOBAL_CHECKPOINT_MGR


def register_snapshot_tools(
    registry: ToolRegistry,
    manager: CheckpointManager | None = None,
) -> CheckpointManager:
    """Register `checkpoint_manage` for workspace time-travel snapshots & rollback."""
    mgr = manager or get_checkpoint_manager()

    async def _handle_checkpoint_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.bus is not None and mgr._bus is None:
            mgr.bind_bus(ctx.bus)
        action = str(args.get("action") or "list").strip().lower()
        ws = str(args.get("workspace_path") or ctx.active_workspace_path or ".").strip()
        cp_id = str(args.get("checkpoint_id") or "").strip()

        if action == "create":
            files_arg = args.get("files") if isinstance(args.get("files"), list) else None
            res = await asyncio.to_thread(
                mgr.create_checkpoint,
                ws,
                str(args.get("label") or ""),
                files=files_arg,
                source=str(args.get("source") or "agent"),
            )
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"checkpoint created")
        if action == "list":
            filter_ws = args.get("workspace_path")
            items = await asyncio.to_thread(mgr.list_checkpoints, filter_ws, limit=int(args.get("limit") or 30))
            return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(items), "checkpoints": items}, ensure_ascii=False), summary=f"{len(items)} checkpoint(s)")
        if action == "diff":
            res = await asyncio.to_thread(mgr.diff_checkpoint, cp_id)
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"diff {cp_id}")
        if action == "restore":
            res = await asyncio.to_thread(
                mgr.restore_checkpoint,
                cp_id,
                create_safety_backup=bool(args.get("create_safety_backup", True)),
            )
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"restored {cp_id}")
        if action == "delete":
            deleted = await asyncio.to_thread(mgr.delete_checkpoint, cp_id)
            return ToolResult(ok=deleted, output=json.dumps({"ok": deleted, "deleted": cp_id}), summary=f"deleted {cp_id}")
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown checkpoint_manage action: {action!r}"}), summary="invalid action")

    def _cp_tier(args: dict[str, Any]) -> ToolTier:
        act = str(args.get("action") or "list").strip().lower()
        return ToolTier.READ_ONLY if act in ("list", "diff") else ToolTier.SAFE_WRITE

    registry.register(
        ToolSpec(
            name="checkpoint_manage",
            description="Workspace Time-Travel Checkpoints: create content-addressed snapshots, list, diff against current disk, restore (with auto pre_restore safety backup), or delete.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "list", "diff", "restore", "delete"]},
                    "workspace_path": {"type": ["string", "null"]},
                    "label": {"type": ["string", "null"]},
                    "checkpoint_id": {"type": ["string", "null"]},
                    "files": {"type": ["array", "null"], "items": {"type": "string"}},
                    "create_safety_backup": {"type": ["boolean", "null"]},
                    "limit": {"type": ["integer", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_cp_tier,
            handler=_handle_checkpoint_manage,
            mutating=True,
            worker_allowed=False,
            source="snapshots",
        )
    )
    return mgr
