from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import socket
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from starlette.testclient import TestClient
import websockets

from core.brain import BrainConfig, BrainContext, BrainResponse, HybridBrain
from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.projects.config import ProjectsConfig
from core.projects.jail import ProjectJail
from core.projects.orchestrator import ProjectOrchestrator
from core.rsi.config import RSIConfig
from core.rsi.orchestrator import RSIOrchestrator
from core.state import CompanionState
from core.subagents import SubagentManager
from core.tools.approval import PendingApproval
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.shell_tools import BackgroundProcessManager, get_background_process_manager
from core.web_server import WorkbenchContext, WorkbenchServer, build_workbench_app
from core.worker import BackgroundWorker
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.brain_chat import BrainChatRule, _prepare_web_attachments
from ui.protocol import (
    PROTOCOL_VERSION,
    VALID_RSI_WS_STATUSES,
    VALID_SHELL_JOB_STATUSES,
    VALID_WORKER_WS_STATUSES,
    decode_message,
    encode_message,
    msg_approval_request,
    msg_approval_resolved,
    msg_chat_message,
    msg_chat_status,
    msg_chat_stream_end,
    msg_project_progress,
    msg_rsi_run_update,
    msg_shell_job_update,
    msg_subagent_update,
    msg_thread_updated,
    msg_tool_trace,
    msg_worker_job_update,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIST_DIR = REPO_ROOT / "web" / "dist"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_png_bytes(color: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (8, 8), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _json_envelope(bubble: str, mood: str = "chill", subvocal: str = "ok") -> str:
    return json.dumps(
        {
            "subvocal": subvocal,
            "mood": mood,
            "delay_seconds": 0.05,
            "bubble": bubble,
            "follow_up_mode": "none",
            "memory_candidate": None,
            "actions": [],
            "lookup": None,
        }
    )


def _sse_response_from_text(envelope_text: str) -> httpx.Response:
    half = max(1, len(envelope_text) // 2)
    chunks = [envelope_text[:half], envelope_text[half:]]
    lines = [
        f"data: {json.dumps({'choices': [{'delta': {'content': ch}}]})}\n\n"
        for ch in chunks
    ]
    lines.append(
        f"data: {json.dumps({'choices': [{'finish_reason': 'stop', 'delta': {}}], 'usage': {'prompt_tokens': 12, 'completion_tokens': 9}})}\n\n"
    )
    lines.append("data: [DONE]\n\n")
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(lines).encode("utf-8"),
    )


def _sse_tool_call_response(tool_call_id: str, tool_name: str, args: dict[str, Any]) -> httpx.Response:
    payload = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": tool_call_id,
                            "type": "function",
                            "function": {
                                "name": tool_name,
                                "arguments": json.dumps(args),
                            },
                        }
                    ]
                },
            }
        ],
        "usage": {"prompt_tokens": 15, "completion_tokens": 7},
    }
    lines = [f"data: {json.dumps(payload)}\n\n", "data: [DONE]\n\n"]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(lines).encode("utf-8"),
    )


def _setup_rule(
    bus: EventBus,
    *,
    state: CompanionState,
    memory: MemoryStore,
    brain: Any,
    tools: ToolRegistry | None = None,
    subagent_manager: SubagentManager | None = None,
) -> tuple[BrainChatRule, list[Any]]:
    if subagent_manager is not None:
        state.subagent_manager = subagent_manager  # type: ignore[attr-defined]
    rule = BrainChatRule(state_persist_debounce_s=0.01, state_vector_flush_debounce_s=0.01)
    ctx = PluginContext(
        bus=bus,
        config={},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.r1r2r3"),
        state=state,
        memory=memory,
        brain=brain,
        tools=tools or ToolRegistry(),
    )
    spec = rule._plugin_spec  # type: ignore[attr-defined]
    unsubs = [bus.subscribe(p, rule.on_event, priority=spec.priority) for p in spec.subscribes]
    return rule, unsubs


async def _wait_for_thread_tasks(bus: EventBus, rule: BrainChatRule, thread_id: str = "default") -> None:
    await bus.drain(timeout=3.0)
    task = rule._active_tasks.get(thread_id)
    if task is not None and not task.done():
        await asyncio.wait_for(task, timeout=5.0)
    await bus.drain(timeout=3.0)


# ===========================================================================
# 1. Protocol v2 Compatibility & New Builders (AC-6, R1/R2/R3)
# ===========================================================================


def test_protocol_v2_compatibility_and_new_builders() -> None:
    assert PROTOCOL_VERSION == 2

    # Exact backward compatibility when optional fields are omitted
    m_chat = msg_chat_message(role="assistant", text="hi", ts=100.0)
    assert m_chat == {
        "type": "chat_message",
        "role": "assistant",
        "text": "hi",
        "pose": None,
        "mood": None,
        "source": "chat",
        "provider": "",
        "model": "",
        "used_vision": False,
        "id": None,
        "ts": 100.0,
    }
    assert "thread_id" not in m_chat
    assert "stream_id" not in m_chat
    assert "attachments" not in m_chat
    assert "tool_traces" not in m_chat

    m_chat_full = msg_chat_message(
        role="assistant",
        text="done",
        thread_id="thr_1",
        stream_id="turn_thr_1_1",
        attachments=[{"name": "a.png"}],
        tool_traces=[{"trace_id": "t1", "tool_name": "shell_exec", "status": "ok"}],
        ts=101.0,
    )
    assert m_chat_full["thread_id"] == "thr_1"
    assert m_chat_full["stream_id"] == "turn_thr_1_1"
    assert len(m_chat_full["attachments"]) == 1
    assert len(m_chat_full["tool_traces"]) == 1

    m_status = msg_chat_status(status="thinking", detail="...", ts=10.0)
    assert "thread_id" not in m_status
    assert msg_chat_status(status="thinking", thread_id="thr_2", ts=10.0)["thread_id"] == "thr_2"

    m_trace = msg_tool_trace(trace_id="t1", tool_name="dev_git_status_diff", status="ok", ts=10.0)
    assert "thread_id" not in m_trace
    assert msg_tool_trace(trace_id="t1", tool_name="dev_git_status_diff", status="ok", thread_id="thr_2", ts=10.0)["thread_id"] == "thr_2"

    m_end = msg_chat_stream_end(stream_id="s1", text="yo", ts=10.0)
    assert "cancelled" not in m_end
    assert m_end["text"] == "yo"
    m_end_cancel = msg_chat_stream_end(stream_id="s1", text="", cancelled=True, ts=10.0)
    assert m_end_cancel["cancelled"] is True

    m_ap_req = msg_approval_request(
        approval_id="a1",
        tool_name="shell_exec",
        title="Approve",
        summary="Run",
        details=[{"label": "Cmd", "value": "echo 1"}],
        risk="high",
        expires_in_s=60.0,
        ts=10.0,
    )
    assert "thread_id" not in m_ap_req
    assert msg_approval_request(
        approval_id="a1",
        tool_name="shell_exec",
        title="Approve",
        summary="Run",
        details=[{"label": "Cmd", "value": "echo 1"}],
        risk="high",
        expires_in_s=60.0,
        thread_id="thr_a",
        ts=10.0,
    )["thread_id"] == "thr_a"

    m_ap_res = msg_approval_resolved(approval_id="a1", outcome="approved", ts=10.0)
    assert m_ap_res == {"type": "approval_resolved", "approval_id": "a1", "outcome": "approved", "ts": 10.0}
    m_ap_res_ext = msg_approval_resolved(
        approval_id="a1",
        outcome="superseded",
        thread_id="thr_a",
        reason="new request",
        ts=10.0,
    )
    assert m_ap_res_ext["thread_id"] == "thr_a"
    assert m_ap_res_ext["reason"] == "new request"

    assert "thread_id" not in msg_project_progress(run_id=1, index=0, summary="s", ts=10.0)
    assert msg_project_progress(run_id=1, index=0, summary="s", thread_id="thr_p", ts=10.0)["thread_id"] == "thr_p"
    assert "thread_id" not in msg_subagent_update({"id": "sub_1"}, ts=10.0)
    assert msg_subagent_update({"id": "sub_1"}, thread_id="thr_s", ts=10.0)["thread_id"] == "thr_s"

    # New R1 / R3 builders & validation
    for st in VALID_WORKER_WS_STATUSES:
        wj = msg_worker_job_update(job_id=7, job_type="agent_task", status=st, title="Audit", thread_id="thr_w", ts=1.0)
        assert decode_message(encode_message(wj)) == wj
        assert wj["type"] == "worker_job_update"
        assert wj["thread_id"] == "thr_w"
    with pytest.raises(ValueError):
        msg_worker_job_update(job_id=7, job_type="agent_task", status="bogus")

    long_out = "A" * 2500
    long_err = "E" * 2600
    for st in VALID_SHELL_JOB_STATUSES:
        sj = msg_shell_job_update(
            task_id="sh1",
            command="echo hi",
            status=st,
            pid=123,
            returncode=0 if st == "completed" else None,
            stdout_tail=long_out,
            stderr_tail=long_err,
            thread_id="thr_sh",
            ts=2.0,
        )
        assert decode_message(encode_message(sj)) == sj
        assert len(sj["stdout_tail"]) == 2000
        assert len(sj["stderr_tail"]) == 2000
        assert sj["stdout_tail"] == long_out[-2000:]
        assert sj["stderr_tail"] == long_err[-2000:]
    with pytest.raises(ValueError):
        msg_shell_job_update(task_id="sh1", command="echo hi", status="unknown")

    for st in VALID_RSI_WS_STATUSES:
        rj = msg_rsi_run_update(
            run_id=3,
            status=st,
            phase="building",
            summary="Patching",
            score_before=0.7,
            score_after=0.9,
            thread_id="thr_r",
            ts=3.0,
        )
        assert decode_message(encode_message(rj)) == rj
        assert rj["type"] == "rsi_run_update"
    with pytest.raises(ValueError):
        msg_rsi_run_update(run_id=3, status="not_a_status")

    tu = msg_thread_updated(
        thread_id="thr_9",
        title="Debug Tests",
        pinned=True,
        workspace_path="C:/repo",
        updated_at="2026-12-19T00:00:00Z",
        ts=4.0,
    )
    assert decode_message(encode_message(tu)) == tu
    assert tu["type"] == "thread_updated"


# ===========================================================================
# 2. R1 Multi-Surface Background Tasks (Backend + Shell + REST + WS)
# ===========================================================================


async def test_shell_background_manager_events_logs_and_single_emit_kill_race(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[Event] = []
    bus.subscribe("shell.job.*", lambda ev: events.append(ev))

    mgr = BackgroundProcessManager()
    mgr.set_event_bus(bus)
    script = (
        "import sys, time; "
        "print('hello-stdout', flush=True); "
        "print('hello-stderr', file=sys.stderr, flush=True); "
        "time.sleep(0.5); "
        "print('after-sleep', flush=True)"
    )
    entry = await mgr.start(script, shell="python", cwd=tmp_path, thread_id="thr_shell_1")
    try:
        await asyncio.sleep(0.15)
        await bus.drain(timeout=2.0)

        started_evs = [e for e in events if e.topic == "shell.job.started"]
        assert len(started_evs) == 1
        assert started_evs[0].payload["task_id"] == entry.task_id
        assert started_evs[0].payload["thread_id"] == "thr_shell_1"

        logs = mgr.get_logs(entry.task_id)
        assert logs is not None
        assert "hello-stdout" in logs["stdout"]
        assert "hello-stderr" in logs["stderr"]
        assert logs["thread_id"] == "thr_shell_1"

        # Race kill() with _waiter(): finished event MUST emit exactly once
        ok, _ = await mgr.kill(entry.task_id)
        assert ok is True
        await asyncio.gather(*entry.reader_tasks, return_exceptions=True)
        await bus.drain(timeout=2.0)

        fin_evs = [e for e in events if e.topic == "shell.job.finished"]
        assert len(fin_evs) == 1
        assert fin_evs[0].payload["status"] == "killed"
        assert fin_evs[0].payload["thread_id"] == "thr_shell_1"
    finally:
        await mgr.shutdown_all()


async def test_r1_runs_rest_api_all_5_types_cancel_and_404_409(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_R1_KEY", "sk-r1-test")
    mem = MemoryStore(db_path=tmp_path / "r1.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    bg_mgr = get_background_process_manager()
    prev_bus = bg_mgr._bus
    bg_mgr.set_event_bus(bus)

    # Fake long-running brain for SubagentManager
    async def _slow_handler(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5.0)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": _json_envelope("done")}}]})

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_R1_KEY", "deepseek_model": "deepseek-chat"},
        transport=httpx.MockTransport(_slow_handler),
    )

    class _FakeProjectOrch:
        def __init__(self) -> None:
            self._run_threads: dict[int, str] = {}
            self._cancelled: list[tuple[int, str]] = []
            self._active: set[int] = set()

        def active_run_ids(self) -> tuple[int, ...]:
            return tuple(sorted(self._active))

        async def cancel_run(self, run_id: int, reason: str = "") -> bool:
            self._cancelled.append((int(run_id), reason))
            if int(run_id) in self._active:
                self._active.discard(int(run_id))
                mem.update_project_run(int(run_id), status="cancelled", error=reason)
                return True
            return False

    class _FakeRsiOrch:
        def __init__(self, active_id: int) -> None:
            self._active_run_id = active_id
            self._active_stage = "building"
            self._active_run_thread_id = "thr_rsi"
            self.cancelled_ids: list[int] = []

        async def cancel_active_run(self, run_id: int) -> bool:
            self.cancelled_ids.append(int(run_id))
            if int(run_id) == self._active_run_id:
                mem.update_rsi_run(int(run_id), status="cancelled", error="Cancelled by user")
                self._active_run_id = None
                return True
            return False

    class _FakeWorker:
        def __init__(self) -> None:
            self.cancelled_ids: list[int] = []

        def cancel_active_job(self, job_id: int) -> bool:
            self.cancelled_ids.append(int(job_id))
            return True

    sub_mgr = SubagentManager()
    reg = ToolRegistry()
    created_shell_ids: list[str] = []
    try:
        # 1. Subagent
        sub = sub_mgr.spawn(
            role="Log Analyst",
            task="Analyze logs",
            ctx=ToolContext(brain=brain, registry=reg, bus=bus, state=state, memory=mem, thread_id="thr_sub"),
            thread_id="thr_sub",
        )
        # 2. Project run
        proj = mem.create_project(root_alias="dev", slug="demo-app", abs_path=str(tmp_path / "demo"))
        proj_run = mem.create_project_run(project_id=int(proj["id"]), task="Build feature", mode="plan", status="running")
        proj_rid = int(proj_run["id"])
        fake_proj = _FakeProjectOrch()
        fake_proj._active.add(proj_rid)
        fake_proj._run_threads[proj_rid] = "thr_proj"

        # 3. Shell job
        sh_entry = await bg_mgr.start("import time; print('line1', flush=True); time.sleep(5)", shell="python", cwd=tmp_path, thread_id="thr_sh")
        created_shell_ids.append(sh_entry.task_id)
        await asyncio.sleep(0.1)

        # 4. Worker job
        w_job = mem.enqueue_job("agent_task", payload={"title": "Repo Audit", "thread_id": "thr_w"}, priority="now")
        w_jid = int(w_job["id"])
        fake_worker = _FakeWorker()

        # 5. RSI run
        r_row = mem.create_rsi_run(slug="opt-cache", title="Optimize cache", trigger_source="user_request", proposal={"title": "Optimize cache"})
        r_id = int(r_row["id"])
        fake_rsi = _FakeRsiOrch(r_id)

        app = build_workbench_app(
            WorkbenchContext(
                bus=bus,
                state=state,
                memory=mem,
                brain=brain,
                subagent_manager=sub_mgr,
                project_orchestrator=fake_proj,
                worker=fake_worker,
                rsi_orchestrator=fake_rsi,
            )
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            # Both /api/bootstrap and /api/runs expose all 5 run types with thread_id
            boot = (await client.get("/api/bootstrap")).json()
            runs = (await client.get("/api/runs")).json()
            for src in (boot["runs"], runs):
                assert any(s["id"] == sub.id and s["thread_id"] == "thr_sub" and s["cancellable"] for s in src["subagents"])
                assert any(p["run_id"] == proj_rid and p["thread_id"] == "thr_proj" and p["cancellable"] for p in src["project_runs"])
                assert any(sh["task_id"] == sh_entry.task_id and sh["thread_id"] == "thr_sh" and sh["cancellable"] for sh in src["shell_jobs"])
                assert any(w["job_id"] == w_jid and w["thread_id"] == "thr_w" and w["cancellable"] for w in src["worker_jobs"])
                assert any(r["run_id"] == r_id and r["thread_id"] == "thr_rsi" and r["cancellable"] for r in src["rsi_runs"])

            # Shell logs endpoint
            r_logs = await client.get(f"/api/runs/shell/{sh_entry.task_id}/logs")
            assert r_logs.status_code == 200
            assert "line1" in r_logs.json()["stdout"]
            assert (await client.get("/api/runs/shell/does_not_exist/logs")).status_code == 404

            # Cancel all 5 run types + verify 409 on repeat + 404 on unknown
            assert (await client.post(f"/api/runs/{sub.id}/cancel")).status_code == 200
            assert (await client.post(f"/api/runs/{sub.id}/cancel")).status_code == 409
            assert (await client.post("/api/runs/sub_missing/cancel")).status_code == 404

            # Numeric & proj:<id> cancellation (returning bool from cancel_run without AttributeError)
            r_proj_canc = await client.post(f"/api/runs/proj:{proj_rid}/cancel")
            assert r_proj_canc.status_code == 200
            assert r_proj_canc.json()["cancelled"] is True
            assert (await client.post(f"/api/runs/{proj_rid}/cancel")).status_code == 409
            assert (await client.post("/api/runs/proj:99999/cancel")).status_code == 404

            assert (await client.post(f"/api/runs/shell:{sh_entry.task_id}/cancel")).status_code == 200
            assert (await client.post(f"/api/runs/shell:{sh_entry.task_id}/cancel")).status_code == 409
            assert (await client.post("/api/runs/shell:missing/cancel")).status_code == 404

            r_job_canc = await client.post(f"/api/runs/job:{w_jid}/cancel")
            assert r_job_canc.status_code == 200
            assert w_jid in fake_worker.cancelled_ids
            assert (await client.post(f"/api/runs/job:{w_jid}/cancel")).status_code == 409
            assert (await client.post("/api/runs/job:99999/cancel")).status_code == 404

            r_rsi_canc = await client.post(f"/api/runs/rsi:{r_id}/cancel")
            assert r_rsi_canc.status_code == 200
            assert r_id in fake_rsi.cancelled_ids
            assert mem.get_rsi_run(r_id)["status"] == "cancelled"
            assert (await client.post(f"/api/runs/rsi:{r_id}/cancel")).status_code == 409
            assert (await client.post("/api/runs/rsi:99999/cancel")).status_code == 404

            # Concurrent double-cancel on shell job returns [200, 409]
            sh_conc = await bg_mgr.start("import time; time.sleep(5)", shell="python", cwd=tmp_path, thread_id="thr_sh_conc")
            created_shell_ids.append(sh_conc.task_id)
            rc1, rc2 = await asyncio.gather(
                client.post(f"/api/runs/shell:{sh_conc.task_id}/cancel"),
                client.post(f"/api/runs/shell:{sh_conc.task_id}/cancel"),
            )
            assert sorted([rc1.status_code, rc2.status_code]) == [200, 409]
    finally:
        for sid in created_shell_ids:
            await bg_mgr.kill(sid)
            bg_mgr._entries.pop(sid, None)
        bg_mgr.set_event_bus(prev_bus)
        await sub_mgr.shutdown()
        await brain.close()
        mem.close()


async def test_avatar_ws_forwards_all_r1_events_and_thread_updated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DESKTOP_FRIEND_WS_PORT", raising=False)
    mem = MemoryStore(db_path=tmp_path / "ws.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    ws_reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.ws_r1"),
        state=state,
        memory=mem,
    )
    await ws_reaction.start(ctx)
    try:
        async with websockets.connect(f"ws://127.0.0.1:{ws_reaction.bound_port}") as ws:
            init_msg = decode_message(await ws.recv())
            assert init_msg is not None and init_msg["type"] == "sync"
            await ws.send(encode_message({"type": "hello", "pid": 1, "pose": "chill", "client": "chat"}))
            await asyncio.sleep(0.05)

            await bus.publish(Event(topic="worker.job.queued", payload={"job_id": 11, "job_type": "agent_task", "title": "Check", "thread_id": "thr_1"}))
            await bus.publish(Event(topic="shell.job.output", payload={"task_id": "sh_1", "command": "ls", "status": "running", "stdout_tail": "abc", "stderr_tail": "", "thread_id": "thr_2"}))
            await bus.publish(Event(topic="rsi.run.progress", payload={"run_id": 5, "status": "verifying", "phase": "verifying", "summary": "pytest", "thread_id": "thr_3"}))
            await bus.publish(Event(topic="project.run.progress", payload={"run_id": 9, "index": 1, "summary": "Step 1", "slug": "app", "thread_id": "thr_4"}))
            await bus.publish(Event(topic="subagent.started", payload={"id": "sub_9", "role": "QA", "task": "Test", "status": "running", "thread_id": "thr_5"}))
            await bus.publish(Event(topic="thread.updated", payload={"thread_id": "thr_1", "title": "Renamed", "pinned": True, "workspace_path": "", "updated_at": "2026-12-19T00:00:00Z"}))
            await bus.drain(timeout=2.0)

            received: list[dict[str, Any]] = []
            for _ in range(12):
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                    decoded = decode_message(raw)
                    if decoded:
                        received.append(decoded)
                except asyncio.TimeoutError:
                    break

            by_type = {m["type"]: m for m in received}
            assert by_type["worker_job_update"]["thread_id"] == "thr_1"
            assert by_type["shell_job_update"]["stdout_tail"] == "abc"
            assert by_type["shell_job_update"]["thread_id"] == "thr_2"
            assert by_type["rsi_run_update"]["thread_id"] == "thr_3"
            assert by_type["project_progress"]["thread_id"] == "thr_4"
            assert by_type["subagent_update"]["thread_id"] == "thr_5"
            assert by_type["thread_updated"]["title"] == "Renamed"

            # Reject WS chat_send with invalid/traversal thread_id ("..")
            rejected_events: list[Event] = []
            unsub_rej = bus.subscribe("user.quick_reply", lambda ev: rejected_events.append(ev))
            try:
                await ws.send(encode_message({"type": "chat_send", "text": "sneaky", "thread_id": ".."}))
                err_msg = None
                for _ in range(5):
                    try:
                        raw_err = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        dec_err = decode_message(raw_err)
                        if dec_err and dec_err.get("type") == "chat_status" and dec_err.get("status") == "error":
                            err_msg = dec_err
                            break
                    except asyncio.TimeoutError:
                        break
                assert err_msg is not None
                assert "Invalid thread_id" in str(err_msg.get("detail", ""))
                await bus.drain(timeout=1.0)
                assert rejected_events == []
            finally:
                unsub_rej()
    finally:
        await ws_reaction.stop()
        mem.close()


# ===========================================================================
# 3. R2 Tool Approval End-to-End, Continuation & Rehydration (AC-2)
# ===========================================================================


async def test_r2_approval_rest_event_thread_isolation_continuation_and_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_R2_KEY", "sk-r2-test")
    mem = MemoryStore(db_path=tmp_path / "r2.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    thr_a = mem.create_thread(title="Thread A")["id"]
    thr_b = mem.create_thread(title="Thread B")["id"]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()

    tool_executed_calls: list[dict[str, Any]] = []
    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="danger_op",
            description="Requires explicit approval",
            parameters={"type": "object", "properties": {"target": {"type": "string"}}},
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=lambda args, ctx: (
                tool_executed_calls.append({"args": dict(args), "thread_id": ctx.thread_id})
                or ToolResult(ok=True, output=json.dumps({"ok": True, "ran_on": args.get("target")}), summary="ran danger_op")
            ),
            mutating=True,
        )
    )

    def _transport(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        msgs = body.get("messages", [])
        last_role = msgs[-1].get("role")
        # If resuming after tool output, return final streamed answer
        if last_role == "tool":
            return _sse_response_from_text(_json_envelope("Approved tool finished cleanly!", mood="hype"))
        last_txt = str(msgs[-1].get("content", ""))
        if "run danger" in last_txt:
            return _sse_tool_call_response("call_r2_1", "danger_op", {"target": "prod-db"})
        return _sse_response_from_text(_json_envelope("Chat in thread B ok", mood="chill"))

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_R2_KEY", "deepseek_model": "deepseek-chat"},
        transport=httpx.MockTransport(_transport),
    )
    rule, unsubs = _setup_rule(bus, state=state, memory=mem, brain=brain, tools=reg)
    await rule.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.r2"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg,
        )
    )

    seen_events: list[Event] = []
    bus.subscribe("approval.*", lambda ev: seen_events.append(ev))
    bus.subscribe("chat.tool_trace", lambda ev: seen_events.append(ev))
    bus.subscribe("chat.stream.*", lambda ev: seen_events.append(ev))
    bus.subscribe("chat.approval_response", lambda ev: seen_events.append(ev))

    app = build_workbench_app(WorkbenchContext(bus=bus, state=state, memory=mem, brain=brain))
    client = TestClient(app)

    try:
        # 1. Trigger approval in Thread A with model/effort/workspace overrides
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={
                    "text": "please run danger op",
                    "provenance": "user_explicit",
                    "surface": "web_workbench",
                    "thread_id": thr_a,
                    "workspace_path": str(tmp_path),
                    "provider_override": "deepseek",
                    "model_override": "deepseek-chat",
                    "effort_override": "medium",
                    "context_refs": ["@file:main.py"],
                    "stream_mode": True,
                },
                source="web_server",
                priority=Priority.HIGH,
            )
        )
        await _wait_for_thread_tasks(bus, rule, thr_a)

        pending_a = state.get_active_pending_approval(thread_id=thr_a)
        assert pending_a is not None
        assert pending_a.thread_id == thr_a
        assert pending_a.workspace_path == str(tmp_path)
        assert pending_a.model_override == "deepseek-chat"
        assert pending_a.effort_override == "medium"
        assert pending_a.context_refs == ("@file:main.py",)

        # 2. Bootstrap rehydrates active_approvals; also verify stale expiration
        boot = client.get("/api/bootstrap").json()
        assert len(boot["active_approvals"]) == 1
        assert boot["active_approval"]["approval_id"] == "call_r2_1"
        assert boot["active_approval"]["thread_id"] == thr_a

        # 3. Chatting in Thread B does NOT supersede Thread A's pending approval!
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={
                    "text": "unrelated question in thread B",
                    "provenance": "user_explicit",
                    "surface": "web_workbench",
                    "thread_id": thr_b,
                    "stream_mode": True,
                },
                source="web_server",
                priority=Priority.HIGH,
            )
        )
        await _wait_for_thread_tasks(bus, rule, thr_b)
        assert state.get_active_pending_approval(thread_id=thr_a) is not None
        assert not any(e.topic == "approval.resolved" for e in seen_events)

        # 4. POST /api/chat/approval publishes chat.approval_response with user_explicit + web_workbench
        resp_ap = client.post(
            "/api/chat/approval",
            json={"approval_id": "call_r2_1", "decision": "approve", "thread_id": thr_a},
        )
        assert resp_ap.status_code == 200
        await bus.drain(timeout=3.0)
        # Wait for approved turn task in Thread A
        await _wait_for_thread_tasks(bus, rule, thr_a)

        ap_bus_evs = [e for e in seen_events if e.topic == "chat.approval_response"]
        assert len(ap_bus_evs) == 1
        assert ap_bus_evs[0].payload["provenance"] == "user_explicit"
        assert ap_bus_evs[0].payload["surface"] == "web_workbench"
        assert ap_bus_evs[0].payload["thread_id"] == thr_a

        res_evs = [e for e in seen_events if e.topic == "approval.resolved"]
        assert len(res_evs) == 1
        assert res_evs[0].payload["outcome"] == "approved"
        assert res_evs[0].payload["thread_id"] == thr_a

        assert len(tool_executed_calls) == 1
        assert tool_executed_calls[0]["thread_id"] == thr_a

        traces = [e for e in seen_events if e.topic == "chat.tool_trace" and e.payload.get("thread_id") == thr_a]
        assert any(t.payload["status"] == "running" for t in traces)
        assert any(t.payload["status"] == "ok" for t in traces)

        deltas = [
            e.payload["delta"]
            for e in seen_events
            if e.topic == "chat.stream.delta" and e.payload.get("thread_id") == thr_a
        ]
        assert "Approved tool finished cleanly!" in "".join(deltas)

        # Persisted assistant message + tool_traces in thread_messages
        msgs_a = mem.list_thread_messages(thr_a)
        asst_msgs = [m for m in msgs_a if m["role"] == "assistant" and "Approved tool finished cleanly!" in m["content"]]
        assert len(asst_msgs) == 1
        assert len(asst_msgs[0]["tool_traces"]) >= 1
        assert asst_msgs[0]["tool_traces"][0]["tool_name"] == "danger_op"

        # 5. Stale/expired pending approval cleanup in /api/bootstrap
        expired_p = PendingApproval(
            tool_name="danger_op",
            arguments={},
            sanitized_preview="{}",
            tool_call_id="call_expired",
            created_ts=time.monotonic() - 200.0,
            expires_at=time.monotonic() - 10.0,
            thread_id=thr_b,
        )
        state.set_pending_approval(expired_p, thread_id=thr_b)
        boot_after = client.get("/api/bootstrap").json()
        assert boot_after["active_approvals"] == []
        assert state.get_active_pending_approval(thread_id=thr_b) is None
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        await brain.close()
        mem.close()


async def test_r2_concurrent_double_approval_and_post_approval_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_R2D_KEY", "sk-r2d-test")
    mem = MemoryStore(db_path=tmp_path / "r2d.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    thr_id = mem.create_thread(title="R2 Double")["id"]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()

    tool_calls: list[dict[str, Any]] = []

    async def _slow_danger(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        tool_calls.append({"args": dict(args), "thread_id": ctx.thread_id})
        await asyncio.sleep(0.12)
        return ToolResult(ok=True, output=json.dumps({"ok": True}), summary="ran once")

    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="danger_double",
            description="Requires approval",
            parameters={"type": "object", "properties": {"target": {"type": "string"}}},
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=_slow_danger,
            mutating=True,
        )
    )

    seen_prompts: list[str] = []

    def _transport(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        msgs = body.get("messages", [])
        if msgs[-1].get("role") == "tool":
            return _sse_response_from_text(_json_envelope("Tool ran once cleanly", mood="hype"))
        last_txt = str(msgs[-1].get("content", ""))
        seen_prompts.append(last_txt)
        if "need-approval-double" in last_txt and "Follow-up" not in last_txt and not any(
            m.get("role") == "tool" for m in msgs
        ):
            if len([p for p in seen_prompts if "need-approval-double" in p]) == 1:
                return _sse_tool_call_response("call_double_1", "danger_double", {"target": "stage"})
        if "yes, now summarize" in last_txt:
            return _sse_response_from_text(_json_envelope("Summary: completed cleanly.", mood="copilot"))
        return _sse_response_from_text(_json_envelope("Second follow-up processed.", mood="chill"))

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_R2D_KEY", "deepseek_model": "deepseek-chat"},
        transport=httpx.MockTransport(_transport),
    )
    rule, unsubs = _setup_rule(bus, state=state, memory=mem, brain=brain, tools=reg)
    await rule.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.r2d"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg,
        )
    )
    ap_events: list[Event] = []
    bus.subscribe("approval.*", lambda ev: ap_events.append(ev))
    app = build_workbench_app(WorkbenchContext(bus=bus, state=state, memory=mem, brain=brain))

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            await client.post(
                "/api/chat/send",
                json={"thread_id": thr_id, "text": "need-approval-double", "stream_mode": True},
            )
            await _wait_for_thread_tasks(bus, rule, thr_id)
            assert state.get_active_pending_approval(thread_id=thr_id) is not None

            # Concurrent double-submit of POST /api/chat/approval
            r_ap1, r_ap2 = await asyncio.gather(
                client.post("/api/chat/approval", json={"approval_id": "call_double_1", "decision": "approve", "thread_id": thr_id}),
                client.post("/api/chat/approval", json={"approval_id": "call_double_1", "decision": "approve", "thread_id": thr_id}),
            )
            assert r_ap1.status_code == 200 and r_ap2.status_code == 200
            await bus.drain(timeout=3.0)
            await _wait_for_thread_tasks(bus, rule, thr_id)

            assert len(tool_calls) == 1
            resolved_outcomes = [e.payload["outcome"] for e in ap_events if e.topic == "approval.resolved"]
            assert resolved_outcomes == ["approved"]
            assert "stale" not in resolved_outcomes

            # Follow-up within 5s ("yes, now summarize" & "need-approval-double") is NOT dropped/swallowed and does NOT emit "stale"
            r_f1 = await client.post(
                "/api/chat/send",
                json={"thread_id": thr_id, "text": "yes, now summarize", "stream_mode": True},
            )
            assert r_f1.status_code == 200
            await _wait_for_thread_tasks(bus, rule, thr_id)

            r_f2 = await client.post(
                "/api/chat/send",
                json={"thread_id": thr_id, "text": "need-approval-double", "stream_mode": True},
            )
            assert r_f2.status_code == 200
            await _wait_for_thread_tasks(bus, rule, thr_id)

            contents = [m["content"] for m in mem.list_thread_messages(thr_id)]
            assert "Summary: completed cleanly." in contents
            assert "Second follow-up processed." in contents
            resolved_after = [e.payload["outcome"] for e in ap_events if e.topic == "approval.resolved"]
            assert resolved_after == ["approved"]
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        await brain.close()
        mem.close()


# ===========================================================================
# 4. R3 Thread Isolation, Persistence, Concurrency, Cancel & Security (AC-3, AC-4)
# ===========================================================================


def test_r3_memory_thread_isolation_and_iso_timestamps(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "mem_r3.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        t_other = mem.create_thread(title="Side Thread")["id"]
        # add_chat_message returns float ts but writes ISO-8601 UTC to thread_messages & chat_threads
        row = mem.add_chat_message(role="user", content="hello main", created_at=1700000000.5)
        assert isinstance(row["ts"], float)
        default_msgs = mem.list_thread_messages("default")
        assert len(default_msgs) == 1
        assert default_msgs[0]["created_at"].endswith("Z")
        assert "T" in default_msgs[0]["created_at"]

        mem.append_thread_message(t_other, role="user", content="secret side prompt")
        assert all("secret side" not in m["content"] for m in mem.list_thread_messages("default"))
        assert all("secret side" not in m["text"] for m in mem.list_chat_messages())

        # Strip data_url blobs when persisting attachments
        saved = mem.append_thread_message(
            t_other,
            role="user",
            content="with img",
            attachments=[{"id": "1", "name": "a.png", "kind": "image", "data_url": "data:image/png;base64,AAAA", "url": "/api/uploads/x/a.png"}],
        )
        assert "data_url" not in saved["attachments"][0]
        assert saved["attachments"][0]["url"] == "/api/uploads/x/a.png"
    finally:
        mem.close()


async def test_r3_brain_history_isolation_concurrent_threads_autotitle_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_R3_KEY", "sk-r3-test")
    mem = MemoryStore(db_path=tmp_path / "conc.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    thr_a = mem.create_thread(title="New Chat")["id"]
    thr_b = mem.create_thread(title="New Chat")["id"]

    gate_a = asyncio.Event()
    started_a = asyncio.Event()

    async def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        last_txt = str(body["messages"][-1]["content"])
        is_stream = bool(body.get("stream"))
        if "slow prompt A" in last_txt:
            started_a.set()
            await gate_a.wait()
            env = _json_envelope("Reply for A", mood="copilot")
        elif "cancel me" in last_txt:
            await asyncio.sleep(5.0)
            env = _json_envelope("Should not finish")
        else:
            env = _json_envelope("Reply for B", mood="chill")
        if is_stream:
            return _sse_response_from_text(env)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": env}}]})

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_R3_KEY", "deepseek_model": "deepseek-chat"},
        transport=httpx.MockTransport(_handler),
    )
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    reg_r3 = ToolRegistry()
    rule, unsubs = _setup_rule(bus, state=state, memory=mem, brain=brain, tools=reg_r3)
    await rule.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.r3"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg_r3,
        )
    )
    thread_updates: list[Event] = []
    stream_ends: list[Event] = []
    bus.subscribe("thread.updated", lambda ev: thread_updates.append(ev))
    bus.subscribe("chat.stream.end", lambda ev: stream_ends.append(ev))

    app = build_workbench_app(WorkbenchContext(bus=bus, state=state, memory=mem, brain=brain))
    client = TestClient(app)

    try:
        # HybridBrain._history aliases "default", isolated from custom threads
        brain._append_history_pair("u_def", "a_def")
        assert list(brain._history) == [("u_def", "a_def")]
        assert thr_a not in brain._histories

        # Start slow turn in Thread A
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "slow prompt A for auto title", "provenance": "user_explicit", "surface": "web_workbench", "thread_id": thr_a, "stream_mode": True},
                source="web_server",
            )
        )
        await asyncio.wait_for(started_a.wait(), timeout=3.0)

        # Concurrently run Thread B turn while Thread A is blocked
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "fast prompt B", "provenance": "user_explicit", "surface": "web_workbench", "thread_id": thr_b, "stream_mode": True},
                source="web_server",
            )
        )
        await _wait_for_thread_tasks(bus, rule, thr_b)

        # Thread A task must still be active (not cancelled by Thread B!)
        assert thr_a in rule._active_tasks and not rule._active_tasks[thr_a].done()

        # Unblock Thread A
        gate_a.set()
        await _wait_for_thread_tasks(bus, rule, thr_a)

        # Verify history & DB isolation (no leakage into "default" or cross-thread)
        assert [m["content"] for m in mem.list_thread_messages(thr_a)] == ["slow prompt A for auto title", "Reply for A"]
        assert [m["content"] for m in mem.list_thread_messages(thr_b)] == ["fast prompt B", "Reply for B"]
        assert mem.list_thread_messages("default") == []
        assert any(u.payload["thread_id"] == thr_a and "slow prompt A" in u.payload["title"] for u in thread_updates)
        assert list(brain._history) == [("u_def", "a_def")]
        assert len(brain._histories[thr_a]) == 1 and brain._histories[thr_a][0][1] == "Reply for A"
        assert len(brain._histories[thr_b]) == 1 and brain._histories[thr_b][0][1] == "Reply for B"

        # Cancel only target thread via /api/chat/cancel
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "cancel me please", "provenance": "user_explicit", "surface": "web_workbench", "thread_id": thr_b, "stream_mode": True},
                source="web_server",
            )
        )
        await asyncio.sleep(0.05)
        r_canc = client.post("/api/chat/cancel", json={"thread_id": thr_b})
        assert r_canc.status_code == 200
        assert r_canc.json()["cancelled"] is True
        await bus.drain(timeout=2.0)
        assert client.post("/api/chat/cancel", json={"thread_id": thr_a}).json()["cancelled"] is False
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        await brain.close()
        mem.close()


async def test_r2_concurrent_double_approval_and_post_approval_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_R2D_KEY", "sk-r2d-test")
    mem = MemoryStore(db_path=tmp_path / "r2d.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    thr_id = mem.create_thread(title="R2 Double")["id"]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()

    tool_calls: list[dict[str, Any]] = []

    async def _slow_danger(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        tool_calls.append({"args": dict(args), "thread_id": ctx.thread_id})
        await asyncio.sleep(0.12)
        return ToolResult(ok=True, output=json.dumps({"ok": True}), summary="ran once")

    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="danger_double",
            description="Requires approval",
            parameters={"type": "object", "properties": {"target": {"type": "string"}}},
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=_slow_danger,
            mutating=True,
        )
    )

    seen_prompts: list[str] = []

    def _transport(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        msgs = body.get("messages", [])
        if msgs[-1].get("role") == "tool":
            return _sse_response_from_text(_json_envelope("Tool ran once cleanly", mood="hype"))
        last_txt = str(msgs[-1].get("content", ""))
        seen_prompts.append(last_txt)
        if "need-approval-double" in last_txt and "Follow-up" not in last_txt and not any(
            m.get("role") == "tool" for m in msgs
        ):
            if len([p for p in seen_prompts if "need-approval-double" in p]) == 1:
                return _sse_tool_call_response("call_double_1", "danger_double", {"target": "stage"})
        if "yes, now summarize" in last_txt:
            return _sse_response_from_text(_json_envelope("Summary: completed cleanly.", mood="copilot"))
        return _sse_response_from_text(_json_envelope("Second follow-up processed.", mood="chill"))

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_R2D_KEY", "deepseek_model": "deepseek-chat"},
        transport=httpx.MockTransport(_transport),
    )
    rule, unsubs = _setup_rule(bus, state=state, memory=mem, brain=brain, tools=reg)
    await rule.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.r2d"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg,
        )
    )
    ap_events: list[Event] = []
    bus.subscribe("approval.*", lambda ev: ap_events.append(ev))
    app = build_workbench_app(WorkbenchContext(bus=bus, state=state, memory=mem, brain=brain))

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            await client.post(
                "/api/chat/send",
                json={"thread_id": thr_id, "text": "need-approval-double", "stream_mode": True},
            )
            await _wait_for_thread_tasks(bus, rule, thr_id)
            assert state.get_active_pending_approval(thread_id=thr_id) is not None

            # Concurrent double-submit of POST /api/chat/approval
            r_ap1, r_ap2 = await asyncio.gather(
                client.post("/api/chat/approval", json={"approval_id": "call_double_1", "decision": "approve", "thread_id": thr_id}),
                client.post("/api/chat/approval", json={"approval_id": "call_double_1", "decision": "approve", "thread_id": thr_id}),
            )
            assert r_ap1.status_code == 200 and r_ap2.status_code == 200
            await bus.drain(timeout=3.0)
            await _wait_for_thread_tasks(bus, rule, thr_id)

            assert len(tool_calls) == 1
            resolved_outcomes = [e.payload["outcome"] for e in ap_events if e.topic == "approval.resolved"]
            assert resolved_outcomes == ["approved"]
            assert "stale" not in resolved_outcomes

            # Follow-up within 5s ("yes, now summarize" & "need-approval-double") is NOT dropped/swallowed and does NOT emit "stale"
            r_f1 = await client.post(
                "/api/chat/send",
                json={"thread_id": thr_id, "text": "yes, now summarize", "stream_mode": True},
            )
            assert r_f1.status_code == 200
            await _wait_for_thread_tasks(bus, rule, thr_id)

            r_f2 = await client.post(
                "/api/chat/send",
                json={"thread_id": thr_id, "text": "need-approval-double", "stream_mode": True},
            )
            assert r_f2.status_code == 200
            await _wait_for_thread_tasks(bus, rule, thr_id)

            contents = [m["content"] for m in mem.list_thread_messages(thr_id)]
            assert "Summary: completed cleanly." in contents
            assert "Second follow-up processed." in contents
            resolved_after = [e.payload["outcome"] for e in ap_events if e.topic == "approval.resolved"]
            assert resolved_after == ["approved"]
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        await brain.close()
        mem.close()


async def test_r3_upload_security_path_jailing_and_no_false_browser_taint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_SEC_KEY", "sk-sec-test")
    mem = MemoryStore(db_path=tmp_path / "sec.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    uploads_dir = tmp_path / "uploads"
    state = CompanionState()
    bus = EventBus()
    app = build_workbench_app(
        WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            config={"uploads_dir": str(uploads_dir)},
        )
    )
    client = TestClient(app)

    try:
        # 1. Reject .svg upload
        r_svg = client.post(
            "/api/chat/upload",
            data={"thread_id": "thr_sec"},
            files=[("files", ("evil.svg", b"<svg onload=alert(1)/>", "image/svg+xml"))],
        )
        assert r_svg.status_code == 400

        # 2. Reject oversized Content-Length (>25MB)
        r_big = client.post(
            "/api/chat/upload",
            headers={"Content-Length": str(26 * 1024 * 1024), "Content-Type": "multipart/form-data; boundary=abc"},
            content=b"",
        )
        assert r_big.status_code == 413

        # 3. Upload PNG + HTML + sanitize traversal filename
        png_bytes = _make_png_bytes()
        r_ok = client.post(
            "/api/chat/upload",
            data={"thread_id": "thr_sec"},
            files=[
                ("files", ("pic.png", png_bytes, "image/png")),
                ("files", ("../../evil.html", b"<script>alert(1)</script>", "text/html")),
            ],
        )
        assert r_ok.status_code == 200
        atts = r_ok.json()["attachments"]
        assert len(atts) == 2
        png_att, html_att = atts[0], atts[1]
        assert Path(png_att["path"]).parent == (uploads_dir / "thr_sec").resolve()
        assert Path(html_att["path"]).parent == (uploads_dir / "thr_sec").resolve()
        assert ".." not in Path(html_att["path"]).name

        # 4. GET /api/uploads: raster inline + nosniff; HTML forced attachment + CSP sandbox + nosniff
        g_png = client.get(png_att["url"])
        assert g_png.status_code == 200
        assert g_png.headers["x-content-type-options"].lower() == "nosniff"
        assert g_png.headers["content-type"].startswith("image/png")

        g_html = client.get(html_att["url"])
        assert g_html.status_code == 200
        assert "attachment" in g_html.headers["content-disposition"].lower()
        assert "sandbox" in g_html.headers["content-security-policy"].lower()
        assert g_html.headers["x-content-type-options"].lower() == "nosniff"

        # 5. Reject thread_id / filename path traversal on REST endpoints (never 200 SPA HTML)
        for bad_url in (
            "/api/threads/..%2Ffoo/messages",
            "/api/threads/bad!id/messages",
            "/api/uploads/thr_sec/..%2F..",
            "/api/uploads/../secret.txt",
        ):
            r_bad = client.get(bad_url)
            assert r_bad.status_code in (400, 404), f"Unexpected status {r_bad.status_code} for {bad_url}"
            assert "text/html" not in r_bad.headers.get("content-type", "").lower()

        # 6. Path traversal & outside-jail attachment rejection in /api/chat/send
        outside_file = tmp_path / "secret.txt"
        outside_file.write_text("top secret", encoding="utf-8")
        r_jail = client.post(
            "/api/chat/send",
            json={
                "thread_id": "thr_sec",
                "text": "read this",
                "attachments": [{"name": "secret.txt", "kind": "file", "path": str(outside_file)}],
            },
        )
        assert r_jail.status_code == 400

        prep = _prepare_web_attachments(
            [
                {"name": "secret.txt", "kind": "file", "path": str(outside_file)},
                {"name": "bad.svg", "kind": "image", "data_url": "data:image/svg+xml;base64,PHN2Zz4="},
            ],
            thread_id="thr_sec",
            upload_root=uploads_dir,
            jail_paths=True,
        )
        assert len(prep) == 1 and "path" not in prep[0]

        # 6. source="web_upload" images do NOT falsely taint browser sessions!
        brain = HybridBrain(
            {"primary_provider": "deepseek", "api_key_env": "TEST_SEC_KEY", "deepseek_model": "deepseek-chat"},
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": _json_envelope("Nice image")}}]})),
        )
        try:
            ctx_web_img = BrainContext(
                surface="chat_window",
                active_window_process="msedge.exe",
                attachments=(png_att,),
            )
            assert brain._is_untrusted_vision_attachment(ctx_web_img, base64.b64encode(png_bytes).decode()) is False

            ctx_screen = BrainContext(
                surface="chat_window",
                active_window_process="msedge.exe",
                attachments=({"kind": "image", "source": "screen_peek"},),
            )
            assert brain._is_untrusted_vision_attachment(ctx_screen, base64.b64encode(png_bytes).decode()) is True
        finally:
            await brain.close()
    finally:
        mem.close()


async def test_r3_upload_root_parity_and_path_passing_to_brain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_PARITY_KEY", "sk-parity-test")
    uploads_dir = tmp_path / "custom_uploads"
    mem = MemoryStore(db_path=tmp_path / "parity.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    thr_up = mem.create_thread(title="Upload Parity")["id"]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()

    captured_requests: list[dict[str, Any]] = []

    def _transport(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_requests.append(body)
        return _sse_response_from_text(_json_envelope("Read your uploaded file path.", mood="copilot"))

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_PARITY_KEY", "deepseek_model": "deepseek-chat"},
        transport=httpx.MockTransport(_transport),
    )
    cfg = {"uploads_dir": str(uploads_dir)}
    rule, unsubs = _setup_rule(bus, state=state, memory=mem, brain=brain)
    await rule.start(
        PluginContext(
            bus=bus,
            config=cfg,
            global_config=cfg,
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.parity"),
            state=state,
            memory=mem,
            brain=brain,
            tools=ToolRegistry(),
        )
    )
    app = build_workbench_app(WorkbenchContext(bus=bus, state=state, memory=mem, brain=brain, config=cfg))

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            r_up = await client.post(
                "/api/chat/upload",
                data={"thread_id": thr_up},
                files=[("files", ("notes.txt", b"hello upload parity", "text/plain"))],
            )
            assert r_up.status_code == 200
            att = r_up.json()["attachments"][0]
            real_path = str(Path(att["path"]).resolve())
            assert Path(real_path).is_file()
            assert (uploads_dir / thr_up).resolve() == Path(real_path).parent

            r_send = await client.post(
                "/api/chat/send",
                json={"thread_id": thr_up, "text": "inspect attached text", "attachments": [att], "stream_mode": True},
            )
            assert r_send.status_code == 200
            await _wait_for_thread_tasks(bus, rule, thr_up)

            assert len(captured_requests) == 1
            msg_dump = json.dumps(captured_requests[0]["messages"])
            assert real_path in msg_dump or real_path.replace("\\", "\\\\") in msg_dump
            assert "[ATTACHED FILES / FOLDERS]" in msg_dump
            # Persisted thread attachment also keeps real local path
            saved = [m for m in mem.list_thread_messages(thr_up) if m["role"] == "user"]
            assert saved and saved[0]["attachments"][0]["path"] == real_path
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        await brain.close()
        mem.close()


# ===========================================================================
# 5. Isolated-Port Headless Edge Playwright E2E Suite (AC-1 through AC-5)
# ===========================================================================


async def test_e2e_headless_edge_workbench_r1_r2_r3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not (WEB_DIST_DIR / "index.html").is_file():
        pytest.skip("web/dist/index.html is not built yet")

    from playwright.async_api import async_playwright

    monkeypatch.setenv("TEST_E2E_KEY", "sk-e2e-test")
    monkeypatch.delenv("DESKTOP_FRIEND_WEB_PORT", raising=False)
    monkeypatch.delenv("DESKTOP_FRIEND_WS_PORT", raising=False)
    monkeypatch.chdir(tmp_path)

    mem = MemoryStore(db_path=tmp_path / "e2e.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    bg_mgr = get_background_process_manager()
    prev_bg_bus = bg_mgr._bus
    bg_mgr.set_event_bus(bus)

    # Custom tool requiring approval for R2 E2E test
    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="e2e_deploy",
            description="Deploy demo artifact",
            parameters={"type": "object", "properties": {"env": {"type": "string"}}},
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=lambda args, _ctx: ToolResult(
                ok=True,
                output=json.dumps({"ok": True, "deployed": args.get("env", "staging")}),
                summary="Deployed to staging",
            ),
            mutating=True,
        )
    )

    slow_a_started = asyncio.Event()
    slow_a_release = asyncio.Event()
    cancel_stream_started = asyncio.Event()
    cancel_stream_release = asyncio.Event()

    class _CancelableSseStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            chunk1 = 'data: {"choices":[{"delta":{"content":"{\\"subvocal\\":\\"ok\\",\\"mood\\":\\"chill\\",\\"delay_seconds\\":0.05,\\"bubble\\":\\"Partial streamed text '
            yield (chunk1 + '"}}]}\n\n').encode("utf-8")
            cancel_stream_started.set()
            try:
                await asyncio.wait_for(cancel_stream_release.wait(), timeout=6.0)
            except asyncio.TimeoutError:
                pass
            yield b'data: {"choices":[{"delta":{"content":"end\\"}"}}]}\n\n'
            yield b'data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\ndata: [DONE]\n\n'

        async def aclose(self) -> None:
            cancel_stream_release.set()

    async def _e2e_llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        msgs = body.get("messages", [])
        if not body.get("stream"):
            await asyncio.sleep(5.0)
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": _json_envelope("Subagent completed")}}]},
            )
        last_role = msgs[-1].get("role")
        if last_role == "tool":
            return _sse_response_from_text(_json_envelope("R2 continuation completed after approval!", mood="hype"))
        raw_content = msgs[-1].get("content", "")
        if isinstance(raw_content, list):
            text_parts = [str(p.get("text", "")) for p in raw_content if isinstance(p, dict) and p.get("type") == "text"]
            last_txt = "\n".join(text_parts)
        else:
            last_txt = str(raw_content)
        last_line = last_txt.splitlines()[-1] if last_txt.splitlines() else last_txt
        if "cancel-stream-check" in last_line:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_CancelableSseStream(),
            )
        if "trigger-r2-approval" in last_line:
            return _sse_tool_call_response("call_e2e_ap", "e2e_deploy", {"env": "staging"})
        if "slow-thread-a" in last_line:
            slow_a_started.set()
            await slow_a_release.wait()
            return _sse_response_from_text(_json_envelope("Thread A isolated final reply", mood="copilot"))
        if "markdown-check" in last_line:
            md = (
                "Costs $10 or $PATH variable.\n\n"
                "```bash\necho hi\n```\n\n"
                "```\necho plain\n```\n\n"
                "```mermaid\ngraph TD\nA[Start] --> B[Done]\n```"
            )
            return _sse_response_from_text(_json_envelope(md, mood="chill"))
        if "long-scroll" in last_line:
            long_md = "\n\n".join(f"Paragraph {i}: detailed verification line." for i in range(1, 35))
            return _sse_response_from_text(_json_envelope(long_md, mood="chill"))
        return _sse_response_from_text(_json_envelope(f"Echo: {last_line}", mood="chill"))

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_E2E_KEY", "deepseek_model": "deepseek-chat"},
        transport=httpx.MockTransport(_e2e_llm_handler),
    )
    sub_mgr = SubagentManager()

    class _E2EProjOrch:
        def __init__(self) -> None:
            self._run_threads: dict[int, str] = {}
            self._active: set[int] = set()

        def active_run_ids(self) -> tuple[int, ...]:
            return tuple(sorted(self._active))

        async def cancel_run(self, run_id: int, reason: str = "") -> bool:
            rid = int(run_id)
            if rid in self._active:
                self._active.discard(rid)
                mem.update_project_run(rid, status="cancelled", error=reason)
                return True
            return False

    class _E2ERsiOrch:
        def __init__(self, rid: int) -> None:
            self._active_run_id = rid
            self._active_stage = "verifying"
            self._active_run_thread_id = "default"

        async def cancel_active_run(self, run_id: int) -> bool:
            if int(run_id) == self._active_run_id:
                mem.update_rsi_run(int(run_id), status="cancelled", error="Cancelled")
                self._active_run_id = None
                return True
            return False

    proj_orch = _E2EProjOrch()
    rsi_row = mem.create_rsi_run(slug="e2e-rsi", title="E2E RSI Upgrade", trigger_source="user_request", proposal={"title": "E2E"})
    rsi_orch = _E2ERsiOrch(int(rsi_row["id"]))

    ws_reaction = AvatarWsReaction()
    await ws_reaction.start(
        PluginContext(
            bus=bus,
            config={"host": "127.0.0.1", "port": 0},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.e2e.ws"),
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
            logger=logging.getLogger("test.e2e.rule"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg,
        )
    )

    web_port = _free_port()
    uploads_dir = tmp_path / "uploads"
    server = WorkbenchServer(
        WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            brain=brain,
            config={"workbench": {"theme": "obsidian"}, "uploads_dir": str(uploads_dir)},
            subagent_manager=sub_mgr,
            project_orchestrator=proj_orch,
            rsi_orchestrator=rsi_orch,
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
            await page.wait_for_selector('[aria-label="Chat message input"]')

            # --- R1: All 5 run types + TopBar Active Tasks pill + Inline card + Inspector + RunsView + Shell logs + Kill/409 ---
            sh_entry = await bg_mgr.start("import time; print('shell-e2e-out', flush=True); time.sleep(6)", shell="python", cwd=tmp_path, thread_id="default")
            created_shell_ids.append(sh_entry.task_id)
            sub_run = sub_mgr.spawn(
                role="E2E Subagent",
                task="Check status",
                ctx=ToolContext(brain=brain, registry=reg, bus=bus, state=state, memory=mem, thread_id="default"),
                thread_id="default",
            )
            p_proj = mem.create_project(root_alias="dev", slug="e2e-proj", abs_path=str(tmp_path / "e2e_proj"))
            p_run = mem.create_project_run(project_id=int(p_proj["id"]), task="Run task", mode="plan", status="running")
            proj_orch._active.add(int(p_run["id"]))
            proj_orch._run_threads[int(p_run["id"])] = "default"
            w_job = mem.enqueue_job("agent_task", payload={"title": "E2E Worker Job", "thread_id": "default"}, priority="now")

            await bus.publish(Event(topic="worker.job.queued", payload={"job_id": int(w_job["id"]), "job_type": "agent_task", "title": "E2E Worker Job", "thread_id": "default"}))
            await bus.publish(Event(topic="project.run.progress", payload={"run_id": int(p_run["id"]), "index": 1, "summary": "Building", "slug": "e2e-proj", "thread_id": "default"}))
            await bus.publish(Event(topic="rsi.run.progress", payload={"run_id": int(rsi_row["id"]), "status": "verifying", "phase": "verifying", "summary": "Checking", "thread_id": "default"}))
            await bus.drain(timeout=2.0)

            # Inline run card appears in ChatStage & TopBar pill > 0
            await page.wait_for_selector(f'[data-run-id="shell:{sh_entry.task_id}"]')
            pill = page.locator('[data-active-tasks]')
            assert int(await pill.get_attribute("data-active-tasks") or "0") >= 3

            # Open InspectorDrawer -> Live Runs tab shows all 5 run types
            await page.get_by_role("button", name="Open Inspector Drawer").click()
            await page.locator('[role="tab"]', has_text="Live Runs").click()
            await page.wait_for_selector(f'[data-run-id="job:{w_job["id"]}"]')
            await page.wait_for_selector(f'[data-run-id="rsi:{rsi_row["id"]}"]')
            await page.wait_for_selector(f'[data-run-id="{sub_run.id}"]')
            await page.wait_for_selector(f'[data-run-id="proj:{p_run["id"]}"]')
            await page.locator('aside[aria-label="Inspector Drawer"]').get_by_role("button", name="Close Inspector Drawer").click()

            # Navigate to RunsView via TopBar pill, expand Shell logs, Kill shell job, handle 409 gracefully
            await pill.click()
            await page.wait_for_selector("text=Live Runs, Background Tasks & Shell Jobs")
            shell_card = page.locator(f'[data-run-id="shell:{sh_entry.task_id}"]').first
            await shell_card.get_by_role("button", name="Toggle run details").click()
            await page.wait_for_selector("text=shell-e2e-out")
            await shell_card.get_by_role("button", name="Cancel Shell Job").click()
            await page.wait_for_selector(f'[data-run-id="shell:{sh_entry.task_id}"][data-run-status="killed"]')

            # Return to Chat view
            await page.locator('aside[aria-label="Navigation and Threads"]').get_by_role("button", name="Chat", exact=True).click()

            # --- R2: Interactive Approval Card & Continuation ---
            composer = page.get_by_label("Chat message input")
            await composer.fill("please trigger-r2-approval")
            await composer.press("Enter")

            ap_card = page.locator('[data-approval-id="call_e2e_ap"]')
            await ap_card.wait_for(state="visible", timeout=5000)
            assert "e2e_deploy" in await ap_card.inner_text()
            assert "risk" in (await ap_card.inner_text()).lower()

            approve_btn = ap_card.get_by_role("button", name="Approve & Run")
            await approve_btn.click()

            # Settles to Approved and displays continuation message without manual reply
            await page.wait_for_selector('[data-approval-id="call_e2e_ap"][data-approval-status="settled"]', timeout=5000)
            assert "Approved" in await ap_card.inner_text()
            await page.wait_for_selector("text=R2 continuation completed after approval!", timeout=5000)

            # Post-approval follow-up within 5s must NOT be swallowed and must keep card "Approved" (not "Stale")
            await composer.fill("yes, now summarize")
            await composer.press("Enter")
            await page.wait_for_selector("text=Echo: User: yes, now summarize", timeout=5000)
            ap_text_after = await ap_card.inner_text()
            assert "Approved" in ap_text_after and "Stale" not in ap_text_after

            # --- R3: Cancel / Stop leaves partial streamed text and re-enables Send ---
            await composer.fill("cancel-stream-check")
            await composer.press("Enter")
            await asyncio.wait_for(cancel_stream_started.wait(), timeout=5.0)
            stop_btn = page.get_by_role("button", name="Stop generating response")
            await stop_btn.wait_for(state="visible", timeout=5000)
            await page.wait_for_selector("text=Partial streamed text", timeout=5000)
            await stop_btn.click()
            await page.get_by_role("button", name="Send message", exact=True).wait_for(state="visible", timeout=5000)
            assert await page.locator("text=Partial streamed text").count() >= 1

            # --- R3: "default" reload deduplication (bootstrap + WS chat_history replay) ---
            await page.reload(wait_until="networkidle")
            await page.wait_for_selector('[aria-label="Chat message input"]', timeout=5000)
            await page.wait_for_selector("text=Echo: User: yes, now summarize", timeout=5000)
            assert await page.locator("text=Echo: User: yes, now summarize").count() == 1
            assert await page.locator("text=R2 continuation completed after approval!").count() == 1

            # --- R3: Thread Isolation + Auto-Title + Concurrent Streaming ---
            await page.keyboard.press("Control+n")
            await page.wait_for_timeout(150)
            # Get newly selected thread id from DOM
            thr_a_el = page.locator('[role="listitem"][data-thread-id] button[aria-current="true"]').locator("..")
            # Send slow message in Thread A
            await composer.fill("slow-thread-a auto title check")
            await composer.press("Enter")
            await asyncio.wait_for(slow_a_started.wait(), timeout=5.0)

            # Create & switch to Thread B while Thread A is still waiting
            await page.keyboard.press("Control+n")
            await page.wait_for_timeout(150)
            await composer.fill("quick thread b msg")
            await composer.press("Enter")
            await page.wait_for_selector("text=Echo: User: quick thread b msg", timeout=5000)
            assert await page.locator("text=Thread A isolated final reply").count() == 0

            # Release Thread A, switch back to Thread A via thread list, verify single reply + auto-title
            slow_a_release.set()
            await page.wait_for_timeout(250)
            await page.locator('[role="listitem"] button', has_text="slow-thread-a").first.click()
            await page.wait_for_selector("text=Thread A isolated final reply", timeout=5000)
            assert await page.locator("text=Thread A isolated final reply").count() == 1

            # Attach file in Thread A, switch to Thread B, and verify pending attachment chip is cleared
            switch_png = tmp_path / "switch_clear.png"
            switch_png.write_bytes(_make_png_bytes())
            await page.locator('input[type="file"][aria-label="Attach files or images"]').set_input_files(str(switch_png))
            await page.wait_for_selector('[aria-label="Remove attachment switch_clear.png"]', timeout=5000)
            await page.locator('[role="listitem"] button', has_text="quick thread b").first.click()
            await page.wait_for_selector("text=Echo: User: quick thread b msg", timeout=5000)
            await page.locator('[aria-label="Remove attachment switch_clear.png"]').wait_for(state="detached", timeout=3000)
            assert await page.locator('[aria-label="Remove attachment switch_clear.png"]').count() == 0

            # /screen arm & empty-text submit (200 OK, no 400 wedge)
            await composer.fill("/screen")
            await composer.press("Enter")  # apply /screen autocomplete suggestion
            await composer.press("Enter")  # execute /screen to arm Screen Snapshot
            await page.wait_for_selector('[aria-label="Clear armed screen snapshot"]', timeout=3000)
            async with page.expect_response(lambda r: "/api/chat/send" in r.url) as send_resp_info:
                await page.get_by_role("button", name="Send message", exact=True).click()
            send_resp = await send_resp_info.value
            assert send_resp.status == 200
            await page.locator('[aria-label="Clear armed screen snapshot"]').wait_for(state="detached", timeout=3000)
            await page.wait_for_function(
                "() => (document.body.innerText.match(/Echo:/g) || []).length >= 2",
                timeout=5000,
            )
            await page.get_by_role("button", name="Send message", exact=True).wait_for(state="visible", timeout=5000)

            # --- R3: Markdown ($10, $PATH, single-line fence, Mermaid) + Paper/Obsidian Theme ---
            await composer.fill("markdown-check")
            await composer.press("Enter")
            await page.wait_for_selector("text=Costs $10 or $PATH variable.", timeout=5000)
            assert await page.locator(".katex-error").count() == 0
            await page.wait_for_selector("pre code:has-text('echo hi')", timeout=5000)
            await page.wait_for_selector("pre code:has-text('echo plain')", timeout=5000)
            await page.wait_for_selector("svg", timeout=5000)

            # Switch theme to paper & back to obsidian
            theme_sel = page.get_by_label("Color Theme")
            await theme_sel.select_option("paper")
            assert await page.evaluate("document.documentElement.getAttribute('data-theme')") == "paper"
            await theme_sel.select_option("obsidian")
            assert await page.evaluate("document.documentElement.getAttribute('data-theme')") == "obsidian"

            # --- R3: Jump to bottom + Keyboard nav (/, Ctrl+K, Escape) + File Upload ---
            await page.get_by_role("button", name="Send message", exact=True).wait_for(state="visible", timeout=5000)
            await composer.fill("long-scroll")
            await page.get_by_role("button", name="Send message", exact=True).click()
            await page.wait_for_selector("text=Paragraph 34", timeout=5000)
            scroll_box = page.locator("div.overflow-y-auto.select-text").first
            await scroll_box.evaluate("el => { el.scrollTop = 0; el.dispatchEvent(new Event('scroll')); }")
            jump_btn = page.get_by_role("button", name="Jump to bottom")
            await jump_btn.wait_for(state="visible", timeout=3000)
            await jump_btn.click()

            # Slash command keyboard navigation
            await composer.fill("/")
            await page.wait_for_selector('[role="listbox"][aria-label="Autocomplete suggestions"]')
            await composer.press("ArrowDown")
            await composer.press("Tab")
            assert (await composer.input_value()).startswith("/")
            await composer.fill("")

            # Ctrl+K focuses thread search (LeftRail uses a 20ms setTimeout)
            await page.keyboard.press("Control+k")
            await page.wait_for_function(
                "document.activeElement?.getAttribute('aria-label') === 'Search threads'",
                timeout=3000,
            )

            # Upload image via file input
            png_path = tmp_path / "sample.png"
            png_path.write_bytes(_make_png_bytes())
            await page.locator('input[type="file"][aria-label="Attach files or images"]').set_input_files(str(png_path))
            await page.wait_for_selector('[aria-label="Remove attachment sample.png"]', timeout=5000)
            await composer.fill("check attached png")
            await composer.press("Enter")
            await page.wait_for_selector('button[aria-label="Preview image sample.png"]', timeout=5000)

            # Mobile 390x844 layout + mobile rail drawer + Esc close
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.get_by_role("button", name="Toggle navigation sidebar").click()
            mobile_close = page.locator("div.fixed.inset-0").get_by_role("button", name="Close navigation drawer")
            await mobile_close.wait_for(state="visible", timeout=3000)
            await page.keyboard.press("Escape")
            await mobile_close.wait_for(state="detached", timeout=3000)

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
