from __future__ import annotations

import asyncio
import threading

from core.bus import Event, EventBus, Priority


async def test_wildcard_and_priority_ordering() -> None:
    bus = EventBus()
    order: list[str] = []

    bus.subscribe("*", lambda ev: order.append(f"star:{ev.topic}"), priority=Priority.LOW)
    bus.subscribe("sense.*", lambda ev: order.append(f"sense:{ev.topic}"), priority=Priority.NORMAL)
    bus.subscribe(
        "sense.fullscreen.*",
        lambda ev: order.append(f"fs:{ev.topic}"),
        priority=Priority.CRITICAL,
    )

    matched = await bus.publish(Event(topic="sense.fullscreen.entered", source="test"))
    assert matched == 3
    await bus.drain()

    assert order == [
        "fs:sense.fullscreen.entered",
        "sense:sense.fullscreen.entered",
        "star:sense.fullscreen.entered",
    ]


async def test_unsubscribe_stops_delivery() -> None:
    bus = EventBus()
    received: list[str] = []

    unsub = bus.subscribe("sense.*", lambda ev: received.append(ev.topic))
    await bus.publish(Event(topic="sense.one"))
    await bus.drain()
    assert received == ["sense.one"]

    unsub()
    unsub()  # Idempotent
    await bus.publish(Event(topic="sense.two"))
    await bus.drain()
    assert received == ["sense.one"]


async def test_crash_isolation_preserves_siblings() -> None:
    bus = EventBus()
    delivered: list[str] = []

    async def failing_handler(ev: Event) -> None:
        raise RuntimeError(f"boom on {ev.topic}")

    async def healthy_handler(ev: Event) -> None:
        delivered.append(ev.topic)

    bus.subscribe("sense.*", failing_handler, priority=Priority.CRITICAL, name="broken")
    bus.subscribe("sense.*", healthy_handler, priority=Priority.NORMAL, name="healthy")

    await bus.publish(Event(topic="sense.window.changed"))
    await bus.drain()

    assert bus.error_count == 1
    assert delivered == ["sense.window.changed"]


async def test_publish_threadsafe_from_worker_thread() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    got = asyncio.Event()
    seen: list[Event] = []

    async def handler(ev: Event) -> None:
        seen.append(ev)
        got.set()

    bus.subscribe("sense.thread.*", handler)

    def _worker() -> None:
        bus.publish_threadsafe(Event(topic="sense.thread.ping", payload={"ok": True}))

    t = threading.Thread(target=_worker)
    t.start()
    t.join(timeout=2.0)

    await asyncio.wait_for(got.wait(), timeout=2.0)
    assert len(seen) == 1
    assert seen[0].payload == {"ok": True}


async def test_shutdown_cancels_hanging_tasks() -> None:
    bus = EventBus()
    started = asyncio.Event()

    async def slow_handler(ev: Event) -> None:
        del ev
        started.set()
        await asyncio.sleep(10.0)

    bus.subscribe("sense.*", slow_handler)
    await bus.publish(Event(topic="sense.slow"))
    await asyncio.wait_for(started.wait(), timeout=1.0)

    await bus.shutdown(timeout=0.05)
    assert len(bus._inflight) == 0


async def test_critical_handlers_complete_before_normal_rules() -> None:
    bus = EventBus()
    state_log: list[str] = []
    observed_flag: list[bool] = []
    flag = {"ready": False}

    def sync_critical(ev: Event) -> None:
        del ev
        flag["ready"] = True
        state_log.append("sync_critical")

    async def async_critical(ev: Event) -> None:
        del ev
        await asyncio.sleep(0.02)
        state_log.append("async_critical_done")

    async def normal_rule(ev: Event) -> None:
        del ev
        observed_flag.append(flag["ready"])
        state_log.append("normal_rule")

    bus.subscribe("sense.*", normal_rule, priority=Priority.NORMAL, name="rule")
    bus.subscribe("sense.*", sync_critical, priority=Priority.CRITICAL, name="state_sync")
    bus.subscribe("sense.*", async_critical, priority=Priority.CRITICAL, name="state_async")

    await bus.publish(Event(topic="sense.window.changed"))
    await bus.drain()

    assert observed_flag == [True]
    assert state_log == ["sync_critical", "async_critical_done", "normal_rule"]
