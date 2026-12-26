from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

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
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _validate_path_arg(raw: Any, *, name: str) -> Path:
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (str, Path)):
        raise ValueError(f"{name} must be a non-empty path.")
    raw_str = str(raw)
    if not raw_str.strip() or "\x00" in raw_str:
        raise ValueError(f"{name} must be a non-empty path without NUL bytes.")
    return Path(os.path.expandvars(os.path.expanduser(raw_str.strip()))).resolve(strict=False)


def _validate_pos_int(value: Any, *, name: str) -> int:
    if value is None or isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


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
        if store_dir is None or isinstance(store_dir, bool) or not isinstance(store_dir, (str, Path)):
            raise ValueError("store_dir must be a non-empty path.")
        raw_store = str(store_dir)
        if not raw_store.strip() or "\x00" in raw_store:
            raise ValueError("store_dir must be a non-empty path.")
        self._store_dir = Path(raw_store.strip())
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
        if not _is_valid_sha256(digest):
            return None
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
        try:
            root = _validate_path_arg(workspace_path, name="workspace_path")
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if not root.is_dir():
            return {"ok": False, "error": f"Workspace directory not found: {root}"}

        full_workspace = files is None
        targets: dict[str, Path] = {}
        if files is not None:
            if isinstance(files, (str, bytes)) or not isinstance(files, Iterable):
                return {"ok": False, "error": "files must be a sequence of file paths."}
            file_items = list(files)
            if not file_items:
                return {"ok": False, "error": "files must not be empty when specified."}
            for raw_f in file_items:
                if (
                    raw_f is None
                    or isinstance(raw_f, bool)
                    or not isinstance(raw_f, (str, Path))
                    or not str(raw_f).strip()
                    or "\x00" in str(raw_f)
                ):
                    return {"ok": False, "error": f"Invalid file path in files: {raw_f!r}"}
                p = Path(str(raw_f).strip())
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
            eff_source = str(source or "manual").strip()
            entry: dict[str, Any] = {
                "id": cp_id,
                "workspace_path": str(root),
                "label": str(label or f"Checkpoint {cp_id}").strip(),
                "source": eff_source,
                "full_workspace": full_workspace,
                "created_at": time.time(),
                "file_count": len(file_map),
                "total_bytes": total_bytes,
                "new_blobs": new_blobs,
                "files": file_map,
            }
            self._checkpoints[cp_id] = entry
            if eff_source.lower() not in ("manual", "user"):
                self._prune_auto_checkpoints_unlocked(max_auto=15)
            else:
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
        eff_limit = _validate_pos_int(limit, name="limit")
        norm_ws: str | None = None
        if workspace_path is not None:
            if isinstance(workspace_path, bool) or not isinstance(workspace_path, (str, Path)):
                raise ValueError("workspace_path must be a string path or None.")
            raw_ws = str(workspace_path)
            if "\x00" in raw_ws:
                raise ValueError("workspace_path must not contain NUL bytes.")
            if raw_ws.strip():
                norm_ws = str(Path(os.path.expandvars(os.path.expanduser(raw_ws.strip()))).resolve(strict=False)).lower()
        with self._lock:
            self._load_index_unlocked()
            rows: list[dict[str, Any]] = []
            for entry in self._checkpoints.values():
                if norm_ws is not None and str(entry.get("workspace_path", "")).lower() != norm_ws:
                    continue
                rows.append(self._summary_entry(entry))
            rows.sort(key=lambda r: float(r.get("created_at", 0.0)), reverse=True)
            return rows[:eff_limit]

    def diff_checkpoint(self, checkpoint_id: str, *, max_diff_chars: int = 40_000) -> dict[str, Any]:
        eff_max = _validate_pos_int(max_diff_chars, name="max_diff_chars")
        if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
            return {"ok": False, "error": "checkpoint_id must be a non-empty string."}
        with self._lock:
            self._load_index_unlocked()
            entry = self._checkpoints.get(checkpoint_id.strip())
            if entry is None:
                return {"ok": False, "error": f"Checkpoint not found: {checkpoint_id!r}"}

            root = Path(entry["workspace_path"])
            snap_files: dict[str, Any] = dict(entry.get("files") or {})
            full_ws = bool(entry.get("full_workspace", True))
            cur_files = _iter_workspace_files(root) if full_ws else {
                rel: root / rel for rel in snap_files if isinstance(rel, str) and (root / rel).is_file()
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
                snap_meta = snap_files.get(rel) if in_snap else None
                old_sha = str(snap_meta.get("sha256") or "") if isinstance(snap_meta, Mapping) else ""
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
                    old_b = self._read_blob_unlocked(old_sha) or b""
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
            if len(unified) > eff_max:
                unified = unified[:eff_max] + "\n... [diff truncated]"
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
        if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
            return {"ok": False, "error": "checkpoint_id must be a non-empty string."}
        with self._lock:
            self._load_index_unlocked()
            entry = self._checkpoints.get(checkpoint_id.strip())
            if entry is None:
                return {"ok": False, "error": f"Checkpoint not found: {checkpoint_id!r}"}
            root = Path(entry["workspace_path"])
            root_resolved = root.resolve(strict=False)
            snap_files: dict[str, Any] = dict(entry.get("files") or {})
            full_ws = bool(entry.get("full_workspace", True))
            cp_label = str(entry.get("label") or entry["id"])

        safety_id: str | None = None
        if create_safety_backup and root.is_dir() and (full_ws or bool(snap_files)):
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
                if not isinstance(rel, str) or not rel.strip() or "\x00" in rel:
                    continue
                if not isinstance(meta, Mapping):
                    continue
                dest = (root / rel).resolve(strict=False)
                if dest == root_resolved or not dest.is_relative_to(root_resolved):
                    continue
                blob = self._read_blob_unlocked(str(meta.get("sha256") or ""))
                if blob is None:
                    continue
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

    def _gc_orphan_blobs_unlocked(self) -> int:
        referenced: set[str] = set()
        for entry in self._checkpoints.values():
            for fmeta in (entry.get("files") or {}).values():
                if isinstance(fmeta, Mapping):
                    sha = fmeta.get("sha256")
                    if _is_valid_sha256(sha):
                        referenced.add(str(sha))
        removed_blobs = 0
        if self._blobs_dir.is_dir():
            for bp in self._blobs_dir.iterdir():
                if bp.is_file() and bp.name not in referenced:
                    try:
                        bp.unlink(missing_ok=True)
                        removed_blobs += 1
                    except OSError:
                        pass
        return removed_blobs

    def _prune_auto_checkpoints_unlocked(self, max_auto: int = 15) -> int:
        keep_n = max(1, int(max_auto))
        auto_entries = [
            (cid, float(meta.get("created_at", 0.0)))
            for cid, meta in self._checkpoints.items()
            if str(meta.get("source") or "").strip().lower() not in ("manual", "user")
        ]
        auto_entries.sort(key=lambda item: item[1], reverse=True)
        pruned = 0
        for cid, _ts in auto_entries[keep_n:]:
            self._checkpoints.pop(cid, None)
            pruned += 1
        self._save_index_unlocked()
        if pruned > 0:
            self._gc_orphan_blobs_unlocked()
        return pruned

    def delete_checkpoint(self, checkpoint_id: str) -> bool:
        if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
            return False
        with self._lock:
            self._load_index_unlocked()
            removed = self._checkpoints.pop(checkpoint_id.strip(), None)
            if removed is None:
                return False
            self._save_index_unlocked()
            self._gc_orphan_blobs_unlocked()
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
    if registry is None:
        raise ValueError("registry must not be None.")
    mgr = manager or get_checkpoint_manager()

    async def _handle_checkpoint_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        safe_args = args if isinstance(args, Mapping) else {}
        if ctx.bus is not None and mgr._bus is None:
            mgr.bind_bus(ctx.bus)
        action = str(safe_args.get("action") or "list").strip().lower()
        ws = str(safe_args.get("workspace_path") or ctx.active_workspace_path or ".").strip()
        raw_cp_id = safe_args.get("checkpoint_id")
        cp_id = raw_cp_id.strip() if isinstance(raw_cp_id, str) else ""

        if action == "create":
            raw_files = safe_args.get("files")
            if raw_files is not None and not isinstance(raw_files, list):
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": "files must be a list of file paths."}),
                    summary="invalid files",
                )
            res = await asyncio.to_thread(
                mgr.create_checkpoint,
                ws,
                str(safe_args.get("label") or ""),
                files=raw_files,
                source=str(safe_args.get("source") or "agent"),
            )
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"checkpoint created")
        if action == "list":
            filter_ws = safe_args.get("workspace_path")
            if filter_ws is not None and not isinstance(filter_ws, str):
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": "workspace_path must be a string or null."}),
                    summary="invalid workspace_path",
                )
            raw_lim = safe_args.get("limit")
            try:
                eff_lim = 30 if raw_lim is None else _validate_pos_int(raw_lim, name="limit")
            except ValueError as exc:
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": str(exc)}),
                    summary="invalid limit",
                )
            norm_filter = filter_ws.strip() or None if isinstance(filter_ws, str) else None
            items = await asyncio.to_thread(mgr.list_checkpoints, norm_filter, limit=eff_lim)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(items), "checkpoints": items}, ensure_ascii=False), summary=f"{len(items)} checkpoint(s)")
        if action in ("diff", "restore", "delete") and not cp_id:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"checkpoint_id is required for action={action!r}."}),
                summary="missing checkpoint_id",
            )
        if action == "diff":
            res = await asyncio.to_thread(mgr.diff_checkpoint, cp_id)
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"diff {cp_id}")
        if action == "restore":
            res = await asyncio.to_thread(
                mgr.restore_checkpoint,
                cp_id,
                create_safety_backup=bool(safe_args.get("create_safety_backup", True)),
            )
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"restored {cp_id}")
        if action == "delete":
            deleted = await asyncio.to_thread(mgr.delete_checkpoint, cp_id)
            return ToolResult(ok=deleted, output=json.dumps({"ok": deleted, "deleted": cp_id}), summary=f"deleted {cp_id}")
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown checkpoint_manage action: {action!r}"}), summary="invalid action")

    def _cp_tier(args: dict[str, Any]) -> ToolTier:
        safe_args = args if isinstance(args, Mapping) else {}
        act = str(safe_args.get("action") or "list").strip().lower()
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
