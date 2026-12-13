from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from core.memory import HashingEmbedder, MemoryStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_chat_window_warm_palette_mini_rig_mood_strip_activity_and_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ui.chat_window import _CHAT_STYLESHEET, DedicatedChatWindow
    from ui.protocol import CHAT_WINDOW_TITLE

    app = _get_qapp()

    # Warm palette tokens present
    assert "#1A1816" in _CHAT_STYLESHEET
    assert "#23201D" in _CHAT_STYLESHEET
    assert "#35302B" in _CHAT_STYLESHEET

    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("[app]\ndefault_pose = 'chill'\n", encoding="utf-8")

    win = DedicatedChatWindow(ws_worker=None, initial_pose="chill", config_path=cfg_path)
    try:
        assert win.windowTitle() == CHAT_WINDOW_TITLE
        assert win._title_label.text() == "Kiri"
        assert win._mini_rig.width() == 44
        assert win._mini_rig.height() == 44

        # Initial mini-rig key
        key_init = win._mini_rig._render_key
        assert key_init is not None

        # Sync hydrates pose, props, state_vector, ambient_env, activity_status, contract, privacy
        win._on_ws_connected()
        win._on_sync_msg(
            {
                "type": "sync",
                "pose": "copilot",
                "props": ["headphones", "coffee"],
                "snark_locked": False,
                "auto_grounded": False,
                "privacy_mode": True,
                "active_contract": {"goal": "Ship M3-C cleanly"},
                "state_vector": {
                    "axes": {
                        "energy": 0.80,
                        "curiosity": 0.70,
                        "warmth": 0.65,
                        "focus_sync": 0.85,
                        "restlessness": 0.12,
                    },
                    "derived": {
                        "band": "focused_copilot",
                        "tone_mode": "normal",
                        "breath_period_ms": 3920,
                        "blink_interval_ms": 7900,
                    },
                },
                "ambient_env": {
                    "tint_name": "amber_late_night",
                    "tint_hex": "#FFB86C",
                    "tint_alpha": 0.12,
                    "lamp_mode": "warm_amber",
                    "posture_hint": "normal",
                    "cadence_bpm": 100,
                    "tinkering_active": False,
                },
                "activity_status": {
                    "kind": "focus",
                    "label": "Focus: M3-C",
                    "detail": "Deep focus on UI",
                },
            }
        )
        assert win._mini_rig._render_key != key_init
        assert win._mini_rig._props == ["headphones", "coffee"]
        assert "Local Ollama only" in win._input.placeholderText()
        assert "Ship M3-C cleanly" in win._status_label.text()
        assert win._activity_pill.text() == "Focus: M3-C"
        assert win._activity_pill.property("activityKind") == "focus"
        assert "focused_copilot" in win._mood_band_label.text()
        assert "Energy: 80%" in win._mood_strip.toolTip()
        assert "Warmth: 65%" in win._mood_strip.toolTip()
        assert "Focus Sync: 85%" in win._mood_strip.toolTip()
        assert "rgba(255, 184, 108" in win._header.styleSheet()

        # set_pose updates mini-rig and mood border
        prev_border = win._mood_border_hex
        key_before_pose = win._mini_rig._render_key
        win._on_pose_msg({"type": "set_pose", "pose": "hype"})
        assert win._mini_rig._render_key != key_before_pose
        assert win._mood_border_hex != prev_border

        # set_props updates mini-rig (including rsi_wrench)
        key_before_props = win._mini_rig._render_key
        win._on_props_msg({"type": "set_props", "props": ["headphones", "rsi_wrench"]})
        assert win._mini_rig._props == ["headphones", "rsi_wrench"]
        assert win._mini_rig._render_key != key_before_props

        # set_inner_state updates mood strip + derived band/tone
        win._on_inner_state_msg(
            {
                "type": "set_inner_state",
                "axes": {
                    "energy": 0.30,
                    "curiosity": 0.40,
                    "warmth": 0.55,
                    "focus_sync": 0.25,
                    "restlessness": 0.15,
                },
                "derived": {"band": "quiet_sleepy", "tone_mode": "normal"},
            }
        )
        assert "quiet_sleepy" in win._mood_band_label.text()
        assert "Energy: 30%" in win._mood_strip.toolTip()

        # set_ambient_env updates mini-rig tint + lamp
        key_before_amb = win._mini_rig._render_key
        win._on_ambient_env_msg(
            {
                "type": "set_ambient_env",
                "tint_name": "warm_load_glow",
                "tint_hex": "#FF9E64",
                "tint_alpha": 0.08,
                "lamp_mode": "warm_room",
            }
        )
        assert win._mini_rig._render_key != key_before_amb
        assert "warm glow" in win._status_label.text()

        # activity_status updates pill across all 5 canonical kinds
        for kind, label in (
            ("idle", "Idle"),
            ("worker_job", "Auditing diff..."),
            ("rsi", "RSI verifying"),
            ("music", "Listening along"),
            ("focus", "Focus session"),
        ):
            win._on_activity_status_msg(
                {"type": "activity_status", "kind": kind, "label": label, "detail": f"detail:{kind}"}
            )
            assert win._activity_pill.text() == label
            assert win._activity_pill.property("activityKind") == kind
            assert f"detail:{kind}" in win._activity_pill.toolTip()

        # set_auto_grounded flips mood border to grounded sage & updates mini-rig
        key_before_ag = win._mini_rig._render_key
        win._on_auto_grounded_msg({"type": "set_auto_grounded", "active": True})
        assert win._auto_grounded is True
        assert win._mood_border_hex == "#88B89E"
        assert "grounded_steady" in win._mood_band_label.text()
        assert win._mini_rig._grounded is True
        assert win._mini_rig._render_key != key_before_ag

        # Journal button spawns ui/memory_viewer.py --tab journal with single-instance guard
        spawned: list[list[str]] = []

        class _DummyProc:
            def __init__(self, cmd: list[str]) -> None:
                self.cmd = cmd
                self.alive = True

            def poll(self) -> int | None:
                return None if self.alive else 0

        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda cmd, **_kw: spawned.append(cmd) or _DummyProc(cmd),
        )
        win._journal_btn.click()
        win._journal_btn.click()  # blocked while running
        assert len(spawned) == 1
        assert spawned[0][0] == sys.executable
        assert Path(spawned[0][1]).resolve() == (PROJECT_ROOT / "ui" / "memory_viewer.py").resolve()
        assert "--tab" in spawned[0]
        tab_idx = spawned[0].index("--tab")
        assert spawned[0][tab_idx + 1] == "journal"
        assert "--config" in spawned[0]
    finally:
        win.close()
        app.processEvents()


def test_kiri_journal_tab_compatibility_diary_props_and_open_loops(tmp_path: Path) -> None:
    from ui.memory_viewer import (
        KIRI_JOURNAL_TAB_KEY,
        _WARM_JOURNAL_STYLESHEET,
        MemoryViewerWindow,
        apply_tab_selection,
    )

    app = _get_qapp()
    assert "#1A1816" in _WARM_JOURNAL_STYLESHEET
    assert "#23201D" in _WARM_JOURNAL_STYLESHEET
    assert "#35302B" in _WARM_JOURNAL_STYLESHEET

    now = [1_700_000_000.0]
    store = MemoryStore(
        db_path=tmp_path / "journal_test.db",
        embedder=HashingEmbedder(dim=256),
        clock=lambda: now[0],
    )
    store.initialize()
    try:
        # Seed active memories (must be visible via displayed_memories() immediately on init!)
        m_goal = store.add_memory("goals", "Finish Kiri's Journal UI", provenance="user_explicit", importance=8)
        m_legacy_digest = store.add_memory(
            "session_logs",
            "Legacy digest: refactored WS bridge cleanly.",
            provenance="assistant_inferred",
            importance=6,
            metadata={"kind": "episodic_digest", "digest_date": "2026-12-10"},
        )
        # Seed overlapping legacy digest date that should be deduplicated by episodic_diary
        store.add_memory(
            "session_logs",
            "Older duplicate digest for 2026-12-12",
            provenance="assistant_inferred",
            importance=5,
            metadata={"kind": "episodic_digest", "digest_date": "2026-12-12"},
        )
        store.upsert_episodic_diary(
            diary_date="2026-12-12",
            entry_text="Today we tightened the workspace jail and kept tests green.",
            mood_snapshot={"band": "focused_copilot", "warmth": 0.72},
            highlights=["Hardened path jail", "Zero regressions"],
        )

        # Seed open_loops: 1 open, 1 surfaced with active cooldown, 1 already resolved
        loop_open = store.create_open_loop(
            topic="Bench overlay RSS after manifest changes",
            context_summary="Verify < 60 MB ceiling holds.",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=8,
            now=now[0],
        )
        loop_surfaced = store.create_open_loop(
            topic="Review asyncio task cleanup",
            context_summary="Check shutdown drain ordering.",
            source_type="focus_session",
            source_trust="system_observed",
            priority=6,
            now=now[0],
        )
        store.surface_open_loop(loop_surfaced["id"], cooldown_s=3600.0, now=now[0])

        loop_closed = store.create_open_loop(
            topic="Already resolved thread",
            context_summary="Should not appear in Journal active cards.",
            source_type="diary",
            source_trust="assistant_inferred",
            priority=3,
            now=now[0],
        )
        store.resolve_open_loop(loop_closed["id"], status="resolved", now=now[0])

        win = MemoryViewerWindow(store, owns_store=False)
        try:
            # 1. Tab index 0 is Kiri's Journal and stack indices 0..4 match compatibility contract
            assert win.category_tabs.tabData(0) == KIRI_JOURNAL_TAB_KEY
            assert win.is_journal_view() is True
            assert win._view_stack.indexOf(win._memories_page) == 0
            assert win._view_stack.indexOf(win._activity_page) == 1
            assert win._view_stack.indexOf(win._jobs_page) == 2
            assert win._view_stack.indexOf(win._rsi_page) == 3
            assert win._view_stack.indexOf(win._journal_page) == 4
            assert win._view_stack.currentIndex() == 4

            # Compatibility rule: selected_category() is None on Journal, set_category_filter(None) selects "All",
            # and displayed_memories() already has active memories populated on init!
            assert win.selected_category() is None
            init_ids = {m.id for m in win.displayed_memories()}
            assert {m_goal.id, m_legacy_digest.id}.issubset(init_ids)

            # 2. Familiarity shelf (initially New Roommate)
            assert win.journal_tier_badge.text() == "New Roommate"
            assert win._prop_chip_widgets["coffee"].property("unlocked") is True
            assert win._prop_chip_widgets["headphones"].property("unlocked") is False

            # Upgrade engagement to Settled In & refresh
            for day_idx in range(7):
                store.record_daily_engagement(
                    f"2026-12-{10 + day_idx:02d}",
                    trusted_chats_delta=5,
                    meaningful_chats_delta=4,
                    sessions_completed_delta=1,
                    focus_minutes_delta=25.0,
                )
            win.refresh_journal()
            assert win.journal_tier_badge.text() == "Settled In"
            assert win._prop_chip_widgets["headphones"].property("unlocked") is True
            assert win._prop_chip_widgets["rsi_wrench"].property("unlocked") is True

            # 3. Episodic diary + legacy episodic_digest deduplicated by date
            diary_rows = win.displayed_diary_entries()
            assert [d["diary_date"] for d in diary_rows] == ["2026-12-12", "2026-12-10"]
            assert "tightened the workspace jail" in diary_rows[0]["entry_text"]
            assert "Legacy digest" in diary_rows[1]["entry_text"]

            # 4. Open loops cards (open & surfaced only, active cooldown shown)
            loops = win.displayed_open_loops()
            assert {l["id"] for l in loops} == {loop_open["id"], loop_surfaced["id"]}
            assert len(win._open_loop_cards) == 2
            surfaced_card = next(c for c in win._open_loop_cards if c.loop_id == loop_surfaced["id"])
            assert surfaced_card.cooldown_label is not None
            assert "Cooldown active until" in surfaced_card.cooldown_label.text()

            changes: list[bool] = []
            win.memories_changed.connect(lambda: changes.append(True))

            # Mark Resolved via card button
            open_card = next(c for c in win._open_loop_cards if c.loop_id == loop_open["id"])
            open_card.resolve_btn.click()
            app.processEvents()
            assert len(changes) == 1
            assert [l["id"] for l in win.displayed_open_loops()] == [loop_surfaced["id"]]
            assert store.list_open_loops(statuses=("resolved",)) != []

            # Dismiss via card button
            surfaced_card2 = win._open_loop_cards[0]
            surfaced_card2.dismiss_btn.click()
            app.processEvents()
            assert len(changes) == 2
            assert win.displayed_open_loops() == []
            assert store.list_open_loops(statuses=("dismissed",))[0]["id"] == loop_surfaced["id"]

            # 5. Tab switching & set_category_filter(None) selects "All" (not Journal)
            win.set_category_filter(None)
            assert win.is_journal_view() is False
            assert win._view_stack.currentIndex() == 0
            assert win.category_tabs.tabText(win.category_tabs.currentIndex()) == "All"

            apply_tab_selection(win, "activity")
            assert win.is_activity_log_view() is True
            apply_tab_selection(win, "jobs")
            assert win.is_jobs_view() is True
            apply_tab_selection(win, "rsi")
            assert win.is_rsi_view() is True
            apply_tab_selection(win, "journal")
            assert win.is_journal_view() is True
        finally:
            win.close()
            app.processEvents()
    finally:
        store.close()


def test_memory_viewer_cli_tab_journal_subprocess(tmp_path: Path) -> None:
    db_file = tmp_path / "cli_journal.db"
    cfg_file = tmp_path / "plugins.toml"
    cfg_file.write_text(
        f'[memory]\nenabled = true\ndb_path = "{db_file.as_posix()}"\nembedder_backend = "hash"\n',
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            str(PROJECT_ROOT / "ui" / "memory_viewer.py"),
            "--config",
            str(cfg_file),
            "--db",
            str(db_file),
            "--tab",
            "journal",
        ],
        cwd=str(PROJECT_ROOT),
    )
    try:
        time.sleep(0.9)
        assert proc.poll() is None, f"memory_viewer.py --tab journal exited early with {proc.poll()}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)


def test_chat_ws_worker_v2_signal_routing_into_window() -> None:
    import asyncio
    import threading
    from websockets.asyncio.server import serve
    from ui.chat_window import ChatWsWorker, DedicatedChatWindow

    app = _get_qapp()
    ready = threading.Event()
    port_holder: list[int] = []

    async def _server_main() -> None:
        async def _handler(ws: Any) -> None:
            await ws.send(
                json.dumps(
                    {
                        "type": "sync",
                        "pose": "chill",
                        "visible": True,
                        "suspend_render": False,
                        "props": ["coffee"],
                        "snark_locked": False,
                        "privacy_mode": False,
                    }
                )
            )
            # Wait briefly for hello + history request then push v2 frames
            await asyncio.sleep(0.08)
            for frame in (
                {"type": "set_props", "props": ["headphones", "rsi_wrench"]},
                {
                    "type": "set_inner_state",
                    "axes": {
                        "energy": 0.61,
                        "curiosity": 0.77,
                        "warmth": 0.68,
                        "focus_sync": 0.72,
                        "restlessness": 0.14,
                    },
                    "derived": {"band": "focused_copilot", "tone_mode": "normal"},
                },
                {
                    "type": "set_ambient_env",
                    "tint_name": "amber_late_night",
                    "tint_hex": "#FFB86C",
                    "tint_alpha": 0.12,
                    "lamp_mode": "warm_amber",
                },
                {
                    "type": "activity_status",
                    "kind": "rsi",
                    "label": "RSI: verifying",
                    "detail": "Running gate checks",
                },
                {"type": "set_auto_grounded", "active": True},
            ):
                await ws.send(json.dumps(frame))
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)

        async with serve(_handler, "127.0.0.1", 0) as server:
            port_holder.append(int(server.sockets[0].getsockname()[1]))
            ready.set()
            await asyncio.sleep(1.2)

    srv_thread = threading.Thread(target=lambda: asyncio.run(_server_main()), daemon=True)
    srv_thread.start()
    assert ready.wait(timeout=3.0)

    worker = ChatWsWorker(ws_url=f"ws://127.0.0.1:{port_holder[0]}", initial_pose="chill")
    win = DedicatedChatWindow(ws_worker=worker, initial_pose="chill")
    try:
        worker.start()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            app.processEvents()
            if (
                win._auto_grounded
                and win._activity_pill.text() == "RSI: verifying"
                and win._mini_rig._props == ["headphones", "rsi_wrench"]
            ):
                break
            time.sleep(0.02)

        assert win._connected is True
        assert win._mini_rig._props == ["headphones", "rsi_wrench"]
        assert win._activity_pill.text() == "RSI: verifying"
        assert win._activity_pill.property("activityKind") == "rsi"
        assert win._auto_grounded is True
        assert win._mood_border_hex == "#88B89E"
        assert "Curiosity: 77%" in win._mood_strip.toolTip()
    finally:
        win.close()
        app.processEvents()
        srv_thread.join(timeout=2.0)


def test_mood_strip_tooltip_enriches_affect_summary_and_keeps_5_bars(tmp_path: Path) -> None:
    from ui.chat_window import DedicatedChatWindow

    app = _get_qapp()
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("[app]\ndefault_pose = 'chill'\n", encoding="utf-8")

    win = DedicatedChatWindow(ws_worker=None, initial_pose="chill", config_path=cfg_path)
    try:
        # 1. String affect_summary over sync preserves 5 E/C/W/F/R bars & enriches tooltip
        win._on_sync_msg(
            {
                "type": "sync",
                "pose": "chill",
                "state_vector": {
                    "axes": {
                        "energy": 0.64,
                        "curiosity": 0.58,
                        "warmth": 0.71,
                        "focus_sync": 0.45,
                        "restlessness": 0.22,
                    },
                    "derived": {
                        "band": "warm_chill",
                        "tone_mode": "normal",
                        "breath_period_ms": 4450,
                        "blink_interval_ms": 6350,
                        "affect_summary": (
                            "Valence: +0.34 | Arousal: 42% | "
                            "Vagal Stability: 1.32 | Relational Security: 68%"
                        ),
                    },
                },
            }
        )
        assert set(win._mood_axis_fills.keys()) == {
            "energy",
            "curiosity",
            "warmth",
            "focus_sync",
            "restlessness",
        }
        tip1 = win._mood_strip.toolTip()
        assert "Energy: 64%" in tip1
        assert "Warmth: 71%" in tip1
        assert "Valence: +0.34" in tip1
        assert "Arousal: 42%" in tip1
        assert "Vagal Stability: 1.32" in tip1
        assert "Relational Security: 68%" in tip1

        # 2. Dict affect_summary over set_inner_state also formats cleanly
        win._on_inner_state_msg(
            {
                "type": "set_inner_state",
                "axes": {
                    "energy": 0.35,
                    "curiosity": 0.40,
                    "warmth": 0.52,
                    "focus_sync": 0.30,
                    "restlessness": 0.48,
                },
                "derived": {
                    "band": "quiet_sleepy",
                    "tone_mode": "normal",
                    "affect_summary": {
                        "valence": -0.25,
                        "arousal": 0.61,
                        "vagal_stability": 0.94,
                        "relational_security": 0.62,
                    },
                },
            }
        )
        tip2 = win._mood_strip.toolTip()
        assert "Energy: 35%" in tip2
        assert "Valence: -0.25" in tip2
        assert "Arousal: 61%" in tip2
        assert "Vagal Stability: 0.94" in tip2
        assert "Relational Security: 62%" in tip2
    finally:
        win.close()
        app.processEvents()
