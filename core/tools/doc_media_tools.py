from __future__ import annotations

import asyncio
import csv
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

_MANIFEST_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "organize_manifests"

_EXT_CATEGORIES: dict[str, str] = {
    ".png": "Images",
    ".jpg": "Images",
    ".jpeg": "Images",
    ".webp": "Images",
    ".gif": "Images",
    ".svg": "Images",
    ".pdf": "Documents",
    ".docx": "Documents",
    ".doc": "Documents",
    ".txt": "Documents",
    ".md": "Documents",
    ".xlsx": "Spreadsheets",
    ".csv": "Spreadsheets",
    ".zip": "Archives",
    ".7z": "Archives",
    ".rar": "Archives",
    ".tar": "Archives",
    ".gz": "Archives",
    ".mp4": "Media",
    ".mkv": "Media",
    ".mp3": "Media",
    ".wav": "Media",
    ".exe": "Installers",
    ".msi": "Installers",
    ".py": "Code",
    ".js": "Code",
    ".ts": "Code",
    ".json": "Code",
}


def _resolve_path(raw: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(raw or "").strip()))).resolve(strict=False)


def _doc_read_sync(path: Path, max_chars: int = 24_000) -> dict[str, Any]:
    if not path.is_file():
        return {"ok": False, "error": f"File not found: {path}"}
    ext = path.suffix.lower()
    if ext == ".pdf":
        try:
            import fitz  # pymupdf

            doc = fitz.open(str(path))
            try:
                pages = [page.get_text("text") for page in doc]
                text = "\n\n--- Page Break ---\n\n".join(pages)
                page_count = len(doc)
            finally:
                doc.close()
        except Exception as exc:
            return {"ok": False, "error": f"Failed to read PDF {path}: {exc}"}
        return {"ok": True, "kind": "pdf", "pages": page_count, "text": text[:max_chars]}
    if ext == ".docx":
        import docx

        d = docx.Document(str(path))
        paras = [p.text for p in d.paragraphs if p.text.strip()]
        return {"ok": True, "kind": "docx", "paragraphs": len(paras), "text": "\n".join(paras)[:max_chars]}
    if ext == ".xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        sheets: dict[str, list[list[Any]]] = {}
        for name in wb.sheetnames[:8]:
            ws = wb[name]
            rows: list[list[Any]] = []
            for row in ws.iter_rows(values_only=True):
                rows.append(["" if v is None else str(v) for v in row])
                if len(rows) >= 100:
                    break
            sheets[name] = rows
        wb.close()
        return {"ok": True, "kind": "xlsx", "sheets": sheets}
    if ext == ".csv":
        with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.reader(f)
            rows = []
            for r in reader:
                rows.append(r)
                if len(rows) >= 200:
                    break
        return {"ok": True, "kind": "csv", "rows": rows}
    text = path.read_text(encoding="utf-8", errors="replace")
    return {"ok": True, "kind": ext.lstrip(".") or "text", "text": text[:max_chars]}


def _doc_create_sync(path: Path, kind: str, content: str, rows: list[list[Any]] | None) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    eff_kind = (kind or path.suffix.lstrip(".")).strip().lower()
    if eff_kind == "pdf":
        try:
            import fitz

            doc = fitz.open()
            try:
                page = doc.new_page()
                page.insert_text((50, 60), content, fontsize=11)
                doc.save(str(path))
            finally:
                doc.close()
        except Exception as exc:
            return {"ok": False, "error": f"Failed to create PDF {path}: {exc}"}
        return {"ok": True, "kind": "pdf", "path": str(path)}
    if eff_kind == "docx":
        import docx

        d = docx.Document()
        for para in content.splitlines():
            d.add_paragraph(para)
        d.save(str(path))
        return {"ok": True, "kind": "docx", "path": str(path)}
    if eff_kind == "xlsx":
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        if rows:
            for r in rows:
                ws.append(list(r))
        else:
            for line in content.splitlines():
                ws.append([cell.strip() for cell in line.split(",")])
        wb.save(str(path))
        return {"ok": True, "kind": "xlsx", "path": str(path)}
    path.write_text(content, encoding="utf-8")
    return {"ok": True, "kind": eff_kind or "md", "path": str(path)}


def _media_image_op_sync(
    src: Path,
    op: str,
    dest: Path | None,
    width: int | None,
    height: int | None,
    quality: int,
    rotate_deg: int,
) -> dict[str, Any]:
    from PIL import Image

    if not src.is_file():
        return {"ok": False, "error": f"Image not found: {src}"}
    with Image.open(src) as img:
        info = {"width": img.width, "height": img.height, "format": img.format, "mode": img.mode}
        if op == "info":
            return {"ok": True, "info": info, "path": str(src)}
        out_img = img.copy()
        if op == "resize" and (width or height):
            tw = int(width or round(img.width * (int(height or img.height) / max(1, img.height))))
            th = int(height or round(img.height * (int(width or img.width) / max(1, img.width))))
            out_img = out_img.resize((max(1, tw), max(1, th)))
        elif op == "rotate":
            out_img = out_img.rotate(rotate_deg, expand=True)
        out_path = dest or src.with_name(f"{src.stem}_{op}{src.suffix}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        save_kw: dict[str, Any] = {}
        if out_path.suffix.lower() in (".jpg", ".jpeg", ".webp"):
            if out_img.mode in ("RGBA", "P"):
                out_img = out_img.convert("RGB")
            save_kw["quality"] = max(20, min(95, int(quality)))
        out_img.save(out_path, **save_kw)
        return {
            "ok": True,
            "op": op,
            "output_path": str(out_path),
            "width": out_img.width,
            "height": out_img.height,
        }


_WINRT_OCR_PS = r"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine,Windows.Media.Ocr,ContentType=WindowsRuntime]
function Await($WinRtTask, $ResultType) {
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('__PATH__')) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$ocrRes = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
Write-Output $ocrRes.Text
"""


async def _handle_doc_read(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    p = _resolve_path(str(args.get("path") or ""))
    res = await asyncio.to_thread(_doc_read_sync, p)
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"doc_read {p.name}")


async def _handle_doc_create(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    p = _resolve_path(str(args.get("path") or ""))
    kind = str(args.get("kind") or "").strip()
    content = str(args.get("content") or "")
    rows = args.get("rows") if isinstance(args.get("rows"), list) else None
    res = await asyncio.to_thread(_doc_create_sync, p, kind, content, rows)
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"doc_create {p.name}")


async def _handle_media_image_op(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    src = _resolve_path(str(args.get("path") or ""))
    op = str(args.get("op") or "info").strip().lower()
    dest = _resolve_path(str(args["output_path"])) if args.get("output_path") else None
    w = int(args["width"]) if isinstance(args.get("width"), int) else None
    h = int(args["height"]) if isinstance(args.get("height"), int) else None
    q = int(args.get("quality") or 85)
    rot = int(args.get("rotate_deg") or 90)
    res = await asyncio.to_thread(_media_image_op_sync, src, op, dest, w, h, q, rot)
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"media_image_op {op} {src.name}")


async def _handle_ocr_extract(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "WinRT OCR is Windows-only."}), summary="unsupported OS")
    p = _resolve_path(str(args.get("image_path") or ""))
    if not p.is_file():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Image not found: {p}"}), summary="missing image")
    script = _WINRT_OCR_PS.replace("__PATH__", str(p).replace("'", "''"))
    proc = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        script,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    except TimeoutError:
        proc.kill()
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "OCR timed out"}), summary="ocr timeout")
    text = (out_b or b"").decode("utf-8", errors="replace").strip()
    err = (err_b or b"").decode("utf-8", errors="replace").strip()
    ok = proc.returncode == 0
    return ToolResult(
        ok=ok,
        output=json.dumps({"ok": ok, "path": str(p), "text": text, "stderr": err[:400]}, ensure_ascii=False),
        summary=f"ocr {p.name} ({len(text)} chars)",
    )


def _fs_organize_sync(directory: Path, mode: str, manifest_id: str | None) -> dict[str, Any]:
    _MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    if mode == "undo":
        mid = str(manifest_id or "").strip()
        mpath = _MANIFEST_DIR / f"{mid}.json"
        if not mpath.is_file():
            return {"ok": False, "error": f"Undo manifest not found: {mid}"}
        data = json.loads(mpath.read_text(encoding="utf-8"))
        restored = 0
        for item in reversed(data.get("moves", [])):
            src = Path(item["dst"])
            dst = Path(item["src"])
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                restored += 1
        return {"ok": True, "mode": "undo", "manifest_id": mid, "restored": restored}

    if not directory.is_dir():
        return {"ok": False, "error": f"Directory not found: {directory}"}

    planned: list[dict[str, str]] = []
    for entry in sorted(directory.iterdir()):
        if not entry.is_file():
            continue
        cat = _EXT_CATEGORIES.get(entry.suffix.lower(), "Other")
        dst = directory / cat / entry.name
        planned.append({"src": str(entry), "dst": str(dst), "category": cat})

    if mode == "preview":
        return {"ok": True, "mode": "preview", "count": len(planned), "moves": planned[:150]}

    mid = f"org_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    applied: list[dict[str, str]] = []
    for m in planned:
        src_p = Path(m["src"])
        dst_p = Path(m["dst"])
        if not src_p.is_file():
            continue
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_p), str(dst_p))
        applied.append(m)
    (_MANIFEST_DIR / f"{mid}.json").write_text(json.dumps({"id": mid, "moves": applied}, indent=2), encoding="utf-8")
    return {"ok": True, "mode": "apply", "manifest_id": mid, "moved": len(applied)}


async def _handle_fs_organize(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    directory = _resolve_path(str(args.get("directory") or "."))
    mode = str(args.get("mode") or "preview").strip().lower()
    if mode not in ("preview", "apply", "undo"):
        mode = "preview"
    mid = str(args.get("manifest_id") or "").strip() or None
    res = await asyncio.to_thread(_fs_organize_sync, directory, mode, mid)
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"fs_organize {mode}")


def register_doc_media_tools(registry: ToolRegistry) -> None:
    """Register Pack 4 Documents, Media, OCR & Smart Organizer tools."""
    registry.register(
        ToolSpec(
            name="doc_read",
            description="Read text or structured tables from PDF, DOCX, XLSX, CSV, or Markdown files anywhere on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to read."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_doc_read,
            mutating=False,
            worker_allowed=True,
            source="docs_media",
        )
    )
    registry.register(
        ToolSpec(
            name="doc_create",
            description="Create a PDF, DOCX, XLSX, or Markdown document on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Output file path."},
                    "kind": {"type": ["string", "null"], "enum": ["pdf", "docx", "xlsx", "md", None]},
                    "content": {"type": "string", "description": "Text or markdown content."},
                    "rows": {"type": ["array", "null"], "items": {"type": "array", "items": {"type": "string"}}, "description": "Optional table rows for XLSX."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_doc_create,
            mutating=True,
            worker_allowed=False,
            source="docs_media",
        )
    )
    registry.register(
        ToolSpec(
            name="media_image_op",
            description="Inspect, resize, rotate, convert, or compress images using Pillow.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "op": {"type": "string", "enum": ["info", "resize", "rotate", "convert", "compress"]},
                    "output_path": {"type": ["string", "null"]},
                    "width": {"type": ["integer", "null"]},
                    "height": {"type": ["integer", "null"]},
                    "quality": {"type": ["integer", "null"]},
                    "rotate_deg": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_media_image_op,
            mutating=True,
            worker_allowed=False,
            source="docs_media",
        )
    )
    registry.register(
        ToolSpec(
            name="ocr_extract",
            description="Extract text from an image file using built-in Windows WinRT OCR.",
            parameters={
                "type": "object",
                "properties": {
                    "image_path": {"type": "string", "description": "Absolute path to PNG/JPG image."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_ocr_extract,
            mutating=False,
            worker_allowed=False,
            source="docs_media",
        )
    )
    registry.register(
        ToolSpec(
            name="fs_organize",
            description="Organize loose files in a folder by type with preview, apply (saves undo manifest), and undo modes.",
            parameters={
                "type": "object",
                "properties": {
                    "directory": {"type": "string", "description": "Target directory path."},
                    "mode": {"type": "string", "enum": ["preview", "apply", "undo"]},
                    "manifest_id": {"type": ["string", "null"], "description": "Manifest ID returned by apply, required for undo."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_fs_organize,
            mutating=True,
            worker_allowed=False,
            source="docs_media",
        )
    )
