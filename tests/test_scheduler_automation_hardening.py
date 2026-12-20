from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from core.automations import (
    AutomationEngine,
    cron_matches,
    register_automation_tools,
    validate_cron_expr,
)
from core.bus import Event, EventBus
from core.memory import MemoryStore
from core.scheduler import (
    TaskScheduler,
    _compute_next_daily_utc,
    register_scheduler_tools,
)
from core.tools.registry import ToolContext, ToolRegistry


# ---------------------------------------------------------------------------
# 1. _compute_next_daily_utc strict HH:MM validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_hhmm",
    [
        "",
        "   ",
        "9",
        "09",
        "9:5",
        "09:30:00",
        "24:00",
        "25:10",
        "12:60",
        "99:99",
        "-1:00",
        "+9:00",
        "ab:cd",
        "12:ab",
        None,
        930,
        True,
    ],
)
def test_compute_next_daily_utc_rejects_malformed_or_out_of_range(bad_hhmm: Any) -> None:
    now_utc = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        _compute_next_daily_utc(bad_hhmm, now_utc)


def test_compute_next_daily_utc_valid_same_day_and_rollover() -> None:
    now_utc = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    local_now = now_utc.astimezone()

    # Future time today (+1 hour, wrapping if 23:xx)
    future_local = (local_now + timedelta(hours=1)).replace(second=0, microsecond=0)
    hhmm_future = f"{future_local.hour:02d}:{future_local.minute:02d}"
    nxt_future = _compute_next_daily_utc(hhmm_future, now_utc)
    assert nxt_future.tzinfo == timezone.utc
    assert nxt_future > now_utc
    assert nxt_future.astimezone().hour == future_local.hour
    assert nxt_future.astimezone().minute == future_local.minute

    # Exact current minute must roll over to tomorrow
    hhmm_now = f"{local_now.hour}:{local_now.minute:02d}"
    nxt_tomorrow = _compute_next_daily_utc(hhmm_now, now_utc)
    assert nxt_tomorrow > now_utc
    assert (nxt_tomorrow - now_utc) >= timedelta(hours=23)


# ---------------------------------------------------------------------------
# 2. TaskScheduler._run_loop clears _wake_event before computing sleep
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_run_loop_preserves_wake_during_sleep_computation() -> None:
    scheduler = TaskScheduler(memory=None, worker=None)
    ticks = 0
    wake_was_clear_in_compute: list[bool] = []
    second_tick_done = asyncio.Event()

    async def _fake_tick_once(*, now_utc: datetime | None = None) -> int:
        nonlocal ticks
        ticks += 1
        if ticks >= 2:
            second_tick_done.set()
            scheduler._stop_event.set()
        return 0

    async def _fake_compute_sleep_s() -> float:
        wake_was_clear_in_compute.append(not scheduler._wake_event.is_set())
        if len(wake_was_clear_in_compute) == 1:
            # Simulate concurrent schedule_create waking the scheduler while sleep is computed
            scheduler.wake()
        return 300.0

    scheduler.tick_once = _fake_tick_once  # type: ignore[method-assign]
    scheduler._compute_sleep_s = _fake_compute_sleep_s  # type: ignore[method-assign]

    # Pre-set wake_event before loop begins to prove loop clears it before _compute_sleep_s
    scheduler._wake_event.set()
    loop_task = asyncio.create_task(scheduler._run_loop())
    try:
        await asyncio.wait_for(second_tick_done.wait(), timeout=1.0)
        await asyncio.wait_for(loop_task, timeout=1.0)
    finally:
        scheduler._stop_event.set()
        scheduler.wake()
        if not loop_task.done():
            loop_task.cancel()

    assert ticks >= 2
    assert wake_was_clear_in_compute[0] is True


# ---------------------------------------------------------------------------
# 3. TaskScheduler.tick_once per-task fault isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tick_once_isolates_malformed_tasks_and_runs_healthy_ones() -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    enqueued: list[dict[str, Any]] = []
    updates: list[tuple[int, dict[str, Any]]] = []
    worker_wakes = 0

    class _FakeWorker:
        def wake(self) -> None:
            nonlocal worker_wakes
            worker_wakes += 1

    class _FakeMemory:
        def claim_due_scheduled_tasks(self, now_utc: datetime) -> list[Any]:
            return [
                "not-a-mapping",
                {"id": 1, "name": "Bad Daily", "prompt": "p1", "schedule_kind": "daily", "daily_time_local": "25:99"},
                {"id": 2, "name": "Bad Interval", "prompt": "p2", "schedule_kind": "interval", "interval_seconds": "bad"},
                {"id": 3, "name": "Bad Kind", "prompt": "p3", "schedule_kind": "weekly"},
                {"id": 4, "name": "Empty Prompt", "prompt": "   ", "schedule_kind": "once"},
                {"id": 5, "name": "Good Once", "prompt": "Run report", "schedule_kind": "once"},
            ]

        def enqueue_job(self, kind: str, *, payload: dict[str, Any], priority: str, now: datetime) -> dict[str, Any]:
            enqueued.append({"kind": kind, "payload": payload, "priority": priority})
            return {"id": len(enqueued)}

        def update_scheduled_task(self, task_id: int, **kwargs: Any) -> dict[str, Any]:
            updates.append((task_id, kwargs))
            return {"id": task_id, **kwargs}

    scheduler = TaskScheduler(memory=_FakeMemory(), worker=_FakeWorker())
    fired = await scheduler.tick_once(now_utc=now)

    assert fired == 1
    assert worker_wakes == 1
    assert len(enqueued) == 1
    assert enqueued[0]["payload"]["schedule_id"] == 5

    by_id = {tid: kw for tid, kw in updates}
    for bad_id in (1, 2, 3, 4):
        assert bad_id in by_id
        assert by_id[bad_id]["enabled"] is False
        assert str(by_id[bad_id].get("last_result", "")).startswith("disabled:")
        assert not by_id[bad_id].get("increment_run_count")
    assert by_id[5]["enabled"] is False
    assert by_id[5]["increment_run_count"] is True


@pytest.mark.asyncio
async def test_tick_once_disables_corrupted_sqlite_task_persistently(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "sched_fault.db")
    mem.initialize()
    try:
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
        past = now - timedelta(minutes=5)
        bad_row = mem.create_scheduled_task(
            name="Corrupt Daily",
            prompt="Check mail",
            schedule_kind="daily",
            daily_time_local="25:99",
            next_run_at=past,
            now=past,
        )
        good_row = mem.create_scheduled_task(
            name="Healthy Interval",
            prompt="Ping service",
            schedule_kind="interval",
            interval_seconds=120,
            next_run_at=past,
            now=past,
        )
        scheduler = TaskScheduler(memory=mem, worker=None)

        fired_first = await scheduler.tick_once(now_utc=now)
        assert fired_first == 1

        bad_after = mem.get_scheduled_task(int(bad_row["id"]))
        good_after = mem.get_scheduled_task(int(good_row["id"]))
        assert bad_after is not None and bad_after["enabled"] is False
        assert "disabled:" in str(bad_after.get("last_result") or "")
        assert good_after is not None and good_after["enabled"] is True
        assert int(good_after["run_count"]) == 1

        # Second tick at same time claims neither (bad is disabled, good moved forward)
        assert await scheduler.tick_once(now_utc=now) == 0
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 4. _handle_schedule_create / _handle_schedule_cancel validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_val",
    ["abc", "10s", "12.5", "", 12.5, True, False, float("nan"), float("inf"), [], {}],
)
async def test_schedule_create_rejects_non_integer_delay_and_interval(tmp_path: Path, bad_val: Any) -> None:
    mem = MemoryStore(tmp_path / "sched_val.db")
    mem.initialize()
    try:
        reg = ToolRegistry()
        register_scheduler_tools(reg)
        ctx = ToolContext(memory=mem)

        r_delay = await reg.execute(
            "schedule_create",
            {"name": "Bad delay", "prompt": "Ping", "delay_seconds": bad_val, "interval_seconds": None, "daily_time_local": None},
            ctx,
        )
        assert not r_delay.ok
        assert json.loads(r_delay.output)["ok"] is False

        r_interval = await reg.execute(
            "schedule_create",
            {"name": "Bad interval", "prompt": "Ping", "delay_seconds": None, "interval_seconds": bad_val, "daily_time_local": None},
            ctx,
        )
        assert not r_interval.ok
        assert json.loads(r_interval.output)["ok"] is False

        assert mem.list_scheduled_tasks(include_disabled=True) == []
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_schedule_create_validates_daily_time_and_accepts_valid_inputs(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "sched_valid.db")
    mem.initialize()
    try:
        reg = ToolRegistry()
        register_scheduler_tools(reg)
        scheduler = TaskScheduler(memory=mem, worker=None)
        ctx = ToolContext(memory=mem, scheduler=scheduler)

        r_bad_daily = await reg.execute(
            "schedule_create",
            {"name": "Bad daily", "prompt": "Ping", "delay_seconds": None, "interval_seconds": None, "daily_time_local": "24:00"},
            ctx,
        )
        assert not r_bad_daily.ok

        r_bad_daily_type = await reg.execute(
            "schedule_create",
            {"name": "Bad daily type", "prompt": "Ping", "delay_seconds": None, "interval_seconds": None, "daily_time_local": 930},
            ctx,
        )
        assert not r_bad_daily_type.ok

        # Whole-number float, integer string, and valid daily HH:MM succeed
        r_once = await reg.execute(
            "schedule_create",
            {"name": "Float delay", "prompt": "Ping", "delay_seconds": 60.0, "interval_seconds": None, "daily_time_local": None},
            ctx,
        )
        assert r_once.ok

        r_iv = await reg.execute(
            "schedule_create",
            {"name": "Int str interval", "prompt": "Ping", "delay_seconds": "15", "interval_seconds": "120", "daily_time_local": None},
            ctx,
        )
        assert r_iv.ok

        r_daily = await reg.execute(
            "schedule_create",
            {"name": "Daily ok", "prompt": "Morning", "delay_seconds": None, "interval_seconds": None, "daily_time_local": "09:15"},
            ctx,
        )
        assert r_daily.ok

        # Cancel rejects boolean and invalid IDs
        r_cancel_bool = await reg.execute("schedule_cancel", {"schedule_id": True}, ctx)
        assert not r_cancel_bool.ok
        r_cancel_str = await reg.execute("schedule_cancel", {"schedule_id": "nope"}, ctx)
        assert not r_cancel_str.ok
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 5. core/automations.py validation & safe automation_id parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("0 9 * * *", True),
        ("*/15 8-18 * * 1-5", True),
        ("0,30 9,17 1 1 0", True),
        ("0 9 * * 7", True),
        ("", False),
        ("* * *", False),
        ("60 * * * *", False),
        ("* 24 * * *", False),
        ("* * 0 * *", False),
        ("* * * 13 *", False),
        ("* * * * 8", False),
        ("*/0 * * * *", False),
        ("10-5 * * * *", False),
        ("5/2 * * * *", False),
        ("1,,2 * * * *", False),
        ("abc * * * *", False),
        (None, False),
    ],
)
def test_validate_cron_expr_and_cron_matches(expr: Any, expected: bool) -> None:
    ok, _err = validate_cron_expr(expr)
    assert ok is expected
    if not expected and isinstance(expr, str):
        assert cron_matches(expr, datetime(2026, 6, 15, 9, 0)) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"name": "", "trigger_type": "cron", "trigger_config": {"expr": "0 9 * * *"}, "action_prompt": "Hi", "enabled": True},
        {"name": "   ", "trigger_type": "cron", "trigger_config": {"expr": "0 9 * * *"}, "action_prompt": "Hi", "enabled": True},
        {"name": "A", "trigger_type": "cron", "trigger_config": {"expr": "0 9 * * *"}, "action_prompt": "", "enabled": True},
        {"name": "A", "trigger_type": "bogus", "trigger_config": {}, "action_prompt": "Hi", "enabled": True},
        {"name": "A", "trigger_type": "cron", "trigger_config": "bad", "action_prompt": "Hi", "enabled": True},
        {"name": "A", "trigger_type": "cron", "trigger_config": {"expr": "60 * * * *"}, "action_prompt": "Hi", "enabled": True},
        {"name": "A", "trigger_type": "cron", "trigger_config": {}, "action_prompt": "Hi", "enabled": True},
        {"name": "A", "trigger_type": "app_event", "trigger_config": {"pattern": "  "}, "action_prompt": "Hi", "enabled": True},
        {"name": "A", "trigger_type": "file_created", "trigger_config": {}, "action_prompt": "Hi", "enabled": True},
        {"name": "A", "trigger_type": "system_threshold", "trigger_config": {"pattern": 123}, "action_prompt": "Hi", "enabled": True},
        {"name": "A", "trigger_type": "cron", "trigger_config": {"expr": "0 9 * * *"}, "action_prompt": "Hi", "enabled": "false"},
    ],
)
async def test_automation_create_rejects_invalid_inputs(tmp_path: Path, payload: dict[str, Any]) -> None:
    mem = MemoryStore(tmp_path / "auto_bad.db")
    mem.initialize()
    try:
        reg = ToolRegistry()
        register_automation_tools(reg)
        ctx = ToolContext(memory=mem)

        res = await reg.execute("automation_create", payload, ctx)
        assert not res.ok
        assert json.loads(res.output)["ok"] is False
        assert mem.list_automations() == []
    finally:
        mem.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_id",
    ["abc", "", None, 0, -5, True, False, 1.5, math.nan, math.inf, [], {}],
)
async def test_automation_id_handlers_and_run_now_reject_invalid_ids(tmp_path: Path, bad_id: Any) -> None:
    mem = MemoryStore(tmp_path / "auto_ids.db")
    mem.initialize()
    try:
        bus = EventBus()
        eng = AutomationEngine(memory=mem, bus=bus)
        reg = ToolRegistry()
        register_automation_tools(reg)
        ctx = ToolContext(memory=mem, bus=bus, automation_engine=eng)

        r_toggle = await reg.execute("automation_toggle", {"automation_id": bad_id, "enabled": False}, ctx)
        assert not r_toggle.ok
        assert "Invalid automation_id" in json.loads(r_toggle.output)["error"]

        r_del = await reg.execute("automation_delete", {"automation_id": bad_id}, ctx)
        assert not r_del.ok
        assert "Invalid automation_id" in json.loads(r_del.output)["error"]

        r_run = await reg.execute("automation_run_now", {"automation_id": bad_id}, ctx)
        assert not r_run.ok
        assert "Invalid automation_id" in json.loads(r_run.output)["error"]

        direct = await eng.run_now(bad_id)
        assert direct["ok"] is False
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_automation_crud_and_engine_fault_isolation(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "auto_ok.db")
    mem.initialize()
    try:
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        started_events: list[dict[str, Any]] = []
        spoofed_user_events: list[dict[str, Any]] = []
        bus.subscribe("automation.run.started", lambda ev: started_events.append(dict(ev.payload)))
        bus.subscribe("user.quick_reply", lambda ev: spoofed_user_events.append(dict(ev.payload)))

        eng = AutomationEngine(memory=mem, bus=bus)
        reg = ToolRegistry()
        register_automation_tools(reg)
        ctx = ToolContext(memory=mem, bus=bus, automation_engine=eng)

        # enabled=None defaults to True; system_threshold allows empty pattern
        r_sys = await reg.execute(
            "automation_create",
            {"name": "Alert Watcher", "trigger_type": "system_threshold", "trigger_config": {}, "action_prompt": "Inspect alert", "enabled": None},
            ctx,
        )
        assert r_sys.ok
        sys_auto = json.loads(r_sys.output)["automation"]
        assert sys_auto["enabled"] is True

        # Non-boolean enabled rejected in automation_toggle
        r_bad_toggle = await reg.execute("automation_toggle", {"automation_id": sys_auto["id"], "enabled": "false"}, ctx)
        assert not r_bad_toggle.ok

        # Valid toggle / run_now / delete with numeric string ID (runs on isolated auto_<id> lane, never spoofs user chat)
        r_run = await reg.execute("automation_run_now", {"automation_id": str(sys_auto["id"])}, ctx)
        assert r_run.ok
        run_out = json.loads(r_run.output)
        assert run_out["thread_id"] == f"auto_{sys_auto['id']}"
        await bus.drain()
        assert len(started_events) == 1
        assert started_events[0]["thread_id"] == f"auto_{sys_auto['id']}"
        assert spoofed_user_events == []

        r_toggle = await reg.execute("automation_toggle", {"automation_id": sys_auto["id"], "enabled": False}, ctx)
        assert r_toggle.ok
        assert json.loads(r_toggle.output)["automation"]["enabled"] is False

        r_del = await reg.execute("automation_delete", {"automation_id": sys_auto["id"]}, ctx)
        assert r_del.ok

        # Fault isolation in evaluate_cron / _on_app_event with malformed stored entries
        class _MixedMemory:
            def list_automations(self, *, enabled_only: bool = False) -> list[Any]:
                return [
                    "bad-entry",
                    {"id": "bad-id", "trigger_type": "cron", "trigger_config": {"expr": "0 9 * * *"}},
                    {"id": 10, "trigger_type": "cron", "trigger_config": "not-a-dict"},
                    {"id": 11, "trigger_type": "cron", "trigger_config": {"expr": "0 9 * * *"}},
                    {"id": 12, "trigger_type": "app_event", "trigger_config": "not-a-dict"},
                    {"id": 13, "trigger_type": "app_event", "trigger_config": {"pattern": "code"}},
                ]

            def get_automation(self, aid: int) -> dict[str, Any] | None:
                return {"id": aid, "name": f"Auto {aid}", "action_prompt": f"Prompt {aid}"}

            def record_automation_run(self, aid: int, *, status: str, output: str = "") -> dict[str, Any]:
                return {"id": aid, "status": status, "output": output}

        mixed_eng = AutomationEngine(memory=_MixedMemory(), bus=bus)
        fired = await mixed_eng.evaluate_cron(datetime(2026, 6, 15, 9, 0))
        assert fired == [11]

        await mixed_eng._on_app_event(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "Editor"}))
        await bus.drain()
        assert any(p.get("name") == "Auto 13" and p.get("thread_id") == "auto_13" for p in started_events)
        assert spoofed_user_events == []
        await bus.shutdown()
    finally:
        mem.close()
