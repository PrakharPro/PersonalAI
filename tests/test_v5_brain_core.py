from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.automations import AutomationEngine
from core.brain import BrainConfig, BrainContext, BrainResponse, HybridBrain, StreamTextFilter
from core.bus import Event, EventBus, Priority
from core.memory import HashingEmbedder, MemoryStore
from core.providers import ALL_CLOUD_PROVIDERS
from core.skills import SkillManager
from core.subagents import SubagentManager, register_subagent_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.worker import BackgroundWorker, WorkerConfig, _ALLOWED_CLOUD_PROVIDERS


def test_stream_text_filter_native_markdown_and_legacy_json_fallback() -> None:
    # 1. Native Markdown streams immediately (0ms TTFT)
    f_native = StreamTextFilter()
    assert f_native.feed("Hello ") == "Hello "
    assert f_native.feed("**world**") == "**world**"
    assert f_native.emitted_text == "Hello **world**"

    # 2. Optional <kiri-meta mood="..."/> prefix stripped and parsed without leaking tag
    f_meta = StreamTextFilter()
    assert f_meta.feed('<kiri-meta mo') == ""
    assert f_meta.feed('od="copilot"/>Ready now.') == "Ready now."
    assert f_meta.extract_meta() == {"mood": "copilot"}
    assert f_meta.emitted_text == "Ready now."

    # 3. Transparent legacy JSON envelope unwrapping
    f_json = StreamTextFilter()
    chunks = [
        '{"subvocal": "plan", "mood": "chill", ',
        '"bubble": "Line 1\\nLine 2 \\"ok\\""}',
    ]
    out = "".join(f_json.feed(c) for c in chunks)
    assert out == 'Line 1\nLine 2 "ok"'
    assert f_json.extract_meta() == {"mood": "chill"}


@pytest.mark.asyncio
async def test_on_reasoning_delta_streaming_in_respond_with_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_V5_REASON_KEY", "sk-v5-reason")

    sse_lines = [
        'data: {"choices":[{"delta":{"reasoning_content":"Thinking step 1. "}}]}\n\n',
        'data: {"choices":[{"delta":{"reasoning_content":"Thinking step 2."}}]}\n\n',
        'data: {"choices":[{"delta":{"content":"<kiri-meta mood=\\"copilot\\"/>Final "}}]}\n\n',
        'data: {"choices":[{"delta":{"content":"Markdown answer."}}]}\n\n',
        'data: {"choices":[{"finish_reason":"stop","delta":{}}],"usage":{"prompt_tokens":20,"completion_tokens":12}}\n\n',
        "data: [DONE]\n\n",
    ]

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="".join(sse_lines).encode("utf-8"),
        )

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_V5_REASON_KEY"},
        transport=httpx.MockTransport(_handler),
    )
    try:
        text_deltas: list[str] = []
        reason_deltas: list[str] = []
        metas: list[dict[str, Any]] = []
        reg = ToolRegistry()
        resp = await brain.respond_with_tools(
            "analyze this",
            context=BrainContext(surface="chat_window", stream_mode=True),
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg),
            on_text_delta=text_deltas.append,
            on_reasoning_delta=reason_deltas.append,
            on_meta=metas.append,
        )
        assert "".join(reason_deltas) == "Thinking step 1. Thinking step 2."
        assert "".join(text_deltas) == "Final Markdown answer."
        assert metas == [{"mood": "copilot"}]
        assert resp.bubble == "Final Markdown answer."
        assert resp.mood == "copilot"
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_multi_turn_tool_trajectory_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_V5_TRAJ_KEY", "sk-v5-traj")
    seen_messages: list[list[dict[str, Any]]] = []
    turn_step = [0]

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_messages.append(body["messages"])
        turn_step[0] += 1
        if turn_step[0] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_traj_1",
                                        "type": "function",
                                        "function": {"name": "probe_val", "arguments": "{}"},
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        if turn_step[0] == 2:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "Value is 42."}}]},
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Confirmed 42 from prior tool call."}}]},
        )

    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="probe_val",
            description="Return test value",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output='{"answer": 42}'),
        )
    )

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_V5_TRAJ_KEY"},
        transport=httpx.MockTransport(_handler),
    )
    try:
        ctx = BrainContext(thread_id="thr_traj", surface="chat_window")
        tctx = ToolContext(brain=brain, registry=reg, thread_id="thr_traj")
        r1 = await brain.respond_with_tools("get value", context=ctx, registry=reg, tool_ctx=tctx)
        assert r1.bubble == "Value is 42."

        # Follow-up turn must replay prior turn's structured tool_calls & tool output in messages
        r2 = await brain.respond_with_tools("what did probe_val return?", context=ctx, registry=reg, tool_ctx=tctx)
        assert r2.bubble == "Confirmed 42 from prior tool call."
        turn2_msgs = seen_messages[-1]
        assert any(
            m.get("role") == "assistant" and any(tc.get("id") == "call_traj_1" for tc in (m.get("tool_calls") or []))
            for m in turn2_msgs
        )
        assert any(m.get("role") == "tool" and m.get("tool_call_id") == "call_traj_1" and "42" in str(m.get("content")) for m in turn2_msgs)
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_parallel_dag_disjoint_write_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_V5_DAG_KEY", "sk-v5-dag")
    active = [0]
    max_concurrent = [0]
    same_path_overlap = [False]
    active_paths: set[str] = set()

    async def _fake_fs_write(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        p = str(args["path"])
        if p in active_paths:
            same_path_overlap[0] = True
        active_paths.add(p)
        active[0] += 1
        max_concurrent[0] = max(max_concurrent[0], active[0])
        await asyncio.sleep(0.06)
        Path(p).write_text(str(args.get("content", "")), encoding="utf-8")
        active[0] -= 1
        active_paths.discard(p)
        return ToolResult(ok=True, output=json.dumps({"ok": True, "path": p}), summary=f"wrote {Path(p).name}")

    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="fs_write",
            description="Write file",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
            tier=ToolTier.SAFE_WRITE,
            mutating=True,
            handler=_fake_fs_write,
        )
    )

    f_a = tmp_path / "a.txt"
    f_b = tmp_path / "b.txt"
    calls = [0]

    def _handler(_req: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {"id": "w1", "type": "function", "function": {"name": "fs_write", "arguments": json.dumps({"path": str(f_a), "content": "A1"})}},
                                    {"id": "w2", "type": "function", "function": {"name": "fs_write", "arguments": json.dumps({"path": str(f_b), "content": "B1"})}},
                                    {"id": "w3", "type": "function", "function": {"name": "fs_write", "arguments": json.dumps({"path": str(f_a), "content": "A2"})}},
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "All written."}}]})

    brain = HybridBrain(
        {"primary_provider": "deepseek", "api_key_env": "TEST_V5_DAG_KEY"},
        transport=httpx.MockTransport(_handler),
    )
    try:
        resp = await brain.respond_with_tools(
            "write files",
            context=BrainContext(surface="chat_window", trust_mode="full_auto", workspace_path=str(tmp_path)),
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg, active_workspace_path=str(tmp_path)),
        )
        assert resp.bubble == "All written."
        # Disjoint writes w1 (a.txt) & w2 (b.txt) ran concurrently, while w3 (a.txt) waited for w1!
        assert max_concurrent[0] == 2
        assert same_path_overlap[0] is False
        assert f_a.read_text(encoding="utf-8") == "A2"
        assert f_b.read_text(encoding="utf-8") == "B1"
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_subagent_worktree_preservation_apply_and_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "sub_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    (repo / "hello.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    class _FakeSubBrain:
        async def respond_with_tools(
            self,
            prompt: str,
            *,
            context: BrainContext,
            registry: ToolRegistry,
            tool_ctx: ToolContext,
            on_text_delta: Any = None,
            on_reasoning_delta: Any = None,
            **_kw: Any,
        ) -> BrainResponse:
            del prompt, registry
            wt_dir = Path(context.workspace_path or tool_ctx.active_workspace_path)
            (wt_dir / "hello.txt").write_text("base\nupdated by subagent\n", encoding="utf-8")
            (wt_dir / "new_file.txt").write_text("brand new\n", encoding="utf-8")
            if callable(on_reasoning_delta):
                on_reasoning_delta("editing worktree")
            if callable(on_text_delta):
                on_text_delta("Edited hello.txt and added new_file.txt.")
            return BrainResponse(
                mood="copilot",
                delay_seconds=0.0,
                bubble="Edited hello.txt and added new_file.txt.",
                follow_up_mode="none",
                provider="gemini",
                model="gemini-4-helium",
            )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    progress_events: list[dict[str, Any]] = []
    bus.subscribe("subagent.progress", lambda ev: progress_events.append(dict(ev.payload)))

    reg = ToolRegistry()
    register_subagent_tools(reg)
    mgr = SubagentManager()
    ctx = ToolContext(
        brain=_FakeSubBrain(),
        registry=reg,
        bus=bus,
        subagent_manager=mgr,
        active_workspace_path=str(repo),
    )

    try:
        # 1. Spawn with isolate_worktree=True -> edits preserved instead of destroyed
        sp = await reg.execute(
            "subagent_spawn",
            {"role": "Coder", "task": "Update hello.txt", "isolate_worktree": True},
            ctx,
        )
        assert sp.ok
        sub_id = json.loads(sp.output)["subagent"]["id"]
        wait_res = await mgr.wait_many([sub_id], timeout_s=10.0)
        assert wait_res["ok"] is True
        info = wait_res["subagents"][0]
        assert info["status"] == "completed"
        assert info["worktree_preserved"] is True
        assert "hello.txt" in info["changed_files"]
        assert Path(info["worktree_path"]).is_dir()
        await bus.drain()
        assert any(p.get("kind") == "reasoning_delta" for p in progress_events)

        # 2. Apply preserved worktree changes cleanly to main repo & verify cleanup
        ap = await reg.execute("subagent_apply", {"subagent_id": sub_id, "cleanup_after": True}, ctx)
        assert ap.ok
        ap_data = json.loads(ap.output)
        assert ap_data["ok"] is True
        assert "updated by subagent" in (repo / "hello.txt").read_text(encoding="utf-8")
        assert (repo / "new_file.txt").read_text(encoding="utf-8") == "brand new\n"
        assert mgr.get_run(sub_id)["worktree_preserved"] is False

        # 3. Second spawn -> discard via subagent_cleanup without modifying main repo
        sp2 = await reg.execute(
            "subagent_spawn",
            {"role": "Scratch", "task": "Temp experiment", "isolate_worktree": True},
            ctx,
        )
        sub_id2 = json.loads(sp2.output)["subagent"]["id"]
        await mgr.wait_many([sub_id2], timeout_s=10.0)
        wt2 = Path(mgr.get_run(sub_id2)["worktree_path"])
        assert wt2.is_dir()
        cl = await reg.execute("subagent_cleanup", {"subagent_id": sub_id2}, ctx)
        assert cl.ok
        assert json.loads(cl.output)["cleaned_up"] is True
        assert not wt2.exists()
    finally:
        await mgr.shutdown()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_background_worker_accepts_all_cloud_providers(tmp_path: Path) -> None:
    assert _ALLOWED_CLOUD_PROVIDERS == frozenset(ALL_CLOUD_PROVIDERS)
    assert {"gemini", "deepseek", "anthropic", "openai", "openrouter", "custom"}.issubset(_ALLOWED_CLOUD_PROVIDERS)

    mem = MemoryStore(db_path=tmp_path / "wrk_all.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        for prov in ("anthropic", "openai", "openrouter"):
            job = mem.enqueue_job("custom_research_brief", payload={"topic": prov}, priority="now")

            class _FakeProvBrain:
                privacy_mode = False

                async def respond_with_tools(self, *_a: Any, _p: str = prov, **_kw: Any) -> BrainResponse:
                    return BrainResponse(
                        mood="copilot",
                        delay_seconds=0.0,
                        bubble=f"# Report\nCompleted via {_p}.",
                        follow_up_mode="none",
                        provider=_p,
                        model=f"{_p}-model",
                        raw_provider=_p,
                        raw_model=f"{_p}-model",
                        finish_reason="stop",
                    )

            worker = BackgroundWorker(
                memory=mem,
                brain=_FakeProvBrain(),
                registry=ToolRegistry(),
                config=WorkerConfig(enabled=True),
            )
            status = await worker.process_one_due_job()
            assert status == "processed"
            done = mem.get_job(int(job["id"]))
            assert done is not None and done["status"] == "completed"
            assert f"Completed via {prov}" in str(done.get("result_markdown", ""))
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_automation_engine_runs_isolated_thread_without_cancelling_user_chat(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "auto_iso.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    try:
        user_events: list[Event] = []
        started_events: list[Event] = []
        bus.subscribe("user.quick_reply", lambda ev: user_events.append(ev))
        bus.subscribe("automation.run.started", lambda ev: started_events.append(ev))

        woken = [0]

        class _FakeWorker:
            def wake(self) -> None:
                woken[0] += 1

        auto = mem.create_automation(
            name="Nightly Health Check",
            trigger_type="cron",
            trigger_config={"expr": "0 3 * * *"},
            action_prompt="Check disk usage and report",
        )
        eng = AutomationEngine(memory=mem, bus=bus, worker=_FakeWorker())
        res = await eng.run_now(auto["id"], trigger_context={"source": "cron"})
        await bus.drain()

        assert res["ok"] is True
        assert res["thread_id"] == f"auto_{auto['id']}"
        assert res["job_id"] is not None
        assert woken[0] == 1
        assert user_events == []  # NEVER spoofs user.quick_reply or cancels active user chat
        assert len(started_events) == 1
        job = mem.get_job(int(res["job_id"]))
        assert job is not None
        assert job["payload"]["thread_id"] == f"auto_{auto['id']}"
        assert job["payload"]["automation_id"] == auto["id"]
    finally:
        await bus.shutdown()
        mem.close()


def test_skill_manager_mtime_cache_and_match_triggered_skills(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    mgr = SkillManager(root_dir=skills_dir, builtin_dir=tmp_path / "empty_builtin")
    created = mgr.create_skill(
        name="deploy-helper",
        description="Deploy service to staging",
        triggers=["deploy staging", "release build"],
        instructions="Run tests then deploy.",
    )
    assert created["slug"] == "deploy-helper"

    # First read populates mtime cache; second read hits cache cleanly
    s1 = mgr.read_skill("deploy-helper")
    assert s1 is not None and "Run tests then deploy." in s1["instructions"]
    cache_size = len(mgr._file_cache)
    assert cache_size == 1
    s2 = mgr.read_skill("deploy-helper")
    assert s2 is not None and s2["instructions"] == s1["instructions"]

    # External disk edit with bumped mtime invalidates cache automatically
    skill_md = skills_dir / "deploy-helper" / "SKILL.md"
    raw = skill_md.read_text(encoding="utf-8").replace("Run tests then deploy.", "Run full CI then deploy.")
    skill_md.write_text(raw, encoding="utf-8")
    bumped = skill_md.stat().st_mtime + 5.0
    import os
    os.utime(skill_md, (bumped, bumped))
    s3 = mgr.read_skill("deploy-helper")
    assert s3 is not None and "Run full CI then deploy." in s3["instructions"]

    # Trigger matching: explicit /skill:<slug>, /<slug>, and frontmatter trigger phrase
    assert [m["slug"] for m in mgr.match_triggered_skills("/skill:deploy-helper now")] == ["deploy-helper"]
    assert [m["slug"] for m in mgr.match_triggered_skills("/deploy-helper please")] == ["deploy-helper"]
    assert [m["slug"] for m in mgr.match_triggered_skills("Can you deploy staging for me?")] == ["deploy-helper"]
    assert mgr.match_triggered_skills("unrelated weather chat") == []


@pytest.mark.asyncio
async def test_event_bus_o1_exact_dispatch_and_inline_stream_fast_path() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    try:
        # Register 200 distinct exact topics + 1 wildcard
        hits: list[str] = []
        for i in range(200):
            bus.subscribe(f"topic.item.{i}", lambda ev, idx=i: hits.append(f"exact:{idx}"), priority=Priority.NORMAL)
        bus.subscribe("chat.stream.delta", lambda ev: hits.append(f"stream:{ev.payload['delta']}"), priority=Priority.HIGH)
        bus.subscribe("chat.stream.*", lambda ev: hits.append(f"wild:{ev.topic}"), priority=Priority.LOW)

        assert len(bus._exact_subs) == 201
        assert len(bus._wildcard_subs) == 1

        # Exact-topic lookup dispatches only target handler
        bus.emit_nowait(Event(topic="topic.item.137", payload={}))
        await bus.drain()
        assert hits == ["exact:137"]

        # Inline fast-path for chat.stream.delta invokes sync handler immediately during emit_nowait (0 task lag)
        hits.clear()
        bus.emit_nowait(Event(topic="chat.stream.delta", payload={"delta": "tok"}))
        assert "stream:tok" in hits
        assert "wild:chat.stream.delta" in hits
    finally:
        await bus.shutdown()
