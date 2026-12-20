from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import tomllib
from typing import Any

import httpx
import pytest

from core.brain import HybridBrain
from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.tools.builtins import register_builtin_tools
from core.tools.dev_tools import register_dev_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.worker import BackgroundWorker, WorkerConfig, is_background_window_ready, register_worker_tools
from plugins.rules.brain_chat import BrainChatRule

PROJECT_ROOT = Path(__file__).resolve().parent.parent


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


# ---------------------------------------------------------------------------
# 1. DeepSeek Off-Peak Clock Boundaries
# ---------------------------------------------------------------------------


def test_background_window_readiness_helper() -> None:
    assert is_background_window_ready(idle_s=600.0, cpu_pct=20.0) is True
    assert is_background_window_ready(idle_s=10.0, cpu_pct=95.0) is False


# ---------------------------------------------------------------------------
# 2. BackgroundWorker Lifecycle, Isolation, Crash Recovery & Shortcuts
# ---------------------------------------------------------------------------


async def test_background_worker_lifecycle_recovery_and_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_7C_WRK", "sk-7c-wrk")
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    assert cfg["worker"]["max_worker_jobs_per_day"] == -1
    assert cfg["worker"]["max_retries"] == 2
    assert cfg["worker"]["max_tool_steps"] == -1
    assert cfg["worker"]["max_tool_calls_per_job"] == -1

    db_path = tmp_path / "worker.db"
    mem = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    mem.initialize()
    mem.initialize()  # idempotent migration
    assert mem.get_meta("schema_version") == "7"

    # Peak UTC Monday 02:00
    clock_now = [datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)]

    # Seed a crashed "running" job (retry_count=0 -> recovered) and one at max_retries=2 (-> failed)
    j_rec = mem.enqueue_job("episodic_digest", priority="now", now=clock_now[0])
    j_dead = mem.enqueue_job("custom_research_brief", priority="now", now=clock_now[0])
    with mem._write_tx() as conn:
        conn.execute("UPDATE background_jobs SET status = 'running', retry_count = 0 WHERE id = ?", (j_rec["id"],))
        conn.execute("UPDATE background_jobs SET status = 'running', retry_count = 2 WHERE id = ?", (j_dead["id"],))

    requeued, failed = mem.recover_running_jobs(max_retries=2, now=clock_now[0])
    assert (requeued, failed) == (1, 1)
    assert mem.get_job(j_rec["id"])["status"] == "queued"
    assert mem.get_job(j_rec["id"])["retry_count"] == 1
    assert mem.get_job(j_dead["id"])["status"] == "failed"

    reg = _build_registry()
    seen_tools_in_worker: list[list[str]] = []
    ollama_calls = [0]
    ds_down = [False]

    def _handler(req: httpx.Request) -> httpx.Response:
        if "/api/chat" in str(req.url):
            ollama_calls[0] += 1
            return httpx.Response(500, text="must not call ollama")
        if ds_down[0]:
            return httpx.Response(503, text="outage")
        body = json.loads(req.content.decode("utf-8"))
        tool_names = [t["function"]["name"] for t in body.get("tools", [])]
        seen_tools_in_worker.append(tool_names)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": _json_bubble("# Audit\nAll clean in worker output.")}}]},
        )

    async def _no_sleep(_s: float) -> None:
        return None

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    intents: list[Event] = []
    bus.subscribe("reaction.intent", lambda ev: intents.append(ev))

    brain = HybridBrain(
        {"api_key_env": "TEST_DF_7C_WRK", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_handler),
        sleep_fn=_no_sleep,
    )
    worker = BackgroundWorker(
        memory=mem,
        brain=brain,
        registry=reg,
        bus=bus,
        state=state,
        config=WorkerConfig(max_worker_jobs_per_day=3, max_retries=2, max_tool_steps=4, outage_backoff_s=60.0),
        now_utc_provider=lambda: clock_now[0],
    )

    try:
        # 1. Peak hour defers offpeak job, executes priority="now" job (recovered j_rec)
        j_offpeak = mem.enqueue_job("study_notes_quiz", priority="offpeak", now=clock_now[0])
        assert await worker.process_one_due_job() == "processed"
        assert mem.get_job(j_rec["id"])["status"] == "completed"
        assert mem.get_job(j_offpeak["id"])["status"] == "queued"

        # Verify worker receives consolidated tools cleanly
        assert seen_tools_in_worker
        for names in seen_tools_in_worker:
            assert "memory_manage" in names or "memory_list" in names
            assert "git_inspect" in names or "dev_git_status_diff" in names

        # Verify activity log + calm breakpoint-gated ReactionIntent
        acts = mem.get_activity_log(action_types=["background_job_completed"], limit=5)
        assert len(acts) == 1 and acts[0]["trigger_source"] == "worker"
        await bus.drain()
        assert len(intents) == 1
        assert intents[0].payload["category"] == "background_job_completed"
        assert intents[0].payload["require_breakpoint"] is True
        assert intents[0].payload["user_triggered"] is False

        # 2. Outage handling: cloud outage requeues next job without touching Ollama
        ds_down[0] = True
        assert await worker.process_one_due_job() == "processed"
        j_after_outage = mem.get_job(j_offpeak["id"])
        assert j_after_outage["status"] == "queued"
        assert ollama_calls[0] == 0

        # 3. Privacy mode pauses worker cleanly
        state.set_privacy_mode(True)
        assert await worker.process_one_due_job() == "privacy_paused"
        state.set_privacy_mode(False)

        # 4. When cloud recovers & run_after passes, queued job completes
        ds_down[0] = False
        clock_now[0] = datetime(2026, 12, 14, 11, 5, tzinfo=timezone.utc)
        assert await worker.process_one_due_job() == "processed"
        assert mem.get_job(j_offpeak["id"])["status"] == "completed"

        # 5. Daily cap reached (j_dead failed today + j_rec + j_offpeak = 3 == max_worker_jobs_per_day=3)
        j_extra = mem.enqueue_job("custom_research_brief", priority="now", now=clock_now[0])
        assert await worker.process_one_due_job() == "daily_cap"
        assert mem.get_job(j_extra["id"])["status"] == "queued"

        # 6. Zero-polling BackgroundWorker start/wake/stop runs queued job immediately on promotion
        worker.config.max_worker_jobs_per_day = 10
        await worker.start()
        try:
            await asyncio.sleep(0.1)
            assert mem.get_job(j_extra["id"])["status"] == "completed"
        finally:
            await worker.stop()
    finally:
        state.detach()
        await brain.close()
        mem.close()


async def test_worker_chat_tools_and_zero_token_shortcuts(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "wchat.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = _build_registry()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    brain = HybridBrain({"api_key_env": "TEST_UNUSED"})
    worker = BackgroundWorker(memory=mem, brain=brain, registry=reg, bus=bus, state=state)

    rule_inst = BrainChatRule()
    replies: list[Event] = []
    bus.subscribe("chat.assistant.reply", lambda ev: replies.append(ev))
    await rule_inst.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.wchat"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg,
            worker=worker,
        )
    )
    unsub = bus.subscribe("user.quick_reply", rule_inst.on_event, priority=Priority.HIGH)
    try:
        # Chat tool queue_job / list_jobs / read_job_result / cancel_job
        t_ctx = ToolContext(memory=mem, worker=worker)
        r_q = await reg.execute("queue_job", {"job_type": "repo_diff_audit", "prompt_or_payload": "check main", "priority": "offpeak"}, t_ctx)
        assert r_q.ok is True
        jid = json.loads(r_q.output)["job"]["id"]

        r_l = await reg.execute("list_jobs", {"status": "queued", "limit": 10}, t_ctx)
        assert json.loads(r_l.output)["count"] == 1

        # 0-token slash shortcut: "/jobs"
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "/jobs", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        assert f"#{jid}" in replies[-1].payload["text"]

        r_c = await reg.execute("cancel_job", {"job_id": jid}, t_ctx)
        assert r_c.ok is True
        assert mem.get_job(jid)["status"] == "cancelled"
    finally:
        unsub()
        await rule_inst.stop()
        state.detach()
        await brain.close()
        mem.close()


def _build_registry() -> ToolRegistry:
    reg = ToolRegistry()
    register_builtin_tools(reg)
    register_dev_tools(reg)
    register_worker_tools(reg)
    return reg


async def test_worker_unlimited_caps_and_curiosity_tool_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_7C_UNLIM", "sk-7c-unlim")
    w_cfg = WorkerConfig.from_mapping(
        {
            "enabled": True,
            "max_worker_jobs_per_day": -1,
            "max_tool_steps": "unlimited",
            "max_tool_calls_per_job": -1,
            "curiosity_enabled": True,
            "max_curiosity_wonderings_per_day": -1,
            "max_curiosity_tokens_per_day": "unlimited",
        }
    )
    assert w_cfg.max_worker_jobs_per_day == -1
    assert w_cfg.max_tool_steps == -1
    assert w_cfg.max_tool_calls_per_job == -1
    assert w_cfg.max_curiosity_wonderings_per_day == -1
    assert w_cfg.max_curiosity_tokens_per_day == -1

    mem = MemoryStore(db_path=tmp_path / "unlim_w.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = _build_registry()
    sat_offpeak = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)

    step_calls = [0]

    def _handler(req: httpx.Request) -> httpx.Response:
        step_calls[0] += 1
        body = json.loads(req.content.decode("utf-8"))
        # Simulate 3 tool steps (previously broken by min(-1, 3) -> clamped to 1)
        if step_calls[0] <= 2:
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
                                        "id": f"c_{step_calls[0]}",
                                        "type": "function",
                                        "function": {"name": "memory_list", "arguments": '{"category": null, "limit": 5}'},
                                    }
                                ],
                            },
                        }
                    ]
                },
                request=req,
            )
        assert body.get("tool_choice") != "none"
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "# Curiosity\nUnlimited steps worked."}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
            },
            request=req,
        )

    brain = HybridBrain(
        {"api_key_env": "TEST_DF_7C_UNLIM", "deepseek_retry_429_attempts": 0},
        transport=httpx.MockTransport(_handler),
    )
    worker = BackgroundWorker(
        memory=mem,
        brain=brain,
        registry=reg,
        config=w_cfg,
        now_utc_provider=lambda: sat_offpeak,
    )
    try:
        # Must NOT sleep until UTC midnight when max_worker_jobs_per_day == -1
        assert await worker._compute_sleep_seconds() is None
        j1 = mem.enqueue_job("custom_research_brief", priority="now", now=sat_offpeak)
        assert await worker.process_one_due_job() == "processed"
        assert mem.get_job(j1["id"])["status"] == "completed"

        # Curiosity wondering with -1 tool steps executes multi-step tools instead of clamping to 1
        step_calls[0] = 0
        mem.create_open_loop(
            topic="unlimited curiosity",
            context_summary="Verify multi-step read-only wondering",
            source_type="user_chat",
            source_trust="user_explicit",
        )
        cur_res = await worker.run_curiosity_wondering(now_utc=sat_offpeak)
        assert cur_res["ok"] is True
        assert step_calls[0] == 3
    finally:
        await brain.close()
        mem.close()
