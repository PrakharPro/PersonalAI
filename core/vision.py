from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import logging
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
