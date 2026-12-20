from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication
import pytest

from scripts import install_startup
from ui import overlay as overlay_mod
from ui import protocol, workbench_host, ws_lite
from ui.quick_reply import (
    QuickReplyBar,
    _CodeSegmentCard,
    _split_markdown_blocks,
    clamp_quick_reply_position,
    compute_spotlight_position,
    render_spotlight_prose_html,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


# ── 1. QuickReplyBar v5 Spotlight: 620px, Context Chip, Streaming, Markdown/Code Cards ──


def test_quick_reply_spotlight_620px_position_context_chip_and_stays_open_on_submit() -> None:
    app = _get_qapp()
    bar = QuickReplyBar()
    try:
        assert bar.width() == 620

        # Centered horizontally at ~20% screen height
        sx, sy = compute_spotlight_position((0, 0, 1920, 1080), (620, 68))
        assert sx == (1920 - 620) // 2
        assert 180 <= sy <= 240

        # Legacy clamp helper remains backward-compatible
        cx, cy = clamp_quick_reply_position((1750, 900, 128, 128), (0, 0, 1920, 1040), (620, 68))
        assert 0 <= cx <= 1920 - 620
        assert 0 <= cy <= 1040 - 68

        # Active window context chip updates button label/tooltip & active-window metadata
        bar.set_active_window_context("overlay.py - Personal AI", process="Code.exe", hwnd=9911)
        assert bar._active_win_process == "Code.exe"
        assert bar._active_win_hwnd == 9911
        assert "Code" in bar._vision_btn.text() or "Code" in bar._vision_btn.toolTip()

        # Submitting keeps Spotlight open for live streaming and carries rich payload
        spotlight_events: list[dict[str, Any]] = []
        legacy_events: list[tuple[str, bool]] = []
        bar.spotlight_submitted.connect(lambda payload: spotlight_events.append(dict(payload)))
        bar.submitted.connect(lambda text, include_screen: legacy_events.append((text, include_screen)))

        bar.show()
        bar._vision_btn.setChecked(True)
        bar._input.setText("Explain this diff")
        bar._on_submit()
        app.processEvents()

        assert bar.isVisible() is True
        assert len(spotlight_events) == 1
        assert spotlight_events[0]["text"] == "Explain this diff"
        assert spotlight_events[0]["include_vision"] is True
        assert spotlight_events[0]["stream_mode"] is True
        assert spotlight_events[0]["surface"] == "spotlight"
        assert spotlight_events[0]["active_window"]["process"] == "Code.exe"
        assert legacy_events == [("Explain this diff", True)]
    finally:
        bar.close()
        bar.deleteLater()
        app.processEvents()


def test_quick_reply_spotlight_live_streaming_markdown_code_cards_copy_and_esc() -> None:
    app = _get_qapp()

    # Pure markdown helpers
    blocks = _split_markdown_blocks("Here is **bold** and `code`:\n\n```python\nx = 1 + 2\nprint(x)\n```\nDone.")
    assert [kind for kind, _lang, _body in blocks] == ["prose", "code", "prose"]
    assert blocks[1][1] == "python"
    assert "x = 1 + 2" in blocks[1][2]

    html = render_spotlight_prose_html("Check **bold**, *italics*, and `inline_fn()`")
    assert ">bold</b>" in html
    assert "<i>italics</i>" in html
    assert "inline_fn()" in html

    bar = QuickReplyBar()
    try:
        bar.show()
        bar.start_stream("stream-42")
        assert bar.is_streaming is True

        bar.append_thinking_delta("Inspecting tests...")
        assert "Inspecting tests..." in bar._thinking_buffer

        bar.set_tool_status("code_search", "running", "Scanning ui/")
        assert "Scanning ui/" in bar._status_pill.text()

        # First Esc while streaming cancels stream without hiding Spotlight
        cancels: list[tuple[str, str]] = []
        bar.cancel_stream_requested.connect(lambda tid, sid: cancels.append((tid, sid)))
        esc_ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        bar.keyPressEvent(esc_ev)
        assert cancels == [(bar._thread_id, "stream-42")]
        assert bar.isVisible() is True

        # Stream markdown with fenced code card -> renders _CodeSegmentCard
        md_answer = "Fix applied:\n\n```python\ndef hi():\n    return 42\n```\nAll green."
        bar.append_stream_delta(md_answer)
        bar.finish_stream(md_answer)
        assert bar.is_streaming is False
        assert bar._stream_buffer == md_answer

        code_cards = bar.findChildren(_CodeSegmentCard)
        assert len(code_cards) >= 1
        assert "def hi():" in code_cards[0]._code

        # Copy answer writes markdown text to clipboard
        bar.copy_stream_answer()
        cb = QApplication.clipboard()
        if cb is not None:
            assert cb.text() == md_answer

        # Reset thread clears stream state and assigns fresh thread id
        old_tid = bar._thread_id
        bar.reset_thread()
        assert bar._thread_id != old_tid
        assert bar._stream_buffer == ""
    finally:
        bar.close()
        bar.deleteLater()
        app.processEvents()


# ── 2. AvatarOverlay: 164x42 Compact HUD, Subagent Set Dedupe, Hotkey Decoupling, Menu ──


def test_avatar_overlay_compact_hud_164x42_and_subagent_set_dedupe(tmp_path: Path) -> None:
    app = _get_qapp()
    prefs_file = tmp_path / "overlay_prefs.json"
    worker = overlay_mod.WsClientWorker(ws_url="ws://127.0.0.1:18765", initial_pose="chill")
    ov = overlay_mod.AvatarOverlay(ws_worker=worker, prefs_path=prefs_file)
    try:
        full_size = (ov.width(), ov.height())
        assert full_size[0] >= 100 and full_size[1] >= 100

        # Toggle into 164x42 compact HUD mode
        ov.set_compact_mode(True)
        assert ov._compact_mode is True
        assert (ov.width(), ov.height()) == (164, 42)
        assert prefs_file.exists()

        # Toggle back to full sprite dimensions
        ov.toggle_compact_mode()
        assert ov._compact_mode is False
        assert (ov.width(), ov.height()) == full_size

        # Subagent set deduplication prevents double-counting duplicate "running" updates
        assert ov._active_subagents == 0
        ov._on_v2_msg({"type": "subagent_update", "subagent": {"id": "sub-1", "status": "running"}})
        ov._on_v2_msg({"type": "subagent_update", "subagent": {"id": "sub-1", "status": "running"}})
        ov._on_v2_msg({"type": "subagent_update", "subagent": {"id": "sub-2", "status": "spawning"}})
        assert ov._active_subagents == 2
        assert ov._active_subagent_ids == {"sub-1", "sub-2"}

        ov._on_v2_msg({"type": "subagent_update", "subagent": {"id": "sub-1", "status": "completed"}})
        assert ov._active_subagents == 1
        assert ov._active_subagent_ids == {"sub-2"}

        ov._on_v2_msg({"type": "subagent_update", "subagent": {"id": "sub-2", "status": "failed"}})
        assert ov._active_subagents == 0

        # Spotlight hotkey stays functional even when sprite is manually hidden
        ov._manual_hidden = True
        ov.toggle_quick_reply()
        assert ov._quick_reply is not None
        assert ov._quick_reply.isVisible() is True
    finally:
        ov.close()
        app.processEvents()


def test_avatar_overlay_menu_routes_memory_and_studio_to_workbench(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _get_qapp()
    opened_routes: list[tuple[str, str]] = []
    worker = overlay_mod.WsClientWorker(ws_url="ws://127.0.0.1:18765", initial_pose="chill")
    ov = overlay_mod.AvatarOverlay(ws_worker=worker)
    try:
        monkeypatch.setattr(ov, "open_workbench", lambda route="chat", thread_id="": opened_routes.append((route, thread_id)))
        ov._on_open_memory_viewer()
        ov._on_open_settings_studio()
        assert opened_routes == [("memory", ""), ("studio", "")]
    finally:
        ov.close()
        app.processEvents()


# ── 3. SpeechBubbleWindow: DPR-Aware Rich Text (Emoji + Inline Code) & [Reply] Pill ──


def test_speech_bubble_window_rich_text_emoji_inline_code_and_reply_pill() -> None:
    app = _get_qapp()
    bubble = overlay_mod.SpeechBubbleWindow(max_width=300)
    try:
        replied: list[str] = []
        bubble.reply_requested.connect(lambda txt: replied.append(txt))

        msg = "Tests passed 🎉 — run `pytest -q` and **ship it**!"
        bubble.show_message(
            text=msg,
            mood="hype",
            duration_ms=5000,
            avatar_rect=(1700, 880, 128, 128),
            avail_rect=(0, 0, 1920, 1040),
        )
        app.processEvents()

        assert bubble.isVisible() is True
        assert bubble.width() <= 300
        assert bubble._text == msg

        # Verify rich-text HTML formatting includes inline code, bold, and emoji
        rich_html = overlay_mod._bubble_text_to_rich_html(msg)
        assert "pytest -q" in rich_html
        assert "ship it" in rich_html
        assert "🎉" in rich_html

        # Triggering reply emits reply_requested with the bubble text
        bubble.reply_requested.emit(msg)
        assert replied == [msg]
    finally:
        bubble.close()
        app.processEvents()


# ── 4. ws_lite Fast XOR Masking Round-Trip up to 256 KB & 8 MiB Frame Limit ──


def test_ws_lite_fast_xor_masking_roundtrip_and_8mib_limit() -> None:
    assert ws_lite.DEFAULT_MAX_FRAME_SIZE == 8_388_608

    mask = b"\x37\xfa\x21\x3d"
    for size in (0, 1, 2, 3, 4, 5, 7, 15, 16, 17, 1023, 65537, 262144):
        payload = bytes((i * 31 + 7) & 0xFF for i in range(size))
        masked = ws_lite._mask_ws_payload(payload, mask)
        assert len(masked) == size
        # Spot-check against naive reference XOR on small/medium payloads
        if size <= 1024:
            expected = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            assert masked == expected
        else:
            # Verify first 64 and last 64 bytes match reference XOR
            for i in (*range(64), *range(size - 64, size)):
                assert masked[i] == (payload[i] ^ mask[i & 3])
        # Double-masking must round-trip identically
        unmasked = ws_lite._mask_ws_payload(masked, mask)
        assert unmasked == payload


# ── 5. scripts/install_startup.py Targets launcher.py ──


def test_install_startup_vbs_targets_launcher_py(tmp_path: Path) -> None:
    vbs = install_startup.build_vbs_launcher(tmp_path, tmp_path / ".venv" / "Scripts" / "pythonw.exe")
    assert "launcher.py" in vbs
    assert "main.py" not in vbs


# ── 6. ui/workbench_host.py CLI Flags, Initial URL Builder, & WorkbenchJsApi ──


def test_workbench_host_cli_flags_url_builder_and_js_api() -> None:
    # Verify --help exposes all v5 CLI flags
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "ui" / "workbench_host.py"), "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        cwd=str(PROJECT_ROOT),
    )
    assert proc.returncode == 0
    help_text = proc.stdout + proc.stderr
    for flag in ("--route", "--thread", "--framed", "--preload-hidden", "--quit", "--smoke-test"):
        assert flag in help_text, f"Missing CLI flag {flag} in workbench_host.py --help"

    # Initial URL builder encodes route & thread cleanly
    url = workbench_host._build_initial_url("http://127.0.0.1:8766/", route="memory", thread_id="thr_abc")
    assert "memory" in url
    assert "thr_abc" in url

    # WorkbenchJsApi surface (bound to a controller stub)
    class _DummyCtrl:
        frameless = True
        def get_window_state(self) -> dict[str, Any]:
            return {"frameless": True, "maximized": False, "always_on_top": False}

    api = workbench_host.WorkbenchJsApi(_DummyCtrl())  # type: ignore[arg-type]
    assert api.is_frameless() is True
    st = api.get_window_state()
    assert st["frameless"] is True
    for method_name in (
        "is_frameless",
        "get_window_state",
        "minimize",
        "toggle_maximize",
        "close_or_hide",
        "hide_to_tray",
        "toggle_always_on_top",
        "start_drag",
        "begin_resize",
    ):
        assert callable(getattr(api, method_name, None)), f"WorkbenchJsApi missing {method_name}"


# ── 7. ui/protocol.py v5 Builders & SNIP_OVERLAY_WINDOW_TITLE ──


def test_protocol_v5_builders_and_snip_overlay_title() -> None:
    assert protocol.SNIP_OVERLAY_WINDOW_TITLE == "KiriScreenSnipOverlay"
    assert protocol.SNIP_OVERLAY_WINDOW_TITLE in protocol.COMPANION_WINDOW_TITLES

    frames = [
        protocol.msg_chat_stream_thinking(stream_id="s1", delta="pondering...", thread_id="t1", surface="spotlight"),
        protocol.msg_workbench_navigate(route="studio", thread_id="t1"),
        protocol.msg_voice_ptt_toggle(active=True, reason="spotlight"),
        protocol.msg_quick_reply(
            text="fix this",
            include_vision=True,
            stream_mode=True,
            surface="spotlight",
            thread_id="t1",
            attachments=["C:/tmp/snip.png"],
            context_refs=[{"path": "ui/overlay.py"}],
            active_window={"process": "Code.exe", "title": "overlay.py"},
        ),
        protocol.msg_chat_send(
            text="hello",
            thread_id="t1",
            stream_mode=True,
            surface="spotlight",
            attachments=["C:/tmp/a.txt"],
            context_refs=[{"path": "ui/quick_reply.py"}],
        ),
        protocol.msg_chat_cancel(thread_id="t1", stream_id="s1"),
    ]
    for frame in frames:
        raw = protocol.encode_message(frame)
        decoded = protocol.decode_message(raw)
        assert decoded is not None
        assert decoded["type"] == frame["type"]

    # Check specific v5 fields round-tripped cleanly
    qr = protocol.decode_message(protocol.encode_message(frames[3]))
    assert qr is not None
    assert qr["stream_mode"] is True
    assert qr["surface"] == "spotlight"
    assert qr["thread_id"] == "t1"
    assert qr["context_refs"] == [{"path": "ui/overlay.py"}]
    assert qr["active_window"]["process"] == "Code.exe"


# ── 8. Strict ui/overlay.py AST Import Allowlist & Deleted Legacy Windows ──


def test_overlay_strict_ast_import_allowlist_and_legacy_windows_deleted() -> None:
    # Deleted legacy split-brain PySide6 windows must not exist
    for deleted in ("ui/chat_window.py", "ui/memory_viewer.py", "ui/settings_studio.py"):
        assert not (PROJECT_ROOT / deleted).exists(), f"Legacy window still exists: {deleted}"

    overlay_path = PROJECT_ROOT / "ui" / "overlay.py"
    tree = ast.parse(overlay_path.read_text(encoding="utf-8"), filename=str(overlay_path))

    stdlib_names = set(sys.stdlib_module_names) - {"sqlite3"}
    allowed_pyside_sub = {"QtCore", "QtGui", "QtWidgets"}
    allowed_ui_sub = {"protocol", "ws_lite", "quick_reply"}

    top_level_nodes = set(tree.body)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                root = parts[0]
                if root == "PySide6":
                    assert len(parts) >= 2 and parts[1] in allowed_pyside_sub, f"Disallowed PySide6 import: {alias.name}"
                elif root == "ui":
                    assert len(parts) >= 2 and parts[1] in allowed_ui_sub, f"Disallowed ui import: {alias.name}"
                    if parts[1] == "quick_reply":
                        assert node not in top_level_nodes, "ui.quick_reply must be lazily imported in ui/overlay.py"
                else:
                    assert root in stdlib_names, f"Disallowed import in ui/overlay.py: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            parts = mod.split(".")
            root = parts[0]
            if root == "PySide6":
                if len(parts) == 1:
                    for alias in node.names:
                        assert alias.name in allowed_pyside_sub, f"Disallowed PySide6 import: {alias.name}"
                else:
                    assert parts[1] in allowed_pyside_sub, f"Disallowed PySide6 submodule: {mod}"
            elif root == "ui":
                if len(parts) == 1:
                    for alias in node.names:
                        assert alias.name in allowed_ui_sub, f"Disallowed ui import: {alias.name}"
                else:
                    assert parts[1] in allowed_ui_sub, f"Disallowed ui submodule: {mod}"
                    # ui.quick_reply MUST remain lazily imported (not top-level) to protect cold RSS
                    if parts[1] == "quick_reply":
                        assert node not in top_level_nodes, "ui.quick_reply must be lazily imported in ui/overlay.py"
            else:
                assert root in stdlib_names, f"Disallowed from-import in ui/overlay.py: {mod}"
