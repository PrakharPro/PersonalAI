from __future__ import annotations

import base64
import io
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from PIL import Image

from plugins.senses._win32 import get_window_rect, is_window_visible_uncloaked
from ui.protocol import COMPANION_WINDOW_TITLES

_IGNORED_COMPANION_TITLES = COMPANION_WINDOW_TITLES
_MIN_WINDOW_SPAN_PX = 32
_MIN_DOWNSCALE_DIMENSION_PX = 320

DEFAULT_PEEK_DENYLIST: tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keepass",
    "incognito",
    "inprivate",
    "bank",
    "upi",
    "paypal",
    "sign in",
    "login",
    "password",
    ".env",
    "secret",
    "credentials",
    "token",
)


def check_sensitive_window(
    title: str,
    process: str = "",
    *,
    denylist: Iterable[str] = DEFAULT_PEEK_DENYLIST,
) -> str | None:
    """Return the matched denylist pattern if the active window looks sensitive, else None."""
    title_l = str(title or "").strip().lower()
    proc_l = str(process or "").strip().lower()
    if not title_l and not proc_l:
        return None
    haystacks = (title_l, proc_l)
    for raw_pat in denylist:
        pat = str(raw_pat or "").strip().lower()
        if not pat:
            continue
        if len(pat) <= 3 and pat.isalnum():
            pat_re = re.compile(rf"(?<![a-z0-9]){re.escape(pat)}(?![a-z0-9])")
            if any(pat_re.search(hay) for hay in haystacks if hay):
                return pat
        else:
            if any(pat in hay for hay in haystacks if hay):
                return pat
    return None


@dataclass(frozen=True, slots=True)
class CapturedImage:
    """Base64-encoded JPEG capture metadata for on-demand vision queries."""

    b64_jpeg: str
    width: int
    height: int
    byte_size: int
    target_title: str
    capture_scope: str  # "window" or "screen"


def _encode_jpeg_bytes(img: Image.Image, *, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=int(quality), optimize=True)
    return buf.getvalue()


def encode_pil_image_to_jpeg_b64(
    img: Image.Image,
    *,
    max_dimension: int = 1280,
    quality: int = 75,
    max_bytes: int = 350_000,
) -> tuple[str, int, int, int]:
    """Convert a PIL image to RGB JPEG, bounding dimensions and byte size."""
    max_dim = max(1, int(max_dimension))
    init_quality = max(1, min(95, int(quality)))
    byte_budget = max(1024, int(max_bytes))

    owned_images: list[Image.Image] = []
    try:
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

        for fallback_q in (60, 45):
            if len(raw) <= byte_budget:
                break
            if fallback_q < last_quality:
                raw = _encode_jpeg_bytes(current, quality=fallback_q)
                last_quality = fallback_q

        while len(raw) > byte_budget and min(w, h) > _MIN_DOWNSCALE_DIMENSION_PX:
            scale = 0.75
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
            raw = _encode_jpeg_bytes(current, quality=min(last_quality, 45))

        b64 = base64.b64encode(raw).decode("ascii")
        return b64, w, h, len(raw)
    finally:
        for temp_img in owned_images:
            try:
                temp_img.close()
            except Exception:
                pass


def capture_screen_on_demand(
    *,
    target_hwnd: int | None = None,
    target_title: str = "",
    max_dimension: int = 1280,
    quality: int = 75,
    max_bytes: int = 350_000,
    grab_fn: Callable[..., Image.Image] | None = None,
) -> CapturedImage:
    """Capture the target window (or full screen) on demand as a bounded JPEG."""
    if grab_fn is None:
        from PIL import ImageGrab

        grab = ImageGrab.grab
    else:
        grab = grab_fn

    capture_scope = "screen"
    bbox: tuple[int, int, int, int] | None = None

    if target_hwnd and target_title not in _IGNORED_COMPANION_TITLES:
        if is_window_visible_uncloaked(int(target_hwnd)):
            rect = get_window_rect(int(target_hwnd))
            if (
                rect is not None
                and rect.right > rect.left + _MIN_WINDOW_SPAN_PX
                and rect.bottom > rect.top + _MIN_WINDOW_SPAN_PX
            ):
                bbox = (rect.left, rect.top, rect.right, rect.bottom)
                capture_scope = "window"

    img: Image.Image | None = None
    try:
        if bbox is not None:
            img = grab(bbox=bbox, all_screens=True)
        else:
            capture_scope = "screen"
            img = grab()

        b64_jpeg, width, height, byte_size = encode_pil_image_to_jpeg_b64(
            img,
            max_dimension=max_dimension,
            quality=quality,
            max_bytes=max_bytes,
        )
        return CapturedImage(
            b64_jpeg=b64_jpeg,
            width=width,
            height=height,
            byte_size=byte_size,
            target_title=str(target_title or ""),
            capture_scope=capture_scope,
        )
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                pass
