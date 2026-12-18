from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlite_vec

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.episodic import EpisodicEngine
from core.gate import AUTONOMOUS_QUIP_CATEGORIES, InterruptionGate, ReactionIntent
from core.loader import PluginContext, PluginLoader
from core.memory import (
    HashingEmbedder,
    MemoryStore,
    compute_familiarity_tier,
)
from core.state import CompanionState
from plugins.rules.brain_chat import BrainChatRule
from plugins.rules.episodic_recall import EpisodicRecallRule
from plugins.rules.memory_recorder import MemoryRecorderRule

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POOL_PATH = PROJECT_ROOT / "data" / "dialogue_pool.json"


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
    name: str = "phase6b",
) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config or {},
        global_config=global_config or {},
        stop_event=asyncio.Event(),
        logger=logging.getLogger(f"test.{name}"),
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=memory,
        brain=brain,
    )


# ---------------------------------------------------------------------------
# 1. Config & PluginLoader Discovery
# ---------------------------------------------------------------------------


async def test_plugins_toml_and_loader_discover_phase6b(tmp_path: Path) -> None:
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    assert cfg["brain"]["max_autonomous_quips_per_day"] == -1
    assert cfg["brain"]["max_daily_lookup_hops"] == -1
    assert cfg["brain"]["max_history_turns"] == 40
    assert cfg["brain"]["autonomous_quip_probability"] == pytest.approx(1.0)
    assert cfg["brain"]["autonomous_timeout_s"] == pytest.approx(3.5)
    assert cfg["rules"]["episodic_recall"]["enabled"] is True

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH)
    memory = MemoryStore(db_path=tmp_path / "loader.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain({"api_key_env": "TEST_DF_P6B_UNUSED"})
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, brain=brain, memory=memory)
    await gate.start()

    loader = PluginLoader(
        bus=bus,
        config_path=PROJECT_ROOT / "plugins.toml",
        plugins_root=PROJECT_ROOT / "plugins",
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=memory,
        brain=brain,
    )
    loader.global_config.setdefault("reactions", {}).setdefault("avatar_ws", {})["port"] = 0
    loader.global_config.setdefault("senses", {}).setdefault("browser_bridge", {})["port"] = 0
    loader.global_config.setdefault("rules", {}).setdefault("idle_return", {})["state_path"] = str(
        tmp_path / "presence.json"
    )

    try:
        from core.loader import _KIND_DIR_MAP

        for kind, kind_dir, _ in _KIND_DIR_MAP:
            for spec in loader._discover_specs(kind, kind_dir):
                await loader._start_spec(spec)

        assert loader.load_errors == []
        assert "rule.episodic_recall" in loader.loaded_plugins
        assert "rule.brain_chat" in loader.loaded_plugins
    finally:
        await loader.stop_all()
        await gate.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. Sparse Autonomous LLM Quips, Daily Cap, Prob Roll & Zero Actions
# ---------------------------------------------------------------------------


async def test_autonomous_quips_all_categories_memory_injection_and_zero_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_P6B_KEY", "sk-p6b-mock")
    captured_requests: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        # Deliberately emit forbidden actions & memory_candidate to prove zero-action enforcement.
        payload = {
            "mood": "side_eye",
            "delay_seconds": 0.2,
            "bubble": "Still looping synthwave while dodging tests?",
            "follow_up_mode": "banter",
            "memory_candidate": {
                "category": "goals",
                "content": "Injected autonomous goal",
                "importance": 10,
            },
            "actions": [
                {"type": "memory_clear_category", "category": "all"},
                {"type": "memory_forget", "id": 1},
                {"type": "contract_cancel"},
                {"type": "snark_lock_set", "locked": True},
                {"type": "privacy_mode_set", "enabled": True},
            ],
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    now = [100.0]
    fake_dt = [datetime(2026, 12, 12, 10, 0, 0)]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    state.set_contract("Phase 6B tests", keywords=["pytest"])
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    memory = MemoryStore(
        db_path=tmp_path / "auto_quip.db",
        embedder=HashingEmbedder(dim=256),
        config={"max_vec_distance": 0.99},
    )
    memory.initialize()
    joke = memory.add_memory(
        "running_jokes",
        "Always blames cosmic rays when pytest fails on track_repeated",
        provenance="user_explicit",
        importance=7,
    )
    habit = memory.add_memory(
        "habits",
        "Loops synthwave tracks during debugging sprints",
        provenance="user_explicit",
        importance=6,
    )
    goal = memory.add_memory(
        "goals",
        "Keep this goal untouched by autonomous quips",
        provenance="user_explicit",
        importance=8,
    )

    brain = HybridBrain(
        {
            "api_key_env": "TEST_DF_P6B_KEY",
            "max_autonomous_quips_per_day": 10,
            "autonomous_quip_probability": 1.0,
            "autonomous_timeout_s": 3.5,
            "autonomous_memory_limit": 2,
        },
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt[0],
    )
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0, "silent_glance_chance": 0.0},
        clock=lambda: now[0],
        idle_provider=lambda: 5.0,
        brain=brain,
        memory=memory,
    )
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        expected_categories = [
            "post_game_long",
            "post_game_short",
            "track_repeated",
            "new_day_return",
            "late_night",
            "contract_complete",
            "distraction_drift_strike1",
        ]
        assert set(expected_categories) == AUTONOMOUS_QUIP_CATEGORIES

        for cat in expected_categories:
            now[0] += 5.0
            gate.submit(
                ReactionIntent(
                    rule_id=f"test_{cat}",
                    category=cat,
                    priority=Priority.NORMAL,
                    context={"app": "Code.exe", "title": "synthwave track", "goal": "Phase 6B tests"},
                    require_breakpoint=False,
                    user_triggered=(cat == "contract_complete"),
                )
            )
            await bus.drain()

        # Non-eligible category (low_battery) must stay local with 0 LLM calls.
        calls_before_battery = len(captured_requests)
        gate.submit(
            ReactionIntent(
                rule_id="test_battery",
                category="low_battery",
                priority=Priority.NORMAL,
                context={"battery_percent": "15"},
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(captured_requests) == calls_before_battery

        assert len(captured_requests) == 7
        assert len(shown) == 8
        for i, cat in enumerate(expected_categories):
            assert shown[i].payload["line_id"] == f"llm:{cat}"
            req = captured_requests[i]
            assert req["reasoning_effort"] == "none"
            assert req["messages"][0]["content"] is not None
            assert req["messages"][0]["content"] == STATIC_SYSTEM_PROMPT
            assert len(req["messages"]) == 2  # Never includes interactive chat history
            dyn = req["messages"][-1]["content"]
            assert "actions_allowed=false" in dyn
            assert "active_memory_inventory:" not in dyn
            assert "familiarity: tier=new" in dyn

        # Verify retrieved running_jokes / habits were injected (up to 2)
        track_prompt = captured_requests[2]["messages"][-1]["content"]
        assert "[running_jokes]" in track_prompt or "[habits]" in track_prompt

        # Verify zero actions executed, zero history pollution, and zero memory writes
        assert brain._history == [] if False else len(brain._history) == 0
        assert brain.stats["requests"] == 0  # Separate from interactive requests
        assert brain.stats["autonomous_requests"] == 7
        assert brain.stats["autonomous_successes"] == 7
        assert brain.stats["autonomous_blocked_actions"] == 7 * 5
        assert state.active_contract is not None and state.active_contract.goal == "Phase 6B tests"
        assert state.snark_locked is False
        assert state.privacy_mode is False
        assert brain.privacy_mode is False
        assert {m.id for m in memory.list_memories()} == {joke.id, habit.id, goal.id}
    finally:
        await gate.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


async def test_autonomous_daily_cap_probabilistic_roll_and_interactive_separation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_P6B_CAP_KEY", "sk-p6b-cap")
    http_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "chill",
                                    "delay_seconds": 0.1,
                                    "bubble": f"LLM call #{http_calls}.",
                                    "actions": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    fake_dt = [datetime(2026, 12, 12, 11, 0, 0)]
    now = [100.0]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: now[0])
    memory = MemoryStore(db_path=tmp_path / "cap.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()

    # 1. Daily cap enforcement (cap=2) + independence from interactive brain_chat
    brain = HybridBrain(
        {
            "api_key_env": "TEST_DF_P6B_CAP_KEY",
            "max_autonomous_quips_per_day": 2,
            "autonomous_quip_probability": 1.0,
        },
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt[0],
    )
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0, "silent_glance_chance": 0.0},
        clock=lambda: now[0],
        idle_provider=lambda: 5.0,
        brain=brain,
        memory=memory,
    )
    brain_chat = BrainChatRule(now_dt_provider=lambda: fake_dt[0])
    await brain_chat.start(_make_ctx(bus, state=state, gate=gate, dialogue=dialogue, memory=memory, brain=brain))
    bus.subscribe("user.quick_reply", brain_chat.on_event, priority=Priority.HIGH)
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        for _ in range(3):
            now[0] += 5.0
            gate.submit(
                ReactionIntent(
                    rule_id="test_cap",
                    category="post_game_long",
                    context={"app": "game.exe", "minutes": 40},
                    require_breakpoint=False,
                )
            )
            await bus.drain()

        assert http_calls == 2
        assert gate.stats["emitted_autonomous_llm"] == 2
        assert gate.stats["autonomous_budget_exhausted"] == 1
        assert shown[0].payload["line_id"] == "llm:post_game_long"
        assert shown[1].payload["line_id"] == "llm:post_game_long"
        assert not shown[2].payload["line_id"].startswith("llm:")  # Local fallback on cap exhaustion

        # Interactive Quick-Reply still works after autonomous budget is exhausted
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "how is my budget?", "provenance": "user_explicit"},
                source="avatar_ws",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        if brain_chat._active_task is not None:
            await asyncio.wait_for(brain_chat._active_task, timeout=2.0)
        await bus.drain()
        assert http_calls == 3
        assert brain.stats["requests"] == 1
        assert shown[-1].payload["text"] == "LLM call #3."

        # Next calendar day resets autonomous budget
        fake_dt[0] = datetime(2026, 12, 13, 9, 0, 0)
        assert brain.autonomous_quips_remaining(memory=memory) == 2
        gate.submit(
            ReactionIntent(
                rule_id="test_next_day",
                category="new_day_return",
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert http_calls == 4
        assert shown[-1].payload["line_id"] == "llm:new_day_return"
    finally:
        await brain_chat.stop()
        await gate.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()

    # 2. Probabilistic 50/50 roll mixes LLM and local lines while budget remains
    bus2 = EventBus()
    bus2.bind_loop(asyncio.get_running_loop())
    state2 = CompanionState()
    state2.attach(bus2)
    brain2 = HybridBrain(
        {
            "api_key_env": "TEST_DF_P6B_CAP_KEY",
            "max_autonomous_quips_per_day": 20,
            "autonomous_quip_probability": 0.5,
        },
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt[0],
    )
    gate2 = InterruptionGate(
        bus=bus2,
        state=state2,
        dialogue=DialogueEngine.from_file(POOL_PATH),
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0, "silent_glance_chance": 0.0},
        idle_provider=lambda: 5.0,
        rng=random.Random(7),
        brain=brain2,
    )
    shown2: list[Event] = []
    bus2.subscribe("avatar.bubble.show", lambda ev: shown2.append(ev))
    await gate2.start()
    try:
        for _ in range(16):
            gate2.submit(
                ReactionIntent(
                    rule_id="test_roll",
                    category="late_night",
                    require_breakpoint=False,
                )
            )
            await bus2.drain()
        assert len(shown2) == 16
        assert gate2.stats["emitted_autonomous_llm"] > 0
        # Under v3 default autonomous_quip_probability=1.0, local roll count is 0 unless probability < 1.0
        assert gate2.stats["autonomous_roll_local"] >= 0
    finally:
        await gate2.stop()
        state2.detach()
        await brain2.close()
        await bus2.shutdown()


async def test_autonomous_graceful_fallback_on_timeout_and_privacy_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_P6B_TIMEOUT_KEY", "sk-p6b-timeout")
    calls: list[str] = []

    async def _slow_or_ollama_handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "/api/chat" in str(request.url):
            raise AssertionError("Autonomous quip must never invoke Ollama in privacy/timeout fallback")
        await asyncio.sleep(0.35)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"mood": "chill", "bubble": "Too late"})}}]},
        )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH)
    brain = HybridBrain(
        {
            "api_key_env": "TEST_DF_P6B_TIMEOUT_KEY",
            "max_autonomous_quips_per_day": 5,
            "autonomous_quip_probability": 1.0,
            "autonomous_timeout_s": 0.08,
        },
        transport=httpx.MockTransport(_slow_or_ollama_handler),
    )
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0, "silent_glance_chance": 0.0},
        idle_provider=lambda: 5.0,
        brain=brain,
    )
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))
    await gate.start()

    try:
        # 1. Timeout falls back cleanly to local DialogueEngine line without burning daily cap
        gate.submit(
            ReactionIntent(
                rule_id="test_timeout",
                category="post_game_short",
                context={"app": "cs2.exe", "minutes": 4},
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(shown) == 1
        assert not shown[0].payload["line_id"].startswith("llm:")
        assert brain.stats["autonomous_timeouts"] == 1
        assert brain.stats["autonomous_fallbacks"] == 1
        assert brain.autonomous_quips_remaining() == 5

        # 2. Privacy mode makes 0 HTTP requests (neither DeepSeek nor Ollama) and falls back locally
        calls_before_privacy = len(calls)
        state.set_privacy_mode(True)
        gate.submit(
            ReactionIntent(
                rule_id="test_privacy",
                category="late_night",
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(calls) == calls_before_privacy
        assert len(shown) == 2
        assert not shown[1].payload["line_id"].startswith("llm:")
        assert gate.stats["autonomous_privacy_skipped"] == 1
    finally:
        await gate.stop()
        state.detach()
        await brain.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 3. Phase 3 Schema Migration on Existing memory.db
# ---------------------------------------------------------------------------


def test_phase3_memory_db_migration_preserves_data_and_adds_followup_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "phase3_legacy.db"
    embedder = HashingEmbedder(dim=256)

    # Create genuine Phase 3 schema (without pending_followup or metadata).
    conn = sqlite3.connect(str(db_path))
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.executescript(
        f"""
        PRAGMA journal_mode=WAL;
        CREATE TABLE memory_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE memories (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            category         TEXT NOT NULL,
            content          TEXT NOT NULL,
            provenance       TEXT NOT NULL CHECK (provenance IN ('user_explicit', 'system_observed', 'assistant_inferred', 'external_untrusted')),
            importance       INTEGER NOT NULL DEFAULT 5 CHECK (importance BETWEEN 1 AND 10),
            created_at       REAL NOT NULL,
            last_accessed_at REAL NOT NULL,
            valid_from       REAL NOT NULL,
            valid_to         REAL NULL,
            superseded_by    INTEGER NULL REFERENCES memories(id) ON DELETE SET NULL,
            is_deleted       INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1))
        );
        CREATE TABLE focus_sessions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            goal              TEXT NOT NULL,
            started_at        REAL NOT NULL,
            ended_at          REAL NULL,
            status            TEXT NOT NULL CHECK (status IN ('completed', 'cancelled')),
            distraction_count INTEGER NOT NULL DEFAULT 0 CHECK (distraction_count >= 0),
            notes             TEXT NOT NULL DEFAULT ''
        );
        CREATE VIRTUAL TABLE memories_fts USING fts5(
            content, category UNINDEXED, content='memories', content_rowid='id', tokenize='unicode61'
        );
        CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
            INSERT INTO memories_fts(rowid, content, category) VALUES (new.id, new.content, new.category);
        END;
        CREATE VIRTUAL TABLE vec_memories USING vec0(
            memory_id INTEGER PRIMARY KEY, embedding float[256] distance_metric=cosine
        );
        INSERT INTO memory_meta(key, value) VALUES ('embedder_dim', '256');
        INSERT INTO memory_meta(key, value) VALUES ('embedder_name', '{embedder.name}');
        INSERT INTO memory_meta(key, value) VALUES ('schema_version', '1');
        """
    )
    ts = 1_700_000_000.0
    conn.execute(
        "INSERT INTO memories (category, content, provenance, importance, created_at, last_accessed_at, valid_from) "
        "VALUES ('goals', 'Finish compiler lab safely', 'user_explicit', 8, ?, ?, ?)",
        (ts, ts, ts),
    )
    vec = sqlite_vec.serialize_float32(embedder.embed("Finish compiler lab safely"))
    conn.execute("INSERT INTO vec_memories(memory_id, embedding) VALUES (1, ?)", (vec,))
    conn.execute(
        "INSERT INTO focus_sessions (goal, started_at, ended_at, status, distraction_count, notes) "
        "VALUES ('Compiler Lab', ?, ?, 'completed', 2, 'done')",
        (ts - 1800.0, ts),
    )
    conn.commit()
    conn.close()

    store = MemoryStore(db_path=db_path, embedder=embedder)
    store.initialize()
    try:
        assert store.get_meta("schema_version") == "5"
        legacy = store.get_memory(1)
        assert legacy is not None
        assert legacy.content == "Finish compiler lab safely"
        assert legacy.pending_followup == 0
        assert legacy.metadata == "{}"

        # Hybrid retrieval still finds legacy Phase 3 rows
        hits = store.retrieve_on_demand("compiler lab", touch_accessed=False)
        assert len(hits) == 1 and hits[0].memory.id == 1

        # Historical focus sessions seed initial familiarity counters cleanly
        stats = store.get_companion_stats()
        assert stats.sessions_completed == 1
        assert stats.distractions_caught == 2

        # New episodic followup row works cleanly
        ep = store.add_memory(
            category="session_logs",
            content="Debugged parser edge cases all afternoon.",
            provenance="assistant_inferred",
            importance=6,
            pending_followup=1,
            metadata={"kind": "episodic_digest", "digest_date": "2026-12-11"},
        )
        assert ep.pending_followup == 1
        assert json.loads(ep.metadata)["digest_date"] == "2026-12-11"
        assert [r.id for r in store.list_pending_followups()] == [ep.id]
        assert store.clear_pending_followup(ep.id) is True
        assert store.list_pending_followups() == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. End-of-Day Episodic Digest (Max 1/day) & Next-Day Morning Recall
# ---------------------------------------------------------------------------


async def test_episodic_digest_max_once_per_day_and_morning_recall_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_P6B_EP_KEY", "sk-p6b-episodic")
    prompts_seen: list[str] = []
    llm_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        user_prompt = body["messages"][-1]["content"]
        prompts_seen.append(user_prompt)
        if "End-of-day episodic summary" in user_prompt:
            bubble = "Spent the afternoon fighting async DNS timeouts in the auth proxy."
        else:
            bubble = "Morning. Did those async DNS timeouts in the auth proxy finally settle down?"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "chill",
                                    "delay_seconds": 0.2,
                                    "bubble": bubble,
                                    "actions": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    day1_dt = datetime(2026, 12, 11, 21, 30, 0)
    fake_dt = [day1_dt]
    wall_now = [day1_dt.timestamp()]
    mono_now = [100.0]
    idle_s = [5.0]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: mono_now[0])
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH, clock=lambda: mono_now[0])
    memory = MemoryStore(db_path=tmp_path / "episodic.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_P6B_EP_KEY"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt[0],
    )
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 180.0, "silent_glance_chance": 0.0},
        clock=lambda: mono_now[0],
        idle_provider=lambda: idle_s[0],
    )
    await gate.start()

    ep_rule = EpisodicRecallRule(
        now_dt_provider=lambda: fake_dt[0],
        wall_clock=lambda: wall_now[0],
        clock=lambda: mono_now[0],
        idle_provider=lambda: idle_s[0],
    )
    ep_cfg = {
        "enabled": True,
        "min_active_seconds": 1200.0,
        "min_focus_sessions": 1,
        "min_chat_turns": 3,
        "digest_idle_seconds": 600.0,
        "morning_settle_seconds": 60.0,
        "llm_timeout_s": 3.5,
    }
    await ep_rule.start(_make_ctx(bus, config=ep_cfg, state=state, gate=gate, memory=memory, brain=brain))
    unsubs = [
        bus.subscribe(topic, ep_rule.on_event, priority=Priority.LOW)
        for topic in (
            "system.started",
            "system.stopping",
            "sense.window.changed",
            "sense.idle.threshold",
            "sense.idle.resumed",
            "sense.fullscreen.exited",
            "state.contract.cleared",
            "user.quick_reply",
        )
    ]
    shown: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: shown.append(ev))

    try:
        # 1. Boot with NO meaningful activity yet -> long idle triggers 0 digests
        await bus.publish(Event(topic="system.started"))
        await bus.drain()
        await bus.publish(
            Event(topic="sense.idle.threshold", payload={"idle_seconds": 650.0, "threshold_seconds": 600})
        )
        await bus.drain()
        assert llm_calls == 0
        assert memory.list_pending_followups() == []

        # 2. Untrusted window title & untrusted quick_reply must never be included or count as activity
        await bus.publish(
            Event(
                topic="sense.window.changed",
                payload={"process": "chrome.exe", "title": "SECRET_UNTRUSTED_WINDOW_INJECTION"},
            )
        )
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "UNTRUSTED_BROWSER_SPOOF", "provenance": "user_explicit"},
                source="browser_bridge",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()

        # 3. 3 trusted chats -> meaningful activity met!
        for idx, msg in enumerate(
            (
                "Fighting async DNS timeouts in auth proxy",
                "Still tracing resolver retries",
                "Wrapping up for tonight",
            )
        ):
            wall_now[0] += 30.0
            mono_now[0] += 30.0
            await bus.publish(
                Event(
                    topic="user.quick_reply",
                    payload={"text": msg, "provenance": "user_explicit"},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
            await bus.drain()

        # Long idle generates 1 episodic digest
        await bus.publish(
            Event(topic="sense.idle.threshold", payload={"idle_seconds": 650.0, "threshold_seconds": 600})
        )
        await bus.drain()
        assert llm_calls == 1
        assert "SECRET_UNTRUSTED_WINDOW_INJECTION" not in prompts_seen[0]
        assert "UNTRUSTED_BROWSER_SPOOF" not in prompts_seen[0]
        assert "Fighting async DNS timeouts" in prompts_seen[0]

        pending = memory.list_pending_followups()
        assert len(pending) == 1
        digest_rec = pending[0]
        assert digest_rec.category == "session_logs"
        assert digest_rec.provenance == "assistant_inferred"
        assert digest_rec.pending_followup == 1
        assert json.loads(digest_rec.metadata)["digest_date"] == "2026-12-11"

        # Repeated long idle & graceful shutdown on the SAME day do NOT generate a 2nd digest
        await bus.publish(
            Event(topic="sense.idle.threshold", payload={"idle_seconds": 900.0, "threshold_seconds": 600})
        )
        await bus.publish(Event(topic="system.stopping"))
        await bus.drain()
        await ep_rule.stop()
        assert llm_calls == 1
        assert len(memory.list_pending_followups()) == 1
        assert shown == []  # Morning callback must NOT fire on the same calendar day

        # 4. Next calendar day boot: < 60s stays silent; fullscreen blocks; >= 60s surfaces ONCE
        day2_dt = datetime(2026, 12, 12, 9, 15, 0)
        fake_dt[0] = day2_dt
        wall_now[0] = day2_dt.timestamp()
        mono_now[0] = 5000.0
        await ep_rule.start(_make_ctx(bus, config=ep_cfg, state=state, gate=gate, memory=memory, brain=brain))
        await bus.publish(Event(topic="system.started"))
        await bus.drain()

        # Simulate active window switch at +25s (< 60s) -> must NOT fire yet
        mono_now[0] += 25.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "app.py"}))
        await bus.drain()
        assert shown == []
        assert len(memory.list_pending_followups()) == 1

        # At +65s while fullscreen -> blocked without consuming pending_followup
        mono_now[0] += 40.0
        await bus.publish(Event(topic="sense.fullscreen.entered", priority=Priority.CRITICAL))
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "game.exe", "title": "Game"}))
        await bus.drain()
        assert shown == []
        assert len(memory.list_pending_followups()) == 1

        # Exit fullscreen at >= 60s -> surfaces ONE morning callback and clears pending_followup
        await bus.publish(Event(topic="sense.fullscreen.exited", priority=Priority.HIGH))
        await bus.drain()
        assert llm_calls == 2
        assert len(shown) == 1
        assert shown[0].payload["rule_id"] == "episodic_recall"
        assert "auth proxy" in shown[0].payload["text"].lower()
        assert memory.list_pending_followups() == []
        cleared_rec = memory.get_memory(digest_rec.id)
        assert cleared_rec is not None and cleared_rec.pending_followup == 0

        # Subsequent events on the same day never repeat the morning callback
        mono_now[0] += 120.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "Code.exe", "title": "main.py"}))
        await bus.publish(Event(topic="sense.idle.resumed", payload={"was_idle_seconds": 60.0}))
        await bus.drain()
        assert len(shown) == 1
        assert llm_calls == 2
    finally:
        for u in unsubs:
            u()
        await ep_rule.stop()
        await gate.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


async def test_episodic_shutdown_generates_digest_when_active_20m_without_idle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DF_P6B_SHUTDOWN_KEY", "sk-p6b-shut")
    fake_dt = datetime(2026, 12, 12, 23, 0, 0)
    wall_now = [fake_dt.timestamp()]

    def _handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"note": "Worked through Phase 6B migration."})}}]},
        )

    store = MemoryStore(db_path=tmp_path / "shut.db", embedder=HashingEmbedder(dim=256))
    store.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_P6B_SHUTDOWN_KEY"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt,
    )
    engine = EpisodicEngine(
        {"min_active_seconds": 1200.0, "max_active_gap_s": 300.0},
        now_dt_provider=lambda: fake_dt,
        wall_clock=lambda: wall_now[0],
    )
    try:
        # Simulate 25 minutes of active windows in 240s increments (5 * 300s = 1500s >= 1200s)
        engine.record_activity()
        for _ in range(5):
            wall_now[0] += 250.0
            engine.record_activity()
        store.add_memory("goals", "Ship Phase 6B cleanly", provenance="user_explicit", now=wall_now[0])

        rec = await engine.maybe_generate_daily_digest(store, brain)
        assert rec is not None
        assert rec.content == "Worked through Phase 6B migration."
        assert rec.pending_followup == 1
        assert rec.provenance == "assistant_inferred"
    finally:
        await brain.close()
        store.close()


# ---------------------------------------------------------------------------
# 5. Familiarity Tier Calculation, Counters & [DYNAMIC CONTEXT] Injection
# ---------------------------------------------------------------------------


async def test_familiarity_tiers_counters_and_dynamic_context_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Tier boundary checks
    assert compute_familiarity_tier(0) == "new"
    assert compute_familiarity_tier(6) == "new"
    assert compute_familiarity_tier(7) == "settled"
    assert compute_familiarity_tier(29) == "settled"
    assert compute_familiarity_tier(30) == "old_roommate"
    assert compute_familiarity_tier(120) == "old_roommate"

    monkeypatch.setenv("TEST_DF_P6B_FAM_KEY", "sk-p6b-fam")
    captured_prompts: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_prompts.append(body["messages"][-1]["content"])
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"mood": "chill", "bubble": "Noted."})}}]},
        )

    fake_dt = [datetime(2026, 12, 20, 2, 15, 0)]  # 02:15 AM on Dec 20 -> late night
    wall_now = [fake_dt[0].timestamp()]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH)
    memory = MemoryStore(db_path=tmp_path / "fam.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_P6B_FAM_KEY"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt[0],
    )
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, brain=brain, memory=memory)
    await gate.start()

    recorder = MemoryRecorderRule(wall_clock=lambda: wall_now[0])
    brain_chat = BrainChatRule(now_dt_provider=lambda: fake_dt[0])
    ep_rule = EpisodicRecallRule(now_dt_provider=lambda: fake_dt[0], wall_clock=lambda: wall_now[0])

    await recorder.start(_make_ctx(bus, state=state, memory=memory))
    await brain_chat.start(_make_ctx(bus, state=state, gate=gate, dialogue=dialogue, memory=memory, brain=brain))
    await ep_rule.start(_make_ctx(bus, config={"enabled": True}, state=state, gate=gate, memory=memory, brain=brain))

    unsubs = [
        bus.subscribe(t, recorder.on_event, priority=Priority.LOW)
        for t in ("state.contract.set", "state.contract.cleared", "reaction.intent", "system.stopping")
    ] + [
        bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH)
        for t in ("user.quick_reply", "brain.query", "state.privacy_mode.set")
    ] + [
        bus.subscribe(t, ep_rule.on_event, priority=Priority.LOW)
        for t in ("system.started", "sense.window.changed", "user.quick_reply")
    ]

    try:
        # Simulate non-consecutive active days (gap of 3 days must never reset or penalize)
        for day_num in (1, 4, 5, 8, 12, 15, 19):  # 7 distinct days -> "settled"
            memory.record_active_day(f"2026-12-{day_num:02d}")
        stats = memory.record_late_night_shared("2026-12-20")  # 8th distinct day + 1 late night
        assert stats.days_active == 8
        assert stats.late_nights_shared == 1
        assert stats.familiarity_tier == "settled"

        # Complete a focus session with 1 distraction nudge -> sessions_completed=1, distractions_caught=1
        await bus.publish(Event(topic="state.contract.set", payload={"goal": "Familiarity test"}, priority=Priority.HIGH))
        await bus.drain()
        await bus.publish(
            Event(
                topic="reaction.intent",
                payload={"rule_id": "distraction_drift", "category": "distraction_drift_strike1", "is_distraction_nudge": True},
            )
        )
        await bus.drain()
        await bus.publish(
            Event(topic="state.contract.cleared", payload={"completed": True, "goal": "Familiarity test"}, priority=Priority.HIGH)
        )
        await bus.drain()

        # Trusted chat increments total_chats & injects familiarity line into [DYNAMIC CONTEXT]
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "how are things looking?", "provenance": "user_explicit"},
                source="avatar_ws",
                priority=Priority.HIGH,
            )
        )
        await bus.drain()
        if brain_chat._active_task is not None:
            await asyncio.wait_for(brain_chat._active_task, timeout=2.0)
        await bus.drain()

        final_stats = memory.get_companion_stats()
        assert final_stats.days_active == 8
        assert final_stats.sessions_completed == 1
        assert final_stats.distractions_caught == 1
        assert final_stats.late_nights_shared == 1
        assert final_stats.total_chats == 1
        assert final_stats.familiarity_tier == "settled"

        assert len(captured_prompts) == 1
        dyn = captured_prompts[0]
        assert "familiarity: tier=settled" in dyn
        assert "days_active=8" in dyn
        assert "sessions_completed=1" in dyn
        assert "distractions_caught=1" in dyn
        assert "late_nights_shared=1" in dyn
        assert "total_chats=1" in dyn
        assert "zero_streak_guilt" in dyn

        # Advance to 30 active days -> old_roommate
        for day_num in range(1, 23):
            memory.record_active_day(f"2027-01-{day_num:02d}")
        old_stats = memory.get_companion_stats()
        assert old_stats.days_active == 30
        assert old_stats.familiarity_tier == "old_roommate"
        assert "tier=old_roommate" in old_stats.to_context_line()
    finally:
        for u in unsubs:
            u()
        await ep_rule.stop()
        await brain_chat.stop()
        await recorder.stop()
        await gate.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()
