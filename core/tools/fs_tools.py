from __future__ import annotations

import asyncio
import ctypes
import fnmatch
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path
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


def _expand_path(raw: Any) -> Path:
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        raise ValueError("Path must be a non-empty string without NUL bytes.")
    return Path(os.path.expandvars(os.path.expanduser(text))).resolve(strict=False)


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


async def _handle_fs_read(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        target = _expand_path(args.get("path"))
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
    raw_max = args.get("max_chars")
    try:
        start_line = max(1, int(raw_start)) if raw_start is not None else 1
    except (TypeError, ValueError):
        start_line = 1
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


async def _handle_fs_write(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        target = _expand_path(args.get("path"))
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    content = str(args.get("content") if args.get("content") is not None else "")
    append = bool(args.get("append", False))
    create_parents = bool(args.get("create_parents", True))

    in_self = is_in_self_repo(target, DEFAULT_REPO_ROOT)
    existed_before = target.is_file()
    backup_path = snapshot_self_file(target, DEFAULT_REPO_ROOT) if in_self else None

    def _write() -> None:
        if create_parents:
            target.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with open(target, mode, encoding="utf-8") as fh:
            fh.write(content)

    try:
        await asyncio.to_thread(_write)
    except OSError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"write failed: {exc}")

    if in_self and target.suffix.lower() == ".py":
        syn_ok, syn_err = verify_python_syntax(target)
        if not syn_ok:
            restore_self_file_from_backup(target, backup_path, existed_before=existed_before)
            return ToolResult(
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": f"Self-repo Python syntax check failed; restored previous file. {syn_err}",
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
                "bytes_written": len(content.encode("utf-8")),
                "append": append,
                "self_repo_snapshot": str(backup_path) if backup_path else None,
            },
            ensure_ascii=False,
        ),
        summary=f"{'appended' if append else 'wrote'} {target.name}",
    )


async def _handle_fs_edit(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        target = _expand_path(args.get("path"))
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not target.is_file():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"File not found: {target}"}), summary="not found")

    old_str = str(args.get("target") or "")
    new_str = str(args.get("replacement") if args.get("replacement") is not None else "")
    replace_all = bool(args.get("replace_all", False))
    if not old_str:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "target string must not be empty."}), summary="empty target")

    text = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
    count = text.count(old_str)
    if count == 0:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Target text not found in file."}), summary="target not found")
    if count > 1 and not replace_all:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Target text matched {count} times; provide more context or set replace_all=true."}),
            summary=f"ambiguous target ({count} matches)",
        )

    in_self = is_in_self_repo(target, DEFAULT_REPO_ROOT)
    backup_path = snapshot_self_file(target, DEFAULT_REPO_ROOT) if in_self else None
    updated = text.replace(old_str, new_str) if replace_all else text.replace(old_str, new_str, 1)
    await asyncio.to_thread(target.write_text, updated, encoding="utf-8")

    if in_self and target.suffix.lower() == ".py":
        syn_ok, syn_err = verify_python_syntax(target)
        if not syn_ok:
            restore_self_file_from_backup(target, backup_path, existed_before=True)
            return ToolResult(
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": f"Self-repo Python syntax check failed; restored original file. {syn_err}",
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
                "replacements": count if replace_all else 1,
                "self_repo_snapshot": str(backup_path) if backup_path else None,
            },
            ensure_ascii=False,
        ),
        summary=f"edited {target.name} ({count if replace_all else 1} replacement(s))",
    )


async def _handle_fs_multi_edit(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        target = _expand_path(args.get("path"))
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not target.is_file():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"File not found: {target}"}), summary="not found")

    raw_edits = args.get("edits")
    if not isinstance(raw_edits, list) or not raw_edits:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "edits must be a non-empty list of {target, replacement}."}), summary="empty edits")

    text = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
    spans: list[tuple[int, int, str, int]] = []
    errors: list[str] = []

    for idx, item in enumerate(raw_edits):
        if not isinstance(item, dict):
            errors.append(f"edits[{idx}]: must be an object.")
            continue
        old_str = str(item.get("target") or "")
        new_str = str(item.get("replacement") if item.get("replacement") is not None else "")
        replace_all = bool(item.get("replace_all", False))
        if not old_str:
            errors.append(f"edits[{idx}]: target must not be empty.")
            continue
        cnt = text.count(old_str)
        if cnt == 0:
            first_line = old_str.splitlines()[0].strip() if old_str.splitlines() else ""
            hint = ""
            if first_line:
                for ln_no, ln_txt in enumerate(text.splitlines(), start=1):
                    if first_line in ln_txt:
                        hint = f" (nearest partial match at line {ln_no})"
                        break
            errors.append(f"edits[{idx}]: target not found{hint}.")
            continue
        if cnt > 1 and not replace_all:
            errors.append(f"edits[{idx}]: target matched {cnt} times; provide more context or set replace_all=true.")
            continue
        start = 0
        while True:
            pos = text.find(old_str, start)
            if pos < 0:
                break
            spans.append((pos, pos + len(old_str), new_str, idx))
            start = pos + len(old_str)
            if not replace_all:
                break

    if errors:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Atomic multi-edit validation failed.", "errors": errors}, ensure_ascii=False),
            summary=f"multi-edit failed ({len(errors)} error(s))",
        )

    spans.sort(key=lambda s: (s[0], s[1]))
    for i in range(1, len(spans)):
        prev_s, prev_e, _prev_r, prev_idx = spans[i - 1]
        cur_s, _cur_e, _cur_r, cur_idx = spans[i]
        if cur_s < prev_e:
            return ToolResult(
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": f"Overlapping edits detected between edits[{prev_idx}] and edits[{cur_idx}].",
                    },
                    ensure_ascii=False,
                ),
                summary="overlapping multi-edit spans",
            )

    parts: list[str] = []
    cursor = 0
    for s_pos, e_pos, rep_text, _idx in spans:
        parts.append(text[cursor:s_pos])
        parts.append(rep_text)
        cursor = e_pos
    parts.append(text[cursor:])
    updated = "".join(parts)

    in_self = is_in_self_repo(target, DEFAULT_REPO_ROOT)
    backup_path = snapshot_self_file(target, DEFAULT_REPO_ROOT) if in_self else None
    await asyncio.to_thread(target.write_text, updated, encoding="utf-8")

    if in_self and target.suffix.lower() == ".py":
        syn_ok, syn_err = verify_python_syntax(target)
        if not syn_ok:
            restore_self_file_from_backup(target, backup_path, existed_before=True)
            return ToolResult(
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": f"Self-repo Python syntax check failed; restored original file. {syn_err}",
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
                "applied_edits": len(spans),
                "self_repo_snapshot": str(backup_path) if backup_path else None,
            },
            ensure_ascii=False,
        ),
        summary=f"multi-edited {target.name} ({len(spans)} hunk(s))",
    )


async def _handle_fs_apply_patch(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    import re as _re

    try:
        target = _expand_path(args.get("path"))
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not target.is_file():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"File not found: {target}"}), summary="not found")
    patch_text = str(args.get("patch") or "")
    if not patch_text.strip():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "patch must not be empty."}), summary="empty patch")

    hunk_hdr_re = _re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    raw_lines = patch_text.replace("\r\n", "\n").splitlines()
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
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "No valid unified diff hunks (@@ ... @@) found."}), summary="invalid patch")

    orig_text = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
    trailing_nl = orig_text.endswith("\n")
    file_lines = orig_text.replace("\r\n", "\n").splitlines()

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
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Patch hunk #{h_idx + 1} (line {old_start}) failed to match file context."}, ensure_ascii=False),
                summary=f"patch hunk #{h_idx + 1} mismatch",
            )
        file_lines[matched_at : matched_at + len(expected_old)] = replacement_new
        offset += len(replacement_new) - len(expected_old)

    updated = "\n".join(file_lines) + ("\n" if trailing_nl else "")
    in_self = is_in_self_repo(target, DEFAULT_REPO_ROOT)
    backup_path = snapshot_self_file(target, DEFAULT_REPO_ROOT) if in_self else None
    await asyncio.to_thread(target.write_text, updated, encoding="utf-8")

    if in_self and target.suffix.lower() == ".py":
        syn_ok, syn_err = verify_python_syntax(target)
        if not syn_ok:
            restore_self_file_from_backup(target, backup_path, existed_before=True)
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Self-repo Python syntax check failed; restored original file. {syn_err}", "restored": True}, ensure_ascii=False),
                summary=f"syntax check failed on {target.name} (restored)",
            )

    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "path": str(target), "hunks_applied": len(hunks)}, ensure_ascii=False),
        summary=f"patched {target.name} ({len(hunks)} hunk(s))",
    )


async def _handle_fs_list(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        base = _expand_path(args.get("path") or ".")
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not base.exists() or not base.is_dir():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Directory not found: {base}"}), summary="not a dir")
    recursive = bool(args.get("recursive", False))
    include_hidden = bool(args.get("include_hidden", True))
    try:
        max_entries = max(1, min(1000, int(args.get("max_entries") or 300)))
    except (TypeError, ValueError):
        max_entries = 300

    def _scan() -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        truncated = False
        if not recursive:
            with os.scandir(base) as it:
                for e in sorted(it, key=lambda x: x.name.lower()):
                    if not include_hidden and e.name.startswith("."):
                        continue
                    if len(entries) >= max_entries:
                        truncated = True
                        break
                    try:
                        st = e.stat(follow_symlinks=False)
                        entries.append(
                            {
                                "name": e.name,
                                "kind": "dir" if e.is_dir(follow_symlinks=False) else "file",
                                "size_bytes": None if e.is_dir(follow_symlinks=False) else int(st.st_size),
                                "mtime": round(st.st_mtime, 1),
                            }
                        )
                    except OSError:
                        continue
        else:
            for dirpath, dirnames, filenames in os.walk(base):
                if not include_hidden:
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fname in sorted(filenames):
                    if not include_hidden and fname.startswith("."):
                        continue
                    if len(entries) >= max_entries:
                        truncated = True
                        break
                    fpath = Path(dirpath) / fname
                    try:
                        st = fpath.stat()
                        entries.append(
                            {
                                "name": fpath.relative_to(base).as_posix(),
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


async def _handle_fs_search(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        base = _expand_path(args.get("path") or ".")
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    if not base.is_dir():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Directory not found: {base}"}), summary="not a dir")
    pattern = str(args.get("pattern") or "").strip() or None
    content_query = str(args.get("content_query") or "").strip() or None
    if not pattern and not content_query:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Specify pattern and/or content_query."}), summary="missing query")
    try:
        max_hits = max(1, min(300, int(args.get("max_hits") or 100)))
    except (TypeError, ValueError):
        max_hits = 100

    def _search() -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        pat_low = pattern.lower() if pattern else None
        q_low = content_query.lower() if content_query else None
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in sorted(dirnames) if d not in ("node_modules", "__pycache__", ".git", ".venv")]
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                rel = fpath.relative_to(base).as_posix()
                if pat_low and not (fnmatch.fnmatchcase(fname.lower(), pat_low) or fnmatch.fnmatchcase(rel.lower(), pat_low)):
                    continue
                if q_low is None:
                    hits.append({"path": str(fpath), "rel_path": rel})
                    if len(hits) >= max_hits:
                        return hits
                else:
                    try:
                        raw = fpath.read_bytes()
                    except OSError:
                        continue
                    if len(raw) > 4_000_000 or b"\x00" in raw[:4096]:
                        continue
                    for idx, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
                        if q_low in line.lower():
                            hits.append({"path": str(fpath), "rel_path": rel, "line": idx, "text": line[:240]})
                            if len(hits) >= max_hits:
                                return hits
        return hits

    hits = await asyncio.to_thread(_search)
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "path": str(base), "count": len(hits), "hits": hits}, ensure_ascii=False),
        summary=f"found {len(hits)} match(es) in {base.name or base}",
    )


async def _handle_fs_move_copy(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        src = _expand_path(args.get("src"))
        dst = _expand_path(args.get("dst"))
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid path")
    mode = str(args.get("mode") or "move").strip().lower()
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


async def _handle_fs_delete(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        target = _expand_path(args.get("path"))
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


async def _handle_fs_archive(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    action = str(args.get("action") or "").strip().lower()
    if action not in ("zip", "unzip"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "action must be 'zip' or 'unzip'."}), summary="invalid action")
    try:
        src = _expand_path(args.get("src"))
        dst = _expand_path(args.get("dst"))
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


def register_fs_tools(registry: ToolRegistry) -> None:
    """Register unrestricted full-disk filesystem CRUD tools."""
    registry.register(
        ToolSpec(
            name="fs_read",
            description="Read any text file (with optional line range) or image file anywhere on any drive.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute, relative, or '~'-prefixed file path."},
                    "start_line": {"type": ["integer", "null"]},
                    "end_line": {"type": ["integer", "null"]},
                    "max_chars": {"type": ["integer", "null"]},
                },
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
            description="Create, overwrite, or append to any file anywhere on disk (auto-snapshots & syntax-checks edits to Kiri's own repo).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "append": {"type": ["boolean", "null"]},
                    "create_parents": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_write,
            mutating=True,
            worker_allowed=False,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_edit",
            description="Apply an exact text replacement patch to any file anywhere on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "target": {"type": "string", "description": "Exact existing text to replace."},
                    "replacement": {"type": "string", "description": "Replacement text."},
                    "replace_all": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_edit,
            mutating=True,
            worker_allowed=False,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_list",
            description="List files and folders inside any directory on disk (supports recursive listing and hidden files).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "recursive": {"type": ["boolean", "null"]},
                    "max_entries": {"type": ["integer", "null"]},
                    "include_hidden": {"type": ["boolean", "null"]},
                },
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
            name="fs_search",
            description="Search filenames by glob pattern and/or file contents across any directory on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "pattern": {"type": ["string", "null"]},
                    "content_query": {"type": ["string", "null"]},
                    "max_hits": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_fs_search,
            mutating=False,
            worker_allowed=True,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_move_copy",
            description="Move, rename, or copy any file or folder anywhere on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "src": {"type": "string"},
                    "dst": {"type": "string"},
                    "mode": {"type": ["string", "null"], "enum": ["move", "copy", None]},
                    "overwrite": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_move_copy,
            mutating=True,
            worker_allowed=False,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_delete",
            description="Delete a file or folder (sends to Recycle Bin by default; permanent=true deletes permanently; catastrophic root/OS dirs require approval).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "permanent": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=catastrophic_delete_tier_resolver,
            handler=_handle_fs_delete,
            mutating=True,
            worker_allowed=False,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_multi_edit",
            description=(
                "Apply multiple non-overlapping exact target->replacement edits to a single file atomically in one call "
                "(all-or-nothing with line hints and Python syntax rollback guard for self-repo files)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to edit."},
                    "edits": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string"},
                                "replacement": {"type": "string"},
                                "replace_all": {"type": ["boolean", "null"]},
                            },
                        },
                        "description": "List of non-overlapping {target, replacement} edits.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_multi_edit,
            mutating=True,
            worker_allowed=False,
            is_dev_tool=True,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_apply_patch",
            description="Apply a unified diff patch (@@ -l,s +l,s @@ hunks) atomically to a file with fuzzy context matching and syntax rollback.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Target file path."},
                    "patch": {"type": "string", "description": "Unified diff hunk text."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_apply_patch,
            mutating=True,
            worker_allowed=False,
            is_dev_tool=True,
            source="filesystem",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_archive",
            description="Create a .zip archive from a file/folder or extract a .zip archive anywhere on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["zip", "unzip"]},
                    "src": {"type": "string"},
                    "dst": {"type": "string"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_archive,
            mutating=True,
            worker_allowed=False,
            source="filesystem",
        )
    )
