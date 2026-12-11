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


def _build_server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        header = bytes([b1, length])
    elif length < 65536:
        header = bytes([b1, 126]) + length.to_bytes(2, "big")
    else:
        header = bytes([b1, 127]) + length.to_bytes(8, "big")
    return header + payload


def test_ws_lite_extended_126_127_chunked_and_fragmented_utf8() -> None:
    import socket
    import threading

    # 1. Extended 126 length (> 125 bytes) + UTF-8 punctuation over socketpair with 1-3 byte chunking
    s_srv, s_cli = socket.socketpair()
    client = LiteWebSocketClient.from_socket(s_cli)
    msg_126 = "Deadpan roommate note — testing extended 126-byte payload… " + ("x" * 240)
    raw_126 = msg_126.encode("utf-8")
    assert 126 <= len(raw_126) < 65536
    frame_126 = _build_server_frame(0x1, raw_126, fin=True)

    # 2. Fragmented frame splitting a multi-byte UTF-8 em-dash ("—", b"\xe2\x80\x94") across frames + interleaved PING
    utf8_split = "Hello — world".encode("utf-8")
    cut = utf8_split.index(b"\xe2") + 1
    frag1 = _build_server_frame(0x1, utf8_split[:cut], fin=False)
    ping_frame = _build_server_frame(0x9, b"hb", fin=True)
    frag2 = _build_server_frame(0x0, utf8_split[cut:], fin=True)

    # 3. 64-bit extended 127 length (>= 65536 bytes)
    msg_127 = "A" * 66000
    frame_127 = _build_server_frame(0x1, msg_127.encode("utf-8"), fin=True)

    received_pings: list[bytes] = []

    def _writer() -> None:
        try:
            # Drip frame_126 in tiny 1-3 byte chunks to stress recv_exact()
            pos = 0
            step = 1
            while pos < len(frame_126):
                s_srv.sendall(frame_126[pos : pos + step])
                pos += step
                step = (step % 3) + 1

            # Send fragmented UTF-8 with an interleaved PING
            s_srv.sendall(frag1)
            s_srv.sendall(ping_frame)
            s_srv.sendall(frag2)

            # Read PONG reply from client (masked 6-byte frame for "hb")
            pong_hdr = s_srv.recv(2)
            assert (pong_hdr[0] & 0x0F) == 0xA
            pong_len = pong_hdr[1] & 0x7F
            mask = s_srv.recv(4)
            masked_body = s_srv.recv(pong_len)
            received_pings.append(bytes(b ^ mask[i & 3] for i, b in enumerate(masked_body)))

            # Send 64-bit 127 frame
            s_srv.sendall(frame_127)
        finally:
            s_srv.close()

    t = threading.Thread(target=_writer, daemon=True)
    t.start()
    try:
        assert client.recv_text() == msg_126
        assert client.recv_text() == "Hello — world"
        assert client.recv_text() == msg_127
        t.join(timeout=2.0)
        assert received_pings == [b"hb"]
    finally:
        client.close()


async def test_avatar_ws_phase2_bubbles_contract_and_snark_lock() -> None:
    import logging
    from core.dialogue import DialogueEngine
    from core.gate import InterruptionGate
    from core.state import CompanionState

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(Path(__file__).resolve().parent.parent / "data" / "dialogue_pool.json")
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, config={"debounce_window_s": 0.0})
    await gate.start()

    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}, "overlay": {"transition_ms": 220, "bubble_duration_ms": 4000}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.avatar_ws_p2"),
        state=state,
        gate=gate,
        dialogue=dialogue,
    )
    await reaction.start(ctx)
    port = reaction.bound_port

    try:
        from websockets.asyncio.client import connect as async_connect

        async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
            sync0 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sync0["type"] == "sync"
            assert sync0["snark_locked"] is False
            assert sync0["active_contract"] is None

            # Start contract via client message
            await ws.send(encode_message({"type": "set_contract", "goal": "Coding Session", "keywords": ["code"], "processes": ["code.exe"]}))
            sync1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert sync1["type"] == "sync"
            assert sync1["active_contract"]["goal"] == "Coding Session"

            # Complete contract -> sync cleared + hype celebration bubble!
            await ws.send(encode_message({"type": "set_contract", "clear": True, "completed": True}))
            msgs = [json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)) for _ in range(2)]
            types = {m["type"] for m in msgs}
            assert types == {"sync", "show_bubble"}
            bubble = [m for m in msgs if m["type"] == "show_bubble"][0]
            assert bubble["pose"] == "hype"
            assert bubble["mood"] == "hype"
            assert len(bubble["text"]) > 0

            # Toggle snark lock on -> grounded pose + clear_bubble + sync
            await ws.send(encode_message({"type": "toggle_snark_lock", "locked": True}))
            lock_msgs = [json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)) for _ in range(3)]
            assert any(m["type"] == "set_pose" and m["pose"] == "grounded" for m in lock_msgs)
            assert any(m["type"] == "clear_bubble" for m in lock_msgs)
            assert any(m["type"] == "sync" and m["snark_locked"] is True for m in lock_msgs)

            # Fullscreen entered while bubble is active emits visibility then clear_bubble
            await bus.publish(Event(topic="avatar.bubble.show", payload={"text": "Still here — testing UTF-8…", "pose": "chill"}))
            show_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert show_msg["type"] == "show_bubble"
            assert "—" in show_msg["text"]

            await bus.publish(Event(topic="sense.fullscreen.entered", priority=Priority.CRITICAL))
            vis_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            clr_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert vis_msg["type"] == "set_visibility" and vis_msg["visible"] is False
            assert clr_msg["type"] == "clear_bubble"
    finally:
        await reaction.stop()
        await gate.stop()
        state.detach()
        await bus.shutdown()
