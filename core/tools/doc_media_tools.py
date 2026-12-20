from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier


def _resolve_path(raw: str, ctx: ToolContext | None = None) -> Path:
    s = os.path.expandvars(os.path.expanduser(str(raw or "").strip()))
    p = Path(s)
    if not p.is_absolute() and ctx is not None and ctx.active_workspace_path:
        p = Path(ctx.active_workspace_path) / p
    return p.resolve(strict=False)


def _parse_page_indices(
    total_pages: int,
    *,
    pages: str | None = None,
    start_page: int | None = None,
    end_page: int | None = None,
) -> list[int]:
    """Return 0-based page indices for a PDF."""
    if pages and str(pages).strip():
        out: list[int] = []
        for part in str(pages).split(","):
            tok = part.strip()
            if not tok:
                continue
            if "-" in tok:
                a_s, b_s = tok.split("-", 1)
                try:
                    a = max(1, int(a_s.strip()))
                    b = min(total_pages, int(b_s.strip()))
                    out.extend(range(a - 1, b))
                except ValueError:
                    continue
            else:
                try:
                    idx = int(tok) - 1
                    if 0 <= idx < total_pages:
                        out.append(idx)
                except ValueError:
                    continue
        if out:
            seen: set[int] = set()
            dedup: list[int] = []
            for i in out:
                if i not in seen:
                    seen.add(i)
                    dedup.append(i)
            return dedup

    if start_page is not None or end_page is not None:
        sp = max(1, int(start_page or 1))
        ep = min(total_pages, int(end_page or total_pages))
        return list(range(sp - 1, max(sp, ep)))
    return list(range(total_pages))


def _summarize_table_schema(rows: list[list[Any]]) -> dict[str, Any]:
    if not rows:
        return {"columns": [], "column_count": 0, "sample_row": []}
    header = [str(c) for c in rows[0]]
    sample = [str(c)[:60] for c in rows[1]] if len(rows) > 1 else []
    return {"columns": header[:40], "column_count": len(header), "sample_row": sample[:40]}


def _doc_read_sync(
    path: Path,
    *,
    max_chars: int = 32_000,
    pages: str | None = None,
    start_page: int | None = None,
    end_page: int | None = None,
    render_pages_as_images: bool = False,
    sheet: str | None = None,
    offset: int = 0,
    limit: int = 120,
) -> dict[str, Any]:
    """Read a document; a rendered PDF page (if requested) is returned under the private `_image_b64` key."""
    if not path.is_file():
        return {"ok": False, "error": f"File not found: {path}"}
    ext = path.suffix.lower()

    if ext == ".pdf":
        try:
            import fitz  # pymupdf

            doc = fitz.open(str(path))
            try:
                total = len(doc)
                idxs = _parse_page_indices(total, pages=pages, start_page=start_page, end_page=end_page)
                chunks: list[str] = []
                first_img_b64: str | None = None
                rendered_meta: list[dict[str, Any]] = []
                for idx in idxs:
                    page = doc[idx]
                    chunks.append(f"--- Page {idx + 1}/{total} ---\n{page.get_text('text')}")
                    if render_pages_as_images and len(rendered_meta) < 4:
                        pix = page.get_pixmap(dpi=130)
                        raw = pix.tobytes("jpeg")
                        rendered_meta.append({"page": idx + 1, "width": pix.width, "height": pix.height, "bytes": len(raw)})
                        if first_img_b64 is None:
                            first_img_b64 = base64.b64encode(raw).decode("ascii")
                text = "\n\n".join(chunks)
                payload: dict[str, Any] = {
                    "ok": True,
                    "kind": "pdf",
                    "total_pages": total,
                    "read_pages": [i + 1 for i in idxs],
                    "text": text[:max_chars],
                    "truncated": len(text) > max_chars,
                }
                if rendered_meta:
                    payload["rendered_pages"] = rendered_meta
                if first_img_b64:
                    payload["_image_b64"] = first_img_b64
                return payload
            finally:
                doc.close()
        except Exception as exc:
            return {"ok": False, "error": f"Failed to read PDF {path}: {exc}"}

    if ext == ".docx":
        try:
            import docx

            d = docx.Document(str(path))
            parts: list[str] = []
            # Walk body elements in document order so paragraphs and tables stay interleaved.
            from docx.oxml.text.paragraph import CT_P  # type: ignore[import-not-found]
            from docx.oxml.table import CT_Tbl  # type: ignore[import-not-found]
            from docx.table import Table  # type: ignore[import-not-found]
            from docx.text.paragraph import Paragraph  # type: ignore[import-not-found]

            para_count = 0
            table_count = 0
            for child in d.element.body.iterchildren():
                if isinstance(child, CT_P):
                    p = Paragraph(child, d)
                    txt = p.text.strip()
                    if txt:
                        style = (p.style.name or "") if p.style else ""
                        if style.startswith("Heading"):
                            lvl = "".join(ch for ch in style if ch.isdigit()) or "2"
                            parts.append(f"{'#' * min(6, int(lvl))} {txt}")
                        else:
                            parts.append(txt)
                        para_count += 1
                elif isinstance(child, CT_Tbl):
                    tbl = Table(child, d)
                    md_rows: list[str] = []
                    for ri, row in enumerate(tbl.rows):
                        cells = [" ".join(c.text.split()).replace("|", "\\|") for c in row.cells]
                        md_rows.append("| " + " | ".join(cells) + " |")
                        if ri == 0:
                            md_rows.append("| " + " | ".join("---" for _ in cells) + " |")
                    if md_rows:
                        parts.append("\n" + "\n".join(md_rows) + "\n")
                        table_count += 1
            text = "\n\n".join(parts)
            return {
                "ok": True,
                "kind": "docx",
                "paragraphs": para_count,
                "tables": table_count,
                "text": text[:max_chars],
                "truncated": len(text) > max_chars,
            }
        except Exception as exc:
            return {"ok": False, "error": f"Failed to read DOCX {path}: {exc}"}

    if ext == ".xlsx":
        try:
            import openpyxl

            wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
            try:
                all_names = list(wb.sheetnames)
                target_names = [sheet] if (sheet and sheet in all_names) else all_names[:6]
                sheets_out: dict[str, dict[str, Any]] = {}
                for name in target_names:
                    ws = wb[name]
                    all_rows: list[list[str]] = []
                    total_rows = 0
                    header_row: list[str] = []
                    for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                        vals = ["" if v is None else str(v) for v in row]
                        if r_idx == 0:
                            header_row = vals
                        total_rows += 1
                        if r_idx >= offset and len(all_rows) < limit:
                            all_rows.append(vals)
                    schema_rows = [header_row] + (all_rows[:1] if offset > 0 else all_rows[1:2])
                    sheets_out[name] = {
                        "total_rows": total_rows,
                        "offset": offset,
                        "returned_rows": len(all_rows),
                        "schema": _summarize_table_schema([r for r in schema_rows if r]),
                        "rows": all_rows,
                    }
                return {"ok": True, "kind": "xlsx", "sheet_names": all_names, "sheets": sheets_out}
            finally:
                wb.close()
        except Exception as exc:
            return {"ok": False, "error": f"Failed to read XLSX {path}: {exc}"}

    if ext == ".csv":
        with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.reader(f)
            header: list[str] = []
            sample: list[str] = []
            rows: list[list[str]] = []
            total = 0
            for r_idx, r in enumerate(reader):
                total += 1
                if r_idx == 0:
                    header = r
                elif r_idx == 1:
                    sample = r
                if r_idx >= offset and len(rows) < limit:
                    rows.append(r)
        return {
            "ok": True,
            "kind": "csv",
            "total_rows": total,
            "offset": offset,
            "returned_rows": len(rows),
            "schema": _summarize_table_schema([x for x in (header, sample) if x]),
            "rows": rows,
        }

    text = path.read_text(encoding="utf-8", errors="replace")
    return {
        "ok": True,
        "kind": ext.lstrip(".") or "text",
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
    }


def _doc_create_sync(
    path: Path,
    kind: str,
    content: str,
    rows: list[list[Any]] | None = None,
    sheets: dict[str, list[list[Any]]] | None = None,
    title: str = "",
) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    eff_kind = (kind or path.suffix.lstrip(".")).strip().lower()

    if eff_kind == "pdf":
        try:
            import fitz

            doc = fitz.open()
            try:
                page_w, page_h = 595.0, 842.0  # A4
                margin = 48.0
                font_size = 10.5
                line_height = font_size * 1.42
                body_rect = fitz.Rect(margin, margin + (26 if title else 0), page_w - margin, page_h - margin - 18)

                def _new_page(page_num: int) -> Any:
                    p = doc.new_page(width=page_w, height=page_h)
                    if title and page_num == 1:
                        p.insert_text((margin, margin + 12), title, fontsize=15, fontname="helv")
                    p.insert_text((page_w - margin - 40, page_h - 24), f"Page {page_num}", fontsize=8.5, fontname="helv")
                    return p

                # Paginate paragraphs cleanly using fitz TextWriter / insert_textbox overflow check
                paragraphs = content.replace("\r\n", "\n").split("\n")
                remaining_lines = list(paragraphs)
                page_num = 1
                page = _new_page(page_num)
                y = body_rect.y0

                # Approximate chars per line for Helvetica 10.5pt across usable width
                usable_w = body_rect.width
                max_chars_line = max(40, int(usable_w / (font_size * 0.50)))
                import textwrap

                wrapped_lines: list[tuple[str, float, str]] = []
                for raw_ln in remaining_lines:
                    stripped = raw_ln.strip()
                    if not stripped:
                        wrapped_lines.append(("", line_height * 0.6, "helv"))
                        continue
                    if stripped.startswith("### "):
                        wrapped_lines.append((stripped[4:], 16.0, "hebo"))
                    elif stripped.startswith("## "):
                        wrapped_lines.append((stripped[3:], 18.0, "hebo"))
                    elif stripped.startswith("# "):
                        wrapped_lines.append((stripped[2:], 21.0, "hebo"))
                    else:
                        for wl in textwrap.wrap(raw_ln, width=max_chars_line, replace_whitespace=False) or [""]:
                            wrapped_lines.append((wl, line_height, "helv"))

                for text_ln, lh, fname in wrapped_lines:
                    if y + lh > body_rect.y1:
                        page_num += 1
                        page = _new_page(page_num)
                        y = margin
                    if text_ln:
                        fs = 13.5 if lh >= 20 else (12.0 if lh >= 18 else (11.0 if lh >= 16 else font_size))
                        page.insert_text((margin, y + fs), text_ln, fontsize=fs, fontname=fname)
                    y += lh

                doc.save(str(path))
                pages_written = len(doc)
            finally:
                doc.close()
        except Exception as exc:
            return {"ok": False, "error": f"Failed to create PDF {path}: {exc}"}
        return {"ok": True, "kind": "pdf", "pages": pages_written, "path": str(path)}

    if eff_kind == "docx":
        import docx

        d = docx.Document()
        if title:
            d.add_heading(title, level=0)
        lines = content.replace("\r\n", "\n").split("\n")
        i = 0
        while i < len(lines):
            ln = lines[i]
            s = ln.strip()
            if s.startswith("|") and s.endswith("|"):
                tbl_lines: list[list[str]] = []
                while i < len(lines) and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                    raw_row = lines[i].strip()[1:-1]
                    cells = [c.strip() for c in raw_row.split("|")]
                    if not all(set(c) <= {"-", ":", " "} for c in cells):
                        tbl_lines.append(cells)
                    i += 1
                if tbl_lines:
                    cols = max(len(r) for r in tbl_lines)
                    table = d.add_table(rows=len(tbl_lines), cols=cols)
                    for ri, r in enumerate(tbl_lines):
                        for ci, val in enumerate(r):
                            table.cell(ri, ci).text = val
                continue
            if s.startswith("### "):
                d.add_heading(s[4:], level=3)
            elif s.startswith("## "):
                d.add_heading(s[3:], level=2)
            elif s.startswith("# "):
                d.add_heading(s[2:], level=1)
            elif s.startswith(("- ", "* ")):
                d.add_paragraph(s[2:], style="List Bullet")
            elif s:
                d.add_paragraph(ln)
            i += 1
        d.save(str(path))
        return {"ok": True, "kind": "docx", "path": str(path)}

    if eff_kind == "xlsx":
        import openpyxl

        wb = openpyxl.Workbook()
        if sheets and isinstance(sheets, dict):
            first = True
            for sname, srows in sheets.items():
                ws = wb.active if first else wb.create_sheet(title=str(sname)[:31])
                if first:
                    ws.title = str(sname)[:31]
                    first = False
                for r in srows or []:
                    ws.append(list(r))
        else:
            ws = wb.active
            if rows:
                for r in rows:
                    ws.append(list(r))
            else:
                for line in content.splitlines():
                    ws.append([cell.strip() for cell in line.split(",")])
        wb.save(str(path))
        return {"ok": True, "kind": "xlsx", "sheets": list(wb.sheetnames), "path": str(path)}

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
    target_format: str | None = None,
    crop_box: list[int] | None = None,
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
            out_img = out_img.resize((max(1, tw), max(1, th)), Image.Resampling.LANCZOS)
        elif op == "rotate":
            out_img = out_img.rotate(rotate_deg, expand=True)
        elif op == "crop" and crop_box and len(crop_box) == 4:
            out_img = out_img.crop(tuple(int(v) for v in crop_box))

        # Fix convert extension when output_path is omitted
        if dest is not None:
            out_path = dest
        elif op == "convert" and target_format:
            ext = "." + str(target_format).strip().lower().lstrip(".")
            out_path = src.with_suffix(ext)
            if out_path == src:
                out_path = src.with_name(f"{src.stem}_converted{ext}")
        elif op == "convert":
            default_ext = ".png" if src.suffix.lower() in (".jpg", ".jpeg", ".webp", ".bmp") else ".jpg"
            out_path = src.with_suffix(default_ext)
        else:
            out_path = src.with_name(f"{src.stem}_{op}{src.suffix}")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        save_kw: dict[str, Any] = {}
        if out_path.suffix.lower() in (".jpg", ".jpeg", ".webp"):
            if out_img.mode in ("RGBA", "P", "LA"):
                out_img = out_img.convert("RGB")
            save_kw["quality"] = max(20, min(98, int(quality)))
        out_img.save(out_path, **save_kw)
        return {
            "ok": True,
            "op": op,
            "output_path": str(out_path),
            "format": out_path.suffix.lstrip(".").lower(),
            "width": out_img.width,
            "height": out_img.height,
        }


async def _handle_doc_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    p = _resolve_path(str(args.get("path") or ""), ctx)
    res = await asyncio.to_thread(
        _doc_read_sync,
        p,
        max_chars=max(500, min(120_000, int(args.get("max_chars") or 32_000))),
        pages=str(args["pages"]) if args.get("pages") is not None else None,
        start_page=int(args["start_page"]) if isinstance(args.get("start_page"), int) else None,
        end_page=int(args["end_page"]) if isinstance(args.get("end_page"), int) else None,
        render_pages_as_images=bool(args.get("render_pages_as_images", False)),
        sheet=str(args["sheet"]) if args.get("sheet") else None,
        offset=max(0, int(args.get("offset") or 0)),
        limit=max(1, min(1000, int(args.get("limit") or 120))),
    )
    img_b64 = res.pop("_image_b64", None)
    return ToolResult(
        ok=bool(res.get("ok")),
        output=json.dumps(res, ensure_ascii=False),
        summary=f"doc_read {p.name}",
        image_b64=img_b64,
    )


async def _handle_doc_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    p = _resolve_path(str(args.get("path") or ""), ctx)
    kind = str(args.get("kind") or "").strip()
    content = str(args.get("content") or "")
    rows = args.get("rows") if isinstance(args.get("rows"), list) else None
    sheets = args.get("sheets") if isinstance(args.get("sheets"), dict) else None
    title = str(args.get("title") or "").strip()
    res = await asyncio.to_thread(_doc_create_sync, p, kind, content, rows, sheets, title)
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"doc_create {p.name}")


async def _handle_media_image_op(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    src = _resolve_path(str(args.get("path") or ""), ctx)
    op = str(args.get("op") or "info").strip().lower()
    dest = _resolve_path(str(args["output_path"]), ctx) if args.get("output_path") else None
    w = int(args["width"]) if isinstance(args.get("width"), int) else None
    h = int(args["height"]) if isinstance(args.get("height"), int) else None
    q = int(args.get("quality") or 88)
    rot = int(args.get("rotate_deg") or 90)
    fmt = str(args.get("target_format") or args.get("format") or "").strip() or None
    box = args.get("crop_box") if isinstance(args.get("crop_box"), list) else None
    res = await asyncio.to_thread(_media_image_op_sync, src, op, dest, w, h, q, rot, fmt, box)
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"media_image_op {op} {src.name}")


async def _handle_ocr_extract(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if sys.platform != "win32":
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "WinRT OCR is Windows-only."}), summary="unsupported OS")

    from core.vision import extract_screen_ocr

    raw_src = str(args.get("image_path") or "").strip()
    raw_region = args.get("screen_region") or args.get("region")
    raw_hwnd = args.get("hwnd")
    target_hwnd = int(raw_hwnd) if isinstance(raw_hwnd, int) and raw_hwnd > 0 else None

    if raw_src.lower() == "clipboard":
        def _grab_clip_bytes() -> bytes | None:
            from PIL import Image, ImageGrab

            grabbed = ImageGrab.grabclipboard()
            if isinstance(grabbed, Image.Image):
                buf = io.BytesIO()
                grabbed.convert("RGB").save(buf, format="PNG")
                return buf.getvalue()
            return None

        clip_bytes = await asyncio.to_thread(_grab_clip_bytes)
        if not clip_bytes:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "No image found in clipboard."}), summary="clipboard empty")
        res = await extract_screen_ocr(clip_bytes)
        res["source"] = "clipboard"
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"ocr clipboard ({len(res.get('text', ''))} chars)")

    if isinstance(raw_region, (list, tuple)) and len(raw_region) == 4:
        region = (int(raw_region[0]), int(raw_region[1]), max(8, int(raw_region[2])), max(8, int(raw_region[3])))
        res = await extract_screen_ocr(None, region=region)
        res["source"] = f"region:{list(region)}"
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"ocr region ({len(res.get('text', ''))} chars)")

    if raw_src:
        p = _resolve_path(raw_src, ctx)
        if not p.is_file():
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Image not found: {p}"}), summary="missing image")
        res = await extract_screen_ocr(p)
        res["path"] = str(p)
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"ocr {p.name} ({len(res.get('text', ''))} chars)")

    res = await extract_screen_ocr(None, target_hwnd=target_hwnd)
    res["source"] = f"hwnd:{target_hwnd}" if target_hwnd else "screen"
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"ocr screen ({len(res.get('text', ''))} chars)")


def register_doc_media_tools(registry: ToolRegistry) -> None:
    """Register upgraded Documents, Media, and OCR tools (fs_organize removed)."""
    registry.register(
        ToolSpec(
            name="doc_read",
            description="Read PDF (paginated + optional render_pages_as_images for scanned PDFs), DOCX (paragraphs + Markdown tables), XLSX/CSV (sheet, offset, limit, column schema), or text files.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "pages": {"type": ["string", "null"], "description": "PDF page range like '1-3,7'."},
                    "start_page": {"type": ["integer", "null"]},
                    "end_page": {"type": ["integer", "null"]},
                    "render_pages_as_images": {"type": ["boolean", "null"], "description": "Render PDF page(s) as image for visual/scanned PDF reading."},
                    "sheet": {"type": ["string", "null"]},
                    "offset": {"type": ["integer", "null"]},
                    "limit": {"type": ["integer", "null"]},
                    "max_chars": {"type": ["integer", "null"]},
                },
                "required": ["path"],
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
            description="Create multi-page wrapped PDF, styled DOCX (headings/lists/tables), multi-sheet XLSX, or Markdown files.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "kind": {"type": ["string", "null"], "enum": ["pdf", "docx", "xlsx", "md", None]},
                    "title": {"type": ["string", "null"]},
                    "content": {"type": ["string", "null"]},
                    "rows": {"type": ["array", "null"], "items": {"type": "array", "items": {"type": "string"}}},
                    "sheets": {"type": ["object", "null"], "description": "Map of sheet_name -> 2D row arrays for multi-sheet XLSX."},
                },
                "required": ["path"],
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
            description="Inspect, resize, rotate, crop, convert (set target_format), or compress images using Pillow.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "op": {"type": "string", "enum": ["info", "resize", "rotate", "crop", "convert", "compress"]},
                    "output_path": {"type": ["string", "null"]},
                    "target_format": {"type": ["string", "null"], "description": "Format extension for convert, e.g. 'png', 'webp', 'jpg'."},
                    "width": {"type": ["integer", "null"]},
                    "height": {"type": ["integer", "null"]},
                    "crop_box": {"type": ["array", "null"], "items": {"type": "integer"}, "description": "[left, top, right, bottom]."},
                    "quality": {"type": ["integer", "null"]},
                    "rotate_deg": {"type": ["integer", "null"]},
                },
                "required": ["path", "op"],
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
            description="Extract text + word bounding boxes via fast WinRT OCR daemon from an image file, 'clipboard', screen_region=[x,y,w,h], or active screen/hwnd.",
            parameters={
                "type": "object",
                "properties": {
                    "image_path": {"type": ["string", "null"], "description": "File path or 'clipboard' (omit to OCR active screen/region)."},
                    "screen_region": {"type": ["array", "null"], "items": {"type": "integer"}, "description": "Optional [x, y, width, height]."},
                    "hwnd": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_ocr_extract,
            mutating=False,
            worker_allowed=False,
            source="docs_media",
        )
    )
