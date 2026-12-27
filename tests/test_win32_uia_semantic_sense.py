"""Deterministic unit tests for Win32 UIA Semantic Desktop Sense."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from typing import Any

from PIL import Image

from core.bus import Event
from core.loader import PluginContext
from core.security.arena_secret_redactor import (
    PLACEHOLDER_API_KEY,
    PLACEHOLDER_ENV,
    PLACEHOLDER_PASSWORD,
    PLACEHOLDER_SECRET,
)
from core.vision_som import UIAElement, get_last_som_element
from plugins.senses._win32 import (
    QUNS_ACCEPTS_NOTIFICATIONS,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    Rect,
    WindowInfo,
)
from plugins.senses.win32_uia_semantic_sense import (
    classify_dialog_snapshot,
    collect_uia_semantic_tree,
    redact_uia_node,
    redact_uia_text,
    render_rescue_som_overlay,
)
from plugins.senses.win32_window import (
    FullscreenSnapshot,
    Win32WindowSense,
    evaluate_fullscreen_state,
)


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit_nowait(self, event: Event) -> None:
        self.events.append(event)


class _FakeHookThread:
    def __init__(self, **_kwargs: Any) -> None:
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def set_namechange_hook_thread(self, _tid: int) -> None:
        pass

    def set_location_hook_thread(self, _tid: int) -> None:
        pass


def _make_snapshot(
    *,
    hwnd: int = 1001,
    pid: int = 4242,
    process: str = "installer.exe",
    title: str = "Setup Error Dialog",
    class_name: str = "#32770",
    quns_state: int = QUNS_ACCEPTS_NOTIFICATIONS,
    is_maximized: bool = False,
    window_rect: Rect | None = Rect(150, 120, 720, 480),
    monitor_rect: Rect | None = Rect(0, 0, 1920, 1080),
    own_pid: int = 9999,
) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=quns_state,
        hwnd=hwnd,
        pid=pid,
        tid=11,
        process=process,
        title=title,
        class_name=class_name,
        is_visible_uncloaked=True,
        is_shell_or_desktop=False,
        is_maximized_with_chrome=is_maximized,
        window_rect=window_rect,
        monitor_rect=monitor_rect,
        monitor_is_primary=True,
        own_pid=own_pid,
    )


def _sample_png_bytes(width: int = 800, height: int = 600) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (28, 32, 42)).save(buf, format="PNG")
    return buf.getvalue()


def test_redact_uia_text_strips_api_keys_bearer_jwt_env_and_passwords() -> None:
    stats: dict[str, int] = {}
    samples = [
        "OpenAI sk-proj-1234567890abcdefghijklmnop failed",
        "Google AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456",
        "AWS AKIAIOSFODNN7EXAMPLE",
        "GitHub ghp_1234567890abcdefghij123456",
        "Authorization: Bearer super_secret_bearer_token_987",
        "JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456",
        "Alert MY_CUSTOM_API_KEY=midline_env_secret_value_1",
        "DATABASE_URL=postgres://admin:dbpass99@localhost/prod",
        "password=Hunter2SuperSecret!",
    ]
    joined = "\n".join(samples)
    cleaned = redact_uia_text(joined, stats=stats)

    for raw in (
        "sk-proj-1234567890abcdefghijklmnop",
        "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456",
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_1234567890abcdefghij123456",
        "super_secret_bearer_token_987",
        "eyJhbGciOiJIUzI1NiJ9",
        "midline_env_secret_value_1",
        "dbpass99",
        "Hunter2SuperSecret!",
    ):
        assert raw not in cleaned

    assert PLACEHOLDER_API_KEY in cleaned
    assert PLACEHOLDER_ENV in cleaned
    assert PLACEHOLDER_PASSWORD in cleaned
    assert sum(stats.values()) >= 8


def test_collect_uia_semantic_tree_redacts_fields_and_caches_safe_som() -> None:
    snap = _make_snapshot(
        title="Error MY_SERVICE_TOKEN=tok_inline_999888 Bearer secret_hdr_token_12345"
    )
    elements = [
        UIAElement(
            som_id=1,
            name="Password",
            control_type="Edit",
            automation_id="txt_password",
            x=200,
            y=200,
            width=260,
            height=28,
            value="PlainTextPass!123",
            hwnd=snap.hwnd,
        ),
        UIAElement(
            som_id=2,
            name="API Key",
            control_type="Edit",
            automation_id="txt_apikey",
            x=200,
            y=240,
            width=260,
            height=28,
            value="custom-nonprefix-key-value",
            hwnd=snap.hwnd,
        ),
        UIAElement(
            som_id=3,
            name="Auth Token",
            control_type="Text",
            automation_id="lbl_token",
            x=200,
            y=280,
            width=260,
            height=24,
            value="opaque-session-secret-42",
            hwnd=snap.hwnd,
        ),
        UIAElement(
            som_id=4,
            name="Format Disk",
            control_type="Button",
            automation_id="btn_format",
            x=220,
            y=360,
            width=120,
            height=34,
            hwnd=snap.hwnd,
        ),
        UIAElement(
            som_id=5,
            name="Retry",
            control_type="Button",
            automation_id="btn_retry",
            x=520,
            y=360,
            width=100,
            height=34,
            hwnd=snap.hwnd,
            focused=True,
        ),
    ]

    tree = collect_uia_semantic_tree(snap, elements=elements, decision=evaluate_fullscreen_state(snap))
    payload = tree.to_dict()
    serialized = str(payload)

    for leaked in (
        "tok_inline_999888",
        "secret_hdr_token_12345",
        "PlainTextPass!123",
        "custom-nonprefix-key-value",
        "opaque-session-secret-42",
    ):
        assert leaked not in serialized

    assert tree.is_blocking_dialog is True
    assert tree.dialog_kind == "blocking_dialog"
    assert tree.redaction_count >= 5
    assert tree.nodes[0].value == PLACEHOLDER_PASSWORD
    assert tree.nodes[1].value == PLACEHOLDER_API_KEY
    assert tree.nodes[2].value == PLACEHOLDER_SECRET
    assert tree.nodes[3].is_destructive is True
    assert tree.nodes[3].rescue_score < 0.0
    assert tree.primary_som_target is not None
    assert tree.primary_som_target["name"] == "Retry"
    assert tree.primary_som_target["som_id"] == 5

    cached_pw = get_last_som_element(1)
    assert cached_pw is not None
    assert cached_pw.value == PLACEHOLDER_PASSWORD


def test_dialog_classification_variants() -> None:
    toast = _make_snapshot(title="Connection Lost Toast", class_name="Windows.UI.Core.CoreWindow")
    assert classify_dialog_snapshot(toast, decision=evaluate_fullscreen_state(toast))[:2] == (True, "error_toast")

    crash = _make_snapshot(title="App Fatal Exception", class_name="CustomPopup")
    assert classify_dialog_snapshot(crash, decision=evaluate_fullscreen_state(crash))[:2] == (True, "crash_dialog")

    perm = _make_snapshot(title="Access Denied", class_name="CustomPopup")
    assert classify_dialog_snapshot(perm, decision=evaluate_fullscreen_state(perm))[:2] == (True, "permission_dialog")

    normal = _make_snapshot(
        process="chrome.exe",
        title="Docs - Browser",
        class_name="Chrome_WidgetWin_1",
        is_maximized=True,
        window_rect=Rect(0, 0, 1920, 1040),
    )
    assert classify_dialog_snapshot(normal, decision=evaluate_fullscreen_state(normal))[:2] == (False, "normal")

    fs_snap = _make_snapshot(quns_state=QUNS_RUNNING_D3D_FULL_SCREEN, window_rect=Rect(0, 0, 1920, 1080))
    assert classify_dialog_snapshot(fs_snap, decision=evaluate_fullscreen_state(fs_snap))[:2] == (
        False,
        "fullscreen_suppressed",
    )


def test_render_rescue_som_overlay_excludes_destructive_and_produces_jpeg() -> None:
    fmt_node, _ = redact_uia_node(
        UIAElement(som_id=1, name="Format Disk", control_type="Button", automation_id="btn_fmt", x=20, y=20, width=100, height=30)
    )
    retry_node, _ = redact_uia_node(
        UIAElement(som_id=2, name="Retry", control_type="Button", automation_id="btn_retry", x=180, y=20, width=90, height=30)
    )

    assert render_rescue_som_overlay([fmt_node, retry_node], None) is None
    assert render_rescue_som_overlay([fmt_node], _sample_png_bytes()) is None

    overlay = render_rescue_som_overlay([fmt_node, retry_node], _sample_png_bytes())
    assert overlay is not None
    assert overlay["element_count"] == 1
    assert overlay["target_som_ids"] == [2]
    raw_jpg = base64.b64decode(overlay["image_b64"])
    assert raw_jpg[:2] == b"\xff\xd8"


def test_win32_window_sense_emits_deduped_redacted_uia_semantic_event() -> None:
    bus = _FakeBus()
    ctx = PluginContext(
        bus=bus,  # type: ignore[arg-type]
        config={},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.win32_uia_semantic_sense"),
    )
    state: dict[str, Any] = {
        "quns": QUNS_ACCEPTS_NOTIFICATIONS,
        "info": WindowInfo(hwnd=7001, pid=4242, tid=9, process="tool.exe", title="Error Bearer tok_live_abc123456", class_name="#32770"),
        "rect": Rect(120, 120, 680, 440),
        "is_max": False,
        "elements": [
            UIAElement(som_id=1, name="Password", control_type="Edit", automation_id="txt_pw", x=140, y=180, width=220, height=28, value="TopSecretPw!", hwnd=7001),
            UIAElement(som_id=2, name="Retry", control_type="Button", automation_id="btn_retry", x=420, y=360, width=100, height=32, hwnd=7001, focused=True),
        ],
    }

    sense = Win32WindowSense(
        hook_factory=_FakeHookThread,
        foreground_hwnd_provider=lambda: state["info"].hwnd,
        window_info_provider=lambda _h: state["info"],
        rect_provider=lambda _h: state["rect"],
        raw_rect_provider=lambda _h: state["rect"],
        monitor_info_provider=lambda _h: (Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1080), True),
        maximized_provider=lambda _h: state["is_max"],
        visible_provider=lambda _h: True,
        quns_provider=lambda: state["quns"],
        shell_checker=lambda _h, _c: False,
        uia_elements_provider=lambda _h: state["elements"],
    )

    async def _run() -> None:
        await sense.start(ctx)
        try:
            uia_events = [e for e in bus.events if e.topic == "sense.window.uia_semantic"]
            assert len(uia_events) == 1
            payload = uia_events[0].payload
            assert payload["is_blocking_dialog"] is True
            assert "tok_live_abc123456" not in str(payload)
            assert "TopSecretPw!" not in str(payload)
            assert payload["primary_som_target"]["name"] == "Retry"

            # Re-evaluating the same dialog must deduplicate
            sense._evaluate_fullscreen()
            assert len([e for e in bus.events if e.topic == "sense.window.uia_semantic"]) == 1

            # Normal maximized window suppresses emission and clears dedupe signature
            state["info"] = WindowInfo(hwnd=7002, pid=4243, tid=9, process="code.exe", title="Editor", class_name="Chrome_WidgetWin_1")
            state["rect"] = Rect(0, 0, 1920, 1040)
            state["is_max"] = True
            sense._evaluate_fullscreen()
            assert len([e for e in bus.events if e.topic == "sense.window.uia_semantic"]) == 1

            # Fullscreen suppresses emission
            state["quns"] = QUNS_RUNNING_D3D_FULL_SCREEN
            state["info"] = WindowInfo(hwnd=7003, pid=4244, tid=9, process="game.exe", title="Error Toast", class_name="#32770")
            state["is_max"] = False
            sense._evaluate_fullscreen()
            assert len([e for e in bus.events if e.topic == "sense.window.uia_semantic"]) == 1
        finally:
            await sense.stop()

    asyncio.run(_run())
