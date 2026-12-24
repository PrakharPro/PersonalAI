from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest
from websockets.asyncio.client import connect as ws_connect

from core.bus import Event, EventBus
from core.loader import PluginContext
from core.memory import MemoryStore
from core.state import CompanionState
from core.web_server import WorkbenchContext, WorkbenchServer
from plugins.reactions.avatar_ws import AvatarWsReaction


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.asyncio
async def test_workbench_ws_avatar_proxy_roundtrip(tmp_path: Path) -> None:
    bus = EventBus()
    mem = MemoryStore(db_path=tmp_path / "ws_proxy.db")
    mem.initialize()
    state = CompanionState()

    ws_port = _pick_free_port()
    wb_port = _pick_free_port()
    ws_reaction = AvatarWsReaction()
    await ws_reaction.start(
        PluginContext(
            bus=bus,
            config={"host": "127.0.0.1", "port": ws_port},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.wb.ws_proxy"),
            state=state,
            memory=mem,
        )
    )

    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        ws_url=f"ws://127.0.0.1:{ws_port}",
        repo_root=tmp_path,
        web_dist_dir=tmp_path / "dist",
    )
    server = WorkbenchServer(wctx, host="127.0.0.1", port=wb_port)
    await server.start()

    try:
        async with ws_connect(f"ws://127.0.0.1:{wb_port}/ws", open_timeout=5.0) as client_ws:
            await client_ws.send(
                json.dumps({"type": "hello", "pid": 0, "pose": "chill", "client": "chat"})
            )
            await client_ws.send(
                json.dumps({"type": "chat_history_request", "limit": 20, "thread_id": "default"})
            )

            seen_types: set[str] = set()
            for _ in range(10):
                raw = await asyncio.wait_for(client_ws.recv(), timeout=3.0)
                msg = json.loads(raw)
                seen_types.add(str(msg.get("type")))
                if "sync" in seen_types and "chat_history" in seen_types:
                    break

            assert "sync" in seen_types
            assert "chat_history" in seen_types

            await bus.publish(
                Event(
                    topic="chat.status",
                    payload={"status": "thinking", "detail": "proxy test", "thread_id": "default"},
                    source="test",
                )
            )
            got_status = False
            for _ in range(6):
                raw = await asyncio.wait_for(client_ws.recv(), timeout=3.0)
                msg = json.loads(raw)
                if msg.get("type") == "chat_status" and msg.get("status") == "thinking":
                    got_status = True
                    break
            assert got_status, "Expected chat_status broadcast over /ws proxy"
    finally:
        await server.stop()
        await ws_reaction.stop()
        await bus.shutdown(timeout=1.0)
        mem.close()
