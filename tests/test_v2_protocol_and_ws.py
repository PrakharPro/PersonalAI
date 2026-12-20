from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from plugins.reactions.avatar_ws import AvatarWsReaction
from scripts import process_sprites
from ui.protocol import (
    PROTOCOL_VERSION,
    VALID_ACTIVITY_KINDS,
    VALID_PROPS,
    VALID_SPATIAL_MODES,
    decode_message,
    encode_message,
    is_valid_activity_kind,
    is_valid_prop,
    is_valid_spatial_mode,
    msg_activity_status,
    msg_avatar_patted,
    msg_avatar_spatial_event,
    msg_get_perf_stats,
    msg_hello,
    msg_perf_stats,
    msg_set_ambient_env,
    msg_set_inner_state,
    msg_set_spatial_mode,
    msg_sync,
    msg_window_geometry,
    normalize_props,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Sprite Processing, Procedural rsi_wrench & Optional Rig Compilation
# ---------------------------------------------------------------------------


def test_rsi_wrench_asset_and_procedural_generator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrench_path = PROJECT_ROOT / "ui" / "assets" / "props" / "rsi_wrench.png"
    assert wrench_path.is_file(), f"Missing generated prop {wrench_path}"

    with Image.open(wrench_path) as im:
        assert im.size == (256, 256)
        assert im.mode == "RGBA"
        arr = np.asarray(im)
        for cx, cy in ((0, 0), (255, 0), (0, 255), (255, 255)):
            assert int(arr[cy, cx, 3]) == 0

        ys, xs = np.nonzero(arr[:, :, 3] > 20)
        assert len(xs) > 300
        sx0, sy0, sx1, sy1 = process_sprites.PROP_SLOTS["rsi_wrench"]
        assert int(xs.min()) >= sx0
        assert int(ys.min()) >= sy0
        assert int(xs.max()) < sx1
        assert int(ys.max()) < sy1

        # Zero green-chroma halo pixels
        rgb = arr[:, :, :3].astype(np.int16)
        green_dom = rgb[:, :, 1] - np.maximum(rgb[:, :, 0], rgb[:, :, 2])
        assert int(((arr[:, :, 3] > 20) & (green_dom > 45)).sum()) == 0

    # Verify process_props() procedurally builds rsi_wrench when raw rsi_wrench.png is absent
    tmp_raw_props = tmp_path / "raw_props"
    tmp_raw_props.mkdir()
    for p in ("coffee", "notebook", "zzz", "headphones"):
        Image.new("RGBA", (64, 64), (200, 140, 90, 255)).save(tmp_raw_props / f"{p}.png")
    tmp_out_props = tmp_path / "out_props"
    monkeypatch.setattr(process_sprites, "RAW_PROPS_DIR", tmp_raw_props)
    monkeypatch.setattr(process_sprites, "PROPS_DIR", tmp_out_props)

    out_props = process_sprites.process_props()
    assert set(out_props.keys()) == set(process_sprites.PROPS)
    assert (tmp_out_props / "rsi_wrench.png").is_file()


def test_compile_kiri_rig_optional_fallback(tmp_path: Path) -> None:
    empty_rig = tmp_path / "empty_kiri"
    empty_rig.mkdir()
    assert process_sprites.compile_kiri_rig(empty_rig) is None
    assert not (empty_rig / "manifest.json").exists()

    rig_dir = tmp_path / "kiri"
    chill_dir = rig_dir / "chill"
    chill_dir.mkdir(parents=True)
    Image.new("RGBA", (256, 256), (180, 180, 220, 255)).save(chill_dir / "base.png")
    Image.new("RGBA", (64, 32), (20, 20, 40, 255)).save(chill_dir / "eyes_open.png")
    Image.new("RGBA", (64, 32), (20, 20, 40, 255)).save(chill_dir / "eyes_blink.png")
    Image.new("RGBA", (48, 24), (160, 80, 90, 255)).save(chill_dir / "mouth_neutral.png")
    props_dir = rig_dir / "props"
    props_dir.mkdir()
    Image.new("RGBA", (256, 256), (200, 120, 60, 255)).save(props_dir / "rsi_wrench.png")

    manifest = process_sprites.compile_kiri_rig(rig_dir)
    assert manifest is not None
    assert manifest["version"] == 2
    assert manifest["fallback"] == "ui/assets"
    assert "chill" in manifest["poses"]
    assert set(manifest["poses"]["chill"]["eyes"].keys()) == {"open", "blink"}
    assert "neutral" in manifest["poses"]["chill"]["mouths"]
    assert "rsi_wrench" in manifest["props"]
    assert (rig_dir / "manifest.json").is_file()


# ---------------------------------------------------------------------------
# 2. ui/protocol.py v2 Builders & Backwards Compatibility
# ---------------------------------------------------------------------------


def test_protocol_v2_constants_and_builders() -> None:
    assert PROTOCOL_VERSION == 2
    assert VALID_PROPS == ("headphones", "coffee", "notebook", "rsi_wrench", "zzz")
    assert VALID_SPATIAL_MODES == ("perched_window", "edge_peek", "taskbar_dock", "free_pinned")
    assert VALID_ACTIVITY_KINDS == ("idle", "focus", "worker_job", "rsi", "music", "project")
    assert is_valid_prop("rsi_wrench") is True
    assert is_valid_spatial_mode("perched_window") is True
    assert is_valid_spatial_mode("floating_orbit") is False
    assert is_valid_activity_kind("rsi") is True
    assert is_valid_activity_kind("project") is True
    assert is_valid_activity_kind("gaming") is False

    assert normalize_props(["zzz", "rsi_wrench", "headphones", "RSI_WRENCH"]) == [
        "headphones",
        "rsi_wrench",
        "zzz",
    ]

    # Backwards-compatible v1 msg_sync call
    v1_sync = msg_sync(pose="chill", visible=True, suspend_render=False, reason="initial")
    assert v1_sync["type"] == "sync"
    assert v1_sync["protocol_version"] == 2
    assert v1_sync["pose"] == "chill"
    assert "state_vector" not in v1_sync
    assert "ambient_env" not in v1_sync

    # Full v2 msg_sync call
    v2_sync = msg_sync(
        pose="copilot",
        visible=True,
        suspend_render=False,
        reason="state_sync",
        auto_grounded=True,
        spatial_mode="perched_window",
        state_vector={"version": 2, "axes": {"energy": 0.6}, "derived": {"band": "grounded_steady"}},
        ambient_env={"tint_name": "amber_late_night", "tint_hex": "#FFB86C", "tint_alpha": 0.12},
        familiarity={"tier": "settled", "v2_tier": "settled", "qualified_days": 8, "days_active": 8, "unlocked_props": ["coffee"]},
        activity_status={"kind": "rsi", "label": "RSI: fix", "detail": "fix"},
        ts=123.0,
    )
    assert v2_sync["auto_grounded"] is True
    assert v2_sync["spatial_mode"] == "perched_window"
    assert v2_sync["state_vector"]["derived"]["band"] == "grounded_steady"
    assert v2_sync["familiarity"]["v2_tier"] == "settled"
    assert v2_sync["activity_status"]["kind"] == "rsi"

    frames = [
        msg_set_inner_state(
            axes={"energy": 0.7, "curiosity": 0.5, "warmth": 0.6, "focus_sync": 0.4, "restlessness": 0.2},
            derived={"band": "warm_chill", "tone_mode": "normal", "breath_period_ms": 4080, "blink_interval_ms": 6100},
            ts=1.0,
        ),
        msg_set_ambient_env(
            tint_name="warm_load_glow",
            tint_hex="#FF9E64",
            tint_alpha=0.08,
            lamp_mode="warm_room",
            posture_hint="curious",
            cadence_bpm=100,
            tinkering_active=True,
            ts=2.0,
        ),
        msg_window_geometry(
            hwnd=42,
            rect_phys=[100, 200, 900, 800],
            mon_rc_phys=[0, 0, 1920, 1080],
            is_maximized=False,
            is_shell=False,
            ts=3.0,
        ),
        msg_set_spatial_mode(mode="edge_peek", reason="maximized", ts=4.0),
        msg_activity_status(kind="worker_job", label="Worker: repo_diff_audit", detail="repo_diff_audit", ts=5.0),
        msg_avatar_patted(pat_count=2, duration_s=1.2, ts=6.0),
        msg_avatar_spatial_event(event="perched", x=640, y=120, edge="top", ts=7.0),
        msg_get_perf_stats(request_id="r1", ts=8.0),
        msg_perf_stats(paint_count=0, active_timers=1, anim_fps=0, request_id="r1", ts=9.0),
    ]
    for frame in frames:
        assert decode_message(encode_message(frame)) == frame

    with pytest.raises(ValueError):
        msg_set_spatial_mode(mode="invalid_mode")
    with pytest.raises(ValueError):
        msg_activity_status(kind="invalid_kind", label="nope")


# ---------------------------------------------------------------------------
# 3. AvatarWsReaction v2 Routing, Hydration, Chat Isolation & Perf Relay
# ---------------------------------------------------------------------------


async def test_avatar_ws_v2_sync_routing_isolation_and_client_events(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    mem = MemoryStore(db_path=tmp_path / "v2_ws.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    mem.record_daily_engagement(
        "2026-12-12",
        trusted_chats_delta=2,
        meaningful_chats_delta=2,
        sessions_completed_delta=1,
    )

    patted_events: list[Event] = []
    spatial_events: list[Event] = []
    bus.subscribe("sense.avatar.patted", lambda ev: patted_events.append(ev))
    bus.subscribe("sense.avatar.spatial", lambda ev: spatial_events.append(ev))

    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 220}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.v2_ws"),
        state=state,
        memory=mem,
    )
    await reaction.start(ctx)
    port = reaction.bound_port

    try:
        from websockets.asyncio.client import connect as async_connect

        async with (
            async_connect(f"ws://127.0.0.1:{port}", proxy=None) as overlay_ws,
            async_connect(f"ws://127.0.0.1:{port}", proxy=None) as chat_ws,
        ):
            ov_sync = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            ch_sync = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ov_sync["protocol_version"] == 2
            assert ch_sync["protocol_version"] == 2
            assert ov_sync["spatial_mode"] == "taskbar_dock"
            assert ov_sync["auto_grounded"] is False
            assert set(ov_sync["state_vector"]["axes"].keys()) == {
                "energy",
                "curiosity",
                "warmth",
                "focus_sync",
                "restlessness",
            }
            assert ov_sync["familiarity"]["qualified_days"] == 1
            assert ov_sync["ambient_env"]["tint_name"] == "daylight_neutral"
            assert ov_sync["activity_status"]["kind"] == "idle"

            await overlay_ws.send(encode_message(msg_hello(pid=101, pose="chill", client="overlay")))
            await chat_ws.send(encode_message(msg_hello(pid=102, pose="chill", client="chat")))
            await asyncio.sleep(0.03)

            # 1. avatar.ambient.set -> set_ambient_env to all clients
            await bus.publish(
                Event(
                    topic="avatar.ambient.set",
                    payload={
                        "tint_name": "amber_late_night",
                        "tint_hex": "#FFB86C",
                        "tint_alpha": 0.12,
                        "lamp_mode": "warm_amber",
                        "posture_hint": "tired",
                        "cadence_bpm": 100,
                        "tinkering_active": False,
                    },
                )
            )
            ov_amb = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            ch_amb = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ov_amb["type"] == "set_ambient_env"
            assert ov_amb["tint_hex"] == "#FFB86C"
            assert ov_amb["cadence_bpm"] == 100
            assert ch_amb["type"] == "set_ambient_env"

            # 2. sense.window.geometry -> window_geometry to all clients
            await bus.publish(
                Event(
                    topic="sense.window.geometry",
                    payload={
                        "hwnd": 777,
                        "rect_phys": [120, 80, 1120, 780],
                        "mon_rc_phys": [0, 0, 1920, 1080],
                        "is_maximized": False,
                        "is_shell": False,
                        "provenance": "external_untrusted",
                    },
                )
            )
            ov_geo = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            ch_geo = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ov_geo["type"] == "window_geometry"
            assert ov_geo["hwnd"] == 777
            assert ov_geo["rect_phys"] == [120, 80, 1120, 780]
            assert ch_geo["type"] == "window_geometry"

            # 3. avatar.spatial_mode.set -> set_spatial_mode to all clients
            await bus.publish(
                Event(topic="avatar.spatial_mode.set", payload={"mode": "perched_window", "reason": "auto"})
            )
            ov_sp = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            ch_sp = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ov_sp["type"] == "set_spatial_mode" and ov_sp["mode"] == "perched_window"
            assert ch_sp["type"] == "set_spatial_mode"

            # 4. avatar.activity.status -> routed ONLY to _chat_clients (never wakes overlay!)
            await bus.publish(
                Event(
                    topic="avatar.activity.status",
                    payload={"kind": "rsi", "label": "RSI: patch", "detail": "patch"},
                )
            )
            ch_act = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ch_act["type"] == "activity_status"
            assert ch_act["kind"] == "rsi"
            assert ch_act["label"] == "RSI: patch"
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(overlay_ws.recv(), timeout=0.15)

            # 5. v5: state.set_auto_grounded is a no-op; explicit snark_lock + state.auto_grounded.set
            # broadcasts sync + set_inner_state with grounded tone
            assert state.set_auto_grounded(True, reason="distress", ttl_s=1800.0) is False
            state.set_snark_lock(True, reason="user_grounded")
            await bus.publish(Event(topic="state.auto_grounded.set", payload={"active": True}))
            ov_ag = [json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0)) for _ in range(2)]
            ch_ag = [json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0)) for _ in range(2)]
            assert {m["type"] for m in ov_ag} == {"sync", "set_inner_state"}
            assert {m["type"] for m in ch_ag} == {"sync", "set_inner_state"}
            inner_ag = [m for m in ov_ag if m["type"] == "set_inner_state"][0]
            assert inner_ag["derived"]["tone_mode"] == "grounded"
            assert inner_ag["derived"]["band"] == "grounded_steady"

            # 6. state.vector.updated -> set_inner_state
            await bus.publish(Event(topic="state.vector.updated", payload={}))
            ov_sv = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            ch_sv = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ov_sv["type"] == "set_inner_state"
            assert ch_sv["type"] == "set_inner_state"

            # 7. Client -> Server: avatar_patted & avatar_spatial_event
            await overlay_ws.send(encode_message(msg_avatar_patted(pat_count=2, duration_s=1.1)))
            await overlay_ws.send(
                encode_message(msg_avatar_spatial_event(event="perched", x=500, y=90, edge="top"))
            )
            await asyncio.sleep(0.05)
            await bus.drain()

            assert state.state_vector.last_event_topic == "avatar.patted"
            assert len(patted_events) == 1
            assert patted_events[0].payload == {"pat_count": 2, "duration_s": 1.1}
            assert len(spatial_events) == 1
            assert spatial_events[0].payload == {"event": "perched", "x": 500, "y": 90, "edge": "top"}

            # Affect update + state.vector.updated broadcasts set_inner_state
            state.affect_engine.n[0] = min(1.0, state.affect_engine.n[0] + 0.15)
            await bus.publish(Event(topic="state.vector.updated", payload={}))
            ov_pat_sv = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            assert ov_pat_sv["type"] == "set_inner_state"
    finally:
        await reaction.stop()
        mem.close()
        state.detach()
        await bus.shutdown()


async def test_avatar_ws_get_perf_stats_relay_and_timeout_fallback() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 220}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.v2_perf_relay"),
        state=state,
    )
    await reaction.start(ctx)
    port = reaction.bound_port

    try:
        from websockets.asyncio.client import connect as async_connect

        # 1. No overlay connected -> immediate fallback perf_stats
        async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as diag_ws:
            _ = json.loads(await asyncio.wait_for(diag_ws.recv(), timeout=2.0))
            await diag_ws.send(encode_message(msg_get_perf_stats(request_id="no-ov")))
            resp = json.loads(await asyncio.wait_for(diag_ws.recv(), timeout=1.0))
            assert resp["type"] == "perf_stats"
            assert resp["request_id"] == "no-ov"
            assert resp["paint_count"] == 0
            assert resp["anim_fps"] == 0

        # 2. Overlay connected (echoing request_id, then omitting request_id)
        async with (
            async_connect(f"ws://127.0.0.1:{port}", proxy=None) as overlay_ws,
            async_connect(f"ws://127.0.0.1:{port}", proxy=None) as chat_ws,
            async_connect(f"ws://127.0.0.1:{port}", proxy=None) as diag_ws,
        ):
            _ = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            _ = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            _ = json.loads(await asyncio.wait_for(diag_ws.recv(), timeout=2.0))

            await overlay_ws.send(encode_message(msg_hello(pid=1, pose="chill", client="overlay")))
            await chat_ws.send(encode_message(msg_hello(pid=2, pose="chill", client="chat")))
            await asyncio.sleep(0.03)

            await diag_ws.send(encode_message(msg_get_perf_stats(request_id="gate-3a")))
            forwarded = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            assert forwarded["type"] == "get_perf_stats"
            # Chat client must NOT receive get_perf_stats
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(chat_ws.recv(), timeout=0.1)

            await overlay_ws.send(
                encode_message(
                    msg_perf_stats(
                        paint_count=42,
                        active_timers=2,
                        anim_fps=0,
                        request_id=forwarded.get("request_id"),
                    )
                )
            )
            relayed = json.loads(await asyncio.wait_for(diag_ws.recv(), timeout=2.0))
            assert relayed["type"] == "perf_stats"
            assert relayed["request_id"] == "gate-3a"
            assert relayed["paint_count"] == 42
            assert relayed["active_timers"] == 2
            assert relayed["anim_fps"] == 0

            # Reply without request_id still resolves FIFO pending query
            await diag_ws.send(encode_message(msg_get_perf_stats(request_id="gate-3b")))
            forwarded2 = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            assert forwarded2["type"] == "get_perf_stats"
            await overlay_ws.send(encode_message(msg_perf_stats(paint_count=7, active_timers=1, anim_fps=10)))
            relayed2 = json.loads(await asyncio.wait_for(diag_ws.recv(), timeout=2.0))
            assert relayed2["request_id"] == "gate-3b"
            assert relayed2["paint_count"] == 7
            assert relayed2["anim_fps"] == 10

            # Unresponsive overlay -> 1.0s timeout fallback
            await diag_ws.send(encode_message(msg_get_perf_stats(request_id="timeout-1")))
            _ = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            fallback = json.loads(await asyncio.wait_for(diag_ws.recv(), timeout=2.0))
            assert fallback["type"] == "perf_stats"
            assert fallback["request_id"] == "timeout-1"
            assert fallback["paint_count"] == 0
            assert fallback["anim_fps"] == 0
    finally:
        await reaction.stop()
        state.detach()
        await bus.shutdown()


async def test_avatar_ws_somatic_vagal_kinematics_affect_summary_and_recoil_routing() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    # Configure non-default affect_engine state so vagal kinematics differ distinctly from legacy defaults
    state.affect_engine.n = [0.68, 0.72, 0.78, 0.25, 0.74]
    state.affect_engine.s_att = 0.77
    expected_breath = state.affect_engine.breath_period_ms()
    expected_blink = state.affect_engine.blink_interval_ms()

    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 220}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.v2_ws_somatic"),
        state=state,
    )
    await reaction.start(ctx)
    port = reaction.bound_port

    try:
        from websockets.asyncio.client import connect as async_connect

        async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
            sync_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            sv_derived = sync_msg["state_vector"]["derived"]
            assert sv_derived["breath_period_ms"] == expected_breath
            assert sv_derived["blink_interval_ms"] == expected_blink
            assert 3400 <= sv_derived["breath_period_ms"] <= 5600
            assert 3500 <= sv_derived["blink_interval_ms"] <= 9000
            assert "Valence:" in sv_derived["affect_summary"]
            assert "Rapport: 77%" in sv_derived["affect_summary"]
            assert "recoil_seq" not in sv_derived

            # Emit state.vector.updated carrying transient recoil_seq + recoil_kind
            await bus.publish(
                Event(
                    topic="state.vector.updated",
                    payload={
                        "derived": {
                            "breath_period_ms": expected_breath,
                            "blink_interval_ms": expected_blink,
                            "recoil_seq": 5,
                            "recoil_kind": "flinch",
                        }
                    },
                    source="sensory_choreographer",
                )
            )
            inner_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert inner_msg["type"] == "set_inner_state"
            assert inner_msg["derived"]["recoil_seq"] == 5
            assert inner_msg["derived"]["recoil_kind"] == "flinch"
            assert "Valence:" in inner_msg["derived"]["affect_summary"]

            # Subsequent non-recoil state.vector.updated does NOT leak stale recoil_seq
            await bus.publish(Event(topic="state.vector.updated", payload={}))
            inner_plain = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert inner_plain["type"] == "set_inner_state"
            assert "recoil_seq" not in inner_plain["derived"]

            # Fullscreen suppresses recoil_seq forwarding
            await bus.publish(Event(topic="sense.fullscreen.entered", priority=Priority.CRITICAL))
            vis_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert vis_msg["type"] == "set_visibility"
            await bus.publish(
                Event(
                    topic="state.vector.updated",
                    payload={"derived": {"recoil_seq": 6, "recoil_kind": "orient"}},
                    source="sensory_choreographer",
                )
            )
            inner_fs = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert inner_fs["type"] == "set_inner_state"
            assert "recoil_seq" not in inner_fs["derived"]
    finally:
        await reaction.stop()
        state.detach()
        await bus.shutdown()
