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
from core.offpeak import is_deepseek_offpeak, next_offpeak_utc, seconds_until_offpeak
from core.state import CompanionState
from core.tools.builtins import register_builtin_tools
from core.tools.dev_runner import register_dev_runner_tools
from core.tools.dev_tools import register_dev_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.worker import BackgroundWorker, WorkerConfig, register_worker_tools
from evals import run_evals as eval_mod
from plugins.rules.brain_chat import BrainChatRule
from ui.memory_viewer import MemoryViewerWindow

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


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


@pytest.mark.parametrize(
    ("dt_utc", "expected_offpeak"),
    [
        (datetime(2026, 12, 14, 0, 59, tzinfo=timezone.utc), True),   # Mon 00:59 UTC -> off-peak
        (datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc), False),   # Mon 01:00 UTC -> peak window 1
        (datetime(2026, 12, 14, 3, 59, tzinfo=timezone.utc), False),  # Mon 03:59 UTC -> peak window 1
        (datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc), True),    # Mon 04:00 UTC -> off-peak gap
        (datetime(2026, 12, 14, 5, 59, tzinfo=timezone.utc), True),   # Mon 05:59 UTC -> off-peak gap
        (datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc), False),   # Mon 06:00 UTC -> peak window 2
        (datetime(2026, 12, 14, 9, 59, tzinfo=timezone.utc), False),  # Mon 09:59 UTC -> peak window 2
        (datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc), True),   # Mon 10:00 UTC -> off-peak
        (datetime(2026, 12, 12, 2, 30, tzinfo=timezone.utc), True),   # Sat 02:30 UTC -> weekend off-peak
        (datetime(2026, 12, 13, 8, 15, tzinfo=timezone.utc), True),   # Sun 08:15 UTC -> weekend off-peak
    ],
)
def test_offpeak_clock_boundaries_and_holidays(dt_utc: datetime, expected_offpeak: bool) -> None:
    assert is_deepseek_offpeak(dt_utc) is expected_offpeak
    if expected_offpeak:
        assert next_offpeak_utc(dt_utc) == dt_utc
        assert seconds_until_offpeak(dt_utc) == 0.0
    else:
        nxt = next_offpeak_utc(dt_utc)
        assert nxt > dt_utc
        assert is_deepseek_offpeak(nxt) is True
        assert seconds_until_offpeak(dt_utc) == (nxt - dt_utc).total_seconds()

    # Configured holiday overrides weekday peak window to off-peak
    mon_peak = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)
    assert is_deepseek_offpeak(mon_peak, holidays=("2026-12-14",)) is True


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
    assert mem.get_meta("schema_version") == "6"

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

        # Verify worker tool scope was strictly READ_ONLY & worker_allowed
        assert seen_tools_in_worker
        for names in seen_tools_in_worker:
            assert "memory_add" not in names
            assert "memory_clear_category" not in names
            assert "screen_peek" not in names
            assert "dev_run_check" not in names
            assert "queue_job" not in names
            assert "memory_list" in names
            assert "dev_git_status_diff" in names

        # Verify activity log + calm breakpoint-gated ReactionIntent
        acts = mem.get_activity_log(action_types=["background_job_completed"], limit=5)
        assert len(acts) == 1 and acts[0]["trigger_source"] == "worker"
        await bus.drain()
        assert len(intents) == 1
        assert intents[0].payload["category"] == "background_job_completed"
        assert intents[0].payload["require_breakpoint"] is True
        assert intents[0].payload["user_triggered"] is False

        # Second call during peak sees only offpeak job -> idle
        assert await worker.process_one_due_job() == "idle"

        # 2. Switch to off-peak (Monday 11:00 UTC) with DeepSeek outage -> requeued, 0 Ollama calls
        clock_now[0] = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)
        ds_down[0] = True
        assert await worker.process_one_due_job() == "processed"
        j_after_outage = mem.get_job(j_offpeak["id"])
        assert j_after_outage["status"] == "queued"
        assert ollama_calls[0] == 0

        # 3. Privacy mode pauses worker cleanly
        state.set_privacy_mode(True)
        assert await worker.process_one_due_job() == "privacy_paused"
        state.set_privacy_mode(False)

        # 4. When DeepSeek recovers & run_after passes, off-peak job completes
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

        # 0-token shortcuts: "jobs", "show job <id>", "run job <id> now"
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "jobs", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        assert f"#{jid}" in replies[-1].payload["text"]

        await bus.publish(Event(topic="user.quick_reply", payload={"text": f"show job {jid}", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        assert f"Job #{jid}" in replies[-1].payload["text"]

        await bus.publish(Event(topic="user.quick_reply", payload={"text": f"run job {jid} now", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        assert f"Promoted job #{jid}" in replies[-1].payload["text"]
        assert mem.get_job(jid)["priority"] == "now"

        r_c = await reg.execute("cancel_job", {"job_id": jid}, t_ctx)
        assert r_c.ok is True
        assert mem.get_job(jid)["status"] == "cancelled"
    finally:
        unsub()
        await rule_inst.stop()
        state.detach()
        await brain.close()
        mem.close()


# ---------------------------------------------------------------------------
# 3. Detached MemoryViewerWindow Background Jobs Tab
# ---------------------------------------------------------------------------


def test_memory_viewer_background_jobs_tab(tmp_path: Path) -> None:
    _get_qapp()
    store = MemoryStore(db_path=tmp_path / "viewer_jobs.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    j1 = store.enqueue_job("repo_diff_audit", priority="offpeak")
    j2 = store.enqueue_job("study_notes_quiz", priority="now")
    store.complete_job(j2["id"], result_summary="3 quiz questions ready", result_markdown="# Quiz\n1. What is WAL?")

    win = MemoryViewerWindow(store, owns_store=False)
    try:
        win.show_background_jobs()
        assert win.is_jobs_view() is True
        assert len(win.displayed_jobs()) == 2

        assert win.select_job_by_id(j2["id"]) is True
        assert "# Quiz" in win.job_detail_view.toPlainText()

        assert win.select_job_by_id(j1["id"]) is True
        assert win.promote_selected_job_now() is True
        assert store.get_job(j1["id"])["priority"] == "now"

        assert win.cancel_selected_job() is True
        assert store.get_job(j1["id"])["status"] == "cancelled"
    finally:
        win.close()
        store.close()


# ---------------------------------------------------------------------------
# 4. Automated Agent Eval Harness Smoke Test
# ---------------------------------------------------------------------------


async def test_eval_harness_offline_100_percent_and_live_gate(tmp_path: Path) -> None:
    results = await eval_mod.run_offline_evals()
    assert len(results) >= 70
    suites = {r.suite for r in results}
    assert len(suites) == 11
    assert "real_emotions_phenomenology" in suites
    assert all(r.passed for r in results), [r for r in results if not r.passed]

    jpath, mpath, summary = eval_mod.write_scorecard(results, mode="offline", reports_dir=tmp_path)
    assert jpath.is_file()
    assert mpath.is_file()
    assert summary["pass_rate_pct"] == 100.0

    # Live mode refuses without --confirm-live
    assert eval_mod.main(["--mode", "live"]) == 2


def _build_registry() -> ToolRegistry:
    reg = ToolRegistry()
    register_builtin_tools(reg)
    register_dev_tools(reg)
    register_dev_runner_tools(reg, {})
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
