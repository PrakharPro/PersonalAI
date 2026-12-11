from __future__ import annotations

import sys
from pathlib import Path
from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ui.protocol import VALID_POSES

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


def _draw_pose(pose: str, size: int = 256) -> Image.Image:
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
    if pose == "chill":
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
            draw.arc((cx - 22, ey - 10, cx + 22, ey + 18), start=190, end=350, fill=outline, width=9)
        draw.arc((230, 260, 282, 290), start=15, end=165, fill=outline, width=7)

    elif pose == "sleepy":
        # Droopy closed eyes + little "z" accent
        for cx in (lx, rx):
            draw.arc((cx - 22, ey - 6, cx + 22, ey + 20), start=10, end=170, fill=outline, width=9)
        draw.ellipse((246, 268, 266, 288), fill=(224, 118, 138, 255), outline=outline, width=5)
        # Little "Z"
        draw.line((372, 146, 404, 146), fill=accent, width=8)
        draw.line((404, 146, 372, 178), fill=accent, width=8)
        draw.line((372, 178, 404, 178), fill=accent, width=8)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def generate_all(output_dir: Path = ASSETS_DIR) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for pose in VALID_POSES:
        out_path = output_dir / f"{pose}.png"
        _draw_pose(pose).save(out_path, format="PNG")
        written.append(out_path)
    return written


if __name__ == "__main__":
    paths = generate_all()
    print(f"Generated {len(paths)} sprites in {ASSETS_DIR}")
