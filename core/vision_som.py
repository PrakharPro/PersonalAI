from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import io
import json
import logging
import math
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

_BADGE_PALETTE: tuple[tuple[int, int, int], ...] = (
    (124, 108, 255),  # Obsidian Violet
    (16, 185, 129),   # Emerald
    (245, 158, 11),   # Amber
    (236, 72, 153),   # Pink
    (14, 165, 233),   # Sky
)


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
    value: str = ""
    hwnd: int = 0
    focused: bool = False

    @property
    def center_x(self) -> int:
        return self.x + self.width // 2

    @property
    def center_y(self) -> int:
        return self.y + self.height // 2

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "som_id": self.som_id,
            "name": self.name,
            "control_type": self.control_type,
            "automation_id": self.automation_id,
            "rect": [self.x, self.y, self.width, self.height],
            "center": [self.center_x, self.center_y],
        }
        if self.value:
            out["value"] = self.value
        if self.hwnd:
            out["hwnd"] = self.hwnd
        if self.focused:
            out["focused"] = True
        return out


_LAST_SOM_ELEMENTS: dict[int, UIAElement] = {}


def get_last_som_element(som_id: int) -> UIAElement | None:
    return _LAST_SOM_ELEMENTS.get(int(som_id))


def set_last_som_elements(elements: list[UIAElement]) -> None:
    _LAST_SOM_ELEMENTS.clear()
    for el in elements:
        _LAST_SOM_ELEMENTS[el.som_id] = el


_WARM_WORKER_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -MemberDefinition '[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();' -Name Win32Fg -Namespace KiriVision -ErrorAction SilentlyContinue

$ocrAvailable = $false
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
    $null = [Windows.Storage.Streams.DataWriter,Windows.Storage.Streams,ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrEngine,Windows.Media.Ocr,ContentType=WindowsRuntime]
    $script:asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    $script:ocrEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($null -ne $script:ocrEngine) { $ocrAvailable = $true }
} catch {}

function Await-WinRt($WinRtTask, $ResultType) {
    $asTask = $script:asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

$ae = [System.Windows.Automation.AutomationElement]
$ct = [System.Windows.Automation.ControlType]
$pc = [System.Windows.Automation.PropertyCondition]
$interactiveCond = New-Object System.Windows.Automation.OrCondition(
    (New-Object $pc($ae::ControlTypeProperty, $ct::Button)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::Edit)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::ComboBox)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::CheckBox)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::RadioButton)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::MenuItem)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::TabItem)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::Hyperlink)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::ListItem)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::TreeItem)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::Slider)),
    (New-Object $pc($ae::ControlTypeProperty, $ct::Document))
)
$enabledCond = New-Object $pc($ae::IsEnabledProperty, $true)
$onscreenCond = New-Object $pc($ae::IsOffscreenProperty, $false)
$fullCond = New-Object System.Windows.Automation.AndCondition($enabledCond, $onscreenCond, $interactiveCond)

$cacheReq = New-Object System.Windows.Automation.CacheRequest
$cacheReq.Add($ae::NameProperty)
$cacheReq.Add($ae::AutomationIdProperty)
$cacheReq.Add($ae::ControlTypeProperty)
$cacheReq.Add($ae::BoundingRectangleProperty)
$cacheReq.Add($ae::HasKeyboardFocusProperty)

function Invoke-UiaQuery($req) {
    $hwndVal = [int64]($req.hwnd)
    $maxItems = [int]($req.max_elements)
    if ($maxItems -le 0) { $maxItems = 80 }
    $query = ([string]$req.query).Trim().ToLowerInvariant()

    $win = $null
    if ($hwndVal -gt 0) {
        try { $win = $ae::FromHandle([IntPtr]$hwndVal) } catch { $win = $null }
    }
    if ($null -eq $win) {
        $fg = [KiriVision.Win32Fg]::GetForegroundWindow()
        if ($fg -ne [IntPtr]::Zero) {
            try { $win = $ae::FromHandle($fg) } catch { $win = $null }
        }
        else { $fg = [IntPtr]::Zero }
        $hwndVal = [int64]$fg
    }
    if ($null -eq $win) {
        $win = $ae::FocusedElement
    }
    if ($null -eq $win) {
        return @{ ok = $true; elements = @() }
    }

    $cacheReq.Push()
    try {
        $all = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $fullCond)
    } finally {
        $cacheReq.Pop()
    }

    $results = New-Object System.Collections.ArrayList
    if ($null -ne $all) {
        $count = $all.Count
        for ($i = 0; $i -lt $count; $i++) {
            if ($results.Count -ge $maxItems) { break }
            $el = $all.Item($i)
            try {
                $c = $el.Cached
                $r = $c.BoundingRectangle
                if ([double]::IsInfinity($r.Width) -or [double]::IsNaN($r.Width) -or $r.Width -lt 6 -or $r.Height -lt 6) { continue }
                $ctype = ($c.ControlType.ProgrammaticName -replace '^ControlType\.', '')
                $name = [string]$c.Name
                $aid = [string]$c.AutomationId
                if ($query -ne '' -and ($name.ToLowerInvariant().IndexOf($query) -lt 0) -and ($aid.ToLowerInvariant().IndexOf($query) -lt 0) -and ($ctype.ToLowerInvariant().IndexOf($query) -lt 0)) {
                    continue
                }
                $valStr = ''
                try {
                    $vp = $null
                    if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp) -and $null -ne $vp) {
                        $valStr = [string]$vp.Current.Value
                        if ($valStr.Length -gt 120) { $valStr = $valStr.Substring(0, 120) }
                    }
                } catch {}
                [void]$results.Add(@{
                    name = $name
                    control_type = $ctype
                    automation_id = $aid
                    x = [int][Math]::Round($r.X)
                    y = [int][Math]::Round($r.Y)
                    width = [int][Math]::Round($r.Width)
                    height = [int][Math]::Round($r.Height)
                    value = $valStr
                    hwnd = $hwndVal
                    focused = [bool]$c.HasKeyboardFocus
                })
            } catch {}
        }
    }
    return @{ ok = $true; elements = $results }
}

function Invoke-OcrQuery($req) {
    if (-not $ocrAvailable -or $null -eq $script:ocrEngine) {
        return @{ ok = $false; error = 'WinRT OcrEngine unavailable'; text = ''; words = @() }
    }
    $bytes = $null
    if ($req.image_b64) {
        $bytes = [Convert]::FromBase64String([string]$req.image_b64)
    } elseif ($req.path -and (Test-Path -LiteralPath ([string]$req.path))) {
        $bytes = [System.IO.File]::ReadAllBytes([string]$req.path)
    }
    if ($null -eq $bytes -or $bytes.Length -eq 0) {
        return @{ ok = $false; error = 'Empty image payload'; text = ''; words = @() }
    }
    $memStream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
    $writer = New-Object Windows.Storage.Streams.DataWriter($memStream)
    try {
        $writer.WriteBytes($bytes)
        $null = Await-WinRt ($writer.StoreAsync()) ([uint32])
        $null = $writer.DetachStream()
        $memStream.Seek(0)
        $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($memStream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $ocrRes = Await-WinRt ($script:ocrEngine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $wordsOut = New-Object System.Collections.ArrayList
        foreach ($line in $ocrRes.Lines) {
            foreach ($w in $line.Words) {
                $br = $w.BoundingRect
                [void]$wordsOut.Add(@{
                    text = [string]$w.Text
                    x = [int][Math]::Round($br.X)
                    y = [int][Math]::Round($br.Y)
                    w = [int][Math]::Round($br.Width)
                    h = [int][Math]::Round($br.Height)
                })
            }
        }
        return @{ ok = $true; text = [string]$ocrRes.Text; words = $wordsOut }
    } finally {
        try { $writer.Dispose() } catch {}
        try { $memStream.Dispose() } catch {}
    }
}

[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $trimmed = $line.Trim()
    if ($trimmed -eq '') { continue }
    try {
        $req = $trimmed | ConvertFrom-Json
        if ($req.op -eq 'uia') {
            $resp = Invoke-UiaQuery $req
        } elseif ($req.op -eq 'ocr') {
            $resp = Invoke-OcrQuery $req
        } else {
            $resp = @{ ok = $false; error = "Unknown op: $($req.op)" }
        }
    } catch {
        $resp = @{ ok = $false; error = $_.Exception.Message }
    }
    $json = $resp | ConvertTo-Json -Compress -Depth 5
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}
"""


class _WarmVisionDaemon:
    """Persistent warm .NET UIA + WinRT OCR subprocess serving requests in ~15-28ms."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._lock: asyncio.Lock | None = None
        self._bound_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._bound_loop is not loop:
            self._lock = asyncio.Lock()
            self._bound_loop = loop
        return self._lock

    async def _ensure_started(self, timeout_s: float = 6.0) -> asyncio.subprocess.Process | None:
        if sys.platform != "win32":
            return None
        loop = asyncio.get_running_loop()
        if self._proc is not None and self._proc.returncode is None and self._bound_loop is loop:
            return self._proc
        await self.close()
        encoded_cmd = base64.b64encode(_WARM_WORKER_PS.encode("utf-16le")).decode("ascii")
        try:
            proc = await asyncio.create_subprocess_exec(
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
                limit=8 * 1024 * 1024,
            )
            assert proc.stdout is not None
            ready_b = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_s)
            if not ready_b or b"ready" not in ready_b:
                with contextlib.suppress(Exception):
                    proc.kill()
                return None
            self._proc = proc
            self._bound_loop = loop
            return proc
        except Exception as exc:
            logger.debug("Warm vision daemon failed to start: %s", exc)
            return None

    async def request(self, payload: dict[str, Any], *, timeout_s: float = 8.0) -> dict[str, Any] | None:
        if sys.platform != "win32":
            return None
        lock = self._get_lock()
        async with lock:
            for _attempt in range(2):
                proc = await self._ensure_started(timeout_s=min(6.0, max(2.0, timeout_s)))
                if proc is None or proc.stdin is None or proc.stdout is None:
                    return None
                line = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                try:
                    proc.stdin.write(line)
                    await proc.stdin.drain()
                    raw_out = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_s)
                    if not raw_out:
                        await self.close()
                        continue
                    parsed = json.loads(raw_out.decode("utf-8", errors="replace").strip())
                    return parsed if isinstance(parsed, dict) else None
                except (TimeoutError, asyncio.TimeoutError):
                    await self.close()
                    return None
                except Exception:
                    await self.close()
            return None

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()

    def close_sync(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()


_DAEMON = _WarmVisionDaemon()
atexit.register(_DAEMON.close_sync)


async def request_warm_vision_daemon(payload: dict[str, Any], *, timeout_s: float = 8.0) -> dict[str, Any] | None:
    """Send an NDJSON command ('uia' or 'ocr') to the warm Windows UIA/WinRT daemon."""
    return await _DAEMON.request(payload, timeout_s=timeout_s)


async def shutdown_vision_daemon() -> None:
    await _DAEMON.close()


def _deduplicate_uia_rows(rows: list[dict[str, Any]], max_elements: int) -> list[UIAElement]:
    """Deduplicate overlapping identical-bounds UIA nodes and assign sequential Set-of-Mark IDs."""
    seen_rects: list[tuple[int, int, int, int, str]] = []
    elements: list[UIAElement] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        x = int(row.get("x") or 0)
        y = int(row.get("y") or 0)
        w = max(1, int(row.get("width") or 1))
        h = max(1, int(row.get("height") or 1))
        name = str(row.get("name") or "").strip()[:120]
        ctype = str(row.get("control_type") or "").strip()
        aid = str(row.get("automation_id") or "").strip()[:80]
        # Skip completely unnamed generic document/pane wrappers unless focused or editable
        if not name and not aid and ctype in ("ListItem", "TreeItem"):
            continue
        dup = False
        for sx, sy, sw, sh, sname in seen_rects:
            if abs(x - sx) <= 3 and abs(y - sy) <= 3 and abs(w - sw) <= 4 and abs(h - sh) <= 4:
                if not name or name == sname:
                    dup = True
                    break
        if dup:
            continue
        seen_rects.append((x, y, w, h, name))
        elements.append(
            UIAElement(
                som_id=len(elements) + 1,
                name=name,
                control_type=ctype,
                automation_id=aid,
                x=x,
                y=y,
                width=w,
                height=h,
                value=str(row.get("value") or "")[:120],
                hwnd=int(row.get("hwnd") or 0),
                focused=bool(row.get("focused", False)),
            )
        )
        if len(elements) >= max_elements:
            break
    return elements


async def enumerate_uia_elements(
    *,
    query: str = "",
    max_elements: int = 80,
    target_hwnd: int | None = None,
    timeout_s: float = 8.0,
) -> list[UIAElement]:
    """Enumerate interactive Windows UI Automation controls in <25ms via the warm UIA daemon."""
    if sys.platform != "win32":
        return []
    clamped_max = max(1, min(200, int(max_elements)))
    clean_q = str(query or "").strip()[:80]
    hwnd_val = int(target_hwnd) if isinstance(target_hwnd, int) and target_hwnd > 0 else 0

    resp = await _DAEMON.request(
        {
            "op": "uia",
            "hwnd": hwnd_val,
            "query": clean_q,
            "max_elements": clamped_max + 25,
        },
        timeout_s=timeout_s,
    )
    raw_rows: list[dict[str, Any]] = []
    if isinstance(resp, dict) and resp.get("ok") and isinstance(resp.get("elements"), list):
        raw_rows = [r for r in resp["elements"] if isinstance(r, dict)]
    elif isinstance(resp, dict) and isinstance(resp.get("elements"), dict):
        raw_rows = [resp["elements"]]

    elements = _deduplicate_uia_rows(raw_rows, clamped_max)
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


def _load_som_font() -> Any:
    from PIL import ImageFont

    if sys.platform == "win32":
        win_dir = os.environ.get("WINDIR", r"C:\Windows")
        for fname in ("segoeuib.ttf", "arialbd.ttf", "segoeui.ttf"):
            fpath = os.path.join(win_dir, "Fonts", fname)
            if os.path.isfile(fpath):
                with contextlib.suppress(Exception):
                    return ImageFont.truetype(fpath, 13)
    with contextlib.suppress(Exception):
        return ImageFont.load_default()
    return None


def _rects_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def _choose_badge_box(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    bw: int,
    bh: int,
    w_img: int,
    h_img: int,
    placed: list[tuple[int, int, int, int]],
) -> tuple[int, int, int, int]:
    """Select a non-overlapping pill position anchored to the element bounding box."""
    candidates = [
        (x0, y0 - bh),               # Above top-left
        (x0, y0),                    # Inside top-left
        (max(0, x1 - bw), y0 - bh),  # Above top-right
        (x0, min(h_img - bh, y1)),   # Below bottom-left
        (min(w_img - bw, x1), y0),   # Right of top-right
        (max(0, x1 - bw), y0),       # Inside top-right
    ]
    for cx, cy in candidates:
        bx0 = max(0, min(w_img - bw, cx))
        by0 = max(0, min(h_img - bh, cy))
        box = (bx0, by0, min(w_img, bx0 + bw), min(h_img, by0 + bh))
        if not any(_rects_overlap(box, p) for p in placed):
            placed.append(box)
            return box

    # Fallback: slight horizontal cascade offset
    bx0 = max(0, min(w_img - bw, x0 + (len(placed) % 4) * 6))
    by0 = max(0, min(h_img - bh, y0))
    box = (bx0, by0, min(w_img, bx0 + bw), min(h_img, by0 + bh))
    placed.append(box)
    return box


def render_som_overlay(
    image_bytes: bytes,
    elements: list[UIAElement],
    *,
    origin_x: int = 0,
    origin_y: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    jpeg_quality: int = 85,
) -> str:
    """Draw high-contrast, collision-free Set-of-Mark bounding boxes & ID badges and return base64 JPEG."""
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
            font = _load_som_font()
            placed_badges: list[tuple[int, int, int, int]] = []

            for idx, el in enumerate(elements):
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

                x0 = max(0, min(w_img - 1, int(round(raw_x0))))
                y0 = max(0, min(h_img - 1, int(round(raw_y0))))
                x1 = max(x0, min(w_img - 1, int(round(raw_x1))))
                y1 = max(y0, min(h_img - 1, int(round(raw_y1))))

                color = _BADGE_PALETTE[idx % len(_BADGE_PALETTE)]
                # Dual-stroke outline for crisp visibility on both dark and light themes
                if x1 - x0 >= 4 and y1 - y0 >= 4:
                    draw.rectangle([max(0, x0 - 1), max(0, y0 - 1), min(w_img - 1, x1 + 1), min(h_img - 1, y1 + 1)], outline=(12, 12, 18), width=1)
                draw.rectangle([x0, y0, x1, y1], outline=color, width=2)

                tag = str(el.som_id)
                bw = min(w_img, max(20, len(tag) * 8 + 10))
                bh = min(h_img, 18)
                bx0, by0, bx1, by1 = _choose_badge_box(x0, y0, x1, y1, bw, bh, w_img, h_img, placed_badges)
                draw.rectangle([bx0, by0, bx1, by1], fill=color, outline=(255, 255, 255), width=1)
                draw.text((bx0 + 4, by0 + 1), tag, fill=(255, 255, 255), font=font)

            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=clamped_quality, optimize=True)
            return base64.b64encode(buf.getvalue()).decode("ascii")
