from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from core.brain import HybridBrain
from core.bus import Event, EventBus
from core.memory import MemoryStore
from core.loader import PluginContext
from core.scheduler import TaskScheduler, register_scheduler_tools
from core.state import CompanionState
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.shell_tools import register_shell_tools
from core.tools.web_tools import register_web_and_browser_tools
from core.worker import BackgroundWorker
from plugins.senses.browser_bridge import BrowserBridgeSense


@pytest.mark.asyncio
async def test_browser_bridge_two_way_rpc_and_legacy_one_way_events() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    page_events: list[dict[str, Any]] = []
    bus.subscribe("sense.browser.active_tab", lambda ev: page_events.append(dict(ev.payload)))

    bridge = BrowserBridgeSense()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.v3.bridge"),
    )
    await bridge.start(ctx)
    try:
        # Attach a mock client socket reader/writer over loopback TCP
        assert bridge._server is not None
        sock_port = bridge._server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", sock_port)
        try:
            # 1. One-way active_tab push event (video_* events were removed in v5)
            writer.write((json.dumps({"type": "active_tab", "domain": "youtube.com", "title": "Async Guide", "tab_id": 7}) + "\n").encode("utf-8"))
            await writer.drain()
            await asyncio.sleep(0.05)
            await bus.drain()
            assert len(page_events) >= 1
            assert page_events[-1]["domain"] == "youtube.com"
            assert page_events[-1]["tab_id"] == 7
            assert bridge.active_tab is not None and bridge.active_tab["title"] == "Async Guide"

            # 2. Two-way JSON-RPC request -> response correlation by rpc_id
            async def _respond_once() -> None:
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                req = json.loads(line.decode("utf-8"))
                assert req["type"] == "rpc_request"
                assert req["action"] == "list_tabs"
                resp = {
                    "type": "rpc_response",
                    "rpc_id": req["rpc_id"],
                    "ok": True,
                    "result": [{"id": 101, "title": "Docs", "url": "https://docs.python.org"}],
                }
                writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                await writer.drain()

            responder = asyncio.create_task(_respond_once())
            rpc_res = await bridge.send_rpc("list_tabs", {}, timeout_s=2.0)
            await responder
            assert rpc_res["ok"] is True
            assert rpc_res["result"][0]["id"] == 101
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await bridge.stop()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_web_search_and_web_fetch_with_mock_http() -> None:
    def _mock_http(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "duckduckgo.com" in url:
            html_body = """
            <html><body>
              <div class="result">
                <a class="result__a" href="https://example.org/guide">Python Async Guide</a>
                <a class="result__snippet">A concise async tutorial.</a>
              </div>
            </body></html>
            """
            return httpx.Response(200, text=html_body)
        return httpx.Response(
            200,
            text="<html><head><title>Guide</title><script>var x=1;</script></head><body><h1>Async Guide</h1><p>Hello world!</p></body></html>",
            headers={"content-type": "text/html"},
        )

    reg = ToolRegistry()
    register_web_and_browser_tools(reg)
    ctx = ToolContext()

    real_async_client = httpx.AsyncClient

    def _patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(_mock_http)
        return real_async_client(*args, **kwargs)

    with patch("core.tools.web_tools.httpx.AsyncClient", side_effect=_patched_client):
        r_search = await reg.execute("web_search", {"query": "python async", "max_results": 3}, ctx)
        assert r_search.ok
        assert "Python Async Guide" in r_search.output

        r_fetch = await reg.execute("web_fetch", {"url": "https://example.org/guide"}, ctx)
        assert r_fetch.ok
        assert "Async Guide" in r_fetch.output
        assert "Hello world!" in r_fetch.output
        assert "var x=1" not in r_fetch.output


@pytest.mark.asyncio
async def test_scheduler_crud_and_immediate_agent_task_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_SCHED_KEY", "sk-sched")
    mem = MemoryStore(tmp_path / "sched.db")
    mem.initialize()
    assert int(mem.get_meta("schema_version") or 0) >= 5

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    replies: list[dict[str, Any]] = []
    bus.subscribe("chat.assistant.reply", lambda ev: replies.append(dict(ev.payload)))

    reg = ToolRegistry()
    register_shell_tools(reg)
    register_scheduler_tools(reg)

    # 2. Immediate background agent_task runs with full tools & emits chat.assistant.reply
    call_count = 0

    def _agent_handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(req.content.decode("utf-8"))
        if call_count == 1:
            # Verify shell_exec is present in agent_task tools
            tool_names = [t["function"]["name"] for t in (body.get("tools") or [])]
            assert "shell_exec" in tool_names
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc_1",
                                        "type": "function",
                                        "function": {
                                            "name": "shell_exec",
                                            "arguments": json.dumps({"command": "Write-Output 'BG_TASK_OK'", "shell": "powershell"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"mood": "chill", "bubble": "Background task finished: BG_TASK_OK", "delay_seconds": 0.2})}}]},
        )

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_SCHED_KEY"},
        transport=httpx.MockTransport(_agent_handler),
    )
    worker = BackgroundWorker(
        memory=mem,
        brain=brain,
        registry=reg,
        bus=bus,
        state=state,
        config={"enabled": True, "poll_interval_s": 0.1},
    )
    scheduler = TaskScheduler(memory=mem, worker=worker, bus=bus)
    ctx = ToolContext(memory=mem, bus=bus, state=state, scheduler=scheduler)

    # 1. Scheduler CRUD tools
    r_create = await reg.execute(
        "schedule_create",
        {"name": "Ping check", "prompt": "Say ping", "delay_seconds": 60.0},
        ctx,
    )
    assert r_create.ok
    created_data = json.loads(r_create.output)
    task_id = int(created_data["schedule"]["id"])

    r_list = await reg.execute("schedule_list", {}, ctx)
    assert r_list.ok
    list_data = json.loads(r_list.output)
    assert any(int(t["id"]) == task_id for t in list_data.get("schedules", []))

    r_cancel = await reg.execute("schedule_cancel", {"schedule_id": task_id}, ctx)
    assert r_cancel.ok

    try:
        r_bg = await reg.execute(
            "task_run_background",
            {"title": "Quick echo", "prompt": "Run echo BG_TASK_OK"},
            ctx,
        )
        assert r_bg.ok
        status = await worker.process_one_due_job()
        assert status in ("completed", "processed", "done", "ok") or "completed" in str(status).lower() or len(replies) >= 1
        await bus.drain()
        assert len(replies) >= 1
        assert "BG_TASK_OK" in str(replies[-1].get("text", ""))
    finally:
        await brain.close()
        state.detach()
        await bus.shutdown()
        mem.close()
