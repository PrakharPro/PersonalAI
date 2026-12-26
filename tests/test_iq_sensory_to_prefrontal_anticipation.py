from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from core.bus import EventBus
from core.loader import PluginContext
from core.research import DeepResearchEngine, get_research_engine
from core.state import CompanionState
from core.synapses.browser_bridge_research_synapse import (
    BrowserBridgeResearchSynapse,
    classify_tab_signal,
)
from plugins.senses.browser_bridge import BrowserBridgeSense


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def test_classify_tab_signal_distinguishes_doc_error_dev_and_casual_tabs() -> None:
    doc = classify_tab_signal({
        "tab_id": 1,
        "title": "asyncio — Asynchronous I/O - Python 3.12 documentation",
        "url": "https://docs.python.org/3/library/asyncio.html",
        "domain": "docs.python.org",
    })
    assert doc["is_doc"] is True
    assert doc["is_error"] is False
    assert doc["is_relevant"] is True

    err = classify_tab_signal({
        "tab_id": 2,
        "title": "RuntimeError: Event loop is closed - Stack Overflow",
        "url": "https://stackoverflow.com/questions/45600579/asyncio-event-loop-is-closed",
        "domain": "",
    })
    assert err["domain"] == "stackoverflow.com"
    assert err["is_doc"] is True
    assert err["is_error"] is True
    assert "RuntimeError" in err["error_markers"]
    assert err["is_relevant"] is True

    local = classify_tab_signal({
        "tab_id": 3,
        "title": "Vite Dev Server",
        "url": "http://localhost:5173/dashboard",
        "domain": "localhost",
    })
    assert local["is_dev_local"] is True
    assert local["is_relevant"] is True

    casual = classify_tab_signal({
        "tab_id": 4,
        "title": "Lo-fi Hip Hop Radio - Beats to Relax/Study to",
        "url": "https://youtube.com/watch?v=jfKfPfyJRdk",
        "domain": "youtube.com",
    })
    assert casual["is_doc"] is False
    assert casual["is_error"] is False
    assert casual["is_dev_local"] is False
    assert casual["is_relevant"] is False


def test_synapse_ignores_casual_switches_same_tab_heartbeats_and_expired_windows() -> None:
    clock = _FakeClock()
    engine = DeepResearchEngine()
    synapse = BrowserBridgeResearchSynapse(
        research_engine=engine,
        window_s=60.0,
        switch_threshold=4,
        min_distinct_tabs=2,
        cooldown_s=300.0,
        clock=clock,
    )

    # Casual switches never trigger
    for i in range(6):
        res = synapse.observe_tab_event({
            "tab_id": 10 + (i % 2),
            "title": f"Music Track {i}",
            "url": f"https://youtube.com/watch?v=track{i}",
            "domain": "youtube.com",
        })
        assert res["triggered"] is False
        assert res["reason"] == "non_doc_error_tab"

    # Same-tab heartbeat deduplicated
    tab_doc = {
        "tab_id": 20,
        "title": "FastAPI Lifespan Docs",
        "url": "https://fastapi.tiangolo.com/advanced/events/",
        "domain": "fastapi.tiangolo.com",
    }
    first = synapse.observe_tab_event(tab_doc)
    assert first["triggered"] is False
    assert first["reason"] == "below_threshold"
    for _ in range(5):
        dup = synapse.observe_tab_event(tab_doc)
        assert dup["triggered"] is False
        assert dup["reason"] == "same_tab"

    # Window expiration resets thrash accumulation
    clock.advance(65.0)
    after_expire = synapse.observe_tab_event({
        "tab_id": 21,
        "title": "ImportError circular import - Stack Overflow",
        "url": "https://stackoverflow.com/questions/1234/circular-import",
        "domain": "stackoverflow.com",
    })
    assert after_expire["triggered"] is False
    assert after_expire["relevant_switches"] == 1
    assert list(engine._brief_queue) == []


def test_synapse_queues_key2_brief_enforces_cooldown_and_allows_distinct_topic() -> None:
    clock = _FakeClock()
    engine = DeepResearchEngine()
    synapse = BrowserBridgeResearchSynapse(
        research_engine=engine,
        window_s=90.0,
        switch_threshold=4,
        min_distinct_tabs=2,
        cooldown_s=300.0,
        clock=clock,
    )

    tabs_a = [
        {"tab_id": 1, "title": "RuntimeError event loop closed - Stack Overflow", "url": "https://stackoverflow.com/questions/1/event-loop-closed", "domain": "stackoverflow.com"},
        {"tab_id": 2, "title": "asyncio event loop - Python docs", "url": "https://docs.python.org/3/library/asyncio-eventloop.html", "domain": "docs.python.org"},
        {"tab_id": 1, "title": "RuntimeError event loop closed - Stack Overflow", "url": "https://stackoverflow.com/questions/1/event-loop-closed", "domain": "stackoverflow.com"},
        {"tab_id": 2, "title": "asyncio event loop - Python docs", "url": "https://docs.python.org/3/library/asyncio-eventloop.html", "domain": "docs.python.org"},
    ]
    results = [synapse.observe_tab_event(t) for t in tabs_a]
    assert all(r["triggered"] is False for r in results[:3])
    last = results[3]
    assert last["triggered"] is True
    assert last["queued"] is True
    assert "RuntimeError" in last["error_markers"]
    assert "RuntimeError" in last["query"]
    assert "stackoverflow.com" in last["domains"]
    assert "docs.python.org" in last["domains"]
    assert 0.0 < last["thrash_score"] <= 1.0

    briefs = list(engine._brief_queue)
    assert len(briefs) == 1
    assert briefs[0]["priority"] == "key2_background"

    # Immediate repeat of same topic hits cooldown
    clock.advance(5.0)
    cooldown_res = synapse.observe_tab_event(tabs_a[0])
    assert cooldown_res["triggered"] is False
    assert cooldown_res["reason"] == "cooldown"
    assert len(engine._brief_queue) == 1

    # Distinct error topic after window advances queues a second brief
    clock.advance(120.0)
    tabs_b = [
        {"tab_id": 3, "title": "EADDRINUSE port 8765 already in use - GitHub Issues", "url": "https://github.com/org/repo/issues/42", "domain": "github.com"},
        {"tab_id": 4, "title": "Node net server listen EADDRINUSE docs", "url": "https://example.org/docs/net-eaddrinuse", "domain": "example.org"},
        {"tab_id": 3, "title": "EADDRINUSE port 8765 already in use - GitHub Issues", "url": "https://github.com/org/repo/issues/42", "domain": "github.com"},
        {"tab_id": 4, "title": "Node net server listen EADDRINUSE docs", "url": "https://example.org/docs/net-eaddrinuse", "domain": "example.org"},
    ]
    res_b = [synapse.observe_tab_event(t) for t in tabs_b][-1]
    assert res_b["triggered"] is True
    assert res_b["queued"] is True
    assert "EADDRINUSE" in res_b["query"]
    assert len(engine._brief_queue) == 2


@pytest.mark.asyncio
async def test_live_browser_bridge_tcp_to_research_brief_and_execution() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    queued_events: list[dict[str, Any]] = []
    synapse_events: list[dict[str, Any]] = []
    completed_events: list[dict[str, Any]] = []
    bus.subscribe("research.brief.queued", lambda ev: queued_events.append(dict(ev.payload)))
    bus.subscribe("synapse.browser_research.brief_queued", lambda ev: synapse_events.append(dict(ev.payload)))
    bus.subscribe("research.brief.completed", lambda ev: completed_events.append(dict(ev.payload)))

    engine = DeepResearchEngine()
    synapse = BrowserBridgeResearchSynapse(
        research_engine=engine,
        window_s=90.0,
        switch_threshold=4,
        min_distinct_tabs=2,
        cooldown_s=300.0,
    )
    bridge = BrowserBridgeSense(research_synapse=synapse)
    ctx = PluginContext(
        bus=bus,
        state=state,
        config={"host": "127.0.0.1", "port": 0},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.browser_research_e2e"),
    )
    await bridge.start(ctx)
    try:
        sock_port = bridge.bound_port
        _reader, writer = await asyncio.open_connection("127.0.0.1", sock_port)
        try:
            sequence = [
                {"type": "active_tab", "tab_id": 11, "title": "TypeError: Cannot read properties of undefined - Stack Overflow", "url": "https://stackoverflow.com/questions/99/typeerror-undefined", "domain": "stackoverflow.com"},
                {"type": "active_tab", "tab_id": 12, "title": "Optional chaining - MDN Web Docs", "url": "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Operators/Optional_chaining", "domain": "developer.mozilla.org"},
                {"type": "active_tab", "tab_id": 11, "title": "TypeError: Cannot read properties of undefined - Stack Overflow", "url": "https://stackoverflow.com/questions/99/typeerror-undefined", "domain": "stackoverflow.com"},
                {"type": "active_tab", "tab_id": 12, "title": "Optional chaining - MDN Web Docs", "url": "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Operators/Optional_chaining", "domain": "developer.mozilla.org"},
            ]
            for msg in sequence:
                writer.write((json.dumps(msg) + "\n").encode("utf-8"))
                await writer.drain()
            await asyncio.sleep(0.08)
            await bus.drain()

            assert len(queued_events) == 1
            assert len(synapse_events) == 1
            assert queued_events[0]["priority"] == "key2_background"
            assert "TypeError" in queued_events[0]["query"]
            assert state.get_fact("research.last_proactive_brief") is not None
            assert synapse.stats()["briefs_queued"] == 1

            async def _mock_search(query: str, max_results: int) -> list[dict[str, Any]]:
                return [
                    {
                        "url": "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Errors/Cant_access_property",
                        "title": "TypeError: can't access property",
                        "snippet": f"Troubleshooting guide for {query}. Guard null values with optional chaining.",
                    },
                    {
                        "url": "https://stackoverflow.com/questions/99/typeerror-undefined",
                        "title": "Fixing undefined property access",
                        "snippet": "Verify object initialization before dereferencing nested fields.",
                    },
                ][:max_results]

            async def _mock_fetch(url: str, max_chars: int) -> dict[str, Any]:
                return {
                    "ok": True,
                    "url": url,
                    "text": "Ensure objects are defined before reading nested properties. Use optional chaining (?.) or explicit guards."[:max_chars],
                }

            processed = await engine.process_next_brief(
                search_fn=_mock_search,
                fetch_fn=_mock_fetch,
                bus=bus,
            )
            await bus.drain()
            assert processed is not None
            assert processed["ok"] is True
            assert processed["brief"]["status"] == "completed"
            assert processed["research"]["source_count"] == 2
            assert len(completed_events) == 1
            assert completed_events[0]["status"] == "completed"
            assert list(engine._brief_queue) == []
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await bridge.stop()
        await bus.shutdown()


def test_synapse_isolates_tab_thrashing_per_window_id_with_default_threshold() -> None:
    clock = _FakeClock()
    engine = DeepResearchEngine()
    synapse = BrowserBridgeResearchSynapse(research_engine=engine, clock=clock)

    w1_a = {"tab_id": 1, "window_id": 1, "title": "KeyError missing key - Stack Overflow", "url": "https://stackoverflow.com/questions/10/keyerror", "domain": "stackoverflow.com"}
    w1_b = {"tab_id": 2, "window_id": 1, "title": "dict.get - Python docs", "url": "https://docs.python.org/3/library/stdtypes.html#dict.get", "domain": "docs.python.org"}
    w2_a = {"tab_id": 3, "window_id": 2, "title": "ValueError invalid literal - Stack Overflow", "url": "https://stackoverflow.com/questions/20/valueerror", "domain": "stackoverflow.com"}
    w2_b = {"tab_id": 4, "window_id": 2, "title": "int() - Python docs", "url": "https://docs.python.org/3/library/functions.html#int", "domain": "docs.python.org"}

    assert synapse.observe_tab_event(w1_a)["triggered"] is False
    assert synapse.observe_tab_event(w1_b)["triggered"] is False
    assert synapse.observe_tab_event(w2_a)["triggered"] is False
    assert synapse.observe_tab_event(w2_b)["triggered"] is False
    assert len(engine._brief_queue) == 0

    hit = synapse.observe_tab_event(w1_a)
    assert hit["triggered"] is True
    assert hit["queued"] is True
    assert "KeyError" in hit["query"]
    assert hit["brief"]["context"]["window_id"] == 1
    assert len(engine._brief_queue) == 1


@pytest.mark.asyncio
async def test_default_browser_bridge_live_active_tab_reaches_enqueue_research_brief() -> None:
    global_engine = get_research_engine()
    saved_queue = list(global_engine._brief_queue)
    saved_history = dict(global_engine._brief_history)
    saved_fp = dict(global_engine._brief_by_fingerprint)
    global_engine._brief_queue.clear()
    global_engine._brief_history.clear()
    global_engine._brief_by_fingerprint.clear()

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    queued_events: list[dict[str, Any]] = []
    bus.subscribe("research.brief.queued", lambda ev: queued_events.append(dict(ev.payload)))

    bridge = BrowserBridgeSense()
    ctx = PluginContext(
        bus=bus,
        state=state,
        config={"host": "127.0.0.1", "port": 0},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.browser_research_default_path"),
    )
    await bridge.start(ctx)
    try:
        _reader, writer = await asyncio.open_connection("127.0.0.1", bridge.bound_port)
        try:
            msgs = [
                {"type": "active_tab", "window_id": 7, "tab_id": 101, "title": "ConnectionError refused - Stack Overflow", "url": "https://stackoverflow.com/questions/77/connectionerror", "domain": "stackoverflow.com"},
                {"type": "active_tab", "window_id": 7, "tab_id": 102, "title": "asyncio streams - Python docs", "url": "https://docs.python.org/3/library/asyncio-stream.html", "domain": "docs.python.org"},
                {"type": "active_tab", "window_id": 7, "tab_id": 101, "title": "ConnectionError refused - Stack Overflow", "url": "https://stackoverflow.com/questions/77/connectionerror", "domain": "stackoverflow.com"},
            ]
            for msg in msgs:
                writer.write((json.dumps(msg) + "\n").encode("utf-8"))
                await writer.drain()
            await asyncio.sleep(0.08)
            await bus.drain()

            assert len(queued_events) == 1
            assert queued_events[0]["source"] == "browser_bridge_research_synapse"
            assert queued_events[0]["priority"] == "key2_background"
            assert queued_events[0]["context"]["window_id"] == 7
            assert "ConnectionError" in queued_events[0]["query"]
            assert len(global_engine._brief_queue) == 1
            assert state.get_fact("research.last_proactive_brief") is not None
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await bridge.stop()
        await bus.shutdown()
        global_engine._brief_queue.clear()
        global_engine._brief_queue.extend(saved_queue)
        global_engine._brief_history.clear()
        global_engine._brief_history.update(saved_history)
        global_engine._brief_by_fingerprint.clear()
        global_engine._brief_by_fingerprint.update(saved_fp)
