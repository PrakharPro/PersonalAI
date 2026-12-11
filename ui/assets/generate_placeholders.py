from __future__ import annotations

import math
import struct
import sys
import wave
from pathlib import Path
from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ui.protocol import VALID_POSES, VALID_PROPS

ASSETS_DIR = Path(__file__).resolve().parent

_POSE_PALETTES: dict[str, dict[str, tuple[int, int, int, int]]] = {
    "chill": {
        "body": (66, 133, 244, 255),
        "belly": (222, 236, 255, 255),
        "outline": (24, 52, 108, 255),
        "accent": (122, 189, 255, 255),
    },
    "copilot": {
        "body": (48, 176, 152, 255),
        "belly": (218, 250, 243, 255),
        "outline": (18, 72, 62, 255),
        "accent": (110, 236, 208, 255),
    },
    "side_eye": {
        "body": (124, 108, 224, 255),
        "belly": (235, 230, 255, 255),
        "outline": (48, 38, 102, 255),
        "accent": (186, 174, 255, 255),
    },
    "exasperated": {
        "body": (228, 114, 92, 255),
        "belly": (255, 232, 226, 255),
        "outline": (104, 38, 28, 255),
        "accent": (255, 176, 154, 255),
    },
    "hype": {
        "body": (242, 176, 48, 255),
        "belly": (255, 246, 214, 255),
        "outline": (112, 74, 14, 255),
        "accent": (255, 224, 110, 255),
    },
    "grounded": {
        "body": (92, 166, 108, 255),
        "belly": (228, 246, 232, 255),
        "outline": (34, 72, 42, 255),
        "accent": (158, 224, 172, 255),
    },
    "sleepy": {
        "body": (98, 116, 166, 255),
        "belly": (224, 230, 246, 255),
        "outline": (36, 46, 78, 255),
        "accent": (162, 180, 228, 255),
    },
}


def _draw_pose(pose: str, size: int = 256, *, blink: bool = False) -> Image.Image:
    scale = 2
    s = size * scale  # 512x512 canvas for clean supersampled anti-aliasing
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pal = _POSE_PALETTES[pose]
    body = pal["body"]
    belly = pal["belly"]
    outline = pal["outline"]
    accent = pal["accent"]
    white = (255, 255, 255, 255)
    pupil = (20, 26, 38, 255)
    cheek = (255, 142, 162, 180)

    # Subtle ground shadow under character (still well inside transparent border)
    draw.ellipse((136, 430, 376, 466), fill=(15, 20, 32, 70))

    # Antenna / ear tufts
    draw.polygon([(148, 174), (122, 92), (196, 134)], fill=body, outline=outline, width=8)
    draw.polygon([(364, 174), (390, 92), (316, 134)], fill=body, outline=outline, width=8)
    draw.polygon([(154, 158), (138, 112), (182, 138)], fill=accent)
    draw.polygon([(358, 158), (374, 112), (330, 138)], fill=accent)

    # Rounded blob/companion body + head silhouette with generous transparent margin
    draw.rounded_rectangle((108, 132, 404, 444), radius=140, fill=body, outline=outline, width=10)
    # Inner face/belly patch
    draw.ellipse((142, 230, 370, 426), fill=belly)

    # Little wing/arm nubs
    if pose == "hype":
        draw.ellipse((74, 240, 136, 302), fill=body, outline=outline, width=8)
        draw.ellipse((376, 240, 438, 302), fill=body, outline=outline, width=8)
    elif pose == "copilot":
        draw.ellipse((80, 290, 136, 356), fill=body, outline=outline, width=8)
        draw.ellipse((370, 260, 432, 322), fill=body, outline=outline, width=8)
    else:
        draw.ellipse((82, 298, 136, 372), fill=body, outline=outline, width=8)
        draw.ellipse((376, 298, 430, 372), fill=body, outline=outline, width=8)

    # Blush cheeks
    draw.ellipse((146, 268, 184, 292), fill=cheek)
    draw.ellipse((328, 268, 366, 292), fill=cheek)

    # Eyes & expression per pose
    lx, rx, ey = 196, 316, 232
    if blink and pose in {"chill", "copilot", "side_eye", "hype"}:
        # Clean closed blink eyelids (keeping glasses frame on copilot)
        for cx in (lx, rx):
            draw.arc((cx - 24, ey - 10, cx + 24, ey + 18), start=10, end=170, fill=outline, width=9)
            if pose == "copilot":
                draw.rounded_rectangle((cx - 32, ey - 28, cx + 32, ey + 28), radius=12, outline=(24, 34, 48, 255), width=7)
        if pose == "copilot":
            draw.line((lx + 32, ey, rx - 32, ey), fill=(24, 34, 48, 255), width=7)
            draw.arc((232, 264, 280, 292), start=20, end=160, fill=outline, width=7)
        elif pose == "chill":
            draw.arc((228, 258, 284, 294), start=15, end=165, fill=outline, width=7)
        elif pose == "side_eye":
            draw.line((232, 278, 282, 274), fill=outline, width=7)
        elif pose == "hype":
            draw.chord((224, 254, 288, 304), start=0, end=180, fill=(224, 92, 108, 255), outline=outline, width=6)
            draw.polygon([(94, 152), (102, 174), (124, 182), (102, 190), (94, 212), (86, 190), (64, 182), (86, 174)], fill=(255, 232, 92, 255))
            draw.polygon([(418, 140), (424, 158), (442, 164), (424, 170), (418, 188), (412, 170), (394, 164), (412, 158)], fill=(255, 232, 92, 255))
    elif pose == "chill":
        for cx in (lx, rx):
            draw.ellipse((cx - 24, ey - 24, cx + 24, ey + 24), fill=white, outline=outline, width=5)
            draw.ellipse((cx - 12, ey - 12, cx + 12, ey + 12), fill=pupil)
            draw.ellipse((cx - 7, ey - 9, cx - 1, ey - 3), fill=white)
        draw.arc((228, 258, 284, 294), start=15, end=165, fill=outline, width=7)

    elif pose == "copilot":
        # Focused glasses + attentive eyes
        for cx in (lx, rx):
            draw.ellipse((cx - 24, ey - 22, cx + 24, ey + 22), fill=white, outline=outline, width=5)
            draw.ellipse((cx - 11, ey - 11, cx + 11, ey + 11), fill=pupil)
            draw.ellipse((cx - 6, ey - 8, cx, ey - 2), fill=white)
            draw.rounded_rectangle((cx - 32, ey - 28, cx + 32, ey + 28), radius=12, outline=(24, 34, 48, 255), width=7)
        draw.line((lx + 32, ey, rx - 32, ey), fill=(24, 34, 48, 255), width=7)
        draw.arc((232, 264, 280, 292), start=20, end=160, fill=outline, width=7)

    elif pose == "side_eye":
        for cx in (lx, rx):
            draw.ellipse((cx - 26, ey - 20, cx + 26, ey + 20), fill=white, outline=outline, width=5)
            draw.ellipse((cx + 4, ey - 10, cx + 22, ey + 10), fill=pupil)
            draw.line((cx - 28, ey - 22, cx + 28, ey - 22), fill=outline, width=8)
        draw.line((232, 278, 282, 274), fill=outline, width=7)

    elif pose == "exasperated":
        if blink:
            for cx in (lx, rx):
                draw.line((cx - 22, ey, cx + 22, ey), fill=outline, width=9)
        else:
            # > < squint + flat wavy mouth + sweat drop
            draw.line((lx - 20, ey - 16, lx + 14, ey), fill=outline, width=9)
            draw.line((lx + 14, ey, lx - 20, ey + 16), fill=outline, width=9)
            draw.line((rx + 20, ey - 16, rx - 14, ey), fill=outline, width=9)
            draw.line((rx - 14, ey, rx + 20, ey + 16), fill=outline, width=9)
        draw.arc((228, 270, 284, 304), start=195, end=345, fill=outline, width=7)
        # Drop accent
        draw.polygon([(388, 178), (374, 212), (402, 212)], fill=(130, 210, 255, 255))
        draw.ellipse((374, 200, 402, 224), fill=(130, 210, 255, 255))

    elif pose == "hype":
        # Big star-sparkle eyes + big open grin
        for cx in (lx, rx):
            draw.ellipse((cx - 26, ey - 26, cx + 26, ey + 26), fill=white, outline=outline, width=5)
            draw.ellipse((cx - 14, ey - 14, cx + 14, ey + 14), fill=pupil)
            draw.ellipse((cx - 9, ey - 12, cx + 1, ey - 2), fill=white)
            draw.ellipse((cx + 5, ey + 3, cx + 11, ey + 9), fill=white)
        draw.chord((224, 254, 288, 304), start=0, end=180, fill=(224, 92, 108, 255), outline=outline, width=6)
        # Sparkle stars
        draw.polygon([(94, 152), (102, 174), (124, 182), (102, 190), (94, 212), (86, 190), (64, 182), (86, 174)], fill=(255, 232, 92, 255))
        draw.polygon([(418, 140), (424, 158), (442, 164), (424, 170), (418, 188), (412, 170), (394, 164), (412, 158)], fill=(255, 232, 92, 255))

    elif pose == "grounded":
        # Soft calm happy-closed U eyes + gentle smile
        for cx in (lx, rx):
            if blink:
                draw.line((cx - 22, ey + 4, cx + 22, ey + 4), fill=outline, width=9)
            else:
                draw.arc((cx - 22, ey - 10, cx + 22, ey + 18), start=190, end=350, fill=outline, width=9)
        draw.arc((230, 260, 282, 290), start=15, end=165, fill=outline, width=7)

    elif pose == "sleepy":
        # Droopy closed eyes + little "z" accent
        for cx in (lx, rx):
            if blink:
                draw.line((cx - 22, ey + 6, cx + 22, ey + 6), fill=outline, width=9)
            else:
                draw.arc((cx - 22, ey - 6, cx + 22, ey + 20), start=10, end=170, fill=outline, width=9)
        draw.ellipse((246, 268, 266, 288), fill=(224, 118, 138, 255), outline=outline, width=5)
        # Little "Z"
        draw.line((372, 146, 404, 146), fill=accent, width=8)
        draw.line((404, 146, 372, 178), fill=accent, width=8)
        draw.line((372, 178, 404, 178), fill=accent, width=8)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _draw_prop(prop: str, size: int = 256) -> Image.Image:
    """Draw a 256x256 transparent prop layer aligned to the placeholder character."""
    scale = 2
    s = size * scale  # 512x512 canvas
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if prop == "headphones":
        band = (42, 48, 62, 255)
        band_hi = (98, 172, 232, 255)
        cup = (54, 62, 78, 255)
        pad = (30, 34, 44, 255)
        outline = (18, 22, 30, 255)
        # Overhead headband arching just above head
        draw.arc((98, 92, 414, 340), start=190, end=350, fill=outline, width=24)
        draw.arc((100, 94, 412, 338), start=190, end=350, fill=band, width=16)
        draw.arc((122, 98, 390, 326), start=205, end=335, fill=band_hi, width=5)
        # Left & right ear cups
        draw.rounded_rectangle((74, 198, 118, 286), radius=18, fill=cup, outline=outline, width=6)
        draw.rounded_rectangle((106, 208, 124, 276), radius=8, fill=pad)
        draw.rounded_rectangle((394, 198, 438, 286), radius=18, fill=cup, outline=outline, width=6)
        draw.rounded_rectangle((388, 208, 406, 276), radius=8, fill=pad)
        draw.ellipse((86, 228, 102, 256), fill=band_hi)
        draw.ellipse((410, 228, 426, 256), fill=band_hi)

    elif prop == "coffee":
        mug = (242, 240, 235, 255)
        coffee_top = (108, 68, 42, 255)
        outline = (44, 38, 36, 255)
        steam = (232, 242, 255, 195)
        # Warm mug held near lower-right paw
        draw.arc((412, 348, 444, 384), start=270, end=90, fill=outline, width=8)
        draw.rounded_rectangle((358, 338, 422, 408), radius=12, fill=mug, outline=outline, width=6)
        draw.ellipse((364, 338, 416, 354), fill=coffee_top, outline=outline, width=4)
        draw.rounded_rectangle((368, 366, 412, 384), radius=6, fill=(198, 122, 74, 255))
        # Subtle steam wisps
        draw.arc((368, 294, 390, 330), start=110, end=270, fill=steam, width=5)
        draw.arc((392, 288, 414, 326), start=290, end=90, fill=steam, width=5)

    elif prop == "notebook":
        cover = (64, 114, 184, 255)
        page = (248, 246, 238, 255)
        line_col = (146, 174, 210, 255)
        outline = (24, 34, 54, 255)
        # Compact notepad near lower-left paw
        draw.rounded_rectangle((74, 334, 152, 416), radius=10, fill=cover, outline=outline, width=6)
        draw.rounded_rectangle((84, 342, 144, 408), radius=6, fill=page, outline=outline, width=4)
        for ry in (358, 372, 386, 398):
            draw.line((94, ry, 134, ry), fill=line_col, width=4)
        # Small pencil
        draw.polygon([(142, 384), (168, 340), (178, 346), (152, 390)], fill=(244, 192, 76, 255), outline=outline, width=4)

    elif prop == "zzz":
        col_hi = (176, 198, 248, 255)
        col_out = (36, 48, 86, 255)
        # Crisp Zs in upper-right quadrant
        for (x0, y0, sz, w) in ((396, 78, 40, 9), (434, 48, 28, 7)):
            draw.line((x0, y0, x0 + sz, y0), fill=col_out, width=w + 4)
            draw.line((x0 + sz, y0, x0, y0 + sz), fill=col_out, width=w + 4)
            draw.line((x0, y0 + sz, x0 + sz, y0 + sz), fill=col_out, width=w + 4)
            draw.line((x0, y0, x0 + sz, y0), fill=col_hi, width=w)
            draw.line((x0 + sz, y0, x0, y0 + sz), fill=col_hi, width=w)
            draw.line((x0, y0 + sz, x0 + sz, y0 + sz), fill=col_hi, width=w)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _write_soft_wav(
    path: Path,
    *,
    duration_s: float,
    freq_start: float,
    freq_end: float,
    peak_amp: float = 0.14,
    sample_rate: int = 22050,
) -> None:
    """Write a soft 16-bit mono PCM WAV cue with smooth Hann-like envelope."""
    total_samples = max(1, int(round(duration_s * sample_rate)))
    frames = bytearray()
    phase = 0.0
    for idx in range(total_samples):
        t_norm = idx / max(1, total_samples - 1)
        freq = freq_start + (freq_end - freq_start) * t_norm
        phase += 2.0 * math.pi * freq / sample_rate
        # Raised-cosine attack + exponential decay so clicks never occur
        env = math.sin(math.pi * t_norm) ** 1.4
        sample = math.sin(phase) * env * peak_amp
        val = max(-32767, min(32767, int(round(sample * 32767.0))))
        frames.extend(struct.pack("<h", val))

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))


def _generate_sfx(sfx_dir: Path) -> list[Path]:
    sfx_dir.mkdir(parents=True, exist_ok=True)
    specs = (
        ("pop.wav", 0.055, 520.0, 690.0, 0.12),
        ("poke.wav", 0.045, 390.0, 290.0, 0.14),
        ("drop.wav", 0.070, 240.0, 130.0, 0.15),
    )
    written: list[Path] = []
    for filename, dur, f0, f1, amp in specs:
        out = sfx_dir / filename
        _write_soft_wav(out, duration_s=dur, freq_start=f0, freq_end=f1, peak_amp=amp)
        written.append(out)
    return written


def generate_all(output_dir: Path = ASSETS_DIR) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for pose in VALID_POSES:
        out_path = output_dir / f"{pose}.png"
        _draw_pose(pose, blink=False).save(out_path, format="PNG")
        written.append(out_path)

        blink_path = output_dir / f"{pose}_blink.png"
        _draw_pose(pose, blink=True).save(blink_path, format="PNG")
        written.append(blink_path)

    props_dir = output_dir / "props"
    props_dir.mkdir(parents=True, exist_ok=True)
    for prop in VALID_PROPS:
        prop_path = props_dir / f"{prop}.png"
        _draw_prop(prop).save(prop_path, format="PNG")
        written.append(prop_path)

    written.extend(_generate_sfx(output_dir / "sfx"))
    return written


if __name__ == "__main__":
    paths = generate_all()
    print(f"Generated {len(paths)} assets in {ASSETS_DIR}")
