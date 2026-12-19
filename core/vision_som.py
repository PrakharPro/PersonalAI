from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import math
import sys
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class UIAElement:
    som_id: int
    name: str
    control_type: str
    automation_id: str
    x: int
    y: int
    width: int
    height: int

    @property
    def center_x(self) -> int:
        return self.x + self.width // 2

    @property
    def center_y(self) -> int:
        return self.y + self.height // 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "som_id": self.som_id,
            "name": self.name,
            "control_type": self.control_type,
            "automation_id": self.automation_id,
            "rect": [self.x, self.y, self.width, self.height],
            "center": [self.center_x, self.center_y],
        }


_LAST_SOM_ELEMENTS: dict[int, UIAElement] = {}


def get_last_som_element(som_id: int) -> UIAElement | None:
    return _LAST_SOM_ELEMENTS.get(int(som_id))


def set_last_som_elements(elements: list[UIAElement]) -> None:
    _LAST_SOM_ELEMENTS.clear()
    for el in elements:
        _LAST_SOM_ELEMENTS[el.som_id] = el


_UIA_ENUM_PS = r"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FocusedElement
if ($null -eq $root) { $root = [System.Windows.Automation.AutomationElement]::RootElement }
# Walk up to top-level window
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$win = $root
for ($i = 0; $i -lt 12; $i++) {
    $parent = $walker.GetParent($win)
    if ($null -eq $parent -or $parent.Current.ProcessId -eq 0 -or $parent -eq [System.Windows.Automation.AutomationElement]::RootElement) { break }
    $win = $parent
}
$cond = [System.Windows.Automation.Condition]::TrueCondition
$all = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$results = @()
$maxItems = __MAX_ITEMS__
$query = '__QUERY__'
for ($i = 0; $i -lt $all.Count; $i++) {
    if ($results.Count -ge $maxItems) { break }
    $el = $all.Item($i)
    try {
        $c = $el.Current
        if ($c.IsOffscreen -or -not $c.IsEnabled) { continue }
        $r = $c.BoundingRectangle
        if ([double]::IsInfinity($r.Width) -or [double]::IsNaN($r.Width) -or $r.Width -lt 6 -or $r.Height -lt 6) { continue }
        $ctype = ($c.ControlType.ProgrammaticName -replace '^ControlType\.', '')
        if ($ctype -notin @('Button','Edit','ComboBox','CheckBox','RadioButton','MenuItem','TabItem','Hyperlink','ListItem','TreeItem','Slider','Document')) { continue }
        $name = [string]$c.Name
        $aid = [string]$c.AutomationId
        if ($query -ne '' -and ($name.ToLower().IndexOf($query) -lt 0) -and ($aid.ToLower().IndexOf($query) -lt 0) -and ($ctype.ToLower().IndexOf($query) -lt 0)) { continue }
        $results += [PSCustomObject]@{
            name = $name
            control_type = $ctype
            automation_id = $aid
            x = [int][Math]::Round($r.X)
            y = [int][Math]::Round($r.Y)
            width = [int][Math]::Round($r.Width)
            height = [int][Math]::Round($r.Height)
        }
    } catch {}
}
$results | ConvertTo-Json -Compress -Depth 3
"""


async def enumerate_uia_elements(
    *,
    query: str = "",
    max_elements: int = 45,
    timeout_s: float = 8.0,
) -> list[UIAElement]:
    """Enumerate interactive Windows UI Automation controls in the active foreground window."""
    if sys.platform != "win32":
        return []
    safe_q = str(query or "").strip().lower().replace("'", "''")[:80]
    script = _UIA_ENUM_PS.replace("__MAX_ITEMS__", str(max(1, min(100, int(max_elements))))).replace("__QUERY__", safe_q)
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
        out_b, _err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return []
    raw = (out_b or b"").decode("utf-8", errors="replace").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    rows = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    elements: list[UIAElement] = []
    for idx, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        elements.append(
            UIAElement(
                som_id=idx,
                name=str(row.get("name") or "")[:120],
                control_type=str(row.get("control_type") or ""),
                automation_id=str(row.get("automation_id") or "")[:80],
                x=int(row.get("x") or 0),
                y=int(row.get("y") or 0),
                width=max(1, int(row.get("width") or 1)),
                height=max(1, int(row.get("height") or 1)),
            )
        )
    set_last_som_elements(elements)
    return elements


def _validate_positive_scale(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")
    val = float(value)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"{name} must be a finite positive number")
    return val


def _validate_finite_number(name: str, value: int | float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number")
    return val


def _clamp_jpeg_quality(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("jpeg_quality must be a finite number")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError("jpeg_quality must be a finite number")
    return max(1, min(95, int(val)))


def render_som_overlay(
    image_bytes: bytes,
    elements: list[UIAElement],
    *,
    origin_x: int = 0,
    origin_y: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    jpeg_quality: int = 80,
) -> str:
    """Draw numbered Set-of-Mark bounding boxes & ID badges onto an image and return base64 JPEG."""
    if not isinstance(image_bytes, (bytes, bytearray, memoryview)) or len(image_bytes) == 0:
        raise ValueError("image_bytes must be non-empty bytes")

    scale_x_f = _validate_positive_scale("scale_x", scale_x)
    scale_y_f = _validate_positive_scale("scale_y", scale_y)
    origin_x_f = _validate_finite_number("origin_x", origin_x)
    origin_y_f = _validate_finite_number("origin_y", origin_y)
    clamped_quality = _clamp_jpeg_quality(jpeg_quality)

    from PIL import Image, ImageDraw, UnidentifiedImageError

    try:
        src_img = Image.open(io.BytesIO(image_bytes))
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise ValueError("Invalid or corrupt image bytes") from exc

    with contextlib.closing(src_img):
        try:
            rgb_img = src_img.convert("RGB")
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
            raise ValueError("Invalid or corrupt image bytes") from exc

        with contextlib.closing(rgb_img) as img:
            w_img, h_img = img.size
            if w_img <= 0 or h_img <= 0:
                raise ValueError("Image dimensions must be positive")
            draw = ImageDraw.Draw(img)

            for el in elements:
                if el.width <= 0 or el.height <= 0:
                    continue
                raw_x0 = (el.x - origin_x_f) * scale_x_f
                raw_y0 = (el.y - origin_y_f) * scale_y_f
                raw_x1 = (el.x + el.width - origin_x_f) * scale_x_f
                raw_y1 = (el.y + el.height - origin_y_f) * scale_y_f
                if not (
                    math.isfinite(raw_x0)
                    and math.isfinite(raw_y0)
                    and math.isfinite(raw_x1)
                    and math.isfinite(raw_y1)
                ):
                    continue
                if raw_x1 <= 0 or raw_y1 <= 0 or raw_x0 >= w_img or raw_y0 >= h_img:
                    continue

                x0 = max(0, min(w_img - 1, int(raw_x0)))
                y0 = max(0, min(h_img - 1, int(raw_y0)))
                x1 = max(x0, min(w_img - 1, int(raw_x1)))
                y1 = max(y0, min(h_img - 1, int(raw_y1)))
                draw.rectangle([x0, y0, x1, y1], outline=(124, 108, 255), width=2)
                tag = str(el.som_id)
                bw = max(18, len(tag) * 8 + 6)
                bh = 15
                bx0 = x0
                by0 = max(0, y0 - bh)
                bx1 = min(w_img - 1, bx0 + bw)
                by1 = min(h_img - 1, by0 + bh)
                draw.rectangle([bx0, by0, bx1, by1], fill=(124, 108, 255))
                draw.text((bx0 + 3, by0 + 2), tag, fill=(255, 255, 255))

            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=clamped_quality)
            return base64.b64encode(buf.getvalue()).decode("ascii")
