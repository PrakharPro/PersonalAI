from __future__ import annotations

import base64
import io
from typing import Any

import pytest
from PIL import Image, ImageDraw

from core.vision_som import UIAElement, render_som_overlay


def _make_png_bytes(
    width: int = 48,
    height: int = 36,
    *,
    mode: str = "RGB",
    color: tuple[int, ...] = (16, 20, 28),
) -> bytes:
    with Image.new(mode, (width, height), color=color) as img:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()


def test_render_som_overlay_valid_output_and_rgba_conversion() -> None:
    png_bytes = _make_png_bytes(64, 48, mode="RGBA", color=(10, 15, 20, 255))
    elements = [
        UIAElement(som_id=1, name="OK", control_type="Button", automation_id="btnOk", x=8, y=16, width=24, height=16),
        UIAElement(som_id=2, name="Cancel", control_type="Button", automation_id="btnCancel", x=36, y=18, width=20, height=14),
    ]

    b64 = render_som_overlay(png_bytes, elements)
    raw_jpeg = base64.b64decode(b64)

    with Image.open(io.BytesIO(raw_jpeg)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.mode == "RGB"
        assert decoded.size == (64, 48)
        # Overlay border / badge pixels should visibly differ from the dark background.
        assert decoded.getpixel((8, 16)) != (10, 15, 20)


def test_render_som_overlay_closes_opened_and_converted_images_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    png_bytes = _make_png_bytes(32, 32, mode="RGBA", color=(0, 0, 0, 255))
    real_open = Image.open
    closed: list[str] = []

    def tracked_open(*args: Any, **kwargs: Any) -> Image.Image:
        src = real_open(*args, **kwargs)
        orig_src_close = src.close
        orig_convert = src.convert

        def src_close() -> None:
            closed.append("src")
            orig_src_close()

        def tracked_convert(*c_args: Any, **c_kwargs: Any) -> Image.Image:
            rgb = orig_convert(*c_args, **c_kwargs)
            orig_rgb_close = rgb.close

            def rgb_close() -> None:
                closed.append("rgb")
                orig_rgb_close()

            rgb.close = rgb_close  # type: ignore[method-assign]
            return rgb

        src.close = src_close  # type: ignore[method-assign]
        src.convert = tracked_convert  # type: ignore[method-assign]
        return src

    monkeypatch.setattr(Image, "open", tracked_open)

    b64 = render_som_overlay(
        png_bytes,
        [UIAElement(som_id=1, name="Btn", control_type="Button", automation_id="b1", x=4, y=4, width=10, height=10)],
    )
    assert len(b64) > 0
    assert "rgb" in closed
    assert "src" in closed


def test_render_som_overlay_closes_source_image_on_convert_error(monkeypatch: pytest.MonkeyPatch) -> None:
    png_bytes = _make_png_bytes(24, 24)
    real_open = Image.open
    src_closed = False

    def tracked_open(*args: Any, **kwargs: Any) -> Image.Image:
        src = real_open(*args, **kwargs)
        orig_close = src.close

        def src_close() -> None:
            nonlocal src_closed
            src_closed = True
            orig_close()

        def failing_convert(*_c_args: Any, **_c_kwargs: Any) -> Image.Image:
            raise OSError("truncated image stream")

        src.close = src_close  # type: ignore[method-assign]
        src.convert = failing_convert  # type: ignore[method-assign]
        return src

    monkeypatch.setattr(Image, "open", tracked_open)

    with pytest.raises(ValueError, match="Invalid or corrupt image bytes"):
        render_som_overlay(png_bytes, [])
    assert src_closed is True


def test_render_som_overlay_closes_both_images_on_save_error(monkeypatch: pytest.MonkeyPatch) -> None:
    png_bytes = _make_png_bytes(24, 24)
    real_open = Image.open
    closed: list[str] = []

    def tracked_open(*args: Any, **kwargs: Any) -> Image.Image:
        src = real_open(*args, **kwargs)
        orig_src_close = src.close
        orig_convert = src.convert

        def src_close() -> None:
            closed.append("src")
            orig_src_close()

        def tracked_convert(*c_args: Any, **c_kwargs: Any) -> Image.Image:
            rgb = orig_convert(*c_args, **c_kwargs)
            orig_rgb_close = rgb.close

            def rgb_close() -> None:
                closed.append("rgb")
                orig_rgb_close()

            def failing_save(*_s_args: Any, **_s_kwargs: Any) -> None:
                raise RuntimeError("encoder failure")

            rgb.close = rgb_close  # type: ignore[method-assign]
            rgb.save = failing_save  # type: ignore[method-assign]
            return rgb

        src.close = src_close  # type: ignore[method-assign]
        src.convert = tracked_convert  # type: ignore[method-assign]
        return src

    monkeypatch.setattr(Image, "open", tracked_open)

    with pytest.raises(RuntimeError, match="encoder failure"):
        render_som_overlay(png_bytes, [])
    assert "rgb" in closed
    assert "src" in closed


@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"",
        bytearray(),
        None,
        "not-bytes",
        b"not a valid image payload",
        _make_png_bytes(32, 32)[:24],  # truncated PNG
    ],
)
def test_render_som_overlay_rejects_empty_or_corrupt_image_bytes(bad_bytes: Any) -> None:
    with pytest.raises(ValueError):
        render_som_overlay(bad_bytes, [])


@pytest.mark.parametrize(
    "bad_scale",
    [0, 0.0, -1, -0.25, float("nan"), float("inf"), float("-inf"), True, False, "1.0", None],
)
def test_render_som_overlay_rejects_invalid_scale_factors(bad_scale: Any) -> None:
    png_bytes = _make_png_bytes(16, 16)
    with pytest.raises(ValueError, match="scale_x"):
        render_som_overlay(png_bytes, [], scale_x=bad_scale)
    with pytest.raises(ValueError, match="scale_y"):
        render_som_overlay(png_bytes, [], scale_y=bad_scale)


@pytest.mark.parametrize("bad_origin", [float("nan"), float("inf"), float("-inf"), True, "0"])
def test_render_som_overlay_rejects_invalid_origin(bad_origin: Any) -> None:
    png_bytes = _make_png_bytes(16, 16)
    with pytest.raises(ValueError, match="origin_x"):
        render_som_overlay(png_bytes, [], origin_x=bad_origin)
    with pytest.raises(ValueError, match="origin_y"):
        render_som_overlay(png_bytes, [], origin_y=bad_origin)


@pytest.mark.parametrize(
    ("requested_quality", "expected_quality"),
    [
        (-50, 1),
        (0, 1),
        (1, 1),
        (25, 25),
        (80, 80),
        (95, 95),
        (96, 95),
        (500, 95),
    ],
)
def test_render_som_overlay_clamps_jpeg_quality_to_pillow_range(
    monkeypatch: pytest.MonkeyPatch,
    requested_quality: int,
    expected_quality: int,
) -> None:
    png_bytes = _make_png_bytes(24, 24)
    seen_qualities: list[int] = []
    orig_save = Image.Image.save

    def spy_save(self: Image.Image, fp: Any, format: str | None = None, **params: Any) -> None:
        if "quality" in params:
            seen_qualities.append(params["quality"])
        orig_save(self, fp, format=format, **params)

    monkeypatch.setattr(Image.Image, "save", spy_save)

    b64 = render_som_overlay(png_bytes, [], jpeg_quality=requested_quality)
    assert seen_qualities == [expected_quality]
    with Image.open(io.BytesIO(base64.b64decode(b64))) as decoded:
        assert decoded.format == "JPEG"


@pytest.mark.parametrize("bad_quality", [True, False, float("nan"), float("inf"), "80", None])
def test_render_som_overlay_rejects_invalid_jpeg_quality(bad_quality: Any) -> None:
    png_bytes = _make_png_bytes(16, 16)
    with pytest.raises(ValueError, match="jpeg_quality"):
        render_som_overlay(png_bytes, [], jpeg_quality=bad_quality)


def test_render_som_overlay_skips_degenerate_and_offscreen_elements(monkeypatch: pytest.MonkeyPatch) -> None:
    png_bytes = _make_png_bytes(32, 24)
    drawn_rects: list[list[int]] = []
    orig_rect = ImageDraw.ImageDraw.rectangle

    def spy_rectangle(self: ImageDraw.ImageDraw, xy: Any, *args: Any, **kwargs: Any) -> None:
        drawn_rects.append(list(xy))
        orig_rect(self, xy, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "rectangle", spy_rectangle)

    elements = [
        UIAElement(som_id=1, name="ZeroW", control_type="Button", automation_id="z1", x=5, y=5, width=0, height=10),
        UIAElement(som_id=2, name="ZeroH", control_type="Button", automation_id="z2", x=5, y=5, width=10, height=0),
        UIAElement(som_id=3, name="NegSize", control_type="Button", automation_id="z3", x=5, y=5, width=-4, height=-4),
        UIAElement(som_id=4, name="OffLeft", control_type="Button", automation_id="o1", x=-20, y=5, width=10, height=10),
        UIAElement(som_id=5, name="OffRight", control_type="Button", automation_id="o2", x=32, y=5, width=10, height=10),
        UIAElement(som_id=6, name="OffBottom", control_type="Button", automation_id="o3", x=5, y=24, width=10, height=10),
    ]

    b64 = render_som_overlay(png_bytes, elements)
    assert drawn_rects == []
    with Image.open(io.BytesIO(base64.b64decode(b64))) as decoded:
        assert decoded.size == (32, 24)


def test_render_som_overlay_clamps_edge_aligned_and_tiny_image_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    w_img, h_img = 20, 16
    png_bytes = _make_png_bytes(w_img, h_img)
    drawn_rects: list[list[int]] = []
    orig_rect = ImageDraw.ImageDraw.rectangle

    def spy_rectangle(self: ImageDraw.ImageDraw, xy: Any, *args: Any, **kwargs: Any) -> None:
        drawn_rects.append(list(xy))
        orig_rect(self, xy, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "rectangle", spy_rectangle)

    elements = [
        # Partially off top-left
        UIAElement(som_id=1, name="TopLeft", control_type="Button", automation_id="e1", x=-5, y=-5, width=10, height=10),
        # Touching right/bottom edge and overflowing
        UIAElement(som_id=2, name="BottomRight", control_type="Button", automation_id="e2", x=19, y=15, width=10, height=10),
    ]

    b64 = render_som_overlay(png_bytes, elements)
    # el1: dual-stroke outline + box + badge; el2 (clamped 1px box): box + badge
    assert len(drawn_rects) == 5
    assert [0, 0, 5, 5] in drawn_rects
    assert [19, 15, 19, 15] in drawn_rects
    for x0, y0, x1, y1 in drawn_rects:
        # Badge pills use an exclusive right/bottom edge (<= image size); PIL clips it.
        assert 0 <= x0 <= x1 <= w_img
        assert 0 <= y0 <= y1 <= h_img

    with Image.open(io.BytesIO(base64.b64decode(b64))) as decoded:
        assert decoded.size == (w_img, h_img)

    # Also verify a 1x1 image never produces out-of-bounds coordinates
    drawn_rects.clear()
    tiny_png = _make_png_bytes(1, 1)
    tiny_b64 = render_som_overlay(
        tiny_png,
        [UIAElement(som_id=9, name="Pixel", control_type="Button", automation_id="p1", x=0, y=0, width=1, height=1)],
    )
    assert drawn_rects == [[0, 0, 0, 0], [0, 0, 1, 1]]
    with Image.open(io.BytesIO(base64.b64decode(tiny_b64))) as decoded:
        assert decoded.size == (1, 1)
