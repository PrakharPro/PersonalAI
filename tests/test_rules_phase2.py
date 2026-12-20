from __future__ import annotations

import sys

import pytest

from ui.overlay import FOCUS_SESSION_PRESETS, clamp_bubble_position


def test_clamp_bubble_position_at_125_dpi_logical_bounds() -> None:
    # 1920x1080 @ 125% DPI => ~1536x826 available logical area
    avail = (0, 0, 1536, 826)
    avatar = (1392, 698, 128, 128)  # right=1520, bottom=826
    x, y, tail_x = clamp_bubble_position(avatar, avail, (240, 72), gap_px=8, edge_padding=6)

    assert x == 1280  # 1520 - 240, inside [6, 1290]
    assert y == 618   # 698 - 72 - 8
    assert x + 240 <= avail[2] - 6
    assert y >= avail[1] + 6
    # Tail points toward avatar center (1392 + 64 = 1456 -> 1456 - 1280 = 176)
    assert tail_x == 176

    # Avatar pinned near top-left edge clamps safely inside screen bounds
    x2, y2, tail2 = clamp_bubble_position((0, 0, 128, 128), avail, (240, 72), gap_px=8, edge_padding=6)
    assert x2 == 6
    assert y2 == 6
    assert 18 <= tail2 <= 222


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 GDI text renderer runs on Windows")
def test_win32_gdi_bubble_text_renderer() -> None:
    from PySide6.QtWidgets import QApplication
    from ui.overlay import _render_bubble_text_win32

    _app = QApplication.instance() or QApplication([])
    pm, lw, lh = _render_bubble_text_win32("Still on YouTube â€” wrapping check.", 216)
    assert not pm.isNull()
    assert 20 <= lw <= 216
    assert lh >= 12


def test_focus_presets_exclude_browser_executables() -> None:
    browser_exes = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"}
    for goal, _keywords, processes in FOCUS_SESSION_PRESETS:
        proc_set = {p.lower() for p in processes}
        assert proc_set.isdisjoint(browser_exes), f"Preset {goal!r} exempts browser exe: {proc_set & browser_exes}"


