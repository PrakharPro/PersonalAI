from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from core.affect import KiriAffectEngine
from core.memory import HashingEmbedder, MemoryStore, compute_v2_familiarity_tier
from core.state import CompanionState

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_spotlight_obsidian_palette_context_chip_streaming_and_workbench_expand() -> None:
    from ui.quick_reply import QuickReplyBar

    app = _get_qapp()
    bar = QuickReplyBar()
    try:
        assert bar.width() == 620
        assert bar.is_streaming is False

        # Active window context chip updates _vision_btn label/tooltip cleanly
        bar.set_active_window_context("quick_reply.py - Personal AI", process="Code.exe", hwnd=4242)
        assert "Code" in bar._vision_btn.text() or "Code" in bar._vision_btn.toolTip()

        # Submit emits spotlight_submitted without hiding the Spotlight surface
        submitted_payloads: list[dict[str, Any]] = []
        bar.spotlight_submitted.connect(lambda p: submitted_payloads.append(dict(p)))
        bar.show()
        bar._input.setText("Summarize the failing test")
        bar._on_submit()
        assert len(submitted_payloads) == 1
        assert submitted_payloads[0]["text"] == "Summarize the failing test"
        assert submitted_payloads[0]["stream_mode"] is True
        assert submitted_payloads[0]["surface"] == "spotlight"
        assert bar.isVisible() is True

        # Live streaming lifecycle: thinking -> tool status -> markdown + fenced code -> finish
        bar.start_stream("s-1")
        assert bar.is_streaming is True
        bar.append_thinking_delta("Checking logs...")
        bar.set_tool_status("code_search", "running", "Searching ui/")
        bar.append_stream_delta("Found it:\n\n```python\nprint('ok')\n```\n")
        bar.finish_stream("Found it:\n\n```python\nprint('ok')\n```")
        assert bar.is_streaming is False
        assert "Found it:" in bar._stream_buffer

        # Expand in Workbench signal carries ("chat", thread_id)
        expanded: list[tuple[str, str]] = []
        bar.expand_workbench_requested.connect(lambda route, tid: expanded.append((route, tid)))
        bar._on_expand_in_workbench()
        assert len(expanded) == 1
        assert expanded[0][0] == "chat"
        assert expanded[0][1] == bar._thread_id
    finally:
        bar.close()
        app.processEvents()


def test_kiri_journal_store_familiarity_diary_and_open_loops(tmp_path: Path) -> None:
    """v5 Journal data layer (rendered inside the unified Web Workbench Memory/Journal view)."""
    now = [1_700_000_000.0]
    store = MemoryStore(
        db_path=tmp_path / "journal_test.db",
        embedder=HashingEmbedder(dim=256),
        clock=lambda: now[0],
    )
    store.initialize()
    try:
        m_goal = store.add_memory("goals", "Finish Kiri's Journal UI", provenance="user_explicit", importance=8)
        m_legacy_digest = store.add_memory(
            "session_logs",
            "Legacy digest: refactored WS bridge cleanly.",
            provenance="assistant_inferred",
            importance=6,
            metadata={"kind": "episodic_digest", "digest_date": "2026-12-10"},
        )
        store.upsert_episodic_diary(
            diary_date="2026-12-12",
            entry_text="Today we unified the Workbench and kept tests green.",
            mood_snapshot={"band": "focused_copilot", "warmth": 0.72},
            highlights=["Unified Workbench", "Zero regressions"],
        )

        # Active memories visible immediately
        active_ids = {m.id for m in store.list_memories(limit=50)}
        assert {m_goal.id, m_legacy_digest.id}.issubset(active_ids)

        # Familiarity starts at "new" and upgrades to "settled" after 7 active engagement days
        fam_init = store.get_v2_engagement_summary()
        assert fam_init["v2_tier"] == "new"
        assert "coffee" in fam_init["unlocked_props"]

        for day_idx in range(7):
            store.record_daily_engagement(
                f"2026-12-{10 + day_idx:02d}",
                trusted_chats_delta=5,
                meaningful_chats_delta=4,
                sessions_completed_delta=1,
                focus_minutes_delta=25.0,
            )
        fam_up = store.get_v2_engagement_summary()
        assert fam_up["qualified_days"] >= 7
        assert fam_up["v2_tier"] == "settled"
        assert "headphones" in fam_up["unlocked_props"]

        # Episodic diary persisted cleanly
        diary_rows = store.list_episodic_diary(limit=10)
        assert [d["diary_date"] for d in diary_rows] == ["2026-12-12"]
        assert "unified the Workbench" in diary_rows[0]["entry_text"]

        # Open loops lifecycle: open -> surfaced -> resolved / dismissed
        loop_open = store.create_open_loop(
            topic="Bench overlay RSS after v5 upgrades",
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

        active_loops = store.list_open_loops(statuses=("open", "surfaced"))
        assert {l["id"] for l in active_loops} == {loop_open["id"], loop_surfaced["id"]}

        store.resolve_open_loop(loop_open["id"], status="resolved", now=now[0])
        assert [l["id"] for l in store.list_open_loops(statuses=("open", "surfaced"))] == [loop_surfaced["id"]]
        assert store.list_open_loops(statuses=("resolved",))[0]["id"] == loop_open["id"]

        store.resolve_open_loop(loop_surfaced["id"], status="dismissed", now=now[0])
        assert store.list_open_loops(statuses=("open", "surfaced")) == []
        assert store.list_open_loops(statuses=("dismissed",))[0]["id"] == loop_surfaced["id"]
    finally:
        store.close()


def test_overlay_open_workbench_routes_memory_and_studio_without_legacy_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ui.overlay as overlay_mod

    app = _get_qapp()
    assert not (PROJECT_ROOT / "ui" / "chat_window.py").exists()
    assert not (PROJECT_ROOT / "ui" / "memory_viewer.py").exists()
    assert not (PROJECT_ROOT / "ui" / "settings_studio.py").exists()

    spawned: list[list[str]] = []

    class _DummyProc:
        def poll(self) -> int | None:
            return None

    monkeypatch.setattr(overlay_mod, "_try_wake_warm_workbench_ipc", lambda **_kw: False)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **_kw: spawned.append(list(cmd)) or _DummyProc(),
    )

    worker = overlay_mod.WsClientWorker(ws_url="ws://127.0.0.1:18765", initial_pose="chill")
    overlay = overlay_mod.AvatarOverlay(ws_worker=worker)
    try:
        overlay.open_workbench("memory")
        assert len(spawned) == 1
        assert Path(spawned[0][1]).resolve() == (PROJECT_ROOT / "ui" / "workbench_host.py").resolve()
        assert "--route" in spawned[0]
        assert spawned[0][spawned[0].index("--route") + 1] == "memory"
    finally:
        overlay.close()
        app.processEvents()


def test_overlay_ws_client_v2_and_v5_signal_routing() -> None:
    from websockets.asyncio.server import serve
    from ui.overlay import AvatarOverlay, WsClientWorker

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
                {"type": "set_pose", "pose": "copilot"},
            ):
                await ws.send(json.dumps(frame))
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.3)

        async with serve(_handler, "127.0.0.1", 0) as server:
            port_holder.append(int(server.sockets[0].getsockname()[1]))
            ready.set()
            await asyncio.sleep(1.5)

    srv_thread = threading.Thread(target=lambda: asyncio.run(_server_main()), daemon=True)
    srv_thread.start()
    assert ready.wait(timeout=3.0)

    ws_url = f"ws://127.0.0.1:{port_holder[0]}"
    worker = WsClientWorker(ws_url=ws_url, initial_pose="chill")
    overlay = AvatarOverlay(ws_worker=worker)
    try:
        worker.start()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            app.processEvents()
            if overlay._pose == "copilot" and set(overlay._active_props) == {"headphones", "rsi_wrench"}:
                break
            time.sleep(0.02)

        assert overlay._pose == "copilot"
        assert set(overlay._active_props) == {"headphones", "rsi_wrench"}
        assert overlay._tint_name == "amber_late_night"
    finally:
        worker.stop()
        overlay.close()
        app.processEvents()
        srv_thread.join(timeout=2.0)


def test_state_vector_5_axes_and_affect_summary_projection() -> None:
    state = CompanionState()
    eng = state.affect_engine
    assert isinstance(eng, KiriAffectEngine)
    eng.n = [0.64, 0.58, 0.71, 0.22, 0.45]
    eng.s_att = 0.68
    state.sync_to_state_vector()

    axes = state.state_vector.axes
    assert set(axes.keys()) == {
        "energy",
        "curiosity",
        "warmth",
        "focus_sync",
        "restlessness",
    }
    summary = eng.affect_summary()
    assert "Valence:" in summary
    assert "Arousal:" in summary
    assert "Energy:" in summary
    assert "Rapport: 68%" in summary
