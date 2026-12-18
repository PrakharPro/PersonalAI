from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = PROJECT_ROOT / "data" / "raw_sprites"
RAW_PROPS_DIR = RAW_DIR / "props"
RAW_OUTFITS_DIR = PROJECT_ROOT / "data" / "raw_outfits"
ASSETS_DIR = PROJECT_ROOT / "ui" / "assets"
PROPS_DIR = ASSETS_DIR / "props"
OUTFITS_DIR = ASSETS_DIR / "outfits"
KIRI_RIG_DIR = PROJECT_ROOT / "assets" / "kiri"
KIRI_MANIFEST_PATH = KIRI_RIG_DIR / "manifest.json"
QC_SHEET_PATH = PROJECT_ROOT / "data" / "sprite_qc_sheet.png"

FULL_BODY_W = 280
FULL_BODY_H = 520
FULL_BODY_LOGICAL = (140, 260)
FULL_BODY_BOTTOM_Y = 514
FULL_BODY_TARGET_H = 476

POSES: tuple[str, ...] = (
    "chill",
    "copilot",
    "side_eye",
    "exasperated",
    "hype",
    "grounded",
    "sleepy",
)
BLINK_POSES: tuple[str, ...] = (
    "chill",
    "copilot",
    "side_eye",
    "hype",
    "grounded",
    "sleepy",
)
PROPS: tuple[str, ...] = ("coffee", "notebook", "zzz", "headphones", "rsi_wrench")

TARGET_SIZE = 256
TARGET_CROWN_Y = 22.0  # Tight ~8.6% headroom for strong 156px desktop presence

# Optional per-pose alignment tweaks (scale_mul, dx_256, dy_256)
POSE_ALIGN_OVERRIDES: dict[str, dict[str, float]] = {}

# Optional manual eye ROI overrides (x0, y0, x1, y1) in 256x256 coords
BLINK_EYE_ROIS: dict[str, tuple[int, int, int, int]] = {}

# Designated 256x256 canvas slots (x0, y0, x1, y1) for contextual props
PROP_SLOTS: dict[str, tuple[int, int, int, int]] = {
    "coffee": (166, 162, 248, 248),
    "notebook": (8, 168, 92, 248),
    "zzz": (176, 6, 248, 70),
    "headphones": (10, 14, 80, 92),
    "rsi_wrench": (176, 92, 246, 160),
}


@dataclass(slots=True)
class TransformInfo:
    pose: str
    scale: float
    paste_x: int
    paste_y: int
    head_cx_256: float
    top_y_256: float
    bottom_y_256: float


@dataclass(slots=True)
class BlinkStats:
    pose: str
    pct_identical: float
    outside_mad: float
    eye_mad: float
    shift_x: int
    shift_y: int
    roi: tuple[int, int, int, int]


def label_runs(
    mask: np.ndarray,
    *,
    connectivity: int = 4,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Fast run-length Union-Find connected components on a 2D boolean mask."""
    h, w = mask.shape
    labels = np.zeros((h, w), dtype=np.int32)
    if not mask.any():
        return labels, np.zeros(1, dtype=np.int64), np.zeros(1, dtype=bool)

    padded = np.pad(mask.astype(np.int8), ((0, 0), (1, 1)), mode="constant")
    diffs = np.diff(padded, axis=1)
    starts_y, starts_x = np.nonzero(diffs == 1)
    ends_x = np.nonzero(diffs == -1)[1]

    n_runs = len(starts_x)
    parent = list(range(n_runs + 1))
    row_ranges: list[tuple[int, int]] = [(0, 0)] * h

    idx = 0
    for y in range(h):
        r0 = idx
        while idx < n_runs and starts_y[idx] == y:
            idx += 1
        row_ranges[y] = (r0, idx)

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    pad_conn = 1 if connectivity == 8 else 0
    for y in range(1, h):
        p0, p1 = row_ranges[y - 1]
        c0, c1 = row_ranges[y]
        i, j = p0, c0
        while i < p1 and j < c1:
            ps, pe = int(starts_x[i]), int(ends_x[i])
            cs, ce = int(starts_x[j]), int(ends_x[j])
            if pe + pad_conn > cs and ce + pad_conn > ps:
                union(i + 1, j + 1)
            if pe < ce:
                i += 1
            else:
                j += 1

    root_map: dict[int, int] = {}
    run_labels = np.zeros(n_runs, dtype=np.int32)
    next_id = 1
    for r in range(n_runs):
        root = find(r + 1)
        cid = root_map.get(root)
        if cid is None:
            cid = next_id
            root_map[root] = cid
            next_id += 1
        run_labels[r] = cid

    areas = np.zeros(next_id, dtype=np.int64)
    touches_border = np.zeros(next_id, dtype=bool)
    for r in range(n_runs):
        y = int(starts_y[r])
        x0 = int(starts_x[r])
        x1 = int(ends_x[r])
        cid = int(run_labels[r])
        labels[y, x0:x1] = cid
        areas[cid] += x1 - x0
        if y == 0 or y == h - 1 or x0 == 0 or x1 == w:
            touches_border[cid] = True

    return labels, areas, touches_border


def _dilate_mask(mask: np.ndarray, radius: int) -> np.ndarray:
    size = radius * 2 + 1
    pil = Image.fromarray((mask.astype(np.uint8)) * 255, mode="L")
    return np.asarray(pil.filter(ImageFilter.MaxFilter(size))) > 0


def remove_background_clean(img: Image.Image) -> Image.Image:
    """Remove flat chroma background using border-connected flood fill and edge despill."""
    rgba = img.convert("RGBA")
    arr = np.asarray(rgba, dtype=np.uint8).copy()
    h, w, _ = arr.shape

    corner_alphas = [
        int(arr[0, 0, 3]),
        int(arr[0, w - 1, 3]),
        int(arr[h - 1, 0, 3]),
        int(arr[h - 1, w - 1, 3]),
    ]
    transparent_ratio = float((arr[:, :, 3] < 10).mean())
    if all(a == 0 for a in corner_alphas) and transparent_ratio > 0.15:
        alpha = arr[:, :, 3]
        alpha[alpha < 10] = 0
        arr[:, :, 3] = alpha
        arr[alpha == 0, :3] = (24, 22, 24)
        return Image.fromarray(arr, mode="RGBA")

    rgb = arr[:, :, :3].astype(np.float32)
    # Sample top, left, right border strips (avoiding bottom torso cut)
    border_samples = np.concatenate(
        [
            rgb[:8, :, :].reshape(-1, 3),
            rgb[:, :8, :].reshape(-1, 3),
            rgb[:, w - 8 :, :].reshape(-1, 3),
        ],
        axis=0,
    )
    b_key = np.median(border_samples, axis=0)
    key_green_dom = float(b_key[1] - max(b_key[0], b_key[2]))

    diff = rgb - b_key[None, None, :]
    dist = np.sqrt(np.sum(diff * diff, axis=2))
    max_rb = np.maximum(rgb[:, :, 0], rgb[:, :, 2])
    green_dom = rgb[:, :, 1] - max_rb

    cand_bg = ((dist < 85.0) & (green_dom > 28.0)) | (green_dom > 55.0)
    bg_labels, _, touches_border = label_runs(cand_bg, connectivity=4)

    bg_mask = touches_border[bg_labels]
    # Pass 2: strictly enclosed high-chroma green holes (e.g., mug handle, hair-neck pockets, arm-torso gaps)
    if key_green_dom > 60.0:
        hole_labels, hole_areas, hole_border = label_runs(green_dom > 24.0, connectivity=4)
        max_hole = int(0.03 * h * w)
        for cid in range(1, len(hole_border)):
            if hole_border[cid] or hole_areas[cid] > max_hole:
                continue
            comp_mask = hole_labels == cid
            if float(np.median(green_dom[comp_mask])) > 28.0 or float(np.median(dist[comp_mask])) < 85.0:
                bg_mask |= comp_mask

    alpha_f = np.where(bg_mask, 0.0, 255.0)

    # Pass 3: narrow 4px boundary anti-aliasing & green decontamination
    near_bg = _dilate_mask(bg_mask, 4) & (~bg_mask)
    lum = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]

    fringe = near_bg & (green_dom > 18.0) & ~((lum < 75.0) & (green_dom < 45.0))
    if fringe.any():
        cov = np.clip(1.0 - (green_dom[fringe] - 12.0) / 72.0, 0.0, 1.0)
        alpha_f[fringe] = np.minimum(alpha_f[fringe], cov * 255.0)

    # Color unmixing on semi-transparent edge pixels
    semi = near_bg & (alpha_f > 0.0) & (alpha_f < 254.0)
    if semi.any():
        a = np.maximum(alpha_f[semi] / 255.0, 0.22)[:, None]
        fg_est = (rgb[semi] - (1.0 - a) * b_key[None, :]) / a
        rgb[semi] = np.clip(fg_est, 0.0, 255.0)

    # Clamp green spill on the 3px boundary band without touching interior art
    spill = near_bg & (alpha_f > 0.0)
    if spill.any():
        cap_g = np.maximum(rgb[spill, 0], rgb[spill, 2]) + 2.0
        rgb[spill, 1] = np.minimum(rgb[spill, 1], cap_g)

    alpha_u8 = np.clip(np.round(alpha_f), 0, 255).astype(np.uint8)
    alpha_u8[alpha_u8 < 10] = 0

    # Drop tiny noise specks (< 80 px at 1024x1024) while keeping hype sparkles & sweat drop
    fg_labels, fg_areas, _ = label_runs(alpha_u8 > 20, connectivity=8)
    min_speck = max(12, int(round(0.000075 * h * w)))
    tiny = fg_areas[fg_labels] < min_speck
    alpha_u8[tiny & (fg_labels > 0)] = 0

    out = np.empty((h, w, 4), dtype=np.uint8)
    out[:, :, :3] = np.clip(np.round(rgb), 0, 255).astype(np.uint8)
    out[:, :, 3] = alpha_u8
    out[alpha_u8 == 0, :3] = (24, 22, 24)
    return Image.fromarray(out, mode="RGBA")


def _main_component_metrics(rgba: Image.Image) -> tuple[float, float, float]:
    """Return (top_y, bottom_y, head_cx) from the largest opaque component."""
    arr = np.asarray(rgba)
    alpha = arr[:, :, 3]
    labels, areas, _ = label_runs(alpha > 128, connectivity=8)
    if len(areas) <= 1:
        raise RuntimeError("No opaque foreground pixels found in sprite")
    main_cid = int(np.argmax(areas[1:]) + 1)
    main_mask = labels == main_cid

    ys = np.nonzero(main_mask.any(axis=1))[0]
    top_y = float(ys[0])

    widths = main_mask.sum(axis=1)
    max_w = float(widths.max())
    solid_rows = np.nonzero(widths >= max(10.0, 0.25 * max_w))[0]
    bottom_y = float(solid_rows[-1] + 1) if len(solid_rows) else float(ys[-1] + 1)

    span = max(1.0, bottom_y - top_y)
    r0 = int(round(top_y + 0.12 * span))
    r1 = int(round(top_y + 0.42 * span))
    centers: list[float] = []
    for y in range(max(0, r0), min(main_mask.shape[0], r1 + 1)):
        xs = np.nonzero(main_mask[y])[0]
        if len(xs) >= 10:
            centers.append(0.5 * (float(xs[0]) + float(xs[-1])))
    head_cx = float(np.median(centers)) if centers else 0.5 * main_mask.shape[1]
    return top_y, bottom_y, head_cx


def _polish_256_edges(rgba: Image.Image, *, anchor_bottom: bool) -> Image.Image:
    """Clean residual sub-alpha fringe and enforce taskbar bottom anchor + corner transparency."""
    arr = np.asarray(rgba.convert("RGBA"), dtype=np.uint8).copy()
    alpha = arr[:, :, 3]
    alpha[alpha < 10] = 0

    semi = (alpha > 0) & (alpha < 252)
    if semi.any():
        max_rb = np.maximum(arr[semi, 0], arr[semi, 2]).astype(np.int16)
        arr[semi, 1] = np.minimum(arr[semi, 1].astype(np.int16), max_rb + 2).astype(np.uint8)

    if anchor_bottom:
        # Ensure no 1px alpha dip along y=255 directly below solid torso at y=254
        solid_254 = alpha[TARGET_SIZE - 2, :] >= 200
        alpha[TARGET_SIZE - 1, solid_254] = np.maximum(
            alpha[TARGET_SIZE - 1, solid_254], alpha[TARGET_SIZE - 2, solid_254]
        )
        rgb_254 = arr[TARGET_SIZE - 2, solid_254, :3]
        low_rgb = alpha[TARGET_SIZE - 1, solid_254] < 10
        if low_rgb.any():
            arr[TARGET_SIZE - 1, solid_254, :3][low_rgb] = rgb_254[low_rgb]

    # Hard-enforce transparent outer corners required by overlay click-through & tests
    for cx, cy in ((0, 0), (TARGET_SIZE - 1, 0), (0, TARGET_SIZE - 1), (TARGET_SIZE - 1, TARGET_SIZE - 1)):
        alpha[cy, cx] = 0

    arr[:, :, 3] = alpha
    arr[alpha == 0, :3] = (24, 22, 24)
    return Image.fromarray(arr, mode="RGBA")


def _render_scaled_to_256(
    clean_raw: Image.Image,
    *,
    scale: float,
    paste_x: int,
    paste_y: int,
    anchor_bottom: bool = True,
) -> Image.Image:
    rw, rh = clean_raw.size
    sw = max(1, int(round(rw * scale)))
    sh = max(1, int(round(rh * scale)))
    resized = clean_raw.resize((sw, sh), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (TARGET_SIZE, TARGET_SIZE), (24, 22, 24, 0))
    canvas.paste(resized, (paste_x, paste_y), resized)
    return _polish_256_edges(canvas, anchor_bottom=anchor_bottom)


def _find_crown_shift(
    chill_arr: np.ndarray,
    cand_arr: np.ndarray,
    *,
    search_radius: int = 4,
) -> tuple[int, int, float]:
    """Measure integer (sx, sy) and RGB MAD locking cand's upper hair crown to chill."""
    h, w, _ = chill_arr.shape
    crown = np.zeros((h, w), dtype=bool)
    crown[24:68, 82:174] = True
    crown &= chill_arr[:, :, 3] > 200

    chill_rgb = chill_arr[:, :, :3].astype(np.float32)
    cand_rgb = cand_arr[:, :, :3].astype(np.float32)
    cand_a = cand_arr[:, :, 3] > 200

    best_shift = (0, 0)
    best_mad = float("inf")
    for sy in range(-search_radius, search_radius + 1):
        for sx in range(-search_radius, search_radius + 1):
            y0b, y1b = max(0, sy), min(h, h + sy)
            x0b, x1b = max(0, sx), min(w, w + sx)
            y0c, y1c = y0b - sy, y1b - sy
            x0c, x1c = x0b - sx, x1b - sx
            m = crown[y0b:y1b, x0b:x1b] & cand_a[y0c:y1c, x0c:x1c]
            if int(m.sum()) < 250:
                continue
            mad = float(np.abs(chill_rgb[y0b:y1b, x0b:x1b][m] - cand_rgb[y0c:y1c, x0c:x1c][m]).mean())
            if mad < best_mad:
                best_mad = mad
                best_shift = (sx, sy)
    return best_shift[0], best_shift[1], best_mad


def align_poses() -> dict[str, tuple[Image.Image, TransformInfo]]:
    """Clean, scale-lock to chill, center, and bottom-anchor all 7 core poses."""
    cleaned_raw: dict[str, Image.Image] = {}
    metrics: dict[str, tuple[float, float, float]] = {}

    for pose in POSES:
        raw_path = RAW_DIR / f"{pose}.png"
        if not raw_path.is_file():
            raise FileNotFoundError(f"Missing raw pose sprite: {raw_path}")
        with Image.open(raw_path) as im:
            clean = remove_background_clean(im)
        cleaned_raw[pose] = clean
        metrics[pose] = _main_component_metrics(clean)

    chill_top, chill_bot, chill_cx = metrics["chill"]
    chill_span = max(1.0, chill_bot - chill_top)
    ref_scale = (float(TARGET_SIZE) - TARGET_CROWN_Y) / chill_span

    chill_ovr = POSE_ALIGN_OVERRIDES.get("chill", {})
    scale_ref = ref_scale * float(chill_ovr.get("scale", 1.0))
    dy_from_bot = float(TARGET_SIZE) - chill_bot * scale_ref
    dy_from_top = TARGET_CROWN_Y - chill_top * scale_ref
    paste_y_ref = int(round(max(dy_from_bot, min(dy_from_bot, dy_from_top)) + float(chill_ovr.get("dy", 0.0))))
    if chill_bot * scale_ref + paste_y_ref < float(TARGET_SIZE):
        paste_y_ref = int(np.ceil(float(TARGET_SIZE) - chill_bot * scale_ref))
    paste_x_ref = int(round((TARGET_SIZE * 0.5) - chill_cx * scale_ref + float(chill_ovr.get("dx", 0.0))))

    results: dict[str, tuple[Image.Image, TransformInfo]] = {}
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)

    chill_img = _render_scaled_to_256(
        cleaned_raw["chill"],
        scale=scale_ref,
        paste_x=paste_x_ref,
        paste_y=paste_y_ref,
        anchor_bottom=True,
    )
    chill_img.save(ASSETS_DIR / "chill.png", format="PNG")
    chill_arr = np.asarray(chill_img, dtype=np.uint8)
    results["chill"] = (
        chill_img,
        TransformInfo(
            pose="chill",
            scale=scale_ref,
            paste_x=paste_x_ref,
            paste_y=paste_y_ref,
            head_cx_256=chill_cx * scale_ref + paste_x_ref,
            top_y_256=chill_top * scale_ref + paste_y_ref,
            bottom_y_256=chill_bot * scale_ref + paste_y_ref,
        ),
    )

    for pose in POSES[1:]:
        top_y, bot_y, head_cx = metrics[pose]
        ovr = POSE_ALIGN_OVERRIDES.get(pose, {})
        scale = scale_ref * float(ovr.get("scale", 1.0))
        paste_x = int(round(paste_x_ref + float(ovr.get("dx", 0.0))))
        paste_y = int(round(paste_y_ref + float(ovr.get("dy", 0.0))))

        aligned = _render_scaled_to_256(
            cleaned_raw[pose],
            scale=scale,
            paste_x=paste_x,
            paste_y=paste_y,
            anchor_bottom=True,
        )
        sx, sy, _ = _find_crown_shift(chill_arr, np.asarray(aligned, dtype=np.uint8), search_radius=4)
        if sx != 0 or sy != 0:
            paste_x += sx
            paste_y += sy
            aligned = _render_scaled_to_256(
                cleaned_raw[pose],
                scale=scale,
                paste_x=paste_x,
                paste_y=paste_y,
                anchor_bottom=True,
            )

        out_path = ASSETS_DIR / f"{pose}.png"
        aligned.save(out_path, format="PNG")

        info = TransformInfo(
            pose=pose,
            scale=scale,
            paste_x=paste_x,
            paste_y=paste_y,
            head_cx_256=head_cx * scale + paste_x,
            top_y_256=top_y * scale + paste_y,
            bottom_y_256=bot_y * scale + paste_y,
        )
        results[pose] = (aligned, info)

    return results


def _find_best_head_shift(
    base_arr: np.ndarray,
    cand_arr: np.ndarray,
    *,
    search_radius: int = 6,
) -> tuple[int, int]:
    """Find integer (sx, sy) maximizing head/face registration outside the eye band."""
    h, w, _ = base_arr.shape
    reg_mask = np.zeros((h, w), dtype=bool)
    reg_mask[44:84, 70:186] = True
    reg_mask[134:168, 76:180] = True
    reg_mask &= (base_arr[:, :, 3] > 200) & (cand_arr[:, :, 3] > 200)

    best_shift = (0, 0)
    best_score = float("inf")
    base_rgb = base_arr[:, :, :3].astype(np.float32)
    cand_rgb = cand_arr[:, :, :3].astype(np.float32)

    for sy in range(-search_radius, search_radius + 1):
        for sx in range(-search_radius, search_radius + 1):
            y0_b = max(0, sy)
            y1_b = min(h, h + sy)
            x0_b = max(0, sx)
            x1_b = min(w, w + sx)

            y0_c = y0_b - sy
            y1_c = y1_b - sy
            x0_c = x0_b - sx
            x1_c = x1_b - sx

            m = reg_mask[y0_b:y1_b, x0_b:x1_b]
            if int(m.sum()) < 200:
                continue
            diff = np.abs(base_rgb[y0_b:y1_b, x0_b:x1_b][m] - cand_rgb[y0_c:y1_c, x0_c:x1_c][m])
            score = float(diff.mean())
            if score < best_score:
                best_score = score
                best_shift = (sx, sy)
    return best_shift


def _shift_rgba(arr: np.ndarray, sx: int, sy: int) -> np.ndarray:
    h, w, c = arr.shape
    out = np.zeros((h, w, c), dtype=arr.dtype)
    out[:, :, :3] = (24, 22, 24)
    y0_d = max(0, sy)
    y1_d = min(h, h + sy)
    x0_d = max(0, sx)
    x1_d = min(w, w + sx)
    out[y0_d:y1_d, x0_d:x1_d] = arr[y0_d - sy : y1_d - sy, x0_d - sx : x1_d - sx]
    return out


def composite_blinks(aligned: dict[str, tuple[Image.Image, TransformInfo]]) -> list[BlinkStats]:
    """Composite closed-eye blink regions onto aligned base poses with zero jitter."""
    stats_list: list[BlinkStats] = []

    # exasperated already has eyes squeezed shut -> bit-for-bit identical copy
    ex_img, _ = aligned["exasperated"]
    ex_img.save(ASSETS_DIR / "exasperated_blink.png", format="PNG")
    stats_list.append(
        BlinkStats(
            pose="exasperated",
            pct_identical=100.0,
            outside_mad=0.0,
            eye_mad=0.0,
            shift_x=0,
            shift_y=0,
            roi=(0, 0, 0, 0),
        )
    )

    for pose in BLINK_POSES:
        base_img, info = aligned[pose]
        raw_blink_path = RAW_DIR / f"{pose}_blink.png"
        if not raw_blink_path.is_file():
            raise FileNotFoundError(f"Missing raw blink sprite: {raw_blink_path}")

        with Image.open(raw_blink_path) as im:
            clean_blink = remove_background_clean(im)

        cand_img = _render_scaled_to_256(
            clean_blink,
            scale=info.scale,
            paste_x=info.paste_x,
            paste_y=info.paste_y,
            anchor_bottom=True,
        )

        base_arr = np.asarray(base_img, dtype=np.uint8)
        cand_arr = np.asarray(cand_img, dtype=np.uint8)
        sx, sy = _find_best_head_shift(base_arr, cand_arr, search_radius=6)
        shifted = _shift_rgba(cand_arr, sx, sy)

        # Determine tight eye-region bounding box
        if pose in BLINK_EYE_ROIS:
            rx0, ry0, rx1, ry1 = BLINK_EYE_ROIS[pose]
        else:
            sx0, sy0, sx1, sy1 = 76, 84, 180, 134
            win_base = base_arr[sy0:sy1, sx0:sx1, :3].astype(np.int16)
            win_cand = shifted[sy0:sy1, sx0:sx1, :3].astype(np.int16)
            l1 = np.abs(win_base - win_cand).mean(axis=2)
            opaque_win = (base_arr[sy0:sy1, sx0:sx1, 3] > 200) & (shifted[sy0:sy1, sx0:sx1, 3] > 200)
            changed = (l1 > 18.0) & opaque_win
            comp_lbls, comp_areas, _ = label_runs(changed, connectivity=8)
            valid_cids = [cid for cid in range(1, len(comp_areas)) if comp_areas[cid] >= 6]
            if valid_cids:
                keep = np.isin(comp_lbls, valid_cids)
                ys, xs = np.nonzero(keep)
                rx0 = max(68, sx0 + int(xs.min()) - 6)
                rx1 = min(188, sx0 + int(xs.max()) + 7)
                ry0 = max(78, sy0 + int(ys.min()) - 5)
                ry1 = min(142, sy0 + int(ys.max()) + 6)
            else:
                rx0, ry0, rx1, ry1 = 82, 92, 174, 128

        # Build hard eye box mask clamped to solid interior pixels, then feather strictly inside
        box_mask = np.zeros((TARGET_SIZE, TARGET_SIZE), dtype=np.uint8)
        box_mask[ry0:ry1, rx0:rx1] = 255
        # Erode slightly before blur so feathered halo stays strictly inside [rx0:rx1, ry0:ry1]
        inner = Image.fromarray(box_mask, mode="L").filter(ImageFilter.MinFilter(5))
        feathered = np.asarray(inner.filter(ImageFilter.GaussianBlur(radius=2.0)), dtype=np.float32) / 255.0
        feathered *= (base_arr[:, :, 3] > 200) & (shifted[:, :, 3] > 200)
        feathered[feathered < 0.02] = 0.0

        # Match local lighting across a 3px ring immediately outside the feathered mask
        active = feathered > 0.0
        ring = _dilate_mask(active, 3) & (~active) & (base_arr[:, :, 3] > 200) & (shifted[:, :, 3] > 200)
        shifted_f = shifted[:, :, :3].astype(np.float32)
        base_f = base_arr[:, :, :3].astype(np.float32)
        if int(ring.sum()) >= 20:
            tone_delta = base_f[ring].mean(axis=0) - shifted_f[ring].mean(axis=0)
            tone_delta = np.clip(tone_delta, -14.0, 14.0)
            shifted_f = np.clip(shifted_f + tone_delta[None, None, :], 0.0, 255.0)

        out_arr = base_arr.copy()
        blend = feathered[:, :, None]
        comp_rgb = np.clip(np.round(base_f * (1.0 - blend) + shifted_f * blend), 0, 255).astype(np.uint8)
        out_arr[active, :3] = comp_rgb[active]

        Image.fromarray(out_arr, mode="RGBA").save(ASSETS_DIR / f"{pose}_blink.png", format="PNG")

        # Compute quantitative pixel-lock metrics
        identical_pixels = np.all(out_arr == base_arr, axis=2)
        pct_identical = float(identical_pixels.mean() * 100.0)
        outside = ~active
        outside_mad = float(np.abs(out_arr[outside].astype(np.float32) - base_arr[outside].astype(np.float32)).mean())
        eye_mad = float(np.abs(out_arr[active, :3].astype(np.float32) - base_arr[active, :3].astype(np.float32)).mean()) if active.any() else 0.0

        assert outside_mad < 1.0, f"{pose}_blink outside_mad={outside_mad:.3f} >= 1.0"
        assert pct_identical >= 95.0, f"{pose}_blink pct_identical={pct_identical:.2f}% < 95%"
        assert eye_mad > 2.5, f"{pose}_blink eye_mad={eye_mad:.2f} <= 2.5 (blink not visible)"

        stats_list.append(
            BlinkStats(
                pose=pose,
                pct_identical=pct_identical,
                outside_mad=outside_mad,
                eye_mad=eye_mad,
                shift_x=sx,
                shift_y=sy,
                roi=(rx0, ry0, rx1, ry1),
            )
        )

    return stats_list


def render_procedural_rsi_wrench(
    *,
    slot: tuple[int, int, int, int] = PROP_SLOTS["rsi_wrench"],
    supersample: int = 4,
) -> Image.Image:
    """Procedurally render a 4x-supersampled anti-aliased rsi_wrench 256x256 RGBA prop."""
    scale = max(2, int(supersample))
    canvas_hi = TARGET_SIZE * scale
    img = Image.new("RGBA", (canvas_hi, canvas_hi), (24, 22, 24, 0))

    sx0, sy0, sx1, sy1 = slot
    slot_w = max(8, sx1 - sx0)
    slot_h = max(8, sy1 - sy0)

    # Render wrench in local centered supersampled space, then rotate and place into slot.
    local_sz = max(slot_w, slot_h) * scale
    local = Image.new("RGBA", (local_sz, local_sz), (0, 0, 0, 0))
    draw = ImageDraw.Draw(local)

    cx = local_sz * 0.5
    cy = local_sz * 0.5
    u = local_sz / 100.0  # normalized unit in local supersampled canvas

    outline = (26, 24, 30, 255)
    steel_dark = (128, 138, 156, 255)
    steel_mid = (192, 202, 218, 255)
    steel_hi = (234, 242, 252, 255)
    amber_grip = (226, 148, 72, 255)
    amber_dark = (168, 96, 36, 255)

    # Horizontal wrench along x from -30u to +30u, then rotated -42 deg
    # Shaft
    shaft_x0, shaft_x1 = cx - 22.0 * u, cx + 21.0 * u
    shaft_half_h = 5.4 * u
    out_pad = 2.6 * u

    draw.rounded_rectangle(
        (shaft_x0 - out_pad, cy - shaft_half_h - out_pad, shaft_x1 + out_pad, cy + shaft_half_h + out_pad),
        radius=4.0 * u,
        fill=outline,
    )
    # Left box-end head outer
    box_cx, box_cy = cx - 24.0 * u, cy
    box_r = 10.2 * u
    draw.ellipse(
        (box_cx - box_r - out_pad, box_cy - box_r - out_pad, box_cx + box_r + out_pad, box_cy + box_r + out_pad),
        fill=outline,
    )
    # Right open-end jaw outer
    jaw_cx, jaw_cy = cx + 23.5 * u, cy
    jaw_r = 12.2 * u
    draw.ellipse(
        (jaw_cx - jaw_r - out_pad, jaw_cy - jaw_r - out_pad, jaw_cx + jaw_r + out_pad, jaw_cy + jaw_r + out_pad),
        fill=outline,
    )

    # Steel fill
    draw.rounded_rectangle(
        (shaft_x0, cy - shaft_half_h, shaft_x1, cy + shaft_half_h),
        radius=3.0 * u,
        fill=steel_mid,
    )
    draw.ellipse(
        (box_cx - box_r, box_cy - box_r, box_cx + box_r, box_cy + box_r),
        fill=steel_mid,
    )
    draw.ellipse(
        (jaw_cx - jaw_r, jaw_cy - jaw_r, jaw_cx + jaw_r, jaw_cy + jaw_r),
        fill=steel_mid,
    )

    # Subtle lower bevel shadow & upper highlight on shaft
    draw.rounded_rectangle(
        (shaft_x0 + 1.5 * u, cy + 1.2 * u, shaft_x1 - 1.5 * u, cy + shaft_half_h - 0.8 * u),
        radius=1.5 * u,
        fill=steel_dark,
    )
    draw.rounded_rectangle(
        (shaft_x0 + 2.0 * u, cy - shaft_half_h + 1.1 * u, shaft_x1 - 2.0 * u, cy - 1.4 * u),
        radius=1.4 * u,
        fill=steel_hi,
    )

    # Warm amber RSI collar/grip on middle of shaft
    grip_x0, grip_x1 = cx - 9.5 * u, cx + 8.5 * u
    draw.rounded_rectangle(
        (grip_x0, cy - shaft_half_h - 0.6 * u, grip_x1, cy + shaft_half_h + 0.6 * u),
        radius=2.6 * u,
        fill=amber_grip,
        outline=outline,
        width=max(2, int(round(1.6 * u))),
    )
    draw.rounded_rectangle(
        (grip_x0 + 2.0 * u, cy + 0.8 * u, grip_x1 - 2.0 * u, cy + shaft_half_h - 0.6 * u),
        radius=1.2 * u,
        fill=amber_dark,
    )

    # Cutouts (jaw opening + box-end ring hole) via alpha mask subtraction
    cut_mask = Image.new("L", (local_sz, local_sz), 0)
    cut_draw = ImageDraw.Draw(cut_mask)
    # Box-end hex/circle hole
    hole_r = 4.6 * u
    cut_draw.ellipse(
        (box_cx - hole_r, box_cy - hole_r, box_cx + hole_r, box_cy + hole_r),
        fill=255,
    )
    # Open-end jaw slot opening facing +x (slightly tilted -12 deg inside local frame)
    jaw_slot_pts = [
        (jaw_cx + 1.0 * u, jaw_cy - 5.2 * u),
        (jaw_cx + jaw_r + out_pad + 3.0 * u, jaw_cy - 6.0 * u),
        (jaw_cx + jaw_r + out_pad + 3.0 * u, jaw_cy + 6.0 * u),
        (jaw_cx + 1.0 * u, jaw_cy + 5.2 * u),
        (jaw_cx - 2.2 * u, jaw_cy),
    ]
    cut_draw.polygon(jaw_slot_pts, fill=255)

    # Outline inside the cutouts before clearing interior
    draw.ellipse(
        (box_cx - hole_r - 1.6 * u, box_cy - hole_r - 1.6 * u, box_cx + hole_r + 1.6 * u, box_cy + hole_r + 1.6 * u),
        outline=outline,
        width=max(2, int(round(2.0 * u))),
    )
    draw.line(
        [
            (jaw_cx + jaw_r + 1.0 * u, jaw_cy - 5.4 * u),
            (jaw_cx + 1.0 * u, jaw_cy - 5.0 * u),
            (jaw_cx - 2.2 * u, jaw_cy),
            (jaw_cx + 1.0 * u, jaw_cy + 5.0 * u),
            (jaw_cx + jaw_r + 1.0 * u, jaw_cy + 5.4 * u),
        ],
        fill=outline,
        width=max(2, int(round(2.2 * u))),
        joint="curve",
    )

    local_arr = np.asarray(local, dtype=np.uint8).copy()
    cut_arr = np.asarray(cut_mask, dtype=np.uint8) > 127
    local_arr[cut_arr, 3] = 0
    local = Image.fromarray(local_arr, mode="RGBA")

    rotated = local.rotate(42.0, resample=Image.Resampling.BICUBIC, expand=True)
    # Trim transparent bounds and fit cleanly into 4x slot
    r_arr = np.asarray(rotated)
    ys, xs = np.nonzero(r_arr[:, :, 3] > 15)
    if len(xs) == 0:
        raise RuntimeError("Procedural rsi_wrench rendered empty")
    trimmed = rotated.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))

    slot_w_hi = slot_w * scale
    slot_h_hi = slot_h * scale
    tw, th = trimmed.size
    fit = min((slot_w_hi - 4 * scale) / tw, (slot_h_hi - 4 * scale) / th)
    nw = max(1, int(round(tw * fit)))
    nh = max(1, int(round(th * fit)))
    fitted = trimmed.resize((nw, nh), Image.Resampling.LANCZOS)

    px_hi = sx0 * scale + (slot_w_hi - nw) // 2
    py_hi = sy0 * scale + (slot_h_hi - nh) // 2
    canvas_hi_img = canvas_hi
    img.paste(fitted, (px_hi, py_hi), fitted)
    down = img.resize((TARGET_SIZE, TARGET_SIZE), Image.Resampling.LANCZOS)
    return _polish_256_edges(down, anchor_bottom=False)


def compile_kiri_rig(
    rig_dir: Path = KIRI_RIG_DIR,
    manifest_path: Path | None = None,
) -> dict[str, Any] | None:
    """Compile optional assets/kiri/<pose>/{base,eyes_*,mouth_*}.png + props/*.png into manifest.json.

    Returns None without writing manifest.json when no authored multi-layer pose assets exist,
    keeping Portrait-First ui/assets/{pose}.png primary.
    """
    if not rig_dir.is_dir():
        return None

    poses_manifest: dict[str, Any] = {}
    for pose in POSES:
        pose_dir = rig_dir / pose
        if not pose_dir.is_dir():
            continue
        base_file = pose_dir / "base.png"
        if not base_file.is_file():
            continue

        layers: list[dict[str, Any]] = []
        eyes: dict[str, str] = {}
        mouths: dict[str, str] = {}

        if (pose_dir / "hair_back.png").is_file():
            layers.append({"name": "hair_back", "path": f"{pose}/hair_back.png", "z": 0})
        layers.append({"name": "base", "path": f"{pose}/base.png", "z": 10})

        for p in sorted(pose_dir.glob("eyes_*.png")):
            key = p.stem[len("eyes_") :]
            rel = f"{pose}/{p.name}"
            eyes[key] = rel
        if eyes:
            default_eye = eyes.get("open") or next(iter(eyes.values()))
            layers.append({"name": "eyes", "path": default_eye, "variants": eyes, "z": 20})

        for p in sorted(pose_dir.glob("mouth_*.png")):
            key = p.stem[len("mouth_") :]
            rel = f"{pose}/{p.name}"
            mouths[key] = rel
        if mouths:
            default_mouth = mouths.get("neutral") or next(iter(mouths.values()))
            layers.append({"name": "mouth", "path": default_mouth, "variants": mouths, "z": 30})

        if (pose_dir / "hair_front.png").is_file():
            layers.append({"name": "hair_front", "path": f"{pose}/hair_front.png", "z": 40})

        poses_manifest[pose] = {
            "base": f"{pose}/base.png",
            "eyes": eyes,
            "mouths": mouths,
            "layers": layers,
        }

    if not poses_manifest:
        return None

    props_manifest: dict[str, Any] = {}
    rig_props_dir = rig_dir / "props"
    if rig_props_dir.is_dir():
        for prop in PROPS:
            p_path = rig_props_dir / f"{prop}.png"
            if p_path.is_file():
                props_manifest[prop] = {
                    "path": f"props/{prop}.png",
                    "slot": list(PROP_SLOTS[prop]),
                }

    manifest: dict[str, Any] = {
        "version": 2,
        "design_size": TARGET_SIZE,
        "fallback": "ui/assets",
        "poses": poses_manifest,
        "props": props_manifest,
    }
    out_path = manifest_path if manifest_path is not None else (rig_dir / "manifest.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def process_props() -> dict[str, Image.Image]:
    """Clean, trim, and place all props into aligned 256x256 RGBA overlays."""
    PROPS_DIR.mkdir(parents=True, exist_ok=True)
    out_props: dict[str, Image.Image] = {}

    for prop in PROPS:
        raw_path = RAW_PROPS_DIR / f"{prop}.png"
        if not raw_path.is_file():
            if prop == "rsi_wrench":
                polished = render_procedural_rsi_wrench(slot=PROP_SLOTS[prop], supersample=4)
                polished.save(PROPS_DIR / f"{prop}.png", format="PNG")
                out_props[prop] = polished
                continue
            raise FileNotFoundError(f"Missing raw prop sprite: {raw_path}")
        with Image.open(raw_path) as im:
            clean = remove_background_clean(im)

        arr = np.asarray(clean)
        ys, xs = np.nonzero(arr[:, :, 3] > 15)
        if len(xs) == 0:
            raise RuntimeError(f"Prop {prop} became completely transparent after chroma removal")
        x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
        trimmed = clean.crop((x0, y0, x1, y1))

        sx0, sy0, sx1, sy1 = PROP_SLOTS[prop]
        slot_w = sx1 - sx0
        slot_h = sy1 - sy0
        tw, th = trimmed.size
        fit_scale = min(slot_w / tw, slot_h / th)
        nw = max(1, int(round(tw * fit_scale)))
        nh = max(1, int(round(th * fit_scale)))
        resized = trimmed.resize((nw, nh), Image.Resampling.LANCZOS)

        px = sx0 + (slot_w - nw) // 2
        py = sy0 + (slot_h - nh) // 2
        canvas = Image.new("RGBA", (TARGET_SIZE, TARGET_SIZE), (24, 22, 24, 0))
        canvas.paste(resized, (px, py), resized)
        polished = _polish_256_edges(canvas, anchor_bottom=False)
        polished.save(PROPS_DIR / f"{prop}.png", format="PNG")
        out_props[prop] = polished

    return out_props


def generate_qc_sheet(
    aligned: dict[str, tuple[Image.Image, TransformInfo]],
    blink_stats: list[BlinkStats],
    props: dict[str, Image.Image],
) -> Path:
    """Render dark-mode (#181818) visual QC sheet with guides, blink stats, props, and 128px/tray previews."""
    cols = len(POSES)
    pad = 16
    cell = TARGET_SIZE
    label_h = 34
    sheet_w = pad + cols * (cell + pad)
    row1_y = 48
    row2_y = row1_y + cell + label_h + 20
    row3_y = row2_y + cell + label_h + 20
    row4_y = row3_y + cell + label_h + 26
    logical_preview = 156
    sheet_h = row4_y + logical_preview + 52

    sheet = Image.new("RGBA", (sheet_w, sheet_h), (24, 24, 24, 255))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    draw.text((pad, 14), "Anime Roommate Sprite QC Sheet (#181818 Windows 11 Dark Mode)", fill=(235, 235, 240, 255), font=font)
    stats_by_pose = {s.pose: s for s in blink_stats}

    # Estimate shared eye-line from chill
    eye_guide_y = int(round(aligned["chill"][1].top_y_256 + 0.34 * (aligned["chill"][1].bottom_y_256 - aligned["chill"][1].top_y_256)))
    crown_guide_y = int(round(TARGET_CROWN_Y))

    def _draw_guides(x0: int, y0: int) -> None:
        # Crown guide, eye-line, vertical center (x=128), taskbar line (y=255)
        draw.line([(x0, y0 + crown_guide_y), (x0 + cell - 1, y0 + crown_guide_y)], fill=(90, 140, 220, 120), width=1)
        draw.line([(x0, y0 + eye_guide_y), (x0 + cell - 1, y0 + eye_guide_y)], fill=(224, 169, 72, 130), width=1)
        draw.line([(x0 + 128, y0), (x0 + 128, y0 + cell - 1)], fill=(120, 120, 135, 90), width=1)
        draw.line([(x0, y0 + cell - 1), (x0 + cell - 1, y0 + cell - 1)], fill=(95, 210, 140, 200), width=1)

    # Row 1: 7 core poses
    for idx, pose in enumerate(POSES):
        x0 = pad + idx * (cell + pad)
        img, info = aligned[pose]
        sheet.alpha_composite(img, (x0, row1_y))
        _draw_guides(x0, row1_y)
        draw.text(
            (x0, row1_y + cell + 6),
            f"{pose} | cx={info.head_cx_256:.1f} top={info.top_y_256:.0f}",
            fill=(220, 224, 232, 255),
            font=font,
        )

    # Row 2: 7 blink frames + metrics
    for idx, pose in enumerate(POSES):
        x0 = pad + idx * (cell + pad)
        with Image.open(ASSETS_DIR / f"{pose}_blink.png") as b_img:
            sheet.alpha_composite(b_img.convert("RGBA"), (x0, row2_y))
        _draw_guides(x0, row2_y)
        st = stats_by_pose[pose]
        if st.roi != (0, 0, 0, 0):
            rx0, ry0, rx1, ry1 = st.roi
            draw.rectangle([(x0 + rx0, row2_y + ry0), (x0 + rx1, row2_y + ry1)], outline=(230, 160, 70, 150), width=1)
        draw.text(
            (x0, row2_y + cell + 6),
            f"{pose}_blink | eq={st.pct_identical:.1f}% out={st.outside_mad:.2f} eye={st.eye_mad:.1f}",
            fill=(205, 225, 210, 255),
            font=font,
        )

    # Row 3: Contextual prop overlay composites
    prop_combos: list[tuple[str, str, tuple[str, ...]]] = [
        ("chill + coffee", "chill", ("coffee",)),
        ("chill + notebook", "chill", ("notebook",)),
        ("chill + zzz", "chill", ("zzz",)),
        ("chill + music", "chill", ("headphones",)),
        ("chill + all props", "chill", ("headphones", "coffee", "notebook", "zzz", "rsi_wrench")),
        ("sleepy + zzz", "sleepy", ("zzz",)),
        ("copilot + wrench + note", "copilot", ("rsi_wrench", "notebook")),
    ]
    for idx, (label, base_pose, combo) in enumerate(prop_combos):
        x0 = pad + idx * (cell + pad)
        sheet.alpha_composite(aligned[base_pose][0], (x0, row3_y))
        for p_name in combo:
            sheet.alpha_composite(props[p_name], (x0, row3_y))
        _draw_guides(x0, row3_y)
        draw.text((x0, row3_y + cell + 6), label, fill=(220, 224, 232, 255), font=font)

    # Row 4: 1:1 156x156 logical previews on simulated Win11 taskbar + 64x64 / 32x32 tray icons
    draw.text((pad, row4_y - 18), "1:1 Logical 156x156 Previews (on #1F1F1F Win11 Taskbar) & Tray Icons (64x64 / 32x32)", fill=(185, 192, 205, 255), font=font)
    stride = logical_preview + 16
    taskbar_y = row4_y + logical_preview
    draw.rectangle([(pad, taskbar_y), (pad + 7 * stride, taskbar_y + 28)], fill=(31, 31, 31, 255))
    draw.line([(pad, taskbar_y), (pad + 7 * stride, taskbar_y)], fill=(65, 65, 72, 255), width=1)
    for idx, pose in enumerate(POSES):
        x0 = pad + idx * stride
        small = aligned[pose][0].resize((logical_preview, logical_preview), Image.Resampling.LANCZOS)
        sheet.alpha_composite(small, (x0, row4_y))
        draw.text((x0 + 4, taskbar_y + 8), pose, fill=(210, 215, 224, 255), font=font)

    tray_x = pad + 7 * stride + 24
    chill_img = aligned["chill"][0]
    for sz in (64, 32):
        icon = chill_img.resize((sz, sz), Image.Resampling.LANCZOS)
        draw.rectangle([(tray_x - 2, row4_y + 34), (tray_x + sz + 2, row4_y + 38 + sz)], outline=(75, 78, 86, 255), width=1)
        sheet.alpha_composite(icon, (tray_x, row4_y + 36))
        draw.text((tray_x, row4_y + 42 + sz), f"tray {sz}px", fill=(200, 205, 215, 255), font=font)
        tray_x += sz + 24

    QC_SHEET_PATH.parent.mkdir(parents=True, exist_ok=True)
    sheet.convert("RGB").save(QC_SHEET_PATH, format="PNG")
    return QC_SHEET_PATH


def remove_background_dynamic(img: Image.Image) -> Image.Image:
    """Remove flat chroma background (green, magenta, or neutral) using flood-fill + despill."""
    rgba = img.convert("RGBA")
    arr = np.asarray(rgba, dtype=np.uint8).copy()
    h, w, _ = arr.shape
    if h < 16 or w < 16:
        return rgba

    corner_alphas = [int(arr[0, 0, 3]), int(arr[0, w - 1, 3]), int(arr[h - 1, 0, 3]), int(arr[h - 1, w - 1, 3])]
    transparent_ratio = float((arr[:, :, 3] < 10).mean())
    if all(a == 0 for a in corner_alphas) and transparent_ratio > 0.15:
        alpha = arr[:, :, 3]
        alpha[alpha < 10] = 0
        arr[:, :, 3] = alpha
        arr[alpha == 0, :3] = (24, 22, 24)
        return Image.fromarray(arr, mode="RGBA")

    rgb = arr[:, :, :3].astype(np.float32)
    border_samples = np.concatenate(
        [
            rgb[:8, :, :].reshape(-1, 3),
            rgb[h - 8 :, :, :].reshape(-1, 3),
            rgb[:, :8, :].reshape(-1, 3),
            rgb[:, w - 8 :, :].reshape(-1, 3),
        ],
        axis=0,
    )
    b_key = np.median(border_samples, axis=0)
    green_key_dom = float(b_key[1] - max(b_key[0], b_key[2]))
    mag_key_dom = float(min(b_key[0], b_key[2]) - b_key[1])

    if green_key_dom > 40.0:
        return remove_background_clean(img)

    diff = rgb - b_key[None, None, :]
    dist = np.sqrt(np.sum(diff * diff, axis=2))
    if mag_key_dom > 40.0:
        mag_dom = np.minimum(rgb[:, :, 0], rgb[:, :, 2]) - rgb[:, :, 1]
        cand_bg = ((dist < 85.0) & (mag_dom > 25.0)) | (mag_dom > 55.0)
    else:
        cand_bg = dist < 38.0

    bg_labels, _, touches_border = label_runs(cand_bg, connectivity=4)
    bg_mask = touches_border[bg_labels]

    # Enclosed background pockets matching b_key closely
    hole_labels, _, hole_border = label_runs(dist < 42.0, connectivity=4)
    for cid in range(1, len(hole_border)):
        if not hole_border[cid]:
            comp_mask = hole_labels == cid
            if float(np.median(dist[comp_mask])) < 32.0:
                bg_mask |= comp_mask

    alpha_f = np.where(bg_mask, 0.0, 255.0)
    near_bg = _dilate_mask(bg_mask, 3) & (~bg_mask)
    if mag_key_dom > 40.0:
        mag_dom = np.minimum(rgb[:, :, 0], rgb[:, :, 2]) - rgb[:, :, 1]
        fringe = near_bg & (mag_dom > 18.0)
        if fringe.any():
            cov = np.clip(1.0 - (mag_dom[fringe] - 12.0) / 70.0, 0.0, 1.0)
            alpha_f[fringe] = np.minimum(alpha_f[fringe], cov * 255.0)
    else:
        fringe = near_bg & (dist < 48.0)
        if fringe.any():
            cov = np.clip((dist[fringe] - 14.0) / 34.0, 0.0, 1.0)
            alpha_f[fringe] = np.minimum(alpha_f[fringe], cov * 255.0)

    alpha_u8 = np.clip(np.round(alpha_f), 0, 255).astype(np.uint8)
    alpha_u8[alpha_u8 < 10] = 0
    fg_labels, fg_areas, _ = label_runs(alpha_u8 > 20, connectivity=8)
    min_speck = max(12, int(round(0.00005 * h * w)))
    tiny = fg_areas[fg_labels] < min_speck
    alpha_u8[tiny & (fg_labels > 0)] = 0

    out = np.empty((h, w, 4), dtype=np.uint8)
    out[:, :, :3] = np.clip(np.round(rgb), 0, 255).astype(np.uint8)
    out[:, :, 3] = alpha_u8
    out[alpha_u8 == 0, :3] = (24, 22, 24)
    return Image.fromarray(out, mode="RGBA")


def slice_sprite_sheet(
    clean_rgba: Image.Image,
    *,
    expected_cols: int,
    expected_rows: int = 1,
) -> list[Image.Image]:
    """Split a cleaned RGBA sprite sheet into (expected_rows * expected_cols) cells via alpha valleys."""
    arr = np.asarray(clean_rgba)
    opaque = arr[:, :, 3] > 25
    ys_all, xs_all = np.nonzero(opaque)
    if len(xs_all) > 0 and len(ys_all) > 0:
        sx0, sy0, sx1, sy1 = int(xs_all.min()), int(ys_all.min()), int(xs_all.max()) + 1, int(ys_all.max()) + 1
        pad_x = max(2, int(round((sx1 - sx0) * 0.02)))
        pad_y = max(2, int(round((sy1 - sy0) * 0.02)))
        bx0 = max(0, sx0 - pad_x)
        by0 = max(0, sy0 - pad_y)
        bx1 = min(arr.shape[1], sx1 + pad_x)
        by1 = min(arr.shape[0], sy1 + pad_y)
        clean_rgba = clean_rgba.crop((bx0, by0, bx1, by1))
        arr = np.asarray(clean_rgba)
        opaque = arr[:, :, 3] > 25

    h, w, _ = arr.shape
    row_cuts = [0]
    for r in range(1, expected_rows):
        ideal = int(round(r * h / expected_rows))
        search = max(4, int(round(0.25 * (h / expected_rows))))
        y0, y1 = max(1, ideal - search), min(h - 1, ideal + search)
        row_counts = opaque[y0:y1, :].sum(axis=1)
        cut_y = y0 + int(np.argmin(row_counts))
        row_cuts.append(cut_y)
    row_cuts.append(h)

    cells: list[Image.Image] = []
    for r in range(expected_rows):
        ry0, ry1 = row_cuts[r], row_cuts[r + 1]
        row_opaque = opaque[ry0:ry1, :]
        col_cuts = [0]
        for c in range(1, expected_cols):
            ideal = int(round(c * w / expected_cols))
            search = max(4, int(round(0.28 * (w / expected_cols))))
            x0, x1 = max(1, ideal - search), min(w - 1, ideal + search)
            col_counts = row_opaque[:, x0:x1].sum(axis=0)
            cut_x = x0 + int(np.argmin(col_counts))
            col_cuts.append(cut_x)
        col_cuts.append(w)
        for c in range(expected_cols):
            cx0, cx1 = col_cuts[c], col_cuts[c + 1]
            cells.append(clean_rgba.crop((cx0, ry0, cx1, ry1)))
    return cells


def _polish_rect_edges(rgba: Image.Image) -> Image.Image:
    arr = np.asarray(rgba.convert("RGBA"), dtype=np.uint8).copy()
    h, w, _ = arr.shape
    alpha = arr[:, :, 3]
    alpha[alpha < 10] = 0
    r16 = arr[:, :, 0].astype(np.int16)
    g16 = arr[:, :, 1].astype(np.int16)
    b16 = arr[:, :, 2].astype(np.int16)
    max_rb = np.maximum(r16, b16)
    green_dom = g16 - max_rb
    # Clean semi-transparent edge spill and any residual chroma-green tint on sprites
    semi = (alpha > 0) & (alpha < 252)
    spill = (alpha > 0) & (semi | (green_dom > 20))
    if spill.any():
        arr[spill, 1] = np.minimum(g16[spill], max_rb[spill] + 2).astype(np.uint8)
    for cx, cy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
        alpha[cy, cx] = 0
    arr[:, :, 3] = alpha
    arr[alpha == 0, :3] = (24, 22, 24)
    return Image.fromarray(arr, mode="RGBA")


def normalize_full_body_frame(
    clean_rgba: Image.Image,
    *,
    target_w: int = FULL_BODY_W,
    target_h: int = FULL_BODY_H,
    bottom_y: int = FULL_BODY_BOTTOM_Y,
    target_fig_h: int = FULL_BODY_TARGET_H,
    ref_scale: float | None = None,
) -> tuple[Image.Image, float, tuple[int, int, int, int], float]:
    """Trim, scale, head-center, and foot-anchor a full-body sprite onto target_w x target_h."""
    arr = np.asarray(clean_rgba)
    alpha = arr[:, :, 3]
    labels, areas, _ = label_runs(alpha > 40, connectivity=8)
    if len(areas) <= 1:
        raise RuntimeError("No opaque foreground found in full-body frame")
    main_cid = int(np.argmax(areas[1:]) + 1)
    main_mask = labels == main_cid
    mys, mxs = np.nonzero(main_mask)
    my0, my1 = int(mys.min()), int(mys.max()) + 1
    mx0, mx1 = int(mxs.min()), int(mxs.max()) + 1
    fig_h = max(1, my1 - my0)

    # Compute center of mass strictly in the upper crown/head band (0.06..0.18 of fig_h)
    r0 = my0 + int(round(0.06 * fig_h))
    r1 = my0 + int(round(0.18 * fig_h))
    cx_list: list[float] = []
    for y in range(r0, min(my1, r1 + 1)):
        xs = np.nonzero(main_mask[y])[0]
        if len(xs) >= 8:
            cx_list.append(0.5 * (float(xs[0]) + float(xs[-1])))
    head_cx = float(np.median(cx_list)) if cx_list else 0.5 * (mx0 + mx1)

    # Expand crop to include small detached sparkles/props near the main figure
    all_ys, all_xs = np.nonzero(alpha > 40)
    bx0, by0, bx1, by1 = int(all_xs.min()), int(all_ys.min()), int(all_xs.max()) + 1, int(all_ys.max()) + 1
    cropped = clean_rgba.crop((bx0, by0, bx1, by1))

    scale = float(ref_scale) if ref_scale is not None else float(target_fig_h) / float(fig_h)
    max_w_scale = (float(target_w) - 16.0) / float(max(1, bx1 - bx0))
    max_h_scale = (float(bottom_y) - 10.0) / float(max(1, by1 - by0))
    eff_scale = min(scale, max_w_scale, max_h_scale)

    nw = max(1, int(round((bx1 - bx0) * eff_scale)))
    nh = max(1, int(round((by1 - by0) * eff_scale)))
    resized = cropped.resize((nw, nh), Image.Resampling.LANCZOS)

    rel_head_cx = (head_cx - bx0) * eff_scale
    rel_bottom = (my1 - by0) * eff_scale
    paste_x = int(round((target_w * 0.5) - rel_head_cx))
    paste_x = max(2, min(target_w - nw - 2, paste_x))
    paste_y = int(round(float(bottom_y) - rel_bottom))
    paste_y = max(2, min(target_h - nh - 2, paste_y))

    canvas = Image.new("RGBA", (target_w, target_h), (24, 22, 24, 0))
    canvas.paste(resized, (paste_x, paste_y), resized)
    polished = _polish_rect_edges(canvas)

    fig_bbox = (
        max(0, int(round(paste_x + (mx0 - bx0) * eff_scale))),
        max(0, int(round(paste_y + (my0 - by0) * eff_scale))),
        min(target_w, int(round(paste_x + (mx1 - bx0) * eff_scale))),
        min(target_h, int(round(paste_y + (my1 - by0) * eff_scale))),
    )
    head_cx_final = float(paste_x + rel_head_cx)
    return polished, eff_scale, fig_bbox, head_cx_final


def synthesize_fullbody_blink(
    pose_img: Image.Image,
    pose: str,
    fig_bbox: tuple[int, int, int, int],
    *,
    head_cx: float | None = None,
) -> Image.Image:
    """Create a clean zero-jitter closed-eye blink frame from a full-body pose."""
    if pose in ("exasperated", "grounded"):
        return pose_img.copy()
    arr = np.asarray(pose_img.convert("RGBA"), dtype=np.uint8)
    h, w, _ = arr.shape
    fx0, fy0, fx1, fy1 = fig_bbox
    f_h = max(40, fy1 - fy0)
    guess_cx = int(round(head_cx)) if head_cx is not None else ((fx0 + fx1) // 2)
    guess_cx = max(24, min(w - 24, guess_cx))

    # Locate tight facial skin oval (top 5%..21% of figure, +-22px) and stop before neck/chest
    hy0 = max(4, fy0 + int(round(0.05 * f_h)))
    hy1 = min(h - 4, fy0 + int(round(0.21 * f_h)))
    hx0 = max(4, guess_cx - 22)
    hx1 = min(w - 4, guess_cx + 22)
    head_patch = arr[hy0:hy1, hx0:hx1]
    hp_rgb = head_patch[:, :, :3].astype(np.float32)
    hp_lum = 0.299 * hp_rgb[:, :, 0] + 0.587 * hp_rgb[:, :, 1] + 0.114 * hp_rgb[:, :, 2]
    skin_mask = (
        (head_patch[:, :, 3] > 210)
        & (hp_lum >= 150.0)
        & (hp_lum <= 242.0)
        & ((hp_rgb[:, :, 0] - hp_rgb[:, :, 2]) >= 8.0)
        & ((hp_rgb[:, :, 0] - hp_rgb[:, :, 1]) >= 2.0)
    )
    if int(skin_mask.sum()) >= 40:
        sy_idx, sx_idx = np.nonzero(skin_mask)
        cx = int(round(hx0 + float(np.median(sx_idx))))
        # Re-extract skin mask centered tightly on face center and clip at neck narrowing (< 13 px skin width)
        cx = max(20, min(w - 20, cx))
        fx_a, fx_b = max(4, cx - 20), min(w - 4, cx + 21)
        f_patch = arr[hy0:hy1, fx_a:fx_b]
        f_rgb = f_patch[:, :, :3].astype(np.float32)
        f_lum = 0.299 * f_rgb[:, :, 0] + 0.587 * f_rgb[:, :, 1] + 0.114 * f_rgb[:, :, 2]
        f_skin = (
            (f_patch[:, :, 3] > 210)
            & (f_lum >= 150.0)
            & (f_lum <= 242.0)
            & ((f_rgb[:, :, 0] - f_rgb[:, :, 2]) >= 8.0)
            & ((f_rgb[:, :, 0] - f_rgb[:, :, 1]) >= 2.0)
        )
        # Include eye pixels inside face span when computing continuous row width
        row_has_face = np.zeros(hy1 - hy0, dtype=bool)
        for ry in range(hy1 - hy0):
            xs_r = np.nonzero(f_skin[ry])[0]
            if len(xs_r) >= 8 and (int(xs_r.max()) - int(xs_r.min()) + 1) >= 16:
                row_has_face[ry] = True
        face_r_idx = np.nonzero(row_has_face)[0]
        if len(face_r_idx) >= 10:
            # Take largest contiguous run of wide face rows (separates face oval from exposed collar/chest)
            splits = np.where(np.diff(face_r_idx) > 2)[0]
            groups = np.split(face_r_idx, splits + 1) if len(splits) else [face_r_idx]
            best_grp = max(groups, key=len)
            face_y0 = hy0 + int(best_grp[0])
            face_y1 = hy0 + int(best_grp[-1]) + 1
        else:
            face_y0 = hy0 + int(sy_idx.min())
            face_y1 = min(hy1, face_y0 + 34)
        face_h = max(18, min(42, face_y1 - face_y0))
        skin_med = np.median(hp_rgb[skin_mask], axis=0)
        skin_col = tuple(int(round(v)) for v in skin_med) + (255,)
        skin_lum = float(0.299 * skin_med[0] + 0.587 * skin_med[1] + 0.114 * skin_med[2])
    else:
        cx = guess_cx
        face_y0 = hy0 + int(round(0.22 * (hy1 - hy0)))
        face_h = 30
        skin_col = (242, 214, 194, 255)
        skin_lum = 216.0
    cx = max(20, min(w - 20, cx))

    # Inside the face oval, eyes consistently sit around 26%..56% down from forehead-skin start to chin
    ey0 = max(4, face_y0 + int(round(0.26 * face_h)))
    ey1 = min(h - 4, face_y0 + int(round(0.58 * face_h)))
    eye_cy_samples: list[float] = []
    eye_centers: list[int] = []
    for side, dx0, dx1 in ((-1, -14, -4), (1, 4, 14)):
        sx0 = max(4, cx + dx0)
        sx1 = min(w - 4, cx + dx1 + 1)
        patch = arr[ey0:ey1, sx0:sx1]
        pa = patch[:, :, 3] > 200
        prgb = patch[:, :, :3].astype(np.float32)
        plum = 0.299 * prgb[:, :, 0] + 0.587 * prgb[:, :, 1] + 0.114 * prgb[:, :, 2]
        sclera = pa & (plum > 208.0) & (np.abs(prgb[:, :, 0] - prgb[:, :, 2]) < 28.0)
        dark_iris = pa & (plum < skin_lum - 35.0)
        hits = sclera | dark_iris
        ys_hit, xs_hit = np.nonzero(hits)
        if len(xs_hit) >= 6:
            ex_det = sx0 + int(round(float(np.median(xs_hit))))
            lo_x, hi_x = (cx - 12, cx - 7) if side < 0 else (cx + 7, cx + 12)
            eye_centers.append(max(lo_x, min(hi_x, ex_det)))
            eye_cy_samples.append(ey0 + float(np.median(ys_hit)))
        else:
            eye_centers.append(cx + side * 9)

    eye_cy = int(round(float(np.mean(eye_cy_samples)))) if eye_cy_samples else (face_y0 + int(round(0.43 * face_h)))

    # Draw closed eyelids at 2x supersampling onto a copy
    scale = 2
    hi = pose_img.convert("RGBA").resize((w * scale, h * scale), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(hi)
    lash_col = (44, 34, 32, 255)
    for ecx in eye_centers:
        draw.ellipse(
            (
                (ecx - 6) * scale,
                (eye_cy - 5) * scale,
                (ecx + 6) * scale,
                (eye_cy + 5) * scale,
            ),
            fill=skin_col,
        )
        if pose in ("hype", "grounded"):
            draw.arc(
                (
                    (ecx - 5) * scale,
                    (eye_cy - 2) * scale,
                    (ecx + 5) * scale,
                    (eye_cy + 4) * scale,
                ),
                start=190,
                end=350,
                fill=lash_col,
                width=4,
            )
        else:
            draw.arc(
                (
                    (ecx - 5) * scale,
                    (eye_cy - 3) * scale,
                    (ecx + 5) * scale,
                    (eye_cy + 3) * scale,
                ),
                start=10,
                end=170,
                fill=lash_col,
                width=4,
            )

    blended = hi.resize((w, h), Image.Resampling.LANCZOS)
    b_arr = np.asarray(blended, dtype=np.uint8)
    out_arr = arr.copy()
    mask = np.zeros((h, w), dtype=bool)
    for ecx in eye_centers:
        mask[max(0, eye_cy - 6) : min(h, eye_cy + 7), max(0, ecx - 7) : min(w, ecx + 8)] = True
    mask &= arr[:, :, 3] > 200
    out_arr[mask, :3] = b_arr[mask, :3]
    return Image.fromarray(out_arr, mode="RGBA")


def process_outfit(outfit_id: str) -> Path:
    """Clean, normalize (280x520), synthesize blinks, slice walk frames, and emit outfit.json + QC sheet."""
    oid = outfit_id.strip().lower()
    raw_dir = RAW_OUTFITS_DIR / oid
    if not raw_dir.is_dir():
        raise FileNotFoundError(f"Missing raw outfit directory: {raw_dir}")
    out_dir = OUTFITS_DIR / oid
    out_dir.mkdir(parents=True, exist_ok=True)

    chill_raw_path = raw_dir / "chill.png"
    if not chill_raw_path.is_file():
        raise FileNotFoundError(f"Missing master standing sprite: {chill_raw_path}")

    with Image.open(chill_raw_path) as im:
        chill_clean = remove_background_dynamic(im)
    chill_img, ref_scale, chill_bbox, chill_head_cx = normalize_full_body_frame(chill_clean)
    chill_img.save(out_dir / "chill.png", format="PNG")

    poses_out: dict[str, tuple[Image.Image, tuple[int, int, int, int], float]] = {
        "chill": (chill_img, chill_bbox, chill_head_cx)
    }

    # Load other 6 poses either from individual raw files or from poses_sheet.png (3x2 grid)
    sheet_poses: dict[str, Image.Image] = {}
    sheet_path = raw_dir / "poses_sheet.png"
    if sheet_path.is_file():
        with Image.open(sheet_path) as sim:
            clean_sheet = remove_background_dynamic(sim)
        cells = slice_sprite_sheet(clean_sheet, expected_cols=3, expected_rows=2)
        grid_names = ("copilot", "side_eye", "exasperated", "hype", "grounded", "sleepy")
        for pname, cell in zip(grid_names, cells):
            sheet_poses[pname] = cell

    for pose in POSES[1:]:
        ind_path = raw_dir / f"{pose}.png"
        if ind_path.is_file():
            with Image.open(ind_path) as pim:
                p_clean = remove_background_dynamic(pim)
            p_img, _, p_bbox, p_head_cx = normalize_full_body_frame(p_clean)
        elif pose in sheet_poses:
            p_img, _, p_bbox, p_head_cx = normalize_full_body_frame(sheet_poses[pose])
        else:
            p_img, p_bbox, p_head_cx = chill_img.copy(), chill_bbox, chill_head_cx
        p_img.save(out_dir / f"{pose}.png", format="PNG")
        poses_out[pose] = (p_img, p_bbox, p_head_cx)

    # Blink frames
    blinks_out: dict[str, Image.Image] = {}
    for pose in POSES:
        p_img, p_bbox, p_head_cx = poses_out[pose]
        raw_blink = raw_dir / f"{pose}_blink.png"
        if raw_blink.is_file():
            with Image.open(raw_blink) as bim:
                b_clean = remove_background_dynamic(bim)
            b_img, _, _, _ = normalize_full_body_frame(b_clean)
        else:
            b_img = synthesize_fullbody_blink(p_img, pose, p_bbox, head_cx=p_head_cx)
        b_img.save(out_dir / f"{pose}_blink.png", format="PNG")
        blinks_out[pose] = b_img

    # Walk cycle frames (walk_0..walk_3)
    walk_out: list[Image.Image] = []
    walk_names: list[str] = []
    walk_sheet_path = raw_dir / "walk_sheet.png"
    if walk_sheet_path.is_file():
        with Image.open(walk_sheet_path) as wim:
            w_clean = remove_background_dynamic(wim)
        w_cells = slice_sprite_sheet(w_clean, expected_cols=4, expected_rows=1)
        for idx, cell in enumerate(w_cells):
            w_img, _, _, _ = normalize_full_body_frame(cell)
            fname = f"walk_{idx}.png"
            w_img.save(out_dir / fname, format="PNG")
            walk_out.append(w_img)
            walk_names.append(fname)
    else:
        for idx in range(4):
            wp = raw_dir / f"walk_{idx}.png"
            if wp.is_file():
                with Image.open(wp) as wim:
                    w_clean = remove_background_dynamic(wim)
                w_img, _, _, _ = normalize_full_body_frame(w_clean)
                fname = f"walk_{idx}.png"
                w_img.save(out_dir / fname, format="PNG")
                walk_out.append(w_img)
                walk_names.append(fname)

    # Head crop rect for 44x44 MiniRigPortrait & 32x32 tray icon
    _fx0, fy0, _fx1, fy1 = chill_bbox
    fig_h = max(40, fy1 - fy0)
    crop_side = max(90, min(FULL_BODY_W - 8, int(round(fig_h * 0.27))))
    hc_x = max(0, min(FULL_BODY_W - crop_side, int(round(chill_head_cx)) - crop_side // 2))
    hc_y = max(0, min(FULL_BODY_H - crop_side, fy0 - 6))
    head_crop = [hc_x, hc_y, crop_side, crop_side]

    manifest = {
        "id": oid,
        "label": oid.replace("_", " ").replace("-", " ").title(),
        "framing": "full_body",
        "canvas_size": [FULL_BODY_W, FULL_BODY_H],
        "logical_size": list(FULL_BODY_LOGICAL),
        "head_crop_rect": head_crop,
        "zones": {
            "head": [0.20, 0.03, 0.80, 0.24],
            "shoulder": [0.14, 0.24, 0.86, 0.37],
            "sides": [0.14, 0.37, 0.86, 0.62],
            "body": [0.14, 0.24, 0.86, 0.96],
        },
        "walk_frames": walk_names,
    }
    (out_dir / "outfit.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    # Build per-outfit dark-mode QC sheet
    pad = 16
    cols = max(len(POSES), len(walk_out) + 1)
    sheet_w = pad + cols * (FULL_BODY_W + pad)
    row1_y = 48
    row2_y = row1_y + FULL_BODY_H + 34
    row3_y = row2_y + FULL_BODY_H + 34
    sheet_h = row3_y + FULL_BODY_H + 56
    qc = Image.new("RGBA", (sheet_w, sheet_h), (24, 24, 24, 255))
    draw = ImageDraw.Draw(qc)
    font = ImageFont.load_default()
    draw.text((pad, 14), f"Full-Body Outfit QC Sheet: {oid} ({FULL_BODY_W}x{FULL_BODY_H})", fill=(235, 235, 240, 255), font=font)

    def _guides(x0: int, y0: int) -> None:
        draw.line([(x0, y0 + FULL_BODY_BOTTOM_Y), (x0 + FULL_BODY_W - 1, y0 + FULL_BODY_BOTTOM_Y)], fill=(95, 210, 140, 180), width=1)
        draw.line([(x0 + FULL_BODY_W // 2, y0), (x0 + FULL_BODY_W // 2, y0 + FULL_BODY_H - 1)], fill=(120, 120, 135, 90), width=1)

    for idx, pose in enumerate(POSES):
        x0 = pad + idx * (FULL_BODY_W + pad)
        qc.alpha_composite(poses_out[pose][0], (x0, row1_y))
        _guides(x0, row1_y)
        draw.text((x0, row1_y + FULL_BODY_H + 6), pose, fill=(220, 224, 232, 255), font=font)

        qc.alpha_composite(blinks_out[pose], (x0, row2_y))
        _guides(x0, row2_y)
        draw.text((x0, row2_y + FULL_BODY_H + 6), f"{pose}_blink", fill=(205, 225, 210, 255), font=font)

    for idx, wimg in enumerate(walk_out):
        x0 = pad + idx * (FULL_BODY_W + pad)
        qc.alpha_composite(wimg, (x0, row3_y))
        _guides(x0, row3_y)
        draw.text((x0, row3_y + FULL_BODY_H + 6), f"walk_{idx}", fill=(230, 210, 175, 255), font=font)

    # Head crop preview
    px0 = pad + len(walk_out) * (FULL_BODY_W + pad)
    cropped_head = chill_img.crop((hc_x, hc_y, hc_x + crop_side, hc_y + crop_side)).resize((88, 88), Image.Resampling.LANCZOS)
    qc.alpha_composite(cropped_head, (px0 + 20, row3_y + 40))
    draw.rectangle([(px0 + 19, row3_y + 39), (px0 + 109, row3_y + 129)], outline=(224, 169, 72, 220), width=1)
    draw.text((px0 + 20, row3_y + 136), "44x44@2x head crop", fill=(224, 169, 72, 255), font=font)

    qc_path = PROJECT_ROOT / "data" / f"outfits_qc_{oid}.png"
    qc.convert("RGB").save(qc_path, format="PNG")
    return qc_path


def verify_outputs() -> list[str]:
    """Run strict automated checks on all production sprites in ui/assets/."""
    failures: list[str] = []

    def _check_base(path: Path, *, check_bottom_anchor: bool) -> Image.Image | None:
        if not path.is_file():
            failures.append(f"Missing file: {path}")
            return None
        im = Image.open(path)
        if im.size != (TARGET_SIZE, TARGET_SIZE):
            failures.append(f"{path.name}: expected 256x256, got {im.size}")
        if im.mode != "RGBA":
            failures.append(f"{path.name}: expected RGBA, got {im.mode}")
        arr = np.asarray(im)
        for cx, cy in ((0, 0), (255, 0), (0, 255), (255, 255)):
            if int(arr[cy, cx, 3]) != 0:
                failures.append(f"{path.name}: corner ({cx},{cy}) alpha={arr[cy,cx,3]} != 0")

        # Zero chroma-green halo pixels
        alpha = arr[:, :, 3]
        rgb = arr[:, :, :3].astype(np.int16)
        green_dom = rgb[:, :, 1] - np.maximum(rgb[:, :, 0], rgb[:, :, 2])
        halo_count = int(((alpha > 20) & (green_dom > 45)).sum())
        if halo_count > 0:
            failures.append(f"{path.name}: detected {halo_count} green-halo pixels")

        if check_bottom_anchor:
            ys = np.nonzero((alpha > 128).any(axis=1))[0]
            if len(ys) == 0 or int(ys[0]) < 20:
                headroom = int(ys[0]) if len(ys) else -1
                failures.append(f"{path.name}: top headroom {headroom}px < 20px")
            bottom_opaque = int((alpha[TARGET_SIZE - 1, :] >= 200).sum())
            if bottom_opaque < 60:
                failures.append(f"{path.name}: bottom row opaque pixels={bottom_opaque} < 60 (not anchored flush)")
        return im

    chill_arr: np.ndarray | None = None
    for pose in POSES:
        base = _check_base(ASSETS_DIR / f"{pose}.png", check_bottom_anchor=True)
        blink = _check_base(ASSETS_DIR / f"{pose}_blink.png", check_bottom_anchor=True)
        if base is not None:
            b_arr = np.asarray(base)
            if pose == "chill":
                chill_arr = b_arr
            elif chill_arr is not None:
                dx, dy, mad = _find_crown_shift(chill_arr, b_arr, search_radius=4)
                if dx != 0 or dy != 0 or mad >= 3.5:
                    failures.append(f"{pose}.png: pose lock drift vs chill dx={dx:+d} dy={dy:+d} mad={mad:.2f}")
        if base is not None and blink is not None:
            b_arr = np.asarray(base)
            k_arr = np.asarray(blink)
            pct_eq = float(np.all(b_arr == k_arr, axis=2).mean() * 100.0)
            if pct_eq < 95.0:
                failures.append(f"{pose}_blink.png: identical ratio {pct_eq:.2f}% < 95.0%")
            if pose in BLINK_POSES:
                eye_diff = np.abs(b_arr[:, :, :3].astype(np.float32) - k_arr[:, :, :3].astype(np.float32)).mean(axis=2)
                if float(eye_diff.max()) < 25.0:
                    failures.append(f"{pose}_blink.png: no visible blink difference vs {pose}.png")

    for prop in PROPS:
        _check_base(PROPS_DIR / f"{prop}.png", check_bottom_anchor=False)

    if OUTFITS_DIR.is_dir():
        for entry in sorted(OUTFITS_DIR.iterdir()):
            manifest_path = entry / "outfit.json"
            if not (entry.is_dir() and manifest_path.is_file()):
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception as exc:
                failures.append(f"outfits/{entry.name}/outfit.json: invalid JSON ({exc})")
                continue
            if not isinstance(manifest, dict):
                failures.append(f"outfits/{entry.name}/outfit.json: expected object")
                continue
            raw_cs = manifest.get("canvas_size")
            if not isinstance(raw_cs, list) or len(raw_cs) != 2:
                failures.append(f"outfits/{entry.name}/outfit.json: invalid canvas_size={raw_cs!r}")
                continue
            ew, eh = int(raw_cs[0]), int(raw_cs[1])

            def _check_outfit_png(path: Path) -> None:
                if not path.is_file():
                    failures.append(f"outfits/{entry.name}/{path.name}: missing file")
                    return
                with Image.open(path) as im:
                    if im.size != (ew, eh):
                        failures.append(f"outfits/{entry.name}/{path.name}: expected {(ew, eh)}, got {im.size}")
                    if im.mode != "RGBA":
                        failures.append(f"outfits/{entry.name}/{path.name}: expected RGBA, got {im.mode}")
                    arr = np.asarray(im.convert("RGBA"))
                for cx, cy in ((0, 0), (ew - 1, 0), (0, eh - 1), (ew - 1, eh - 1)):
                    if int(arr[cy, cx, 3]) != 0:
                        failures.append(f"outfits/{entry.name}/{path.name}: corner ({cx},{cy}) alpha={arr[cy,cx,3]} != 0")
                alpha = arr[:, :, 3]
                rgb = arr[:, :, :3].astype(np.int16)
                green_dom = rgb[:, :, 1] - np.maximum(rgb[:, :, 0], rgb[:, :, 2])
                halo_count = int(((alpha > 20) & (green_dom > 45)).sum())
                if halo_count > 0:
                    failures.append(f"outfits/{entry.name}/{path.name}: detected {halo_count} green-halo pixels")

            for pose in POSES:
                _check_outfit_png(entry / f"{pose}.png")
                _check_outfit_png(entry / f"{pose}_blink.png")
            walk_frames = manifest.get("walk_frames", [])
            if isinstance(walk_frames, list):
                for wf in walk_frames:
                    _check_outfit_png(entry / str(wf))

    return failures


def _print_pose_lock_table() -> None:
    chill_arr = np.asarray(Image.open(ASSETS_DIR / "chill.png").convert("RGBA"))
    for pose in POSES[1:]:
        p_arr = np.asarray(Image.open(ASSETS_DIR / f"{pose}.png").convert("RGBA"))
        dx, dy, mad = _find_crown_shift(chill_arr, p_arr, search_radius=4)
        print(f"[lock ] {pose:12s} shift_vs_chill=({dx:+d},{dy:+d}) crown_mad={mad:.2f}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Process raw anime roommate sprites into 256x256 RGBA assets.")
    parser.add_argument("--verify", action="store_true", help="Verify final ui/assets PNGs without regenerating.")
    parser.add_argument("--qc-only", action="store_true", help="Regenerate data/sprite_qc_sheet.png from current assets.")
    parser.add_argument("--rsi-wrench-only", action="store_true", help="Generate/update ui/assets/props/rsi_wrench.png only.")
    parser.add_argument("--compile-rig", action="store_true", help="Compile optional assets/kiri/manifest.json if rig layers exist.")
    parser.add_argument("--outfit", default="", help="Process a single full-body outfit pack from data/raw_outfits/<id>/.")
    parser.add_argument("--all-outfits", action="store_true", help="Process all outfit packs under data/raw_outfits/.")
    args = parser.parse_args(argv)

    if args.outfit:
        qc = process_outfit(args.outfit.strip().lower())
        print(f"Processed outfit '{args.outfit.strip().lower()}' -> QC sheet: {qc}")
        return 0

    if args.all_outfits:
        if not RAW_OUTFITS_DIR.is_dir():
            print(f"No raw outfits directory found at {RAW_OUTFITS_DIR}")
            return 1
        processed = 0
        for sub in sorted(RAW_OUTFITS_DIR.iterdir()):
            if sub.is_dir() and (sub / "chill.png").is_file():
                qc = process_outfit(sub.name.strip().lower())
                print(f"Processed outfit '{sub.name}' -> QC sheet: {qc}")
                processed += 1
        print(f"Done: processed {processed} outfit pack(s).")
        return 0

    if args.rsi_wrench_only:
        PROPS_DIR.mkdir(parents=True, exist_ok=True)
        raw_wrench = RAW_PROPS_DIR / "rsi_wrench.png"
        if raw_wrench.is_file():
            process_props()
        else:
            img = render_procedural_rsi_wrench(slot=PROP_SLOTS["rsi_wrench"], supersample=4)
            img.save(PROPS_DIR / "rsi_wrench.png", format="PNG")
        failures = verify_outputs()
        if failures:
            for msg in failures:
                print(f"FAIL: {msg}", file=sys.stderr)
            return 1
        print("OK: generated ui/assets/props/rsi_wrench.png and verified all sprites.")
        return 0

    if args.compile_rig:
        manifest = compile_kiri_rig()
        if manifest is None:
            print("No assets/kiri/<pose>/base.png rig layers found; keeping Portrait-First ui/assets primary.")
        else:
            print(f"Compiled {len(manifest.get('poses', {}))} rig poses into {KIRI_MANIFEST_PATH}")
        return 0

    if args.verify:
        _print_pose_lock_table()
        failures = verify_outputs()
        if failures:
            for msg in failures:
                print(f"FAIL: {msg}", file=sys.stderr)
            return 1
        print(f"OK: all {len(POSES) * 2 + len(PROPS)} production sprites (7 poses, 7 blinks, {len(PROPS)} props) passed verification.")
        return 0

    if args.qc_only:
        aligned: dict[str, tuple[Image.Image, TransformInfo]] = {}
        blink_stats: list[BlinkStats] = []
        for pose in POSES:
            im = Image.open(ASSETS_DIR / f"{pose}.png").convert("RGBA")
            top_y, bot_y, head_cx = _main_component_metrics(im)
            aligned[pose] = (
                im,
                TransformInfo(pose=pose, scale=1.0, paste_x=0, paste_y=0, head_cx_256=head_cx, top_y_256=top_y, bottom_y_256=bot_y),
            )
            b_arr = np.asarray(Image.open(ASSETS_DIR / f"{pose}_blink.png").convert("RGBA"))
            a_arr = np.asarray(im)
            pct_eq = float(np.all(a_arr == b_arr, axis=2).mean() * 100.0)
            diff_mask = np.any(a_arr != b_arr, axis=2)
            eye_mad = float(np.abs(b_arr[diff_mask, :3].astype(np.float32) - a_arr[diff_mask, :3].astype(np.float32)).mean()) if diff_mask.any() else 0.0
            blink_stats.append(BlinkStats(pose=pose, pct_identical=pct_eq, outside_mad=0.0, eye_mad=eye_mad, shift_x=0, shift_y=0, roi=(0, 0, 0, 0)))
        props = {p: Image.open(PROPS_DIR / f"{p}.png").convert("RGBA") for p in PROPS}
        qc = generate_qc_sheet(aligned, blink_stats, props)
        print(f"Wrote QC sheet: {qc}")
        return 0

    aligned = align_poses()
    blink_stats = composite_blinks(aligned)
    props = process_props()
    qc_path = generate_qc_sheet(aligned, blink_stats, props)
    compile_kiri_rig()

    _print_pose_lock_table()
    for st in blink_stats:
        print(
            f"[blink] {st.pose:12s} identical={st.pct_identical:5.2f}% "
            f"out_mad={st.outside_mad:.4f} eye_mad={st.eye_mad:5.2f} "
            f"shift=({st.shift_x:+d},{st.shift_y:+d}) roi={st.roi}"
        )
    print(f"QC sheet written to: {qc_path}")

    failures = verify_outputs()
    if failures:
        for msg in failures:
            print(f"FAIL: {msg}", file=sys.stderr)
        return 1
    print(f"Verification PASSED for all {len(POSES) * 2 + len(PROPS)} production sprites.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
