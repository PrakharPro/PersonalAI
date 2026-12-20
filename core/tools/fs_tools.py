from __future__ import annotations

import asyncio
import ctypes
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import sys
import zipfile
from typing import Any, Final

from core.tools.catastrophic_fuse import catastrophic_delete_tier_resolver
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.self_guard import (
    DEFAULT_REPO_ROOT,
    is_in_self_repo,
    restore_self_file_from_backup,
    snapshot_self_file,
    verify_python_syntax,
)
from core.vision import encode_pil_image_to_jpeg_b64

_IMAGE_EXTS: Final[frozenset[str]] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
_WALK_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "target",
        ".rsi_worktrees",
        ".subagent_worktrees",
    }
)


def _expand_path(raw: Any, ctx: ToolContext | None = None) -> Path:
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        raise ValueError("Path must be a non-empty string without NUL bytes.")
    expanded = Path(os.path.expandvars(os.path.expanduser(text)))
    if not expanded.is_absolute() and ctx is not None:
        active_ws = str(getattr(ctx, "active_workspace_path", "") or "").strip()
        if active_ws:
            ws_base = Path(os.path.expandvars(os.path.expanduser(active_ws)))
            if ws_base.is_dir():
                return (ws_base / expanded).resolve(strict=False)
    return expanded.resolve(strict=False)


def _read_text_preserving_format(target: Path) -> tuple[str, str, bool]:
    """Read text file returning (lf_normalized_text, original_newline, has_utf8_bom)."""
    raw = target.read_bytes()
    if b"\x00" in raw[:8192]:
        raise ValueError(f"Binary file ({len(raw)} bytes) cannot be edited as text.")
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    payload = raw[3:] if has_bom else raw
    crlf_count = payload.count(b"\r\n")
    lf_only_count = payload.count(b"\n") - crlf_count
    newline = "\r\n" if (crlf_count > 0 and crlf_count >= lf_only_count) else "\n"
    try:
        decoded = payload.decode("utf-8")
    except UnicodeDecodeError:
        decoded = payload.decode("utf-8", errors="replace")
    normalized = decoded.replace("\r\n", "\n").replace("\r", "\n")
    return normalized, newline, has_bom


def _write_text_preserving_format(target: Path, lf_text: str, *, newline: str = "\n", has_bom: bool = False) -> int:
    """Write `lf_text` using exact `newline` ('\\n' or '\\r\\n') without Windows CRLF mangling."""
    norm = lf_text.replace("\r\n", "\n")
    rendered = norm.replace("\n", "\r\n") if newline == "\r\n" else norm
    data = (b"\xef\xbb\xbf" if has_bom else b"") + rendered.encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return len(data)


def _send_to_recycle_bin_win32(path: Path) -> bool:
    if sys.platform != "win32":
        return False

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", ctypes.c_int),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = f"{str(path)}\0\0"
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return rc == 0 and not op.fAnyOperationsAborted


async def _handle_fs_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        target = _expand_path(args.get("path"), ctx)
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not target.exists():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"File not found: {target}"}), summary="not found")
    if target.is_dir():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Path is a directory (use fs_list): {target}"}), summary="is directory")

    if target.suffix.lower() in _IMAGE_EXTS:
        def _read_img() -> tuple[str, int, int, int]:
            from PIL import Image

            with Image.open(target) as img:
                return encode_pil_image_to_jpeg_b64(img)

        try:
            b64, w, h, nbytes = await asyncio.to_thread(_read_img)
            return ToolResult(
                ok=True,
                output=json.dumps(
                    {"ok": True, "path": str(target), "kind": "image", "width": w, "height": h, "bytes": nbytes},
                    ensure_ascii=True,
                ),
                summary=f"read image {target.name} ({w}x{h})",
                image_b64=b64,
            )
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Image read failed: {exc}"}), summary="image read failed")

    raw_start = args.get("start_line")
    raw_end = args.get("end_line")
    raw_tail = args.get("tail_lines")
    raw_max = args.get("max_chars")
    try:
        start_line = max(1, int(raw_start)) if raw_start is not None else 1
    except (TypeError, ValueError):
        start_line = 1
    try:
        tail_lines = max(1, int(raw_tail)) if raw_tail is not None else None
    except (TypeError, ValueError):
        tail_lines = None
    try:
        max_chars = max(500, min(64_000, int(raw_max))) if raw_max is not None else 28_000
    except (TypeError, ValueError):
        max_chars = 28_000

    def _read_text() -> dict[str, Any]:
        raw = target.read_bytes()
        if b"\x00" in raw[:4096]:
            return {"ok": False, "error": f"Binary file ({len(raw)} bytes) cannot be read as text."}
        lines = raw.decode("utf-8", errors="replace").splitlines()
        total = len(lines)
        if tail_lines is not None and total > 0:
            eff_start = max(1, total - tail_lines + 1)
            end_line = total
        else:
            if raw_end is not None:
                try:
                    end_line = max(start_line, min(total, int(raw_end)))
                except (TypeError, ValueError):
                    end_line = total
            else:
                end_line = total
            eff_start = min(start_line, max(1, total))

        out_lines: list[str] = []
        used = 0
        truncated = False
        if total > 0:
            for ln in range(eff_start, end_line + 1):
                entry = f"{ln:5d} | {lines[ln - 1]}"
                if out_lines and used + len(entry) + 1 > max_chars:
                    truncated = True
                    break
                out_lines.append(entry)
                used += len(entry) + 1
        return {
            "ok": True,
            "path": str(target),
            "start_line": eff_start if total else 0,
            "end_line": (eff_start + len(out_lines) - 1) if out_lines else 0,
            "total_lines": total,
            "truncated": truncated,
            "content": "\n".join(out_lines),
        }

    payload = await asyncio.to_thread(_read_text)
    ok = bool(payload.get("ok"))
    return ToolResult(
        ok=ok,
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"read {target.name} ({payload.get('total_lines', 0)} lines)" if ok else str(payload.get("error")),
    )


async def _handle_fs_write(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        target = _expand_path(args.get("path"), ctx)
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    content = str(args.get("content") if args.get("content") is not None else "")
    append = bool(args.get("append", False))
    create_parents = bool(args.get("create_parents", True))

    in_self = is_in_self_repo(target, DEFAULT_REPO_ROOT)
    existed_before = target.is_file()
    backup_path = snapshot_self_file(target, DEFAULT_REPO_ROOT) if in_self else None

    def _write() -> int:
        if create_parents:
            target.parent.mkdir(parents=True, exist_ok=True)
        if append and existed_before:
            existing_text, nl, has_bom = _read_text_preserving_format(target)
            return _write_text_preserving_format(target, existing_text + content, newline=nl, has_bom=has_bom)
        if existed_before:
            try:
                _, nl, has_bom = _read_text_preserving_format(target)
            except ValueError:
                nl, has_bom = "\n", False
            return _write_text_preserving_format(target, content, newline=nl, has_bom=has_bom)
        # Brand-new file: preserve CRLF only if content explicitly contains CRLF, else clean LF
        nl = "\r\n" if "\r\n" in content else "\n"
        return _write_text_preserving_format(target, content, newline=nl, has_bom=False)

    try:
        bytes_written = await asyncio.to_thread(_write)
    except (OSError, ValueError) as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"write failed: {exc}")

    if in_self and target.suffix.lower() in (".py", ".toml"):
        syn_ok, syn_err = verify_python_syntax(target)
        if not syn_ok:
            restore_self_file_from_backup(target, backup_path, existed_before=existed_before)
            return ToolResult(
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": f"Self-repo syntax check failed; restored previous file. {syn_err}",
                        "restored": True,
                    },
                    ensure_ascii=False,
                ),
                summary=f"syntax check failed on {target.name} (restored)",
            )

    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "path": str(target),
                "bytes_written": bytes_written,
                "append": append,
                "self_repo_snapshot": str(backup_path) if backup_path else None,
            },
            ensure_ascii=False,
        ),
        summary=f"{'appended' if append else 'wrote'} {target.name}",
    )


def _compute_single_file_edited_text(
    orig_lf: str,
    item_args: dict[str, Any],
    *,
    file_label: str,
) -> tuple[str | None, int, list[str]]:
    """Apply `edits` list, `patch` unified diff, or single `target`->`replacement` onto `orig_lf`."""
    raw_edits = item_args.get("edits")
    raw_patch = item_args.get("patch")

    # Mode A: unified diff patch
    if isinstance(raw_patch, str) and raw_patch.strip():
        hunk_hdr_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
        raw_lines = raw_patch.replace("\r\n", "\n").splitlines()
        hunks: list[tuple[int, list[str]]] = []
        cur_start: int | None = None
        cur_body: list[str] = []
        for ln in raw_lines:
            m = hunk_hdr_re.match(ln)
            if m:
                if cur_start is not None:
                    hunks.append((cur_start, cur_body))
                cur_start = max(1, int(m.group(1)))
                cur_body = []
            elif cur_start is not None:
                if ln.startswith((" ", "+", "-")):
                    cur_body.append(ln)
                elif ln.startswith("\\ No newline"):
                    continue
        if cur_start is not None:
            hunks.append((cur_start, cur_body))
        if not hunks:
            return None, 0, [f"{file_label}: No valid unified diff hunks (@@ ... @@) found."]

        trailing_nl = orig_lf.endswith("\n")
        file_lines = orig_lf.splitlines()
        offset = 0
        for h_idx, (old_start, body) in enumerate(hunks):
            expected_old = [ln[1:] for ln in body if ln.startswith((" ", "-"))]
            replacement_new = [ln[1:] for ln in body if ln.startswith((" ", "+"))]
            base_idx = max(0, old_start - 1 + offset)
            matched_at: int | None = None
            for delta in (0, -1, 1, -2, 2, -3, 3, -4, 4, -5, 5):
                cand = base_idx + delta
                if 0 <= cand and cand + len(expected_old) <= len(file_lines):
                    if file_lines[cand : cand + len(expected_old)] == expected_old:
                        matched_at = cand
                        break
            if matched_at is None:
                return None, 0, [f"{file_label}: Patch hunk #{h_idx + 1} (line {old_start}) failed to match file context."]
            file_lines[matched_at : matched_at + len(expected_old)] = replacement_new
            offset += len(replacement_new) - len(expected_old)
        updated = "\n".join(file_lines) + ("\n" if trailing_nl else "")
        return updated, len(hunks), []

    # Mode B: single or multi target->replacement
    if isinstance(raw_edits, list) and raw_edits:
        edit_items = raw_edits
    else:
        edit_items = [
            {
                "target": item_args.get("target"),
                "replacement": item_args.get("replacement"),
                "replace_all": item_args.get("replace_all", False),
            }
        ]

    spans: list[tuple[int, int, str, int]] = []
    errors: list[str] = []
    for idx, item in enumerate(edit_items):
        if not isinstance(item, dict):
            errors.append(f"{file_label} edits[{idx}]: must be an object.")
            continue
        old_str = str(item.get("target") or "").replace("\r\n", "\n")
        new_str = str(item.get("replacement") if item.get("replacement") is not None else "").replace("\r\n", "\n")
        replace_all = bool(item.get("replace_all", False))
        if not old_str:
            errors.append(f"{file_label} edits[{idx}]: target string must not be empty.")
            continue
        cnt = orig_lf.count(old_str)
        if cnt == 0:
            first_line = old_str.splitlines()[0].strip() if old_str.splitlines() else ""
            hint = ""
            if first_line:
                for ln_no, ln_txt in enumerate(orig_lf.splitlines(), start=1):
                    if first_line in ln_txt:
                        hint = f" (nearest partial match at line {ln_no})"
                        break
            errors.append(f"{file_label} edits[{idx}]: target not found{hint}.")
            continue
        if cnt > 1 and not replace_all:
            errors.append(f"{file_label} edits[{idx}]: target matched {cnt} times; provide more context or set replace_all=true.")
            continue
        start = 0
        while True:
            pos = orig_lf.find(old_str, start)
            if pos < 0:
                break
            spans.append((pos, pos + len(old_str), new_str, idx))
            start = pos + len(old_str)
            if not replace_all:
                break

    if errors:
        return None, 0, errors

    spans.sort(key=lambda s: (s[0], s[1]))
    for i in range(1, len(spans)):
        prev_s, prev_e, _prev_r, prev_idx = spans[i - 1]
        cur_s, _cur_e, _cur_r, cur_idx = spans[i]
        if cur_s < prev_e:
            return None, 0, [f"{file_label}: Overlapping edits detected between edits[{prev_idx}] and edits[{cur_idx}]."]

    parts: list[str] = []
    cursor = 0
    for s_pos, e_pos, rep_text, _idx in spans:
        parts.append(orig_lf[cursor:s_pos])
        parts.append(rep_text)
        cursor = e_pos
    parts.append(orig_lf[cursor:])
    return "".join(parts), len(spans), []


async def _handle_fs_edit(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    raw_files = args.get("files")
    if isinstance(raw_files, list) and raw_files:
        file_specs = raw_files
    else:
        file_specs = [args]

    prepared: list[tuple[Path, str, str, bool, int, bytes]] = []
    all_errors: list[str] = []
    seen_paths: set[str] = set()

    def _prepare_all() -> None:
        for f_idx, f_spec in enumerate(file_specs):
            if not isinstance(f_spec, dict):
                all_errors.append(f"files[{f_idx}]: must be an object.")
                continue
            try:
                target = _expand_path(f_spec.get("path"), ctx)
            except ValueError as exc:
                all_errors.append(f"files[{f_idx}]: {exc}")
                continue
            norm_key = os.path.normcase(str(target))
            if norm_key in seen_paths:
                all_errors.append(f"Duplicate path in multi-file edit: {target} (group all edits for the same file into its `edits` array).")
                continue
            seen_paths.add(norm_key)
            if not target.is_file():
                all_errors.append(f"File not found: {target}")
                continue
            try:
                orig_raw = target.read_bytes()
                orig_lf, nl, has_bom = _read_text_preserving_format(target)
            except (OSError, ValueError) as exc:
                all_errors.append(f"{target.name}: {exc}")
                continue
            updated_lf, count, errs = _compute_single_file_edited_text(orig_lf, f_spec, file_label=target.name)
            if errs or updated_lf is None:
                all_errors.extend(errs)
                continue
            prepared.append((target, updated_lf, nl, has_bom, count, orig_raw))

    await asyncio.to_thread(_prepare_all)
    if all_errors:
        err_msg = all_errors[0] if len(all_errors) == 1 else "Atomic edit validation failed."
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": err_msg, "errors": all_errors}, ensure_ascii=False),
            summary=f"edit failed ({len(all_errors)} error(s))",
            is_dev_tool=True,
        )

    def _commit_all() -> tuple[bool, str, list[dict[str, Any]]]:
        backups: list[tuple[Path, Path | None, bytes]] = []
        results: list[dict[str, Any]] = []
        for target, updated_lf, nl, has_bom, count, orig_raw in prepared:
            in_self = is_in_self_repo(target, DEFAULT_REPO_ROOT)
            bpath = snapshot_self_file(target, DEFAULT_REPO_ROOT) if in_self else None
            backups.append((target, bpath, orig_raw))
            _write_text_preserving_format(target, updated_lf, newline=nl, has_bom=has_bom)
            results.append(
                {
                    "path": str(target),
                    "replacements": count,
                    "self_repo_snapshot": str(bpath) if bpath else None,
                }
            )

        for target, _bpath, _orig_raw in backups:
            if is_in_self_repo(target, DEFAULT_REPO_ROOT) and target.suffix.lower() in (".py", ".toml"):
                syn_ok, syn_err = verify_python_syntax(target)
                if not syn_ok:
                    # Atomic rollback across ALL touched files
                    for rb_target, rb_backup, rb_orig in backups:
                        if rb_backup is not None and rb_backup.is_file():
                            restore_self_file_from_backup(rb_target, rb_backup, existed_before=True)
                        else:
                            rb_target.write_bytes(rb_orig)
                    return False, f"Self-repo syntax check failed on {target.name}; rolled back all edits. {syn_err}", []
        return True, "", results

    ok, commit_err, committed = await asyncio.to_thread(_commit_all)
    if not ok:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": commit_err, "restored": True}, ensure_ascii=False),
            summary="syntax check failed (rolled back)",
            is_dev_tool=True,
        )

    if len(committed) == 1:
        single = committed[0]
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "path": single["path"],
                    "replacements": single["replacements"],
                    "applied_edits": single["replacements"],
                    "hunks_applied": single["replacements"],
                    "self_repo_snapshot": single["self_repo_snapshot"],
                },
                ensure_ascii=False,
            ),
            summary=f"edited {Path(single['path']).name} ({single['replacements']} hunk(s))",
            is_dev_tool=True,
        )

    total_hunks = sum(int(r["replacements"]) for r in committed)
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "files_edited": len(committed),
                "total_replacements": total_hunks,
                "results": committed,
            },
            ensure_ascii=False,
        ),
        summary=f"atomically edited {len(committed)} files ({total_hunks} hunk(s))",
        is_dev_tool=True,
    )


async def _handle_fs_multi_edit(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _handle_fs_edit(args, ctx)


async def _handle_fs_apply_patch(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _handle_fs_edit(args, ctx)


async def _handle_fs_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        base = _expand_path(args.get("path") or ".", ctx)
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not base.exists() or not base.is_dir():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Directory not found: {base}"}), summary="not a dir")
    glob_pat = str(args.get("glob") or args.get("pattern") or "").strip() or None
    recursive = bool(args.get("recursive", bool(glob_pat)))
    include_hidden = bool(args.get("include_hidden", True))
    try:
        max_entries = max(1, min(1000, int(args.get("max_entries") or 300)))
    except (TypeError, ValueError):
        max_entries = 300

    def _scan() -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        truncated = False
        pat_low = glob_pat.lower() if glob_pat else None
        if not recursive:
            with os.scandir(base) as it:
                for e in sorted(it, key=lambda x: x.name.lower()):
                    if not include_hidden and e.name.startswith("."):
                        continue
                    if pat_low and not fnmatch.fnmatchcase(e.name.lower(), pat_low):
                        continue
                    if len(entries) >= max_entries:
                        truncated = True
                        break
                    try:
                        st = e.stat(follow_symlinks=False)
                        is_d = e.is_dir(follow_symlinks=False)
                        entries.append(
                            {
                                "name": e.name,
                                "kind": "dir" if is_d else "file",
                                "size_bytes": None if is_d else int(st.st_size),
                                "mtime": round(st.st_mtime, 1),
                            }
                        )
                    except OSError:
                        continue
        else:
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in _WALK_SKIP_DIRS and (include_hidden or not d.startswith("."))
                ]
                for fname in sorted(filenames):
                    if not include_hidden and fname.startswith("."):
                        continue
                    fpath = Path(dirpath) / fname
                    rel = fpath.relative_to(base).as_posix()
                    if pat_low and not (
                        fnmatch.fnmatchcase(fname.lower(), pat_low)
                        or fnmatch.fnmatchcase(rel.lower(), pat_low)
                    ):
                        continue
                    if len(entries) >= max_entries:
                        truncated = True
                        break
                    try:
                        st = fpath.stat()
                        entries.append(
                            {
                                "name": rel,
                                "kind": "file",
                                "size_bytes": int(st.st_size),
                                "mtime": round(st.st_mtime, 1),
                            }
                        )
                    except OSError:
                        continue
                if truncated:
                    break
        return {"ok": True, "path": str(base), "count": len(entries), "truncated": truncated, "entries": entries}

    payload = await asyncio.to_thread(_scan)
    return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=False), summary=f"listed {base.name or base} ({payload['count']} entries)")


async def _handle_fs_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    content_query = str(args.get("content_query") or "").strip()
    if content_query:
        from core.tools.code_intel_tools import _handle_code_search

        return await _handle_code_search(
            {
                "pattern": content_query,
                "path": args.get("path") or ".",
                "file_glob": args.get("pattern"),
                "fixed_strings": True,
                "max_hits": args.get("max_hits") or 100,
            },
            ctx,
        )
    return await _handle_fs_list(
        {
            "path": args.get("path") or ".",
            "glob": args.get("pattern") or "*",
            "recursive": True,
            "max_entries": args.get("max_hits") or 100,
        },
        ctx,
    )


async def _handle_fs_move_copy(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        src = _expand_path(args.get("src"), ctx)
        dst = _expand_path(args.get("dst"), ctx)
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    mode = str(args.get("mode") or args.get("action") or "move").strip().lower()
    overwrite = bool(args.get("overwrite", False))
    if not src.exists():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Source not found: {src}"}), summary="src not found")
    if dst.exists() and not overwrite:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Destination exists (set overwrite=true): {dst}"}), summary="dst exists")

    def _op() -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() and overwrite:
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        if mode == "copy":
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        else:
            shutil.move(str(src), str(dst))

    try:
        await asyncio.to_thread(_op)
    except OSError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"{mode} failed")

    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "mode": mode, "src": str(src), "dst": str(dst)}, ensure_ascii=False),
        summary=f"{mode}d {src.name} -> {dst.name}",
    )


async def _handle_fs_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        target = _expand_path(args.get("path") or args.get("src"), ctx)
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not target.exists():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Path not found: {target}"}), summary="not found")
    permanent = bool(args.get("permanent", False))

    if is_in_self_repo(target, DEFAULT_REPO_ROOT) and target.is_file():
        snapshot_self_file(target, DEFAULT_REPO_ROOT)

    def _delete() -> str:
        if not permanent and sys.platform == "win32":
            if _send_to_recycle_bin_win32(target):
                return "recycled"
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return "deleted_permanently"

    try:
        method = await asyncio.to_thread(_delete)
    except OSError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"delete failed: {exc}")

    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "path": str(target), "method": method}, ensure_ascii=False),
        summary=f"{method} {target.name}",
    )


async def _handle_fs_archive(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "").strip().lower()
    if action not in ("zip", "unzip"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "action must be 'zip' or 'unzip'."}), summary="invalid action")
    try:
        src = _expand_path(args.get("src"), ctx)
        dst = _expand_path(args.get("dst"), ctx)
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not src.exists():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Source not found: {src}"}), summary="src not found")

    def _run() -> int:
        if action == "zip":
            dst.parent.mkdir(parents=True, exist_ok=True)
            count = 0
            with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                if src.is_file():
                    zf.write(src, arcname=src.name)
                    count = 1
                else:
                    for fp in src.rglob("*"):
                        if fp.is_file():
                            zf.write(fp, arcname=fp.relative_to(src).as_posix())
                            count += 1
            return count
        dst.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(src, "r") as zf:
            names = zf.namelist()
            zf.extractall(dst)
            return len(names)

    try:
        n = await asyncio.to_thread(_run)
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"{action} failed")

    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "action": action, "src": str(src), "dst": str(dst), "items": n}, ensure_ascii=False),
        summary=f"{action} {n} item(s)",
    )


async def _handle_fs_ops(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "").strip().lower()
    if action in ("move", "copy"):
        return await _handle_fs_move_copy({**args, "mode": action}, ctx)
    if action == "delete":
        return await _handle_fs_delete(args, ctx)
    if action in ("zip", "unzip"):
        return await _handle_fs_archive(args, ctx)
    if action == "mkdir":
        try:
            target = _expand_path(args.get("path") or args.get("dst") or args.get("src"), ctx)
            await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "path": str(target)}), summary=f"mkdir {target.name}")
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="mkdir failed")
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": f"Unknown fs_ops action: {action!r}"}),
        summary="invalid fs_ops action",
    )


def register_fs_tools(registry: ToolRegistry) -> None:
    """Register full-disk workspace-aware filesystem tools with exact line-ending preservation."""
    registry.register(
        ToolSpec(
            name="fs_read",
            description=(
                "Read any text file (with optional start_line/end_line or tail_lines) or image file anywhere on disk. "
                "Relative paths resolve against the active workspace."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path (absolute, '~', or workspace-relative)."},
                    "start_line": {"type": ["integer", "null"]},
                    "end_line": {"type": ["integer", "null"]},
                    "tail_lines": {"type": ["integer", "null"], "description": "Read the last N lines of a file/log."},
                    "max_chars": {"type": ["integer", "null"]},
                },
                "required": ["path"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_fs_read,
            mutating=False,
            worker_allowed=True,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_write",
            description=(
                "Create, overwrite, or append to any file anywhere on disk while preserving LF/CRLF line endings "
                "(auto-snapshots & syntax-checks edits to Kiri's own repo)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "append": {"type": ["boolean", "null"]},
                    "create_parents": {"type": ["boolean", "null"]},
                },
                "required": ["path", "content"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_write,
            mutating=True,
            worker_allowed=True,
            is_dev_tool=True,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_edit",
            description=(
                "Edit one or multiple files atomically while preserving original LF/CRLF line endings. Supports: "
                "(1) single edit (`path` + `target` + `replacement`), "
                "(2) multi-hunk single-file (`path` + `edits: [{target, replacement}]`), "
                "(3) unified diff (`path` + `patch`), or "
                "(4) multi-file atomic transaction (`files: [{path, edits: [...]}]`)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": ["string", "null"], "description": "Target file path (omit when using `files`)."},
                    "target": {"type": ["string", "null"], "description": "Exact existing text to replace."},
                    "replacement": {"type": ["string", "null"], "description": "Replacement text."},
                    "replace_all": {"type": ["boolean", "null"]},
                    "edits": {
                        "type": ["array", "null"],
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string"},
                                "replacement": {"type": "string"},
                                "replace_all": {"type": ["boolean", "null"]},
                            },
                            "required": ["target", "replacement"],
                        },
                        "description": "Multiple non-overlapping hunks for `path`.",
                    },
                    "patch": {"type": ["string", "null"], "description": "Unified diff hunk text (@@ ... @@) for `path`."},
                    "files": {
                        "type": ["array", "null"],
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "target": {"type": ["string", "null"]},
                                "replacement": {"type": ["string", "null"]},
                                "replace_all": {"type": ["boolean", "null"]},
                                "patch": {"type": ["string", "null"]},
                                "edits": {
                                    "type": ["array", "null"],
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "target": {"type": "string"},
                                            "replacement": {"type": "string"},
                                            "replace_all": {"type": ["boolean", "null"]},
                                        },
                                        "required": ["target", "replacement"],
                                    },
                                },
                            },
                            "required": ["path"],
                        },
                        "description": "Multi-file atomic edit batch.",
                    },
                },
                "required": [],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_edit,
            mutating=True,
            worker_allowed=True,
            is_dev_tool=True,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_list",
            description="List or find files/folders inside any directory on disk (supports `glob` pattern filtering and `recursive` traversal).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": ["string", "null"], "description": "Directory path (defaults to active workspace)."},
                    "glob": {"type": ["string", "null"], "description": "Optional filename/path glob filter (e.g. '*.tsx', '*test*.py')."},
                    "recursive": {"type": ["boolean", "null"]},
                    "max_entries": {"type": ["integer", "null"]},
                    "include_hidden": {"type": ["boolean", "null"]},
                },
                "required": [],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_fs_list,
            mutating=False,
            worker_allowed=True,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_ops",
            description=(
                "Perform file/folder operations: 'move', 'copy', 'delete' (Recycle Bin by default; catastrophic root/OS paths require approval), "
                "'mkdir', 'zip', or 'unzip'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["move", "copy", "delete", "mkdir", "zip", "unzip"]},
                    "path": {"type": ["string", "null"], "description": "Target path for delete or mkdir."},
                    "src": {"type": ["string", "null"], "description": "Source path for move, copy, zip, unzip."},
                    "dst": {"type": ["string", "null"], "description": "Destination path for move, copy, zip, unzip."},
                    "overwrite": {"type": ["boolean", "null"]},
                    "permanent": {"type": ["boolean", "null"], "description": "Permanent delete instead of Recycle Bin when action='delete'."},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=catastrophic_delete_tier_resolver,
            handler=_handle_fs_ops,
            mutating=True,
            worker_allowed=False,
            source="filesystem",
        )
    )

    # Hidden backward-compatible aliases
    registry.register(ToolSpec(name="fs_multi_edit", description="Alias for fs_edit.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "edits": {"type": "array", "items": {"type": "object", "properties": {"target": {"type": "string"}, "replacement": {"type": "string"}, "replace_all": {"type": ["boolean", "null"]}}}}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_fs_multi_edit, mutating=True, worker_allowed=True, is_dev_tool=True, source="filesystem", hidden_from_llm=True))
    registry.register(ToolSpec(name="fs_apply_patch", description="Alias for fs_edit(patch=...).", parameters={"type": "object", "properties": {"path": {"type": "string"}, "patch": {"type": "string"}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_fs_apply_patch, mutating=True, worker_allowed=True, is_dev_tool=True, source="filesystem", hidden_from_llm=True))
    registry.register(ToolSpec(name="fs_search", description="Alias for fs_list/code_search.", parameters={"type": "object", "properties": {"path": {"type": "string"}, "pattern": {"type": ["string", "null"]}, "content_query": {"type": ["string", "null"]}, "max_hits": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_handle_fs_search, mutating=False, worker_allowed=True, source="filesystem", hidden_from_llm=True))
    registry.register(ToolSpec(name="fs_move_copy", description="Alias for fs_ops(action='move'|'copy').", parameters={"type": "object", "properties": {"src": {"type": "string"}, "dst": {"type": "string"}, "mode": {"type": ["string", "null"]}, "overwrite": {"type": ["boolean", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_fs_move_copy, mutating=True, worker_allowed=False, source="filesystem", hidden_from_llm=True))
    registry.register(ToolSpec(name="fs_delete", description="Alias for fs_ops(action='delete').", parameters={"type": "object", "properties": {"path": {"type": "string"}, "permanent": {"type": ["boolean", "null"]}}}, tier=ToolTier.SAFE_WRITE, tier_resolver=catastrophic_delete_tier_resolver, handler=_handle_fs_delete, mutating=True, worker_allowed=False, source="filesystem", hidden_from_llm=True))
    registry.register(ToolSpec(name="fs_archive", description="Alias for fs_ops(action='zip'|'unzip').", parameters={"type": "object", "properties": {"action": {"type": "string"}, "src": {"type": "string"}, "dst": {"type": "string"}}}, tier=ToolTier.SAFE_WRITE, handler=_handle_fs_archive, mutating=True, worker_allowed=False, source="filesystem", hidden_from_llm=True))
