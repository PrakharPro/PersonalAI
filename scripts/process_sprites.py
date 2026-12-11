from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = PROJECT_ROOT / "data" / "raw_sprites"
RAW_PROPS_DIR = RAW_DIR / "props"
ASSETS_DIR = PROJECT_ROOT / "ui" / "assets"
PROPS_DIR = ASSETS_DIR / "props"
QC_SHEET_PATH = PROJECT_ROOT / "data" / "sprite_qc_sheet.png"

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
PROPS: tuple[str, ...] = ("coffee", "notebook", "zzz", "headphones")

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
    # Pass 2: strictly enclosed high-chroma green holes (e.g., mug handle, hair-neck pockets)
    if key_green_dom > 60.0:
        hole_labels, _, hole_border = label_runs(green_dom > 35.0, connectivity=4)
        for cid in range(1, len(hole_border)):
            if hole_border[cid]:
                continue
            comp_mask = hole_labels == cid
            if float(np.median(green_dom[comp_mask])) > 45.0 or float(np.median(dist[comp_mask])) < 60.0:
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


def process_props() -> dict[str, Image.Image]:
    """Clean, trim, and place all 4 props into aligned 256x256 RGBA overlays."""
    PROPS_DIR.mkdir(parents=True, exist_ok=True)
    out_props: dict[str, Image.Image] = {}

    for prop in PROPS:
        raw_path = RAW_PROPS_DIR / f"{prop}.png"
        if not raw_path.is_file():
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
        ("chill + all props", "chill", ("headphones", "coffee", "notebook", "zzz")),
        ("sleepy + zzz", "sleepy", ("zzz",)),
        ("copilot + coffee + note", "copilot", ("coffee", "notebook")),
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
    args = parser.parse_args(argv)

    if args.verify:
        _print_pose_lock_table()
        failures = verify_outputs()
        if failures:
            for msg in failures:
                print(f"FAIL: {msg}", file=sys.stderr)
            return 1
        print("OK: all 18 production sprites (7 poses, 7 blinks, 4 props) passed verification.")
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
    print("Verification PASSED for all 18 production sprites.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
