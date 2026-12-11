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
