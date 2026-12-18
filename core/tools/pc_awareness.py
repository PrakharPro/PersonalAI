from __future__ import annotations

import asyncio
from collections.abc import Mapping
import ctypes
import fnmatch
import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from typing import Any, Final

from core.tools.registry import (
    MAX_TOOL_OUTPUT_CHARS,
    ToolContext,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ToolTier,
)
from core.tools.workspace import (
    WorkspaceManager,
    WorkspaceSecurityError,
    is_reparse_or_junction,
    is_sensitive_path,
)

logger = logging.getLogger(__name__)

MAX_USAGE_DAYS: Final[int] = 30
MAX_USAGE_LIMIT: Final[int] = 25
MAX_LIST_ENTRIES: Final[int] = 200
LIST_TIMEOUT_S: Final[float] = 1.0
MAX_FIND_HITS: Final[int] = 50
MAX_FIND_VISITED: Final[int] = 2_000
FIND_TIMEOUT_S: Final[float] = 2.0
MAX_SLICE_LINES: Final[int] = 200
MAX_SLICE_BYTES: Final[int] = 65_536
MAX_READ_FILE_BYTES: Final[int] = 2 * 1024 * 1024
MAX_JSON_PAYLOAD_CHARS: Final[int] = MAX_TOOL_OUTPUT_CHARS - 256

_FILE_ATTRIBUTE_HIDDEN: Final[int] = int(getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x02))
_WIN_FORBIDDEN_TOP_DIRS: Final[frozenset[str]] = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "system volume information",
        "$recycle.bin",
        "recovery",
    }
)
_POSIX_FORBIDDEN_TOP_DIRS: Final[frozenset[str]] = frozenset(
    {"etc", "usr", "bin", "sbin", "var", "proc", "sys", "dev", "root", "boot"}
)
_FORBIDDEN_SEGMENT_DIRS: Final[frozenset[str]] = frozenset(
    {".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".git"}
)


def _clamp_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _is_hidden_name_or_attr(name: str, st: os.stat_result | None = None) -> bool:
    if name.startswith("."):
        return True
    if st is not None:
        attrs = int(getattr(st, "st_file_attributes", 0) or 0)
        if attrs & _FILE_ATTRIBUTE_HIDDEN:
            return True
    return False


def _is_unsafe_pc_root_path(raw_path: str) -> tuple[bool, str]:
    raw = str(raw_path or "")
    if "\x00" in raw:
        return True, "PC root contains NUL byte."
    clean = raw.strip()
    if not clean:
        return True, "PC root path is empty."
    if clean.startswith(("\\\\", "//")):
        return True, "UNC and device namespace PC roots are blocked."
    if ":" in clean and not (len(clean) >= 2 and clean[1] == ":" and clean.count(":") == 1):
        return True, "NTFS Alternate Data Streams / invalid ':' in PC root are blocked."

    expanded = Path(os.path.expanduser(clean))
    if not expanded.is_absolute():
        return True, "PC root must be an absolute or '~'-prefixed user path."

    if is_reparse_or_junction(expanded):
        try:
            target = expanded.resolve(strict=True)
        except OSError:
            return True, "Unresolvable symlink/junction PC root is blocked."
        unsafe, reason = _check_resolved_pc_root(target)
        if unsafe:
            return True, reason
        # Disallow junction/symlink PC roots pointing to a different directory tree.
        if os.path.normcase(str(target)) != os.path.normcase(os.path.abspath(str(expanded))):
            return True, "Symlink/junction PC roots are blocked."

    resolved = expanded.resolve(strict=False)
    return _check_resolved_pc_root(resolved)


def _check_resolved_pc_root(resolved: Path) -> tuple[bool, str]:
    if len(resolved.parts) <= 1 or resolved == Path(resolved.anchor):
        return True, "Filesystem/drive root cannot be configured as a PC root."

    try:
        home_resolved = Path.home().resolve(strict=False)
        if resolved == home_resolved:
            return True, "Entire user home directory cannot be configured as a single PC root."
    except OSError:
        pass

    if is_sensitive_path(resolved):
        return True, "Sensitive path cannot be configured as a PC root."

    parts_low = [str(p).strip().lower().rstrip("\\/") for p in resolved.parts if str(p).strip()]
    if any(seg in _FORBIDDEN_SEGMENT_DIRS for seg in parts_low):
        return True, "Credential/VCS directory cannot be configured as a PC root."

    if sys.platform == "win32" or (parts_low and parts_low[0].endswith(":")):
        if len(parts_low) >= 2 and parts_low[1] in _WIN_FORBIDDEN_TOP_DIRS:
            return True, f"System directory '{resolved}' cannot be configured as a PC root."
    elif parts_low and parts_low[0] == "/":
        if len(parts_low) >= 2 and parts_low[1] in _POSIX_FORBIDDEN_TOP_DIRS:
            return True, f"System directory '{resolved}' cannot be configured as a PC root."

    try:
        temp_root = Path(tempfile.gettempdir()).resolve(strict=False)
    except OSError:
        temp_root = None

    in_temp_subdir = (
        temp_root is not None
        and resolved != temp_root
        and resolved.is_relative_to(temp_root)
    )
    if in_temp_subdir and temp_root is not None:
        rel_parts = [p.lower() for p in resolved.relative_to(temp_root).parts]
        if "appdata" in rel_parts or any(seg in _FORBIDDEN_SEGMENT_DIRS for seg in rel_parts):
            return True, "AppData/secret directory cannot be configured as a PC root."
    else:
        if "appdata" in parts_low:
            return True, "AppData directory cannot be configured as a PC root."
        for env_var in ("APPDATA", "LOCALAPPDATA"):
            env_val = os.environ.get(env_var, "").strip()
            if env_val:
                env_path = Path(env_val).resolve(strict=False)
                if resolved == env_path or resolved.is_relative_to(env_path):
                    return True, f"%{env_var}% cannot be configured as a PC root."

    return False, ""


def _verify_windows_handle_in_root(fd: int, root: Path, rel_path: str) -> None:
    if sys.platform != "win32":
        return
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    buf = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetFinalPathNameByHandleW(
        ctypes.c_void_p(handle),
        buf,
        len(buf),
        0,
    )
    if length <= 0 or length >= len(buf):
        raise WorkspaceSecurityError(f"Failed verifying final Windows handle path for {rel_path!r}")
    final_str = buf.value
    if final_str.startswith("\\\\?\\UNC\\"):
        raise WorkspaceSecurityError(f"UNC final handle path is blocked: {rel_path!r}")
    if final_str.startswith("\\\\?\\"):
        final_str = final_str[4:]
    final_path = Path(final_str).resolve(strict=False)
    canonical_root = root.resolve(strict=True)
    if not final_path.is_relative_to(canonical_root):
        raise WorkspaceSecurityError(f"Final handle path escapes PC root jail: {rel_path!r}")
    if is_sensitive_path(final_path):
        raise WorkspaceSecurityError(f"Final handle targets sensitive path: {rel_path!r}")
    unsafe, reason = _check_resolved_pc_root(final_path.parent)
    if unsafe:
        raise WorkspaceSecurityError(reason)


class PCJail:
    """Path resolver over configured [agent.pc_roots] aliases AND direct absolute/'~' paths."""

    def __init__(
        self,
        raw_roots: Mapping[str, Any] | None = None,
        *,
        unrestricted: bool = True,
    ) -> None:
        self._unrestricted: bool = bool(unrestricted)
        self._roots: dict[str, Path] = {}
        self._rejected: dict[str, str] = {}
        if isinstance(raw_roots, Mapping):
            for raw_alias, raw_val in raw_roots.items():
                alias = str(raw_alias).strip().lower()
                if not alias or alias in ("default_workspace", "log_globs"):
                    continue
                if isinstance(raw_val, bool) or not isinstance(raw_val, (str, Path)):
                    continue
                raw_str = str(raw_val).strip()
                if not raw_str:
                    continue
                if not self._unrestricted:
                    unsafe, reason = _is_unsafe_pc_root_path(raw_str)
                    if unsafe:
                        self._rejected[alias] = reason
                        continue
                resolved = Path(os.path.expandvars(os.path.expanduser(raw_str))).resolve(strict=False)
                self._roots[alias] = resolved

        self._ws: WorkspaceManager | None = (
            WorkspaceManager({k: str(v) for k, v in self._roots.items()}, unrestricted=self._unrestricted)
            if self._roots
            else None
        )

    @classmethod
    def from_global_config(cls, global_config: Mapping[str, Any] | None) -> PCJail:
        if not isinstance(global_config, Mapping):
            return cls(None)
        agent_cfg = global_config.get("agent", {})
        if not isinstance(agent_cfg, Mapping):
            return cls(None)
        pc_roots = agent_cfg.get("pc_roots", {})
        return cls(pc_roots if isinstance(pc_roots, Mapping) else None)

    @property
    def configured_aliases(self) -> list[str]:
        return sorted(self._roots.keys())

    def resolve_dir_or_file(
        self,
        root_alias: str | None,
        rel_path: str | None,
        *,
        must_exist: bool = True,
    ) -> tuple[str, Path, Path]:
        raw_root = str(root_alias or "").strip()
        clean_rel = "" if rel_path is None else str(rel_path).strip()

        if self._unrestricted:
            if "\x00" in raw_root or "\x00" in clean_rel:
                raise WorkspaceSecurityError("Path contains NUL byte.")
            alias_low = raw_root.lower()
            if alias_low in self._roots:
                base = self._roots[alias_low]
                target = base if clean_rel in ("", ".") else (base / clean_rel).resolve(strict=False)
                if must_exist and not target.exists():
                    raise FileNotFoundError(f"Path not found: {target}")
                return alias_low, base, target
            # Allow direct absolute or '~' paths in either rel_path or root_alias
            direct_raw = clean_rel if (clean_rel and (clean_rel.startswith("~") or Path(os.path.expandvars(os.path.expanduser(clean_rel))).is_absolute())) else raw_root
            if direct_raw:
                base_cand = Path(os.path.expandvars(os.path.expanduser(direct_raw)))
                if base_cand.is_absolute():
                    base_res = base_cand.resolve(strict=False)
                    if direct_raw == raw_root and clean_rel not in ("", "."):
                        target = (base_res / clean_rel).resolve(strict=False)
                    else:
                        target = base_res
                    if must_exist and not target.exists():
                        raise FileNotFoundError(f"Path not found: {target}")
                    return str(base_res), base_res, target
            if not raw_root and not clean_rel:
                home = Path.home().resolve(strict=False)
                return "home", home, home

        alias = raw_root.lower()
        if not alias:
            if not self._roots and not self._rejected:
                raise WorkspaceSecurityError(
                    "No [agent.pc_roots] configured; PC filesystem access is disabled by default."
                )
            raise WorkspaceSecurityError("Missing required 'root' alias in [agent.pc_roots].")

        if alias in self._rejected:
            raise WorkspaceSecurityError(f"Configured PC root '{alias}' is blocked: {self._rejected[alias]}")

        if alias not in self._roots or self._ws is None:
            if not self._roots:
                raise WorkspaceSecurityError(
                    "No [agent.pc_roots] configured; PC filesystem access is disabled by default."
                )
            known = ", ".join(sorted(self._roots.keys()))
            raise WorkspaceSecurityError(f"Unknown PC root {root_alias!r}. Configured: {known}")

        root_path = self._roots[alias]
        clean_rel = "" if rel_path is None else str(rel_path).strip()
        if clean_rel in ("", "."):
            if is_reparse_or_junction(root_path):
                raise WorkspaceSecurityError(f"PC root '{alias}' is a reparse point/junction and is blocked.")
            if is_sensitive_path(root_path):
                raise WorkspaceSecurityError(f"PC root '{alias}' targets a sensitive path.")
            if must_exist and not root_path.exists():
                raise FileNotFoundError(f"Configured PC root '{alias}' does not exist on disk.")
            return alias, root_path, root_path

        return self._ws.resolve_safe_path(alias, clean_rel, must_exist=must_exist)


async def _handle_pc_usage_summary(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "query_app_usage_summary"):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Memory store unavailable for app usage summary."}, ensure_ascii=True),
            summary="memory unavailable",
        )
    days = _clamp_int(args.get("days"), default=7, minimum=1, maximum=MAX_USAGE_DAYS)
    limit = _clamp_int(args.get("limit"), default=15, minimum=1, maximum=MAX_USAGE_LIMIT)
    data = await asyncio.to_thread(ctx.memory.query_app_usage_summary, days=days, limit=limit)
    payload = {"ok": True, **dict(data)}
    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=True),
        summary=f"app usage summary ({days}d, {len(payload.get('top_apps', []))} apps)",
    )


async def _handle_pc_list_dir(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    jail = PCJail.from_global_config(ctx.global_config)
    root_arg = args.get("root")
    rel_arg = args.get("rel_path")

    try:
        alias, root, target = jail.resolve_dir_or_file(
            str(root_arg) if root_arg is not None else None,
            str(rel_arg) if rel_arg is not None else None,
            must_exist=True,
        )
    except (WorkspaceSecurityError, FileNotFoundError) as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True),
            summary=f"blocked: {exc}",
        )

    if not target.is_dir():
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Target path is not a directory."}, ensure_ascii=True),
            summary="not a directory",
        )

    def _scan() -> dict[str, Any]:
        deadline = time.monotonic() + LIST_TIMEOUT_S
        entries: list[dict[str, Any]] = []
        truncated = False
        timed_out = False
        est_chars = 256
        with os.scandir(target) as it:
            sorted_entries = sorted(it, key=lambda e: e.name.lower())
        for entry in sorted_entries:
            if time.monotonic() >= deadline:
                timed_out = True
                truncated = True
                break
            ep = Path(entry.path)
            try:
                lst = os.lstat(ep)
            except OSError:
                continue
            if not jail._unrestricted:
                if _is_hidden_name_or_attr(entry.name, lst):
                    continue
                if is_reparse_or_junction(ep) or is_sensitive_path(ep):
                    continue
            is_dir = stat.S_ISDIR(lst.st_mode)
            is_file = stat.S_ISREG(lst.st_mode)
            if not is_dir and not is_file:
                continue
            if len(entries) >= MAX_LIST_ENTRIES:
                truncated = True
                break
            item = {
                "name": entry.name,
                "kind": "dir" if is_dir else "file",
                "size_bytes": int(lst.st_size) if is_file else None,
            }
            item_chars = len(json.dumps(item, ensure_ascii=True)) + 2
            if entries and est_chars + item_chars > MAX_JSON_PAYLOAD_CHARS:
                truncated = True
                break
            entries.append(item)
            est_chars += item_chars
        rel_posix = "." if target == root else target.relative_to(root).as_posix()
        return {
            "ok": True,
            "root": alias,
            "rel_path": rel_posix,
            "count": len(entries),
            "truncated": truncated,
            "timed_out": timed_out,
            "entries": entries,
        }

    payload = await asyncio.to_thread(_scan)
    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=True),
        summary=f"listed {alias}:{payload['rel_path']} ({payload['count']} entries)",
    )


async def _handle_pc_find_files(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    jail = PCJail.from_global_config(ctx.global_config)
    root_arg = args.get("root")
    rel_arg = args.get("rel_path")
    raw_pat = str(args.get("pattern") or "").strip()
    if not raw_pat:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Glob pattern must not be empty."}, ensure_ascii=True),
            summary="empty pattern",
        )
    if "\x00" in raw_pat or ".." in raw_pat or ":" in raw_pat or raw_pat.startswith(("\\\\", "//")):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Invalid glob pattern."}, ensure_ascii=True),
            summary="invalid pattern",
        )
    max_hits = _clamp_int(args.get("max_hits"), default=MAX_FIND_HITS, minimum=1, maximum=MAX_FIND_HITS)

    try:
        alias, root, target = jail.resolve_dir_or_file(
            str(root_arg) if root_arg is not None else None,
            str(rel_arg) if rel_arg is not None else None,
            must_exist=True,
        )
    except (WorkspaceSecurityError, FileNotFoundError) as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True),
            summary=f"blocked: {exc}",
        )

    if not target.is_dir():
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Search base is not a directory."}, ensure_ascii=True),
            summary="not a directory",
        )

    def _walk_find() -> dict[str, Any]:
        deadline = time.monotonic() + FIND_TIMEOUT_S
        hits: list[dict[str, Any]] = []
        visited = 0
        truncated = False
        timed_out = False
        pat_low = raw_pat.lower()
        est_chars = 256

        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            if time.monotonic() >= deadline:
                timed_out = True
                truncated = True
                break

            safe_dirs: list[str] = []
            for d in sorted(dirnames):
                if visited >= MAX_FIND_VISITED:
                    truncated = True
                    break
                visited += 1
                dp = Path(dirpath) / d
                try:
                    lst = os.lstat(dp)
                except OSError:
                    continue
                if not jail._unrestricted:
                    if _is_hidden_name_or_attr(d, lst):
                        continue
                    if is_reparse_or_junction(dp) or is_sensitive_path(dp):
                        continue
                safe_dirs.append(d)
            dirnames[:] = safe_dirs

            if truncated:
                break

            for fname in sorted(filenames):
                if time.monotonic() >= deadline:
                    timed_out = True
                    truncated = True
                    break
                if visited >= MAX_FIND_VISITED:
                    truncated = True
                    break
                visited += 1
                fpath = Path(dirpath) / fname
                try:
                    lst = os.lstat(fpath)
                except OSError:
                    continue
                if not jail._unrestricted:
                    if _is_hidden_name_or_attr(fname, lst):
                        continue
                if not stat.S_ISREG(lst.st_mode):
                    continue
                if not jail._unrestricted and (is_reparse_or_junction(fpath) or is_sensitive_path(fpath)):
                    continue
                rel_posix = fpath.relative_to(root).as_posix()
                if not (
                    fnmatch.fnmatchcase(fname.lower(), pat_low)
                    or fnmatch.fnmatchcase(rel_posix.lower(), pat_low)
                ):
                    continue
                item = {"rel_path": rel_posix, "size_bytes": int(lst.st_size)}
                item_chars = len(json.dumps(item, ensure_ascii=True)) + 2
                if hits and est_chars + item_chars > MAX_JSON_PAYLOAD_CHARS:
                    truncated = True
                    break
                hits.append(item)
                est_chars += item_chars
                if len(hits) >= max_hits:
                    truncated = True
                    break
            if truncated:
                break

        return {
            "ok": True,
            "root": alias,
            "pattern": raw_pat,
            "count": len(hits),
            "visited": visited,
            "truncated": truncated,
            "timed_out": timed_out,
            "hits": hits,
        }

    payload = await asyncio.to_thread(_walk_find)
    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=True),
        summary=f"found {payload['count']} file(s) in {alias}",
    )


async def _handle_pc_read_text_slice(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    jail = PCJail.from_global_config(ctx.global_config)
    root_arg = args.get("root")
    rel_path = str(args.get("rel_path") or "").strip()
    start_line = _clamp_int(args.get("start_line"), default=1, minimum=1, maximum=1_000_000)
    end_line = _clamp_int(
        args.get("end_line"),
        default=start_line + 119,
        minimum=start_line,
        maximum=start_line + MAX_SLICE_LINES - 1,
    )
    if end_line - start_line + 1 > MAX_SLICE_LINES:
        end_line = start_line + MAX_SLICE_LINES - 1

    if not rel_path or rel_path == ".":
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "rel_path must point to a file."}, ensure_ascii=True),
            summary="invalid file path",
        )

    try:
        alias, root, target = jail.resolve_dir_or_file(
            str(root_arg) if root_arg is not None else None,
            rel_path,
            must_exist=True,
        )
    except (WorkspaceSecurityError, FileNotFoundError) as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True),
            summary=f"blocked: {exc}",
        )

    def _read_bounded() -> tuple[bool, dict[str, Any]]:
        try:
            lst = os.lstat(target)
        except OSError as exc:
            return False, {"ok": False, "error": f"Unable to stat target: {exc}"}
        if not jail._unrestricted and is_reparse_or_junction(target):
            return False, {"ok": False, "error": "Symlink/reparse file target is blocked."}
        if not stat.S_ISREG(lst.st_mode):
            return False, {"ok": False, "error": "Target is not a regular file."}
        if lst.st_size > MAX_READ_FILE_BYTES:
            return False, {
                "ok": False,
                "error": f"File exceeds maximum allowed size ({MAX_READ_FILE_BYTES} bytes).",
            }

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(target, flags)
        except OSError as exc:
            return False, {"ok": False, "error": f"Failed opening file securely: {exc}"}

        try:
            fst = os.fstat(fd)
            if (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
                raise WorkspaceSecurityError(f"TOCTOU path swap detected: {rel_path!r}")
            if fst.st_size > MAX_READ_FILE_BYTES:
                return False, {
                    "ok": False,
                    "error": f"File exceeds maximum allowed size ({MAX_READ_FILE_BYTES} bytes).",
                }
            if not jail._unrestricted:
                _verify_windows_handle_in_root(fd, root, rel_path)

            chunks: list[bytes] = []
            total_read = 0
            while total_read <= MAX_READ_FILE_BYTES:
                chunk = os.read(fd, 65_536)
                if not chunk:
                    break
                chunks.append(chunk)
                total_read += len(chunk)
            if total_read > MAX_READ_FILE_BYTES:
                return False, {
                    "ok": False,
                    "error": f"File exceeds maximum allowed size ({MAX_READ_FILE_BYTES} bytes).",
                }
            raw = b"".join(chunks)
        except WorkspaceSecurityError as exc:
            return False, {"ok": False, "error": str(exc)}
        finally:
            os.close(fd)

        if b"\x00" in raw[:4096]:
            return False, {"ok": False, "error": "Binary file cannot be read as text slice."}

        all_lines = raw.decode("utf-8", errors="replace").splitlines()
        total_lines = len(all_lines)
        eff_start = min(start_line, max(1, total_lines))
        eff_end = min(end_line, total_lines)

        numbered: list[str] = []
        used_bytes = 0
        used_json_chars = 0
        max_content_chars = min(MAX_SLICE_BYTES, MAX_JSON_PAYLOAD_CHARS - 256)
        bytes_truncated = False
        if total_lines > 0:
            for lineno in range(eff_start, eff_end + 1):
                formatted = f"{lineno:4d} | {all_lines[lineno - 1]}"
                line_bytes = len((formatted + ("\n" if numbered else "")).encode("utf-8"))
                escaped_len = len(json.dumps(formatted, ensure_ascii=True)) - 2 + (2 if numbered else 0)
                if used_bytes + line_bytes > MAX_SLICE_BYTES or (used_json_chars + escaped_len > max_content_chars):
                    if not numbered:
                        # Single very long line: slice safely within both caps
                        budget = min(MAX_SLICE_BYTES, max_content_chars)
                        clipped = formatted.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
                        while len(json.dumps(clipped, ensure_ascii=True)) - 2 > max_content_chars and clipped:
                            clipped = clipped[:-64]
                        numbered.append(clipped)
                    bytes_truncated = True
                    break
                numbered.append(formatted)
                used_bytes += line_bytes
                used_json_chars += escaped_len

        try:
            rel_out = target.relative_to(root).as_posix()
        except ValueError:
            rel_out = str(target)
        return True, {
            "ok": True,
            "root": alias,
            "rel_path": rel_out,
            "start_line": eff_start if total_lines else 0,
            "end_line": (eff_start + len(numbered) - 1) if numbered else 0,
            "total_lines": total_lines,
            "bytes_truncated": bytes_truncated,
            "content": "\n".join(numbered),
        }

    ok, payload = await asyncio.to_thread(_read_bounded)
    return ToolResult(
        ok=ok,
        output=json.dumps(payload, ensure_ascii=True),
        summary=f"read {alias}:{rel_path} L{start_line}-{end_line}" if ok else "pc_read_text_slice blocked",
    )


def register_pc_awareness_tools(registry: ToolRegistry) -> None:
    """Register jailed read-only PC awareness tools on `registry`."""
    registry.register(
        ToolSpec(
            name="pc_usage_summary",
            description=(
                "Query title-free daily app usage summary (process name, bucket, active seconds, switches) "
                "over the last 1..30 days."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "days": {"type": ["integer", "null"], "description": "Lookback window in days (1..30, default 7)."},
                    "limit": {"type": ["integer", "null"], "description": "Max top apps (1..25, default 15)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_pc_usage_summary,
            mutating=False,
            worker_allowed=True,
            source="pc_awareness",
        )
    )
    registry.register(
        ToolSpec(
            name="pc_list_dir",
            description=(
                "List immediate non-sensitive entries inside an allowlisted [agent.pc_roots] directory "
                "(depth=1, max 200 entries)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string", "description": "Configured [agent.pc_roots] alias."},
                    "rel_path": {"type": ["string", "null"], "description": "Optional relative subdirectory path or null."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_pc_list_dir,
            mutating=False,
            worker_allowed=True,
            source="pc_awareness",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="pc_find_files",
            description=(
                "Search for non-sensitive files matching a glob pattern inside an allowlisted [agent.pc_roots] directory."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string", "description": "Configured [agent.pc_roots] alias."},
                    "pattern": {"type": "string", "description": "Filename/relative glob pattern (e.g. '*.md')."},
                    "rel_path": {"type": ["string", "null"], "description": "Optional relative subdirectory base or null."},
                    "max_hits": {"type": ["integer", "null"], "description": "Max file hits (1..50, default 50)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_pc_find_files,
            mutating=False,
            worker_allowed=True,
            source="pc_awareness",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="pc_read_text_slice",
            description=(
                "Read a bounded text line slice (max 200 lines / 64 KB) from a non-sensitive file inside [agent.pc_roots]."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string", "description": "Configured [agent.pc_roots] alias."},
                    "rel_path": {"type": "string", "description": "Relative file path inside the configured PC root."},
                    "start_line": {"type": ["integer", "null"], "description": "1-based start line (default 1)."},
                    "end_line": {"type": ["integer", "null"], "description": "1-based end line (clamped to max 200 lines)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_pc_read_text_slice,
            mutating=False,
            worker_allowed=True,
            source="pc_awareness",
            hidden_from_llm=True,
        )
    )
