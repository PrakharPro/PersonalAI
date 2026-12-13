from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import httpx
import pytest

from core.brain import BrainResponse, HybridBrain
from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.tools.approval import PendingApproval
from core.tools.approval_cards import build_approval_card
from core.tools.project_tools import describe_for_approval, register_project_tools
from core.tools.registry import ToolRegistry
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.brain_chat import BrainChatRule
from plugins.rules.sensory_choreographer import SensoryChoreographerRule
from ui.protocol import (
    VALID_ACTIVITY_KINDS,
    decode_message,
    encode_message,
    is_valid_activity_kind,
    msg_approval_request,
    msg_approval_resolved,
    msg_approval_response,
    msg_chat_history_request,
    msg_hello,
    msg_project_cancel,
    msg_project_progress,
)


def _json_bubble(bubble: str, mood: str = "chill") -> str:
    return json.dumps(
        {
            "mood": mood,
            "delay_seconds": 0.1,
            "bubble": bubble,
            "follow_up_mode": "none",
            "memory_candidate": None,
            "actions": [],
            "lookup": None,
        }
    )


async def _wait_turn(bus: EventBus, rule: BrainChatRule) -> None:
    await bus.drain(timeout=3.0)
    if rule._active_task is not None:
        await asyncio.wait_for(rule._active_task, timeout=5.0)
    await bus.drain(timeout=3.0)


# ---------------------------------------------------------------------------
# 1. Protocol Builders, Validation & Approval Card Builder
# ---------------------------------------------------------------------------


def test_protocol_approval_and_project_builders_and_card_builder(tmp_path: Path) -> None:
    assert "project" in VALID_ACTIVITY_KINDS
    assert is_valid_activity_kind("project") is True

    req = msg_approval_request(
        approval_id="call_123",
        tool_name="project_create",
        title="Approve Project Creation: todo",
        summary="Create todo under dev.",
        details=[
            {"label": "Path", "value": str(tmp_path / "todo")},
            {"label": "Root", "value": "dev"},
        ],
        risk="medium",
        expires_in_s=90.0,
        ts=10.0,
    )
    assert decode_message(encode_message(req)) == req
    assert req["details"] == [
        {"label": "Path", "value": str(tmp_path / "todo")},
        {"label": "Root", "value": "dev"},
    ]

    resp = msg_approval_response(approval_id="call_123", decision="approve", ts=11.0)
    assert decode_message(encode_message(resp)) == resp

    res = msg_approval_resolved(approval_id="call_123", outcome="approved", ts=12.0)
    assert decode_message(encode_message(res)) == res

    prog_run = msg_project_progress(run_id=7, index=2, summary="Writing tests", status="running", slug="todo", ts=13.0)
    assert decode_message(encode_message(prog_run)) == prog_run
    prog_fin = msg_project_progress(run_id=7, index=-1, summary="", status="finished", slug="todo", ts=14.0)
    assert decode_message(encode_message(prog_fin)) == prog_fin

    canc = msg_project_cancel(run_id=7, ts=15.0)
    assert decode_message(encode_message(canc)) == canc

    # Validation failures
    with pytest.raises(ValueError):
        msg_approval_request(
            approval_id="c1",
            tool_name="project_create",
            title="t",
            summary="s",
            details=[{"label": "Path"}],  # type: ignore[list-item]
            risk="medium",
            expires_in_s=10.0,
        )
    with pytest.raises(ValueError):
        msg_approval_request(
            approval_id="c1",
            tool_name="project_create",
            title="t",
            summary="s",
            details=[{"label": "", "value": "x"}],
            risk="medium",
            expires_in_s=10.0,
        )
    with pytest.raises(ValueError):
        msg_approval_request(
            approval_id="c1",
            tool_name="project_create",
            title="t",
            summary="s",
            details=[],
            risk="extreme",
            expires_in_s=10.0,
        )
    with pytest.raises(ValueError):
        msg_approval_response(approval_id="c1", decision="maybe")
    with pytest.raises(ValueError):
        msg_approval_resolved(approval_id="c1", outcome="unknown")
    with pytest.raises(ValueError):
        msg_project_progress(run_id=1, index=0, summary="x", status="queued")
    with pytest.raises(ValueError):
        msg_project_cancel(run_id=0)
    with pytest.raises(ValueError):
        msg_project_cancel(run_id=True)  # type: ignore[arg-type]

    # build_approval_card risk precedence & parent run lookup for project_continue_task
    root_dir = tmp_path / "dev_root"
    root_dir.mkdir()
    mem = MemoryStore(db_path=tmp_path / "cards.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        proj = mem.create_project(root_alias="dev", slug="todo", abs_path=str(root_dir / "todo"))
        parent_auto = mem.create_project_run(project_id=int(proj["id"]), task="auto task", mode="auto", status="succeeded")
        parent_plan = mem.create_project_run(project_id=int(proj["id"]), task="plan task", mode="plan", status="succeeded")

        global_cfg = {"projects": {"enabled": True, "roots": {"dev": str(root_dir)}}}
        desc_cont_auto = describe_for_approval(
            "project_continue_task",
            {"run_id": int(parent_auto["id"]), "task": "continue", "mode": None},
            None,
            mem,
        )
        assert desc_cont_auto["risk"] == "high"
        assert "outside-workspace" in desc_cont_auto["summary"]

        desc_cont_plan = describe_for_approval(
            "project_continue_task",
            {"run_id": int(parent_plan["id"]), "task": "continue", "mode": None},
            None,
            mem,
        )
        assert desc_cont_plan["risk"] == "low"

        pending_create = PendingApproval(
            tool_name="project_create",
            arguments={
                "root": "dev",
                "name": "todo",
                "description": "App",
                "if_exists": "fail",
                "initial_task": "Build it",
                "initial_mode": "auto",
            },
            sanitized_preview="{}",
            tool_call_id="call_auto_create",
            created_ts=100.0,
            expires_at=190.0,
        )
        card_create = build_approval_card(pending_create, global_config=global_cfg, memory=mem)
        assert card_create["approval_id"] == "call_auto_create"
        assert card_create["risk"] == "high"
        assert card_create["expires_in_s"] == 90.0
        assert any(d["label"] == "Initial Task" and d["value"] == "Build it" for d in card_create["details"])

        pending_generic = PendingApproval(
            tool_name="memory_clear_category",
            arguments={"category": "goals"},
            sanitized_preview='{"category": "goals"}',
            tool_call_id="call_mem",
            created_ts=100.0,
            expires_at=190.0,
        )
        card_gen = build_approval_card(pending_generic, global_config=global_cfg, memory=mem)
        assert card_gen["risk"] == "medium"
        assert card_gen["details"][0] == {"label": "Tool", "value": "memory_clear_category"}
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 2. SensoryChoreographerRule Priority: rsi > project > worker_job
# ---------------------------------------------------------------------------


async def test_sensory_choreographer_project_priority_and_tinkering() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    activity_events: list[Event] = []
    ambient_events: list[Event] = []
    bus.subscribe("avatar.activity.status", lambda ev: activity_events.append(ev))
    bus.subscribe("avatar.ambient.set", lambda ev: ambient_events.append(ev))

    rule = SensoryChoreographerRule()
    ctx = PluginContext(
        bus=bus,
        config={"tinkering_min_hold_s": 0.05},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.choreo_proj"),
        state=state,
    )
    await rule.start(ctx)
    spec = rule._plugin_spec  # type: ignore[attr-defined]
    unsubs = [bus.subscribe(p, rule.on_event, priority=spec.priority) for p in spec.subscribes]

    try:
        # 1. Worker starts -> worker_job
        await bus.publish(Event(topic="worker.job.started", payload={"job_id": 1, "job_type": "repo_diff_audit"}))
        await bus.drain()
        assert activity_events[-1].payload["kind"] == "worker_job"

        # 2. Project starts -> project overrides worker_job, tinkering active
        await bus.publish(Event(topic="project.run.started", payload={"run_id": 10, "slug": "todo-app"}))
        await bus.drain()
        assert activity_events[-1].payload == {
            "kind": "project",
            "label": "Project: todo-app",
            "detail": "todo-app",
        }
        assert ambient_events[-1].payload["tinkering_active"] is True

        # 3. RSI starts -> rsi overrides project
        await bus.publish(Event(topic="rsi.run.started", payload={"run_id": 5, "slug": "fix-bug"}))
        await bus.drain()
        assert activity_events[-1].payload["kind"] == "rsi"

        # 4. RSI finishes -> drops back to project (not worker_job!)
        await bus.publish(Event(topic="rsi.run.finished", payload={"run_id": 5}))
        await bus.drain()
        assert activity_events[-1].payload["kind"] == "project"

        # 5. Worker finishes while project still active -> tinkering remains active
        await bus.publish(Event(topic="worker.job.finished", payload={"job_id": 1}))
        await bus.drain()
        assert activity_events[-1].payload["kind"] == "project"
        assert rule._tinkering_effective is True

        # 6. Project finishes -> drops to idle after tinkering hold
        await bus.publish(Event(topic="project.run.finished", payload={"run_id": 10}))
        await bus.drain()
        assert activity_events[-1].payload["kind"] == "idle"
        await asyncio.sleep(0.08)
        await bus.drain()
        assert ambient_events[-1].payload["tinkering_active"] is False
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 3. AvatarWsReaction Approval Cards, Reconnect Dedup & Project Progress
# ---------------------------------------------------------------------------


async def test_avatar_ws_approval_cards_reconnect_dedup_and_project_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    mem = MemoryStore(db_path=tmp_path / "ws_proj.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()

    approval_responses: list[Event] = []
    project_cancels: list[Event] = []
    bus.subscribe("chat.approval_response", lambda ev: approval_responses.append(ev))
    bus.subscribe("project.cancel.requested", lambda ev: project_cancels.append(ev))

    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.ws_proj"),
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
            _ = json.loads(await asyncio.wait_for(overlay_ws.recv(), timeout=2.0))
            _ = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))

            await overlay_ws.send(encode_message(msg_hello(pid=1, pose="chill", client="overlay")))
            await chat_ws.send(encode_message(msg_hello(pid=2, pose="chill", client="chat")))
            await asyncio.sleep(0.03)

            # 1. approval.requested -> broadcast ONLY to chat_clients
            await bus.publish(
                Event(
                    topic="approval.requested",
                    payload={
                        "approval_id": "ap_1",
                        "tool_name": "project_create",
                        "title": "Approve todo",
                        "summary": "Create todo",
                        "details": [{"label": "Path", "value": "C:/temp/todo"}],
                        "risk": "medium",
                        "expires_in_s": 30.0,
                    },
                )
            )
            ch_card = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ch_card["type"] == "approval_request"
            assert ch_card["approval_id"] == "ap_1"
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(overlay_ws.recv(), timeout=0.12)

            # 2. project.run.started + progress -> cached & broadcast ONLY to chat_clients
            await bus.publish(Event(topic="project.run.started", payload={"run_id": 42, "project_id": 1, "slug": "todo", "mode": "plan"}))
            ch_started = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ch_started["type"] == "project_progress"
            assert ch_started["status"] == "running"
            assert ch_started["run_id"] == 42

            await bus.publish(Event(topic="project.run.progress", payload={"run_id": 42, "index": 3, "summary": "Editing app.py", "slug": "todo"}))
            ch_prog = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ch_prog["type"] == "project_progress"
            assert ch_prog["index"] == 3
            assert ch_prog["summary"] == "Editing app.py"
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(overlay_ws.recv(), timeout=0.12)

            # 3. Late-joining chat client: hello does NOT resend card/progress; chat_history_request DOES
            async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as late_ws:
                _ = json.loads(await asyncio.wait_for(late_ws.recv(), timeout=2.0))
                await late_ws.send(encode_message(msg_hello(pid=3, pose="chill", client="chat")))
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(late_ws.recv(), timeout=0.12)

                await late_ws.send(encode_message(msg_chat_history_request(limit=50)))
                m_hist = json.loads(await asyncio.wait_for(late_ws.recv(), timeout=2.0))
                m_card = json.loads(await asyncio.wait_for(late_ws.recv(), timeout=2.0))
                m_prog = json.loads(await asyncio.wait_for(late_ws.recv(), timeout=2.0))
                assert m_hist["type"] == "chat_history"
                assert m_card["type"] == "approval_request" and m_card["approval_id"] == "ap_1"
                assert m_prog["type"] == "project_progress" and m_prog["run_id"] == 42

            # 4. Expired cached card is pruned on chat_history_request
            reaction._pending_approval_expires_at = 0.0  # already in the past vs time.monotonic()
            async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as late_ws2:
                _ = json.loads(await asyncio.wait_for(late_ws2.recv(), timeout=2.0))
                await late_ws2.send(encode_message(msg_chat_history_request(limit=10)))
                m2_hist = json.loads(await asyncio.wait_for(late_ws2.recv(), timeout=2.0))
                m2_prog = json.loads(await asyncio.wait_for(late_ws2.recv(), timeout=2.0))
                assert m2_hist["type"] == "chat_history"
                assert m2_prog["type"] == "project_progress"
                assert reaction._pending_approval_card is None

            # 5. Client -> server: approval_response & project_cancel
            await chat_ws.send(encode_message(msg_approval_response(approval_id="ap_1", decision="approve")))
            await chat_ws.send(encode_message(msg_project_cancel(run_id=42)))
            await asyncio.sleep(0.05)
            await bus.drain()
            assert len(approval_responses) == 1
            assert approval_responses[0].payload == {
                "approval_id": "ap_1",
                "decision": "approve",
                "provenance": "user_explicit",
                "surface": "chat_window",
            }
            assert len(project_cancels) == 1
            assert project_cancels[0].payload == {"run_id": 42, "provenance": "user_explicit"}

            # 6. project.run.finished clears active progress cache and broadcasts finished
            await bus.publish(Event(topic="project.run.finished", payload={"run_id": 42, "project_id": 1, "slug": "todo", "status": "cancelled"}))
            ch_fin = json.loads(await asyncio.wait_for(chat_ws.recv(), timeout=2.0))
            assert ch_fin["type"] == "project_progress"
            assert ch_fin["status"] == "finished"
            assert ch_fin["run_id"] == 42
            assert reaction._active_project_run is None
    finally:
        await reaction.stop()
        mem.close()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 4. BrainChatRule Approval Cards, Quick Replies & Unbacked Project Guard
# ---------------------------------------------------------------------------


async def test_brain_chat_approval_cards_quick_replies_and_unbacked_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_BRAIN_KEY", "sk-test-ui")
    root_dir = tmp_path / "proj_root"
    root_dir.mkdir()

    def _make_reg(mem: MemoryStore) -> ToolRegistry:
        reg = ToolRegistry()
        register_project_tools(reg)
        return reg

    # Helper to wire BrainChatRule with custom httpx handler
    async def _run_scenario(
        handler: Any,
        *,
        clock_fn: Any = None,
    ) -> tuple[EventBus, CompanionState, MemoryStore, HybridBrain, BrainChatRule, list[Event]]:
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        state = CompanionState()
        state.attach(bus)
        mem = MemoryStore(db_path=tmp_path / f"bc_{id(handler)}.db", embedder=HashingEmbedder(dim=256))
        mem.initialize()
        reg = _make_reg(mem)
        brain = HybridBrain({"api_key_env": "TEST_BRAIN_KEY"}, transport=httpx.MockTransport(handler))
        rule = BrainChatRule(clock=clock_fn) if clock_fn is not None else BrainChatRule()
        events: list[Event] = []
        for topic in ("approval.requested", "approval.resolved", "chat.assistant.reply", "project.cancel.requested"):
            bus.subscribe(topic, lambda ev: events.append(ev))
        await rule.start(
            PluginContext(
                bus=bus,
                config={},
                global_config={"projects": {"enabled": True, "roots": {"dev": str(root_dir)}}},
                stop_event=asyncio.Event(),
                logger=logging.getLogger("test.bc_proj"),
                state=state,
                memory=mem,
                brain=brain,
                tools=reg,
            )
        )
        return bus, state, mem, brain, rule, events

    # 4a. Pending card emitted + button approve == typed approve (both call resume_after_approval once)
    resume_calls: list[str] = []

    def _pending_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": _json_bubble("Ready to proceed.")}}]})

    now_t = [1000.0]
    bus, state, mem, brain, rule, events = await _run_scenario(_pending_handler, clock_fn=lambda: now_t[0])
    unsubs = [
        bus.subscribe("user.quick_reply", rule.on_event, priority=Priority.HIGH),
        bus.subscribe("chat.approval_response", rule.on_event, priority=Priority.HIGH),
        bus.subscribe("chat.clear", rule.on_event, priority=Priority.HIGH),
        bus.subscribe("system.stopping", rule.on_event, priority=Priority.HIGH),
    ]
    try:
        async def _fake_resume(pending: PendingApproval, **_kw: Any) -> BrainResponse:
            resume_calls.append(pending.tool_call_id)
            return BrainResponse(
                mood="copilot",
                delay_seconds=0.1,
                bubble="Approved and done.",
                follow_up_mode="none",
                tool_calls_executed=1,
            )

        monkeypatch.setattr(brain, "resume_after_approval", _fake_resume)

        # Simulate pending approval emitted via _finalize_brain_response
        p1 = PendingApproval(
            tool_name="project_create",
            arguments={"root": "dev", "name": "app1", "description": None, "if_exists": "fail", "initial_task": None, "initial_mode": None},
            sanitized_preview="{}",
            tool_call_id="call_btn_1",
            created_ts=0.0,
            expires_at=0.0,
        )
        await rule._finalize_brain_response(
            gen=rule._generation,
            ctx=rule._ctx,  # type: ignore[arg-type]
            brain=brain,
            resp=BrainResponse(
                mood="copilot",
                delay_seconds=0.1,
                bubble="Approve app1?",
                follow_up_mode="none",
                pending_approval=p1,
            ),
            clean_text="make app1",
            mode="banter",
            needs_vision=False,
            provenance="user_explicit",
            allow_actions=True,
            trusted_user_turn=True,
            is_mgmt_turn=False,
            is_activity_turn=False,
            eff_surface="chat_window",
        )
        await bus.drain()
        req_evs = [e for e in events if e.topic == "approval.requested"]
        assert len(req_evs) == 1
        assert req_evs[0].payload["approval_id"] == "call_btn_1"

        # Button approve
        await bus.publish(
            Event(
                topic="chat.approval_response",
                payload={"approval_id": "call_btn_1", "decision": "approve", "provenance": "user_explicit", "surface": "chat_window"},
                source="avatar_ws",
            )
        )
        await _wait_turn(bus, rule)
        assert resume_calls == ["call_btn_1"]
        assert any(e.topic == "approval.resolved" and e.payload == {"approval_id": "call_btn_1", "outcome": "approved"} for e in events)

        # Stale ID after slot cleared
        await bus.publish(
            Event(
                topic="chat.approval_response",
                payload={"approval_id": "call_btn_1", "decision": "approve", "provenance": "user_explicit", "surface": "chat_window"},
                source="avatar_ws",
            )
        )
        await bus.drain()
        assert any(e.topic == "approval.resolved" and e.payload == {"approval_id": "call_btn_1", "outcome": "stale"} for e in events)

        # Typed "approve" reaches resume_after_approval once
        p2 = PendingApproval(
            tool_name="project_create",
            arguments={"root": "dev", "name": "app2", "description": None, "if_exists": "fail", "initial_task": None, "initial_mode": None},
            sanitized_preview="{}",
            tool_call_id="call_typed_2",
            created_ts=now_t[0],
            expires_at=now_t[0] + 90.0,
        )
        state.set_pending_approval(p2)
        await bus.publish(
            Event(topic="user.quick_reply", payload={"text": "approve", "provenance": "user_explicit", "surface": "chat_window"}, source="avatar_ws")
        )
        await _wait_turn(bus, rule)
        assert resume_calls == ["call_btn_1", "call_typed_2"]

        # Deny via button
        p3 = PendingApproval(
            tool_name="project_create",
            arguments={"root": "dev", "name": "app3", "if_exists": "fail"},
            sanitized_preview="{}",
            tool_call_id="call_deny_3",
            created_ts=now_t[0],
            expires_at=now_t[0] + 90.0,
        )
        state.set_pending_approval(p3)
        await bus.publish(
            Event(topic="chat.approval_response", payload={"approval_id": "call_deny_3", "decision": "deny", "provenance": "user_explicit"}, source="avatar_ws")
        )
        await bus.drain()
        assert state.pending_approval is None
        assert any(e.topic == "approval.resolved" and e.payload == {"approval_id": "call_deny_3", "outcome": "denied"} for e in events)

        # Expired
        p4 = PendingApproval(
            tool_name="project_create",
            arguments={"root": "dev", "name": "app4", "if_exists": "fail"},
            sanitized_preview="{}",
            tool_call_id="call_exp_4",
            created_ts=now_t[0],
            expires_at=now_t[0] + 10.0,
        )
        state.set_pending_approval(p4)
        now_t[0] += 20.0
        await bus.publish(
            Event(topic="chat.approval_response", payload={"approval_id": "call_exp_4", "decision": "approve", "provenance": "user_explicit"}, source="avatar_ws")
        )
        await bus.drain()
        assert state.pending_approval is None
        assert any(e.topic == "approval.resolved" and e.payload == {"approval_id": "call_exp_4", "outcome": "expired"} for e in events)

        # Unrelated reply clears slot and emits superseded
        p5 = PendingApproval(
            tool_name="project_create",
            arguments={"root": "dev", "name": "app5", "if_exists": "fail"},
            sanitized_preview="{}",
            tool_call_id="call_unrel_5",
            created_ts=now_t[0],
            expires_at=now_t[0] + 90.0,
        )
        state.set_pending_approval(p5)
        await bus.publish(
            Event(topic="user.quick_reply", payload={"text": "what time is it", "provenance": "user_explicit", "surface": "chat_window"}, source="avatar_ws")
        )
        await _wait_turn(bus, rule)
        assert state.pending_approval is None
        assert any(e.topic == "approval.resolved" and e.payload == {"approval_id": "call_unrel_5", "outcome": "superseded"} for e in events)

        # chat.clear & system.stopping clear pending slot + emit superseded
        p6 = PendingApproval(
            tool_name="project_create",
            arguments={},
            sanitized_preview="{}",
            tool_call_id="call_clear_6",
            created_ts=now_t[0],
            expires_at=now_t[0] + 90.0,
        )
        state.set_pending_approval(p6)
        await bus.publish(Event(topic="chat.clear", payload={"source": "chat_window"}))
        await bus.drain()
        assert state.pending_approval is None
        assert any(e.topic == "approval.resolved" and e.payload == {"approval_id": "call_clear_6", "outcome": "superseded"} for e in events)

        p7 = PendingApproval(
            tool_name="project_create",
            arguments={},
            sanitized_preview="{}",
            tool_call_id="call_stop_7",
            created_ts=now_t[0],
            expires_at=now_t[0] + 90.0,
        )
        state.set_pending_approval(p7)
        await bus.publish(Event(topic="system.stopping", payload={}))
        await bus.drain()
        assert state.pending_approval is None
        assert any(e.topic == "approval.resolved" and e.payload == {"approval_id": "call_stop_7", "outcome": "superseded"} for e in events)

        # Quick replies: projects & project cancel <id>
        proj = mem.create_project(root_alias="dev", slug="qr-app", abs_path=str(root_dir / "qr-app"))
        mem.create_project_run(project_id=int(proj["id"]), task="Build API", mode="accept-edits", status="running")
        await bus.publish(
            Event(topic="user.quick_reply", payload={"text": "projects", "provenance": "user_explicit", "surface": "chat_window"}, source="avatar_ws")
        )
        await bus.drain()
        replies = [e.payload["text"] for e in events if e.topic == "chat.assistant.reply"]
        assert any("qr-app" in r and "Build API" in r for r in replies)

        await bus.publish(
            Event(topic="user.quick_reply", payload={"text": "project cancel 1", "provenance": "user_explicit", "surface": "chat_window"}, source="avatar_ws")
        )
        await bus.drain()
        assert any(
            e.topic == "project.cancel.requested" and e.payload == {"run_id": 1, "provenance": "user_explicit"}
            for e in events
        )

        # Unbacked project claim guard
        await rule._finalize_brain_response(
            gen=rule._generation,
            ctx=rule._ctx,  # type: ignore[arg-type]
            brain=brain,
            resp=BrainResponse(
                mood="chill",
                delay_seconds=0.1,
                bubble="I created the folder for your project!",
                follow_up_mode="none",
                tool_calls_executed=0,
            ),
            clean_text="create a new project folder called demo",
            mode="banter",
            needs_vision=False,
            provenance="user_explicit",
            allow_actions=True,
            trusted_user_turn=True,
            is_mgmt_turn=False,
            is_activity_turn=False,
            eff_surface="chat_window",
        )
        await bus.drain()
        latest_reply = [e.payload["text"] for e in events if e.topic == "chat.assistant.reply"][-1]
        assert "Nothing was created yet" in latest_reply

        # Negated claim left alone
        await rule._finalize_brain_response(
            gen=rule._generation,
            ctx=rule._ctx,  # type: ignore[arg-type]
            brain=brain,
            resp=BrainResponse(
                mood="chill",
                delay_seconds=0.1,
                bubble="I didn't create the folder because no root is configured.",
                follow_up_mode="none",
                tool_calls_executed=0,
            ),
            clean_text="create a new project folder called demo",
            mode="banter",
            needs_vision=False,
            provenance="user_explicit",
            allow_actions=True,
            trusted_user_turn=True,
            is_mgmt_turn=False,
            is_activity_turn=False,
            eff_surface="chat_window",
        )
        await bus.drain()
        latest_neg = [e.payload["text"] for e in events if e.topic == "chat.assistant.reply"][-1]
        assert "didn't create the folder" in latest_neg
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        state.detach()
        await brain.close()
        mem.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 5. Headless PySide6 ApprovalCard & DedicatedChatWindow Project Progress Bar
# ---------------------------------------------------------------------------


def test_headless_pyside6_approval_card_and_project_bar() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    script = """
import os
from typing import Any
from PySide6.QtWidgets import QApplication
from ui.chat_window import ApprovalCard, DedicatedChatWindow
from ui.protocol import msg_approval_request, msg_approval_resolved, msg_project_progress

app = QApplication.instance() or QApplication([])
sent_msgs: list[dict[str, Any]] = []

class _FakeWorker:
    def __init__(self) -> None:
        class _Sig:
            def connect(self, _fn: Any) -> None:
                pass
        self.connected = _Sig()
        self.disconnected = _Sig()
        self.sync_received = _Sig()
        self.pose_received = _Sig()
        self.chat_message_received = _Sig()
        self.chat_history_received = _Sig()
        self.chat_status_received = _Sig()
        self.chat_cleared_received = _Sig()
        self.shutdown_received = _Sig()

    def send(self, msg: dict[str, Any]) -> bool:
        sent_msgs.append(msg)
        return True

    def stop(self, timeout: float = 1.0) -> None:
        pass

win = DedicatedChatWindow(ws_worker=_FakeWorker())
try:
    assert win._project_bar.isHidden() is True
    win._on_project_progress_msg(
        msg_project_progress(run_id=9, index=1, summary="Running tests", status="running", slug="todo")
    )
    assert win._project_bar.isHidden() is False
    assert "Project #9 (todo): Running tests" in win._project_progress_label.text()

    win._project_cancel_btn.click()
    assert any(m["type"] == "project_cancel" and m["run_id"] == 9 for m in sent_msgs)

    win._on_project_progress_msg(
        msg_project_progress(run_id=9, index=-1, summary="", status="finished", slug="todo")
    )
    assert win._project_bar.isHidden() is True

    card = win.append_approval_card(
        msg_approval_request(
            approval_id="ui_ap_1",
            tool_name="project_create",
            title="Approve todo",
            summary="Create todo",
            details=[{"label": "Path", "value": "C:/temp/todo"}],
            risk="high",
            expires_in_s=45.0,
        )
    )
    assert isinstance(card, ApprovalCard)
    assert card.approve_btn.isEnabled() is True
    card.approve_btn.click()
    assert card.approve_btn.isEnabled() is False
    assert card.deny_btn.isEnabled() is False
    assert any(m["type"] == "approval_response" and m["approval_id"] == "ui_ap_1" and m["decision"] == "approve" for m in sent_msgs)

    win._on_approval_resolved_msg(msg_approval_resolved(approval_id="ui_ap_1", outcome="approved"))
    assert card.resolved is True
    assert "approved" in card.status_label.text()
finally:
    win.close()
"""
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


async def test_brain_chat_simultaneous_button_and_typed_approve_does_not_cancel_approved_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simultaneous chat.approval_response + typed 'approve' must execute once and complete without cancelling."""
    monkeypatch.setenv("TEST_BRAIN_KEY", "sk-test-race")
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    mem = MemoryStore(db_path=tmp_path / "bc_race.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = ToolRegistry()
    register_project_tools(reg)

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": _json_bubble("fallback chat")}}]})

    brain = HybridBrain({"api_key_env": "TEST_BRAIN_KEY"}, transport=httpx.MockTransport(_handler))
    rule = BrainChatRule()
    events: list[Event] = []
    for topic in ("approval.resolved", "chat.assistant.reply"):
        bus.subscribe(topic, lambda ev: events.append(ev))

    await rule.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={"projects": {"enabled": True, "roots": {}}},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.bc_race"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg,
        )
    )
    unsubs = [
        bus.subscribe("user.quick_reply", rule.on_event, priority=Priority.HIGH),
        bus.subscribe("chat.approval_response", rule.on_event, priority=Priority.HIGH),
    ]
    try:
        resume_calls: list[str] = []
        tool_completed = False

        async def _slow_resume(pending: PendingApproval, **_kw: Any) -> BrainResponse:
            nonlocal tool_completed
            resume_calls.append(pending.tool_call_id)
            await asyncio.sleep(0.05)
            tool_completed = True
            return BrainResponse(
                mood="copilot",
                delay_seconds=0.1,
                bubble="Approved tool completed.",
                follow_up_mode="none",
                tool_calls_executed=1,
            )

        monkeypatch.setattr(brain, "resume_after_approval", _slow_resume)

        p = PendingApproval(
            tool_name="project_create",
            arguments={"root": "dev", "name": "race-app", "if_exists": "fail"},
            sanitized_preview="{}",
            tool_call_id="call_race_1",
            created_ts=0.0,
            expires_at=9999999999.0,
        )
        state.set_pending_approval(p)

        await asyncio.gather(
            bus.publish(
                Event(
                    topic="chat.approval_response",
                    payload={"approval_id": "call_race_1", "decision": "approve", "provenance": "user_explicit", "surface": "chat_window"},
                    source="avatar_ws",
                )
            ),
            bus.publish(
                Event(
                    topic="user.quick_reply",
                    payload={"text": "approve", "provenance": "user_explicit", "surface": "chat_window"},
                    source="avatar_ws",
                )
            ),
        )
        await _wait_turn(bus, rule)
        await asyncio.sleep(0.08)
        await bus.drain(timeout=3.0)

        assert resume_calls == ["call_race_1"]
        assert tool_completed is True
        replies = [e.payload["text"] for e in events if e.topic == "chat.assistant.reply"]
        assert "Approved tool completed." in replies
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        state.detach()
        await brain.close()
        mem.close()
        await bus.shutdown()
