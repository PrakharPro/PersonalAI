from __future__ import annotations

import asyncio
import json
from pathlib import Path

from PIL import Image

from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from plugins.reactions.avatar_ws import AvatarWsReaction
from ui.protocol import VALID_POSES, decode_message, encode_message
from ui.ws_lite import LiteWebSocketClient, WsClosed


def test_protocol_and_generated_sprites() -> None:
    assert len(VALID_POSES) == 7
    assert decode_message("not json") is None
    assert decode_message('{"missing": "type"}') is None
    assert decode_message('{"type":"sync","pose":"chill"}') == {"type": "sync", "pose": "chill"}

    assets_dir = Path(__file__).resolve().parent.parent / "ui" / "assets"
    for pose in VALID_POSES:
        img_path = assets_dir / f"{pose}.png"
        assert img_path.exists(), f"Missing sprite {img_path}"
        with Image.open(img_path) as img:
            assert img.size == (256, 256)
            assert img.mode == "RGBA"
            # Outer corner pixels must be transparent for clean alpha click-through
            assert img.getpixel((0, 0))[3] == 0
            assert img.getpixel((255, 255))[3] == 0


async def test_avatar_ws_integration_and_quit_app() -> None:
    import logging

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    clicked_events: list[Event] = []
    quit_events: list[Event] = []
    bus.subscribe("sense.avatar.clicked", lambda ev: clicked_events.append(ev))
    bus.subscribe("system.quit_requested", lambda ev: quit_events.append(ev))

    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 220}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.avatar_ws"),
    )
    await reaction.start(ctx)
    port = reaction.bound_port
    assert port > 0

    try:
        from websockets.asyncio.client import connect as async_connect

        async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
            # 1. Immediate sync on connect
            sync_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sync_msg["type"] == "sync"
            assert sync_msg["pose"] == "chill"
            assert sync_msg["visible"] is True

            # 2. Fullscreen entered hides & suspends rendering immediately
            await bus.publish(Event(topic="sense.fullscreen.entered", priority=Priority.CRITICAL))
            hide_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert hide_msg["type"] == "set_visibility"
            assert hide_msg["visible"] is False
            assert hide_msg["suspend_render"] is True

            # 3. Fullscreen exited restores visibility
            await bus.publish(Event(topic="sense.fullscreen.exited", priority=Priority.HIGH))
            show_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert show_msg["type"] == "set_visibility"
            assert show_msg["visible"] is True
            assert show_msg["suspend_render"] is False

            # 4. Valid pose updates; invalid pose is ignored
            await bus.publish(Event(topic="avatar.pose.set", payload={"pose": "invalid_pose"}))
            await bus.publish(Event(topic="avatar.pose.set", payload={"pose": "copilot"}))
            pose_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert pose_msg["type"] == "set_pose"
            assert pose_msg["pose"] == "copilot"

            # 5. Client -> server events
            await ws.send(encode_message({"type": "avatar_clicked", "button": "left"}))
            await ws.send(encode_message({"type": "quit_app"}))
            await asyncio.sleep(0.05)
            await bus.drain()

            assert len(clicked_events) == 1
            assert clicked_events[0].payload["button"] == "left"
            assert len(quit_events) == 1
            assert quit_events[0].payload["reason"] == "tray_quit"

        # Verify LiteWebSocketClient connectivity & stop sends shutdown
        def _sync_client_wait_shutdown() -> tuple[dict, dict]:
            with LiteWebSocketClient(f"ws://127.0.0.1:{port}", open_timeout=2.0) as sync_ws:
                first = json.loads(sync_ws.recv_text())
                second = json.loads(sync_ws.recv_text())
                return first, second

        client_task = asyncio.create_task(asyncio.to_thread(_sync_client_wait_shutdown))
        await asyncio.sleep(0.1)
        await reaction.stop()
        hello_sync, shutdown_msg = await asyncio.wait_for(client_task, timeout=2.0)
        assert hello_sync["pose"] == "copilot"
        assert shutdown_msg["type"] == "shutdown"
    finally:
        await reaction.stop()
        await bus.shutdown()


async def test_ws_lite_ping_pong_keepalive() -> None:
    import logging

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0, "ping_interval_s": 0.15, "ping_timeout_s": 0.5},
        global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 220}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.ws_lite_keepalive"),
    )
    await reaction.start(ctx)
    port = reaction.bound_port

    def _client_hold_and_recv(ready_evt: asyncio.Event, loop: asyncio.AbstractEventLoop) -> tuple[dict, dict]:
        with LiteWebSocketClient(f"ws://127.0.0.1:{port}", open_timeout=2.0) as ws:
            sync_msg = json.loads(ws.recv_text())
            loop.call_soon_threadsafe(ready_evt.set)
            # Wait for pose_msg while server fires >= 2 PING control frames
            pose_msg = json.loads(ws.recv_text())
            return sync_msg, pose_msg

    try:
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        client_task = asyncio.create_task(asyncio.to_thread(_client_hold_and_recv, ready, loop))
        await asyncio.wait_for(ready.wait(), timeout=2.0)

        # Sleep > 3x ping_interval_s to verify PONG replies keep connection alive
        await asyncio.sleep(0.55)
        await bus.publish(Event(topic="avatar.pose.set", payload={"pose": "hype"}))

        sync_msg, pose_msg = await asyncio.wait_for(client_task, timeout=2.0)
        assert sync_msg["type"] == "sync"
        assert pose_msg["type"] == "set_pose"
        assert pose_msg["pose"] == "hype"
    finally:
        await reaction.stop()
        await bus.shutdown()
