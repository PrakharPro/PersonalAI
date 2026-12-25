from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import inspect
import io
import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Any

from PIL import Image

from plugins.senses._win32 import (
    capture_window_bgra_printwindow,
    get_extended_frame_bounds,
    get_foreground_hwnd,
    get_window_info,
    get_window_rect,
    is_window_visible_uncloaked,
)
from ui.protocol import COMPANION_WINDOW_TITLES

logger = logging.getLogger(__name__)

_IGNORED_COMPANION_TITLES = COMPANION_WINDOW_TITLES
_MIN_WINDOW_SPAN_PX = 32
_MIN_DOWNSCALE_DIMENSION_PX = 480

# Guardrails removed per architecture mandate; kept as empty constant for backward-compat imports.
DEFAULT_PEEK_DENYLIST: tuple[str, ...] = ()


def check_sensitive_window(
    title: str = "",
    process: str = "",
    *,
    denylist: Iterable[str] = DEFAULT_PEEK_DENYLIST,
) -> str | None:
    """No-op compatibility stub (denylist blocking retired)."""
    del title, process, denylist
    return None


@dataclass(frozen=True, slots=True)
class CapturedImage:
    """High-clarity screen/window/region capture metadata with exact physical coordinate transform."""

    b64_jpeg: str
    width: int
    height: int
    byte_size: int = 0
    target_title: str = ""
    capture_scope: str = "screen"  # "window", "screen", or "region"
    origin_x: int = 0
    origin_y: int = 0
    raw_width: int = 0
    raw_height: int = 0
    scale_x: float = 1.0
    scale_y: float = 1.0
    hwnd: int = 0
    process: str = ""
    mime: str = "image/jpeg"
    raw_bytes: bytes = b""
    byte_len: int = 0
    window_title: str = ""

    def __post_init__(self) -> None:
        eff_bytes = self.byte_size or self.byte_len or len(self.raw_bytes)
        eff_title = self.target_title or self.window_title
        object.__setattr__(self, "byte_size", int(eff_bytes))
        object.__setattr__(self, "byte_len", int(eff_bytes))
        object.__setattr__(self, "target_title", str(eff_title))
        object.__setattr__(self, "window_title", str(eff_title))
        if self.raw_width <= 0 and self.width > 0:
            object.__setattr__(self, "raw_width", int(self.width))
        if self.raw_height <= 0 and self.height > 0:
            object.__setattr__(self, "raw_height", int(self.height))


def _encode_jpeg_bytes(img: Image.Image, *, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=int(quality), optimize=True)
    return buf.getvalue()


def _encode_pil_image_full(
    img: Image.Image,
    *,
    max_dimension: int = 2048,
    quality: int = 85,
    max_bytes: int = 1_200_000,
) -> tuple[str, int, int, bytes, int, int]:
    """Encode PIL image to RGB JPEG bytes + base64, returning (b64, w, h, raw_bytes, src_w, src_h)."""
    max_dim = max(1, int(max_dimension))
    init_quality = max(1, min(95, int(quality)))
    byte_budget = max(1024, int(max_bytes))

    owned_images: list[Image.Image] = []
    try:
        src_w, src_h = img.size
        current = img
        if current.mode != "RGB":
            converted = current.convert("RGB")
            owned_images.append(converted)
            current = converted

        w, h = current.size
        if max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            resized = current.resize((new_w, new_h), Image.Resampling.LANCZOS)
            owned_images.append(resized)
            current = resized
            w, h = current.size

        raw = _encode_jpeg_bytes(current, quality=init_quality)
        last_quality = init_quality

        for fallback_q in (75, 62):
            if len(raw) <= byte_budget:
                break
            if fallback_q < last_quality:
                raw = _encode_jpeg_bytes(current, quality=fallback_q)
                last_quality = fallback_q

        while len(raw) > byte_budget and min(w, h) > _MIN_DOWNSCALE_DIMENSION_PX:
            scale = 0.80
            next_w = max(1, int(round(w * scale)))
            next_h = max(1, int(round(h * scale)))
            if min(next_w, next_h) < _MIN_DOWNSCALE_DIMENSION_PX:
                clamp_scale = _MIN_DOWNSCALE_DIMENSION_PX / float(min(w, h))
                next_w = max(1, int(round(w * clamp_scale)))
                next_h = max(1, int(round(h * clamp_scale)))
            if (next_w, next_h) == (w, h):
                break
            scaled = current.resize((next_w, next_h), Image.Resampling.LANCZOS)
            owned_images.append(scaled)
            current = scaled
            w, h = current.size
            raw = _encode_jpeg_bytes(current, quality=min(last_quality, 62))

        b64 = base64.b64encode(raw).decode("ascii")
        return b64, w, h, raw, src_w, src_h
    finally:
        for temp_img in owned_images:
            try:
                temp_img.close()
            except Exception:
                pass


def encode_pil_image_to_jpeg_b64(
    img: Image.Image,
    *,
    max_dimension: int = 2048,
    quality: int = 85,
    max_bytes: int = 1_200_000,
) -> tuple[str, int, int, int]:
    """Convert a PIL image to high-clarity RGB JPEG, bounding dimensions and byte size."""
    b64, w, h, raw, _sw, _sh = _encode_pil_image_full(
        img,
        max_dimension=max_dimension,
        quality=quality,
        max_bytes=max_bytes,
    )
    return b64, w, h, len(raw)


def _virtual_screen_origin() -> tuple[int, int]:
    if sys.platform != "win32":
        return 0, 0
    try:
        u32 = ctypes.windll.user32
        vx = int(u32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(u32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        return vx, vy
    except Exception:
        return 0, 0


def capture_window_hwnd(
    hwnd: int,
    *,
    target_title: str = "",
    max_dimension: int = 2048,
    quality: int = 85,
    max_bytes: int = 1_200_000,
) -> CapturedImage | None:
    """Capture an occlusion-free frame of `hwnd` via Win32 PrintWindow + DWM extended frame bounds."""
    target = int(hwnd or 0)
    if target <= 0 or not is_window_visible_uncloaked(target):
        return None
    info = get_window_info(target)
    title = str(target_title or (info.title if info else "") or "")
    proc = str(info.process if info else "")

    pw_res = capture_window_bgra_printwindow(target)
    if pw_res is not None:
        bgra, raw_w, raw_h, rect = pw_res
        img = Image.frombuffer("RGBA", (raw_w, raw_h), bgra, "raw", "BGRA", 0, 1)
        try:
            b64, w, h, raw_bytes, sw, sh = _encode_pil_image_full(
                img,
                max_dimension=max_dimension,
                quality=quality,
                max_bytes=max_bytes,
            )
            return CapturedImage(
                b64_jpeg=b64,
                width=w,
                height=h,
                byte_size=len(raw_bytes),
                target_title=title,
                capture_scope="window",
                origin_x=rect.left,
                origin_y=rect.top,
                raw_width=sw,
                raw_height=sh,
                scale_x=(w / float(sw)) if sw > 0 else 1.0,
                scale_y=(h / float(sh)) if sh > 0 else 1.0,
                hwnd=target,
                process=proc,
                mime="image/jpeg",
                raw_bytes=raw_bytes,
            )
        finally:
            img.close()

    rect = get_extended_frame_bounds(target) or get_window_rect(target)
    if (
        rect is None
        or rect.right <= rect.left + _MIN_WINDOW_SPAN_PX
        or rect.bottom <= rect.top + _MIN_WINDOW_SPAN_PX
    ):
        return None
    from PIL import ImageGrab

    img = ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom), all_screens=True)
    try:
        b64, w, h, raw_bytes, sw, sh = _encode_pil_image_full(
            img,
            max_dimension=max_dimension,
            quality=quality,
            max_bytes=max_bytes,
        )
        return CapturedImage(
            b64_jpeg=b64,
            width=w,
            height=h,
            byte_size=len(raw_bytes),
            target_title=title,
            capture_scope="window",
            origin_x=rect.left,
            origin_y=rect.top,
            raw_width=sw,
            raw_height=sh,
            scale_x=(w / float(sw)) if sw > 0 else 1.0,
            scale_y=(h / float(sh)) if sh > 0 else 1.0,
            hwnd=target,
            process=proc,
            mime="image/jpeg",
            raw_bytes=raw_bytes,
        )
    finally:
        img.close()


def capture_region(
    x: int,
    y: int,
    width: int,
    height: int,
    *,
    max_dimension: int = 2048,
    quality: int = 85,
    max_bytes: int = 1_200_000,
    grab_fn: Callable[..., Image.Image] | None = None,
) -> CapturedImage:
    """Capture an arbitrary physical screen rectangle (supporting negative multi-monitor coordinates)."""
    rx = int(x)
    ry = int(y)
    rw = max(8, int(width))
    rh = max(8, int(height))
    if grab_fn is None:
        from PIL import ImageGrab

        grab = ImageGrab.grab
    else:
        grab = grab_fn

    img = grab(bbox=(rx, ry, rx + rw, ry + rh), all_screens=True)
    try:
        b64, w, h, raw_bytes, sw, sh = _encode_pil_image_full(
            img,
            max_dimension=max_dimension,
            quality=quality,
            max_bytes=max_bytes,
        )
        return CapturedImage(
            b64_jpeg=b64,
            width=w,
            height=h,
            byte_size=len(raw_bytes),
            target_title=f"Region ({rx},{ry} {rw}x{rh})",
            capture_scope="region",
            origin_x=rx,
            origin_y=ry,
            raw_width=sw,
            raw_height=sh,
            scale_x=(w / float(sw)) if sw > 0 else 1.0,
            scale_y=(h / float(sh)) if sh > 0 else 1.0,
            mime="image/jpeg",
            raw_bytes=raw_bytes,
        )
    finally:
        img.close()


def capture_screen_on_demand(
    *,
    target_hwnd: int | None = None,
    target_title: str = "",
    max_dimension: int = 2048,
    quality: int = 85,
    max_bytes: int = 1_200_000,
    grab_fn: Callable[..., Image.Image] | None = None,
    all_screens: bool = False,
) -> CapturedImage:
    """Capture the target window (or full screen) on demand at razor-sharp 2048px Q85 clarity."""
    if (
        grab_fn is None
        and target_hwnd
        and target_title not in _IGNORED_COMPANION_TITLES
    ):
        win_cap = capture_window_hwnd(
            int(target_hwnd),
            target_title=target_title,
            max_dimension=max_dimension,
            quality=quality,
            max_bytes=max_bytes,
        )
        if win_cap is not None:
            return win_cap

    if grab_fn is None:
        from PIL import ImageGrab

        grab = ImageGrab.grab
    else:
        grab = grab_fn

    capture_scope = "screen"
    bbox: tuple[int, int, int, int] | None = None
    origin_x, origin_y = (0, 0)
    hwnd_used = 0
    proc_name = ""

    if target_hwnd and target_title not in _IGNORED_COMPANION_TITLES:
        if is_window_visible_uncloaked(int(target_hwnd)):
            rect = get_extended_frame_bounds(int(target_hwnd)) or get_window_rect(int(target_hwnd))
            if (
                rect is not None
                and rect.right > rect.left + _MIN_WINDOW_SPAN_PX
                and rect.bottom > rect.top + _MIN_WINDOW_SPAN_PX
            ):
                bbox = (rect.left, rect.top, rect.right, rect.bottom)
                origin_x, origin_y = rect.left, rect.top
                capture_scope = "window"
                hwnd_used = int(target_hwnd)
                info = get_window_info(hwnd_used)
                if info is not None:
                    proc_name = info.process
                    if not target_title:
                        target_title = info.title

    img: Image.Image | None = None
    try:
        if bbox is not None:
            img = grab(bbox=bbox, all_screens=True)
        elif all_screens and grab_fn is None:
            origin_x, origin_y = _virtual_screen_origin()
            img = grab(all_screens=True)
        else:
            capture_scope = "screen"
            img = grab()

        b64_jpeg, width, height, raw_bytes, sw, sh = _encode_pil_image_full(
            img,
            max_dimension=max_dimension,
            quality=quality,
            max_bytes=max_bytes,
        )
        return CapturedImage(
            b64_jpeg=b64_jpeg,
            width=width,
            height=height,
            byte_size=len(raw_bytes),
            target_title=str(target_title or ""),
            capture_scope=capture_scope,
            origin_x=origin_x,
            origin_y=origin_y,
            raw_width=sw,
            raw_height=sh,
            scale_x=(width / float(sw)) if sw > 0 else 1.0,
            scale_y=(height / float(sh)) if sh > 0 else 1.0,
            hwnd=hwnd_used,
            process=proc_name,
            mime="image/jpeg",
            raw_bytes=raw_bytes,
        )
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass


def capture_active_screen_jpeg(
    *,
    target_hwnd: int | None = None,
    max_dimension: int = 2048,
    quality: int = 85,
    max_bytes: int = 1_200_000,
) -> str:
    """Capture the active screen (or target window) and return base64 JPEG directly."""
    cap = capture_screen_on_demand(
        target_hwnd=target_hwnd,
        max_dimension=max_dimension,
        quality=quality,
        max_bytes=max_bytes,
    )
    return cap.b64_jpeg


async def capture_annotated_som(
    *,
    target_hwnd: int | None = None,
    region: tuple[int, int, int, int] | None = None,
    query: str = "",
    max_elements: int = 80,
    max_dimension: int = 2048,
    quality: int = 85,
) -> tuple[CapturedImage, list[Any], str]:
    """Capture screen/window/region + <25ms UIA elements and render aligned Set-of-Mark badges."""
    from core.vision_som import enumerate_uia_elements, render_som_overlay

    eff_hwnd = (
        int(target_hwnd)
        if isinstance(target_hwnd, int) and not isinstance(target_hwnd, bool) and target_hwnd > 0
        else get_foreground_hwnd()
    )
    info = get_window_info(eff_hwnd) if eff_hwnd else None
    if info is not None and info.title in _IGNORED_COMPANION_TITLES:
        eff_hwnd = 0

    if region is not None and len(region) == 4:
        cap_task = asyncio.to_thread(
            capture_region,
            int(region[0]),
            int(region[1]),
            int(region[2]),
            int(region[3]),
            max_dimension=max_dimension,
            quality=quality,
        )
    else:
        cap_task = asyncio.to_thread(
            capture_screen_on_demand,
            target_hwnd=eff_hwnd or None,
            target_title=(info.title if info else ""),
            max_dimension=max_dimension,
            quality=quality,
        )

    uia_task = enumerate_uia_elements(
        query=query,
        max_elements=max_elements,
        target_hwnd=eff_hwnd or None,
    )
    cap_res, uia_res = await asyncio.gather(cap_task, uia_task, return_exceptions=True)
    if isinstance(cap_res, BaseException):
        raise cap_res
    if isinstance(uia_res, BaseException) and not isinstance(uia_res, Exception):
        raise uia_res
    if cap_res is None:
        raise RuntimeError("Screen capture returned no frame")
    cap = cap_res
    if isinstance(uia_res, Exception):
        logger.warning("UIA enumeration failed during capture_annotated_som: %s", uia_res)
        elements: list[Any] = []
    else:
        elements = list(uia_res) if uia_res is not None else []
    img_bytes = cap.raw_bytes or base64.b64decode(cap.b64_jpeg)
    annotated_b64 = await asyncio.to_thread(
        render_som_overlay,
        img_bytes,
        elements,
        origin_x=cap.origin_x,
        origin_y=cap.origin_y,
        scale_x=cap.scale_x,
        scale_y=cap.scale_y,
        jpeg_quality=quality,
    )
    return cap, elements, annotated_b64


async def extract_screen_ocr(
    image_source: bytes | str | Path | None = None,
    *,
    target_hwnd: int | None = None,
    region: tuple[int, int, int, int] | None = None,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Run ~25ms local Windows WinRT OCR returning {'text', 'words': [{'text','x','y','w','h'}]}."""
    if sys.platform != "win32":
        return {"ok": False, "error": "WinRT OCR is Windows-only.", "text": "", "words": []}

    from core.vision_som import request_warm_vision_daemon

    origin_x = 0
    origin_y = 0
    inv_sx = 1.0
    inv_sy = 1.0
    req: dict[str, Any] = {"op": "ocr"}

    if isinstance(image_source, Path) or (isinstance(image_source, str) and Path(image_source).is_file()):
        req["path"] = str(Path(image_source).resolve())
    elif isinstance(image_source, (bytes, bytearray, memoryview)):
        req["image_b64"] = base64.b64encode(bytes(image_source)).decode("ascii")
    elif isinstance(image_source, str) and image_source.strip():
        clean_b64 = image_source.strip()
        if "," in clean_b64 and clean_b64.lower().startswith("data:"):
            clean_b64 = clean_b64.split(",", 1)[1]
        req["image_b64"] = clean_b64
    else:
        if region is not None and len(region) == 4:
            cap = await asyncio.to_thread(
                capture_region,
                int(region[0]),
                int(region[1]),
                int(region[2]),
                int(region[3]),
            )
        else:
            cap = await asyncio.to_thread(capture_screen_on_demand, target_hwnd=target_hwnd)
        if cap is None:
            return {"ok": False, "error": "Screen capture failed", "text": "", "words": []}
        req["image_b64"] = cap.b64_jpeg
        origin_x = cap.origin_x
        origin_y = cap.origin_y
        inv_sx = (1.0 / cap.scale_x) if cap.scale_x > 0 else 1.0
        inv_sy = (1.0 / cap.scale_y) if cap.scale_y > 0 else 1.0

    try:
        resp = await request_warm_vision_daemon(req, timeout_s=timeout_s)
    except Exception as exc:
        return {"ok": False, "error": f"OCR daemon error: {exc}", "text": "", "words": []}
    if not isinstance(resp, dict) or not resp.get("ok"):
        err_msg = str((resp or {}).get("error") or "OCR daemon unavailable")
        return {"ok": False, "error": err_msg, "text": "", "words": []}

    raw_words = resp.get("words")
    words_list = raw_words if isinstance(raw_words, list) else ([raw_words] if isinstance(raw_words, dict) else [])
    mapped_words: list[dict[str, Any]] = []
    for item in words_list:
        if not isinstance(item, dict):
            continue
        wx = int(round(float(item.get("x") or 0) * inv_sx)) + origin_x
        wy = int(round(float(item.get("y") or 0) * inv_sy)) + origin_y
        ww = max(1, int(round(float(item.get("w") or 1) * inv_sx)))
        wh = max(1, int(round(float(item.get("h") or 1) * inv_sy)))
        mapped_words.append(
            {
                "text": str(item.get("text") or ""),
                "x": wx,
                "y": wy,
                "w": ww,
                "h": wh,
            }
        )
    return {
        "ok": True,
        "text": str(resp.get("text") or "").strip(),
        "words": mapped_words,
    }


_PY_TRACEBACK_FILE_RE = re.compile(
    r"""File\s+["'](?P<path>[^"']+\.py)["']\s*,\s*line\s+(?P<line>\d+)(?:\s*,\s*in\s+(?P<func>[^\s,]+))?""",
    re.IGNORECASE,
)
_PY_SYNTAX_PAREN_RE = re.compile(
    r"""\(\s*(?P<path>[^()\r\n,]+\.py)\s*,\s*line\s+(?P<line>\d+)\s*\)""",
    re.IGNORECASE,
)
_PYTEST_FAILED_RE = re.compile(
    r"""^\s*(?:FAILED|ERROR)\s+(?P<node>[^\s:]+\.py(?:::[^\s]+)?)(?:\s*-\s*(?P<detail>.*))?$""",
    re.MULTILINE,
)
_FILE_LINE_ERR_RE = re.compile(
    r"""(?P<path>(?:[A-Za-z]:[\\/])?[\w./\\-]+\.py):(?P<line>\d+)(?::\d+)?:\s*(?P<rest>.*)""",
)
_PY_EXCEPTION_LINE_RE = re.compile(
    r"""^\s*(?:E\s+)?(?:Sorry:\s*)?(?P<exc>[A-Za-z_][\w.]*(?:Error|Exception))\s*:\s*(?P<msg>.+?)\s*$""",
)
_PYTEST_E_LINE_RE = re.compile(r"""^\s*E\s+(?P<content>.+?)\s*$""")
_HEX_ADDR_RE = re.compile(r"""0x[0-9a-fA-F]+""")
_DURATION_RE = re.compile(r"""\bin\s+\d+(?:\.\d+)?s\b""", re.IGNORECASE)
_SHADOW_PATH_RE = re.compile(r"""\.kiri_shadow[\\/][^\\/\s]+[\\/]""", re.IGNORECASE)
_WIN_ABS_RE = re.compile(r"""^[A-Za-z]:[\\/]""")
_NON_WS_PATH_MARKERS: tuple[str, ...] = (
    "site-packages",
    "dist-packages",
    "_pytest",
    "pluggy",
    "<frozen",
    "<stdin>",
    "<string>",
)
_LINE_ERR_MARKERS: tuple[str, ...] = (
    "error",
    "exception",
    "traceback",
    "assert",
    "failed",
    "syntaxerror",
    "typeerror",
    "valueerror",
    "nameerror",
    "attributeerror",
    "importerror",
    "modulenotfounderror",
    "keyerror",
    "indexerror",
    "indentationerror",
    "zerodivisionerror",
    "runtimeerror",
    " in ",
)


def _is_excluded_py_rel(rel_posix: str) -> bool:
    parts = [p.lower() for p in rel_posix.split("/") if p]
    return any(p in (".kiri_shadow", ".venv", "venv", "site-packages", "dist-packages", "__pycache__") for p in parts)


def _resolve_workspace_py_path(raw_path: str, ws_root: Path | None) -> tuple[str | None, bool]:
    cleaned = str(raw_path or "").strip().strip("\"'`")
    if not cleaned or cleaned.startswith("<") or not cleaned.lower().endswith(".py"):
        return None, False
    cleaned_low = cleaned.lower()
    is_abs = cleaned.startswith("/") or cleaned.startswith("\\") or bool(_WIN_ABS_RE.match(cleaned))
    if ws_root is not None:
        if is_abs:
            try:
                cand = Path(cleaned).resolve(strict=False)
                try:
                    rel = cand.relative_to(ws_root).as_posix()
                except ValueError:
                    cand_nc = os.path.normcase(str(cand))
                    root_nc = os.path.normcase(str(ws_root))
                    prefix = root_nc if root_nc.endswith(os.sep) else root_nc + os.sep
                    if not cand_nc.startswith(prefix):
                        return None, False
                    rel = str(cand)[len(prefix):].replace("\\", "/")
                if _is_excluded_py_rel(rel):
                    return None, False
                if any(m in cleaned_low for m in ("site-packages", "dist-packages", "_pytest", "pluggy")):
                    return None, False
                return rel, cand.is_file()
            except Exception:
                return None, False
        norm = cleaned.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm.startswith("../") or "/../" in norm:
            return None, False
        try:
            cand = (ws_root / norm).resolve(strict=False)
            rel = cand.relative_to(ws_root).as_posix()
            if _is_excluded_py_rel(rel):
                return None, False
            return rel, cand.is_file()
        except Exception:
            return None, False

    if any(m in cleaned_low for m in _NON_WS_PATH_MARKERS):
        return None, False
    norm = cleaned.replace("\\", "/")
    if not is_abs:
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm.startswith("../") or "/../" in norm:
            return None, False
    return norm, False


def _normalize_error_message_for_fp(msg: str) -> str:
    norm = _SHADOW_PATH_RE.sub("", str(msg or ""))
    norm = _HEX_ADDR_RE.sub("0xADDR", norm)
    norm = _DURATION_RE.sub("in <T>s", norm)
    norm = re.sub(r"\s+", " ", norm).strip().lower()
    return norm[:160]


def extract_error_context_from_text(
    text: str,
    *,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Deterministically extract file paths, line numbers, error signatures, and stable fingerprints."""
    raw = str(text or "")
    ws_root = Path(workspace_root).resolve(strict=False) if workspace_root else None
    if not raw.strip():
        return {
            "has_error": False,
            "error_type": "",
            "error_message": "",
            "error_signature": "",
            "files": [],
            "locations": [],
            "failed_tests": [],
            "e_lines": [],
            "fingerprint": "",
            "excerpt": "",
        }

    lines = raw.splitlines()
    has_tb_header = any(
        ("traceback (most recent call last)" in ln.lower())
        or ("short test summary info" in ln.lower())
        or ln.strip().startswith("=== FAILURES ===")
        or ln.strip().startswith("=== ERRORS ===")
        for ln in lines
    )

    files: list[str] = []
    seen_files: set[str] = set()
    locations: list[dict[str, Any]] = []
    seen_locs: set[tuple[str, int, str]] = set()
    failed_tests: list[str] = []
    seen_failed: set[str] = set()
    e_lines: list[str] = []
    seen_e: set[str] = set()
    error_type = ""
    error_message = ""
    has_assert_e = False

    def _add_file_loc(raw_p: str, line_no: int = 0, func_name: str = "") -> None:
        rel, exists = _resolve_workspace_py_path(raw_p, ws_root)
        if not rel:
            return
        if rel not in seen_files:
            seen_files.add(rel)
            files.append(rel)
        if line_no > 0:
            key = (rel, int(line_no), func_name)
            if key not in seen_locs:
                seen_locs.add(key)
                locations.append(
                    {
                        "file": rel,
                        "line": int(line_no),
                        "function": func_name,
                        "exists": bool(exists),
                    }
                )

    for ln in lines:
        m_fail = _PYTEST_FAILED_RE.match(ln)
        if m_fail:
            node = m_fail.group("node").strip()
            detail = (m_fail.group("detail") or "").strip()
            file_part = node.split("::", 1)[0]
            rel_f, _exists = _resolve_workspace_py_path(file_part, ws_root)
            if rel_f:
                norm_node = f"{rel_f}::{node.split('::', 1)[1]}" if "::" in node else rel_f
                if norm_node not in seen_failed:
                    seen_failed.add(norm_node)
                    failed_tests.append(norm_node)
                _add_file_loc(file_part)
            elif node not in seen_failed and not any(m in node.lower() for m in _NON_WS_PATH_MARKERS):
                seen_failed.add(node)
                failed_tests.append(node)
            if detail and not error_type:
                m_det = _PY_EXCEPTION_LINE_RE.match(detail)
                if m_det:
                    error_type = m_det.group("exc").split(".")[-1]
                    error_message = m_det.group("msg").strip()[:220]

        m_e = _PYTEST_E_LINE_RE.match(ln)
        if m_e:
            e_content = m_e.group("content").strip()
            if e_content and e_content not in seen_e:
                seen_e.add(e_content)
                e_lines.append(e_content[:240])
            if re.match(r"^assert\b", e_content, re.IGNORECASE):
                has_assert_e = True

        m_exc = _PY_EXCEPTION_LINE_RE.match(ln)
        if m_exc:
            exc_name = m_exc.group("exc").split(".")[-1]
            exc_msg = m_exc.group("msg").strip()[:220]
            error_type = exc_name
            error_message = exc_msg
            for m_par in _PY_SYNTAX_PAREN_RE.finditer(exc_msg):
                _add_file_loc(m_par.group("path"), int(m_par.group("line")))

        for m_tb in _PY_TRACEBACK_FILE_RE.finditer(ln):
            _add_file_loc(m_tb.group("path"), int(m_tb.group("line")), str(m_tb.group("func") or "").strip())

        for m_par in _PY_SYNTAX_PAREN_RE.finditer(ln):
            _add_file_loc(m_par.group("path"), int(m_par.group("line")))

    has_strong_signal = bool(has_tb_header or error_type or failed_tests or e_lines or locations)
    for ln in lines:
        for m_fl in _FILE_LINE_ERR_RE.finditer(ln):
            rest = str(m_fl.group("rest") or "")
            rest_low = rest.lower()
            if has_strong_signal or any(tok in rest_low for tok in _LINE_ERR_MARKERS):
                _add_file_loc(m_fl.group("path"), int(m_fl.group("line")))

    if not error_type and has_assert_e:
        error_type = "AssertionError"
        if not error_message and e_lines:
            error_message = e_lines[0][:220]

    has_error = bool(error_type or failed_tests or e_lines or has_tb_header or locations)
    if error_type and error_message:
        error_signature = f"{error_type}: {error_message}"[:220]
    elif error_type:
        error_signature = error_type[:220]
    elif failed_tests:
        error_signature = f"FAILED {failed_tests[0]}"[:220]
    elif e_lines:
        error_signature = e_lines[0][:220]
    else:
        error_signature = ""

    fingerprint = ""
    if has_error:
        fp_basis = {
            "error_type": error_type.lower(),
            "error_message": _normalize_error_message_for_fp(error_message or (e_lines[0] if e_lines else "")),
            "files": sorted(files),
            "loc_pairs": sorted({(loc["file"], int(loc["line"])) for loc in locations}),
            "failed_tests": sorted(failed_tests),
        }
        fingerprint = hashlib.sha256(
            json.dumps(fp_basis, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]

    excerpt = "\n".join(ln.rstrip() for ln in lines if ln.strip())[:1600]
    return {
        "has_error": has_error,
        "error_type": error_type,
        "error_message": error_message,
        "error_signature": error_signature,
        "files": files,
        "locations": locations,
        "failed_tests": failed_tests,
        "e_lines": e_lines[:8],
        "fingerprint": fingerprint,
        "excerpt": excerpt,
    }


def _looks_like_encoded_image(b64_text: str) -> bool:
    s = str(b64_text or "").strip()
    if not s:
        return False
    if "," in s and s.lower().startswith("data:"):
        s = s.split(",", 1)[1].strip()
    chunk = s[:32]
    pad = (-len(chunk)) % 4
    if pad:
        chunk += "=" * pad
    try:
        head = base64.b64decode(chunk, validate=False)
    except Exception:
        return False
    return head.startswith((b"\xff\xd8", b"\x89PNG", b"BM", b"GIF8", b"RIFF"))


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


def _accepts_positional_arg(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        ):
            return True
    return False


async def capture_error_screen_context(
    *,
    target_hwnd: int | None = None,
    workspace_root: str | Path | None = None,
    ocr_fn: Callable[..., Any] | None = None,
    capture_fn: Callable[..., Any] | None = None,
    privacy_check_fn: Callable[[str, str], tuple[bool, str]] | None = None,
    max_dimension: int = 1440,
    quality: int = 78,
    max_bytes: int = 650_000,
) -> dict[str, Any]:
    """Capture a RAM-only screen frame and pre-screen it with local OCR + traceback parsing."""
    empty_ctx = extract_error_context_from_text("", workspace_root=workspace_root)
    try:
        if capture_fn is not None:
            if _accepts_kwarg(capture_fn, "target_hwnd"):
                cap_raw = capture_fn(target_hwnd=target_hwnd)
            else:
                cap_raw = capture_fn()
            if inspect.isawaitable(cap_raw):
                cap = await cap_raw
            else:
                cap = cap_raw
        else:
            cap = await asyncio.to_thread(
                capture_screen_on_demand,
                target_hwnd=target_hwnd,
                max_dimension=max_dimension,
                quality=quality,
                max_bytes=max_bytes,
            )
    except Exception as exc:
        return {
            "ok": False,
            "privacy_blocked": False,
            "reason": f"capture_failed:{exc}",
            "capture": None,
            "image_b64": "",
            "window_title": "",
            "process": "",
            "ocr_ok": False,
            "ocr_text": "",
            "error_context": empty_ctx,
        }

    b64_frame = str(getattr(cap, "b64_jpeg", "") or "") if cap is not None else ""
    if cap is None or not b64_frame:
        return {
            "ok": False,
            "privacy_blocked": False,
            "reason": "empty_capture",
            "capture": None,
            "image_b64": "",
            "window_title": "",
            "process": "",
            "ocr_ok": False,
            "ocr_text": "",
            "error_context": empty_ctx,
        }

    cap_title = str(getattr(cap, "target_title", "") or getattr(cap, "window_title", "") or "")
    cap_proc = str(getattr(cap, "process", "") or "")

    if privacy_check_fn is not None:
        blocked, b_reason = privacy_check_fn(cap_title, cap_proc)
        if blocked:
            del cap
            del b64_frame
            return {
                "ok": False,
                "privacy_blocked": True,
                "reason": f"privacy_blackout:{b_reason}",
                "capture": None,
                "image_b64": "",
                "window_title": cap_title,
                "process": cap_proc,
                "ocr_ok": False,
                "ocr_text": "",
                "error_context": empty_ctx,
            }

    ocr_ok = False
    ocr_text = ""
    if ocr_fn is not None:
        try:
            ocr_raw = ocr_fn(b64_frame) if _accepts_positional_arg(ocr_fn) else ocr_fn()
            if inspect.isawaitable(ocr_raw):
                ocr_raw = await ocr_raw
            if isinstance(ocr_raw, str):
                ocr_text = ocr_raw.strip()
                ocr_ok = bool(ocr_text)
            elif isinstance(ocr_raw, dict):
                ocr_ok = bool(ocr_raw.get("ok", False))
                ocr_text = str(ocr_raw.get("text") or "").strip()
        except Exception as exc:
            logger.debug("capture_error_screen_context ocr_fn failed: %s", exc)
    elif _looks_like_encoded_image(b64_frame):
        try:
            ocr_resp = await extract_screen_ocr(b64_frame)
            if isinstance(ocr_resp, dict):
                ocr_ok = bool(ocr_resp.get("ok", False))
                ocr_text = str(ocr_resp.get("text") or "").strip()
        except Exception as exc:
            logger.debug("capture_error_screen_context extract_screen_ocr failed: %s", exc)

    error_context = extract_error_context_from_text(ocr_text, workspace_root=workspace_root)
    return {
        "ok": True,
        "privacy_blocked": False,
        "reason": "",
        "capture": cap,
        "image_b64": b64_frame,
        "window_title": cap_title,
        "process": cap_proc,
        "ocr_ok": ocr_ok,
        "ocr_text": ocr_text,
        "error_context": error_context,
    }
