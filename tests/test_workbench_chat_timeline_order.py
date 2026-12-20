from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.brain import HybridBrain
from core.bus import Event, EventBus
from core.memory import HashingEmbedder, MemoryStore
from core.loader import PluginContext
from core.state import CompanionState
from core.subagents import SubagentManager
from core.tools.registry import ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.shell_tools import get_background_process_manager
from core.web_server import WorkbenchContext, WorkbenchServer
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.brain_chat import BrainChatRule

WEB_DIST_DIR = Path(__file__).resolve().parent.parent / "web" / "dist"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _json_envelope(bubble: str, *, mood: str = "chill", subvocal: str = "ok") -> str:
    return json.dumps(
        {
            "subvocal": subvocal,
            "mood": mood,
            "delay_seconds": 0.05,
            "bubble": bubble,
        }
    )


def _sse_response_from_text(text: str) -> httpx.Response:
    chunks: list[str] = []
    step = max(8, len(text) // 4)
    for i in range(0, len(text), step):
        part = text[i : i + step]
        chunks.append(f'data: {json.dumps({"choices": [{"delta": {"content": part}}]})}\n\n')
    chunks.append('data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\n')
    chunks.append("data: [DONE]\n\n")
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(chunks).encode("utf-8"),
    )


def _sse_tool_call_response(call_id: str, tool_name: str, args: dict[str, Any]) -> httpx.Response:
    chunks = [
        f'data: {json.dumps({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(args)}}]}}]})}\n\n',
        'data: {"choices":[{"finish_reason":"tool_calls","delta":{}}]}\n\n',
        "data: [DONE]\n\n",
    ]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(chunks).encode("utf-8"),
    )


def _setup_rule(
    bus: EventBus,
    *,
    state: CompanionState,
    memory: MemoryStore,
    brain: HybridBrain,
    tools: ToolRegistry,
    subagent_manager: SubagentManager | None = None,
) -> tuple[BrainChatRule, list[Any]]:
    if subagent_manager is not None:
        state.subagent_manager = subagent_manager  # type: ignore[attr-defined]
    rule = BrainChatRule(state_persist_debounce_s=0.01, state_vector_flush_debounce_s=0.01)
    spec = rule._plugin_spec  # type: ignore[attr-defined]
    unsubs = [bus.subscribe(p, rule.on_event, priority=spec.priority) for p in spec.subscribes]
    return rule, unsubs


@pytest.mark.asyncio
async def test_e2e_chat_timeline_ordering_no_stacking_and_repeat_pings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not (WEB_DIST_DIR / "index.html").is_file():
        pytest.skip("web/dist/index.html is not built yet")

    from playwright.async_api import async_playwright

    monkeypatch.setenv("TEST_TIMELINE_KEY", "sk-timeline-test")
    monkeypatch.delenv("DESKTOP_FRIEND_WEB_PORT", raising=False)
    monkeypatch.delenv("DESKTOP_FRIEND_WS_PORT", raising=False)
    monkeypatch.chdir(tmp_path)

    mem = MemoryStore(db_path=tmp_path / "timeline.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    bg_mgr = get_background_process_manager()
    prev_bg_bus = bg_mgr._bus
    bg_mgr.set_event_bus(bus)

    # Pre-seed historical finished/merged DB runs (these MUST NOT flood ChatStage on load)
    hist_rsi_ids: list[int] = []
    for idx in (7, 8, 9):
        rr = mem.create_rsi_run(
            slug=f"hist-rsi-{idx}",
            title=f"Historical RSI Upgrade #{idx}",
            trigger_source="user_request",
            proposal={"title": f"Historical RSI Upgrade #{idx}"},
        )
        mem.update_rsi_run(int(rr["id"]), status="merged")
        hist_rsi_ids.append(int(rr["id"]))

    hist_proj = mem.create_project(root_alias="dev", slug="hist-proj", abs_path=str(tmp_path / "hist_proj"))
    hist_proj_run = mem.create_project_run(
        project_id=int(hist_proj["id"]), task="Old completed project run", mode="plan", status="succeeded"
    )
    hist_worker = mem.enqueue_job(
        "agent_task", payload={"title": "Old completed worker job", "thread_id": "default"}, priority="now"
    )
    mem.complete_job(int(hist_worker["id"]), result_summary="done", result_markdown="done")

    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="step_one_tool",
            description="First gated tool",
            parameters={"type": "object", "properties": {"x": {"type": "string"}}},
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=lambda args, _ctx: ToolResult(
                ok=True, output=json.dumps({"ok": True, "step": 1}), summary="Step 1 ok"
            ),
            mutating=True,
        )
    )
    reg.register(
        ToolSpec(
            name="step_two_tool",
            description="Second gated tool",
            parameters={"type": "object", "properties": {"x": {"type": "string"}}},
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=lambda args, _ctx: ToolResult(
                ok=True, output=json.dumps({"ok": True, "step": 2}), summary="Step 2 ok"
            ),
            mutating=True,
        )
    )

    approval_stage = {"step": 0}

    async def _llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        msgs = body.get("messages", [])
        if not body.get("stream"):
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": _json_envelope("Subagent done")}}]},
            )
        last_role = msgs[-1].get("role")
        if last_role == "tool":
            if approval_stage["step"] == 1:
                approval_stage["step"] = 2
                return _sse_tool_call_response("call_tl_ap_2", "step_two_tool", {"x": "b"})
            approval_stage["step"] = 0
            return _sse_response_from_text(_json_envelope("Both approvals completed!", mood="hype"))
        raw_content = msgs[-1].get("content", "")
        last_txt = str(raw_content)
        last_line = last_txt.splitlines()[-1] if last_txt.splitlines() else last_txt
        if "run-two-approvals" in last_line:
            approval_stage["step"] = 1
            return _sse_tool_call_response("call_tl_ap_1", "step_one_tool", {"x": "a"})
        return _sse_response_from_text(_json_envelope(f"Reply to: {last_line}", mood="chill"))

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_TIMELINE_KEY", "deepseek_model": "deepseek-chat"},
        transport=httpx.MockTransport(_llm_handler),
    )
    sub_mgr = SubagentManager()

    ws_reaction = AvatarWsReaction()
    await ws_reaction.start(
        PluginContext(
            bus=bus,
            config={"host": "127.0.0.1", "port": 0},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.timeline.ws"),
            state=state,
            memory=mem,
        )
    )
    rule, unsubs = _setup_rule(bus, state=state, memory=mem, brain=brain, tools=reg, subagent_manager=sub_mgr)
    await rule.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.timeline.rule"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg,
        )
    )

    web_port = _free_port()
    server = WorkbenchServer(
        WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            brain=brain,
            config={"workbench": {"theme": "obsidian"}, "uploads_dir": str(tmp_path / "uploads")},
            subagent_manager=sub_mgr,
            ws_url=f"ws://127.0.0.1:{ws_reaction.bound_port}",
            web_dist_dir=WEB_DIST_DIR,
        ),
        host="127.0.0.1",
        port=web_port,
    )
    await server.start()

    created_shell_ids: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    server_5xx: list[str] = []

    try:
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(channel="msedge", headless=True)
            except Exception as exc:
                pytest.skip(f"Microsoft Edge (msedge) unavailable in Playwright: {exc}")
                return

            context = await browser.new_context(viewport={"width": 1440, "height": 900})
            page = await context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("response", lambda res: server_5xx.append(f"{res.status} {res.url}") if res.status >= 500 else None)

            await page.goto(server.url, wait_until="networkidle")
            composer = page.get_by_label("Chat message input")
            await composer.wait_for(state="visible", timeout=5000)

            # 1. Historical finished DB runs MUST NOT appear in ChatStage on bootstrap
            await page.wait_for_selector("text=What are we building?", timeout=3000)
            assert await page.locator("[data-run-id]").count() == 0
            assert await page.locator('[data-active-runs-dock="true"]').count() == 0

            # But historical runs ARE still visible in RunsView
            await page.locator('aside[aria-label="Navigation and Threads"]').get_by_role("button", name="Runs", exact=True).click()
            await page.wait_for_selector(f'[data-run-id="rsi:{hist_rsi_ids[-1]}"]', timeout=5000)
            await page.wait_for_selector(f'[data-run-id="proj:{hist_proj_run["id"]}"]', timeout=5000)
            await page.wait_for_selector(f'[data-run-id="job:{hist_worker["id"]}"]', timeout=5000)
            await page.locator('aside[aria-label="Navigation and Threads"]').get_by_role("button", name="Chat", exact=True).click()
            await page.wait_for_selector("text=What are we building?", timeout=3000)

            # 2. Live active run renders in pinned Active Tasks Dock ABOVE the chat scroll area,
            #    then moves into its chronological slot when finished and collapses once a new ping arrives
            sh_entry = await bg_mgr.start(
                "import time; print('live-shell-ok', flush=True); time.sleep(5)",
                shell="python",
                cwd=tmp_path,
                thread_id="default",
            )
            created_shell_ids.append(sh_entry.task_id)
            dock = page.locator('[data-active-runs-dock="true"]')
            await dock.wait_for(state="visible", timeout=5000)
            await dock.locator(f'[data-run-id="shell:{sh_entry.task_id}"]').wait_for(state="visible", timeout=5000)

            # Send Turn 1 prompt while active run is in dock -> dock stays ABOVE the message
            await composer.fill("run-two-approvals")
            await composer.press("Enter")

            ap1 = page.locator('[data-approval-id="call_tl_ap_1"]')
            await ap1.wait_for(state="visible", timeout=5000)
            await ap1.get_by_role("button", name="Approve & Run").click()

            ap2 = page.locator('[data-approval-id="call_tl_ap_2"]')
            await ap2.wait_for(state="visible", timeout=5000)
            await ap2.get_by_role("button", name="Approve & Run").click()

            await page.wait_for_selector("text=Both approvals completed!", timeout=5000)

            # Kill the shell job so it finishes; Active Tasks Dock should disappear cleanly
            await bg_mgr.kill(sh_entry.task_id)
            await bus.drain(timeout=2.0)
            await dock.wait_for(state="detached", timeout=5000)

            # 3. Send Turn 2 ping: new user ping MUST appear strictly BELOW Turn 1's settled approvals
            #    and finished run
            await composer.fill("my-latest-ping")
            await composer.press("Enter")
            await page.wait_for_selector("text=Reply to: User: my-latest-ping", timeout=5000)

            collapsed_runs = page.locator("[data-collapsed-runs-slot]").first
            await collapsed_runs.wait_for(state="visible", timeout=5000)
            settled_ap1 = page.locator('[data-approval-id="call_tl_ap_1"][data-approval-status="settled"]')
            settled_ap2 = page.locator('[data-approval-id="call_tl_ap_2"][data-approval-status="settled"]')
            await settled_ap1.wait_for(state="visible", timeout=5000)
            await settled_ap2.wait_for(state="visible", timeout=5000)

            latest_ping_bubble = page.locator('[data-message-role="user"]', has_text="my-latest-ping").last
            runs_box = await collapsed_runs.bounding_box()
            ap1_box = await settled_ap1.bounding_box()
            ap2_box = await settled_ap2.bounding_box()
            ping_box = await latest_ping_bubble.bounding_box()
            assert runs_box is not None and ap1_box is not None and ap2_box is not None and ping_box is not None
            assert ping_box["y"] > runs_box["y"], f"Expected ping ({ping_box['y']}) below finished run ({runs_box['y']})"
            assert ping_box["y"] > ap1_box["y"], f"Expected ping ({ping_box['y']}) below settled approval 1 ({ap1_box['y']})"
            assert ping_box["y"] > ap2_box["y"], f"Expected ping ({ping_box['y']}) below settled approval 2 ({ap2_box['y']})"

            # 3b. Multiple settled approvals in the same slot auto-collapse once a newer ping arrives
            for aid in ("same_slot_ap_1", "same_slot_ap_2"):
                await bus.publish(
                    Event(
                        topic="approval.requested",
                        payload={
                            "approval_id": aid,
                            "tool_name": "shell_exec",
                            "title": f"Approve {aid}",
                            "summary": "Run command",
                            "details": [],
                            "risk": "medium",
                            "expires_in_s": 60,
                            "thread_id": "default",
                        },
                    )
                )
                await bus.publish(
                    Event(
                        topic="approval.resolved",
                        payload={
                            "approval_id": aid,
                            "outcome": "approved",
                            "thread_id": "default",
                        },
                    )
                )
            await bus.drain(timeout=2.0)

            await composer.fill("after-multi-approvals")
            await composer.press("Enter")
            await page.wait_for_selector("text=Reply to: User: after-multi-approvals", timeout=5000)
            collapsed_approvals = page.locator("[data-collapsed-approvals-slot]").first
            await collapsed_approvals.wait_for(state="visible", timeout=5000)
            assert "2 tool approvals settled" in await collapsed_approvals.inner_text()
            after_multi_bubble = page.locator('[data-message-role="user"]', has_text="after-multi-approvals").last
            coll_ap_box = await collapsed_approvals.bounding_box()
            after_multi_box = await after_multi_bubble.bounding_box()
            assert coll_ap_box is not None and after_multi_box is not None
            assert after_multi_box["y"] > coll_ap_box["y"]

            # 4. Sending the exact same short ping ("ping") twice appends TWO distinct user bubbles at the bottom
            await composer.fill("ping")
            await composer.press("Enter")
            await page.wait_for_selector("text=Reply to: User: ping", timeout=5000)

            await composer.fill("ping")
            await composer.press("Enter")
            exact_ping_bodies = page.locator('[data-message-role="user"] div.whitespace-pre-wrap').filter(
                has_text=re.compile(r"^ping$")
            )
            await page.wait_for_function(
                "() => Array.from(document.querySelectorAll('[data-message-role=\"user\"] div.whitespace-pre-wrap')).filter(el => (el.textContent || '').trim() === 'ping').length === 2",
                timeout=5000,
            )
            assert await exact_ping_bodies.count() == 2

            # 5. /clear command wipes messages, completed runs, and settled approvals, returning empty state
            await composer.fill("/clear")
            await composer.press("Enter")  # apply /clear autocomplete suggestion
            await composer.press("Enter")  # execute /clear
            await page.wait_for_selector("text=What are we building?", timeout=5000)
            assert await page.locator("[data-collapsed-runs-slot]").count() == 0
            assert await page.locator("[data-collapsed-approvals-slot]").count() == 0
            assert await page.locator("[data-run-id]").count() == 0

            await browser.close()

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
        assert server_5xx == [], f"HTTP 5xx responses: {server_5xx}"
    finally:
        for sid in created_shell_ids:
            await bg_mgr.kill(sid)
            bg_mgr._entries.pop(sid, None)
        bg_mgr.set_event_bus(prev_bg_bus)
        await server.stop()
        for u in unsubs:
            u()
        await rule.stop()
        await ws_reaction.stop()
        await sub_mgr.shutdown()
        await brain.close()
        mem.close()
