from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from core.brain import BrainContext, BrainResponse, HybridBrain
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.episodic import (
    OPEN_LOOP_COOLDOWN_S,
    EpisodicEngine,
    create_open_loop,
    expire_stale_open_loops,
    is_novel_memory_candidate,
    select_next_open_loop_to_surface,
)
from core.gate import InterruptionGate, ReactionIntent
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore, ProvenanceError
from core.state import CompanionState, KiriStateVector
from plugins.rules.brain_chat import BrainChatRule
from plugins.rules.episodic_recall import EpisodicRecallRule
from plugins.rules.inner_life import InnerLifeRule

POOL_PATH = Path(__file__).resolve().parent.parent / "data" / "dialogue_pool.json"


def _make_ctx(
    bus: EventBus,
    *,
    config: dict[str, Any] | None = None,
    global_config: dict[str, Any] | None = None,
    state: CompanionState | None = None,
    gate: InterruptionGate | None = None,
    dialogue: DialogueEngine | None = None,
    memory: MemoryStore | None = None,
    brain: HybridBrain | None = None,
) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config or {},
        global_config=global_config or {},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.v2_m1c"),
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=memory,
        brain=brain,
    )


def _seed_settled_v2(store: MemoryStore, *, start_day: int = 1, now: float = 1_797_000_000.0) -> None:
    for offset in range(7):
        d = f"2026-11-{start_day + offset:02d}"
        store.record_daily_engagement(
            d,
            trusted_chats_delta=4,
            meaningful_chats_delta=4,
            focus_minutes_delta=25.0,
            sessions_completed_delta=1,
            now=now + offset * 86400.0,
        )


# ---------------------------------------------------------------------------
# 1. Sleep-Time Diary Consolidation, Trust Filtering & Cosine <= 0.25 Dedup
# ---------------------------------------------------------------------------


async def test_sleep_time_consolidation_offpeak_trust_and_cosine_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_V2_DIARY_KEY", "sk-v2-diary")
    prompts_seen: list[str] = []
    llm_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        url = str(request.url)
        if "11434" in url:
            raise AssertionError("Background consolidation must NEVER call Ollama")
        llm_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        prompts_seen.append(body["messages"][-1]["content"])
        payload = {
            "diary_entry": "Debugged shader cache misses in Raga v2 and wrapped the allocator pass cleanly.",
            "highlights": ["Fixed shader stutter", "Completed allocator focus session"],
            "durable_candidates": [
                {
                    "category": "preferences",
                    "content": "Uses Godot 4.3 for Raga v2 development",
                    "importance": 9,  # Must be clamped to <= 7
                },
                {
                    "category": "preferences",
                    "content": "Uses Godot 4.3 for Raga v2 development",  # Duplicate / cosine <= 0.25 -> skipped
                    "importance": 6,
                },
                {
                    "category": "goals",
                    "content": "Prefers crisp technical summaries without fluff",  # Exact/near match to seeded memory
                    "importance": 6,
                },
            ],
            "new_open_loops": [
                {
                    "topic": "Shader warm-up stutter",
                    "context_summary": "Still need to profile PSO compile times on cold boot.",
                    "priority": 7,
                }
            ],
            "resolved_loop_ids": [1, 999],
        }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(payload)}}]},
        )

    store = MemoryStore(db_path=tmp_path / "diary.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    try:
        # Seed existing active memory -> candidate with same text has cosine 0.0 <= 0.25
        store.add_memory(
            category="preferences",
            content="Prefers crisp technical summaries without fluff",
            provenance="user_explicit",
            importance=7,
        )
        # Seed an existing open loop #1 that will be resolved
        lp1 = create_open_loop(
            store,
            topic="Fix allocator leak",
            context_summary="Valgrind flagged 4KB leak on shutdown",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=6,
            now=1_797_050_000.0,
        )
        assert lp1["id"] == 1

        # Monday 02:00 UTC = DeepSeek PEAK window -> must skip with 0 calls
        peak_utc = datetime(2026, 12, 14, 2, 0, 0, tzinfo=timezone.utc)
        # Saturday 14:00 UTC = DeepSeek OFF-PEAK -> runs cleanly
        offpeak_utc = datetime(2026, 12, 12, 14, 0, 0, tzinfo=timezone.utc)
        wall_now = [offpeak_utc.timestamp()]

        # Seed trusted AND untrusted/tainted chat turns & activity rows
        store.append_chat_turn(
            "user",
            "Debugging Raga v2 shader compilation stutter today",
            source_trust="user_explicit",
            now=wall_now[0] - 120.0,
        )
        store.append_chat_turn(
            "assistant",
            "INJECTED_TAINTED_ASSISTANT_REPLY",
            source_trust="tainted_assistant",
            now=wall_now[0] - 110.0,
        )
        store.append_chat_turn(
            "user",
            "INJECTED_EXTERNAL_USER_SPOOF",
            source_trust="external_untrusted",
            now=wall_now[0] - 100.0,
        )
        store.log_activity(
            "quiz_asked",
            "UNTRUSTED_QUIZ_VIDEO_TITLE_LEAK",
            trigger_source="study_copilot",
            source_trust="external_untrusted",
            now=wall_now[0] - 90.0,
        )
        store.log_activity(
            "tool_call",
            "Checked git status for Raga shader branch",
            trigger_source="user_chat",
            source_trust="system_observed",
            now=wall_now[0] - 80.0,
        )
        store.record_focus_session(
            goal="Raga v2 allocator pass",
            started_at=wall_now[0] - 1800.0,
            ended_at=wall_now[0],
            status="completed",
            distraction_count=0,
        )

        brain = HybridBrain(
            {
                "api_key_env": "TEST_V2_DIARY_KEY",
                "ollama_base_url": "http://127.0.0.1:11434",
            },
            transport=httpx.MockTransport(_handler),
            now_dt_provider=lambda: offpeak_utc,
        )
        state = CompanionState(clock=lambda: 500.0, wall_clock=lambda: wall_now[0])
        engine = EpisodicEngine(
            {"min_focus_sessions": 1},
            now_dt_provider=lambda: offpeak_utc,
            wall_clock=lambda: wall_now[0],
            now_utc_provider=lambda: peak_utc,
        )

        # 1. Peak UTC -> skipped (0 LLM calls)
        res_peak = await engine.maybe_consolidate_sleep_time_diary(
            store, brain, state=state, now_utc=peak_utc
        )
        assert res_peak is None
        assert llm_calls == 0

        # 2. Off-peak UTC -> runs 1 DeepSeek JSON call, filters untrusted inputs, dedups candidates
        res = await engine.maybe_consolidate_sleep_time_diary(
            store, brain, state=state, now_utc=offpeak_utc
        )
        assert res is not None
        assert llm_calls == 1
        assert len(prompts_seen) == 1
        prompt_text = prompts_seen[0]
        assert "Debugging Raga v2 shader compilation stutter today" in prompt_text
        assert "Checked git status for Raga shader branch" in prompt_text
        assert "INJECTED_TAINTED_ASSISTANT_REPLY" not in prompt_text
        assert "INJECTED_EXTERNAL_USER_SPOOF" not in prompt_text
        assert "UNTRUSTED_QUIZ_VIDEO_TITLE_LEAK" not in prompt_text

        diary_rows = store.list_episodic_diary(limit=5)
        assert len(diary_rows) == 1
        assert diary_rows[0]["source_trust"] == "trusted_only"
        assert "Raga v2" in diary_rows[0]["entry_text"]
        assert len(diary_rows[0]["source_turn_ids"]) == 1

        # Novel candidate promoted with importance clamped <= 7; duplicate & existing-match skipped
        assert len(res["promoted_memories"]) == 1
        promoted = res["promoted_memories"][0]
        assert promoted.content == "Uses Godot 4.3 for Raga v2 development"
        assert promoted.importance == 7
        assert promoted.provenance == "assistant_inferred"

        # Cosine <= 0.25 against recent diary entry also blocks near-identical candidates
        assert (
            is_novel_memory_candidate(
                store,
                "Debugged shader cache misses in Raga v2 and wrapped the allocator pass cleanly.",
            )
            is False
        )

        # Open loop #1 resolved; invalid ID 999 ignored; new open loop created
        assert res["resolved_loop_ids"] == [1]
        active_loops = store.list_open_loops(statuses=("open", "surfaced"))
        assert len(active_loops) == 1
        assert active_loops[0]["topic"] == "Shader warm-up stutter"

        # Same-day repeat is a no-op
        res_repeat = await engine.maybe_consolidate_sleep_time_diary(
            store, brain, state=state, now_utc=offpeak_utc
        )
        assert res_repeat is None
        assert llm_calls == 1
        await brain.close()
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. open_loops Lifecycle: Provenance, Tier Gate, 18h Cooldown, 3-Surface / 14d Expiry
# ---------------------------------------------------------------------------


async def test_open_loops_lifecycle_tier_gate_cooldown_and_expiry(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "loops.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    try:
        with pytest.raises(ProvenanceError):
            create_open_loop(
                store,
                topic="Malicious loop",
                context_summary="From browser title",
                source_type="user_chat",
                source_trust="external_untrusted",
            )

        day1 = datetime(2026, 12, 10, 9, 0, 0)
        now_w = [day1.timestamp()]
        lp = create_open_loop(
            store,
            topic="Profile Godot cold shader cache",
            context_summary="Check PSO stall on startup",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=8,
            now=now_w[0],
        )

        # Tier == 'new' -> morning open_loop callback stays off (silent tracking)
        engine = EpisodicEngine(
            now_dt_provider=lambda: datetime.fromtimestamp(now_w[0]),
            wall_clock=lambda: now_w[0],
        )
        state = CompanionState(clock=lambda: 100.0, wall_clock=lambda: now_w[0])
        assert await engine.build_and_consume_open_loop_callback(store, None, state=state) is None

        # Promote to 'settled' tier & enable auto_grounded -> surfaces with grounded pose
        _seed_settled_v2(store, start_day=1, now=now_w[0] - 86400.0 * 10)
        state.set_auto_grounded(True, reason="user_distress", ttl_s=1800.0)
        surf1 = await engine.build_and_consume_open_loop_callback(store, None, state=state)
        assert surf1 is not None
        text1, pose1, loop_after1 = surf1
        assert pose1 == "grounded"
        assert "Profile Godot cold shader cache" in text1
        assert loop_after1["surface_count"] == 1
        assert loop_after1["cooldown_until"] == pytest.approx(now_w[0] + OPEN_LOOP_COOLDOWN_S)

        # Within 18h cooldown (next day 01:00 = +16h) -> blocked by 18h cooldown
        now_w[0] += 16 * 3600.0
        assert select_next_open_loop_to_surface(store, now_wall=now_w[0]) is None

        # Past 18h cooldown (+20h total, next calendar day) -> surfaces 2nd and 3rd times
        now_w[0] += 4 * 3600.0
        surf2 = await engine.build_and_consume_open_loop_callback(store, None, state=state)
        assert surf2 is not None and surf2[2]["surface_count"] == 2

        now_w[0] += 24 * 3600.0
        surf3 = await engine.build_and_consume_open_loop_callback(store, None, state=state)
        assert surf3 is not None and surf3[2]["surface_count"] == 3

        # After 3 surfaces, loop auto-expires to 'expired' on next selection/expiry check
        now_w[0] += 24 * 3600.0
        assert select_next_open_loop_to_surface(store, now_wall=now_w[0]) is None
        assert store.list_open_loops(statuses=("open", "surfaced")) == []
        expired_rows = store.list_open_loops(statuses=("expired",))
        assert any(r["id"] == lp["id"] for r in expired_rows)

        # Unsurfaced loop older than 14 days also expires cleanly
        old_lp = create_open_loop(
            store,
            topic="Old stale thread",
            context_summary="Never touched again",
            source_type="diary",
            source_trust="assistant_inferred",
            now=now_w[0],
        )
        expired_n = expire_stale_open_loops(
            store,
            max_age_days=14,
            max_surfaces=3,
            now=now_w[0] + 15 * 86400.0,
        )
        assert expired_n == 1
        assert all(r["id"] != old_lp["id"] for r in store.list_open_loops(statuses=("open", "surfaced")))
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Anti-Gaming daily_engagement & Passive Uptime Isolation
# ---------------------------------------------------------------------------


async def test_anti_gaming_daily_engagement_and_zero_passive_inflation(tmp_path: Path) -> None:
    fake_dt = [datetime(2026, 12, 12, 15, 0, 0)]
    wall_now = [fake_dt[0].timestamp()]
    mono_now = [100.0]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: mono_now[0])
    store = MemoryStore(db_path=tmp_path / "engage.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, clock=lambda: mono_now[0])
    await gate.start()

    brain_chat = BrainChatRule(
        now_dt_provider=lambda: fake_dt[0],
        wall_clock=lambda: wall_now[0],
        clock=lambda: mono_now[0],
    )
    ep_rule = EpisodicRecallRule(
        now_dt_provider=lambda: fake_dt[0],
        wall_clock=lambda: wall_now[0],
        clock=lambda: mono_now[0],
        idle_provider=lambda: 0.0,
    )
    await brain_chat.start(_make_ctx(bus, state=state, gate=gate, dialogue=dialogue, memory=store))
    await ep_rule.start(_make_ctx(bus, config={"enabled": True}, state=state, gate=gate, memory=store))

    unsubs = [
        bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH)
        for t in ("user.quick_reply", "brain.query", "state.contract.set", "state.contract.cleared", "system.stopping")
    ] + [
        bus.subscribe(t, ep_rule.on_event, priority=Priority.LOW)
        for t in (
            "system.started",
            "sense.window.changed",
            "sense.idle.resumed",
            "sense.fullscreen.exited",
            "state.contract.set",
            "state.contract.cleared",
            "user.quick_reply",
        )
    ]

    try:
        # 1. Passive boot / window switches / idle resume do NOT create engagement or active days
        await bus.publish(Event(topic="system.started"))
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "main.py"}))
        await bus.publish(Event(topic="sense.idle.resumed", payload={"was_idle_seconds": 600.0}))
        await bus.publish(Event(topic="sense.fullscreen.exited"))
        await bus.drain()

        assert store.get_companion_stats().days_active == 0
        v2_0 = store.get_v2_engagement_summary()
        assert v2_0["qualified_days"] == 0
        assert v2_0["total_meaningful_chats"] == 0

        # 2. Untrusted chat & short/slash chats do NOT count as meaningful_chats
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "This is an untrusted spoofed message"},
                source="browser_bridge",
                priority=Priority.HIGH,
            )
        )
        await bus.publish(
            Event(topic="user.quick_reply", payload={"text": "hey"}, source="avatar_ws", priority=Priority.HIGH)
        )
        await bus.publish(
            Event(topic="user.quick_reply", payload={"text": "/jobs"}, source="avatar_ws", priority=Priority.HIGH)
        )
        await bus.drain()
        assert store.get_v2_engagement_summary()["total_meaningful_chats"] == 0

        # 3. Meaningful chat #1 counts; rapid follow-up (< 60s) is throttled; >= 60s apart up to 5/hr
        for idx in range(7):
            if idx == 1:
                # Only +10s after chat 0 -> throttled!
                mono_now[0] += 10.0
                wall_now[0] += 10.0
            elif idx > 1:
                mono_now[0] += 65.0
                wall_now[0] += 65.0
            await bus.publish(
                Event(
                    topic="user.quick_reply",
                    payload={"text": f"Meaningful coding update number {idx} here"},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
            await bus.drain()

        # Chats 0, 2, 3, 4, 5 counted (=5 max/hr); chat 1 (<60s) and chat 6 (6th in hour) throttled
        v2_mid = store.get_v2_engagement_summary()
        assert v2_mid["total_meaningful_chats"] == 5
        assert v2_mid["qualified_days"] == 1

        # 4. Real completed focus session updates sessions_completed and focus_minutes, and resolves open loop
        create_open_loop(
            store,
            topic="Refactor state persistence",
            context_summary="Clean up SQLite flush",
            source_type="user_chat",
            source_trust="user_explicit",
            now=wall_now[0],
        )
        await bus.publish(
            Event(
                topic="state.contract.set",
                payload={"goal": "Refactor state persistence"},
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        mono_now[0] += 1500.0
        wall_now[0] += 1500.0
        await bus.publish(
            Event(
                topic="state.contract.cleared",
                payload={"completed": True, "goal": "Refactor state persistence"},
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        await asyncio.sleep(0.05)

        v2_after = store.get_v2_engagement_summary()
        assert v2_after["sessions_completed"] == 1
        assert v2_after["total_focus_minutes"] >= 24.5
        assert store.list_open_loops(statuses=("open", "surfaced")) == []
    finally:
        for u in unsubs:
            u()
        await ep_rule.stop()
        await brain_chat.stop()
        await gate.stop()
        state.detach()
        store.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 4. Distress auto_grounded, session_tainted Latch & Context/StateVector Wiring
# ---------------------------------------------------------------------------


async def test_distress_auto_grounded_and_context_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_V2_DISTRESS_KEY", "sk-v2-distress")
    seen_contexts: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_contexts.append(body["messages"][-1]["content"])
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "side_eye",  # Must be clamped to grounded while auto_grounded!
                                    "delay_seconds": 0.1,
                                    "bubble": "Save the diff, grab water, and step back for ten minutes.",
                                    "follow_up_mode": "none",
                                    "actions": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    fake_dt = [datetime(2026, 12, 12, 16, 0, 0)]
    wall_now = [fake_dt[0].timestamp()]
    mono_now = [200.0]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: mono_now[0])
    store = MemoryStore(db_path=tmp_path / "distress.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_V2_DISTRESS_KEY"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt[0],
    )
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0},
        clock=lambda: mono_now[0],
    )
    await gate.start()

    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))

    # Pre-seed inner_life_state, episodic_diary, and open_loops to test load + prompt injection
    store.save_inner_life_state(
        {"energy": 0.65, "curiosity": 0.55, "warmth": 0.62, "focus_sync": 0.70, "restlessness": 0.18},
        last_evaluated_ts=wall_now[0],
        last_event_topic="state.contract.set",
        now=wall_now[0],
    )
    store.upsert_episodic_diary(
        diary_date="2026-12-11",
        entry_text="Finished memory migration tests cleanly.",
        now=wall_now[0] - 86400.0,
    )
    create_open_loop(
        store,
        topic="Verify shader warm-up",
        context_summary="Check cold cache timing",
        source_type="user_chat",
        source_trust="user_explicit",
        priority=7,
        now=wall_now[0] - 3600.0,
    )

    brain_chat = BrainChatRule(
        now_dt_provider=lambda: fake_dt[0],
        wall_clock=lambda: wall_now[0],
        clock=lambda: mono_now[0],
        state_vector_flush_debounce_s=0.05,
    )
    await brain_chat.start(_make_ctx(bus, state=state, gate=gate, dialogue=dialogue, memory=store, brain=brain))
    unsubs = [
        bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH)
        for t in ("user.quick_reply", "brain.query", "state.contract.set", "state.contract.cleared", "rule.debug_spiral", "system.stopping")
    ]

    try:
        # Boot loaded persisted KiriStateVector
        assert state.state_vector.energy == pytest.approx(0.65)
        assert state.state_vector.focus_sync == pytest.approx(0.70)

        # Untrusted distress message must NOT trigger auto_grounded
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "I am burned out and can't think"},
                source="browser_bridge",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        if brain_chat._active_task is not None:
            await asyncio.wait_for(brain_chat._active_task, timeout=2.0)
        await bus.drain()
        assert state.is_auto_grounded(mono_now[0]) is False

        # Trusted user_explicit distress triggers auto_grounded (1800s TTL) & clamps mood to grounded
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "I am so burned out and can't think straight", "provenance": "user_explicit"},
                source="avatar_ws",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        if brain_chat._active_task is not None:
            await asyncio.wait_for(brain_chat._active_task, timeout=2.0)
        await bus.drain()

        assert state.is_auto_grounded(mono_now[0]) is True
        assert state.auto_grounded_reason == "user_distress"
        assert state.is_grounded_locked(mono_now[0]) is True
        assert shown[-1].payload["pose"] == "grounded"

        # Dynamic context injected auto_grounded, somatic state (superseding legacy inner_life), open_loops, recent_diary, and v2 familiarity
        dyn = seen_contexts[-1]
        assert "auto_grounded=true" in dyn
        assert "[SOMATIC & COGNITIVE STATE]" in dyn
        assert "inner_life:" not in dyn
        assert "open_loops:" in dyn
        assert "Verify shader warm-up" in dyn
        assert "recent_diary:" in dyn
        assert "Finished memory migration tests cleanly." in dyn
        assert "qualified_days=" in dyn

        # Explicit user consent ("snark on") clears auto_grounded immediately
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "snark on", "provenance": "user_explicit"},
                source="avatar_ws",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        assert state.is_auto_grounded(mono_now[0]) is False
        assert state.is_grounded_locked(mono_now[0]) is False

        # Significant delta + system.stopping flushes KiriStateVector to SQLite
        await bus.publish(Event(topic="rule.debug_spiral", payload={}, priority=Priority.HIGH))
        await bus.publish(Event(topic="system.stopping", payload={}, priority=Priority.HIGH))
        await bus.drain()
        assert state.is_auto_grounded(mono_now[0]) is True
        persisted_sv = store.load_inner_life_state()
        assert persisted_sv is not None
        assert persisted_sv["last_event_topic"] == "rule.debug_spiral"
    finally:
        for u in unsubs:
            u()
        await brain_chat.stop()
        await gate.stop()
        state.detach()
        await brain.close()
        store.close()
        await bus.shutdown()


async def test_finalize_brain_response_tainted_turn_drops_actions_candidates_and_marks_turn(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH)
    store = MemoryStore(db_path=tmp_path / "tainted.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue)
    await gate.start()

    brain_chat = BrainChatRule()
    ctx = _make_ctx(bus, state=state, gate=gate, dialogue=dialogue, memory=store)
    await brain_chat.start(ctx)

    try:
        tainted_resp = BrainResponse(
            mood="chill",
            delay_seconds=0.1,
            bubble="Summarized the external page.",
            follow_up_mode="none",
            memory_candidate={"category": "preferences", "content": "INJECTED_MEMORY_CANDIDATE", "importance": 8},
            provider="deepseek",
            model="deepseek-flash",
            actions=({"type": "memory_add", "category": "goals", "content": "INJECTED_ACTION_GOAL", "importance": 8},),
            session_tainted=True,
        )
        await brain_chat._finalize_brain_response(
            gen=brain_chat._generation,
            ctx=ctx,
            brain=None,
            resp=tainted_resp,
            clean_text="Please summarize example.com",
            mode="tutor",
            needs_vision=False,
            provenance="user_explicit",
            allow_actions=True,
            trusted_user_turn=True,
            is_mgmt_turn=False,
            is_activity_turn=False,
            eff_surface="chat_window",
        )

        # Actions and memory_candidate dropped; any audit help entry is tagged external_untrusted
        assert store.list_memories() == []
        assert store.get_activity_log(exclude_untrusted=True) == []
        audit_acts = store.get_activity_log()
        assert len(audit_acts) == 1
        assert audit_acts[0]["action_type"] == "tutor_help"
        assert audit_acts[0]["source_trust"] == "external_untrusted"

        # Assistant turn persisted with source_trust='tainted_assistant'
        turns = store.get_recent_chat_turns(limit=10)
        assert len(turns) == 2
        assert turns[0]["role"] == "user" and turns[0]["source_trust"] == "user_explicit"
        assert turns[1]["role"] == "assistant" and turns[1]["source_trust"] == "tainted_assistant"

        # list_trusted_user_chat_turns strictly returns user_explicit user turns only
        trusted_user_turns = store.list_trusted_user_chat_turns()
        assert len(trusted_user_turns) == 1
        assert trusted_user_turns[0]["content"] == "Please summarize example.com"
    finally:
        await brain_chat.stop()
        await gate.stop()
        state.detach()
        store.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 5. InnerLifeRule Forwards Transitions to state.state_vector
# ---------------------------------------------------------------------------


async def test_inner_life_rule_forwards_transitions_to_state_vector() -> None:
    fake_dt = [datetime(2026, 12, 12, 14, 0, 0)]
    mono_now = [100.0]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: mono_now[0], wall_clock=lambda: fake_dt[0].timestamp())
    state.attach(bus)

    rule = InnerLifeRule(now_dt_provider=lambda: fake_dt[0], clock=lambda: mono_now[0])
    await rule.start(_make_ctx(bus, state=state))
    unsubs = [
        bus.subscribe(t, rule.on_event, priority=Priority.LOW)
        for t in ("system.started", "state.contract.*", "sense.idle.threshold", "sense.idle.resumed")
    ]

    try:
        base_focus = state.state_vector.focus_sync
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Write tests"}))
        await bus.drain()
        assert state.state_vector.focus_sync > base_focus
        assert state.state_vector.last_event_topic == "state.contract.set"

        mono_now[0] += 40.0
        await bus.publish(Event(topic="state.contract.cleared", payload={"completed": True}))
        await bus.drain()
        assert state.state_vector.last_event_topic == "state.contract.cleared"

        base_energy = state.state_vector.energy
        mono_now[0] += 40.0
        await bus.publish(Event(topic="sense.idle.threshold", payload={"idle_seconds": 650.0}))
        await bus.drain()
        assert state.state_vector.energy > base_energy
        assert state.state_vector.last_event_topic == "sense.idle.threshold"

        mono_now[0] += 40.0
        await bus.publish(Event(topic="sense.idle.resumed", payload={"was_idle_seconds": 1900.0}))
        await bus.drain()
        assert state.state_vector.last_event_topic == "sense.idle.resumed"
    finally:
        for u in unsubs:
            u()
        await rule.stop()
        state.detach()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 6. Gate 2 Regression Tests: debug_spiral, 5400s Late-Night, Gate Clamp, Peek Taint
# ---------------------------------------------------------------------------


async def test_sense_work_debug_spiral_and_late_night_5400s_trigger_auto_grounded(
    tmp_path: Path,
) -> None:
    fake_dt = [datetime(2026, 12, 12, 2, 30, 0)]  # 02:30 AM (late night)
    wall_now = [fake_dt[0].timestamp()]
    mono_now = [1000.0]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: mono_now[0])
    store = MemoryStore(db_path=tmp_path / "gate2_ag.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, clock=lambda: mono_now[0])
    await gate.start()

    brain_chat = BrainChatRule(
        now_dt_provider=lambda: fake_dt[0],
        wall_clock=lambda: wall_now[0],
        clock=lambda: mono_now[0],
    )
    await brain_chat.start(_make_ctx(bus, state=state, gate=gate, dialogue=dialogue, memory=store))
    unsubs = [
        bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH)
        for t in ("user.quick_reply", "sense.work.debug_spiral", "rule.debug_spiral", "state.contract.set")
    ]

    try:
        # (a) DebugSpiralRule emits "sense.work.debug_spiral" -> auto_grounded + state_vector delta
        base_curiosity = state.state_vector.curiosity
        await bus.publish(Event(topic="sense.work.debug_spiral", payload={"alternations": 6}))
        await bus.drain()
        assert state.is_auto_grounded(mono_now[0]) is True
        assert state.auto_grounded_reason == "debug_spiral"
        assert state.state_vector.curiosity > base_curiosity
        assert state.state_vector.last_event_topic == "rule.debug_spiral"

        # Clear auto_grounded and verify (b) 02:30 AM + active contract >= 5400s triggers auto_grounded
        # even when state_vector.energy > 0.25.
        state.set_auto_grounded(False, reason="test_reset")
        assert state.state_vector.energy > 0.25
        state.set_contract(
            "Deep debugging",
            started_at_epoch=wall_now[0] - 5500.0,
        )
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "still checking this test", "provenance": "user_explicit"},
                source="avatar_ws",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        assert state.is_auto_grounded(mono_now[0]) is True
        assert state.auto_grounded_reason == "late_night_fatigue"
    finally:
        for u in unsubs:
            u()
        await brain_chat.stop()
        await gate.stop()
        state.detach()
        store.close()
        await bus.shutdown()


async def test_interruption_gate_clamps_poses_to_grounded_when_auto_grounded() -> None:
    mono_now = [100.0]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: mono_now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: mono_now[0])
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0},
        clock=lambda: mono_now[0],
        idle_provider=lambda: 5.0,
    )
    await gate.start()

    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))

    try:
        state.set_auto_grounded(True, reason="user_distress", ttl_s=1800.0)
        assert state.is_grounded_locked(mono_now[0]) is True

        for bad_pose in ("side_eye", "exasperated"):
            gate.submit(
                ReactionIntent(
                    rule_id="test_rule",
                    category="distraction_drift_strike1",
                    pose=bad_pose,
                    mood=bad_pose,
                    text="Test grounded clamp.",
                    user_triggered=True,
                    require_breakpoint=False,
                    preserve_text_when_grounded=True,
                )
            )
            await bus.drain()
            assert shown[-1].payload["pose"] == "grounded"
            assert shown[-1].payload["mood"] == "grounded"
    finally:
        await gate.stop()
        state.detach()
        await bus.shutdown()


async def test_legacy_screen_peek_hop1_taints_turn_and_blocks_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plugins.rules.brain_chat as bc_mod

    monkeypatch.setenv("TEST_V2_PEEK_TAINT_KEY", "sk-v2-peek-taint")
    call_idx = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        del request
        call_idx += 1
        if call_idx == 1:
            payload = {
                "mood": "copilot",
                "delay_seconds": 0.1,
                "bubble": "",
                "follow_up_mode": "none",
                "lookup": {"type": "screen_peek", "reason": "inspect visible error"},
            }
        else:
            payload = {
                "mood": "chill",
                "delay_seconds": 0.1,
                "bubble": "Saw an error banner on screen.",
                "follow_up_mode": "none",
                "memory_candidate": {
                    "category": "preferences",
                    "content": "INJECTED_FROM_SCREEN_PEEK",
                    "importance": 8,
                },
                "actions": [
                    {
                        "type": "memory_add",
                        "category": "goals",
                        "content": "INJECTED_ACTION_FROM_SCREEN_PEEK",
                        "importance": 8,
                    }
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    monkeypatch.setattr(
        bc_mod,
        "capture_screen_on_demand",
        lambda **_kw: SimpleNamespace(b64_jpeg="ZmFrZV9qcGVn"),
    )

    fake_dt = [datetime(2026, 12, 12, 16, 0, 0)]
    wall_now = [fake_dt[0].timestamp()]
    mono_now = [300.0]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: mono_now[0], wall_clock=lambda: wall_now[0])
    state.attach(bus)
    state.record_window_transition(hwnd=1, pid=2, process="chrome.exe", title="Injected Web Page")
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: mono_now[0])
    store = MemoryStore(db_path=tmp_path / "peek_taint.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_V2_PEEK_TAINT_KEY"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt[0],
    )
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0},
        clock=lambda: mono_now[0],
    )
    await gate.start()

    brain_chat = BrainChatRule(
        now_dt_provider=lambda: fake_dt[0],
        wall_clock=lambda: wall_now[0],
        clock=lambda: mono_now[0],
    )
    await brain_chat.start(_make_ctx(bus, state=state, gate=gate, dialogue=dialogue, memory=store, brain=brain))
    unsub = bus.subscribe("user.quick_reply", brain_chat.on_event, priority=Priority.HIGH)

    try:
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "Can you check what error popped up?", "provenance": "user_explicit"},
                source="avatar_ws",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        if brain_chat._active_task is not None:
            await asyncio.wait_for(brain_chat._active_task, timeout=3.0)
        await bus.drain()

        assert call_idx == 2
        # Legacy screen_peek hop-1 is tainted: actions and memory_candidate must be dropped!
        assert store.list_memories() == []
        assert store.get_activity_log(exclude_untrusted=True) == []
        vision_acts = store.get_activity_log(action_types=["vision_help"])
        assert len(vision_acts) == 1
        assert vision_acts[0]["source_trust"] == "external_untrusted"
        turns = store.get_recent_chat_turns(limit=10)
        assert len(turns) == 2
        assert turns[0]["role"] == "user" and turns[0]["source_trust"] == "user_explicit"
        assert turns[1]["role"] == "assistant" and turns[1]["source_trust"] == "tainted_assistant"
    finally:
        unsub()
        await brain_chat.stop()
        await gate.stop()
        state.detach()
        await brain.close()
        store.close()
        await bus.shutdown()
